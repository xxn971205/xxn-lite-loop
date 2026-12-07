"""Immutable baseline start anchors and issue-level Check #2 (baseline_commits) reconciliation."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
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
from .store import now_iso
from .write_log import canonicalize_issue_ref, resolve_loop_storage_dir

__all__ = [
    "BASELINE_ANCHORS_FILENAME",
    "BaselineAnchorStore",
    "GITHUB_COMPARE_MAX_COMMITS",
    "GITLAB_COMPARE_MAX_COMMITS",
    "evaluate_issue_baseline_integrity",
    "inspect_fake_baseline_integrity",
    "inspect_github_baseline_integrity",
    "inspect_gitlab_baseline_integrity",
]

BASELINE_ANCHORS_FILENAME = "baseline-anchors.json"


class BaselineAnchorStore:
    """Append-only / immutable anchor registry mapping `(issue_ref, repo, baseline_branch) -> anchor_sha`."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        base = resolve_loop_storage_dir(fallback_dir=self._fallback_dir)
        return base / "state" / BASELINE_ANCHORS_FILENAME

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
        """Record an immutable baseline anchor SHA once per `(issue_ref, repo)`.

        Returns `(effective_anchor_sha, newly_recorded)`. If an anchor already exists for the
        same `(issue_ref, repo, baseline_branch)` with a different SHA, raises ValueError.
        """
        clean_sha = _clean_sha(anchor_sha)
        if not clean_sha:
            raise ValueError("anchor_sha must be non-empty")
        canon = canonicalize_issue_ref(issue_ref)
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
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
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


def _extract_issue_repos_and_anchors(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    anchor_store: BaselineAnchorStore,
) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    """Return `(participating_repos, anchors_by_repo, expected_commits_by_repo)`."""
    main_repo = str(issue.get("repo") or "")
    repos: list[str] = []
    if main_repo:
        repos.append(main_repo)
    for r in (folded.intake or {}).get("repos") or []:
        if isinstance(r, str) and r.strip() and r.strip() not in repos:
            repos.append(r.strip())

    baseline_branch = default_baseline_branch(dict(issue))
    expected_by_repo: dict[str, list[str]] = {r: [] for r in repos}

    def _add_expected(target_repo: str, sha: Any) -> None:
        s = _clean_sha(sha)
        if not s:
            return
        if target_repo and target_repo not in repos:
            repos.append(target_repo)
            expected_by_repo[target_repo] = []
        bucket = expected_by_repo.setdefault(target_repo or main_repo, [])
        if s not in bucket:
            bucket.append(s)

    for pr_map_key in ("merged_prs", "prs"):
        pr_map = issue.get(pr_map_key)
        if not isinstance(pr_map, Mapping):
            continue
        for pr in pr_map.values():
            if not isinstance(pr, Mapping) or pr.get("error"):
                continue
            pr_repo = str(pr.get("repo") or main_repo)
            if pr.get("state") == "merged" or pr.get("merged") is True or pr_map_key == "merged_prs":
                _add_expected(pr_repo, pr.get("head"))
                _add_expected(pr_repo, pr.get("merge_commit_sha"))
                _add_expected(pr_repo, pr.get("squash_commit_sha"))

    for unit_id, attempts in folded.unit_attempts.items():
        if not is_merge_unit(unit_id):
            continue
        for att in attempts.values():
            rcpt = att.receipt
            if not isinstance(rcpt, Mapping) or att.late_delivery:
                continue
            target_repo = str(
                rcpt.get("repo")
                or (att.brief.get("repo") if isinstance(att.brief, Mapping) else "")
                or main_repo
            )
            for fld in ("head", "commit", "merge_commit_sha", "squash_commit_sha"):
                _add_expected(target_repo, rcpt.get(fld))
            extra_commits = rcpt.get("commits")
            if isinstance(extra_commits, list):
                for c in extra_commits:
                    _add_expected(target_repo, c)

    anchors: dict[str, str] = {}
    issue_anchors = issue.get("baseline_anchors") if isinstance(issue.get("baseline_anchors"), Mapping) else {}
    for r in repos:
        found = anchor_store.get_anchor(folded.ref, r, baseline_branch=baseline_branch)
        if not found and isinstance(issue_anchors.get(r), str):
            found = _clean_sha(issue_anchors.get(r))
        if not found:
            for rec in reversed(folded.records):
                meta_anchors = rec.get("baseline_anchors")
                if isinstance(meta_anchors, Mapping) and _clean_sha(meta_anchors.get(r)):
                    found = _clean_sha(meta_anchors.get(r))
                    break
        if found:
            anchors[r] = found

    return repos, anchors, expected_by_repo


def evaluate_issue_baseline_integrity(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    forge: Any | None,
    fallback_dir: Path | None = None,
    anchor_store: BaselineAnchorStore | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Pure read-only Check #2: verify baseline branch commits and claimed PR commits across all repos."""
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
    repos, anchors, expected_by_repo = _extract_issue_repos_and_anchors(issue, folded, store)

    main_repo = str(issue.get("repo") or "")
    merged_repos: set[str] = set()
    for pr_map_key in ("merged_prs", "prs"):
        pr_map = issue.get(pr_map_key)
        if not isinstance(pr_map, Mapping):
            continue
        for pr in pr_map.values():
            if not isinstance(pr, Mapping) or pr.get("error"):
                continue
            if pr_map_key == "merged_prs" or pr.get("state") == "merged" or pr.get("merged") is True:
                if pr_repo := str(pr.get("repo") or main_repo):
                    merged_repos.add(pr_repo)
    is_fake = bool(getattr(forge, "self_hydrated_prs", False))

    mismatches: list[dict[str, Any]] = []
    saw_unavailable = False

    for repo in repos:
        exp_commits = expected_by_repo.get(repo, [])
        anchor_sha = anchors.get(repo)
        if not is_fake and repo not in merged_repos and not exp_commits and not anchor_sha:
            continue
        res = forge.inspect_baseline_integrity(
            repo,
            baseline_branch,
            anchor_sha=anchor_sha,
            expected_commits=tuple(exp_commits),
        )
        st = str(res.get("status") or "unavailable")
        if res.get("truncated") is True:
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": f"基线 {repo}:{baseline_branch} 提交历史检查发生分页截断（fail-closed 阻断）",
                }
            )
        if st == "unavailable":
            saw_unavailable = True
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": str(res.get("error") or f"基线 {repo}:{baseline_branch} 完整性核验不可用（fail-closed 阻断）"),
                }
            )
        for item in res.get("unlinked_commits") or []:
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
    return (
        "unavailable"
        if saw_unavailable and all("不可用" in m["reason"] or "锚点" in m["reason"] for m in mismatches)
        else "fail"
    ), mismatches
