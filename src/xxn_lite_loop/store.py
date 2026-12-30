"""Local JSON fake Git hosting platform implementing Forge and HostSessionStore."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import nullcontext
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence

from .config_schema import _owner_for_entry, resolve_repo_owner
from .forge import (
    BaselineBranchResult, ForgeCompatibility, PrCiVerdict, ci_verdict, issue_since, utc_timestamp,
    TestMerge,
    is_full_commit_sha, is_valid_git_branch_name, resolve_mainline_branch,
    ALLOW_NO_CI_DETAIL_MARKER, AMBIGUOUS_PR_ERROR, CI_PENDING_REASON, ClosePrResult, ForgeAuthError, ForgeAuthorMismatchError,
    ForgeConflictError, ForgeError, ForgeNetworkError, ForgeNotFoundError,
    ForgeRateLimitError, HostSessionSnapshot, MergeResult, MergeStatus,
    extract_pr_repo, find_pr_auto_close_match, format_fq_key, format_issue_ref, is_owned_loop_issue,
    issue_visible_to_owner, now_iso, parse_fq_key, parse_issue_ref, pr_identity,
    validate_test_merge, validate_baseline_branch, validate_create_mainline_pr_args, validate_create_pr_args,
)
from .forge_http import is_loop_label
from .forge_merge import classify_mainline_pr_merge_state, lookup_repo_config, make_merge_result, required_ci_names

_OPTIONAL_PR_FLAGS = (
    "merge_no_effect", "close_fail", "lookup_fail",
    "merge_queued", "merge_rejected_queue", "merge_unknown_outcome", "is_fork",
)
_PR_DEFAULTS: tuple[tuple[str, Any], ...] = (
    ("head_branch", ""), ("base_branch", ""), ("merged_at", None),
    ("draft", False), ("conflict", False), ("altered", False),
    ("auto_merge", False), ("queued", False), ("url", ""), ("body", ""),
)


def comment_url(repo: str, number: int, comment_id: int) -> str:
    return f"https://fake.git/{repo}/issues/{number}#issuecomment-{comment_id}"


def _default_session(*, state: str = "running", exit_reason: str | None = None) -> dict[str, Any]:
    return {"state": state, "stop_fail": False, "turns": 0, "context_pct": 0, "exit_reason": exit_reason}


_FAKE_CI_PENDING: frozenset[str] = frozenset({"pending", "running", "in_progress", "queued"})
_FAKE_CI_MISSING: frozenset[Any] = frozenset({None, "", "missing"})


def _fake_branch_protection(repo: Mapping[str, Any], branch: str) -> bool | None:
    rules = repo.get("protected_branches", [])
    if not branch or repo.get("protection_unverifiable") or not isinstance(rules, list):
        return None
    for rule in rules:
        pattern = rule.get("name") if isinstance(rule, Mapping) else rule
        if not isinstance(pattern, str) or not pattern:
            return None
        if fnmatchcase(branch, pattern):
            return True
    protected = repo.get("branch_protected")
    return protected if isinstance(protected, bool) else None


def _fake_pr_has_other_pending(pr: dict[str, Any]) -> bool:
    ci_val = pr.get("ci")
    if isinstance(ci_val, str) and ci_val.strip().lower() in _FAKE_CI_PENDING:
        return True
    for field in ("other_checks", "checks"):
        raw = pr.get(field)
        if isinstance(raw, dict):
            if any(isinstance(v, str) and v.strip().lower() in _FAKE_CI_PENDING for v in raw.values()):
                return True
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip().lower() in _FAKE_CI_PENDING:
                    return True
                if isinstance(item, dict):
                    st = str(item.get("status") or item.get("state") or "").strip().lower()
                    if st in _FAKE_CI_PENDING:
                        return True
    return False


def _copy_pr(entry: dict[str, Any], *, default_repo: str = "") -> dict[str, Any]:
    copied = dict(entry)
    for map_field in ("required_ci", "other_checks", "checks"):
        if isinstance(entry.get(map_field), dict):
            copied[map_field] = dict(entry[map_field])
    if isinstance(entry.get("conflict_files"), list):
        copied["conflict_files"] = [str(f) for f in entry["conflict_files"] if isinstance(f, str) and f.strip()]
    if not copied.get("repo"):
        copied["repo"] = extract_pr_repo(str(copied.get("pr") or "")) or default_repo
    copied.setdefault("merged", copied.get("state") == "merged")
    for key, default in _PR_DEFAULTS:
        copied.setdefault(key, default)
    copied.setdefault("behind", False)
    if "merge_state" not in copied:
        if copied.get("conflict") is True:
            copied["merge_state"] = "conflict"
            copied["behind"] = False
        elif copied.get("behind") is True:
            copied["merge_state"] = "behind"
        elif "mergeable" in copied and copied.get("mergeable") is None and copied.get("state") == "open":
            copied["merge_state"] = "unknown"
        else:
            copied["merge_state"] = "clean"
    return copied


def _copy_pr_for_list(entry: dict[str, Any], *, default_repo: str = "") -> dict[str, Any]:
    copied = _copy_pr(entry, default_repo=default_repo)
    if entry.get("list_omits_merge_state") is True:
        copied["conflict"] = False
        copied["behind"] = False
        copied["merge_state"] = "unknown"
        copied["mergeable"] = None
        copied.pop("conflict_files", None)
    return copied


def _build_pr_entry(
    *,
    repo: str,
    pr_id: str,
    head: str,
    state: str = "open",
    head_branch: str = "",
    base_branch: str = "",
    required_ci: dict[str, str | None] | None = None,
    ci: str | None = None,
    ci_head: str | None = None,
    other_checks: dict[str, str | None] | list[Any] | None = None,
    checks: dict[str, str | None] | list[Any] | None = None,
    conflict: bool = False,
    draft: bool = False,
    altered: bool = False,
    auto_merge: bool = False,
    queued: bool = False,
    merged_at: str | None = None,
    url: str | None = None,
    body: str = "",
    title: str | None = None,
    error: str | None = None,
    detail: str | None = None,
    merge_base_override: str | None = None,
    merge_commit_sha: str | None = None,
    squash_commit_sha: str | None = None,
    landed_sha: str | None = None,
    baseline_tip_sha: str | None = None,
    squash: bool | None = None,
    same_repo: bool | None = None,
    after_comment_id: int | None = None,
    flags: dict[str, Any] | None = None,
    created_at: str | None = None,
    head_event_at: str | None = None,
    head_event_sha: str | None = None,
    updated_at: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "repo": repo, "pr": pr_id, "head": head,
        "created_at": created_at, "head_event_at": head_event_at, "head_event_sha": head_event_sha,
        "updated_at": updated_at,
        "head_branch": head_branch, "base_branch": base_branch,
        "state": state, "merged": state == "merged",
        "merged_at": merged_at or (now_iso() if state == "merged" else None),
        "conflict": conflict, "draft": draft, "altered": altered,
        "auto_merge": auto_merge, "queued": queued,
        "url": url or f"https://fake.git/{repo}/pull/{pr_id}",
        "body": body,
    }
    if title is not None:
        entry["title"] = title
    if required_ci is not None:
        entry["required_ci"] = dict(required_ci)
    if other_checks is not None:
        entry["other_checks"] = dict(other_checks) if isinstance(other_checks, dict) else list(other_checks)
    if checks is not None:
        entry["checks"] = dict(checks) if isinstance(checks, dict) else list(checks)
    for opt_k, opt_v in (
        ("ci", ci), ("ci_head", ci_head), ("error", error), ("detail", detail), ("merge_base_override", merge_base_override),
        ("merge_commit_sha", merge_commit_sha), ("squash_commit_sha", squash_commit_sha),
        ("landed_sha", landed_sha), ("baseline_tip_sha", baseline_tip_sha),
        ("squash", squash), ("same_repo", same_repo), ("after_comment_id", after_comment_id),
    ):
        if opt_v is not None:
            entry[opt_k] = opt_v
    for flag_name in _OPTIONAL_PR_FLAGS:
        if (flags or {}).get(flag_name):
            entry[flag_name] = flags[flag_name]  # type: ignore[index]
    return entry


def _build_fault_error(rule: dict[str, Any], *, landed_comment_id: int | None = None) -> ForgeError:
    err_kind = str(rule.get("error") or "forge_error")
    message = str(rule.get("message") or f"injected {err_kind} fault on {rule.get('op', 'unknown')}")
    sent = rule.get("sent")
    if err_kind == "network":
        return ForgeNetworkError(message, sent=sent)
    if err_kind == "rate_limit":
        return ForgeRateLimitError(message, sent=sent)
    if err_kind == "author_mismatch":
        cid = rule.get("landed_comment_id") if rule.get("landed_comment_id") is not None else landed_comment_id
        return ForgeAuthorMismatchError(message, landed_comment_id=cid, expected_author=str(rule.get("expected_author") or ""), actual_author=str(rule.get("actual_author") or ""))
    simple: dict[str, type[ForgeError]] = {
        "auth": ForgeAuthError,
        "conflict": ForgeConflictError,
        "not_found": ForgeNotFoundError,
    }
    if err_kind in simple:
        return simple[err_kind](message)
    return ForgeError(message, code=str(rule.get("code") or err_kind), retryable=bool(rule.get("retryable", False)))


class FakeForge(ForgeCompatibility):
    """File-backed fake GitHub/GitLab issue, PR, and local host session store."""

    self_hydrated_prs: bool = True

    def __init__(
        self, path: str | Path, *, default_author: str = "", read_only: bool = False,
        repos_config: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.repos_config = repos_config or {}
        self.owner_config: Mapping[str, Any] | None = None
        self.path = Path(path)
        self.default_author = default_author
        self.read_only = bool(read_only)
        self.reload()

    def refresh(self) -> None:
        self.reload()

    def local_fallback_dir(self) -> Path:
        """Return this test-double's backing directory for POSIX Windows-path simulation fallback."""
        return self.path.parent

    def reload(self) -> None:
        if self.path.exists():
            self.data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            if "sessions" not in self.data:
                self.data["sessions"] = {}
        else:
            self.data = {"next_comment_id": 1, "repos": {}, "sessions": {}}

    def save(self) -> None:
        if self.read_only:
            raise RuntimeError("只读模拟账本不能写入磁盘")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------
    # Declarative fault injection (test double only)
    # ------------------------------------------------------------------

    def inject_fault(
        self, op: str, *, error: str = "network", sent: bool | None = None, message: str = "",
        persist_before_raise: bool = False, match_key: str | None = None,
        match_issue: str | None = None, after_calls: int = 0, remaining: int = 1,
        expected_author: str | None = None, actual_author: str | None = None,
        landed_comment_id: int | None = None,
    ) -> dict[str, Any]:
        rule: dict[str, Any] = {
            "op": op, "error": error, "sent": sent, "message": message,
            "persist_before_raise": persist_before_raise, "after_calls": after_calls, "remaining": remaining,
        }
        for opt_k, opt_v in (("match_key", match_key), ("match_issue", match_issue), ("expected_author", expected_author), ("actual_author", actual_author), ("landed_comment_id", landed_comment_id)):
            if opt_v is not None:
                rule[opt_k] = opt_v
        self.data.setdefault("faults", []).append(rule)
        self.save()
        return dict(rule)

    def clear_faults(self) -> None:
        if "faults" in self.data:
            self.data.pop("faults", None)
            self.save()

    def _consume_fault(self, op: str, *, issue_ref: str = "", target: str = "") -> dict[str, Any] | None:
        faults = self.data.get("faults")
        if not isinstance(faults, list) or not faults:
            return None
        for rule in faults:
            if not isinstance(rule, dict) or rule.get("op") != op:
                continue
            remaining = int(rule.get("remaining", 1))
            if remaining == 0:
                continue
            if rule.get("match_issue") is not None and rule.get("match_issue") != issue_ref:
                continue
            if rule.get("match_key") is not None and str(rule.get("match_key")) not in target:
                continue
            after_calls = int(rule.get("after_calls", 0))
            if after_calls > 0:
                if not self.read_only:
                    rule["after_calls"] = after_calls - 1
                    self.save()
                continue
            if not self.read_only:
                if remaining > 0:
                    rule["remaining"] = remaining - 1
                self.save()
            return dict(rule)
        return None

    def _raise_if_fault(self, op: str, *, issue_ref: str = "", target: str = "") -> None:
        fault = self._consume_fault(op, issue_ref=issue_ref, target=target)
        if fault:
            raise _build_fault_error(fault)

    # ------------------------------------------------------------------
    # Issue & comment operations (Forge Protocol)
    # ------------------------------------------------------------------

    def _ensure_repo(self, repo: str) -> dict[str, Any]:
        return self.data["repos"].setdefault(repo, {"next_issue_number": 1, "issues": {}})

    def _get_issue_raw(self, issue_ref: str) -> dict[str, Any]:
        repo, num = parse_issue_ref(issue_ref)
        repo_obj = self.data["repos"].get(repo)
        if not repo_obj or str(num) not in repo_obj["issues"]:
            raise ForgeNotFoundError(f"issue not found: {issue_ref}")
        return repo_obj["issues"][str(num)]

    def create_issue(
        self, repo: str, title: str, body: str, assignee: str, labels: Sequence[str] | None = None
    ) -> dict[str, Any]:
        fault = self._consume_fault("create_issue", target=f"{repo}:{title}")
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        repo_obj = self._ensure_repo(repo)
        num = repo_obj["next_issue_number"]
        repo_obj["next_issue_number"] = num + 1
        now_ts = now_iso()
        issue = {
            "repo": repo, "number": num, "ref": format_issue_ref(repo, num),
            "title": title, "body": body, "assignee": assignee,
            "assignees": [assignee] if assignee else [],
            "labels": sorted(set(labels or [])),
            "state": "open", "closed_at": None, "updated_at": now_ts,
            "merged_prs": {}, "prs": {}, "comments": [],
        }
        repo_obj["issues"][str(num)] = issue
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return issue

    @staticmethod
    def _ensure_comments_sorted(issue: dict[str, Any]) -> dict[str, Any]:
        comments = issue.get("comments")
        if isinstance(comments, list) and len(comments) > 1:
            ids = [int(c.get("id", 0)) for c in comments]
            if ids != sorted(ids):
                comments.sort(key=lambda c: int(c.get("id", 0)))
        return issue

    @classmethod
    def _sanitize_issue_snapshot(cls, issue: dict[str, Any]) -> dict[str, Any]:
        cls._ensure_comments_sorted(issue)
        prs = issue.get("prs")
        if isinstance(prs, dict) and any(isinstance(v, dict) and v.get("is_fork") is True for v in prs.values()):
            filtered_prs = {k: v for k, v in prs.items() if not (isinstance(v, dict) and v.get("is_fork") is True)}
            return {**issue, "prs": filtered_prs}
        return issue

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        self._raise_if_fault("get_issue", issue_ref=issue_ref, target=issue_ref)
        return self._sanitize_issue_snapshot(self._get_issue_raw(issue_ref))

    def list_loop_issues_by_state(
        self, repos: Sequence[str], owner: str, *, state: str = "all", updated_since: str | None = None,
        include_ended: bool = False, include_comments: bool = True,
    ) -> list[dict[str, Any]]:
        since = issue_since(state, updated_since)
        self._raise_if_fault("list_loop_issues", target=",".join(repos))
        cutoff = utc_timestamp(since)
        matches = is_owned_loop_issue if include_ended else issue_visible_to_owner
        stored = {name.casefold(): name for name in self.data["repos"]}
        matched = []
        for repo in repos:
            if self.owner_config is None:
                entry = lookup_repo_config(self.repos_config, repo)
                target_owner = _owner_for_entry({"owner": owner}, {}, entry)
            else:
                target_owner = resolve_repo_owner(self.owner_config, repo)
            if target_owner:
                issues = self.list_all_issues([stored.get(repo.casefold(), repo)])
                for issue in issues:
                    if state != "all" and issue.get("state") != state:
                        continue
                    if cutoff is not None:
                        updated = utc_timestamp(issue.get("updated_at"))
                        if updated is not None and updated < cutoff:
                            continue
                    if matches(issue, target_owner):
                        matched.append(issue)
        if include_comments:
            return matched
        out: list[dict[str, Any]] = []
        for iss in matched:
            comments = iss.get("comments") if isinstance(iss.get("comments"), list) else []
            meta = dict(iss)
            meta["comments"] = []
            meta["comments_count"] = len(comments)
            out.append(meta)
        return out

    def list_all_issues(self, repos: Sequence[str]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for repo in repos:
            repo_obj = self.data["repos"].get(repo)
            if repo_obj:
                for num_str in sorted(repo_obj["issues"].keys(), key=int):
                    result.append(self._sanitize_issue_snapshot(repo_obj["issues"][num_str]))
        return result

    def add_comment(
        self,
        issue_ref: str,
        body: str,
        legacy_body: str | None = None,
        created_at: str | None = None,
        *,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Append comment supporting both Forge Protocol `(issue_ref, body, *, author, created_at)`
        and legacy `(issue_ref, author, body, created_at=None)` calls."""
        if legacy_body is not None:
            if author is not None:
                raise TypeError("cannot pass both legacy positional (author, body) and keyword author")
            actual_author, actual_body = body, legacy_body
        else:
            actual_author, actual_body = author, body

        issue = self._get_issue_raw(issue_ref)
        if actual_author is None:
            actual_author = self.default_author or str(issue.get("assignee") or "")

        fault = self._consume_fault("add_comment", issue_ref=issue_ref, target=actual_body)
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)

        cid = self.data["next_comment_id"]
        self.data["next_comment_id"] = cid + 1
        persisted_author = str(fault.get("actual_author") or actual_author) if (fault and fault.get("error") == "author_mismatch" and fault.get("persist_before_raise")) else actual_author
        comment = {
            "id": cid,
            "author": persisted_author,
            "body": actual_body,
            "created_at": created_at or now_iso(),
            "url": comment_url(issue["repo"], issue["number"], cid),
        }
        issue["comments"].append(comment)
        previous = utc_timestamp(issue.get("updated_at"))
        current = utc_timestamp(comment["created_at"])
        if previous is None or (current is not None and current > previous):
            issue["updated_at"] = comment["created_at"]
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault, landed_comment_id=cid)
        return comment

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        issue = self._get_issue_raw(issue_ref)
        fault = self._consume_fault("update_comment", issue_ref=issue_ref, target=str(comment_id))
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        for comment in issue["comments"]:
            if comment["id"] == comment_id:
                comment["body"] = body
                comment["updated_at"] = now_iso()
                issue["updated_at"] = comment["updated_at"]
                self.save()
                if fault and fault.get("persist_before_raise"):
                    raise _build_fault_error(fault)
                return comment
        raise ForgeNotFoundError(f"comment {comment_id} not found on {issue_ref}")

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
        issue = self._get_issue_raw(issue_ref)
        fault = self._consume_fault("update_issue", issue_ref=issue_ref, target=issue_ref)
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        if body is not None:
            issue["body"] = body
        if labels is not None:
            issue["labels"] = sorted({lb for lb in issue.get("labels", []) if not is_loop_label(lb)} | {lb for lb in labels if is_loop_label(lb)})
        if state is not None:
            if state not in ("open", "closed"):
                raise ValueError(f"invalid issue state: {state}")
            prev_state = issue.get("state")
            issue["state"] = state
            if state == "closed":
                if closed_at is not None:
                    issue["closed_at"] = closed_at
                elif prev_state != "closed" or not issue.get("closed_at"):
                    issue["closed_at"] = now_iso()
            else:
                issue["closed_at"] = None
        elif closed_at is not None:
            issue["closed_at"] = closed_at
        if assignees is not None:
            issue["assignees"] = list(assignees)
            issue["assignee"] = assignees[0] if assignees else ""
        issue["updated_at"] = now_iso()
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return issue

    # ------------------------------------------------------------------
    # PR operations (repo-qualified identity, alias sync, atomic merge)
    # ------------------------------------------------------------------

    def _entry_repo(self, entry: dict[str, Any], default_repo: str) -> str:
        raw_repo = entry.get("repo")
        if isinstance(raw_repo, str) and raw_repo:
            return raw_repo
        return extract_pr_repo(str(entry.get("pr") or "")) or default_repo

    def _iter_issue_and_repo_prs(
        self, issue: dict[str, Any], target_repo: str
    ) -> Iterator[tuple[dict[str, Any], str]]:
        for entry in (issue.get("prs") or {}).values():
            if isinstance(entry, dict):
                yield entry, self._entry_repo(entry, issue["repo"])
        repo_obj = self.data["repos"].get(target_repo)
        if isinstance(repo_obj, dict):
            for entry in repo_obj.get("extra_prs") or []:
                if isinstance(entry, dict):
                    yield entry, self._entry_repo(entry, target_repo)

    def _all_pr_entries_for_id(self, issue: dict[str, Any], target_repo: str, target_pr_id: str) -> list[dict[str, Any]]:
        target_id = pr_identity(target_repo, target_pr_id)
        return [
            entry
            for entry, entry_repo in self._iter_issue_and_repo_prs(issue, target_repo)
            if pr_identity(entry_repo, str(entry.get("pr") or "")) == target_id
        ]

    def _is_pr_id_in_merged_prs(self, issue: dict[str, Any], target_repo: str, target_pr_id: str) -> bool:
        target_id = pr_identity(target_repo, target_pr_id)
        for info in (issue.get("merged_prs") or {}).values():
            if not isinstance(info, dict) or not info.get("pr"):
                continue
            info_pr = str(info["pr"])
            info_repo = str(info.get("repo") or extract_pr_repo(info_pr) or issue["repo"])
            if pr_identity(info_repo, info_pr) == target_id:
                return True
        return False

    def _sync_pr_aliases(
        self, issue: dict[str, Any], target_repo: str, target_pr_id: str, updater: Callable[[dict[str, Any]], None]
    ) -> None:
        for entry in self._all_pr_entries_for_id(issue, target_repo, target_pr_id):
            updater(entry)

    def _find_pr_entry_by_id(
        self, issue: dict[str, Any], target_repo: str, pr_id: str, *, prefer_ua_key: str | None = None
    ) -> dict[str, Any] | None:
        target_id = pr_identity(target_repo, pr_id)
        prs = issue.get("prs") or {}
        if prefer_ua_key and isinstance(prs.get(prefer_ua_key), dict):
            entry = prs[prefer_ua_key]
            if pr_identity(self._entry_repo(entry, issue["repo"]), str(entry.get("pr") or "")) == target_id:
                return entry
        for entry, entry_repo in self._iter_issue_and_repo_prs(issue, target_repo):
            if pr_identity(entry_repo, str(entry.get("pr") or "")) == target_id:
                return entry
        return None

    def add_repo_pr(self, repo: str, *, pr_id: str, head: str, **kwargs: Any) -> dict[str, Any]:
        """Seed a standalone PR in `repo` (for cross-repo, multi-PR, or reused-branch tests)."""
        flags = {k: kwargs.pop(k) for k in _OPTIONAL_PR_FLAGS if k in kwargs}
        entry = _build_pr_entry(repo=repo, pr_id=pr_id, head=head, flags=flags, **kwargs)
        self._ensure_repo(repo).setdefault("extra_prs", []).append(entry)
        self.save()
        return _copy_pr(entry, default_repo=repo)

    def find_prs(
        self, repo: str, *, head_branch: str | None = None, base_branch: str | None = None,
        pr_id: str | None = None, state: Literal["open", "closed", "merged", "all"] = "all",
    ) -> list[dict[str, Any]]:
        self._raise_if_fault("find_prs", target=f"{repo}:{pr_id or head_branch or ''}")
        seen: dict[tuple[str, str], dict[str, Any]] = {}

        def _consider(entry: dict[str, Any], default_repo: str) -> None:
            if entry.get("is_fork") is True:
                return
            entry_repo = self._entry_repo(entry, default_repo)
            entry_pr = str(entry.get("pr") or "")
            if entry_repo != repo:
                return
            if pr_id is not None and entry_pr != pr_id:
                return
            if head_branch is not None and entry.get("head_branch") != head_branch:
                return
            if base_branch is not None and (entry.get("base_branch") or "") != base_branch:
                return
            if state != "all" and entry.get("state") != state:
                return
            seen.setdefault(
                pr_identity(entry_repo, entry_pr),
                _copy_pr_for_list(entry, default_repo=entry_repo),
            )

        for repo_name, repo_obj in (self.data.get("repos") or {}).items():
            if not isinstance(repo_obj, dict):
                continue
            for issue in (repo_obj.get("issues") or {}).values():
                if isinstance(issue, dict):
                    for entry in (issue.get("prs") or {}).values():
                        if isinstance(entry, dict):
                            _consider(entry, str(issue.get("repo") or repo_name))
            for entry in repo_obj.get("extra_prs") or []:
                if isinstance(entry, dict):
                    _consider(entry, repo_name)
        return list(seen.values())

    def _next_pr_number(self, repo: str, repo_obj: dict[str, Any]) -> int:
        existing_max = 0
        for entry in self.find_prs(repo, state="all"):
            pr_id = str(entry.get("pr") or "")
            sep = "#" if "#" in pr_id else ("!" if "!" in pr_id else "")
            if sep:
                tail = pr_id.rsplit(sep, 1)[-1]
                if tail.isascii() and tail.isdigit():
                    existing_max = max(existing_max, int(tail))
        cur = int(repo_obj.get("next_pr_number") or 1)
        num = max(cur, existing_max + 1, 1)
        repo_obj["next_pr_number"] = num + 1
        return num

    def merge_branch_to_test(
        self, repo: str, *, source_branch: str, test_branch: str, expected_source_sha: str,
    ) -> TestMerge:
        from .baseline_probe import _fake_ancestry_contains

        validate_test_merge(source_branch, test_branch, expected_source_sha)
        if self.get_branch_head(repo, source_branch) != expected_source_sha:
            raise ForgeConflictError(f"{repo} 需求基线已变更")
        target = self.get_branch_head(repo, test_branch)
        if not target:
            raise ForgeNotFoundError(f"{repo} 测试分支 {test_branch} 不存在")
        project = self.data["repos"][repo]
        if _fake_ancestry_contains(project.get("ancestry", {}), target, expected_source_sha):
            return nullcontext(lambda: None)
        sha = hashlib.sha1(f"{repo}:{target}:{expected_source_sha}".encode()).hexdigest()

        def push() -> str:
            self._raise_if_fault("merge_branch_to_test", target=f"{repo}:{test_branch}")
            if self.get_branch_head(repo, test_branch) != target:
                raise ForgeConflictError(f"{repo} 测试分支已变更")
            project.setdefault("ancestry", {})[sha] = [target, expected_source_sha]
            project["branch_heads"][test_branch] = sha
            self.save()
            return sha

        return nullcontext(push)

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        if not is_valid_git_branch_name(branch):
            raise ValueError(f"非法分支 {branch!r}")
        sha = (self.data["repos"].get(repo, {}).get("branch_heads") or {}).get(branch)
        if sha is not None and (not is_full_commit_sha(sha) or sha.lower() != sha):
            raise ForgeNetworkError(f"remote_query_failed: 仓库 {repo} 分支 {branch!r} 提交号无效")
        return sha

    def ensure_baseline_branch_result(
        self, repo: str, branch: str, *, base_branch: str | None = None,
    ) -> BaselineBranchResult:
        validate_baseline_branch(branch)
        self._raise_if_fault("ensure_baseline_branch", target=f"{repo}:{branch}")
        project = self._ensure_repo(repo)
        heads = project.setdefault("branch_heads", {})
        ref = f"refs/heads/{branch}"
        if branch in heads:
            return BaselineBranchResult(ref, heads[branch], False)
        default = project.get("default_branch", "main")
        if base_branch is None:
            sha = heads.get(default) or hashlib.sha1(f"{repo}:{default}".encode("utf-8")).hexdigest()
        else:
            sha = self.get_branch_head(repo, base_branch)
            if not sha:
                raise ForgeNotFoundError(f"仓库 {repo} 起点分支 {base_branch!r} 不存在")
        result = BaselineBranchResult(ref, sha, True)
        heads[branch] = sha
        self.save()
        return result

    def create_pr(
        self,
        repo: str,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str = "",
    ) -> dict[str, Any]:
        if not isinstance(repo, str) or not repo.strip() or repo != repo.strip() or "/" not in repo:
            raise ValueError(f"invalid repo slug for create_pr: {repo!r}")
        validate_create_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        fault = self._consume_fault("create_pr", target=f"{repo}:{head_branch}->{base_branch}")
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)

        existing_open = self.find_prs(repo, head_branch=head_branch, base_branch=base_branch, state="open")
        if existing_open:
            raise ForgeConflictError(f"open PR already exists for {repo} ({head_branch} -> {base_branch})")

        repo_obj = self._ensure_repo(repo)
        num = self._next_pr_number(repo, repo_obj)
        pr_id = f"{repo}#{num}"
        branch_heads = repo_obj.get("branch_heads")
        if isinstance(branch_heads, dict) and isinstance(branch_heads.get(head_branch), str) and branch_heads[head_branch]:
            head_sha = branch_heads[head_branch]
        else:
            head_sha = hashlib.sha1(f"{repo}:{head_branch}:{num}".encode("utf-8")).hexdigest()
        entry = _build_pr_entry(
            repo=repo,
            pr_id=pr_id,
            head=head_sha,
            head_branch=head_branch,
            base_branch=base_branch,
            state="open",
            url=f"https://fake.git/{repo}/pull/{num}",
            body=body,
            title=title.strip(),
        )
        entry["created_at"] = entry["head_event_at"] = now_iso()
        entry["head_event_sha"] = head_sha
        repo_obj.setdefault("extra_prs", []).append(entry)
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return _copy_pr(entry, default_repo=repo)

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
        if not isinstance(repo, str) or not repo.strip() or repo != repo.strip() or "/" not in repo:
            raise ValueError(f"invalid repo slug for create_mainline_pr: {repo!r}")
        validate_create_mainline_pr_args(head_branch=head_branch, base_branch=base_branch, title=title, body=body)
        fault = self._consume_fault("create_mainline_pr", target=f"{repo}:{head_branch}->{base_branch}")
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)

        repo_obj = self._ensure_repo(repo)
        platform_default = str(repo_obj.get("default_branch") or "main")
        default_branch = resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        if base_branch != default_branch:
            raise ForgeConflictError(
                f"模拟账本 create_mainline_pr 目标分支 {base_branch!r} 必须等于默认分支 {default_branch!r}"
            )
        existing_open = self.find_prs(repo, head_branch=head_branch, base_branch=base_branch, state="open")
        if existing_open:
            raise ForgeConflictError(f"open mainline PR already exists for {repo} ({head_branch} -> {base_branch})")

        num = self._next_pr_number(repo, repo_obj)
        pr_id = f"{repo}#{num}"
        branch_heads = repo_obj.get("branch_heads")
        if isinstance(branch_heads, dict) and isinstance(branch_heads.get(head_branch), str) and branch_heads[head_branch]:
            head_sha = branch_heads[head_branch]
        else:
            baselines = repo_obj.get("baselines")
            bl_info = baselines.get(head_branch) if isinstance(baselines, dict) else None
            if isinstance(bl_info, dict) and isinstance(bl_info.get("tip"), str) and bl_info["tip"]:
                head_sha = bl_info["tip"]
            else:
                head_sha = hashlib.sha1(f"{repo}:{head_branch}:{num}".encode("utf-8")).hexdigest()
        extra_kwargs: dict[str, Any] = {}
        seeded_ci = repo_obj.get("mainline_pr_required_ci")
        if isinstance(seeded_ci, dict):
            extra_kwargs["required_ci"] = dict(seeded_ci)
        entry = _build_pr_entry(
            repo=repo,
            pr_id=pr_id,
            head=head_sha,
            head_branch=head_branch,
            base_branch=base_branch,
            state="open",
            url=f"https://fake.git/{repo}/pull/{num}",
            body=body,
            title=title.strip(),
            **extra_kwargs,
        )
        entry["same_repo"] = True
        entry["created_at"] = entry["head_event_at"] = now_iso()
        entry["head_event_sha"] = head_sha
        repo_obj.setdefault("extra_prs", []).append(entry)
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return _copy_pr(entry, default_repo=repo)

    def update_mainline_pr_branch(
        self,
        repo: str,
        pr_id: str,
        *,
        expected_head: str,
        expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(repo, str) or not repo.strip() or repo != repo.strip() or "/" not in repo:
            raise ValueError(f"invalid repo slug for update_mainline_pr_branch: {repo!r}")
        clean_head = (expected_head or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", clean_head):
            raise ValueError(f"expected_head 必须为 40 位完整提交号，收到 {expected_head!r}")
        clean_base = (expected_base_branch or "").strip()
        if not clean_base or clean_base.startswith("loop/"):
            raise ValueError(f"expected_base_branch 必须为非 loop/* 默认主干分支，收到 {expected_base_branch!r}")

        fault = self._consume_fault("update_mainline_pr_branch", target=pr_id)
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)

        repo_obj = self._ensure_repo(repo)
        platform_default = str(repo_obj.get("default_branch") or "main")
        default_branch = resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        if clean_base != default_branch:
            raise ForgeConflictError(
                f"模拟账本 update_mainline_pr_branch 目标分支 {clean_base!r} != 默认分支 {default_branch!r}"
            )
        if repo_obj.get("platform") == "gitlab":
            raise ForgeError(
                f"GitLab REST API 无非变基双亲 MR update-branch 接口（严禁调用改写 loop/* 历史的 /rebase，{pr_id}）；"
                "请由搭档记问题（triage: 修）转入 3.修 独立工作树正向合并最新默认主干，并以 --merge-method merge 合回 loop/*",
                code="unsupported_update_branch",
                retryable=False,
            )

        pr_entry: dict[str, Any] | None = None
        for entry in repo_obj.get("extra_prs") or []:
            if isinstance(entry, dict) and str(entry.get("pr") or "") == pr_id:
                pr_entry = entry
                break
        if pr_entry is None:
            for iss in (repo_obj.get("issues") or {}).values():
                if not isinstance(iss, dict):
                    continue
                for entry in (iss.get("prs") or {}).values():
                    if isinstance(entry, dict) and str(entry.get("pr") or "") == pr_id:
                        pr_entry = entry
                        break
                if pr_entry is not None:
                    break
        if pr_entry is None or pr_entry.get("is_fork") is True or pr_entry.get("same_repo") is False:
            raise ForgeNotFoundError(f"PR not found: {repo} {pr_id}")
        if pr_entry.get("state") != "open" or pr_entry.get("merged") is True:
            raise ForgeConflictError(f"PR {pr_id} is not open")
        head_branch = str(pr_entry.get("head_branch") or "")
        if not head_branch.startswith("loop/"):
            raise ForgeConflictError(f"主干 PR {pr_id} 源分支必须以 loop/ 开头，收到 {head_branch!r}")
        if str(pr_entry.get("base_branch") or "") != clean_base:
            raise ForgeConflictError(f"PR {pr_id} base_branch mismatch")
        if str(pr_entry.get("head") or "") != clean_head:
            raise ForgeConflictError(f"PR {pr_id} head {pr_entry.get('head')!r} != {clean_head!r}")
        if pr_entry.get("draft") is True:
            raise ForgeConflictError(f"PR {pr_id} is draft")
        if pr_entry.get("auto_merge") is True or pr_entry.get("queued") is True or pr_entry.get("merge_queued") is True:
            raise ForgeConflictError(f"PR {pr_id} has auto_merge or merge queue enabled")
        hit_ac = find_pr_auto_close_match(str(pr_entry.get("title") or "")) or find_pr_auto_close_match(str(pr_entry.get("body") or ""))
        if hit_ac is not None:
            raise ForgeConflictError(f"PR {pr_id} title/body contains auto-close keyword {hit_ac!r}")
        cur_state, _ = classify_mainline_pr_merge_state(pr_entry)
        if cur_state == "conflict":
            raise ForgeConflictError(f"PR {pr_id} has merge conflicts")
        if cur_state == "unknown":
            return {
                "updated": False,
                "accepted": False,
                "merge_state": "unknown",
                "repo": repo,
                "pr": pr_id,
                "previous_head": clean_head,
                "new_head": "",
                "base_branch": clean_base,
                "message": f"PR {pr_id} mergeability is unknown",
            }
        if cur_state != "behind":
            raise ForgeConflictError(f"PR {pr_id} is not behind {clean_base}")

        ml_cfg = repo_obj.get("mainline") if isinstance(repo_obj.get("mainline"), dict) else {}
        branch_heads = repo_obj.setdefault("branch_heads", {})
        default_head = str(
            (ml_cfg or {}).get("default_branch_head")
            or repo_obj.get("default_branch_head")
            or branch_heads.get(default_branch)
            or ""
        ).strip()
        if default_branch != platform_default:
            default_head = branch_heads[default_branch]
        if not re.fullmatch(r"[0-9a-fA-F]{40}", default_head):
            default_head = hashlib.sha1(f"{repo}:{default_branch}:tip".encode("utf-8")).hexdigest()
            repo_obj["default_branch_head"] = default_head

        override_sync = str(pr_entry.get("next_sync_head_override") or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", override_sync) and override_sync != clean_head:
            h_sync = override_sync
        else:
            h_sync = hashlib.sha1(f"sync:{repo}:{pr_id}:{clean_head}:{default_head}".encode("utf-8")).hexdigest()

        ancestry = repo_obj.setdefault("ancestry", {})
        ancestry[h_sync] = [clean_head, default_head]

        # Synthesize clean 3-way merged tree for FakeForge anti-evil-merge proof when parent trees are seeded.
        trees = repo_obj.get("trees")
        if isinstance(trees, dict) and h_sync not in trees:
            p1_tree = trees.get(clean_head)
            p2_tree = trees.get(default_head)
            if isinstance(p1_tree, dict) and isinstance(p2_tree, dict):
                anchor_guess = ""
                bl_map = repo_obj.get("baselines")
                if isinstance(bl_map, dict) and isinstance(bl_map.get(head_branch), dict):
                    anchor_guess = str(bl_map[head_branch].get("anchor_sha") or "").strip()
                base_tree = trees.get(anchor_guess) if anchor_guess and isinstance(trees.get(anchor_guess), dict) else {}
                merged_tree: dict[str, Any] = dict(base_tree)
                for k, v in p1_tree.items():
                    if k not in base_tree or base_tree[k] != v:
                        merged_tree[k] = v
                for k in list(merged_tree.keys()):
                    if k in base_tree and k not in p1_tree:
                        merged_tree.pop(k, None)
                for k, v in p2_tree.items():
                    if k not in base_tree or base_tree[k] != v:
                        merged_tree[k] = v
                for k in list(merged_tree.keys()):
                    if k in base_tree and k not in p2_tree:
                        merged_tree.pop(k, None)
                trees[h_sync] = merged_tree

        branch_heads[head_branch] = h_sync
        bl_map = repo_obj.setdefault("baselines", {})
        bl_entry = bl_map.get(head_branch)
        if isinstance(bl_entry, dict):
            bl_entry["tip"] = h_sync
            bl_entry["head"] = h_sync
            commits_list = bl_entry.setdefault("commits", [])
            existing_shas = {
                str(c.get("sha") if isinstance(c, dict) else c).lower()
                for c in commits_list
            }
            if default_head.lower() not in existing_shas and default_head.lower() != str(bl_entry.get("anchor_sha") or "").lower():
                commits_list.append({"sha": default_head, "parents": ancestry.get(default_head, [])})
            if h_sync.lower() not in existing_shas:
                commits_list.append({"sha": h_sync, "parents": [clean_head, default_head]})

        pr_entry["head"] = pr_entry["head_event_sha"] = h_sync
        pr_entry["head_event_at"] = now_iso()
        pr_entry["behind"] = False
        pr_entry["conflict"] = False
        pr_entry["merge_state"] = "clean"
        post_ci = pr_entry.get("post_sync_required_ci")
        if isinstance(post_ci, dict):
            pr_entry["required_ci"] = dict(post_ci)
        else:
            existing_req = pr_entry.get("required_ci")
            if isinstance(existing_req, dict) and existing_req:
                pr_entry["required_ci"] = {k: "pending" for k in existing_req}
            else:
                pr_entry["required_ci"] = {"ci": "pending"}
        if "ci_head" in pr_entry:
            pr_entry["ci_head"] = h_sync
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return {
            "updated": True,
            "accepted": True,
            "merge_state": "behind",
            "repo": repo,
            "pr": pr_id,
            "previous_head": clean_head,
            "new_head": h_sync,
            "base_branch": clean_base,
            "message": "模拟账本已通过正向合并更新分支",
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
        del confirm_cid
        if allow_auto_merge or allow_merge_queue:
            raise ValueError("merge_mainline_pr requires allow_auto_merge=False and allow_merge_queue=False")
        if merge_method is not None:
            m_norm = str(merge_method).strip().lower()
            if m_norm not in {"merge", "squash", "rebase"}:
                raise ValueError(f"invalid merge_method: {merge_method!r}")
        else:
            m_norm = "squash"

        def _res(
            status: MergeStatus,
            detail: str = "",
            *,
            merged: bool = False,
            head: str = expected_head,
            base: str = expected_base_branch,
            landed_sha: str = "",
            method: str = "",
            merged_at: str = "",
        ) -> MergeResult:
            return MergeResult(
                merged=merged,
                status=status,
                pr_id=pr_id,
                repo=repo,
                head=head,
                base_branch=base,
                detail=detail,
                landed_sha=landed_sha,
                baseline_tip_sha=head if merged else "",
                merge_method=method,
                merged_at=merged_at,
            )

        if not expected_base_branch or expected_base_branch.startswith("loop/"):
            return _res("base_mismatch", f"主干合并 expected_base_branch 必须为非 loop/* 分支，收到 {expected_base_branch!r}")

        fault = self._consume_fault("merge_mainline_pr", issue_ref=issue_ref, target=pr_id)
        if fault and not fault.get("persist_before_raise"):
            raise _build_fault_error(fault)

        issue = self._get_issue_raw(issue_ref)
        repo_obj = self._ensure_repo(repo)
        platform_default = str(repo_obj.get("default_branch") or "main")
        default_branch = resolve_mainline_branch(self, repo, platform_default, allowed_base_branch)
        if expected_base_branch != default_branch:
            return _res("base_mismatch", f"主干目标分支 {expected_base_branch!r} != 默认分支 {default_branch!r}")

        pr_entry = self._find_pr_entry_by_id(issue, repo, pr_id)
        if pr_entry is None or pr_entry.get("is_fork") is True or pr_entry.get("same_repo") is False:
            return _res("not_found", f"PR not found: {repo} {pr_id}")

        all_entries = self._all_pr_entries_for_id(issue, repo, pr_id) or [pr_entry]
        actual_head = str(pr_entry.get("head") or "")
        actual_base = str(pr_entry.get("base_branch") or "")
        actual_head_branch = str(pr_entry.get("head_branch") or "")
        if any(e.get("state") != "open" or e.get("merged") is True for e in all_entries):
            bad_state = next((e.get("state") for e in all_entries if e.get("state") != "open"), "merged")
            return _res("not_open", f"PR state is {bad_state!r}", head=actual_head, base=actual_base)
        if not actual_head_branch.startswith("loop/"):
            return _res("failed", f"主干 PR 源分支必须以 loop/ 开头，收到 {actual_head_branch!r}", head=actual_head, base=actual_base)
        if actual_base != expected_base_branch or actual_base.startswith("loop/"):
            return _res("base_mismatch", f"PR base_branch {actual_base!r} != {expected_base_branch!r}", head=actual_head, base=actual_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"PR head {actual_head!r} != {expected_head!r}", head=actual_head, base=actual_base)
        if pr_entry.get("draft") or pr_entry.get("altered"):
            return _res("failed", "PR is draft or altered", head=actual_head, base=actual_base)
        if pr_entry.get("merge_rejected_queue"):
            return _res("rejected_auto_merge_or_queue", "platform refused immediate non-queued merge", head=actual_head, base=actual_base)
        if pr_entry.get("merge_queued") or pr_entry.get("queued") or pr_entry.get("auto_merge"):
            return _res("queued_or_deferred", "platform queued or deferred merge", head=actual_head, base=actual_base)
        hit_ac = find_pr_auto_close_match(str(pr_entry.get("title") or "")) or find_pr_auto_close_match(str(pr_entry.get("body") or ""))
        if hit_ac is not None:
            return _res("failed", f"PR 标题/正文包含自动关单关键词 {hit_ac!r}", head=actual_head, base=actual_base)
        final_state, final_cf = classify_mainline_pr_merge_state(pr_entry)
        if final_state == "conflict":
            return make_merge_result(
                "conflict", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail="PR has merge conflicts", merge_state="conflict", conflict_files=final_cf,
            )
        if final_state == "behind":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 PR {pr_id} 落后于默认主干 {expected_base_branch}（merge_state=behind），禁止发送合并请求",
                merge_state="behind",
            )
        if final_state == "unknown":
            return make_merge_result(
                "failed", pr_id=pr_id, repo=repo, head=actual_head, base_branch=actual_base,
                detail=f"主干 PR {pr_id} 可合并状态仍在平台异步计算中（merge_state=unknown），禁止发送合并请求",
                merge_state="unknown",
            )

        merged_ts = str(pr_entry.get("merge_timestamp_override") or now_iso())
        landed = str(pr_entry.get("merge_landed_sha_override") or "")
        if not landed:
            landed = hashlib.sha1(f"mainline:{repo}:{pr_id}:{actual_head}:{m_norm}".encode("utf-8")).hexdigest()
        prev_default = self.get_branch_head(repo, default_branch)
        if default_branch == platform_default:
            prev_default = repo_obj.get("default_branch_head") or prev_default
        is_sq = m_norm == "squash"

        def _mark_mainline_merged(entry: dict[str, Any]) -> None:
            entry["state"] = "merged"
            entry["merged"] = True
            entry["same_repo"] = True
            entry["merged_at"] = merged_ts
            entry["landed_sha"] = landed
            entry["merge_commit_sha"] = landed
            entry["squash"] = is_sq
            if is_sq:
                entry["squash_commit_sha"] = landed
            entry["merge_method"] = m_norm

        self._sync_pr_aliases(issue, repo, pr_id, _mark_mainline_merged)
        repo_obj.setdefault("branch_heads", {})[default_branch] = landed
        if default_branch == platform_default:
            repo_obj["default_branch_head"] = landed
            dc = repo_obj.setdefault("default_branch_commits", [])
            if prev_default and prev_default not in dc:
                dc.append(prev_default)
            if landed not in dc:
                dc.append(landed)
        anc = repo_obj.setdefault("ancestry", {})
        parents = [p for p in (prev_default, actual_head) if p]
        anc[landed] = parents
        if repo_obj.get("auto_delete_head_branch"):
            (repo_obj.get("branch_heads") or {}).pop(actual_head_branch, None)
            bl_map = repo_obj.get("baselines")
            if isinstance(bl_map, dict) and isinstance(bl_map.get(actual_head_branch), dict):
                bl_map[actual_head_branch]["deleted"] = True
                bl_map[actual_head_branch]["deleted_tip"] = actual_head
        self.save()
        if fault and fault.get("persist_before_raise"):
            raise _build_fault_error(fault)
        return _res(
            "merged",
            "merged",
            merged=True,
            head=actual_head,
            base=actual_base,
            landed_sha=landed,
            method=m_norm,
            merged_at=merged_ts,
        )

    def mark_pr_merged(
        self, issue_ref: str, unit_attempt_key: str, *, pr_id: str,
        merged_at: str | None = None, head: str | None = None,
        repo: str | None = None, base_branch: str | None = None,
        landed_sha: str | None = None, baseline_tip_sha: str | None = None,
    ) -> dict[str, Any]:
        """Mark a unit attempt's PR as merged into baseline and sync all single-PR aliases."""
        issue = self._get_issue_raw(issue_ref)
        max_cid = max((int(c.get("id", 0)) for c in (issue.get("comments") or [])), default=0)
        ts = merged_at or now_iso()

        current_entry = issue.setdefault("prs", {}).get(unit_attempt_key)
        resolved_repo = repo or (self._entry_repo(current_entry, issue["repo"]) if isinstance(current_entry, dict) else "") or extract_pr_repo(pr_id) or issue["repo"]
        resolved_head = head or (str(current_entry["head"]) if isinstance(current_entry, dict) and current_entry.get("head") else None)
        resolved_landed = landed_sha
        if not resolved_landed and isinstance(current_entry, dict):
            resolved_landed = str(
                current_entry.get("landed_sha")
                or (current_entry.get("squash_commit_sha") if current_entry.get("squash") is True else None)
                or current_entry.get("squash_commit_sha")
                or current_entry.get("merge_commit_sha")
                or ""
            ) or None
        if not resolved_landed and resolved_head:
            resolved_landed = resolved_head
        resolved_tip = baseline_tip_sha or (
            str(current_entry.get("baseline_tip_sha") or "") if isinstance(current_entry, dict) else ""
        ) or resolved_landed
        info: dict[str, Any] = {"pr": pr_id, "repo": resolved_repo, "merged_at": ts, "after_comment_id": max_cid}
        if resolved_head:
            info["head"] = resolved_head
        if resolved_landed:
            info["landed_sha"] = resolved_landed
        if resolved_tip:
            info["baseline_tip_sha"] = resolved_tip
        if base_branch:
            info["base_branch"] = base_branch
        issue.setdefault("merged_prs", {})[unit_attempt_key] = info

        if base_branch and resolved_tip:
            repo_obj = self._ensure_repo(resolved_repo)
            heads = repo_obj.get("branch_heads")
            if isinstance(heads, dict) and base_branch in heads:
                heads[base_branch] = resolved_tip

        def _mark_entry(entry: dict[str, Any], *, force_owner: bool = False) -> None:
            entry.update({"state": "merged", "merged": True, "merged_at": ts, "queued": False, "auto_merge": False})
            if force_owner:
                entry["merged_by"] = unit_attempt_key
            else:
                entry.setdefault("merged_by", unit_attempt_key)
            if resolved_head and not entry.get("head"):
                entry["head"] = resolved_head
            if resolved_landed and not entry.get("landed_sha"):
                entry["landed_sha"] = resolved_landed
            if resolved_tip and not entry.get("baseline_tip_sha"):
                entry["baseline_tip_sha"] = resolved_tip
            if base_branch and not entry.get("base_branch"):
                entry["base_branch"] = base_branch

        if isinstance(current_entry, dict):
            _mark_entry(current_entry, force_owner=True)
        self._sync_pr_aliases(issue, resolved_repo, pr_id, _mark_entry)
        self.save()
        return info

    def get_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, base_branch: str | None = None, pr_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve single PR/MR for `<unit>#<attempt>` with bound-`pr_id` priority and ambiguity sentinel."""
        self._raise_if_fault("get_pr", issue_ref=issue_ref, target=pr_id or unit_attempt_key)
        issue = self._get_issue_raw(issue_ref)
        prs = issue.get("prs") or {}

        if repo is None and branch is None and base_branch is None and pr_id is None:
            pr = prs.get(unit_attempt_key)
            if not isinstance(pr, dict) or pr.get("is_fork") is True:
                return None
            if pr.get("lookup_fail"):
                raise ForgeNetworkError(f"PR lookup failed for {issue_ref} {unit_attempt_key}", sent=None)
            return dict(pr)

        target_repo = repo or (extract_pr_repo(pr_id) if pr_id else "") or issue["repo"]
        if pr_id is not None:
            found = self._find_pr_entry_by_id(issue, target_repo, pr_id, prefer_ua_key=unit_attempt_key)
            if found is None or found.get("is_fork") is True:
                return None
            if found.get("lookup_fail"):
                raise ForgeNetworkError(f"PR lookup failed for {target_repo} {pr_id}", sent=None)
            if base_branch is not None:
                entry_base = str(found.get("base_branch") or "")
                if entry_base and entry_base != base_branch:
                    return None
            if branch is not None:
                entry_branch = str(found.get("head_branch") or "")
                if entry_branch and entry_branch != branch:
                    return None
            return _copy_pr(found, default_repo=target_repo)

        candidates: dict[tuple[str, str], dict[str, Any]] = {}

        def _consider(entry: dict[str, Any], default_repo: str, *, is_direct_ua: bool) -> None:
            if entry.get("is_fork") is True:
                return
            entry_repo = self._entry_repo(entry, default_repo)
            if entry_repo != target_repo:
                return
            if base_branch is not None:
                entry_base = str(entry.get("base_branch") or "")
                if entry_base and entry_base != base_branch:
                    return
            if branch is not None:
                entry_branch = entry.get("head_branch") or ""
                if entry_branch:
                    if entry_branch != branch:
                        return
                elif not is_direct_ua:
                    return
            elif not is_direct_ua:
                return
            candidates.setdefault(pr_identity(entry_repo, str(entry.get("pr") or "")), entry)

        for ua_k, entry in prs.items():
            if isinstance(entry, dict):
                _consider(entry, issue["repo"], is_direct_ua=(ua_k == unit_attempt_key))
        repo_obj = self.data["repos"].get(target_repo)
        if isinstance(repo_obj, dict):
            for entry in repo_obj.get("extra_prs") or []:
                if isinstance(entry, dict):
                    _consider(entry, target_repo, is_direct_ua=False)

        if not candidates:
            return None
        if len(candidates) > 1:
            return {"error": AMBIGUOUS_PR_ERROR, "candidates": [_copy_pr(c, default_repo=target_repo) for c in candidates.values()]}
        only = next(iter(candidates.values()))
        if only.get("lookup_fail"):
            raise ForgeNetworkError(f"PR lookup failed for {target_repo} {only.get('pr')}", sent=None)
        return _copy_pr(only, default_repo=target_repo)

    def set_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        pr_id: str,
        head: str,
        repo: str | None = None,
        branch: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Create or update a platform PR entry, synchronizing live state across all aliases of the same PR."""
        issue = self._get_issue_raw(issue_ref)
        resolved_repo = repo or extract_pr_repo(pr_id) or issue["repo"]
        flags = {k: kwargs.pop(k) for k in _OPTIONAL_PR_FLAGS if k in kwargs}
        if branch is not None:
            kwargs.setdefault("head_branch", branch)
        existing_entry = (issue.get("prs") or {}).get(unit_attempt_key)
        existing_alias = existing_entry if isinstance(existing_entry, dict) else self._find_pr_entry_by_id(
            issue, resolved_repo, pr_id
        )
        raw_body = kwargs.pop("body", None)
        if raw_body is not None:
            resolved_body = str(raw_body)
        elif isinstance(existing_alias, dict) and "body" in existing_alias:
            resolved_body = str(existing_alias.get("body") or "")
        else:
            resolved_body = f"Loop: {issue_ref}"
        if existing_alias and existing_alias.get("pr") == pr_id:
            kwargs.setdefault("created_at", existing_alias.get("created_at"))
            if existing_alias.get("head") == head:
                kwargs.setdefault("head_event_at", existing_alias.get("head_event_at"))
                kwargs.setdefault("head_event_sha", existing_alias.get("head_event_sha"))
            else:
                kwargs.setdefault("head_event_at", now_iso())
        else:
            kwargs.setdefault("created_at", now_iso())
            kwargs.setdefault("head_event_at", kwargs["created_at"])
        kwargs.setdefault("head_event_sha", head)
        entry = _build_pr_entry(
            repo=resolved_repo, pr_id=pr_id, head=head, body=resolved_body, flags=flags, **kwargs
        )
        issue.setdefault("prs", {})[unit_attempt_key] = entry

        def _sync_other(other: dict[str, Any]) -> None:
            if other is entry:
                return
            preserved_merged_by = other.get("merged_by")
            other.clear()
            other.update(_copy_pr(entry, default_repo=resolved_repo))
            if other.get("state") == "merged":
                other.setdefault("merged_by", preserved_merged_by or unit_attempt_key)

        self._sync_pr_aliases(issue, resolved_repo, pr_id, _sync_other)
        self.save()
        return dict(entry)

    def update_pr_head(self, issue_ref: str, unit_attempt_key: str, head: str) -> dict[str, Any]:
        issue = self._get_issue_raw(issue_ref)
        pr = issue.setdefault("prs", {}).get(unit_attempt_key)
        if not isinstance(pr, dict):
            raise ForgeNotFoundError(f"PR not found for {issue_ref} {unit_attempt_key}")
        resolved_repo = self._entry_repo(pr, issue["repo"])
        pr_id = str(pr.get("pr") or "")

        pushed_at = now_iso()

        def _set_head(entry: dict[str, Any]) -> None:
            if entry.get("head") != head:
                entry.update(head=head, head_event_sha=head, head_event_at=pushed_at)

        _set_head(pr)
        if pr_id:
            self._sync_pr_aliases(issue, resolved_repo, pr_id, _set_head)
        self.save()
        return dict(pr)

    def delete_pr(self, issue_ref: str, unit_attempt_key: str) -> bool:
        issue = self._get_issue_raw(issue_ref)
        prs = issue.setdefault("prs", {})
        existed = unit_attempt_key in prs
        prs.pop(unit_attempt_key, None)
        self.save()
        return existed

    def carry_over_pr(
        self, issue_ref: str, from_ua_key: str, to_ua_key: str, *, repo: str | None = None, branch: str | None = None
    ) -> dict[str, Any] | None:
        issue = self._get_issue_raw(issue_ref)
        prs = issue.setdefault("prs", {})
        if to_ua_key in prs and isinstance(prs[to_ua_key], dict):
            return None if prs[to_ua_key].get("is_fork") is True else dict(prs[to_ua_key])
        prev = prs.get(from_ua_key)
        if not isinstance(prev, dict) or prev.get("is_fork") is True or prev.get("state") != "open":
            return None
        if repo or branch:
            prev_repo = self._entry_repo(prev, issue["repo"])
            pr_id = str(prev.get("pr") or "")
            aliases = self._all_pr_entries_for_id(issue, prev_repo, pr_id) if pr_id else [prev]
            non_fork = [entry for entry in aliases if entry.get("is_fork") is not True]
            backfill_repo = repo if (repo and not any(entry.get("repo") for entry in non_fork)) else None
            backfill_branch = branch if (branch and not any(entry.get("head_branch") for entry in non_fork)) else None
            if backfill_repo or backfill_branch:
                for entry in non_fork:
                    if backfill_repo and not entry.get("repo"):
                        entry["repo"] = backfill_repo
                    if backfill_branch and not entry.get("head_branch"):
                        entry["head_branch"] = backfill_branch
        prev["merged"] = False
        copied = dict(prev)
        if isinstance(prev.get("required_ci"), dict):
            copied["required_ci"] = dict(prev["required_ci"])
        prs[to_ua_key] = copied
        self.save()
        return dict(copied)

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        from .baseline_probe import inspect_fake_default_ancestor
        return inspect_fake_default_ancestor(
            self.data["repos"].get(repo, {}), head_sha, base_branch,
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
        """Atomically merge PR iff repo, pr_id, head SHA, and `loop/*` base branch match."""
        if allow_auto_merge or allow_merge_queue:
            raise ValueError("merge_pr requires allow_auto_merge=False and allow_merge_queue=False")
        if preserve_dual_parent:
            from .forge_merge import resolve_merge_method_policy
            merge_method = resolve_merge_method_policy(
                None, repo, self.repos_config, cli_merge_method=merge_method, preserve_dual_parent=True,
            )
        if merge_method is not None:
            m_norm = str(merge_method).strip().lower()
            if m_norm not in {"merge", "squash", "rebase"}:
                raise ValueError(f"invalid merge_method: {merge_method!r}")

        def _res(
            status: MergeStatus, detail: str = "", *, merged: bool = False, head: str = expected_head, base: str = expected_base_branch
        ) -> MergeResult:
            return MergeResult(merged=merged, status=status, pr_id=pr_id, repo=repo, head=head, base_branch=base, detail=detail)

        if not expected_base_branch or not expected_base_branch.startswith("loop/"):
            return _res("base_mismatch", f"expected_base_branch 必须以 loop/ 开头，收到 {expected_base_branch!r}")

        self._raise_if_fault("merge_pr", issue_ref=issue_ref, target=pr_id)
        issue = self._get_issue_raw(issue_ref)
        ua_entry = (issue.get("prs") or {}).get(unit_attempt_key)
        if isinstance(ua_entry, dict):
            ua_repo = self._entry_repo(ua_entry, issue["repo"])
            ua_pr_id = str(ua_entry.get("pr") or "")
            if pr_identity(ua_repo, ua_pr_id) != pr_identity(repo, pr_id):
                return _res("pr_mismatch", f"expected ({repo}, {pr_id}), found ({ua_repo}, {ua_pr_id})", head=str(ua_entry.get("head") or ""), base=str(ua_entry.get("base_branch") or ""))
            if ua_entry.get("is_fork") is True:
                return _res("not_found", f"PR not found: {repo} {pr_id}")
            pr_entry: dict[str, Any] | None = ua_entry
        else:
            pr_entry = self._find_pr_entry_by_id(issue, repo, pr_id)

        if pr_entry is None or pr_entry.get("is_fork") is True:
            return _res("not_found", f"PR not found: {repo} {pr_id}")

        all_entries = self._all_pr_entries_for_id(issue, repo, pr_id) or [pr_entry]
        actual_head = str(pr_entry.get("head") or "")
        effective_base = str(pr_entry.get("merge_base_override") or pr_entry.get("base_branch") or "")
        reported_base = effective_base or expected_base_branch

        if self._is_pr_id_in_merged_prs(issue, repo, pr_id) or any(e.get("state") != "open" for e in all_entries):
            bad_state = next((e.get("state") for e in all_entries if e.get("state") != "open"), "merged")
            return _res("not_open", f"PR state is {bad_state!r}", head=actual_head, base=effective_base)
        if effective_base and (effective_base != expected_base_branch or not effective_base.startswith("loop/")):
            return _res("base_mismatch", f"PR base_branch {effective_base!r} != {expected_base_branch!r}", head=actual_head, base=effective_base)
        if actual_head != expected_head:
            return _res("head_mismatch", f"PR head {actual_head!r} != {expected_head!r}", head=actual_head, base=reported_base)
        if pr_entry.get("conflict"):
            return _res("conflict", "PR has merge conflicts", head=actual_head, base=reported_base)
        if pr_entry.get("draft") or pr_entry.get("altered"):
            return _res("failed", "PR is draft or altered", head=actual_head, base=reported_base)
        if pr_entry.get("merge_rejected_queue"):
            return _res("rejected_auto_merge_or_queue", "platform refused immediate non-queued merge", head=actual_head, base=reported_base)

        def _mark_queued(entry: dict[str, Any]) -> None:
            entry["queued"] = True

        if pr_entry.get("merge_queued") or pr_entry.get("queued") or pr_entry.get("auto_merge"):
            self._sync_pr_aliases(issue, repo, pr_id, _mark_queued)
            self.save()
            return _res("queued_or_deferred", "platform queued or deferred merge", head=actual_head, base=reported_base)

        def land() -> dict[str, Any]:
            landed = None
            if preserve_dual_parent:
                project = self._ensure_repo(repo)
                parent = project["branch_heads"][reported_base]
                landed = hashlib.sha1(f"{parent}:{expected_head}".encode()).hexdigest()
                project.setdefault("ancestry", {})[landed] = [parent, expected_head]
            return self.mark_pr_merged(issue_ref, unit_attempt_key, pr_id=pr_id, head=expected_head,
                                       repo=repo, base_branch=reported_base, landed_sha=landed)

        unknown = pr_entry.get("merge_unknown_outcome")
        if unknown:
            if unknown == "merged":
                land()
            elif unknown == "closed":
                self._sync_pr_aliases(issue, repo, pr_id, lambda e: e.update({"state": "closed", "merged": False, "queued": False, "auto_merge": False}))
                self.save()
            elif unknown == "queued":
                self._sync_pr_aliases(issue, repo, pr_id, _mark_queued)
                self.save()
            return _res("unknown_outcome", f"unknown outcome (simulated={unknown!r})", head=actual_head, base=reported_base)

        if pr_entry.get("merge_no_effect"):
            return _res("merged", "merge_no_effect simulated", merged=True, head=actual_head, base=reported_base)

        merged_info = land()
        resolved_method = ""
        if merge_method is not None:
            m_norm = str(merge_method).strip().lower()
            resolved_method = m_norm
            self._sync_pr_aliases(issue, repo, pr_id, lambda e: e.update({"merge_method": m_norm}))
            merged_entry = (issue.get("merged_prs") or {}).get(unit_attempt_key)
            if isinstance(merged_entry, dict):
                merged_entry["merge_method"] = m_norm
            self.save()
        return MergeResult(
            merged=True,
            status="merged",
            pr_id=pr_id,
            repo=repo,
            head=actual_head,
            base_branch=reported_base,
            landed_sha=str(merged_info.get("landed_sha") or ""),
            baseline_tip_sha=str(merged_info.get("baseline_tip_sha") or ""),
            merge_method=resolved_method,
        )

    def is_pr_merged(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None, branch: str | None = None, pr_id: str | None = None
    ) -> bool:
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        return bool(isinstance(pr, dict) and not pr.get("error") and pr.get("state") == "merged" and pr.get("merged"))

    def close_pr(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        pr_id: str | None = None, branch: str | None = None, reason: str = "",
    ) -> ClosePrResult:
        """Idempotently close an obsolete open PR, syncing all aliases and refusing to close merged PRs."""
        self._raise_if_fault("close_pr", issue_ref=issue_ref, target=pr_id or unit_attempt_key)
        issue = self._get_issue_raw(issue_ref)
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        if pr is None:
            return ClosePrResult(closed=False, status="not_found", pr_id=pr_id or "", repo=repo or issue["repo"], detail="PR not found")
        if pr.get("error"):
            raise ForgeConflictError(str(pr["error"]))

        resolved_repo = self._entry_repo(pr, repo or issue["repo"])
        resolved_pr_id = str(pr.get("pr") or pr_id or "")
        all_entries = self._all_pr_entries_for_id(issue, resolved_repo, resolved_pr_id) or [pr]
        if self._is_pr_id_in_merged_prs(issue, resolved_repo, resolved_pr_id) or any(
            e.get("state") == "merged" or e.get("merged") is True for e in all_entries
        ):
            return ClosePrResult(closed=False, status="already_merged", pr_id=resolved_pr_id, repo=resolved_repo, detail="PR already merged")
        if all(e.get("state") == "closed" for e in all_entries):
            return ClosePrResult(closed=False, status="already_closed", pr_id=resolved_pr_id, repo=resolved_repo, detail="PR already closed")
        if any(e.get("close_fail") for e in all_entries):
            raise ForgeNetworkError(f"failed to close PR {resolved_pr_id}", sent=None)

        def _mark_closed(entry: dict[str, Any]) -> None:
            entry.update({"state": "closed", "merged": False, "queued": False, "auto_merge": False})
            if reason:
                entry["close_reason"] = reason

        self._sync_pr_aliases(issue, resolved_repo, resolved_pr_id, _mark_closed)
        self.save()
        return ClosePrResult(closed=True, status="closed", pr_id=resolved_pr_id, repo=resolved_repo, detail=reason)

    def check_pr_required_ci_verdict(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None, branch: str | None = None, pr_id: str | None = None,
        allow_no_ci: bool | None = None,
    ) -> PrCiVerdict:
        pr = self.get_pr(issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id)
        if pr is None:
            return PrCiVerdict(False, "找不到 PR", f"平台上找不到 {unit_attempt_key} 对应的目标 PR", "deterministic_non_pass")
        if pr.get("error"):
            return PrCiVerdict(False, "找不到 PR", str(pr["error"]), "deterministic_non_pass")
        resolved_pr_id = str(pr.get("pr") or f"PR #{unit_attempt_key}")
        slug = str(pr.get("repo") or repo or "")
        cfg = lookup_repo_config(self.repos_config, slug)
        policy = self.data["repos"].get(slug, {})
        protected = _fake_branch_protection(policy, str(pr.get("base_branch") or ""))
        configured, required = cfg.get("required_ci"), policy.get("required_ci")
        req = pr.get("required_ci", {})
        has_policy = bool(configured or required or req)
        no_pipeline = (
            isinstance(req, dict) and all(value in _FAKE_CI_MISSING for value in req.values())
            and not pr.get("ci") and not pr.get("other_checks") and not pr.get("checks")
            and (not pr.get("ci_head") or pr.get("ci_head") == pr.get("head"))
        )
        if policy.get("protection_unverifiable") or (protected is None and no_pipeline and unit_attempt_key.startswith("mainline:")):
            return ci_verdict(
                pr, (False, "缺必需的 CI 结果", f"{resolved_pr_id} 分支保护策略不可验证"),
                protected=protected, required=has_policy, unverifiable=True,
            )
        result = self._evaluate_ci(
            pr, resolved_pr_id, configured, required, protected, cfg.get("allow_no_ci") is True,
            allow_no_ci, unit_attempt_key,
        )
        return ci_verdict(pr, result, protected=protected, required=has_policy, no_pipeline=no_pipeline)

    @staticmethod
    def _evaluate_ci(
        pr: dict[str, Any], resolved_pr_id: str, configured: Any, required: Any, protected: bool | None,
        exempt: bool, allow_no_ci: bool | None, unit_attempt_key: str,
    ) -> tuple[bool, str | None, str]:
        ci_head = pr.get("ci_head")
        if isinstance(ci_head, str) and ci_head.strip() and ci_head.strip() != str(pr.get("head") or ""):
            return False, "缺必需的 CI 结果", f"{resolved_pr_id} CI 结果属于旧提交 {ci_head!r}，与当前 HEAD {pr.get('head')!r} 不符"
        req = pr.get("required_ci", {})
        if (
            allow_no_ci is not False and exempt
            and not configured and not required and req == {}
            and "ci" not in pr and not pr.get("checks") and not pr.get("other_checks")
            and protected is False
        ):
            return True, None, f"{resolved_pr_id} 无 CI 检查（已显式允许 {ALLOW_NO_CI_DETAIL_MARKER}）"
        if "required_ci" in pr or configured or required:
            if isinstance(req, dict) and (configured or required):
                names = required_ci_names(configured) + required_ci_names(required)
                req = {**dict.fromkeys(names), **req}
            if not isinstance(req, dict) or not req:
                if _fake_pr_has_other_pending(pr):
                    return False, CI_PENDING_REASON, f"{resolved_pr_id} 必需 CI 尚未上报，当前提交仍有其他检查运行中"
                return False, "缺必需的 CI 结果", f"{resolved_pr_id} 缺少必需的 CI 检查结果"
            failed: list[str] = []
            pending: list[str] = []
            missing: list[str] = []
            for name, val in req.items():
                norm = val.strip().lower() if isinstance(val, str) else val
                if norm == "pass":
                    continue
                if norm in _FAKE_CI_MISSING or norm == "skipped":
                    missing.append(f"{name}={val}")
                elif isinstance(norm, str) and norm in _FAKE_CI_PENDING:
                    pending.append(f"{name}={val}")
                else:
                    failed.append(f"{name}={val}")
            if failed:
                return False, "CI 不过", f"{resolved_pr_id} 必需 CI 未通过：{failed}"
            if pending:
                return False, CI_PENDING_REASON, f"{resolved_pr_id} 必需 CI 运行中：{pending}"
            if missing and _fake_pr_has_other_pending(pr):
                return False, CI_PENDING_REASON, f"{resolved_pr_id} 必需 CI 尚未上报（{missing}），当前提交仍有其他检查运行中"
            if missing:
                return False, "缺必需的 CI 结果", f"{resolved_pr_id} 缺少必需的 CI 结果：{missing}"
            return True, None, ""
        if allow_no_ci is False or unit_attempt_key.startswith("mainline:"):
            if _fake_pr_has_other_pending(pr):
                return False, CI_PENDING_REASON, f"{resolved_pr_id} 主干 PR 必需 CI 尚未上报，当前提交仍有检查运行中"
            return False, "缺必需的 CI 结果", f"{resolved_pr_id} 主干合并禁止免 CI，缺少绑定当前 HEAD 的非 skipped 必需 CI 检查"
        if "ci" in pr:
            ci_val = pr.get("ci")
            norm = ci_val.strip().lower() if isinstance(ci_val, str) else ci_val
            if norm == "pass":
                return True, None, ""
            if norm in _FAKE_CI_MISSING:
                if _fake_pr_has_other_pending(pr):
                    return False, CI_PENDING_REASON, f"{resolved_pr_id} CI 尚未上报（ci={ci_val!r}），当前提交仍有其他检查运行中"
                return False, "缺必需的 CI 结果", f"{resolved_pr_id} 缺少必需的 CI 结果（ci={ci_val!r}）"
            if isinstance(norm, str) and norm in _FAKE_CI_PENDING:
                return False, CI_PENDING_REASON, f"{resolved_pr_id} CI 运行中（ci={ci_val!r}）"
            return False, "CI 不过", f"{resolved_pr_id} CI 检查未通过（ci={ci_val!r}）"
        if _fake_pr_has_other_pending(pr):
            return False, CI_PENDING_REASON, f"{resolved_pr_id} 当前提交仍有检查运行中"
        return False, "缺必需的 CI 结果", f"{resolved_pr_id} 未上报任何必需的 CI 检查结果"

    def inspect_baseline_integrity(
        self, repo: str, baseline_branch: str, *, anchor_sha: str | None = None,
        expected_commits: Sequence[str] = (), expected_landed_commits: Sequence[str] = (),
        known_merged_prs: Sequence[str] = (),
        require_anchor: bool = True, target_ref: str | None = None,
        base_branch: str | None = None, release_branch: str | None = None,
    ) -> dict[str, Any]:
        del known_merged_prs
        from .baseline_probe import inspect_fake_baseline_integrity
        return inspect_fake_baseline_integrity(
            self.data, repo, baseline_branch, anchor_sha=anchor_sha,
            expected_commits=expected_commits, expected_landed_commits=expected_landed_commits,
            require_anchor=require_anchor, target_ref=target_ref,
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
        from .baseline_probe import inspect_fake_mainline_landing
        return inspect_fake_mainline_landing(
            self.data,
            repo,
            baseline_branch,
            anchor_sha=anchor_sha,
            required_stage_commits=required_stage_commits,
            latest_stage_merged_at=latest_stage_merged_at,
            expected_baseline_tip=expected_baseline_tip,
            target_branch=target_branch,
        )

    # ------------------------------------------------------------------
    # Host Session State (HostSessionStore Protocol: H6 & H9)
    # ------------------------------------------------------------------

    def _is_host_available(self) -> bool:
        return self.data.get("host_unavailable") is not True and isinstance(self.data.get("sessions"), dict)

    def _sessions_dict(self) -> dict[str, Any]:
        sessions = self.data.get("sessions")
        if not isinstance(sessions, dict):
            sessions = {}
            self.data["sessions"] = sessions
        return sessions

    def query_sessions(self) -> HostSessionSnapshot:
        """H6: Distinguish trusted empty snapshot from unavailable/untrusted host state."""
        if self.data.get("host_unavailable") is True:
            return HostSessionSnapshot(
                trusted=False, sessions={}, error=str(self.data.get("host_error") or "host session registry unavailable")
            )
        raw = self.data.get("sessions")
        if not isinstance(raw, dict):
            return HostSessionSnapshot(trusted=False, sessions={}, error="host session snapshot missing or null")
        raw_mgmt = self.data.get("management_sessions")
        mgmt = (
            {str(k): dict(v) for k, v in raw_mgmt.items() if isinstance(v, dict)}
            if isinstance(raw_mgmt, dict)
            else {}
        )
        return HostSessionSnapshot(
            trusted=True,
            sessions={str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)},
            management_sessions=mgmt,
        )

    def register_session(self, fq_brief_key: str) -> dict[str, Any]:
        """Test-double helper: register host session as running when brief is created."""
        sessions = self._sessions_dict()
        existing = sessions.get(fq_brief_key)
        if isinstance(existing, dict):
            entry = dict(existing)
            if entry.get("state") != "exited":
                entry["state"] = "running"
            for key, default in _default_session().items():
                entry.setdefault(key, default)
        else:
            entry = _default_session()
        sessions[fq_brief_key] = entry
        self.save()
        return dict(entry)

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        if not self._is_host_available():
            return None
        sess = self.data["sessions"].get(fq_brief_key)
        return dict(sess) if isinstance(sess, dict) else None

    def delete_session(self, fq_brief_key: str) -> bool:
        raw = self.data.get("sessions")
        if not isinstance(raw, dict):
            return False
        existed = fq_brief_key in raw
        raw.pop(fq_brief_key, None)
        self.save()
        return existed

    def set_session(self, fq_brief_key: str, **updates: Any) -> dict[str, Any]:
        sessions = self._sessions_dict()
        existing = sessions.get(fq_brief_key)
        entry = dict(existing) if isinstance(existing, dict) else _default_session()
        entry.update(updates)
        sessions[fq_brief_key] = entry
        self.save()
        return dict(entry)

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        if not self._is_host_available():
            return False
        sess = self.data["sessions"].get(fq_brief_key)
        return bool(isinstance(sess, dict) and sess.get("state") == "running")

    def terminate_session(self, fq_brief_key: str) -> bool:
        if not self._is_host_available():
            return False
        sessions = self.data["sessions"]
        entry = sessions.get(fq_brief_key)
        if isinstance(entry, dict) and entry.get("stop_fail") is True:
            entry["state"] = "running"
            self.save()
            return False
        if isinstance(entry, dict):
            entry["state"] = "exited"
            entry["exit_reason"] = entry.get("exit_reason") or "terminated_by_scheduler"
        else:
            sessions[fq_brief_key] = _default_session(state="exited", exit_reason="terminated_by_scheduler")
        self.save()
        return True
