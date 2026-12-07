"""Immutable baseline start anchors and issue-level Check #2 (baseline_commits) reconciliation."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .baseline_probe import (
    GITHUB_COMPARE_MAX_COMMITS,
    GITLAB_COMPARE_MAX_COMMITS,
    _clean_sha,
    inspect_fake_baseline_integrity,
    inspect_github_baseline_integrity,
    inspect_gitlab_baseline_integrity,
)
from .engine import FoldedIssue, default_baseline_branch, is_merge_unit
from .forge import ForgeError, extract_pr_repo
from .store import now_iso
from .write_log import canonicalize_issue_ref, file_lock, resolve_loop_storage_dir

__all__ = [
    "BASELINE_ANCHORS_FILENAME",
    "BASELINE_ANCHOR_REF_PREFIX",
    "BaselineAnchorStore",
    "GITHUB_COMPARE_MAX_COMMITS",
    "GITLAB_COMPARE_MAX_COMMITS",
    "evaluate_issue_baseline_integrity",
    "inspect_fake_baseline_integrity",
    "inspect_github_baseline_integrity",
    "inspect_gitlab_baseline_integrity",
]

BASELINE_ANCHORS_FILENAME = "baseline-anchors.json"
BASELINE_ANCHOR_REF_PREFIX = "baseline-anchor:"
_PR_REF_IN_TEXT_RE = re.compile(r"\b([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+(?:#|!)\d+)\b")
_LABELED_SHA_RE = re.compile(r"(?i)\b(?:commit|sha|head)\s*[:=]\s*([0-9a-f]{7,64})\b")
_FULL_SHA_RE = re.compile(r"\b([0-9a-fA-F]{40})\b")


def _extract_anchor_from_ref(ref_str: Any) -> tuple[str, str] | None:
    """Parse `baseline-anchor:<repo>:<sha>` recorded in Git record `refs` for cross-machine recovery."""
    if not isinstance(ref_str, str) or not ref_str.startswith(BASELINE_ANCHOR_REF_PREFIX):
        return None
    rest = ref_str[len(BASELINE_ANCHOR_REF_PREFIX) :]
    if ":" not in rest:
        return None
    repo_part, sha_part = rest.rsplit(":", 1)
    repo_clean, sha_clean = repo_part.strip(), _clean_sha(sha_part)
    if not repo_clean or not sha_clean:
        return None
    return repo_clean, sha_clean


class BaselineAnchorStore:
    """Locked immutable anchor registry mapping `(issue_ref, repo, baseline_branch) -> anchor_sha`."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        base = resolve_loop_storage_dir(fallback_dir=self._fallback_dir)
        return base / "state" / BASELINE_ANCHORS_FILENAME

    @property
    def lock_path(self) -> Path:
        p = self.path
        return p.parent / f".{p.name}.lock"

    def load_all(self) -> dict[str, dict[str, dict[str, Any]]]:
        p = self.path
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        anchors = raw.get("anchors")
        if not isinstance(anchors, dict):
            return {}
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for iref, repo_map in anchors.items():
            if not isinstance(iref, str) or not isinstance(repo_map, dict):
                continue
            canon_ref = canonicalize_issue_ref(iref)
            cleaned_repos = {
                rname: dict(entry)
                for rname, entry in repo_map.items()
                if isinstance(rname, str) and isinstance(entry, dict)
            }
            if cleaned_repos:
                out[canon_ref] = cleaned_repos
        return out

    def get_anchor(self, issue_ref: str, repo: str, *, baseline_branch: str | None = None) -> str | None:
        canon = canonicalize_issue_ref(issue_ref)
        entry = (self.load_all().get(canon) or {}).get(repo)
        if not isinstance(entry, dict):
            return None
        if baseline_branch and entry.get("baseline_branch") and entry.get("baseline_branch") != baseline_branch:
            return None
        sha = _clean_sha(entry.get("anchor_sha"))
        return sha or None

    def record_anchor_immutable(
        self,
        issue_ref: str,
        repo: str,
        baseline_branch: str,
        anchor_sha: str,
    ) -> tuple[str, bool]:
        """Record an immutable baseline anchor SHA once per `(issue_ref, repo)` under exclusive file lock.

        Returns `(effective_anchor_sha, newly_recorded)`. If an anchor already exists for the
        same `(issue_ref, repo, baseline_branch)` with a different SHA, raises ValueError.
        """
        clean_sha = _clean_sha(anchor_sha)
        if not clean_sha:
            raise ValueError("anchor_sha must be non-empty")
        canon = canonicalize_issue_ref(issue_ref)
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path):
            all_anchors = self.load_all()
            repo_map = dict(all_anchors.get(canon) or {})
            existing = repo_map.get(repo)
            if isinstance(existing, dict) and _clean_sha(existing.get("anchor_sha")):
                existing_sha = _clean_sha(existing.get("anchor_sha"))
                existing_branch = str(existing.get("baseline_branch") or "")
                if existing_branch == baseline_branch and existing_sha != clean_sha:
                    raise ValueError(
                        f"基线不可变锚点冲突（{canon} {repo} {baseline_branch}）：已有 {existing_sha}，拒绝覆写为 {clean_sha}"
                    )
                return existing_sha, False

            repo_map[repo] = {
                "baseline_branch": baseline_branch,
                "anchor_sha": clean_sha,
                "recorded_at": now_iso(),
            }
            all_anchors[canon] = repo_map
            payload = {"v": 1, "anchors": all_anchors}
            fd, tmp_name = tempfile.mkstemp(prefix=".baseline-anchors.", suffix=".tmp", dir=str(p.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, p)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return clean_sha, True


def _collect_claims_from_output_item(
    item: Any,
    *,
    default_repo: str,
    add_commit: Any,
    add_pr: Any,
) -> None:
    """Extract PR identifiers and commit SHAs claimed inside a `receipt.outputs` entry."""
    if isinstance(item, str):
        for m_pr in _PR_REF_IN_TEXT_RE.finditer(item):
            pr_tok = m_pr.group(1)
            add_pr(extract_pr_repo(pr_tok) or default_repo, pr_tok)
        for m_sha in _LABELED_SHA_RE.finditer(item):
            add_commit(default_repo, m_sha.group(1))
        for m_full in _FULL_SHA_RE.finditer(item):
            add_commit(default_repo, m_full.group(1))
        return

    if isinstance(item, Mapping):
        item_repo = str(item.get("repo") or default_repo)
        for pr_fld in ("pr", "pr_id", "mr", "mr_id"):
            val = item.get(pr_fld)
            if isinstance(val, str) and val.strip():
                pr_str = val.strip()
                add_pr(extract_pr_repo(pr_str) or item_repo, pr_str)
        for sha_fld in ("commit", "sha", "head", "merge_commit_sha", "squash_commit_sha"):
            if sha := _clean_sha(item.get(sha_fld)):
                add_commit(item_repo, sha)
        raw_commits = item.get("commits")
        if isinstance(raw_commits, Sequence) and not isinstance(raw_commits, (str, bytes)):
            for c in raw_commits:
                if sha := _clean_sha(c):
                    add_commit(item_repo, sha)
        for txt_fld in ("ref", "url", "value", "desc", "summary"):
            if isinstance(item.get(txt_fld), str):
                _collect_claims_from_output_item(
                    item[txt_fld], default_repo=item_repo, add_commit=add_commit, add_pr=add_pr
                )
        return

    if isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
        for sub in item:
            _collect_claims_from_output_item(
                sub, default_repo=default_repo, add_commit=add_commit, add_pr=add_pr
            )


def _collect_issue_baseline_inputs(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    anchor_store: BaselineAnchorStore,
) -> tuple[list[str], dict[str, str], dict[str, list[str]], dict[str, list[str]], set[str]]:
    """Single-pass extraction returning `(repos, anchors, expected_commits, claimed_prs, merged_repos)`."""
    main_repo = str(issue.get("repo") or "")
    repos: list[str] = [main_repo] if main_repo else []
    for r in (folded.intake or {}).get("repos") or []:
        if isinstance(r, str) and r.strip() and r.strip() not in repos:
            repos.append(r.strip())

    baseline_branch = default_baseline_branch(dict(issue))
    expected_by_repo: dict[str, list[str]] = {r: [] for r in repos}
    claimed_prs_by_repo: dict[str, list[str]] = {r: [] for r in repos}
    merged_repos: set[str] = set()

    def _ensure_repo(target_repo: str) -> str:
        resolved = target_repo or main_repo
        if resolved and resolved not in repos:
            repos.append(resolved)
            expected_by_repo[resolved] = []
            claimed_prs_by_repo[resolved] = []
        return resolved

    def _add_expected(target_repo: str, sha: Any) -> None:
        s = _clean_sha(sha)
        if not s:
            return
        r = _ensure_repo(target_repo)
        bucket = expected_by_repo.setdefault(r, [])
        if s not in bucket:
            bucket.append(s)

    def _add_claimed_pr(target_repo: str, pr_id: str) -> None:
        p = pr_id.strip()
        if not p:
            return
        r = _ensure_repo(target_repo)
        bucket = claimed_prs_by_repo.setdefault(r, [])
        if p not in bucket:
            bucket.append(p)

    # 1. Single pass over hydrated PR & merged_prs snapshots
    for pr_map_key in ("merged_prs", "prs"):
        pr_map = issue.get(pr_map_key)
        if not isinstance(pr_map, Mapping):
            continue
        for pr in pr_map.values():
            if not isinstance(pr, Mapping) or pr.get("error"):
                continue
            pr_repo = str(pr.get("repo") or main_repo)
            if pr_map_key == "merged_prs" or pr.get("state") == "merged" or pr.get("merged") is True:
                if pr_repo:
                    merged_repos.add(pr_repo)
                _add_expected(pr_repo, pr.get("head"))
                _add_expected(pr_repo, pr.get("merge_commit_sha"))
                _add_expected(pr_repo, pr.get("squash_commit_sha"))

    # 2. Receipt-claimed PRs and commits from real schema field `receipt.outputs`
    for unit_id, attempts in folded.unit_attempts.items():
        if not is_merge_unit(unit_id):
            continue
        for att in attempts.values():
            rcpt = att.receipt
            if not isinstance(rcpt, Mapping) or att.late_delivery:
                continue
            target_repo = main_repo
            if isinstance(att.brief, Mapping) and isinstance(att.brief.get("repo"), str) and att.brief["repo"].strip():
                target_repo = att.brief["repo"].strip()
            outputs = rcpt.get("outputs")
            if outputs is not None:
                _collect_claims_from_output_item(
                    outputs,
                    default_repo=target_repo,
                    add_commit=_add_expected,
                    add_pr=_add_claimed_pr,
                )

    # 3. Resolve immutable anchor SHA per repo: local store -> issue metadata -> Git record refs/metadata
    anchors: dict[str, str] = {}
    issue_anchors = issue.get("baseline_anchors") if isinstance(issue.get("baseline_anchors"), Mapping) else {}
    git_ref_anchors: dict[str, str] = {}
    for rec in folded.records:
        for ref_item in rec.get("refs") or []:
            parsed_anchor = _extract_anchor_from_ref(ref_item)
            if parsed_anchor is not None and parsed_anchor[0] not in git_ref_anchors:
                git_ref_anchors[parsed_anchor[0]] = parsed_anchor[1]
        meta_anchors = rec.get("baseline_anchors")
        if isinstance(meta_anchors, Mapping):
            for rk, rv in meta_anchors.items():
                if isinstance(rk, str) and rk not in git_ref_anchors and (sha := _clean_sha(rv)):
                    git_ref_anchors[rk] = sha

    for r in repos:
        found = anchor_store.get_anchor(folded.ref, r, baseline_branch=baseline_branch)
        if not found and isinstance(issue_anchors.get(r), str):
            found = _clean_sha(issue_anchors.get(r))
        if not found and r in git_ref_anchors:
            found = git_ref_anchors[r]
        if found:
            anchors[r] = found

    return repos, anchors, expected_by_repo, claimed_prs_by_repo, merged_repos


def evaluate_issue_baseline_integrity(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    forge: Any | None,
    fallback_dir: Path | None = None,
    anchor_store: BaselineAnchorStore | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Pure read-only Check #2: verify baseline branch commits and receipt-claimed PRs/commits across all repos."""
    if forge is None or not callable(getattr(forge, "inspect_baseline_integrity", None)):
        return "unavailable", [
            {
                "category": "baseline_commits",
                "target": "baseline",
                "reason": "当前 Forge 未实现只读基线完整性检查接口 inspect_baseline_integrity（fail-closed）",
            }
        ]

    baseline_branch = default_baseline_branch(dict(issue))
    store = anchor_store or BaselineAnchorStore(fallback_dir=fallback_dir)
    repos, anchors, expected_by_repo, claimed_prs_by_repo, merged_repos = _collect_issue_baseline_inputs(
        issue, folded, store
    )
    is_fake = bool(getattr(forge, "self_hydrated_prs", False))

    mismatches: list[dict[str, Any]] = []
    repo_statuses: list[str] = []

    for repo in repos:
        exp_commits = expected_by_repo.get(repo, [])
        claimed_prs = claimed_prs_by_repo.get(repo, [])
        anchor_sha = anchors.get(repo)

        # Verify receipt-claimed PRs actually exist on platform
        for pr_id in claimed_prs:
            try:
                found_prs = forge.find_prs(repo, pr_id=pr_id, state="all")
            except ForgeError as exc:
                repo_statuses.append("unavailable")
                mismatches.append(
                    {
                        "category": "baseline_commits",
                        "target": f"{repo}:{pr_id}",
                        "reason": f"核验回执声称的 PR {pr_id} 失败（fail-closed）：{exc}",
                    }
                )
                continue
            if not found_prs:
                repo_statuses.append("fail")
                mismatches.append(
                    {
                        "category": "baseline_commits",
                        "target": f"{repo}:{pr_id}",
                        "reason": f"回执声称的 PR {pr_id} 在仓库 {repo} 平台不存在",
                    }
                )

        if not is_fake and repo not in merged_repos and not exp_commits and not anchor_sha:
            continue

        res = forge.inspect_baseline_integrity(
            repo,
            baseline_branch,
            anchor_sha=anchor_sha,
            expected_commits=tuple(exp_commits),
        )
        st = str(res.get("status") or "unavailable")
        if st == "unavailable":
            repo_statuses.append("unavailable")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": str(res.get("error") or f"基线 {repo}:{baseline_branch} 完整性核验不可用（fail-closed 阻断）"),
                }
            )
        elif st != "ok":
            repo_statuses.append("fail")
        else:
            repo_statuses.append("ok")

        if res.get("truncated") is True:
            repo_statuses.append("fail")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": f"基线 {repo}:{baseline_branch} 提交历史检查发生分页截断（fail-closed 阻断）",
                }
            )
        for item in res.get("unlinked_commits") or []:
            repo_statuses.append("fail")
            sha = item.get("sha") if isinstance(item, Mapping) else str(item)
            reason = item.get("reason") if isinstance(item, Mapping) and item.get("reason") else f"发现未经 PR 私推提交 {sha}"
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "commit": sha,
                    "reason": str(reason),
                }
            )
        for missing_sha in res.get("missing_expected_commits") or []:
            repo_statuses.append("fail")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "commit": str(missing_sha),
                    "reason": f"回执或 PR 声称的提交 {str(missing_sha)[:12]} 在仓库 {repo} 平台不存在",
                }
            )

    if not mismatches:
        return "pass", []
    if "fail" in repo_statuses:
        return "fail", mismatches
    return "unavailable", mismatches
