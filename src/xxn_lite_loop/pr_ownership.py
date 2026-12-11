"""Pure PR/MR ownership verification shared across hydration, carry-over, creation, receipt, merge, and cleanup."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .engine import (
    FoldedIssue,
    UnitAttempt,
    compute_branch_lineage,
    default_baseline_branch,
    is_valid_issue_baseline_branch,
)
from .forge import extract_pr_repo, pr_identity

__all__ = [
    "PrOwnershipResult",
    "body_has_provenance",
    "collect_bound_pr_evidence",
    "collect_bound_pr_identities",
    "collect_lineage_branches",
    "provenance_line",
    "resolve_unit_target_repo",
    "verify_pr_ownership",
]


@dataclass(frozen=True)
class PrOwnershipResult:
    ok: bool
    reason: str = ""
    matched_via: Literal["provenance", "ledger_binding", ""] = ""


def provenance_line(issue_ref: str) -> str:
    return f"Loop: {issue_ref}"


def body_has_provenance(body: Any, issue_ref: str) -> bool:
    if not isinstance(body, str) or not body or not issue_ref:
        return False
    pattern = re.compile(rf"(?m)^[ \t]*Loop:[ \t]*{re.escape(issue_ref)}[ \t]*$")
    return bool(pattern.search(body))


def _eq_repo(left: str, right: str, *, case_insensitive: bool = False) -> bool:
    return left.lower() == right.lower() if case_insensitive else left == right


def resolve_unit_target_repo(folded: FoldedIssue, unit_id: str, att: UnitAttempt | None) -> str:
    """Determine target repository for a merge unit attempt using brief metadata or the plan effective at `att`."""
    if att is not None and isinstance(att.brief, dict):
        brief_repo = att.brief.get("repo")
        if isinstance(brief_repo, str) and brief_repo.strip():
            return brief_repo.strip()
        workdir = att.brief.get("workdir")
        if isinstance(workdir, dict) and len(workdir) == 1:
            only_repo = next(iter(workdir.keys()))
            if isinstance(only_repo, str) and only_repo.strip():
                return only_repo.strip()
    eff_plan = folded.plan_effective_at(att.first_idx) if att is not None else folded.plan
    if eff_plan and isinstance(eff_plan.get("stages"), list):
        for st in eff_plan["stages"]:
            if isinstance(st, dict) and st.get("id") == unit_id:
                st_repo = st.get("repo")
                if isinstance(st_repo, str) and st_repo.strip():
                    return st_repo.strip()
                return str(folded.issue["repo"])
    if eff_plan is not folded.plan and folded.plan and isinstance(folded.plan.get("stages"), list):
        for st in folded.plan["stages"]:
            if isinstance(st, dict) and st.get("id") == unit_id:
                st_repo = st.get("repo")
                if isinstance(st_repo, str) and st_repo.strip():
                    return st_repo.strip()
    return str(folded.issue["repo"])


def _iter_lineage_attempts(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    *,
    include_carry_over_lineage: bool,
) -> list[UnitAttempt]:
    atts = folded.unit_attempts.get(unit_id) or {}
    collected: list[UnitAttempt] = []
    cur_num = attempt
    visited: set[int] = set()
    while cur_num not in visited:
        visited.add(cur_num)
        att = atts.get(cur_num)
        if att is not None:
            collected.append(att)
        if not include_carry_over_lineage:
            break
        _, should_carry, prev_num = compute_branch_lineage(folded, unit_id, cur_num)
        if not should_carry or prev_num is None or prev_num not in atts:
            break
        cur_num = prev_num
    return collected


def collect_lineage_branches(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    *,
    include_carry_over_lineage: bool = True,
) -> set[str]:
    """Collect explicit branch names recorded on briefs along the attempt's carry-over lineage."""
    branches: set[str] = set()
    for att in _iter_lineage_attempts(
        folded, unit_id, attempt, include_carry_over_lineage=include_carry_over_lineage
    ):
        br = str((att.brief or {}).get("branch") or "").strip()
        if br:
            branches.add(br)
    return branches


def collect_bound_pr_evidence(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    *,
    include_carry_over_lineage: bool = True,
    default_repo: str = "",
) -> dict[tuple[str, str], set[str]]:
    """Collect repo-qualified `(repo, pr_id) -> set[bound_head]` strictly from trusted ledger records.

    Trusted sources:
      - `receipt.delivery_pr` (Ruling D2.2)
      - `ask` (`merge_asks`) and user `confirm` (`confirms_by_ask`)
      - auto `confirm` (`merge_auto_confirms`)
      - `merge` failure record (`merge_failure`)

    NEVER trusts branch-looked-up `issue["prs"]` as historical ownership proof.
    """
    evidence: dict[tuple[str, str], set[str]] = {}

    def _add(repo_hint: str, raw_pr: Any, raw_head: Any = None) -> None:
        pr_str = str(raw_pr or "").strip()
        if not pr_str:
            return
        resolved_repo = extract_pr_repo(pr_str) or repo_hint or default_repo or str(folded.issue.get("repo") or "")
        pid = pr_identity(resolved_repo, pr_str)
        heads = evidence.setdefault(pid, set())
        head_str = str(raw_head or "").strip()
        if head_str:
            heads.add(head_str)

    for att in _iter_lineage_attempts(
        folded, unit_id, attempt, include_carry_over_lineage=include_carry_over_lineage
    ):
        att_repo = resolve_unit_target_repo(folded, unit_id, att)
        if isinstance(att.receipt, dict):
            delivery_pr = att.receipt.get("delivery_pr")
            if isinstance(delivery_pr, Mapping) and delivery_pr.get("pr"):
                _add(att_repo, delivery_pr.get("pr"), delivery_pr.get("head"))
        for ask_rec in att.merge_asks.values():
            if isinstance(ask_rec, Mapping) and ask_rec.get("pr"):
                _add(att_repo, ask_rec.get("pr"), ask_rec.get("head"))
                conf = folded.confirms_by_ask.get(str(ask_rec.get("key") or ""))
                if isinstance(conf, Mapping) and conf.get("pr"):
                    _add(att_repo, conf.get("pr"), conf.get("head"))
        for conf_rec in att.merge_auto_confirms.values():
            if isinstance(conf_rec, Mapping) and conf_rec.get("pr"):
                _add(att_repo, conf_rec.get("pr"), conf_rec.get("head"))
        if isinstance(att.merge_failure, Mapping) and att.merge_failure.get("pr"):
            _add(att_repo, att.merge_failure.get("pr"), att.merge_failure.get("head"))

    return evidence


def collect_bound_pr_identities(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    *,
    include_carry_over_lineage: bool = True,
    default_repo: str = "",
) -> set[tuple[str, str]]:
    return set(
        collect_bound_pr_evidence(
            folded,
            unit_id,
            attempt,
            include_carry_over_lineage=include_carry_over_lineage,
            default_repo=default_repo,
        ).keys()
    )


def _is_fork_pr(pr: Mapping[str, Any], expected_repo: str, *, case_insensitive_repo: bool) -> bool:
    if pr.get("is_fork") is True or pr.get("from_fork") is True or pr.get("cross_repository") is True:
        return True
    head_repo = str(pr.get("head_repo") or "").strip()
    if head_repo and expected_repo and not _eq_repo(head_repo, expected_repo, case_insensitive=case_insensitive_repo):
        return True
    source_pid = pr.get("source_project_id")
    target_pid = pr.get("target_project_id")
    if source_pid is not None and target_pid is not None and source_pid != target_pid:
        return True
    return False


def verify_pr_ownership(
    pr: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    issue_ref: str,
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    expected_repo: str,
    expected_head_branch: str | None = None,
    expected_base_branch: str | None = None,
    check_base_branch: bool = True,
    require_exact_head: bool = False,
    expected_head: str | None = None,
    include_carry_over_lineage: bool = True,
    case_insensitive_repo: bool = False,
) -> PrOwnershipResult:
    """Enforce the 4 unified PR ownership invariants (Ruling D2):
      1. Reject fork PRs;
      2. PR repo must match the unit's actual target repository (cross-repo allowed);
      3. Non-empty `head_branch` and `base_branch` must match the unit branch / demand `loop/*` baseline;
      4. Body contains canonical `Loop: <issue_ref>`, OR PR is explicitly bound in trusted ledger records
         (with exact `head` check enforced strictly for merge paths when `require_exact_head=True`).
    """
    pr_id = str(pr.get("pr") or "").strip()
    pr_label = pr_id or f"{unit_id}#{attempt}"
    remedy = f"如确属本需求，请在 PR 正文补一行 `{provenance_line(issue_ref)}`"

    if _is_fork_pr(pr, expected_repo, case_insensitive_repo=case_insensitive_repo):
        return PrOwnershipResult(False, f"PR {pr_label} 来自 fork 仓库，拒绝归属本需求（仅接受同仓 PR）")

    actual_repo = str(pr.get("repo") or extract_pr_repo(pr_id) or "").strip()
    if actual_repo and expected_repo and not _eq_repo(actual_repo, expected_repo, case_insensitive=case_insensitive_repo):
        return PrOwnershipResult(
            False,
            f"PR {pr_label} 所属仓 {actual_repo!r} 与单元目标仓 {expected_repo!r} 不符，拒绝归属本需求",
        )

    actual_head_branch = str(pr.get("head_branch") or "").strip()
    if actual_head_branch:
        allowed_branches = collect_lineage_branches(
            folded, unit_id, attempt, include_carry_over_lineage=include_carry_over_lineage
        )
        if expected_head_branch:
            allowed_branches.add(expected_head_branch)
        if allowed_branches and actual_head_branch not in allowed_branches:
            return PrOwnershipResult(
                False,
                f"PR {pr_label} 源分支 {actual_head_branch!r} 与单元期望工作分支 {sorted(allowed_branches)!r} 不符，拒绝归属本需求",
            )

    actual_base_branch = str(pr.get("base_branch") or "").strip()
    eff_base = expected_base_branch or str(issue.get("baseline_branch") or "").strip() or default_baseline_branch(dict(issue))
    if check_base_branch and actual_base_branch:
        if not is_valid_issue_baseline_branch(dict(issue), actual_base_branch) or (
            eff_base and actual_base_branch != eff_base
        ):
            return PrOwnershipResult(
                False,
                f"PR {pr_label} 目标基线 {actual_base_branch!r} 与期望需求基线 {eff_base!r} 不符，拒绝归属本需求",
            )

    if body_has_provenance(pr.get("body"), issue_ref):
        return PrOwnershipResult(True, "", "provenance")

    if not pr_id:
        return PrOwnershipResult(
            False,
            f"PR 缺少编号且正文缺少规范溯源行 `{provenance_line(issue_ref)}`（{remedy}）",
        )

    pr_repo_for_id = actual_repo or expected_repo or str(issue.get("repo") or "")
    bound_evidence = collect_bound_pr_evidence(
        folded,
        unit_id,
        attempt,
        include_carry_over_lineage=include_carry_over_lineage,
        default_repo=expected_repo,
    )
    pid = pr_identity(pr_repo_for_id, pr_id)
    matched_heads: set[str] | None = bound_evidence.get(pid)
    if matched_heads is None and case_insensitive_repo:
        pid_lower = (pid[0].lower(), pid[1].lower())
        for cand_pid, cand_heads in bound_evidence.items():
            if (cand_pid[0].lower(), cand_pid[1].lower()) == pid_lower:
                matched_heads = cand_heads
                break
    if matched_heads is None:
        return PrOwnershipResult(
            False,
            f"PR {pr_label} 正文缺少规范溯源行 `{provenance_line(issue_ref)}`，且有效账本中无历史绑定记录（{remedy}）",
        )

    if require_exact_head:
        actual_head = str(pr.get("head") or "").strip()
        bound_heads = matched_heads
        if not actual_head:
            return PrOwnershipResult(
                False,
                f"历史无溯源标记 PR {pr_label} 缺少 head 提交，无法核验合并归属（{remedy}）",
            )
        if expected_head and actual_head != expected_head:
            return PrOwnershipResult(
                False,
                f"历史无溯源标记 PR {pr_label} 的 head {actual_head!r} 与期望提交 {expected_head!r} 不符（{remedy}）",
            )
        if not bound_heads or actual_head not in bound_heads:
            return PrOwnershipResult(
                False,
                f"历史无溯源标记 PR {pr_label} 的 head {actual_head!r} 未命中有效账本绑定提交 {sorted(bound_heads)!r}（{remedy}）",
            )

    return PrOwnershipResult(True, "", "ledger_binding")
