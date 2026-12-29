"""Platform-agnostic Git forge and local host session store contracts."""

from __future__ import annotations

import re
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Literal, Protocol, Sequence, runtime_checkable

AMBIGUOUS_PR_ERROR = "找到多个匹配 PR，无法唯一确定"
ALLOW_NO_CI_DETAIL_MARKER = "allow_no_ci"
CI_PENDING_REASON = "CI 运行中"

_GITHUB_PR_ID_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\d+$")
_GITLAB_MR_ID_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+!\d+$")

# Dedicated superset auto-close regex for `loop pr create` (C2: never expand global schema_core.AUTO_CLOSE_RE).
# Covers GitHub and GitLab default closing keywords (with optional colon) plus cross-repo and issue/work_item URLs.
PR_AUTO_CLOSE_RE = re.compile(
    r"\b(?:close|closes|closed|closing|"
    r"fix|fixes|fixed|fixing|"
    r"resolve|resolves|resolved|resolving|"
    r"implement|implements|implemented|implementing)"
    r"(?:\s*:\s*|\s+)"
    r"(?:(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+)?#\d+|https?://[^\s<>\"')]+/(?:issues|work_items)/\d+\b)",
    re.IGNORECASE,
)

_FORBIDDEN_BRANCH_SUBSTRS: tuple[str, ...] = ("..", "@{", "~", "^", ":", "?", "*", "[", "\\", "//")


def is_full_commit_sha(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", value) is not None


def is_valid_git_branch_name(branch: Any) -> bool:
    """Validate git ref branch syntax without shell or control characters."""
    if not isinstance(branch, str) or not branch or branch != branch.strip():
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in branch):
        return False
    if branch.startswith(("/", ".", "-")) or branch.endswith(("/", ".", ".lock")):
        return False
    if any(bad in branch for bad in _FORBIDDEN_BRANCH_SUBSTRS):
        return False
    segments = branch.split("/")
    if any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in segments):
        return False
    return True


def find_pr_auto_close_match(text: str) -> str | None:
    """Return the first GitHub/GitLab default auto-close keyword match in `text`, or None."""
    if not text:
        return None
    m = PR_AUTO_CLOSE_RE.search(text)
    return m.group(0) if m else None


def resolve_mainline_branch(forge: Forge, repo: str, default: str, allowed: str | None) -> str:
    if allowed is None:
        return default
    if not is_valid_git_branch_name(allowed) or allowed.startswith(("loop/", "loopwork/")):
        raise ValueError(f"非法发布分支 {allowed!r}")
    if forge.get_branch_head(repo, allowed) is None:
        raise ForgeNotFoundError(f"仓库 {repo} 发布分支 {allowed!r} 不存在")
    return allowed


def validate_baseline_branch(branch: str) -> None:
    if not is_valid_git_branch_name(branch) or not branch.startswith("loop/"):
        raise ValueError(f"需求基线分支非法（须以 loop/ 开头）：{branch!r}")


def validate_create_pr_args(
    *,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str = "",
) -> None:
    """Enforce local safety invariants at the Forge.create_pr boundary (D1/C2)."""
    if not is_valid_git_branch_name(head_branch) or not head_branch.startswith("loopwork/"):
        raise ValueError(f"create_pr head_branch 必须为合法的 loopwork/* 分支名，收到：{head_branch!r}")
    if (
        not is_valid_git_branch_name(base_branch)
        or not base_branch.startswith("loop/")
        or base_branch in {"main", "master"}
    ):
        raise ValueError(f"create_pr base_branch 必须为合法的 loop/* 基线分支名，收到：{base_branch!r}")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("create_pr title 不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in title):
        raise ValueError("create_pr title 不能包含换行或控制字符")
    if not isinstance(body, str):
        raise ValueError("create_pr body 必须是字符串")
    if "\x00" in body:
        raise ValueError("create_pr body 不能包含 NUL 控制字符")
    hit_title = find_pr_auto_close_match(title)
    if hit_title is not None:
        raise ValueError(f"PR 标题禁止包含平台自动关单关键词（命中 {hit_title!r}），请改用 `Loop: <仓#号>` 引用需求")
    hit_body = find_pr_auto_close_match(body)
    if hit_body is not None:
        raise ValueError(f"PR 正文禁止包含平台自动关单关键词（命中 {hit_body!r}），请改用 `Loop: <仓#号>` 引用需求")


def validate_create_mainline_pr_args(
    *,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str = "",
) -> None:
    """Enforce local safety invariants at the independent Forge.create_mainline_pr boundary."""
    if not is_valid_git_branch_name(head_branch) or not head_branch.startswith("loop/"):
        raise ValueError(f"create_mainline_pr head_branch 必须为合法的 loop/* 基线分支名，收到：{head_branch!r}")
    if not is_valid_git_branch_name(base_branch) or base_branch.startswith("loop/"):
        raise ValueError(f"create_mainline_pr base_branch 必须为合法的非 loop/* 主干分支名，收到：{base_branch!r}")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("create_mainline_pr title 不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in title):
        raise ValueError("create_mainline_pr title 不能包含换行或控制字符")
    if not isinstance(body, str):
        raise ValueError("create_mainline_pr body 必须是字符串")
    if "\x00" in body:
        raise ValueError("create_mainline_pr body 不能包含 NUL 控制字符")
    hit_title = find_pr_auto_close_match(title)
    if hit_title is not None:
        raise ValueError(f"PR 标题禁止包含平台自动关单关键词（命中 {hit_title!r}），请改用 `Loop: <仓#号>` 引用需求")
    hit_body = find_pr_auto_close_match(body)
    if hit_body is not None:
        raise ValueError(f"PR 正文禁止包含平台自动关单关键词（命中 {hit_body!r}），请改用 `Loop: <仓#号>` 引用需求")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_issue_ref(issue_ref: str) -> tuple[str, int]:
    if "#" not in issue_ref:
        raise ValueError(f"invalid issue ref (expected <repo>#<number>): {issue_ref}")
    repo, num_str = issue_ref.rsplit("#", 1)
    if not repo or not num_str.isdecimal():
        raise ValueError(f"invalid issue ref (expected <repo>#<number>): {issue_ref}")
    return repo, int(num_str)


def merge_issue_owner(
    issue_ref: str, resolver: Callable[[str], str | None] | None, fallback: str,
) -> str:
    if resolver is None:
        return fallback
    owner = resolver(issue_ref)
    if not owner:
        raise ForgeAuthError(f"需求 {issue_ref} 未配置 owner，拒绝合并（B7）")
    return owner


def format_issue_ref(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def parse_fq_key(fq_key: str) -> tuple[str, str]:
    """5.1 & 5.2 I6: Parse fully-qualified key `<repo>#<num>:<local_key>`."""
    if not isinstance(fq_key, str) or ":" not in fq_key:
        raise ValueError(f"必须使用全限定 key（<仓>#<号>:<记录 key>），收到：{fq_key!r}")
    issue_ref, local_key = fq_key.split(":", 1)
    if not local_key or not local_key.strip():
        raise ValueError(f"全限定 key 缺少记录 key 部分：{fq_key!r}")
    try:
        parse_issue_ref(issue_ref)
    except ValueError as exc:
        raise ValueError(f"必须使用全限定 key（<仓>#<号>:<记录 key>），收到：{fq_key!r}") from exc
    return issue_ref, local_key


def format_fq_key(issue_ref: str, local_key: str) -> str:
    return f"{issue_ref}:{local_key}"


def issue_assignees(issue: dict[str, Any]) -> list[str]:
    """Return normalized assignee list supporting both 'assignees' and legacy 'assignee'."""
    raw = issue.get("assignees")
    if isinstance(raw, list):
        return [str(a) for a in raw if a]
    single = issue.get("assignee")
    return [single] if isinstance(single, str) and single else []


def issue_visible_to_owner(issue: dict[str, Any], owner: str) -> bool:
    """5.2 #6: 只看 assignee 包含本人、带 loop 标签、还没打 loop:已结束 的 issue。"""
    if owner not in issue_assignees(issue):
        return False
    labels = set(issue.get("labels", []))
    return "loop" in labels and "loop:已结束" not in labels


def is_owned_loop_issue(issue: dict[str, Any], owner: str) -> bool:
    """Return True if `issue` has label 'loop' and lists `owner` among its assignees."""
    return owner in issue_assignees(issue) and "loop" in set(issue.get("labels", []))


@contextmanager
def readonly_forge_guard(forge: Any) -> Iterator[None]:
    """Temporarily enable `forge.read_only = True` if supported, restoring previous value on exit."""
    has_flag = hasattr(forge, "read_only")
    prev = getattr(forge, "read_only", False)
    if has_flag:
        setattr(forge, "read_only", True)
    try:
        yield
    finally:
        if has_flag:
            setattr(forge, "read_only", prev)


def extract_pr_repo(pr_id: str) -> str:
    """Extract repository prefix from a repo-qualified PR/MR identifier, or return ''."""
    if _GITHUB_PR_ID_RE.match(pr_id):
        return pr_id.rsplit("#", 1)[0]
    if _GITLAB_MR_ID_RE.match(pr_id):
        return pr_id.rsplit("!", 1)[0]
    return ""


def pr_identity(repo: str, pr_id: str) -> tuple[str, str]:
    """Return canonical `(repo, pr_id)` tuple for deduplication and single-PR alias matching."""
    resolved_repo = repo or extract_pr_repo(pr_id)
    return (resolved_repo, pr_id)


class ForgeError(RuntimeError):
    """Base error for all Git hosting platform operations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "forge_error",
        retryable: bool = False,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.cause = cause


class ForgeNotFoundError(ForgeError, KeyError):
    """Resource (issue / comment / PR) not found. Inherits KeyError for existing unit test compatibility."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        ForgeError.__init__(self, message, code="not_found", retryable=False, cause=cause)

    def __str__(self) -> str:
        return BaseException.__str__(self)


class ForgeAuthError(ForgeError):
    """True 401/403 authentication or permission denial (NOT 403 secondary rate limit)."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        super().__init__(message, code="auth_error", retryable=False, cause=cause)


class ForgeAuthorMismatchError(ForgeAuthError):
    """Post-write author mismatch after a comment/note already landed on the platform (B7)."""

    def __init__(
        self,
        message: str,
        *,
        landed_comment_id: int | None = None,
        expected_author: str = "",
        actual_author: str = "",
        cause: Exception | None = None,
    ) -> None:
        ForgeError.__init__(self, message, code="author_mismatch", retryable=False, cause=cause)
        if isinstance(landed_comment_id, bool):
            raise TypeError("landed_comment_id must be int or None, not bool")
        self.landed_comment_id: int | None = (
            int(landed_comment_id) if landed_comment_id is not None else None
        )
        self.expected_author = expected_author
        self.actual_author = actual_author


class ForgeRateLimitError(ForgeError):
    """429 or 403 secondary rate limit (retryable; real adapters separate from auth 403)."""

    def __init__(
        self,
        message: str,
        *,
        cause: Exception | None = None,
        sent: bool | None = None,
    ) -> None:
        super().__init__(message, code="rate_limit", retryable=True, cause=cause)
        self.sent = sent


class ForgeNetworkError(ForgeError):
    """Transient transport / connection / timeout failure (retryable).

    - `sent=False`: confirmed connection-stage failure before request left client.
    - `sent=True` or `sent=None`: failure after sending request or response timeout.
    """

    def __init__(
        self,
        message: str,
        *,
        sent: bool | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message, code="network_error", retryable=True, cause=cause)
        self.sent = sent


class ForgeConflictError(ForgeError):
    """Non-retryable state conflict (head/base drift, merge conflict, branch protection)."""

    def __init__(self, message: str, *, cause: Exception | None = None) -> None:
        super().__init__(message, code="conflict", retryable=False, cause=cause)


TestMerge = AbstractContextManager[Callable[[], str | None]]


def validate_test_merge(source: str, target: str, sha: str) -> None:
    validate_baseline_branch(source)
    if not is_full_commit_sha(sha) or not is_valid_git_branch_name(target) or target.lower().startswith(("loop/", "loopwork/")):
        raise ValueError("测试合入必须指定精确基线提交及合法测试分支")


MergeStatus = Literal[
    "merged",
    "head_mismatch",
    "pr_mismatch",
    "base_mismatch",
    "rejected_auto_merge_or_queue",
    "queued_or_deferred",
    "unknown_outcome",
    "not_found",
    "not_open",
    "conflict",
    "failed",
]


@dataclass(frozen=True)
class MergeResult:
    merged: bool
    status: MergeStatus
    pr_id: str
    repo: str = ""
    head: str = ""
    base_branch: str = ""
    detail: str = ""
    landed_sha: str = ""
    baseline_tip_sha: str = ""
    merge_method: str = ""
    merged_at: str = ""
    merge_state: str = ""
    conflict_files: tuple[str, ...] = ()


ClosePrStatus = Literal["closed", "already_closed", "already_merged", "not_found"]


@dataclass(frozen=True)
class ClosePrResult:
    closed: bool
    status: ClosePrStatus
    pr_id: str = ""
    repo: str = ""
    detail: str = ""


def utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def issue_since(state: str, updated_since: str | None) -> str | None:
    if state not in ("open", "closed", "all"):
        raise ValueError("state 必须为 open、closed 或 all")
    if updated_since is None:
        return None
    dt = utc_timestamp(updated_since)
    if dt is None:
        raise ValueError("updated_since 必须为带时区的 ISO-8601 时间")
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class BaselineBranchResult:
    ref: str
    sha: str
    created: bool

    def __post_init__(self) -> None:
        if not is_full_commit_sha(self.sha) or self.sha != self.sha.lower():
            raise ForgeNetworkError(f"remote_query_failed: {self.ref} 返回无效提交号")


CiDisposition = Literal[
    "protected_no_pipeline_forbidden", "running_or_queued", "awaiting_first_report",
    "status_unverifiable", "deterministic_non_pass", "passed_or_exempt",
]


@dataclass(frozen=True)
class PrCiVerdict:
    ok: bool
    reason: str | None
    detail: str
    disposition: CiDisposition
    head: str = ""
    branch_protected: bool | None = None
    has_required_ci_policy: bool = False
    head_event_at: str | None = None
    manual_merge_guidance: str = ""


def ci_verdict(
    pr: dict[str, Any], result: tuple[bool, str | None, str], *,
    protected: bool | None, required: bool, no_pipeline: bool = False, unverifiable: bool = False,
) -> PrCiVerdict:
    ok, reason, detail = result
    head = str(pr.get("head") or "")
    event = pr.get("head_event_at") if pr.get("head_event_sha") == head else None
    guidance = ""
    disposition: CiDisposition
    if unverifiable:
        disposition = "status_unverifiable"
    elif ok:
        disposition = "passed_or_exempt"
    elif reason == CI_PENDING_REASON:
        disposition = "running_or_queued"
    elif no_pipeline and (required or protected is False):
        disposition = "awaiting_first_report"
    elif no_pipeline and protected:
        disposition = "protected_no_pipeline_forbidden"
    else:
        disposition = "deterministic_non_pass"
    if protected and disposition in {"protected_no_pipeline_forbidden", "awaiting_first_report"}:
        guidance = f"{pr.get('pr')} 目标分支受保护，当前提交无流水线，禁止自动合并。请触发 CI 或按仓库规则人工合入。"
    return PrCiVerdict(ok, reason, detail, disposition, head, protected, required, event, guidance)


class ForgeCompatibility:
    def list_loop_issues(
        self: Forge, repos: Sequence[str], owner: str, *, include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        return self.list_loop_issues_by_state(
            repos, owner, include_ended=include_ended, include_comments=include_comments,
        )

    def ensure_baseline_branch(self: Forge, repo: str, branch: str, *, base_branch: str | None = None) -> bool:
        return self.ensure_baseline_branch_result(repo, branch, base_branch=base_branch).created

    def check_pr_required_ci(
        self: Forge,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> tuple[bool, str | None, str]:
        verdict = self.check_pr_required_ci_verdict(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id, allow_no_ci=allow_no_ci,
        )
        return verdict.ok, verdict.reason, verdict.detail


@runtime_checkable
class Forge(Protocol):
    """Platform-agnostic Git issue / comment / PR contract shared by FakeForge, gh, and glab."""

    self_hydrated_prs: bool

    def refresh(self) -> None: ...

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        assignee: str,
        labels: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        """Fetch issue metadata AND all paginated comments in ascending chronological order."""
        ...

    def list_loop_issues_by_state(
        self, repos: Sequence[str], owner: str, *, state: str = "all", updated_since: str | None = None,
        include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]: ...

    def list_loop_issues(
        self,
        repos: Sequence[str],
        owner: str,
        *,
        include_ended: bool = False,
        include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        """Scan open and closed issues across repos with assignee=owner and label 'loop' (excluding 'loop:已结束' unless `include_ended=True`).

        Multi-repo backends use each registered repository's owner, skipping cross-platform
        or cross-host targets without one. Single-platform adapters use the supplied owner.
        When `include_comments=False`, adapters may return issue metadata only (`comments=[]` with `comments_count` / `updated_at` when available)
        without fetching per-issue comment lists.
        """
        ...

    def add_comment(
        self,
        issue_ref: str,
        body: str,
        *,
        author: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Append comment preserving `<!-- loop:v1 ... -->` verbatim."""
        ...

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        """In-place refresh ONLY for the single derived `ledger` comment."""
        ...

    def update_issue(
        self,
        issue_ref: str,
        *,
        body: str | None = None,
        labels: Sequence[str] | None = None,
        state: str | None = None,
        closed_at: str | None = None,
        assignees: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    def find_prs(
        self,
        repo: str,
        *,
        head_branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
        state: Literal["open", "closed", "merged", "all"] = "all",
    ) -> list[dict[str, Any]]: ...

    def merge_branch_to_test(
        self, repo: str, *, source_branch: str, test_branch: str, expected_source_sha: str,
    ) -> TestMerge:
        """Prepare without pushing. The yielded operation pushes once or returns None if already included."""
        ...

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        ...

    def ensure_baseline_branch_result(
        self, repo: str, branch: str, *, base_branch: str | None = None,
    ) -> BaselineBranchResult: ...

    def ensure_baseline_branch(self, repo: str, branch: str, *, base_branch: str | None = None) -> bool:
        """Create a missing Loop branch from the selected or default branch tip. Report whether a write landed."""
        ...

    def create_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
    ) -> dict[str, Any]: ...

    def get_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        base_branch: str | None = None,
        pr_id: str | None = None,
    ) -> dict[str, Any] | None: ...

    def check_pr_required_ci_verdict(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> PrCiVerdict: ...

    def check_pr_required_ci(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> tuple[bool, str | None, str]: ...

    def create_mainline_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]: ...

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]: ...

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
    ) -> MergeResult: ...

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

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
    ) -> MergeResult: ...

    def is_pr_merged(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        pr_id: str | None = None,
    ) -> bool: ...

    def close_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        repo: str | None = None,
        pr_id: str | None = None,
        branch: str | None = None,
        reason: str = "",
    ) -> ClosePrResult: ...

    def carry_over_pr(
        self,
        issue_ref: str,
        from_ua_key: str,
        to_ua_key: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any] | None: ...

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
        """Read-only baseline integrity check from immutable `anchor_sha...(target_ref or baseline_branch)`."""
        ...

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
        """Read-only verification that `baseline_branch` landed on the selected release branch."""
        ...


@dataclass(frozen=True)
class HostSessionSnapshot:
    trusted: bool
    sessions: dict[str, dict[str, Any]]
    error: str = ""
    updated_at: str | None = None
    management_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    expired: bool = False


@runtime_checkable
class HostSessionStore(Protocol):
    """Local host AI session registry (5.4 H6 query & H9 terminate), decoupled from Git Forge."""

    def refresh(self) -> None: ...

    def query_sessions(self) -> HostSessionSnapshot:
        """H6: Distinguish trusted empty snapshot from unavailable/error."""
        ...

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None: ...

    def is_session_running_on_host(self, fq_brief_key: str) -> bool: ...

    def terminate_session(self, fq_brief_key: str) -> bool: ...


class UnavailableHostSessionStore:
    """Fail-closed HostSessionStore for real forge backends without a local host session registry."""

    def __init__(self, error: str = "host session store unavailable for real forge backend") -> None:
        self._error = error

    def refresh(self) -> None:
        return None

    def query_sessions(self) -> HostSessionSnapshot:
        return HostSessionSnapshot(trusted=False, sessions={}, error=self._error)

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        return None

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        return False

    def terminate_session(self, fq_brief_key: str) -> bool:
        return False
