"""Shared anti-drift merge_pr helpers for GitHubForge and GitLabForge (Phase 3 PR 3A).

Centralizes local invariant guards, Stage-1 B1 critical-comment server-Date boundary waiting
(strictly before the final pre-merge GET, normalizing all Stage-1 network/rate-limit errors
to `sent=False`), and Stage-3 rejection classification so definitive 405/406/409/422 outcomes
survive diagnostic re-read timeouts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, TypeVar

from .config_schema import CONFIG_LOCATION_HINT
from .forge import (
    ForgeNetworkError,
    ForgeRateLimitError,
    MergeResult,
    MergeStatus,
    extract_pr_repo,
    is_full_commit_sha,
)
from .forge_http import (
    HttpApiResponse,
    PlatformKind,
    classify_http_error,
    parse_server_date_second,
    redact_secrets,
    validate_repo_slug,
)
from .forge_remote import _infer_forge_from_host
from .pr_hydration import (
    _is_order_critical_comment_for_attempt,
    _parse_iso_with_precision,
    _resolve_hydration_fold,
)
from .schema import ValidationError, parse_comment_record

_T = TypeVar("_T")

VALID_MERGE_METHODS: frozenset[str] = frozenset({"merge", "squash", "rebase"})
GITLAB_VALID_MERGE_METHODS: frozenset[str] = frozenset({"merge", "squash"})

_QUEUE_OR_AUTO_RE = re.compile(
    r"(?:merge\s+queue|must\s+be\s+merged\s+via|merge\s+train|auto[-_ ]?merge)",
    re.IGNORECASE,
)
_BASE_MODIFIED_RE = re.compile(
    r"(?:base\s+branch\s+(?:was\s+modified|changed|mismatch)|target\s+branch\s+(?:was\s+modified|changed|mismatch))",
    re.IGNORECASE,
)
_HEAD_MODIFIED_RE = re.compile(
    r"(?:head\s+branch\s+was\s+modified|head\s+commit|sha\s+does\s+not\s+match|\bsha\b)",
    re.IGNORECASE,
)
_CONFLICT_EXPLICIT_RE = re.compile(
    r"(?:merge\s+conflict|has\s+conflicts?|\bconflicts?\b)",
    re.IGNORECASE,
)
_GITHUB_NOT_MERGEABLE_RE = re.compile(r"not\s+mergeable", re.IGNORECASE)

_GITLAB_TRAIN_STATUSES = frozenset({"merge_train_waiting", "merge_train_must_be_used"})
_GITLAB_FAILED_DETAILED_STATUSES = frozenset(
    {
        "draft_status",
        "ci_must_pass",
        "ci_still_running",
        "not_approved",
        "discussions_not_resolved",
        "blocked_status",
        "need_rebase",
        "commits_status",
    }
)

MAX_SERVER_DATE_WAIT_ATTEMPTS = 3
MAX_SERVER_CLOCK_SKEW_SECONDS = 30


@dataclass(frozen=True)
class CriticalCommentWindow:
    """Maximum whole-second timestamp across B1 non-voided order-critical comments."""

    max_sec: int | None
    unparseable_cid: int | None = None


def required_ci_names(raw_cfg: Any) -> list[str]:
    if not isinstance(raw_cfg, Sequence) or isinstance(raw_cfg, (str, bytes)):
        return []
    names = [
        item.strip() if isinstance(item, str) else (
            str(item.get("name") or item.get("context") or "").strip() if isinstance(item, Mapping) else ""
        )
        for item in raw_cfg
    ]
    return list(dict.fromkeys(n for n in names if n))


def lookup_repo_config(
    repos_config: Mapping[str, Mapping[str, Any]] | None, repo: str
) -> Mapping[str, Any]:
    """Lookup per-repo config entry by exact slug first, then case-insensitive fallback."""
    if not isinstance(repos_config, Mapping) or not repo:
        return {}
    exact = repos_config.get(repo)
    if isinstance(exact, Mapping):
        return exact
    needle = repo.strip().lower()
    for key, val in repos_config.items():
        if isinstance(key, str) and key.strip().lower() == needle and isinstance(val, Mapping):
            return val
    return {}


def _resolve_target_platform(forge: Any, config: dict[str, Any], target_repo: str) -> PlatformKind | None:
    """Resolve effective real platform ('github' | 'gitlab' | None) from runtime adapter and config."""
    repo_targets = getattr(forge, "_repo_targets", None)
    if isinstance(repo_targets, dict):
        rt = repo_targets.get(target_repo)
        if rt is None and target_repo:
            needle = target_repo.strip().lower()
            rt = next((v for k, v in repo_targets.items() if isinstance(k, str) and k.strip().lower() == needle), None)
        rt_forge = str(getattr(rt, "forge", "") or "").strip().lower()
        if rt_forge in {"github", "gitlab"}:
            return rt_forge  # type: ignore[return-value]

    adapter = getattr(forge, "main_adapter", forge)
    cls_name = type(adapter).__name__
    if cls_name == "GitLabForge":
        return "gitlab"
    if cls_name == "GitHubForge":
        return "github"

    repos_cfg = config.get("repos_config") if isinstance(config.get("repos_config"), dict) else {}
    repo_cfg = lookup_repo_config(repos_cfg, target_repo)
    raw_platform = str(repo_cfg.get("forge") or config.get("forge") or "").strip().lower()
    if raw_platform in {"github", "gitlab"}:
        return raw_platform  # type: ignore[return-value]

    raw_host = str(repo_cfg.get("host") or config.get("host") or "").strip()
    if raw_host:
        inferred = _infer_forge_from_host(raw_host)
        if inferred in {"github", "gitlab"}:
            return inferred
    return None


def _make_merge_owner_recheck(forge: Any, owner: str, active_token: list[str | None]) -> Callable[[], str]:
    def _recheck() -> str:
        with forge._auth_lock:
            cur_token = forge._client.pinned_token
        if active_token[0] and cur_token == active_token[0]:
            return owner
        new_owner, new_token = forge._ensure_write_owner_with_token()
        active_token[0] = new_token
        return new_owner

    return _recheck


def normalize_merge_method(
    raw: Any,
    *,
    platform: PlatformKind | None = None,
    field_desc: str = "merge_method",
) -> str:
    """Validate and normalize a merge_method value; GitLab uniformly rejects `rebase`."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError(f"{field_desc} 必须为非空字符串（merge / squash / rebase），收到 {raw!r}")
    method = raw.strip().lower()
    if method not in VALID_MERGE_METHODS:
        raise ValidationError(f"{field_desc} 非法：{raw!r}（仅支持 merge / squash / rebase）")
    if platform == "gitlab" and method not in GITLAB_VALID_MERGE_METHODS:
        raise ValidationError(f"GitLab 不支持 {field_desc}='rebase'，仅支持 merge 或 squash")
    return method


def format_merge_method_config_guidance(repo: str, platform: PlatformKind | None = None) -> str:
    choices = "merge / squash" if platform == "gitlab" else "merge / squash / rebase"
    return (
        f"{CONFIG_LOCATION_HINT}请在生效文件中设置 repos_config.{repo}.merge_method"
        f"（{choices}），未锁定时也可传入 --merge-method。"
    )


def is_merge_method_rejection(http_status: int, err_msg: str) -> bool:
    return http_status in (405, 406, 409, 422) and bool(re.search(
        r"\b(?:merge method|merge_method|linear history|"
        r"(?:merge commits?|(?:squash|rebase) merges?) (?:is|are) (?:not allowed|disabled))\b",
        err_msg, re.IGNORECASE,
    ))


def resolve_merge_method_policy(
    platform: PlatformKind | None,
    repo: str,
    repos_config: Mapping[str, Mapping[str, Any]] | None,
    *,
    cli_merge_method: str | None = None,
    preserve_dual_parent: bool = False,
) -> str | None:
    repo_cfg = lookup_repo_config(repos_config, repo)
    configured = repo_cfg.get("merge_method")
    locked: str | None = None
    if configured is not None:
        locked = normalize_merge_method(
            configured, platform=platform, field_desc=f"repos_config.{repo}.merge_method"
        )
    requested: str | None = None
    if cli_merge_method is not None:
        requested = normalize_merge_method(
            cli_merge_method, platform=platform, field_desc="--merge-method"
        )
    if preserve_dual_parent:
        if requested not in (None, "merge"):
            raise ValidationError("修复分支含尚未进入基线的主干祖先，须保留双亲，请使用 --merge-method merge")
        return "merge"
    if locked is not None and requested is not None and requested != locked:
        raise ValidationError(
            f"仓库 {repo!r} 已在 repos_config 中锁定 merge_method={locked!r}，"
            f"拒绝与锁定策略冲突的 --merge-method {requested!r}。{format_merge_method_config_guidance(repo, platform)}"
        )
    return locked if locked is not None else requested


def classify_mainline_pr_merge_state(pr: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Classify single-PR detail mergeability into `('conflict'|'behind'|'unknown'|'clean', conflict_files)`.

    Precedence: explicit conflict > asynchronous unknown (`mergeable=None` / `checking`) > behind > clean.
    """
    raw_cf = pr.get("conflict_files")
    conflict_files = (
        [str(f).strip() for f in raw_cf if isinstance(f, str) and f.strip()]
        if isinstance(raw_cf, list)
        else []
    )
    explicit_state = str(pr.get("merge_state") or "").strip().lower()
    mergeable_state = str(pr.get("mergeable_state") or "").strip().lower()
    if (
        pr.get("conflict") is True
        or explicit_state == "conflict"
        or pr.get("mergeable") is False
        or mergeable_state == "dirty"
    ):
        return "conflict", conflict_files
    if (
        explicit_state == "unknown"
        or mergeable_state == "unknown"
        or (pr.get("state") == "open" and "mergeable" in pr and pr.get("mergeable") is None)
    ):
        return "unknown", []
    if (
        pr.get("behind") is True
        or explicit_state == "behind"
        or mergeable_state == "behind"
    ):
        return "behind", []
    return "clean", []


def make_merge_result(
    status: MergeStatus,
    *,
    pr_id: str,
    repo: str,
    head: str = "",
    base_branch: str = "",
    detail: str = "",
    merged: bool = False,
    landed_sha: str = "",
    baseline_tip_sha: str = "",
    merge_method: str = "",
    merged_at: str = "",
    merge_state: str = "",
    conflict_files: Sequence[str] = (),
) -> MergeResult:
    return MergeResult(
        merged=merged,
        status=status,
        pr_id=pr_id,
        repo=repo,
        head=head,
        base_branch=base_branch,
        detail=detail,
        landed_sha=landed_sha,
        baseline_tip_sha=baseline_tip_sha,
        merge_method=merge_method,
        merged_at=merged_at,
        merge_state=merge_state,
        conflict_files=tuple(str(f) for f in conflict_files if isinstance(f, str) and f.strip()),
    )


def validate_merge_local_invariants(
    platform: PlatformKind,
    *,
    repo: str,
    pr_id: str,
    expected_head: str,
    expected_base_branch: str,
    allow_auto_merge: bool,
    allow_merge_queue: bool,
    parse_pr_id: Callable[[str], tuple[str, int] | None],
) -> tuple[int | None, MergeResult | None]:
    """Validate local merge invariants before any remote request.

    Returns `(pr_number, None)` when valid, or `(None, MergeResult)` on immediate local rejection.
    Raises `ValueError` when auto-merge or merge-queue flags are requested.
    """
    if allow_auto_merge or allow_merge_queue:
        raise ValueError("merge_pr requires allow_auto_merge=False and allow_merge_queue=False")

    validate_repo_slug(platform, repo)

    if not isinstance(expected_base_branch, str) or not expected_base_branch.startswith("loop/"):
        return None, make_merge_result(
            "base_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=expected_head,
            base_branch=str(expected_base_branch or ""),
            detail=f"expected_base_branch 必须以 loop/ 开头，收到 {expected_base_branch!r}",
        )

    parsed = parse_pr_id(pr_id)
    pr_repo = parsed[0] if parsed is not None else extract_pr_repo(pr_id)
    if parsed is None or pr_repo != repo:
        return None, make_merge_result(
            "pr_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=expected_head,
            base_branch=expected_base_branch,
            detail=f"pr_id {pr_id!r} 与目标仓库 {repo!r} 不匹配或格式非法",
        )

    if not is_full_commit_sha(expected_head):
        return None, make_merge_result(
            "head_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=str(expected_head or ""),
            base_branch=expected_base_branch,
            detail=f"expected_head 必须为完整 40/64 位十六进制 SHA，收到 {expected_head!r}",
        )

    return parsed[1], None


def validate_mainline_merge_local_invariants(
    platform: PlatformKind,
    *,
    repo: str,
    pr_id: str,
    expected_head: str,
    expected_base_branch: str,
    allow_auto_merge: bool,
    allow_merge_queue: bool,
    parse_pr_id: Callable[[str], tuple[str, int] | None],
) -> tuple[int | None, MergeResult | None]:
    """Validate local invariants for independent mainline merge (base must be non-`loop/*`)."""
    if allow_auto_merge or allow_merge_queue:
        raise ValueError("merge_mainline_pr requires allow_auto_merge=False and allow_merge_queue=False")

    validate_repo_slug(platform, repo)

    if not isinstance(expected_base_branch, str) or not expected_base_branch.strip() or expected_base_branch.startswith("loop/"):
        return None, make_merge_result(
            "base_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=expected_head,
            base_branch=str(expected_base_branch or ""),
            detail=f"主干合并 expected_base_branch 必须为非 loop/* 主干分支，收到 {expected_base_branch!r}",
        )

    parsed = parse_pr_id(pr_id)
    pr_repo = parsed[0] if parsed is not None else extract_pr_repo(pr_id)
    if parsed is None or pr_repo != repo:
        return None, make_merge_result(
            "pr_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=expected_head,
            base_branch=expected_base_branch,
            detail=f"pr_id {pr_id!r} 与目标仓库 {repo!r} 不匹配或格式非法",
        )

    if not is_full_commit_sha(expected_head):
        return None, make_merge_result(
            "head_mismatch",
            pr_id=pr_id,
            repo=repo,
            head=str(expected_head or ""),
            base_branch=expected_base_branch,
            detail=f"expected_head 必须为完整 40/64 位十六进制 SHA，收到 {expected_head!r}",
        )

    return parsed[1], None


def run_stage1_read(fn: Callable[[], _T]) -> _T:
    """Execute a pre-PUT Stage-1 read; normalize network/rate-limit errors to `sent=False` (B2)."""
    try:
        return fn()
    except ForgeRateLimitError as exc:
        if exc.sent is False:
            raise
        raise ForgeRateLimitError(str(exc), sent=False, cause=exc) from exc
    except ForgeNetworkError as exc:
        if exc.sent is False:
            raise
        raise ForgeNetworkError(str(exc), sent=False, cause=exc) from exc


def decode_get_json_response(
    platform: PlatformKind,
    resp: HttpApiResponse,
    *,
    desc: str,
    secrets: Sequence[str] = (),
) -> tuple[Any, Mapping[str, str]]:
    """Decode a GET HttpApiResponse and return `(body_json, headers)`."""
    if resp.status is None or not (200 <= resp.status < 300):
        raise classify_http_error(platform, resp, secrets=secrets)
    if resp.returncode != 0:
        raise ForgeNetworkError(
            redact_secrets(
                f"{platform} {desc} HTTP {resp.status} exited {resp.returncode}: {resp.stderr.strip()}",
                secrets,
            ),
            sent=True,
        )
    if resp.body_json is None:
        raise ForgeNetworkError(
            redact_secrets(f"{platform} {desc} HTTP {resp.status} returned empty or malformed JSON", secrets),
            sent=True,
        )
    return resp.body_json, resp.headers


def _parse_ua_key(unit_attempt_key: str) -> tuple[str, int]:
    if isinstance(unit_attempt_key, str) and "#" in unit_attempt_key:
        unit_id, att_s = unit_attempt_key.rsplit("#", 1)
        if unit_id and att_s.isascii() and att_s.isdigit():
            return unit_id, int(att_s)
    return "", -1


def compute_critical_comment_window(
    issue: Mapping[str, Any],
    owner: str,
    unit_attempt_key: str,
    *,
    forge: Any | None = None,
    write_log: Any | None = None,
    verified_dup_cids: Sequence[int] | set[int] | None = None,
) -> CriticalCommentWindow:
    """Compute max whole-second UTC timestamp over B1 non-voided, non-duplicate order-critical comments."""
    unit_id, attempt = _parse_ua_key(unit_attempt_key)
    issue_dict = dict(issue)
    folded, dup_cids = _resolve_hydration_fold(
        issue_dict,
        owner,
        forge=forge,
        write_log=write_log,
        verified_dup_cids=verified_dup_cids,
        ignore_corrupt_log=True,
    )
    skip_ids = folded.voided_comment_ids | dup_cids

    max_sec: int | None = None
    for comment in issue_dict.get("comments", []) or ():
        if not isinstance(comment, Mapping):
            continue
        cid = comment.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            continue
        if cid in skip_ids:
            continue
        if comment.get("author") != owner:
            continue
        parsed = parse_comment_record(dict(comment))
        if not isinstance(parsed, dict):
            continue
        if not _is_order_critical_comment_for_attempt(parsed, unit_id, attempt, unit_attempt_key):
            continue
        raw_ts = comment.get("created_at") or parsed.get("at")
        ts = _parse_iso_with_precision(raw_ts)
        if ts is None:
            return CriticalCommentWindow(max_sec=None, unparseable_cid=cid)
        sec = int(ts[0].timestamp())
        if max_sec is None or sec > max_sec:
            max_sec = sec

    return CriticalCommentWindow(max_sec=max_sec)


def compute_mainline_critical_comment_window(
    issue: Mapping[str, Any],
    owner: str,
    confirm_cid: int | None = None,
    *,
    forge: Any | None = None,
    write_log: Any | None = None,
    verified_dup_cids: Sequence[int] | set[int] | None = None,
) -> CriticalCommentWindow:
    """Compute max whole-second UTC timestamp over mainline-critical comments (independent of `_parse_ua_key`)."""
    issue_dict = dict(issue)
    folded, dup_cids = _resolve_hydration_fold(
        issue_dict,
        owner,
        forge=forge,
        write_log=write_log,
        verified_dup_cids=verified_dup_cids,
        ignore_corrupt_log=True,
    )
    skip_ids = folded.voided_comment_ids | dup_cids
    has_confirm_cid = isinstance(confirm_cid, int) and not isinstance(confirm_cid, bool) and confirm_cid > 0

    max_sec: int | None = None
    for comment in issue_dict.get("comments", []) or ():
        if not isinstance(comment, Mapping):
            continue
        cid = comment.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            continue
        if cid in skip_ids or comment.get("author") != owner:
            continue
        parsed = parse_comment_record(dict(comment))
        if not isinstance(parsed, dict):
            continue
        kind = str(parsed.get("kind") or "")
        key = str(parsed.get("key") or "")
        is_critical = (
            (has_confirm_cid and cid >= confirm_cid)
            or kind in {"plan", "close"}
            or key.startswith("ask:合并主分支:")
            or key.startswith("confirm:ask:合并主分支:")
        )
        if not is_critical:
            continue
        raw_ts = comment.get("created_at") or parsed.get("at")
        ts = _parse_iso_with_precision(raw_ts)
        if ts is None:
            return CriticalCommentWindow(max_sec=None, unparseable_cid=cid)
        sec = int(ts[0].timestamp())
        if max_sec is None or sec > max_sec:
            max_sec = sec

    return CriticalCommentWindow(max_sec=max_sec)


def prepare_mainline_merge_server_date_window(
    *,
    issue_ref: str,
    confirm_cid: int | None,
    issue_owner: str,
    forge: Any,
    fetch_issue: Callable[[str], Mapping[str, Any]],
    probe_target: Callable[[], tuple[int | None, bool]],
    sleep_fn: Callable[[float], None],
    recheck_unpinned_owner: Callable[[], str] | None = None,
) -> tuple[int | None, bool]:
    """Run Stage-1 mainline critical-comment lookup and server-Date cross-second wait before final pre-merge GET."""
    issue = run_stage1_read(lambda: fetch_issue(issue_ref))
    window = compute_mainline_critical_comment_window(issue, issue_owner, confirm_cid, forge=forge)
    if window.unparseable_cid is not None:
        raise ForgeNetworkError(
            f"主干合并关键评论 #{window.unparseable_cid} 缺少可解析时间戳，中止合并（未发送 PUT）", sent=False
        )

    if window.max_sec is not None:
        init_sec, exists = run_stage1_read(probe_target)
        if not exists:
            return window.max_sec, False
        if init_sec is None or init_sec <= window.max_sec:
            def _probe_only() -> int | None:
                sec, _ = probe_target()
                return sec

            run_stage1_read(
                lambda: wait_for_server_second_boundary(
                    window.max_sec,
                    initial_server_date_sec=init_sec,
                    probe_server_date=_probe_only,
                    sleep_fn=sleep_fn,
                )
            )

    if recheck_unpinned_owner is not None:
        run_stage1_read(recheck_unpinned_owner)
    return window.max_sec, True


def prepare_merge_server_date_window(
    *,
    issue_ref: str,
    unit_attempt_key: str,
    issue_owner: str,
    forge: Any,
    fetch_issue: Callable[[str], Mapping[str, Any]],
    probe_target: Callable[[], tuple[int | None, bool]],
    sleep_fn: Callable[[float], None],
    recheck_unpinned_owner: Callable[[], str] | None = None,
) -> tuple[int | None, bool]:
    """Run Stage-1 B1 critical-comment lookup and server-Date cross-second wait before final pre-merge GET.

    Returns `(max_critical_sec, target_exists)`. All network/rate-limit errors normalize to `sent=False`.
    When credentials are not memory-pinned (`recheck_unpinned_owner` provided), re-verifies identity
    immediately after any wait and right before the final pre-merge GET.
    """
    issue = run_stage1_read(lambda: fetch_issue(issue_ref))
    window = compute_critical_comment_window(issue, issue_owner, unit_attempt_key, forge=forge)
    if window.unparseable_cid is not None:
        raise ForgeNetworkError(
            f"关键评论 #{window.unparseable_cid} 缺少可解析时间戳，中止合并（未发送 PUT）", sent=False
        )

    if window.max_sec is not None:
        init_sec, exists = run_stage1_read(probe_target)
        if not exists:
            return window.max_sec, False
        if init_sec is None or init_sec <= window.max_sec:
            def _probe_only() -> int | None:
                sec, _ = probe_target()
                return sec

            run_stage1_read(
                lambda: wait_for_server_second_boundary(
                    window.max_sec,
                    initial_server_date_sec=init_sec,
                    probe_server_date=_probe_only,
                    sleep_fn=sleep_fn,
                )
            )

    if recheck_unpinned_owner is not None:
        run_stage1_read(recheck_unpinned_owner)
    return window.max_sec, True


def wait_for_server_second_boundary(
    max_critical_sec: int,
    *,
    initial_server_date_sec: int | None,
    probe_server_date: Callable[[], int | None],
    sleep_fn: Callable[[float], None],
    max_attempts: int = MAX_SERVER_DATE_WAIT_ATTEMPTS,
) -> int:
    """Wait using ONLY platform HTTP `Date` headers (never local clock) until `server_sec > max_critical_sec`.

    Must run BEFORE the final pre-merge GET. Aborts with `ForgeNetworkError(..., sent=False)` if
    the server `Date` header is missing, skewed too far behind, or still `<= max_critical_sec`.
    """
    cur_sec = initial_server_date_sec
    if cur_sec is None:
        cur_sec = probe_server_date()
    if cur_sec is not None and cur_sec > max_critical_sec:
        return cur_sec

    for _ in range(max(1, max_attempts)):
        if cur_sec is None:
            raise ForgeNetworkError(
                "平台响应缺失有效的 HTTP Date 头，无法确认跨秒安全边界，中止合并（未发送 PUT）",
                sent=False,
            )
        behind = max_critical_sec - cur_sec
        if behind > MAX_SERVER_CLOCK_SKEW_SECONDS:
            raise ForgeNetworkError(
                f"服务端 HTTP Date ({cur_sec}) 落后关键评论秒 ({max_critical_sec}) 超过 {MAX_SERVER_CLOCK_SKEW_SECONDS}s，中止合并（未发送 PUT）",
                sent=False,
            )
        wait_sec = min(max(1.05, float(behind) + 0.1), 5.0)
        sleep_fn(wait_sec)
        cur_sec = probe_server_date()
        if cur_sec is not None and cur_sec > max_critical_sec:
            return cur_sec

    raise ForgeNetworkError(
        f"服务端 HTTP Date ({cur_sec}) 在等待后仍未严格大于关键评论秒 ({max_critical_sec})，中止合并（未发送 PUT）",
        sent=False,
    )


def assert_final_get_after_critical_second(
    final_get_headers: Mapping[str, str],
    max_critical_sec: int | None,
) -> None:
    """Assert the final pre-merge GET's HTTP `Date` header strictly exceeds `max_critical_sec`."""
    if max_critical_sec is None:
        return
    final_sec = parse_server_date_second(final_get_headers)
    if final_sec is None or final_sec <= max_critical_sec:
        raise ForgeNetworkError(
            f"最终 pre-merge GET 的服务端 HTTP Date ({final_sec}) 未严格大于关键评论秒 ({max_critical_sec})，中止合并（未发送 PUT）",
            sent=False,
        )


def extract_error_message(resp: HttpApiResponse, secrets: Sequence[str] = ()) -> str:
    """Extract clean diagnostic text from an HTTP error response."""
    parts: list[str] = []
    if isinstance(resp.body_json, Mapping):
        for key in ("message", "error", "error_description"):
            val = resp.body_json.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        errs = resp.body_json.get("errors")
        if isinstance(errs, list):
            for entry in errs:
                if isinstance(entry, Mapping):
                    m = entry.get("message")
                    if isinstance(m, str) and m.strip():
                        parts.append(m.strip())
                elif isinstance(entry, str) and entry.strip():
                    parts.append(entry.strip())
    elif resp.body_text.strip():
        parts.append(resp.body_text.strip()[:240])
    if resp.stderr.strip() and not parts:
        parts.append(resp.stderr.strip()[:240])
    return redact_secrets("; ".join(dict.fromkeys(parts)), secrets)


def classify_merge_rejection(
    platform: PlatformKind,
    *,
    http_status: int,
    preserve_dual_parent: bool = False,
    err_msg: str,
    repo: str,
    pr_id: str,
    expected_head: str,
    expected_base_branch: str,
    reread_pr: Mapping[str, Any] | None,
    reread_raw: Mapping[str, Any] | None = None,
) -> MergeResult:
    """Classify a definitive 405/406/409/422 merge PUT rejection using optional Stage-3 re-read (B2).

    If Stage-3 diagnostic re-read timed out (`reread_pr is None`), falls back cleanly to HTTP status
    and response message so definitive rejections are never erased into pending deadlocks.
    """
    actual_head = str(reread_pr.get("head") or expected_head) if reread_pr else expected_head
    actual_base = str(reread_pr.get("base_branch") or expected_base_branch) if reread_pr else expected_base_branch
    detail = err_msg or f"{platform} merge PUT rejected with HTTP {http_status}"

    def _out(status: MergeStatus, msg: str = detail) -> MergeResult:
        return make_merge_result(
            status,
            pr_id=pr_id,
            repo=repo,
            head=actual_head,
            base_branch=actual_base,
            detail=msg,
        )

    dms = str((reread_raw or {}).get("detailed_merge_status") or "").strip().lower()
    raw_state = str((reread_raw or {}).get("state") or "").strip().lower()

    # 1. Explicit state from Stage-3 re-read (if available)
    if reread_pr is not None:
        r_state = str(reread_pr.get("state") or "").strip().lower()
        if r_state and r_state != "open":
            return _out("not_open", f"{detail} (reread state={r_state})")
        if platform == "gitlab" and raw_state == "locked":
            return _out("unknown_outcome", f"{detail} (reread state=locked)")
        r_base = str(reread_pr.get("base_branch") or "")
        if r_base and r_base != expected_base_branch:
            return _out("base_mismatch", f"{detail} (reread base_branch={r_base!r} != {expected_base_branch!r})")
        r_head = str(reread_pr.get("head") or "")
        if r_head and r_head != expected_head:
            return _out("head_mismatch", f"{detail} (reread head={r_head!r} != {expected_head!r})")
        if platform == "gitlab" and dms in _GITLAB_TRAIN_STATUSES:
            return _out("rejected_auto_merge_or_queue", f"{detail} (detailed_merge_status={dms})")

    # 2. Definitive rejection classification from HTTP status + error message + Stage-3 signals
    if _QUEUE_OR_AUTO_RE.search(err_msg):
        return _out("rejected_auto_merge_or_queue")

    if _BASE_MODIFIED_RE.search(err_msg):
        return _out("base_mismatch")

    if http_status in (409, 422) and _HEAD_MODIFIED_RE.search(err_msg):
        return _out("head_mismatch")

    if reread_pr is not None and reread_pr.get("conflict") is True:
        return _out("conflict")

    if platform == "gitlab" and dms in _GITLAB_FAILED_DETAILED_STATUSES:
        return _out("failed", f"{detail} (detailed_merge_status={dms})")

    if reread_pr is not None and reread_pr.get("draft") is True:
        return _out("failed", f"{detail} (reread draft=True)")

    if http_status in (405, 406, 409):
        if _CONFLICT_EXPLICIT_RE.search(err_msg):
            return _out("conflict")
        if platform == "github" and reread_pr is None and _GITHUB_NOT_MERGEABLE_RE.search(err_msg):
            return _out("conflict")

    if preserve_dual_parent and http_status in (405, 422):
        return _out("failed", f"{detail}。请检查 {platform} 仓库设置是否允许 Merge Commit（双亲合并），"
                    "本次已放行 Loop 合并策略锁，请勿改用 squash 或 rebase。")
    if is_merge_method_rejection(http_status, err_msg):
        return _out("failed", f"{detail}。{format_merge_method_config_guidance(repo, platform)}")
    return _out("failed")
