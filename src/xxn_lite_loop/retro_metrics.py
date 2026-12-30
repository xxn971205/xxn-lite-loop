"""5.11 deep retrospective objective 4-dimension metrics collector and aggregator.

All issue ledger data flows strictly through `action_recheck.fold_issue_for_command` /
`hydrate_and_fold_issue` so valid `void` comments and verified `duplicate_delivery`
comments are excluded identically to `loop status` / `loop next` / `loop patrol`.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .action_recheck import fold_issue_for_command, hydrate_and_fold_issue
from .engine import (
    BRIEF_KEY_RE, FoldedIssue, UnitAttempt, _valid_patrols_for_attempt,
    is_attempt_invalidated_by_design, requires_mainline_landing,
    default_work_branch, has_release_override, is_merge_unit, is_valid_issue_baseline_branch,
)
from .forge import (
    ALLOW_NO_CI_DETAIL_MARKER,
    ForgeError,
    HostSessionSnapshot,
    extract_pr_repo,
    readonly_forge_guard as _readonly_forge_guard,
)
from .pr_hydration import _latest_bound_merge_confirm, resolve_expected_base_branch, resolve_target_repo
from .schema import (
    DESIGN_RECONFIRM_ASK_KEY_RE, DESIGN_RECONFIRM_AUTO_KEY_RE, VALID_MERGE_REASONS,
    is_delivery_substage, is_fix_batch_unit,
)
from .telemetry_metrics import (
    aggregate_cost_breakdowns,
    aggregate_duration_breakdowns,
    compute_issue_telemetry,
    extract_session_total_tokens,
)
from .write_log import (
    WriteLogStore, find_verified_duplicate_cids, load_write_log_entries, resolve_write_log_store,
)
from .write_ops import require_issue_owner

NOT_PROVIDED = "未提供"
CI_FIRST_PASS_SCOPE = "按第 1 轮最终 head 判定"
LONG_WAIT_THRESHOLD_SECONDS = 3 * 24 * 3600

_CI_FAIL_REASON = "CI 不过"
assert _CI_FAIL_REASON in VALID_MERGE_REASONS

_PATROL_EFFECT_REF_KINDS = frozenset({"stopped", "ruling", "ask", "confirm", "bell", "plan"})
_PATROL_ABNORMAL_STOP_KEYWORDS = ("失联", "上下文过长", "偏离", "轮数过多", "对账不符")
_NORMAL_DELIVERY_STOP_KEYWORDS = ("已交回", "已交回执", "已交裁决", "正常交回")
_REJECTION_RULING_OUTCOMES = frozenset({"返工", "改计划"})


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
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        fval = float(value)
    except OverflowError:
        return False
    return fval == fval and fval != float("inf") and fval >= 0.0


def _ratio_or_not_provided(passed: int, total: int) -> float | str:
    return NOT_PROVIDED if total <= 0 else round(passed / total, 4)


def _extract_attempt_pr_meta(
    folded: FoldedIssue, unit_id: str, att: UnitAttempt
) -> dict[str, str]:
    ua_key = f"{unit_id}#{att.attempt}"
    branch = (att.brief or {}).get("branch") or default_work_branch(folded.issue, unit_id, 1) or ""
    target_repo = resolve_target_repo(folded, unit_id, att)
    bound_pr_id, _ = _latest_bound_merge_confirm(folded, att)
    if bound_pr_id:
        return {"pr_id": bound_pr_id, "repo": extract_pr_repo(bound_pr_id) or target_repo, "branch": branch}

    prs_map = folded.issue.get("prs")
    hydrated_pr = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None
    for entry in (folded.merged_prs.get(ua_key), hydrated_pr):
        if isinstance(entry, Mapping) and not entry.get("error") and entry.get("pr"):
            pr_id = str(entry["pr"])
            repo = str(entry.get("repo") or extract_pr_repo(pr_id) or target_repo)
            return {"pr_id": pr_id, "repo": repo, "branch": branch}
    return {"pr_id": "", "repo": target_repo, "branch": branch}


def _recorded_att_heads(folded: FoldedIssue, ua_key: str, att: UnitAttempt) -> set[str]:
    _, bound_head = _latest_bound_merge_confirm(folded, att)
    if bound_head:
        return {bound_head}
    merged_entry = folded.merged_prs.get(ua_key)
    if isinstance(merged_entry, Mapping) and merged_entry.get("head"):
        return {str(merged_entry["head"])}
    return set()


def _safe_get_pr(forge: Any | None, folded: FoldedIssue, ua_key: str, meta: Mapping[str, str]) -> Mapping[str, Any] | None:
    if forge is None or not hasattr(forge, "get_pr"):
        return None
    try:
        if meta["pr_id"]:
            res = forge.get_pr(folded.ref, ua_key, repo=meta["repo"], pr_id=meta["pr_id"])
        else:
            res = forge.get_pr(
                folded.ref, ua_key, repo=meta["repo"], branch=meta["branch"],
                base_branch=resolve_expected_base_branch(folded.issue),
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

    if att is None:
        return False, ""
    # An attempt with neither a non-late receipt nor any merge confirmation of its own cannot have merged
    has_own_merge_bind = bool(att.merge_asks or att.merge_auto_confirms)
    has_own_receipt = att.receipt is not None and not att.late_delivery
    if not (has_own_merge_bind or has_own_receipt):
        return False, ""

    meta = _extract_attempt_pr_meta(folded, unit_id, att)
    prs_map = folded.issue.get("prs") if isinstance(folded.issue.get("prs"), Mapping) else {}
    pr_entry = prs_map.get(ua_key) if isinstance(prs_map, Mapping) else None
    if not isinstance(pr_entry, Mapping) or pr_entry.get("error") or (meta["pr_id"] and pr_entry.get("pr") != meta["pr_id"]):
        pr_entry = _safe_get_pr(forge, folded, ua_key, meta)
    if not isinstance(pr_entry, Mapping) or pr_entry.get("error"):
        return False, ""
    if not (pr_entry.get("state") == "merged" or pr_entry.get("merged") is True):
        return False, ""
    if pr_entry.get("merged_by") and str(pr_entry["merged_by"]) != ua_key:
        return False, ""
    if not is_valid_issue_baseline_branch(folded.issue, str(pr_entry.get("base_branch") or "")):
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
    recorded_heads = _recorded_att_heads(folded, ua_key, att)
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
        att1_meta = _extract_attempt_pr_meta(folded, unit_id, att1)
        later_nums = sorted(a for a in by_att if a >= 2)
        if later_nums:
            # Conservative attempt>=2 rule (R4 Note #2): only allow when attempt==1 genuinely merged via distinct PR
            att1_merged, att1_pr_id = _is_attempt_merged_on_platform(folded, forge, unit_id, 1, att1)
            if not att1_merged or not att1_pr_id or (att1_meta["pr_id"] and att1_meta["pr_id"] != att1_pr_id):
                _mark_unevidenced(unit_id, "conservative_attempt_ge_2_unmerged_or_unknown_pr")
                continue
            att1_meta = {**att1_meta, "pr_id": att1_pr_id}
            shared_or_unknown = False
            for n in later_nums:
                l_meta = _extract_attempt_pr_meta(folded, unit_id, by_att[n])
                l_pr_id = l_meta["pr_id"]
                if not l_pr_id:
                    l_live = _safe_get_pr(forge, folded, f"{unit_id}#{n}", l_meta)
                    if isinstance(l_live, Mapping):
                        l_pr_id = str(l_live.get("pr") or "")
                if not l_pr_id and by_att[n].merge_failure:
                    l_pr_id = str(by_att[n].merge_failure.get("pr") or "")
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
        if isinstance(cur_pr, Mapping) and att1_meta["pr_id"] and cur_pr.get("pr") != att1_meta["pr_id"]:
            cur_pr = None
        recorded_heads = _recorded_att_heads(folded, ua1_key, att1)
        if not (att1_meta["pr_id"] or att1_meta["branch"] or isinstance(cur_pr, Mapping)):
            _mark_unevidenced(unit_id, "no_attempt_1_pr_locator")
            continue

        hydrated_head = str(cur_pr.get("head") or "") if isinstance(cur_pr, Mapping) else ""
        pre_pr = _safe_get_pr(forge, folded, ua1_key, att1_meta)
        pre_head = str(pre_pr.get("head") or "") if isinstance(pre_pr, Mapping) else hydrated_head
        if recorded_heads and (not pre_head or pre_head not in recorded_heads) and hasattr(forge, "get_pr"):
            _mark_unevidenced(unit_id, "head_mismatch_from_attempt_1")
            continue
        if hydrated_head and pre_head and pre_head != hydrated_head:
            _mark_unevidenced(unit_id, "head_mismatch_from_attempt_1")
            continue
        if isinstance(pre_pr, Mapping) and not att1_meta["pr_id"] and pre_pr.get("pr"):
            att1_meta["pr_id"] = str(pre_pr["pr"])
        if hasattr(forge, "get_pr") and not att1_meta["pr_id"]:
            _mark_unevidenced(unit_id, "no_attempt_1_pr_locator")
            continue

        try:
            ok, reason, detail = forge.check_pr_required_ci(
                folded.ref, ua1_key,
                repo=att1_meta["repo"], pr_id=att1_meta["pr_id"] or None,
                branch=None if att1_meta["pr_id"] else att1_meta["branch"],
            )
        except Exception:
            _mark_unevidenced(unit_id, "forge_ci_query_error")
            continue

        # Post-query head re-check guards against a new commit landing between hydration and check_pr_required_ci
        if hasattr(forge, "get_pr"):
            post_pr = _safe_get_pr(forge, folded, ua1_key, att1_meta)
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
        **_coverage(total, len(details), passed, Counter(details[u]["reason"] for u in unevidenced_units)),
        "unevidenced_units": unevidenced_units,
        "units": details,
    }


_DETECTION_STAGES = ("after_baseline_merge", "pre_mainline_merge", "post_mainline_escape", "unknown_stage")


def _coverage(valid: int, total: int, subtotal: int | float | str, reasons: Mapping[str, int]) -> dict[str, Any]:
    return {
        "valid_count": valid, "total_count": total, "known_subtotal": subtotal if valid else NOT_PROVIDED,
        "missing_reasons": dict(reasons),
    }


def _pool_coverage(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    reasons: Counter[str] = Counter()
    for item in items:
        reasons.update(item["missing_reasons"])
    return _coverage(
        sum(x["valid_count"] for x in items), sum(x["total_count"] for x in items),
        round(sum(x["known_subtotal"] for x in items if x["valid_count"]), 6), reasons,
    )


def _pool_telemetry(sections: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    fields = [s.get("telemetry_coverage", {}) for s in sections]
    return {k: _pool_coverage([f[k] for f in fields if k in f]) for k in sorted({k for f in fields for k in f})}


def _mainline_anchor(folded: FoldedIssue) -> tuple[str, int | None]:
    """Use the last participating repository's landing, never the current status as a timestamp."""
    status = folded.issue.get("mainline_status") or {}
    verified = status.get("verified") is True
    required = requires_mainline_landing(folded)
    if not required and folded.plan:
        return "not_applicable", None
    if not required and not verified:
        return "missing", None
    close = folded.close
    close_cid = folded.comment_id_by_key.get(close["key"]) if close and close.get("result") == "完成" else None
    if not verified:
        if (close_cid is None or folded.merge_evidence_errors or status.get("errors")
                or status.get("error") or status.get("verified") is False):
            return "missing", None
        return "verified", close_cid
    evidence = folded.issue.get("mainline_evidence") or {}
    cids = []
    for repo, info in (status.get("repos") or {}).items():
        data = evidence.get(repo) or {}
        if info.get("method") == "pr" and info.get("verified_pr"):
            cid = next((p.get("after_comment_id") for p in data.get("prs", [])
                        if p.get("pr") == info["verified_pr"]), None)
        else:
            cid = (data.get("direct_ancestry") or {}).get("observed_after_comment_id")
        if type(cid) is not int:
            return "verified", close_cid
        cids.append(cid)
    return "verified", max(cids, default=close_cid)


def _detect_defects(folded: FoldedIssue) -> tuple[dict[str, Any], dict[str, Any]]:
    anchor, landing_cid = _mainline_anchor(folded)
    baseline_cid = min(
        (m["after_comment_id"] for m in folded.merged_prs.values()
         if isinstance(m, Mapping) and type(m.get("after_comment_id")) is int), default=None,
    )
    stage5_start = next((idx for idx, r in enumerate(folded.records)
                         if r.get("kind") == "brief" and r.get("stage") == "5"), None)
    pids: dict[str, list[str]] = {k: [] for k in _DETECTION_STAGES}
    seen: set[str] = set()
    stage5_pids = []
    stage4_count = conflicts = 0
    for idx, rec in enumerate(folded.records):
        if rec["kind"] not in ("problem", "receipt"):
            continue
        stage = rec.get("stage")
        attempt = folded.unit_attempts.get(stage, {}).get(rec.get("attempt"))
        if attempt and attempt.late_delivery:
            continue
        if rec["kind"] == "receipt":
            if stage in ("4", "5") and rec.get("mainline_conflict") is True and not rec.get("pid"):
                conflicts += 1
            continue
        pid = rec.get("pid")
        if pid not in folded.problems or pid in seen or idx <= folded.cutoff_for("4"):
            continue
        seen.add(pid)
        cid = folded.comment_id_by_key[rec["key"]]
        stage4 = stage == "4" and rec.get("by") == "阶段"
        in_stage5 = stage5_start is not None and idx >= stage5_start
        if in_stage5 and not stage4:
            stage5_pids.append(pid)
        if landing_cid is not None and cid > landing_cid:
            key = "post_mainline_escape"
        elif stage4:
            key = "after_baseline_merge"
            stage4_count += 1
        elif stage == "5" or in_stage5:
            key = "pre_mainline_merge"
        elif baseline_cid is not None and cid > baseline_cid:
            key = "after_baseline_merge"
        else:
            key = "unknown_stage"
        pids[key].append(pid)

    counts = {k: len(v) for k, v in pids.items()}
    unknown = counts["unknown_stage"]
    known = len(seen) - unknown
    pre = counts["after_baseline_merge"] - stage4_count + counts["pre_mainline_merge"]
    post = counts["post_mainline_escape"]
    quality = {
        "env_verify_defect_count": stage4_count,
        "stage5_entered": stage5_start is not None,
        "stage5_escape_count": len(stage5_pids),
        "stage5_escape_pids": sorted(stage5_pids),
        "stage_evaluability": _coverage(known, len(seen), known, {"unknown_stage": unknown} if unknown else {}),
    }
    signals = {
        "mainline_anchor_status": anchor,
        "detection_stage_pids": pids,
        "detection_stage_counts": counts,
        "stage4_defect_count": stage4_count,
        "pre_mainline_defect_count": pre,
        "pre_mainline_conflict_event_count": conflicts,
        "post_merge_escape_count": post,
        "total_escaped_defects": stage4_count + pre + post,
    }
    return quality, signals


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

    triage_counts: dict[str, int] = {"修": 0, "不修": 0, "有争议": 0, "改设计": 0}
    for prob in folded.problems.values():
        triage_counts[prob.triage] = triage_counts.get(prob.triage, 0) + 1

    return {
        "checks_first_pass": {"passed": checks_passed, "total": checks_total, "rate": _ratio_or_not_provided(checks_passed, checks_total)},
        "ci_first_pass": _evaluate_ci_first_pass(folded, forge),
        "review_first_pass": {"passed": review_first_passed, "total": review_first_total, "rate": _ratio_or_not_provided(review_first_passed, review_first_total)},
        "total_review_rounds": total_review_rounds,
        "total_review_blocking": total_review_blocking,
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


def _collect_duration_bottlenecks(folded: FoldedIssue, telemetry: Mapping[str, Any]) -> dict[str, Any]:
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

    long_waits: list[dict[str, Any]] = []
    for ask_key, ask_rec in folded.asks.items():
        if (conf_rec := folded.confirms_by_ask.get(ask_key)) is None:
            continue
        a_dt, c_dt = _parse_iso_dt(ask_rec.get("at")), _parse_iso_dt(conf_rec.get("at"))
        if a_dt is None or c_dt is None or c_dt < a_dt:
            continue
        wait_s = round((c_dt - a_dt).total_seconds(), 3)
        if wait_s > LONG_WAIT_THRESHOLD_SECONDS:
            long_waits.append({"ask_key": ask_key, "topic": str(ask_rec.get("topic") or ""), "wait_seconds": wait_s})
    long_waits.sort(key=lambda item: (-item["wait_seconds"], item["ask_key"]))

    breakdown = telemetry["duration_breakdown"]
    gate_wait_s = breakdown["外部 CI 与人工等待"]["human_wait_seconds"]
    gate_wait_ratio = (
        round(min(1.0, gate_wait_s / e2e_s), 4)
        if isinstance(e2e_s, (int, float)) and e2e_s > 0 and gate_wait_s != NOT_PROVIDED else NOT_PROVIDED
    )
    ctrl = breakdown["控制面调度"]
    window_gap = "human_wait_unknown" if telemetry["human_wait_unknown"] else "missing_window"
    active_gap = telemetry["control_time_gap"]
    coverage = {}
    for field, value, reason in (
        ("e2e_duration_seconds", e2e_s, "missing_timestamps"),
        ("human_wait_seconds", gate_wait_s, "human_wait_unknown"),
        ("window_seconds", ctrl["window_seconds"], window_gap),
        ("active_seconds", ctrl["active_seconds"], active_gap),
        ("silent_idle_seconds", ctrl["silent_idle_seconds"], window_gap if ctrl["window_seconds"] == NOT_PROVIDED else active_gap),
        ("effective_seconds", breakdown["有效施工"]["seconds"], "missing_or_unsplit_intervals"),
        ("rework_seconds", breakdown["审稿返工"]["seconds"], "missing_or_unsplit_intervals"),
    ):
        valid = value != NOT_PROVIDED
        coverage[field] = _coverage(int(valid), 1, value, {} if valid else {reason: 1})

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
        "human_wait_unknown": telemetry["human_wait_unknown"],
        "telemetry_coverage": coverage,
        "duration_breakdown": breakdown,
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
        v = sess.get("turns")
        return float(v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
    if field_name == "tokens":
        return extract_session_total_tokens(sess)
    if field_name == "cost":
        for k in ("cost_usd", "cost"):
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

    coverage = {}

    def _summarize_host_field(field_name: str, *, integer_total: bool = False) -> dict[str, Any]:
        name = "cost_usd" if field_name == "cost" else field_name
        missing: Counter[str] = Counter()
        vals = []
        for key in valid_brief_fq_keys:
            if trusted_sessions is None:
                missing["untrusted_snapshot" if host_snapshot else "missing_snapshot"] += 1
            elif not isinstance(sess := trusted_sessions.get(key), Mapping):
                missing["missing_session"] += 1
            elif (value := _extract_host_metric_value(sess, field_name)) is None:
                missing[f"missing_{name}"] += 1
            else:
                vals.append(value)
        subtotal = int(round(sum(vals))) if integer_total else round(sum(vals), 6)
        coverage[name] = _coverage(len(vals), sessions_started, subtotal, missing)
        return {
            "total": coverage[name]["known_subtotal"], "covered_sessions": len(vals),
            "total_sessions": sessions_started,
            "coverage_ratio": round(len(vals) / sessions_started, 4) if vals else NOT_PROVIDED,
        }

    wasted_attempts: set[tuple[str, int]] = set()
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
                or (is_merge_unit(unit_id) and not is_merged and is_attempt_invalidated_by_design(folded, unit_id, att))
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
        "telemetry_coverage": coverage,
        "wasted_attempt_ratio": {"wasted": wasted_count, "total": sessions_started, "rate": _ratio_or_not_provided(wasted_count, sessions_started)},
    }


def _collect_review_containment_balance(
    folded: FoldedIssue,
    detection: Mapping[str, Any],
    *,
    cost_breakdown: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute bilateral long-term review containment balance (under- vs over-containment signals)."""
    blocking_reviews_total = 0
    reviews_with_blocking_items = 0
    missing_blocking_items_reviews = 0
    r1_missing_blocking_items_reviews = 0

    r2_plus_blocking_rounds = 0
    r2_plus_blocking_items = 0
    rework_attempt_blocking_rounds = 0
    rework_attempt_blocking_items = 0
    r2_or_rework_blocking_rounds = 0
    r2_or_rework_blocking_items = 0
    r2_or_rework_scope_origins: Counter[str] = Counter()
    normal_entry_contract_miss_count = 0

    unit_attempts_total = 0
    blocked_or_ruled_attempts = 0
    override_passed_attempts = 0
    r1_initial_blocked_attempts = 0
    r1_initial_overridden_attempts = 0

    for unit_id, by_att in sorted(folded.unit_attempts.items()):
        if unit_id == "跟进" or unit_id.startswith("裁决:"):
            continue
        for att_n, att in sorted(by_att.items()):
            if att.brief is None and att.receipt is None:
                continue
            unit_attempts_total += 1
            att_had_blocking = False
            att_had_r1_initial = False

            for rev in att.reviews:
                raw_blk = rev.get("blocking", 0)
                blk = raw_blk if (isinstance(raw_blk, int) and not isinstance(raw_blk, bool) and raw_blk > 0) else 0
                is_blocking_rev = blk > 0 or rev.get("pass") is False
                raw_round = rev.get("round")
                rnd = raw_round if (isinstance(raw_round, int) and not isinstance(raw_round, bool)) else 0
                raw_items = rev.get("blocking_items")
                has_items = isinstance(raw_items, list) and len(raw_items) > 0

                if is_blocking_rev:
                    att_had_blocking = True
                    blocking_reviews_total += 1
                    if has_items:
                        reviews_with_blocking_items += 1
                    elif blk > 0:
                        missing_blocking_items_reviews += 1
                        if rnd == 1:
                            r1_missing_blocking_items_reviews += 1

                    if rnd >= 2:
                        r2_plus_blocking_rounds += 1
                        r2_plus_blocking_items += blk
                    if att_n >= 2:
                        rework_attempt_blocking_rounds += 1
                        rework_attempt_blocking_items += blk
                    if rnd >= 2 or att_n >= 2:
                        r2_or_rework_blocking_rounds += 1
                        r2_or_rework_blocking_items += blk

                if has_items:
                    for item in raw_items:
                        if not isinstance(item, Mapping):
                            continue
                        origin = str(item.get("scope_origin") or "").strip()
                        if not origin:
                            continue
                        if is_blocking_rev and rnd == 1 and origin == "r1_initial":
                            att_had_r1_initial = True
                        if is_blocking_rev and (rnd >= 2 or att_n >= 2):
                            r2_or_rework_scope_origins[origin] += 1
                        if origin == "normal_entry_contract_miss":
                            normal_entry_contract_miss_count += 1

            ruling_units = folded.ruling_units_by_parent.get((unit_id, att_n), ())
            att_rulings: list[tuple[str, int, dict[str, Any]]] = []
            for ru_u in ruling_units:
                for ru_att_n, ru_att in sorted((folded.unit_attempts.get(ru_u) or {}).items()):
                    if ru_att.ruling is not None and not ru_att.late_delivery:
                        att_rulings.append((ru_u, ru_att_n, ru_att.ruling))
            had_ruling = bool(att_rulings)
            ruling_override = any(r.get("outcome") == "放行" for _, _, r in att_rulings)
            confirm_override = has_release_override(folded, unit_id, att)
            if not confirm_override:
                for ru_u, ru_att_n, _ in att_rulings:
                    ask_key = f"ask:待您裁决:{ru_u}#{ru_att_n}"
                    conf = folded.confirms_by_ask.get(ask_key)
                    if isinstance(conf, Mapping) and (
                        conf.get("choice") == "放行" or conf.get("decision") == "放行"
                    ):
                        confirm_override = True
                        break
            is_overridden = ruling_override or confirm_override
            if att_had_blocking or had_ruling or is_overridden:
                blocked_or_ruled_attempts += 1
                if is_overridden:
                    override_passed_attempts += 1
            if att_had_r1_initial:
                r1_initial_blocked_attempts += 1
                if is_overridden:
                    r1_initial_overridden_attempts += 1

    # Ruling and repeat-ruling counts grouped by parent unit
    parent_by_ruling_unit: dict[str, str] = {}
    for (p_unit, _), ru_list in folded.ruling_units_by_parent.items():
        for ru_u in ru_list:
            parent_by_ruling_unit[ru_u] = p_unit

    rulings_by_group: Counter[str] = Counter()
    rulings_total = 0
    for unit_id, by_att in folded.unit_attempts.items():
        if not unit_id.startswith("裁决:"):
            continue
        group_key = parent_by_ruling_unit.get(unit_id)
        if not group_key:
            rest = unit_id[len("裁决:"):]
            group_key = rest.split("#", 1)[0] if "#" in rest else rest
        for att in by_att.values():
            if att.ruling is not None and not att.late_delivery:
                rulings_total += 1
                rulings_by_group[group_key] += 1
    repeat_rulings = sum(max(0, cnt - 1) for cnt in rulings_by_group.values())

    legacy_degraded = missing_blocking_items_reviews > 0
    legacy_all_missing = blocking_reviews_total > 0 and reviews_with_blocking_items == 0
    by_scope_origin: dict[str, int] | str = (
        NOT_PROVIDED if legacy_all_missing else dict(sorted(r2_or_rework_scope_origins.items()))
    )
    nec_miss: int | str = NOT_PROVIDED if legacy_all_missing else normal_entry_contract_miss_count
    r1_ratio_degraded = legacy_all_missing or r1_missing_blocking_items_reviews > 0
    r1_initial_override_ratio: dict[str, Any] = (
        {"overridden": NOT_PROVIDED, "total": NOT_PROVIDED, "rate": NOT_PROVIDED}
        if r1_ratio_degraded
        else {
            "overridden": r1_initial_overridden_attempts,
            "total": r1_initial_blocked_attempts,
            "rate": _ratio_or_not_provided(r1_initial_overridden_attempts, r1_initial_blocked_attempts),
        }
    )
    rework_cost_raw = (
        (cost_breakdown.get("审稿返工") or {}).get("cost_usd")
        if isinstance(cost_breakdown, Mapping) and isinstance(cost_breakdown.get("审稿返工"), Mapping)
        else None
    )
    if (
        isinstance(rework_cost_raw, (int, float))
        and not isinstance(rework_cost_raw, bool)
        and blocking_reviews_total > 0
    ):
        cost_per_blocking_round_usd: float | str = round(float(rework_cost_raw) / blocking_reviews_total, 6)
    else:
        cost_per_blocking_round_usd = NOT_PROVIDED

    return {
        "legacy_degraded": legacy_degraded,
        "degraded_reason": "历史旧台账缺少 blocking_items 结构化明细" if legacy_degraded else None,
        "under_containment_signals": {
            "blocking_reviews_total": blocking_reviews_total,
            "r2_plus_blocking_rounds": r2_plus_blocking_rounds,
            "r2_plus_blocking_items": r2_plus_blocking_items,
            "rework_attempt_blocking_rounds": rework_attempt_blocking_rounds,
            "rework_attempt_blocking_items": rework_attempt_blocking_items,
            "r2_or_rework_blocking_rounds": r2_or_rework_blocking_rounds,
            "r2_or_rework_blocking_items": r2_or_rework_blocking_items,
            "by_scope_origin": by_scope_origin,
            "ruling_rate": {
                "rulings": rulings_total,
                "repeat_rulings": repeat_rulings,
                "unit_attempts": unit_attempts_total,
                "rate": _ratio_or_not_provided(rulings_total, unit_attempts_total),
                "repeat_rate": _ratio_or_not_provided(repeat_rulings, unit_attempts_total),
            },
            "override_pass_ratio": {
                "overridden": override_passed_attempts,
                "total": blocked_or_ruled_attempts,
                "rate": _ratio_or_not_provided(override_passed_attempts, blocked_or_ruled_attempts),
            },
            "r1_initial_override_ratio": r1_initial_override_ratio,
            "cost_per_blocking_round_usd": cost_per_blocking_round_usd,
        },
        "over_containment_signals": {
            **detection,
            "normal_entry_contract_miss_count": nec_miss,
        },
    }


def _aggregate_review_containment_balance(
    issues: Sequence[Mapping[str, Any]],
    *,
    aggregated_cost_breakdown: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    balances = [m.get("review_containment_balance") or {} for m in issues]
    under_list = [b.get("under_containment_signals") or {} for b in balances]
    over_list = [b.get("over_containment_signals") or {} for b in balances]
    any_degraded = any(bool(b.get("legacy_degraded")) for b in balances)

    scope_merged: Counter[str] = Counter()
    has_scope_dict = False
    has_scope_missing = False
    for u in under_list:
        so = u.get("by_scope_origin")
        if isinstance(so, Mapping):
            has_scope_dict = True
            for k, v in so.items():
                scope_merged[str(k)] += int(v)
        elif so == NOT_PROVIDED:
            has_scope_missing = True
    by_scope_out: dict[str, int] | str = (
        dict(sorted(scope_merged.items())) if has_scope_dict else (NOT_PROVIDED if has_scope_missing else {})
    )

    nec_vals = [
        int(o["normal_entry_contract_miss_count"])
        for o in over_list
        if isinstance(o.get("normal_entry_contract_miss_count"), int)
        and not isinstance(o.get("normal_entry_contract_miss_count"), bool)
    ]
    nec_has_missing = any(o.get("normal_entry_contract_miss_count") == NOT_PROVIDED for o in over_list)
    nec_out: int | str = sum(nec_vals) if nec_vals else (NOT_PROVIDED if nec_has_missing else 0)

    blocking_reviews_sum = sum(int(u.get("blocking_reviews_total", 0)) for u in under_list)
    rulings_sum = sum(int((u.get("ruling_rate") or {}).get("rulings", 0)) for u in under_list)
    repeat_sum = sum(int((u.get("ruling_rate") or {}).get("repeat_rulings", 0)) for u in under_list)
    att_sum = sum(int((u.get("ruling_rate") or {}).get("unit_attempts", 0)) for u in under_list)
    ov_passed = sum(int((u.get("override_pass_ratio") or {}).get("overridden", 0)) for u in under_list)
    ov_total = sum(int((u.get("override_pass_ratio") or {}).get("total", 0)) for u in under_list)

    r1_ratios = [u.get("r1_initial_override_ratio") for u in under_list if isinstance(u.get("r1_initial_override_ratio"), Mapping)]
    if r1_ratios and all(
        isinstance(r.get("overridden"), int)
        and not isinstance(r.get("overridden"), bool)
        and isinstance(r.get("total"), int)
        and not isinstance(r.get("total"), bool)
        for r in r1_ratios
    ) and len(r1_ratios) == len(under_list):
        r1_ov_sum = sum(int(r["overridden"]) for r in r1_ratios)
        r1_tot_sum = sum(int(r["total"]) for r in r1_ratios)
        r1_ov_out: dict[str, Any] = {
            "overridden": r1_ov_sum,
            "total": r1_tot_sum,
            "rate": _ratio_or_not_provided(r1_ov_sum, r1_tot_sum),
        }
    elif not under_list:
        r1_ov_out = {"overridden": 0, "total": 0, "rate": NOT_PROVIDED}
    else:
        r1_ov_out = {"overridden": NOT_PROVIDED, "total": NOT_PROVIDED, "rate": NOT_PROVIDED}

    agg_rework_cost = (
        (aggregated_cost_breakdown.get("审稿返工") or {}).get("cost_usd")
        if isinstance(aggregated_cost_breakdown, Mapping)
        and isinstance(aggregated_cost_breakdown.get("审稿返工"), Mapping)
        else None
    )
    if (
        isinstance(agg_rework_cost, (int, float))
        and not isinstance(agg_rework_cost, bool)
        and blocking_reviews_sum > 0
    ):
        agg_cost_per_blk: float | str = round(float(agg_rework_cost) / blocking_reviews_sum, 6)
    else:
        agg_cost_per_blk = NOT_PROVIDED

    st4_sum = sum(int(o.get("stage4_defect_count", 0)) for o in over_list)
    pre_sum = sum(o.get("pre_mainline_defect_count", 0) for o in over_list)
    pids = {
        k: [f"{m['issue']}:{pid}" for m, o in zip(issues, over_list)
            for pid in o.get("detection_stage_pids", {}).get(k, [])]
        for k in _DETECTION_STAGES
    }
    pm_sum = len(pids["post_mainline_escape"])

    return {
        "legacy_degraded": any_degraded,
        "degraded_reason": "历史旧台账缺少 blocking_items 结构化明细" if any_degraded else None,
        "under_containment_signals": {
            "blocking_reviews_total": blocking_reviews_sum,
            "r2_plus_blocking_rounds": sum(int(u.get("r2_plus_blocking_rounds", 0)) for u in under_list),
            "r2_plus_blocking_items": sum(int(u.get("r2_plus_blocking_items", 0)) for u in under_list),
            "rework_attempt_blocking_rounds": sum(int(u.get("rework_attempt_blocking_rounds", 0)) for u in under_list),
            "rework_attempt_blocking_items": sum(int(u.get("rework_attempt_blocking_items", 0)) for u in under_list),
            "r2_or_rework_blocking_rounds": sum(int(u.get("r2_or_rework_blocking_rounds", 0)) for u in under_list),
            "r2_or_rework_blocking_items": sum(int(u.get("r2_or_rework_blocking_items", 0)) for u in under_list),
            "by_scope_origin": by_scope_out,
            "ruling_rate": {
                "rulings": rulings_sum,
                "repeat_rulings": repeat_sum,
                "unit_attempts": att_sum,
                "rate": _ratio_or_not_provided(rulings_sum, att_sum),
                "repeat_rate": _ratio_or_not_provided(repeat_sum, att_sum),
            },
            "override_pass_ratio": {
                "overridden": ov_passed,
                "total": ov_total,
                "rate": _ratio_or_not_provided(ov_passed, ov_total),
            },
            "r1_initial_override_ratio": r1_ov_out,
            "cost_per_blocking_round_usd": agg_cost_per_blk,
        },
        "over_containment_signals": {
            "detection_stage_pids": pids,
            "detection_stage_counts": {k: len(v) for k, v in pids.items()},
            "mainline_anchor_status": {m["issue"]: o.get("mainline_anchor_status", "missing")
                                       for m, o in zip(issues, over_list)},
            "pre_mainline_conflict_event_count": sum(o.get("pre_mainline_conflict_event_count", 0) for o in over_list),
            "pre_mainline_defect_count": pre_sum,
            "stage4_defect_count": st4_sum,
            "post_merge_escape_count": pm_sum,
            "total_escaped_defects": st4_sum + pre_sum + pm_sum,
            "normal_entry_contract_miss_count": nec_out,
        },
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
            target_repo = resolve_target_repo(base_folded, unit_id, att)
            work_branch = (att.brief or {}).get("branch") or default_work_branch(raw_issue, unit_id, 1)
            bound_pr_id, _ = _latest_bound_merge_confirm(base_folded, att)
            try:
                pr = None
                if bound_pr_id:
                    lookup_repo = extract_pr_repo(bound_pr_id) or target_repo
                    pr = forge.get_pr(base_folded.ref, ua_key, repo=lookup_repo, pr_id=bound_pr_id)
                if pr is None and work_branch:
                    pr = forge.get_pr(
                        base_folded.ref, ua_key, repo=target_repo, branch=work_branch, base_branch=expected_base,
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
    with _readonly_forge_guard(forge):
        owner = require_issue_owner(config, issue_or_ref, forge)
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
        telemetry = compute_issue_telemetry(folded, host_snapshot)
        quality_defects, detection = _detect_defects(folded)
        quality_defects.update(_collect_quality_defects(folded, forge))
        if hydration_error is not None:
            quality_defects["ci_first_pass"]["hydration_error"] = hydration_error
            if unit_hydration_errors:
                quality_defects["ci_first_pass"]["hydration_unit_errors"] = unit_hydration_errors
        rework_rejections = _collect_rework_rejections(folded)
        duration_bottlenecks = _collect_duration_bottlenecks(folded, telemetry)
        cost_efficiency = _collect_cost_efficiency(folded, host_snapshot, forge=forge)
        cost_efficiency["cost_breakdown"] = telemetry["cost_breakdown"]
        cost_efficiency["unit_cost_total"] = telemetry["unit_cost_total"]
        review_containment_balance = _collect_review_containment_balance(
            folded, detection, cost_breakdown=telemetry["cost_breakdown"]
        )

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
        "review_containment_balance": review_containment_balance,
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


def aggregate_retro_metrics(
    issue_metrics: Sequence[Mapping[str, Any]],
    *,
    host_sessions: HostSessionSnapshot | Mapping[str, Any] | None = None,
    repo_groups: Mapping[str, Sequence[str]] | None = None,
    allowed_repos: Sequence[str] | None = None,
    allow_global: bool = False,
) -> dict[str, Any]:
    """Aggregate multiple single-issue retro metrics by pooling numerators and denominators."""
    issues = list(issue_metrics)
    issue_refs = [str(m["issue"]) for m in issues if isinstance(m.get("issue"), str) and m["issue"]]
    resolved_snap = _resolve_host_snapshot(None, None, host_sessions) if host_sessions is not None else None
    q_list = [m["quality_defects"] for m in issues]
    r_list = [m["rework_rejections"] for m in issues]
    d_list = [m["duration_bottlenecks"] for m in issues]
    c_list = [m["cost_efficiency"] for m in issues]

    ci_items = [q["ci_first_pass"] for q in q_list]
    ci_merged = {
        **_merge_rate_pair(ci_items), "scope": CI_FIRST_PASS_SCOPE,
        **_pool_coverage([ci for ci in ci_items if "valid_count" in ci]),
        "unevidenced_units": [f"{m['issue']}:{u}" for m, ci in zip(issues, ci_items) for u in ci.get("unevidenced_units", [])],
        "units": {f"{m['issue']}:{u}": detail for m, ci in zip(issues, ci_items) for u, detail in ci.get("units", {}).items()},
    }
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
    wait_sum: float | str = round(sum(wait_vals), 3) if wait_vals and len(wait_vals) == len(issues) else NOT_PROVIDED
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

    agg_cost_breakdown = aggregate_cost_breakdowns(
        [c.get("cost_breakdown") for c in c_list],
        host_snapshot=resolved_snap,
        issue_refs=issue_refs, repo_groups=repo_groups, allowed_repos=allowed_repos, allow_global=allow_global,
        unit_totals=[c.get("unit_cost_total") for c in c_list],
    )
    agg_duration_breakdown = aggregate_duration_breakdowns(
        [d.get("duration_breakdown") for d in d_list],
        host_snapshot=resolved_snap,
        issue_refs=issue_refs, repo_groups=repo_groups, allowed_repos=allowed_repos, allow_global=allow_global,
    )

    return {
        "schema_version": 1,
        "issue_count": len(issues),
        "issues": [m["issue"] for m in issues],
        "total_excluded_void_count": sum(int(m.get("excluded_void_count", 0)) for m in issues),
        "total_excluded_duplicate_count": sum(int(m.get("excluded_duplicate_count", 0)) for m in issues),
        "quality_defects": {
            "checks_first_pass": _merge_rate_pair([q["checks_first_pass"] for q in q_list]),
            "ci_first_pass": ci_merged,
            "stage_evaluability": _pool_coverage([q["stage_evaluability"] for q in q_list if "stage_evaluability" in q]),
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
            "duration_breakdown": agg_duration_breakdown,
            "human_wait_unknown": any(d.get("human_wait_unknown") for d in d_list),
            "telemetry_coverage": _pool_telemetry(d_list),
        },
        "cost_efficiency": {
            "sessions_started": sum(int(c["sessions_started"]) for c in c_list),
            "sessions_by_role": dict(sorted(role_merged.items())),
            "context_handover_count": sum(int(c["context_handover_count"]) for c in c_list),
            "turns": _merge_host_field([c["turns"] for c in c_list], integer_total=True),
            "tokens": _merge_host_field([c["tokens"] for c in c_list], integer_total=True),
            "cost": _merge_host_field([c["cost"] for c in c_list], integer_total=False),
            "wasted_attempt_ratio": _merge_rate_pair([c["wasted_attempt_ratio"] for c in c_list], passed_key="wasted", total_key="total"),
            "telemetry_coverage": _pool_telemetry(c_list),
            "cost_breakdown": agg_cost_breakdown,
        },
        "review_containment_balance": _aggregate_review_containment_balance(
            issues,
            aggregated_cost_breakdown=agg_cost_breakdown,
        ),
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
