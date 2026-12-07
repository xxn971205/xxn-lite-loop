"""5.11 deep retrospective objective 4-dimension metrics collector and aggregator.

All issue ledger data flows strictly through `action_recheck.fold_issue_for_command` /
`hydrate_and_fold_issue` so valid `void` comments and verified `duplicate_delivery`
comments are excluded identically to `loop status` / `loop next` / `loop patrol`.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .action_recheck import fold_issue_for_command, hydrate_and_fold_issue
from .engine import BRIEF_KEY_RE, FoldedIssue, UnitAttempt, _valid_patrols_for_attempt, default_work_branch, is_merge_unit
from .forge import ALLOW_NO_CI_DETAIL_MARKER, ForgeError, HostSessionSnapshot, extract_pr_repo
from .pr_hydration import resolve_expected_base_branch, resolve_target_repo
from .schema import (
    DESIGN_RECONFIRM_ASK_KEY_RE, DESIGN_RECONFIRM_AUTO_KEY_RE, VALID_MERGE_REASONS,
    encode_repo_path, is_delivery_substage, is_fix_batch_unit,
)
from .write_log import (
    WriteLogStore, find_verified_duplicate_cids, load_write_log_entries, resolve_write_log_store,
)

NOT_PROVIDED = "未提供"
CI_FIRST_PASS_SCOPE = "按第 1 轮最终 head 判定"
LONG_WAIT_THRESHOLD_SECONDS = 3 * 24 * 3600

_CI_FAIL_REASON = "CI 不过"
assert _CI_FAIL_REASON in VALID_MERGE_REASONS

_PATROL_EFFECT_REF_KINDS = frozenset({"stopped", "ruling", "ask", "confirm", "bell", "plan"})
_PATROL_ABNORMAL_STOP_KEYWORDS = ("失联", "上下文过长", "偏离", "轮数过多", "对账不符")
_NORMAL_DELIVERY_STOP_KEYWORDS = ("已交回", "已交回执", "已交裁决", "正常交回")
_REJECTION_RULING_OUTCOMES = frozenset({"返工", "改计划"})


@contextmanager
def _readonly_forge_guard(forge: Any) -> Iterator[None]:
    """Ensure read-only collection never mutates FakeForge fault-injection state on disk."""
    if forge is None or not hasattr(forge, "read_only"):
        yield
        return
    prev = getattr(forge, "read_only", False)
    forge.read_only = True
    try:
        yield
    finally:
        forge.read_only = prev


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _merge_intervals_seconds(intervals: Sequence[tuple[datetime, datetime]]) -> float:
    valid = sorted((s, e) for s, e in intervals if e >= s)
    if not valid:
        return 0.0
    cur_s, cur_e = valid[0]
    total = 0.0
    for s, e in valid[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
    return round(total + (cur_e - cur_s).total_seconds(), 3)


def _stage_bucket(unit_id: str) -> str:
    if is_fix_batch_unit(unit_id):
        return "3.修"
    if is_delivery_substage(unit_id) or unit_id == "3":
        return "3"
    return "裁决" if unit_id.startswith("裁决:") else unit_id


def _is_nonneg_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _ratio_or_not_provided(passed: int, total: int) -> float | str:
    return NOT_PROVIDED if total <= 0 else round(passed / total, 4)


def _extract_attempt_pr_meta(
    folded: FoldedIssue, unit_id: str, att_num: int, att: UnitAttempt | None
) -> dict[str, str]:
    ua_key = f"{unit_id}#{att_num}"
    merged_entry = folded.merged_prs.get(ua_key)
    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else {}
    hydrated_pr = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None

    pr_id = repo = branch = head = ""
    for src in (merged_entry, hydrated_pr):
        if isinstance(src, Mapping):
            pr_id = pr_id or str(src.get("pr") or "")
            repo = repo or str(src.get("repo") or "")
            branch = branch or str(src.get("branch") or "")
            head = head or str(src.get("head") or "")

    if att is not None:
        if att.brief and not branch and isinstance(att.brief.get("branch"), str):
            branch = att.brief["branch"]
        for ask_rec in att.merge_asks.values():
            pr_id = pr_id or str(ask_rec.get("pr") or "")
            head = head or str(ask_rec.get("head") or "")
            conf_rec = folded.confirms_by_ask.get(ask_rec.get("key", ""))
            if isinstance(conf_rec, Mapping):
                pr_id = pr_id or str(conf_rec.get("pr") or "")
                head = head or str(conf_rec.get("head") or "")
        for auto_rec in att.merge_auto_confirms.values():
            pr_id = pr_id or str(auto_rec.get("pr") or "")
            head = head or str(auto_rec.get("head") or "")
        if att.merge_failure and not pr_id:
            pr_id = str(att.merge_failure.get("pr") or "")

    if not branch and is_merge_unit(unit_id) and att is not None and att.brief is not None:
        branch = default_work_branch(folded.issue, unit_id, 1) or ""

    resolved_repo = (
        repo
        or (extract_pr_repo(pr_id) if pr_id else "")
        or resolve_target_repo(folded, unit_id, att)
        or str(folded.issue.get("repo") or "")
    )
    return {"pr_id": pr_id, "repo": resolved_repo, "branch": branch, "head": head}


def _is_issue_baseline_branch(issue: Mapping[str, Any], base_branch: str) -> bool:
    """Return True iff `base_branch` belongs strictly to THIS issue's `loop/<repo>-<num>-*` baseline."""
    if not base_branch:
        return False
    explicit = issue.get("baseline_branch")
    if isinstance(explicit, str) and explicit.strip():
        return base_branch == explicit.strip()
    main_repo = str(issue.get("repo") or "")
    num = issue.get("number")
    if not main_repo or not isinstance(num, int) or isinstance(num, bool):
        return False
    return base_branch.startswith(f"loop/{encode_repo_path(main_repo)}-{num}-")


def _recorded_att_heads(folded: FoldedIssue, ua_key: str, att: UnitAttempt) -> set[str]:
    heads: set[str] = set()
    merged_entry = folded.merged_prs.get(ua_key)
    if isinstance(merged_entry, Mapping) and merged_entry.get("head"):
        heads.add(str(merged_entry["head"]))
    for ask_rec in att.merge_asks.values():
        if ask_rec.get("head"):
            heads.add(str(ask_rec["head"]))
        conf_rec = folded.confirms_by_ask.get(ask_rec.get("key", ""))
        if isinstance(conf_rec, Mapping) and conf_rec.get("head"):
            heads.add(str(conf_rec["head"]))
    for auto_rec in att.merge_auto_confirms.values():
        if auto_rec.get("head"):
            heads.add(str(auto_rec["head"]))
    return heads


def _safe_get_pr(forge: Any | None, issue_ref: str, ua_key: str, meta: Mapping[str, str]) -> Mapping[str, Any] | None:
    if forge is None or not hasattr(forge, "get_pr"):
        return None
    try:
        res = forge.get_pr(
            issue_ref, ua_key, repo=meta.get("repo") or None, branch=meta.get("branch") or None, pr_id=meta.get("pr_id") or None,
        )
    except Exception:
        return None
    return res if isinstance(res, Mapping) and not res.get("error") else None


def _is_attempt_merged_on_platform(
    folded: FoldedIssue, forge: Any | None, unit_id: str, att_num: int, att: UnitAttempt | None
) -> tuple[bool, str]:
    """Confirm whether `(unit_id, att_num)` itself merged into THIS issue's baseline branch,
    covering pre-redo historical attempts omitted from `folded.merged_prs` without attributing
    a later attempt's carried-over PR merge to an earlier aborted attempt.
    """
    ua_key = f"{unit_id}#{att_num}"
    if ua_key in folded.merged_prs:
        me = folded.merged_prs[ua_key]
        return True, str(me.get("pr") or "") if isinstance(me, Mapping) else ""

    # An attempt with neither a non-late receipt nor any merge confirmation of its own cannot have merged
    has_own_merge_bind = bool(att is not None and (att.merge_asks or att.merge_auto_confirms))
    has_own_receipt = bool(att is not None and att.receipt is not None and not att.late_delivery)
    if not (has_own_merge_bind or has_own_receipt):
        return False, ""

    meta = _extract_attempt_pr_meta(folded, unit_id, att_num, att)
    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else {}
    pr_entry = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None
    if not isinstance(pr_entry, Mapping) or pr_entry.get("error"):
        if not (meta["pr_id"] or meta["branch"]):
            return False, ""
        pr_entry = _safe_get_pr(forge, folded.ref, ua_key, meta)
    if not isinstance(pr_entry, Mapping) or pr_entry.get("error"):
        return False, ""
    if not (pr_entry.get("state") == "merged" or pr_entry.get("merged") is True):
        return False, ""
    if pr_entry.get("merged_by") and str(pr_entry["merged_by"]) != ua_key:
        return False, ""
    if not _is_issue_baseline_branch(folded.issue, str(pr_entry.get("base_branch") or "")):
        return False, ""

    pr_id = str(pr_entry.get("pr") or meta["pr_id"] or "")
    if meta["pr_id"] and pr_id and pr_id != meta["pr_id"]:
        return False, ""
    # Do not attribute a PR that was merged by a later attempt of the same unit
    by_att = folded.unit_attempts.get(unit_id) or {}
    for ln in by_att:
        if ln <= att_num:
            continue
        l_ua = f"{unit_id}#{ln}"
        l_merged = folded.merged_prs.get(l_ua)
        if isinstance(l_merged, Mapping) and pr_id and str(l_merged.get("pr") or "") == pr_id:
            return False, ""
        l_pr = prs_map.get(l_ua) if isinstance(prs_map, Mapping) else None
        if isinstance(l_pr, Mapping) and pr_id and str(l_pr.get("pr") or "") == pr_id and (
            l_pr.get("state") == "merged" or l_pr.get("merged") is True
        ):
            return False, ""
    recorded_heads = _recorded_att_heads(folded, ua_key, att) if att is not None else set()
    pr_head = str(pr_entry.get("head") or "")
    if recorded_heads and (not pr_head or pr_head not in recorded_heads):
        return False, ""
    return True, pr_id


def _evaluate_ci_first_pass(folded: FoldedIssue, forge: Any | None) -> dict[str, Any]:
    """Compute platform required CI first-pass rate strictly bound to attempt==1 head."""
    passed = total = 0
    unevidenced_units: list[str] = []
    details: dict[str, dict[str, Any]] = {}

    ci_fail_att1_units = {
        str(rec.get("unit") or rec.get("stage") or "")
        for rec in folded.records
        if rec.get("kind") == "merge" and rec.get("attempt") == 1 and rec.get("reason") == _CI_FAIL_REASON
        and is_merge_unit(str(rec.get("unit") or rec.get("stage") or ""))
    }
    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else {}

    def _mark_unevidenced(u_id: str, reason: str) -> None:
        unevidenced_units.append(u_id)
        details[u_id] = {"status": NOT_PROVIDED, "reason": reason}

    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if not is_merge_unit(unit_id) or (att1 := by_att.get(1)) is None:
            continue
        if unit_id in ci_fail_att1_units:
            total += 1
            details[unit_id] = {"status": "failed", "source": "ledger_merge_failure"}
            continue

        ua1_key = f"{unit_id}#1"
        att1_meta = _extract_attempt_pr_meta(folded, unit_id, 1, att1)
        later_nums = sorted(a for a in by_att if a >= 2)
        if later_nums:
            # Conservative attempt>=2 rule (R4 Note #2): only allow when attempt==1 genuinely merged via distinct PR
            att1_merged, att1_pr_id = _is_attempt_merged_on_platform(folded, forge, unit_id, 1, att1)
            if not att1_merged or not att1_pr_id:
                _mark_unevidenced(unit_id, "conservative_attempt_ge_2_unmerged_or_unknown_pr")
                continue
            att1_meta = {**att1_meta, "pr_id": att1_pr_id}
            shared_or_unknown = False
            for n in later_nums:
                l_meta = _extract_attempt_pr_meta(folded, unit_id, n, by_att.get(n))
                l_pr_id = l_meta["pr_id"]
                if not l_pr_id:
                    l_live = _safe_get_pr(forge, folded.ref, f"{unit_id}#{n}", l_meta)
                    if isinstance(l_live, Mapping):
                        l_pr_id = str(l_live.get("pr") or "")
                if not l_pr_id or l_pr_id == att1_pr_id:
                    shared_or_unknown = True
                    break
            if shared_or_unknown:
                _mark_unevidenced(unit_id, "conservative_attempt_ge_2_shared_or_unknown_pr")
                continue

        if forge is None or not hasattr(forge, "check_pr_required_ci"):
            _mark_unevidenced(unit_id, "no_forge_ci_reader")
            continue

        cur_pr = prs_map.get(ua1_key) if isinstance(prs_map, Mapping) else None
        recorded_heads = _recorded_att_heads(folded, ua1_key, att1)
        if not (att1_meta["pr_id"] or att1_meta["branch"] or isinstance(cur_pr, Mapping)):
            _mark_unevidenced(unit_id, "no_attempt_1_pr_locator")
            continue

        hydrated_head = str(cur_pr.get("head") or "") if isinstance(cur_pr, Mapping) else ""
        pre_pr = _safe_get_pr(forge, folded.ref, ua1_key, att1_meta)
        pre_head = str(pre_pr.get("head") or "") if isinstance(pre_pr, Mapping) else hydrated_head
        if recorded_heads and (not pre_head or pre_head not in recorded_heads) and hasattr(forge, "get_pr"):
            _mark_unevidenced(unit_id, "head_mismatch_from_attempt_1")
            continue
        if hydrated_head and pre_head and pre_head != hydrated_head:
            _mark_unevidenced(unit_id, "head_mismatch_from_attempt_1")
            continue

        try:
            ok, reason, detail = forge.check_pr_required_ci(
                folded.ref, ua1_key,
                repo=att1_meta["repo"] or None, branch=att1_meta["branch"] or None, pr_id=att1_meta["pr_id"] or None,
            )
        except Exception:
            _mark_unevidenced(unit_id, "forge_ci_query_error")
            continue

        # Post-query head re-check guards against a new commit landing between hydration and check_pr_required_ci
        if hasattr(forge, "get_pr"):
            post_pr = _safe_get_pr(forge, folded.ref, ua1_key, att1_meta)
            post_head = str(post_pr.get("head") or "") if isinstance(post_pr, Mapping) else ""
            if not post_head:
                _mark_unevidenced(unit_id, "head_unverifiable_after_ci_query")
                continue
            if recorded_heads and post_head not in recorded_heads:
                _mark_unevidenced(unit_id, "head_changed_during_ci_query")
                continue
            if (pre_head and post_head != pre_head) or (hydrated_head and post_head != hydrated_head):
                _mark_unevidenced(unit_id, "head_changed_during_ci_query")
                continue

        if reason == _CI_FAIL_REASON:
            total += 1
            details[unit_id] = {"status": "failed", "source": "forge_check_pr_required_ci"}
        elif ok is True:
            if ALLOW_NO_CI_DETAIL_MARKER in str(detail or ""):
                _mark_unevidenced(unit_id, "allow_no_ci_without_pipeline")
            else:
                total += 1
                passed += 1
                details[unit_id] = {"status": "passed", "source": "forge_check_pr_required_ci"}
        else:
            _mark_unevidenced(unit_id, str(reason or "no_ci_evidence"))

    return {
        "passed": passed,
        "total": total,
        "rate": _ratio_or_not_provided(passed, total),
        "scope": CI_FIRST_PASS_SCOPE,
        "unevidenced_units": unevidenced_units,
        "units": details,
    }


def _collect_quality_defects(folded: FoldedIssue, forge: Any | None) -> dict[str, Any]:
    checks_passed = checks_total = 0
    review_first_passed = review_first_total = total_review_rounds = total_review_blocking = 0

    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if is_merge_unit(unit_id):
            att1 = by_att.get(1)
            if att1 is not None and att1.receipt is not None and not att1.late_delivery:
                checks = att1.receipt.get("checks")
                if isinstance(checks, list) and checks:
                    checks_total += 1
                    if att1.receipt.get("status") != "卡住" and all(
                        isinstance(c, Mapping) and c.get("ok") is True for c in checks
                    ):
                        checks_passed += 1

        unit_first_r1: dict[str, Any] | None = None
        for att_n in sorted(by_att):
            for rev in by_att[att_n].reviews:
                total_review_rounds += 1
                blk = rev.get("blocking", 0)
                if isinstance(blk, int) and not isinstance(blk, bool) and blk > 0:
                    total_review_blocking += blk
                if is_merge_unit(unit_id) and unit_first_r1 is None and rev.get("round") == 1:
                    unit_first_r1 = rev
        if unit_first_r1 is not None:
            review_first_total += 1
            if unit_first_r1.get("pass") is True and unit_first_r1.get("blocking", 0) == 0:
                review_first_passed += 1

    stage5_first_brief_idx = next(
        (idx for idx, rec in enumerate(folded.records) if rec.get("kind") == "brief" and str(rec.get("stage") or "") == "5"),
        None,
    )
    stage5_entered = stage5_first_brief_idx is not None
    late_attempts = {
        (u_id, att_n) for u_id, by_att in folded.unit_attempts.items()
        for att_n, att in by_att.items() if att.late_delivery
    }
    first_problem_by_pid: dict[str, tuple[int, dict[str, Any]]] = {}
    for idx, rec in enumerate(folded.records):
        if rec.get("kind") != "problem":
            continue
        pid = rec.get("pid")
        if not isinstance(pid, str) or pid not in folded.problems or pid in first_problem_by_pid:
            continue
        u_id, att_n = str(rec.get("stage") or ""), rec.get("attempt")
        if u_id and isinstance(att_n, int) and (u_id, att_n) in late_attempts:
            continue
        first_problem_by_pid[pid] = (idx, rec)

    env_verify_defect_count = stage5_escape_count = 0
    stage5_escape_pids: list[str] = []
    for pid in sorted(folded.problems):
        first_entry = first_problem_by_pid.get(pid)
        if first_entry is None:
            continue
        first_idx, first_rec = first_entry
        if first_rec.get("by") == "阶段" and str(first_rec.get("stage") or "") == "4":
            env_verify_defect_count += 1
        elif stage5_entered and stage5_first_brief_idx is not None and first_idx >= stage5_first_brief_idx:
            stage5_escape_count += 1
            stage5_escape_pids.append(pid)

    triage_counts: dict[str, int] = {"修": 0, "不修": 0, "有争议": 0, "改设计": 0}
    for prob in folded.problems.values():
        triage_counts[prob.triage] = triage_counts.get(prob.triage, 0) + 1

    return {
        "checks_first_pass": {"passed": checks_passed, "total": checks_total, "rate": _ratio_or_not_provided(checks_passed, checks_total)},
        "ci_first_pass": _evaluate_ci_first_pass(folded, forge),
        "review_first_pass": {"passed": review_first_passed, "total": review_first_total, "rate": _ratio_or_not_provided(review_first_passed, review_first_total)},
        "total_review_rounds": total_review_rounds,
        "total_review_blocking": total_review_blocking,
        "env_verify_defect_count": env_verify_defect_count,
        "stage5_entered": stage5_entered,
        "stage5_escape_count": stage5_escape_count,
        "stage5_escape_pids": stage5_escape_pids,
        "defect_root_cause_counts": {"by_triage": triage_counts, "technical_root_causes": NOT_PROVIDED},
    }


def _collect_rework_rejections(folded: FoldedIssue) -> dict[str, Any]:
    reopen_by_unit: dict[str, int] = {}
    reopen_by_stage: dict[str, int] = {}
    reopen_ge_2_units: list[str] = []
    merge_failed_attempts = {
        (str(rec.get("unit") or rec.get("stage") or ""), int(rec["attempt"]))
        for rec in folded.records
        if rec.get("kind") == "merge" and (rec.get("unit") or rec.get("stage")) and isinstance(rec.get("attempt"), int)
    }
    stage_attempts: Counter[str] = Counter()
    stage_rejected: Counter[str] = Counter()

    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if unit_id == "跟进":
            continue
        bucket = _stage_bucket(unit_id)
        if not unit_id.startswith("裁决:"):
            reopens = max(0, len(by_att) - 1)
            reopen_by_unit[unit_id] = reopens
            reopen_by_stage[bucket] = reopen_by_stage.get(bucket, 0) + reopens
            if reopens >= 2:
                reopen_ge_2_units.append(unit_id)

        for att_n, att in sorted(by_att.items()):
            if att.brief is None and att.receipt is None and att.ruling is None:
                continue
            stage_attempts[bucket] += 1
            has_reject_confirm = any(
                (conf := folded.confirms_by_ask.get(ak)) is not None and conf.get("decision") == "拒绝"
                for ak in att.asks
            )
            has_reject_ruling = any(
                ru_att.ruling is not None and not ru_att.late_delivery and ru_att.ruling.get("outcome") in _REJECTION_RULING_OUTCOMES
                for ru_unit in folded.ruling_units_by_parent.get((unit_id, att_n), ())
                for ru_att in (folded.unit_attempts.get(ru_unit) or {}).values()
            )
            if (
                (att.receipt is not None and att.receipt.get("status") == "卡住")
                or has_reject_confirm or has_reject_ruling
                or att.merge_failure is not None or (unit_id, att_n) in merge_failed_attempts
            ):
                stage_rejected[bucket] += 1

    rejection_by_stage = {
        b: {"rejected": stage_rejected[b], "attempts": stage_attempts[b], "rate": _ratio_or_not_provided(stage_rejected[b], stage_attempts[b])}
        for b in sorted(stage_attempts)
    }

    ruling_by_outcome: Counter[str] = Counter()
    ruling_count = 0
    for unit_id, by_att in folded.unit_attempts.items():
        if unit_id.startswith("裁决:"):
            for att in by_att.values():
                if att.ruling is not None and not att.late_delivery:
                    ruling_count += 1
                    if outcome := str(att.ruling.get("outcome") or ""):
                        ruling_by_outcome[outcome] += 1

    reconfirm_map: dict[str, dict[str, Any]] = {}
    for rec in folded.records:
        kind, key = rec.get("kind"), str(rec.get("key") or "")
        m = (
            DESIGN_RECONFIRM_ASK_KEY_RE.match(key) if kind == "ask"
            else (DESIGN_RECONFIRM_AUTO_KEY_RE.match(key) if kind == "confirm" else None)
        )
        if m:
            node_name, dver = m.group(1), m.group(2)
            entry = reconfirm_map.setdefault(dver, {"design_version": dver, "nodes": [], "keys": []})
            if node_name not in entry["nodes"]:
                entry["nodes"].append(node_name)
            if key not in entry["keys"]:
                entry["keys"].append(key)

    reconfirm_events = [reconfirm_map[k] for k in sorted(reconfirm_map)]
    return {
        "reopen_by_stage": reopen_by_stage,
        "reopen_by_unit": reopen_by_unit,
        "reopen_ge_2_units": sorted(reopen_ge_2_units),
        "rejection_by_stage": rejection_by_stage,
        "ruling_count": ruling_count,
        "ruling_by_outcome": dict(sorted(ruling_by_outcome.items())),
        "design_reconfirm_count": len(reconfirm_events),
        "reconfirm_events": reconfirm_events,
    }


def _is_abnormal_patrol_stop_reason(reason: Any) -> bool:
    if not isinstance(reason, str) or not reason.strip():
        return False
    if any(kw in reason for kw in _NORMAL_DELIVERY_STOP_KEYWORDS):
        return False
    return any(kw in reason for kw in _PATROL_ABNORMAL_STOP_KEYWORDS)


def _patrol_target_attempt(rec: Mapping[str, Any]) -> tuple[str, int] | None:
    if m := BRIEF_KEY_RE.match(str(rec.get("target") or "")):
        return m.group(1), int(m.group(2))
    stage, att_n = str(rec.get("stage") or ""), rec.get("attempt")
    return (stage, att_n) if stage and isinstance(att_n, int) and not isinstance(att_n, bool) else None


def _collect_duration_bottlenecks(folded: FoldedIssue) -> dict[str, Any]:
    dated = [(idx, dt, rec) for idx, rec in enumerate(folded.records) if (dt := _parse_iso_dt(rec.get("at"))) is not None]
    start_dt = (_parse_iso_dt(folded.intake.get("at")) if folded.intake else None) or (dated[0][1] if dated else None)
    is_closed = folded.close is not None
    end_dt = _parse_iso_dt(folded.close.get("at")) if folded.close else (dated[-1][1] if dated else None)
    e2e_s: float | str = round((end_dt - start_dt).total_seconds(), 3) if (start_dt and end_dt and end_dt >= start_dt) else NOT_PROVIDED

    intervals_by_stage: dict[str, list[tuple[datetime, datetime]]] = {}
    all_exec: list[tuple[datetime, datetime]] = []
    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if unit_id == "跟进":
            continue
        bucket = _stage_bucket(unit_id)
        for att in by_att.values():
            if att.brief is None or (b_dt := _parse_iso_dt(att.brief.get("at"))) is None:
                continue
            e_dt = (
                _parse_iso_dt(att.ruling.get("at")) if (unit_id.startswith("裁决:") and att.ruling)
                else (_parse_iso_dt(att.receipt.get("at")) if att.receipt else None)
            ) or (_parse_iso_dt(att.stopped.get("at")) if att.stopped else None)
            if e_dt is not None and e_dt >= b_dt:
                intervals_by_stage.setdefault(bucket, []).append((b_dt, e_dt))
                all_exec.append((b_dt, e_dt))

    wait_intervals: list[tuple[datetime, datetime]] = []
    long_waits: list[dict[str, Any]] = []
    unparseable_wait = False
    for ask_key, ask_rec in folded.asks.items():
        if (conf_rec := folded.confirms_by_ask.get(ask_key)) is None:
            continue
        a_dt, c_dt = _parse_iso_dt(ask_rec.get("at")), _parse_iso_dt(conf_rec.get("at"))
        if a_dt is None or c_dt is None or c_dt < a_dt:
            unparseable_wait = True
            continue
        wait_intervals.append((a_dt, c_dt))
        wait_s = round((c_dt - a_dt).total_seconds(), 3)
        if wait_s > LONG_WAIT_THRESHOLD_SECONDS:
            long_waits.append({"ask_key": ask_key, "topic": str(ask_rec.get("topic") or ""), "wait_seconds": wait_s})
    long_waits.sort(key=lambda item: (-item["wait_seconds"], item["ask_key"]))

    if wait_intervals:
        gate_wait_s: float | str = _merge_intervals_seconds(wait_intervals)
        gate_wait_ratio: float | str = (
            round(min(1.0, gate_wait_s / e2e_s), 4) if isinstance(e2e_s, (int, float)) and e2e_s > 0 else NOT_PROVIDED
        )
    elif unparseable_wait:
        gate_wait_s = gate_wait_ratio = NOT_PROVIDED
    else:
        gate_wait_s = 0.0
        gate_wait_ratio = 0.0 if isinstance(e2e_s, (int, float)) and e2e_s > 0 else NOT_PROVIDED

    ref_max_idx: dict[str, int] = {}
    ruling_unit_keys: set[str] = set()
    for idx, rec in enumerate(folded.records):
        kind = rec.get("kind")
        if kind in _PATROL_EFFECT_REF_KINDS:
            for rkey in rec.get("refs") or []:
                if isinstance(rkey, str) and idx > ref_max_idx.get(rkey, -1):
                    ref_max_idx[rkey] = idx
        if kind in {"brief", "ruling"} and (st := str(rec.get("stage") or "")).startswith("裁决:"):
            ruling_unit_keys.add(st)

    patrol_effective = 0
    for p in folded.patrols:
        pkey = str(p.get("key") or "")
        p_idx = folded.record_index.get(pkey, -1)
        is_eff = bool(pkey and (ref_max_idx.get(pkey, -1) > p_idx or f"裁决:{pkey}" in ruling_unit_keys))
        if not is_eff and (tgt := _patrol_target_attempt(p)) is not None:
            u_id, att_n = tgt
            att = (folded.unit_attempts.get(u_id) or {}).get(att_n)
            if att is not None and att.stopped is not None:
                stopped_idx = folded.record_index.get(str(att.stopped.get("key") or ""), -1)
                if (
                    any(vp.get("key") == pkey for vp in _valid_patrols_for_attempt(u_id, att))
                    and stopped_idx > p_idx
                    and _is_abnormal_patrol_stop_reason(att.stopped.get("reason"))
                ):
                    is_eff = True
        if is_eff:
            patrol_effective += 1

    patrol_total = len(folded.patrols)
    return {
        "e2e_duration_seconds": e2e_s,
        "is_closed": is_closed,
        "stage_exec_duration_seconds": {b: _merge_intervals_seconds(iv) for b, iv in sorted(intervals_by_stage.items())},
        "total_exec_duration_seconds": _merge_intervals_seconds(all_exec) if all_exec else NOT_PROVIDED,
        "gate_wait_seconds": gate_wait_s,
        "gate_wait_ratio": gate_wait_ratio,
        "long_waits_over_3d": long_waits,
        "patrol_effectiveness": {"effective": patrol_effective, "total": patrol_total, "rate": _ratio_or_not_provided(patrol_effective, patrol_total)},
    }


def _extract_host_metric_value(sess: Mapping[str, Any], field_name: str) -> float | None:
    if field_name == "turns":
        return float(sess["turns"]) if _is_nonneg_number(sess.get("turns")) else None
    if field_name == "tokens":
        if _is_nonneg_number(sess.get("tokens")):
            return float(sess["tokens"])
        if _is_nonneg_number(sess.get("input_tokens")) and _is_nonneg_number(sess.get("output_tokens")):
            return float(sess["input_tokens"]) + float(sess["output_tokens"])
        return None
    if field_name == "cost":
        for k in ("cost", "cost_usd"):
            if _is_nonneg_number(sess.get(k)):
                return float(sess[k])
    return None


def _collect_cost_efficiency(
    folded: FoldedIssue, host_snapshot: HostSessionSnapshot | None, forge: Any | None = None
) -> dict[str, Any]:
    sessions_by_role: Counter[str] = Counter()
    valid_brief_fq_keys: list[str] = []
    for rec in folded.records:
        if rec.get("kind") == "brief":
            sessions_by_role[str(rec.get("session") or "未知")] += 1
            if bkey := str(rec.get("key") or ""):
                valid_brief_fq_keys.append(f"{folded.ref}:{bkey}")

    sessions_started = len(valid_brief_fq_keys)
    handover_attempts = {
        tgt for p in folded.patrols if p.get("finding") == "上下文过长" and (tgt := _patrol_target_attempt(p)) is not None
    } | {
        (u_id, att_n) for u_id, by_att in folded.unit_attempts.items()
        for att_n, att in by_att.items()
        if att.stopped is not None and "上下文过长" in str(att.stopped.get("reason") or "")
    }

    trusted_sessions = (
        host_snapshot.sessions
        if (host_snapshot is not None and host_snapshot.trusted and isinstance(host_snapshot.sessions, Mapping))
        else None
    )

    def _summarize_host_field(field_name: str, *, integer_total: bool = False) -> dict[str, Any]:
        if trusted_sessions is None or sessions_started == 0:
            return {"total": NOT_PROVIDED, "covered_sessions": 0, "total_sessions": sessions_started, "coverage_ratio": NOT_PROVIDED}
        vals = [
            v for fq_key in valid_brief_fq_keys
            if isinstance(sess := trusted_sessions.get(fq_key), Mapping)
            and (v := _extract_host_metric_value(sess, field_name)) is not None
        ]
        if not vals:
            return {"total": NOT_PROVIDED, "covered_sessions": 0, "total_sessions": sessions_started, "coverage_ratio": NOT_PROVIDED}
        total_val = sum(vals)
        return {
            "total": int(round(total_val)) if integer_total else round(total_val, 6),
            "covered_sessions": len(vals),
            "total_sessions": sessions_started,
            "coverage_ratio": round(len(vals) / sessions_started, 4),
        }

    wasted_attempts: set[tuple[str, int]] = set()
    design_inv_fn = FoldedIssue._design_invalidated_policy
    for unit_id, by_att in folded.unit_attempts.items():
        cutoff = folded.cutoff_for(unit_id)
        for att_n, att in by_att.items():
            if att.brief is None:
                continue
            is_merged = f"{unit_id}#{att_n}" in folded.merged_prs
            if not is_merged and is_merge_unit(unit_id):
                is_merged, _ = _is_attempt_merged_on_platform(folded, forge, unit_id, att_n, att)
            if (
                att.late_delivery
                or (is_merge_unit(unit_id) and not is_merged and att.first_idx <= cutoff)
                or (is_merge_unit(unit_id) and not is_merged and design_inv_fn is not None and design_inv_fn(folded, unit_id, att))
                or (
                    att.stopped is not None and not is_merged
                    and bool(_valid_patrols_for_attempt(unit_id, att))
                    and _is_abnormal_patrol_stop_reason(att.stopped.get("reason"))
                )
            ):
                wasted_attempts.add((unit_id, att_n))

    wasted_count = len(wasted_attempts)
    return {
        "sessions_started": sessions_started,
        "sessions_by_role": dict(sorted(sessions_by_role.items())),
        "context_handover_count": len(handover_attempts),
        "turns": _summarize_host_field("turns", integer_total=True),
        "tokens": _summarize_host_field("tokens", integer_total=True),
        "cost": _summarize_host_field("cost", integer_total=False),
        "wasted_attempt_ratio": {"wasted": wasted_count, "total": sessions_started, "rate": _ratio_or_not_provided(wasted_count, sessions_started)},
    }


def _resolve_host_snapshot(
    forge: Any | None, host_store: Any | None, host_sessions: HostSessionSnapshot | Mapping[str, Any] | None
) -> HostSessionSnapshot | None:
    if isinstance(host_sessions, HostSessionSnapshot):
        return host_sessions
    if isinstance(host_sessions, Mapping):
        return HostSessionSnapshot(
            trusted=True, sessions={str(k): dict(v) for k, v in host_sessions.items() if isinstance(v, Mapping)}
        )
    target = host_store if host_store is not None else forge
    if target is not None and hasattr(target, "query_sessions"):
        try:
            snap = target.query_sessions()
            return snap if isinstance(snap, HostSessionSnapshot) else None
        except Exception:
            return HostSessionSnapshot(trusted=False, sessions={}, error="query_sessions_failed")
    return None


def _fallback_hydrate_prs_per_unit(
    forge: Any, raw_issue: dict[str, Any], base_folded: FoldedIssue
) -> tuple[dict[str, Any], dict[str, str]]:
    """Per-unit isolated PR snapshot fallback when batch hydration fails on one unit (e.g. HTTP 503)."""
    fallback_issue = dict(raw_issue)
    prs_map = dict(raw_issue.get("prs") or {}) if isinstance(raw_issue.get("prs"), Mapping) else {}
    errors: dict[str, str] = {}
    if not hasattr(forge, "get_pr"):
        return fallback_issue, errors
    expected_base = resolve_expected_base_branch(raw_issue)
    for unit_id, by_att in sorted(base_folded.unit_attempts.items()):
        if not is_merge_unit(unit_id):
            continue
        for att_n, att in sorted(by_att.items()):
            ua_key = f"{unit_id}#{att_n}"
            meta = _extract_attempt_pr_meta(base_folded, unit_id, att_n, att)
            try:
                pr = forge.get_pr(
                    base_folded.ref, ua_key, repo=meta["repo"] or None,
                    branch=meta["branch"] or None, base_branch=expected_base or None, pr_id=meta["pr_id"] or None,
                )
            except Exception as exc:
                errors[ua_key] = str(exc)
                continue
            if isinstance(pr, Mapping) and not pr.get("error"):
                prs_map[ua_key] = dict(pr)
    fallback_issue["prs"] = prs_map
    return fallback_issue, errors


def collect_issue_retro_metrics(
    forge: Any | None,
    config: Mapping[str, Any],
    issue_or_ref: str | dict[str, Any],
    *,
    host_store: Any | None = None,
    host_sessions: HostSessionSnapshot | Mapping[str, Any] | None = None,
    write_log: WriteLogStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    fallback_dir: Path | None = None,
    hydrate: bool = True,
) -> dict[str, Any]:
    """Collect 4-dimension objective retrospective metrics for a single issue (read-only)."""
    owner = str(config["owner"])
    with _readonly_forge_guard(forge):
        if isinstance(issue_or_ref, str):
            if forge is None:
                raise ValueError("issue_or_ref 为字符串时必须提供 forge")
            raw_issue = forge.get_issue(issue_or_ref)
        else:
            raw_issue = issue_or_ref

        wl_store = resolve_write_log_store(write_log, forge=forge) if (forge is not None or write_log is not None) else None
        entries = (
            write_log_entries if write_log_entries is not None
            else load_write_log_entries(write_log=wl_store, forge=forge, fallback_dir=fallback_dir, ignore_corrupt_log=True)
        )
        dup_cids = find_verified_duplicate_cids(raw_issue, owner, entries)
        hydration_error: str | None = None
        unit_hydration_errors: dict[str, str] = {}
        if forge is not None and hydrate:
            try:
                _, folded = hydrate_and_fold_issue(
                    forge, raw_issue, owner, write_log=wl_store, fallback_dir=fallback_dir,
                    write_log_entries=entries, verified_dup_cids=dup_cids, ignore_corrupt_log=True,
                )
            except ForgeError as exc:
                hydration_error = str(exc)
                base_folded = fold_issue_for_command(
                    raw_issue, owner, write_log=wl_store, forge=forge, fallback_dir=fallback_dir,
                    write_log_entries=entries, verified_dup_cids=dup_cids, ignore_corrupt_log=True,
                )
                fallback_issue, unit_hydration_errors = _fallback_hydrate_prs_per_unit(forge, raw_issue, base_folded)
                folded = fold_issue_for_command(
                    fallback_issue, owner, write_log=wl_store, forge=forge, fallback_dir=fallback_dir,
                    write_log_entries=entries, verified_dup_cids=dup_cids, ignore_corrupt_log=True,
                )
        else:
            folded = fold_issue_for_command(
                raw_issue, owner, write_log=wl_store, forge=forge, fallback_dir=fallback_dir,
                write_log_entries=entries, verified_dup_cids=dup_cids, ignore_corrupt_log=True,
            )

        host_snapshot = _resolve_host_snapshot(forge, host_store, host_sessions)
        quality_defects = _collect_quality_defects(folded, forge)
        if hydration_error is not None:
            quality_defects["ci_first_pass"]["hydration_error"] = hydration_error
            if unit_hydration_errors:
                quality_defects["ci_first_pass"]["hydration_unit_errors"] = unit_hydration_errors
        rework_rejections = _collect_rework_rejections(folded)
        duration_bottlenecks = _collect_duration_bottlenecks(folded)
        cost_efficiency = _collect_cost_efficiency(folded, host_snapshot, forge=forge)

    return {
        "schema_version": 1,
        "issue": folded.ref,
        "repo": str(folded.issue.get("repo") or ""),
        "title": str(folded.issue.get("title") or ""),
        "tier": folded.effective_plan_tier,
        "is_closed": folded.close is not None,
        "close_result": str(folded.close.get("result") or "") if folded.close else None,
        "excluded_void_count": len(folded.voided_comment_ids),
        "excluded_duplicate_count": len(dup_cids),
        "quality_defects": quality_defects,
        "rework_rejections": rework_rejections,
        "duration_bottlenecks": duration_bottlenecks,
        "cost_efficiency": cost_efficiency,
    }


def _merge_rate_pair(items: Sequence[Mapping[str, Any]], *, passed_key: str = "passed", total_key: str = "total") -> dict[str, Any]:
    p = sum(int(x.get(passed_key, 0)) for x in items)
    t = sum(int(x.get(total_key, 0)) for x in items)
    return {passed_key: p, total_key: t, "rate": _ratio_or_not_provided(p, t)}


def _merge_host_field(items: Sequence[Mapping[str, Any]], *, integer_total: bool = False) -> dict[str, Any]:
    total_sessions = sum(int(x.get("total_sessions", 0)) for x in items)
    covered = sum(int(x.get("covered_sessions", 0)) for x in items)
    if covered == 0 or total_sessions == 0:
        return {"total": NOT_PROVIDED, "covered_sessions": 0, "total_sessions": total_sessions, "coverage_ratio": NOT_PROVIDED}
    val_sum = sum(float(x["total"]) for x in items if isinstance(x.get("total"), (int, float)))
    return {
        "total": int(round(val_sum)) if integer_total else round(val_sum, 6),
        "covered_sessions": covered,
        "total_sessions": total_sessions,
        "coverage_ratio": round(covered / total_sessions, 4),
    }


def aggregate_retro_metrics(issue_metrics: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate multiple single-issue retro metrics by pooling numerators and denominators."""
    issues = list(issue_metrics)
    q_list = [m["quality_defects"] for m in issues]
    r_list = [m["rework_rejections"] for m in issues]
    d_list = [m["duration_bottlenecks"] for m in issues]
    c_list = [m["cost_efficiency"] for m in issues]

    ci_merged = {**_merge_rate_pair([q["ci_first_pass"] for q in q_list]), "scope": CI_FIRST_PASS_SCOPE}
    triage_merged: Counter[str] = Counter()
    for q in q_list:
        for k, v in (q["defect_root_cause_counts"].get("by_triage") or {}).items():
            triage_merged[k] += int(v)

    reopen_stage_merged: Counter[str] = Counter()
    rej_att: Counter[str] = Counter()
    rej_cnt: Counter[str] = Counter()
    ruling_outcome_merged: Counter[str] = Counter()
    for r in r_list:
        for st, v in (r.get("reopen_by_stage") or {}).items():
            reopen_stage_merged[st] += int(v)
        for st, info in (r.get("rejection_by_stage") or {}).items():
            rej_att[st] += int(info.get("attempts", 0))
            rej_cnt[st] += int(info.get("rejected", 0))
        for out_k, v in (r.get("ruling_by_outcome") or {}).items():
            ruling_outcome_merged[out_k] += int(v)

    e2e_vals = [d["e2e_duration_seconds"] for d in d_list if isinstance(d.get("e2e_duration_seconds"), (int, float))]
    wait_vals = [d["gate_wait_seconds"] for d in d_list if isinstance(d.get("gate_wait_seconds"), (int, float))]
    e2e_sum: float | str = round(sum(e2e_vals), 3) if e2e_vals else NOT_PROVIDED
    wait_sum: float | str = round(sum(wait_vals), 3) if wait_vals else NOT_PROVIDED
    wait_ratio: float | str = (
        round(min(1.0, wait_sum / e2e_sum), 4)
        if isinstance(e2e_sum, (int, float)) and e2e_sum > 0 and isinstance(wait_sum, (int, float))
        else NOT_PROVIDED
    )
    stage_exec_merged: Counter[str] = Counter()
    for d in d_list:
        for st, secs in (d.get("stage_exec_duration_seconds") or {}).items():
            if isinstance(secs, (int, float)):
                stage_exec_merged[st] += float(secs)

    role_merged: Counter[str] = Counter()
    for c in c_list:
        for role_name, cnt in (c.get("sessions_by_role") or {}).items():
            role_merged[role_name] += int(cnt)

    return {
        "schema_version": 1,
        "issue_count": len(issues),
        "issues": [m["issue"] for m in issues],
        "total_excluded_void_count": sum(int(m.get("excluded_void_count", 0)) for m in issues),
        "total_excluded_duplicate_count": sum(int(m.get("excluded_duplicate_count", 0)) for m in issues),
        "quality_defects": {
            "checks_first_pass": _merge_rate_pair([q["checks_first_pass"] for q in q_list]),
            "ci_first_pass": ci_merged,
            "review_first_pass": _merge_rate_pair([q["review_first_pass"] for q in q_list]),
            "total_review_rounds": sum(int(q["total_review_rounds"]) for q in q_list),
            "total_review_blocking": sum(int(q["total_review_blocking"]) for q in q_list),
            "env_verify_defect_count": sum(int(q["env_verify_defect_count"]) for q in q_list),
            "stage5_escape_count": sum(int(q["stage5_escape_count"]) for q in q_list),
            "defect_root_cause_counts": {"by_triage": dict(sorted(triage_merged.items())), "technical_root_causes": NOT_PROVIDED},
        },
        "rework_rejections": {
            "reopen_by_stage": dict(sorted(reopen_stage_merged.items())),
            "rejection_by_stage": {
                st: {"rejected": rej_cnt[st], "attempts": rej_att[st], "rate": _ratio_or_not_provided(rej_cnt[st], rej_att[st])}
                for st in sorted(rej_att)
            },
            "ruling_count": sum(int(r["ruling_count"]) for r in r_list),
            "ruling_by_outcome": dict(sorted(ruling_outcome_merged.items())),
            "design_reconfirm_count": sum(int(r["design_reconfirm_count"]) for r in r_list),
        },
        "duration_bottlenecks": {
            "e2e_duration_seconds": e2e_sum,
            "stage_exec_duration_seconds": {k: round(v, 3) for k, v in sorted(stage_exec_merged.items())},
            "gate_wait_seconds": wait_sum,
            "gate_wait_ratio": wait_ratio,
            "long_waits_over_3d_count": sum(len(d["long_waits_over_3d"]) for d in d_list),
            "patrol_effectiveness": _merge_rate_pair([d["patrol_effectiveness"] for d in d_list], passed_key="effective", total_key="total"),
        },
        "cost_efficiency": {
            "sessions_started": sum(int(c["sessions_started"]) for c in c_list),
            "sessions_by_role": dict(sorted(role_merged.items())),
            "context_handover_count": sum(int(c["context_handover_count"]) for c in c_list),
            "turns": _merge_host_field([c["turns"] for c in c_list], integer_total=True),
            "tokens": _merge_host_field([c["tokens"] for c in c_list], integer_total=True),
            "cost": _merge_host_field([c["cost"] for c in c_list], integer_total=False),
            "wasted_attempt_ratio": _merge_rate_pair([c["wasted_attempt_ratio"] for c in c_list], passed_key="wasted", total_key="total"),
        },
        "anomaly_clusters": {
            "high_reopen_issues": [m["issue"] for m in issues if m["rework_rejections"]["reopen_ge_2_units"]],
            "stage5_escape_issues": [m["issue"] for m in issues if m["quality_defects"]["stage5_escape_count"] > 0],
            "long_wait_issues": [m["issue"] for m in issues if m["duration_bottlenecks"]["long_waits_over_3d"]],
            "ci_first_pass_failed_issues": [
                m["issue"] for m in issues if m["quality_defects"]["ci_first_pass"]["total"] > m["quality_defects"]["ci_first_pass"]["passed"]
            ],
            "wasted_attempt_issues": [m["issue"] for m in issues if m["cost_efficiency"]["wasted_attempt_ratio"]["wasted"] > 0],
        },
    }
