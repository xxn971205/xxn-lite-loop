"""Loop state-machine policies: design reconfirm, review limits, ruling, merge order, D1, and lifecycle."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..forge import HostSessionSnapshot, format_fq_key
from ..record_validate import evaluate_reviews_against_limit
from ..schema import (
    MAINLINE_ASK_KEY_RE,
    ValidationError,
    expected_done_when_ids,
    is_fix_batch_unit,
    is_valid_mainline_targets,
    pr_token,
)

from .state import (
    delivery_pr_problem, effective_plan_tier,
    BRIEF_KEY_RE, FoldedIssue, MAINLINE_ASK_RE, MERGE_FAIL_KEY_RE,
    RULING_FOLLOW_OPTIONS, RULING_MERGE_FAIL_OPTIONS, RULING_PROBLEM_OPTIONS,
    RULING_UNIT_OPTIONS, RULING_UNRECOGNIZED_OPTIONS, UnitAttempt,
    _design_hash_of, _latest_ruling_for_parent, _problem_pid_from_ruling_trigger,
    _ruling_unit_parent, _te_hash_of, _unit_has_delivery, _valid_patrols_for_attempt,
    all_unstopped_briefs, compute_branch_lineage, is_confirm_node_off,
    is_merge_unit, is_session_running,
    is_valid_issue_baseline_branch,
    unit_confirm_nodes,
)


def _record_unit_attempt(rec: Mapping[str, Any]) -> tuple[str, int]:
    stage = str(rec.get("stage") or "")
    attempt = rec.get("attempt")
    if stage and attempt is not None and not isinstance(attempt, bool):
        try:
            return stage, int(attempt)
        except (ValueError, TypeError):
            pass
    key = str(rec.get("key") or "")
    if key.startswith("brief:"):
        m = BRIEF_KEY_RE.fullmatch(key)
        if m:
            return m.group(1), int(m.group(2))
    return stage, 0


def _is_confirm_approved(rec: Mapping[str, Any] | None) -> bool:
    return bool(
        rec
        and (
            rec.get("decision") == "同意"
            or rec.get("choice") in {"同意", "通过", "同意降档"}
        )
    )


def _is_confirm_actor_allowed(
    folded: FoldedIssue,
    rec: Mapping[str, Any],
    node: str,
    *,
    plan: dict[str, Any] | None = None,
) -> bool:
    by = rec.get("by")
    if by != "偏好":
        return by in {"用户", "模拟用户"}
    if node == "合并主分支":
        return False
    eff_plan = plan
    if eff_plan is None:
        r_idx = folded.record_index.get(str(rec.get("key") or ""), -1)
        eff_plan = folded.plan_effective_up_to(r_idx) if r_idx >= 0 else None
    return is_confirm_node_off(eff_plan, node)


_FORMAL_REJECT_CHOICES = frozenset({
    "拒绝", "不同意", "不通过", "驳回", "打回", "否决", "反对", "不接受", "退回", "返工", "重做", "按原计划返工",
})


def _ua_compatible(ua: tuple[str, int], unit_id: str, attempt: int) -> bool:
    return ua == (unit_id, attempt) or (ua[1] == 0 and ua[0] in {"", unit_id})


def _local_key(raw: str, issue_ref: str) -> str:
    prefix = f"{issue_ref}:"
    return raw[len(prefix) :] if raw.startswith(prefix) else raw


def _is_formal_rejection(answer: Mapping[str, Any] | None) -> bool:
    if not isinstance(answer, Mapping):
        return False
    if answer.get("decision") == "拒绝":
        return True
    choice = answer.get("choice")
    return (
        not answer.get("decision")
        and isinstance(choice, str)
        and choice.strip() in _FORMAL_REJECT_CHOICES
    )


def _ask_matches_confirm_node(
    ask: Mapping[str, Any],
    node: str,
    unit_id: str,
    attempt: int,
) -> bool:
    ask_ua = _record_unit_attempt(ask)
    if ask_ua == (unit_id, attempt) and (ask.get("topic") == node or ask.get("node") == node):
        return True
    ask_key = str(ask.get("key") or "")
    exact = f"ask:{node}:{unit_id}#{attempt}"
    return (
        (ask_key == exact or ask_key.startswith(exact + ":"))
        and _ua_compatible(ask_ua, unit_id, attempt)
    )


def _latest_user_answer_for_ask(
    folded: FoldedIssue,
    ask_idx: int,
    ask: Mapping[str, Any],
    unit_id: str,
    attempt: int,
    *,
    until_cid: int | None = None,
) -> dict[str, Any] | None:
    local_ask = _local_key(str(ask.get("key") or ""), folded.ref)
    for c_idx in range(len(folded.records) - 1, ask_idx, -1):
        rec = folded.records[c_idx]
        if rec.get("kind") != "confirm":
            continue
        if until_cid is not None:
            rec_cid = folded.comment_id_by_key.get(str(rec.get("key") or ""), -1)
            if rec_cid > until_cid:
                continue
        if rec.get("by") not in {"用户", "模拟用户"}:
            continue
        if not _ua_compatible(_record_unit_attempt(rec), unit_id, attempt):
            continue
        if rec.get("key") == f"confirm:{local_ask}" or any(
            isinstance(r, str) and _local_key(r, folded.ref) == local_ask
            for r in (rec.get("refs") or [])
        ):
            return rec
    return None


def _ask_has_any_confirm(folded: FoldedIssue, ask: Mapping[str, Any] | None) -> bool:
    """Mirror indep_checker._Issue.confirm_for so waiting/ask checks never wait on an already-answered ask (I1)."""
    if not isinstance(ask, Mapping):
        return False
    ask_key = str(ask.get("key") or "")
    if not ask_key:
        return False
    if ask_key in folded.confirms_by_ask:
        return True
    local_ask = _local_key(ask_key, folded.ref)
    rec = folded.by_key.get(f"confirm:{local_ask}")
    return isinstance(rec, Mapping) and rec.get("kind") == "confirm"


def _latest_unit_ask_answer(
    folded: FoldedIssue,
    ask: Mapping[str, Any] | None,
    unit_id: str,
    attempt: int,
    *,
    until_cid: int | None = None,
) -> dict[str, Any] | None:
    if not isinstance(ask, Mapping):
        return None
    ask_idx = folded.record_index.get(str(ask.get("key") or ""), -1)
    if ask_idx < 0:
        return None
    return _latest_user_answer_for_ask(folded, ask_idx, ask, unit_id, attempt, until_cid=until_cid)


def _formal_node_rejection(
    folded: FoldedIssue,
    node: str,
    unit_id: str,
    attempt: int,
    *,
    basis_idx: int,
    until_cid: int | None = None,
) -> dict[str, Any] | None:
    """Return latest formal user rejection for `(node, unit_id, attempt)` after `basis_idx` (mirrors indep_checker._confirm_node)."""
    for a_idx in range(len(folded.records) - 1, -1, -1):
        if basis_idx >= 0 and a_idx <= basis_idx:
            break
        rec = folded.records[a_idx]
        if rec.get("kind") != "ask":
            continue
        if until_cid is not None:
            ask_cid = folded.comment_id_by_key.get(str(rec.get("key") or ""), -1)
            if ask_cid > until_cid:
                continue
        if not _ask_matches_confirm_node(rec, node, unit_id, attempt):
            continue
        answer = _latest_user_answer_for_ask(folded, a_idx, rec, unit_id, attempt, until_cid=until_cid)
        if answer is not None and _is_formal_rejection(answer):
            return answer
    return None


def _confirm_satisfies_unit_node_actor(
    folded: FoldedIssue,
    rec: Mapping[str, Any],
    node: str,
    plan_at_basis: dict[str, Any] | None = None,
) -> bool:
    """Confirm actor authorization strictly at confirm write time (mirrors indep_checker._confirm_node)."""
    r_idx = folded.record_index.get(str(rec.get("key") or ""), -1)
    plan_at_confirm = folded.plan_effective_up_to(r_idx) if r_idx >= 0 else plan_at_basis
    node_off = node != "合并主分支" and is_confirm_node_off(plan_at_confirm, node)
    allowed_by = {"偏好"} if node_off else {"用户", "模拟用户"}
    return rec.get("by") in allowed_by


def _confirm_associated_asks(folded: FoldedIssue, rec: Mapping[str, Any]) -> list[dict[str, Any]]:
    refs: list[str] = [r for r in (rec.get("refs") or []) if isinstance(r, str)]
    key = str(rec.get("key") or "")
    if rec.get("kind") == "confirm" and key.startswith("confirm:"):
        refs.append(key[len("confirm:") :])
    asks: list[dict[str, Any]] = []
    seen: set[str] = set()
    prefix = f"{folded.ref}:"
    for ref in refs:
        local_ref = ref[len(prefix) :] if ref.startswith(prefix) else ref
        if local_ref in seen:
            continue
        ask = folded.by_key.get(local_ref)
        if ask and ask.get("kind") == "ask":
            seen.add(local_ref)
            asks.append(ask)
    return asks


def _record_confirm_text(folded: FoldedIssue, rec: Mapping[str, Any]) -> str:
    parts = [str(rec.get(field) or "") for field in ("key", "topic", "node")]
    parts.extend(str(ref) for ref in (rec.get("refs") or []))
    for ask in _confirm_associated_asks(folded, rec):
        for field in ("key", "topic", "node"):
            if ask.get(field):
                parts.append(str(ask.get(field)))
    return " ".join(parts)


def has_legacy_te_split(
    folded: FoldedIssue,
    *,
    cutoff_idx: int = -1,
    until_idx: int | None = None,
    design_ver: str | int | None = None,
    attempt: int | None = None,
) -> bool:
    """Detect legacy split '测试期望' ask/confirm records in the active scope (mirrors indep_checker._has_legacy_te_split)."""
    ver_pat = (
        re.compile(rf"design:v{re.escape(str(design_ver))}(?!\d)")
        if design_ver is not None
        else None
    )
    for idx, rec in enumerate(folded.records):
        if idx <= cutoff_idx or (until_idx is not None and idx > until_idx):
            continue
        kind = rec.get("kind")
        if kind not in {"ask", "confirm"}:
            continue
        if kind == "confirm" and not _is_confirm_actor_allowed(folded, rec, "测试期望"):
            continue
        text = _record_confirm_text(folded, rec)
        node = next((n for n in ("需求设计", "测试期望", "确认开工") if n in text), None)
        if node != "测试期望":
            continue
        if ver_pat is not None:
            if ver_pat.search(text):
                return True
        elif attempt is not None:
            if not re.search(r"design:v\d+", text) and _record_unit_attempt(rec) == ("2", attempt):
                return True
    return False


def effective_unit_confirm_nodes(
    folded: FoldedIssue,
    plan: dict[str, Any] | None,
    unit_id: str,
    att: UnitAttempt | None,
) -> list[str]:
    """Return active confirm nodes for `unit_id`, appending legacy '测试期望' iff split records exist on stage 2."""
    nodes = list(unit_confirm_nodes(plan, unit_id))
    if unit_id == "2" and att is not None:
        brief_idx = (
            folded.record_index.get(att.brief["key"], att.first_idx)
            if att.brief is not None
            else att.first_idx
        )
        scope_cutoff = max(folded.cutoff_for("2"), brief_idx)
        if has_legacy_te_split(folded, cutoff_idx=scope_cutoff, attempt=att.attempt):
            nodes.append("测试期望")
    return nodes


_UNIT_AUTO_CONFIRM_TARGET_RE = re.compile(r"^(.+)#(\d+)(?::b\d+)?$")


def _confirm_matches_node(
    folded: FoldedIssue,
    rec: Mapping[str, Any],
    node: str,
    unit_id: str,
    attempt: int,
) -> bool:
    key_s = str(rec.get("key") or "")
    if node in key_s or rec.get("topic") == node or rec.get("node") == node:
        return True
    for ask in _confirm_associated_asks(folded, rec):
        if ask.get("topic") == node and _record_unit_attempt(ask) == (unit_id, attempt):
            return True
    return False


def _unit_node_confirmed_record(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    node: str,
    plan_to_use: dict[str, Any] | None,
    *,
    basis_idx: int,
) -> dict[str, Any] | None:
    """Return the valid approving confirm record for a non-merge unit confirm node, or None."""
    if _formal_node_rejection(folded, node, unit_id, att.attempt, basis_idx=basis_idx) is not None:
        return None
    for c_idx in range(len(folded.records) - 1, -1, -1):
        if basis_idx >= 0 and c_idx < basis_idx:
            break
        rec = folded.records[c_idx]
        if rec.get("kind") != "confirm":
            continue
        if not _confirm_satisfies_unit_node_actor(folded, rec, node, plan_to_use):
            continue
        if rec.get("decision") != "同意" and rec.get("choice") not in {"同意", "通过"}:
            continue
        if _record_unit_attempt(rec) != (unit_id, att.attempt):
            continue
        if _confirm_matches_node(folded, rec, node, unit_id, att.attempt):
            return rec
    return None


def _recompute_design_baseline_state(folded: FoldedIssue) -> None:
    """Whole-snapshot design baseline recomputation isomorphic to indep_checker._design_state_detail."""
    folded.confirmed_design_hash = None
    folded.confirmed_te_hash = None
    folded.confirmed_design_cid = 0
    folded.confirmed_te_cid = 0
    folded.design_baseline_established = False
    folded.design_confirmed_at_idx = -1

    designs: list[tuple[int, int, dict[str, Any]]] = []
    for idx, rec in enumerate(folded.records):
        if rec.get("kind") != "design":
            continue
        if rec.get("by") == "阶段":
            st = str(rec.get("stage") or "")
            att_n = rec.get("attempt")
            ua = (folded.unit_attempts.get(st) or {}).get(att_n) if (st and att_n is not None) else None
            if ua is not None and ua.late_delivery:
                continue
        cid = folded.comment_id_by_key.get(rec["key"], -1)
        designs.append((idx, cid, rec))
    if not designs:
        return

    stages = [
        str(x.get("id"))
        for x in ((folded.plan or {}).get("stages") or [])
        if isinstance(x, dict)
    ]
    cutoff_idx = folded.cutoff_for("2") if "2" in stages else -1
    stage2_atts = folded.unit_attempts.get("2") or {}

    for c_idx, c in enumerate(folded.records):
        if c.get("kind") != "confirm":
            continue
        if not _is_confirm_approved(c) or c_idx <= cutoff_idx:
            continue
        asks = _confirm_associated_asks(folded, c)
        if any(folded.record_index.get(a["key"], -1) <= cutoff_idx for a in asks):
            continue
        text = _record_confirm_text(folded, c)
        node = next((n for n in ("需求设计", "测试期望", "确认开工") if n in text), None)
        if not node or not _is_confirm_actor_allowed(folded, c, node):
            continue
        stage, attempt = _record_unit_attempt(c)
        match = re.search(r"design:v(\d+)", text)
        design_ver: str | None = None
        session2_brief_idx = -1
        target: tuple[int, int, dict[str, Any]] | None = None
        if match:
            design_ver = match.group(1)
            target_key = f"design:v{design_ver}"
            target = next(
                (item for item in designs if item[2].get("key") == target_key and item[0] <= c_idx),
                None,
            )
        elif node in {"需求设计", "测试期望"} and stage == "2" and "2" in stages:
            session2 = stage2_atts.get(attempt)
            if session2 is not None and session2.brief is not None:
                session2_brief_idx = folded.record_index.get(session2.brief["key"], session2.first_idx)
                if session2_brief_idx <= cutoff_idx:
                    continue
            latest2_att: int | None = None
            for att_n, ua in sorted(stage2_atts.items()):
                if ua.brief is None:
                    continue
                b_i = folded.record_index.get(ua.brief["key"], ua.first_idx)
                if cutoff_idx < b_i <= c_idx:
                    latest2_att = att_n
            if latest2_att is not None and attempt != latest2_att:
                continue
            if latest2_att is not None and any(
                _record_unit_attempt(a)[0] == "2" and _record_unit_attempt(a)[1] != latest2_att
                for a in asks
            ):
                continue
            target = next((item for item in reversed(designs) if item[0] <= c_idx), None)
        elif node == "确认开工" and "2" not in stages:
            target = next((item for item in reversed(designs) if item[0] <= c_idx), None)
        else:
            continue
        if target is None:
            continue

        d_idx, d_cid, d_rec = target
        d_rank = d_cid if d_cid > 0 else d_idx + 1
        if node == "确认开工":
            targets: tuple[str, ...] = ("需求设计", "测试期望")
        elif node == "测试期望":
            targets = ("测试期望",)
        else:
            if design_ver is not None:
                split = has_legacy_te_split(folded, cutoff_idx=cutoff_idx, design_ver=design_ver)
            else:
                scope_cutoff = max(cutoff_idx, session2_brief_idx) if session2_brief_idx >= 0 else cutoff_idx
                split = has_legacy_te_split(folded, cutoff_idx=scope_cutoff, attempt=attempt)
            targets = ("需求设计",) if split else ("需求设计", "测试期望")

        updated = False
        for t_node in targets:
            if t_node == "需求设计":
                if d_rank >= folded.confirmed_design_cid:
                    folded.confirmed_design_hash = _design_hash_of(d_rec)
                    folded.confirmed_design_cid = d_rank
                    updated = True
            else:
                if d_rank >= folded.confirmed_te_cid:
                    folded.confirmed_te_hash = _te_hash_of(d_rec)
                    folded.confirmed_te_cid = d_rank
                    updated = True
        if updated:
            folded.design_baseline_established = True
            folded.design_confirmed_at_idx = c_idx


def design_reconfirm_needed(folded: FoldedIssue) -> list[str]:
    """R5-R11: Return confirm nodes requiring re-confirmation after design baseline was established.

    Single-switch default returns ['需求设计'] whenever design_hash or te_hash drifts;
    legacy in-flight split designs preserve split-node re-confirmation.
    """
    if not folded.design_baseline_established or folded.design is None:
        return []
    if folded.plan:
        for st in folded.plan.get("stages") or []:
            if st["id"] not in {"1", "2"}:
                break
            if not is_unit_done(folded, st["id"]):
                return []
    cur_d = _design_hash_of(folded.design)
    cur_t = _te_hash_of(folded.design)
    d_changed = folded.confirmed_design_hash is not None and cur_d != folded.confirmed_design_hash
    t_changed = folded.confirmed_te_hash is not None and cur_t != folded.confirmed_te_hash
    if not d_changed and not t_changed:
        return []
    d_key = str(folded.design.get("key") or "")
    m_ver = re.fullmatch(r"design:v(\d+)", d_key)
    stages = [
        str(x.get("id"))
        for x in ((folded.plan or {}).get("stages") or [])
        if isinstance(x, dict)
    ]
    cutoff_idx = folded.cutoff_for("2") if "2" in stages else -1
    is_legacy_split = bool(
        m_ver is not None
        and has_legacy_te_split(folded, cutoff_idx=cutoff_idx, design_ver=m_ver.group(1))
    )
    if not is_legacy_split:
        return ["需求设计"]
    needed: list[str] = []
    if d_changed:
        needed.append("需求设计")
    if t_changed:
        needed.append("测试期望")
    return needed


def is_attempt_invalidated_by_design(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> bool:
    """P-1 (Opus Note 5): Unmerged delivery unit (3.1..3.N or 3.修-B<k>) whose brief bound
    an older (design_hash, te_hash) than the currently confirmed design hashes is voided."""
    if not is_merge_unit(unit_id):
        return False
    if att is None or att.brief is None:
        return False
    if _merged_pr_order(folded, unit_id, att) is not None:
        return False
    if not folded.design_baseline_established:
        return False
    if att.brief_design_hash is None and att.brief_te_hash is None:
        return False
    if (
        folded.confirmed_design_hash is not None
        and att.brief_design_hash is not None
        and att.brief_design_hash != folded.confirmed_design_hash
    ):
        return True
    if (
        folded.confirmed_te_hash is not None
        and att.brief_te_hash is not None
        and att.brief_te_hash != folded.confirmed_te_hash
    ):
        return True
    return False


def _is_attempt_design_blocked(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> bool:
    """True when an unmerged delivery attempt is invalidated by confirmed design change
    OR blocked by a pending R5-R11 design re-confirmation."""
    if is_attempt_invalidated_by_design(folded, unit_id, att):
        return True
    if not is_merge_unit(unit_id) or att is None or att.brief is None:
        return False
    if _merged_pr_order(folded, unit_id, att) is not None:
        return False
    return bool(design_reconfirm_needed(folded))


FoldedIssue.bind_design_policies(
    is_attempt_design_blocked=_is_attempt_design_blocked,
    is_attempt_invalidated_by_design=is_attempt_invalidated_by_design,
)


def review_limit_exceeded(plan: dict[str, Any] | None, att: UnitAttempt | None) -> bool:
    """R5-R3 & P-6: Permanent lock per attempt evaluated strictly against the plan effective at
    delivery/review-write time. Delivered attempts are NEVER re-evaluated against a later plan."""
    if att is None:
        return False
    if att.review_limit_locked:
        return True
    if att.receipt is not None and not att.late_delivery:
        return False
    if not plan or not plan.get("review_limit") or not att.reviews:
        return False
    hit, _ = evaluate_reviews_against_limit(att.reviews, int(plan["review_limit"]))
    return hit


def _review_limit_trigger_key(plan: dict[str, Any] | None, att: UnitAttempt) -> str:
    if att.review_limit_trigger_key:
        return att.review_limit_trigger_key
    if plan and plan.get("review_limit"):
        limit = int(plan["review_limit"])
        for rev in att.reviews:
            if int(rev.get("round", 0)) >= limit:
                return rev["key"]
    return att.reviews[-1]["key"]


def _latest_review_has_blocking(att: UnitAttempt | None) -> bool:
    """R4-N5: 本次 attempt 最新一轮评审有阻塞项或未通过。"""
    if att is None or not att.reviews:
        return False
    latest = att.reviews[-1]
    return int(latest.get("blocking", 0)) > 0 or not bool(latest.get("pass", False))


def is_carry_over_rework_attempt(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
) -> bool:
    """Return True iff `unit_id#attempt` is an attempt>=2 rework carrying over the prior attempt's work branch
    (exempting redo cutoffs, reset=true, unverified stops, branch switches, and design/TE invalidation)."""
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 2:
        return False
    if not is_merge_unit(unit_id):
        return False
    _, should_carry_over, prev_num = compute_branch_lineage(folded, unit_id, attempt)
    if not should_carry_over or prev_num is None:
        return False
    atts = folded.unit_attempts.get(unit_id) or {}
    prev_att = atts.get(prev_num)
    cur_att = atts.get(attempt)
    if prev_att is None:
        return False
    prev_branch = (prev_att.brief or {}).get("branch")
    cur_branch = (cur_att.brief or {}).get("branch") if cur_att is not None else None
    if (
        isinstance(prev_branch, str)
        and prev_branch.strip()
        and isinstance(cur_branch, str)
        and cur_branch.strip()
        and prev_branch.strip() != cur_branch.strip()
    ):
        return False
    if is_attempt_invalidated_by_design(folded, unit_id, prev_att):
        return False
    if (
        cur_att is not None
        and (prev_att.brief_design_hash is not None or prev_att.brief_te_hash is not None)
        and (cur_att.brief_design_hash is not None or cur_att.brief_te_hash is not None)
        and (prev_att.brief_design_hash, prev_att.brief_te_hash)
        != (cur_att.brief_design_hash, cur_att.brief_te_hash)
    ):
        return False
    return True


def _review_limit_exceeded_at(
    folded: FoldedIssue,
    att: UnitAttempt | None,
    *,
    at_idx: int | None = None,
) -> bool:
    if att is None or att.late_delivery:
        return False
    if at_idx is None:
        return review_limit_exceeded(folded.plan, att)
    reviews_up_to = [
        rev for rev in att.reviews if 0 <= folded.record_index.get(rev["key"], -1) <= at_idx
    ]
    if not reviews_up_to:
        return False
    anchor_idx = at_idx
    if att.receipt is not None and not att.late_delivery:
        d_idx = folded.record_index.get(att.receipt["key"], -1)
        if 0 <= d_idx <= at_idx:
            anchor_idx = d_idx
    anchor_plan = folded.plan_effective_up_to(anchor_idx)
    anchor_limit = anchor_plan.get("review_limit") if isinstance(anchor_plan, dict) else None
    anchor_lim_int = (
        anchor_limit
        if isinstance(anchor_limit, int) and not isinstance(anchor_limit, bool) and anchor_limit > 0
        else None
    )
    for rev in reviews_up_to:
        r_idx = folded.record_index.get(rev["key"], -1)
        write_plan = folded.plan_effective_up_to(r_idx) if r_idx >= 0 else None
        write_limit = write_plan.get("review_limit") if isinstance(write_plan, dict) else None
        write_lim_int = (
            write_limit
            if isinstance(write_limit, int) and not isinstance(write_limit, bool) and write_limit > 0
            else None
        )
        if write_lim_int is not None and evaluate_reviews_against_limit([rev], write_lim_int)[0]:
            return True
        if anchor_lim_int is not None and evaluate_reviews_against_limit([rev], anchor_lim_int)[0]:
            return True
    return False


def _raw_ruling_target_attempt(folded: FoldedIssue, trig_rec: Mapping[str, Any] | None) -> Any:
    if not isinstance(trig_rec, Mapping):
        return None
    if trig_rec.get("kind") == "patrol":
        target_brief = folded.by_key.get(str(trig_rec.get("target") or ""))
        return target_brief.get("attempt") if isinstance(target_brief, Mapping) else None
    return trig_rec.get("attempt")


def _plan_premise_signature(folded: FoldedIssue, end: int) -> tuple[Any, ...]:
    plan = folded.plan_effective_up_to(end) or {}
    tier = "定型"
    for idx, rec in folded.plans:
        if idx <= end:
            tier = effective_plan_tier(rec, tier)
    return (tier, plan.get("stages") or [], plan.get("gates") or {}, plan.get("confirm") or {},
            plan.get("review_limit"), plan.get("prod_verify", False), plan.get("mainline_merge", False))


def _prefix_cutoff(folded: FoldedIssue, unit: str, end: int) -> int:
    stage = "4" if is_fix_batch_unit(unit) else unit
    return max((idx for idx, plan in folded.plans if idx <= end and stage in (plan.get("redo") or [])),
               default=-1)


def _design_premise(folded: FoldedIssue, end: int, unit: str) -> tuple[str | None, str | None] | None:
    prefix = replace(folded, records=folded.records[:end + 1], plan=folded.plan_effective_up_to(end),
                     redo_cutoff={"2": _prefix_cutoff(folded, "2", end)})
    _recompute_design_baseline_state(prefix)
    if prefix.design_baseline_established:
        return prefix.confirmed_design_hash, prefix.confirmed_te_hash
    if unit == "2":
        for rec in reversed(prefix.records):
            if rec["kind"] != "design":
                continue
            stage, attempt = _record_unit_attempt(rec)
            session = folded.unit_attempts.get(stage, {}).get(attempt)
            if rec.get("by") == "阶段" and session and session.late_delivery:
                continue
            return _design_hash_of(rec), _te_hash_of(rec)
    return None


def _has_prior_ruling_in_active_premise(
    folded: FoldedIssue, p_unit: str, p_att_n: int, *, at_idx: int | None,
) -> bool:
    end = len(folded.records) - 1 if at_idx is None else at_idx
    cutoff = _prefix_cutoff(folded, p_unit, end)
    previous = cutoff
    for unit, attempts in folded.unit_attempts.items():
        parent = _ruling_unit_parent(folded, unit)
        if parent is None or parent[0] != p_unit or parent[1] >= p_att_n:
            continue
        for session in attempts.values():
            if session.ruling and not session.late_delivery:
                idx = folded.record_index.get(session.ruling["key"], -1)
                if previous < idx <= end:
                    previous = idx
    if previous == cutoff or _plan_premise_signature(folded, previous) != _plan_premise_signature(folded, end):
        return False
    current = _design_premise(folded, end, p_unit)
    return current is None or current == _design_premise(folded, previous, p_unit)


def _locked_ruling_outcomes(
    folded: FoldedIssue,
    p_unit: str,
    p_att_n: int,
    *,
    at_idx: int | None = None,
    raw_attempt: Any = None,
) -> set[str] | None:
    """Single source of truth for 5.2 I3 locked ruling outcomes (mirrors indep_checker._locked_ruling_outcomes)."""
    if p_unit == "5":
        return {"超出授权"}
    p_att = (folded.unit_attempts.get(p_unit) or {}).get(p_att_n)
    if _review_limit_exceeded_at(folded, p_att, at_idx=at_idx):
        strict_first = (
            type(p_att_n) is int
            and p_att_n == 1
            and (raw_attempt is None or (type(raw_attempt) is int and raw_attempt == 1))
        )
        return {"返工", "超出授权"} if strict_first else {"超出授权"}
    return None


def ruling_policy_for_unit(
    folded: FoldedIssue,
    ruling_unit_id: str,
    *,
    at_idx: int | None = None,
) -> dict[str, Any]:
    """5.2 '裁决能交什么' (I3, R4-S2 & R4-N7) authoritative table."""
    if not ruling_unit_id.startswith("裁决:"):
        return {
            "category": "unit_normal",
            "allowed_outcomes": {"返工", "放行", "改计划", "超出授权"},
            "ask_options": list(RULING_UNIT_OPTIONS),
            "parent": None,
            "target_pid": None,
        }
    trigger = ruling_unit_id.split("裁决:", 1)[1]
    if trigger.startswith("认不出:"):
        return {
            "category": "unrecognized",
            "allowed_outcomes": {"超出授权"},
            "ask_options": list(RULING_UNRECOGNIZED_OPTIONS),
            "parent": None,
            "target_pid": None,
        }
    prob_pid = _problem_pid_from_ruling_trigger(folded, trigger)
    if prob_pid is not None:
        return {
            "category": "problem",
            "allowed_outcomes": {"问题分诊", "超出授权"},
            "ask_options": list(RULING_PROBLEM_OPTIONS),
            "parent": None,
            "target_pid": prob_pid,
        }
    trig_rec = folded.by_key.get(trigger)
    parent = _ruling_unit_parent(folded, ruling_unit_id)
    if parent is not None and parent[0] == "跟进":
        return {
            "category": "follow",
            "allowed_outcomes": {"重开跟进", "超出授权"},
            "ask_options": list(RULING_FOLLOW_OPTIONS),
            "parent": parent,
            "target_pid": None,
        }
    raw_attempt = _raw_ruling_target_attempt(folded, trig_rec)
    merge = bool(MERGE_FAIL_KEY_RE.match(trigger) or (trig_rec and trig_rec["kind"] == "merge"))
    locked = None
    if parent is not None:
        locked = _locked_ruling_outcomes(folded, *parent, at_idx=at_idx, raw_attempt=raw_attempt)
    allowed = {"返工", "改计划", "超出授权"}
    if not merge:
        allowed.add("放行")
    if locked is not None:
        allowed = locked
    elif parent and _has_prior_ruling_in_active_premise(folded, *parent, at_idx=at_idx):
        allowed.remove("返工")
    return {
        "category": "merge_fail" if merge else ("unit_restricted" if locked else "unit_normal"),
        "allowed_outcomes": allowed,
        "ask_options": list(RULING_MERGE_FAIL_OPTIONS if merge else RULING_UNIT_OPTIONS),
        "parent": parent,
        "target_pid": None,
    }


def _host_running_briefs_for_issue(
    folded: FoldedIssue,
    host_sessions: dict[str, Any] | None,
) -> list[tuple[str, str, int]]:
    """Return list of (fq_brief_key, unit_id, attempt) still state=='running' on host for this issue."""
    if host_sessions is None:
        return []
    prefix = f"{folded.ref}:brief:"
    out: list[tuple[str, str, int]] = []
    for fq_key, sess in sorted(host_sessions.items()):
        if not isinstance(fq_key, str) or not fq_key.startswith(prefix):
            continue
        if not isinstance(sess, dict) or sess.get("state") != "running":
            continue
        local_bkey = fq_key[len(folded.ref) + 1 :]
        m = BRIEF_KEY_RE.match(local_bkey)
        if m:
            out.append((fq_key, m.group(1), int(m.group(2))))
    return out


def _host_contradictions_for_issue(
    folded: FoldedIssue,
    host_sessions: dict[str, Any] | None,
) -> list[tuple[str, int, str]]:
    """R5-S2: Detect contradictions between host session registry and Git records:
    1) Brief already has `stopped` in Git, yet host still reports state=='running'.
    2) Host has state=='running' session for this issue, yet Git has no matching `brief` record."""
    if host_sessions is None:
        return []
    out: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for unit_id in sorted(folded.unit_attempts.keys()):
        for att_n in sorted(folded.unit_attempts[unit_id].keys()):
            att = folded.unit_attempts[unit_id][att_n]
            if att.stopped is not None:
                fq = format_fq_key(folded.ref, f"brief:{unit_id}#{att_n}")
                sess = host_sessions.get(fq)
                if isinstance(sess, dict) and sess.get("state") == "running":
                    if (unit_id, att_n) not in seen:
                        seen.add((unit_id, att_n))
                        out.append((unit_id, att_n, f"简报 brief:{unit_id}#{att_n} 已记 stopped，但宿主上该会话仍在运行"))
    for fq_key, h_unit, h_att_n in _host_running_briefs_for_issue(folded, host_sessions):
        local_bkey = f"brief:{h_unit}#{h_att_n}"
        if local_bkey not in folded.by_key:
            if (h_unit, h_att_n) not in seen:
                seen.add((h_unit, h_att_n))
                out.append((h_unit, h_att_n, f"宿主存在运行中会话 {fq_key}，但 Git 中无对应简报记录"))
    return out


def _session_waiting_item(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    host_sessions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assert att.brief is not None
    fq_brief = format_fq_key(folded.ref, att.brief["key"])
    # R5-H3: Undelivered, unstopped, no patrol(失联), and host table present but session missing or not running -> wait on 巡检
    if (
        not _unit_has_delivery(unit_id, att)
        and att.stopped is None
        and att.stop_fail_bell is None
        and not any(p.get("finding") == "失联" for p in _valid_patrols_for_attempt(unit_id, att))
        and host_sessions is not None
    ):
        sess = host_sessions.get(fq_brief)
        if not isinstance(sess, dict) or sess.get("state") != "running":
            return {
                "issue": folded.ref,
                "unit": unit_id,
                "attempt": att.attempt,
                "on": "巡检",
                "ref": fq_brief,
                "brief": att.brief["key"],
                "why": "宿主未见运行中会话，等巡检核实",
            }
    return {
        "issue": folded.ref,
        "unit": unit_id,
        "attempt": att.attempt,
        "on": "会话",
        "session": att.brief["session"],
        "ref": fq_brief,
        "brief": att.brief["key"],
    }


def _consecutive_lost_streak(folded: FoldedIssue, unit_id: str) -> int:
    """5.2 B2 (R4 Task 1): 连续失联次数（仅计 redo 截点之后；非失联 attempt 或已交父单元裁决后归零）。"""
    streak = 0
    for att in folded.effective_attempts(unit_id):
        has_lost = any(p["finding"] == "失联" for p in _valid_patrols_for_attempt(unit_id, att))
        if has_lost:
            streak += 1
        else:
            streak = 0
        if _latest_ruling_for_parent(folded, unit_id, att.attempt) is not None:
            streak = 0
    return streak


def _merge_failures_since_last_ruling(folded: FoldedIssue, unit_id: str) -> list[tuple[UnitAttempt, dict[str, Any]]]:
    """5.2 B9: 同一单元自上次裁决以来累计的合并失败记录（仅计 redo 截点之后）。"""
    cutoff = folded.cutoff_for(unit_id)
    last_ruling_idx = -1
    for (p_unit, _), ru_ids in folded.ruling_units_by_parent.items():
        if p_unit != unit_id:
            continue
        for ru_id in ru_ids:
            for ru_att in folded.effective_attempts(ru_id):
                if ru_att.ruling is not None and not ru_att.late_delivery:
                    r_idx = folded.record_index.get(ru_att.ruling["key"], -1)
                    if r_idx > cutoff and r_idx > last_ruling_idx:
                        last_ruling_idx = r_idx

    failures: list[tuple[UnitAttempt, dict[str, Any]]] = []
    for att in folded.effective_attempts(unit_id):
        if att.merge_failure is not None:
            mf_idx = folded.record_index.get(att.merge_failure["key"], -1)
            if mf_idx > last_ruling_idx:
                failures.append((att, att.merge_failure))
    return failures


def _brief_checks_covered(att: UnitAttempt) -> bool:
    checks = (att.receipt or {}).get("checks")
    if not isinstance(checks, list) or not checks:
        return False
    if not all(isinstance(c, dict) and isinstance(c.get("ok"), bool) for c in checks):
        return False
    return set(expected_done_when_ids(att.brief)).issubset({c["id"] for c in checks if "id" in c})


def _brief_checks_all_ok(att: UnitAttempt) -> bool:
    return att.receipt is not None and _brief_checks_covered(att) and all(c["ok"] for c in att.receipt["checks"])


def _valid_merge_confirm_for_attempt(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    eff_plan: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """R5-R6, R4-N6 & P-1 (Opus Note 5): Find an approved '合并进基线' confirm matching BOTH current PR id AND full head SHA.
    Returns None if unmerged attempt is blocked/invalidated by a newer design change.
    If PR disappeared after a confirm was already recorded, returns that confirm so B10 runs loop merge -> 找不到 PR."""
    if _is_attempt_design_blocked(folded, unit_id, att):
        return None
    ua_key = f"{unit_id}#{att.attempt}"
    pr_info = (folded.issue.get("prs") or {}).get(ua_key)
    if delivery_pr_problem(att, pr_info) is not None:
        return None
    basis = _completion_basis_info(folded, unit_id, att)
    basis_idx = folded.record_index.get(basis[1], -1) if basis is not None else -1
    merged_info = folded.merged_prs.get(ua_key)
    raw_after_cid = merged_info.get("after_comment_id") if isinstance(merged_info, dict) else None
    merge_limit_cid = raw_after_cid if type(raw_after_cid) is int else None
    if _formal_node_rejection(
        folded, "合并进基线", unit_id, att.attempt, basis_idx=basis_idx, until_cid=merge_limit_cid
    ) is not None:
        return None

    has_pr = isinstance(pr_info, dict) and bool(pr_info.get("pr")) and bool(pr_info.get("head"))
    pr_id = str(pr_info["pr"]) if has_pr else None
    head_full = str(pr_info["head"]) if has_pr else None

    for c_idx in range(len(folded.records) - 1, -1, -1):
        if basis_idx >= 0 and c_idx < basis_idx:
            break
        rec = folded.records[c_idx]
        if rec.get("kind") != "confirm":
            continue
        if merge_limit_cid is not None:
            rec_cid = folded.comment_id_by_key.get(str(rec.get("key") or ""), -1)
            if rec_cid > merge_limit_cid:
                continue
        if rec.get("decision") != "同意" and rec.get("choice") not in {"同意", "通过"}:
            continue
        if not _confirm_satisfies_unit_node_actor(folded, rec, "合并进基线", eff_plan):
            continue
        if _record_unit_attempt(rec) != (unit_id, att.attempt):
            continue
        if not _confirm_matches_node(folded, rec, "合并进基线", unit_id, att.attempt):
            continue
        if has_pr:
            if str(rec.get("pr")) == pr_id and str(rec.get("head")) == head_full:
                return rec
        elif rec.get("pr") and rec.get("head"):
            return rec
    return None


def mainline_confirm_context(folded: FoldedIssue) -> tuple[dict[str, Any], int, str | None] | None:
    """Return `(plan, cutoff_cid, expected_route)` for the active mainline confirm gate, or `None`."""
    plan = folded.plan
    if not isinstance(plan, dict):
        return None
    has_stage5 = any(str(st.get("id")) == "5" for st in (plan.get("stages") or []) if isinstance(st, dict))
    if not has_stage5 and plan.get("mainline_merge") is not True:
        return None

    cutoff = folded.comment_id_by_key.get(plan["key"], -1)
    plan_stage_ids = {str(st.get("id")) for st in (plan.get("stages") or []) if isinstance(st, dict)}
    for uid in folded.unit_attempts:
        if not is_merge_unit(uid):
            continue
        if not is_fix_batch_unit(uid) and uid not in plan_stage_ids:
            continue
        att = folded.effective_latest_attempt(uid)
        if att is None:
            continue
        info = folded.merged_prs.get(f"{uid}#{att.attempt}")
        if isinstance(info, dict):
            cid = info.get("after_comment_id")
            if isinstance(cid, int) and not isinstance(cid, bool):
                cutoff = max(cutoff, cid)

    expected_route: str | None = None
    if has_stage5:
        att5 = folded.effective_latest_attempt("5")
        basis = _completion_basis_info(folded, "5", att5) if att5 is not None else None
        if att5 is None or basis is None:
            return None
        cutoff = max(cutoff, basis[0][0])
        redo_idx = folded.cutoff_for("5")
        if 0 <= redo_idx < len(folded.records):
            redo_cid = folded.comment_id_by_key.get(folded.records[redo_idx]["key"], -1)
            cutoff = max(cutoff, redo_cid)
        expected_route = f"5#{att5.attempt}"
    return plan, cutoff, expected_route


def latest_valid_mainline_ask(folded: FoldedIssue) -> dict[str, Any] | None:
    """Return the latest valid mainline ask after cutoff for the active plan/route, or `None`."""
    ctx = mainline_confirm_context(folded)
    if ctx is None:
        return None
    plan, cutoff, expected_route = ctx
    for rec in reversed(folded.records):
        if rec.get("kind") != "ask":
            continue
        ask_key = str(rec.get("key") or "")
        ask_cid = folded.comment_id_by_key.get(ask_key, -1)
        m = MAINLINE_ASK_KEY_RE.fullmatch(ask_key)
        if ask_cid <= cutoff or not m or m.group(1) != expected_route:
            continue
        ver = m.group(2) or m.group(4)
        if ver is not None and int(ver) != plan.get("version"):
            continue
        return rec
    return None


def latest_valid_mainline_confirm(folded: FoldedIssue) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Shared latest-round mainline confirm predicate (aligned with indep_checker._latest_valid_mainline_confirm)."""
    ask_rec = latest_valid_mainline_ask(folded)
    if ask_rec is None:
        return None
    ask_key = str(ask_rec.get("key") or "")
    ask_cid = folded.comment_id_by_key.get(ask_key, -1)
    m = MAINLINE_ASK_KEY_RE.fullmatch(ask_key)
    ver = (m.group(2) or m.group(4)) if m else None
    conf = folded.confirms_by_ask.get(ask_key)
    conf_cid = folded.comment_id_by_key.get(conf["key"], -1) if isinstance(conf, dict) else -1
    if (
        isinstance(conf, dict)
        and conf_cid > ask_cid
        and conf.get("by") in {"用户", "模拟用户"}
        and (
            conf.get("decision") == "同意"
            or (not ver and conf.get("decision") is None and conf.get("choice") in {"同意", "通过"})
        )
    ):
        return ask_rec, conf
    # Never skip a newer unanswered or rejected round to reuse an older approval.
    return None


_MAINLINE_LIVE_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def validate_live_mainline_targets_match(
    issue: Mapping[str, Any],
    ask_targets: Mapping[str, Any],
    *,
    require_evidence: bool,
    target_repo: str | None = None,
    reask_hint: str | None = None,
) -> None:
    if not is_valid_mainline_targets(ask_targets):
        raise ValidationError("主干合并提问缺少有效的 targets 快照，拒绝放行")

    ev_map = issue.get("mainline_evidence")
    has_ev_map = isinstance(ev_map, Mapping) and (require_evidence or len(ev_map) > 0)
    if has_ev_map:
        assert isinstance(ev_map, Mapping)
        ordered_repos: list[str] = []
        if target_repo is not None and target_repo in ask_targets:
            ordered_repos.append(target_repo)
        for auth_repo in ask_targets:
            if auth_repo not in ordered_repos:
                ordered_repos.append(auth_repo)
        for auth_repo in ordered_repos:
            auth_spec = ask_targets[auth_repo]
            a_ev = ev_map.get(auth_repo)
            if not isinstance(a_ev, Mapping):
                raise ValidationError(f"缺少仓库 {auth_repo} 的实时主干核验快照，拒绝放行")
            if a_ev.get("baseline_deleted") is True:
                raise ValidationError(f"仓库 {auth_repo} 基线分支已不存在且未核实落盘，拒绝放行")
            live_default = str(a_ev.get("default_branch") or "")
            live_tip = str(a_ev.get("baseline_tip") or "")
            expected_base = str(auth_spec["base_branch"])
            expected_head = str(auth_spec["head"])
            if (
                not _MAINLINE_LIVE_SHA40_RE.fullmatch(live_tip)
                or live_default != expected_base
                or live_tip != expected_head
            ):
                suffix = f"，{reask_hint}" if reask_hint else "，请重新确认最新主干快照"
                raise ValidationError(
                    f"仓库 {auth_repo} 实时基线快照已漂移（实时 {live_default}@{live_tip!r} != 授权 {expected_base}@{expected_head!r}）{suffix}"
                )
        return

    if require_evidence:
        raise ValidationError("缺少实时主干核验快照（mainline_evidence），拒绝放行")

    live_targets = issue.get("mainline_targets")
    if not is_valid_mainline_targets(live_targets) or live_targets != ask_targets:
        suffix = f"，{reask_hint}" if reask_hint else "，请重新确认最新主干快照"
        raise ValidationError(f"实时主干基线快照缺失或已漂移，与授权 targets 不一致{suffix}")


def mainline_targets_drifted(folded: FoldedIssue, ask_rec: dict[str, Any] | None) -> bool:
    """Return True iff live baseline targets drifted from `ask_rec.targets`.

    For Phase 5 no-stage-5 asks (`ask:合并主分支:mainline:p<ver>:r<n>`), an existing target-less ask
    in non-legacy mode is treated as drifted whenever complete `live_targets` are available (even if
    `mainline_status.verified` is already True), so a pre-snapshot approval cannot bypass snapshot
    binding once targets recover.
    """
    if not isinstance(ask_rec, dict):
        return False
    ms = folded.issue.get("mainline_status")
    if isinstance(ms, dict) and ms.get("legacy_exempt") is True:
        return False
    ask_targets = ask_rec.get("targets")
    live_targets = folded.issue.get("mainline_targets")
    if (
        MAINLINE_ASK_RE.fullmatch(str(ask_rec.get("key") or ""))
        and not is_valid_mainline_targets(ask_targets)
        and is_valid_mainline_targets(live_targets)
    ):
        return True
    if isinstance(ms, dict) and ms.get("verified") is True:
        return False
    if not is_valid_mainline_targets(ask_targets) or not is_valid_mainline_targets(live_targets):
        return False
    return live_targets != ask_targets


def is_mainline_confirm_valid(folded: FoldedIssue, confirm: dict[str, Any] | None) -> bool:
    """Shared latest-round mainline confirm validator (stage 5 and no-stage-5 `mainline_merge: true`)."""
    if not isinstance(confirm, dict):
        return False
    accepted = latest_valid_mainline_confirm(folded)
    if accepted is None:
        return False
    ask_rec, valid_conf = accepted
    if valid_conf.get("key") != confirm.get("key"):
        return False
    if mainline_targets_drifted(folded, ask_rec):
        return False
    return True


def next_mainline_ask_key(folded: FoldedIssue, *, route: str, plan_version: int) -> str:
    """Return legacy `ask:合并主分支:5#<att>` for the initial stage 5 ask, else versioned `:p<ver>:r<n>`."""
    if route.startswith("5#"):
        prefix = f"ask:合并主分支:{route}"
        has_any_for_route = any(
            k == prefix or k.startswith(prefix + ":p")
            for k in folded.asks
        )
        if not has_any_for_route:
            return prefix
    max_r = 0
    for k in folded.asks:
        m = MAINLINE_ASK_KEY_RE.fullmatch(k)
        if not m:
            continue
        if route.startswith("5#"):
            if m.group(1) == route and m.group(2) is not None and int(m.group(2)) == plan_version and m.group(3):
                max_r = max(max_r, int(m.group(3)))
        else:
            if m.group(1) is None and m.group(4) is not None and int(m.group(4)) == plan_version and m.group(5):
                max_r = max(max_r, int(m.group(5)))
    return f"ask:合并主分支:{route}:p{plan_version}:r{max_r + 1}"


def _all_confirm_nodes_approved(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    eff_plan: dict[str, Any] | None = None,
) -> bool:
    basis = _completion_basis_info(folded, unit_id, att)
    basis_idx = folded.record_index.get(basis[1], -1) if basis else -1
    plan_to_use = eff_plan
    if plan_to_use is None:
        plan_to_use = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
    nodes = effective_unit_confirm_nodes(folded, plan_to_use, unit_id, att)
    for node in nodes:
        if node == "合并进基线":
            if _valid_merge_confirm_for_attempt(folded, unit_id, att, plan_to_use) is None:
                return False
            continue
        if node == "合并主分支" and unit_id == "5":
            accepted = latest_valid_mainline_confirm(folded)
            if accepted is None or not is_mainline_confirm_valid(folded, accepted[1]):
                return False
            m = MAINLINE_ASK_KEY_RE.fullmatch(str(accepted[0].get("key") or ""))
            if not m or m.group(1) != f"5#{att.attempt}":
                return False
            continue
        if _unit_node_confirmed_record(
            folded, unit_id, att, node, plan_to_use, basis_idx=basis_idx
        ) is not None:
            continue
        return False
    return True


def _stage4_has_problems_ready(folded: FoldedIssue, att: UnitAttempt | None) -> bool:
    if att is None or att.receipt is None or att.late_delivery:
        return False
    if att.receipt.get("result") != "有问题":
        return False
    if not _brief_checks_covered(att):
        return False
    if att.receipt["status"] == "完成":
        return True
    if att.receipt["status"] == "待确认" and att.receipt.get("after_confirm") == "完成":
        return folded.confirms_by_ask.get(f"ask:回执提问:4#{att.attempt}") is not None
    return False


def _conflict_replans(folded: FoldedIssue, att: UnitAttempt) -> dict[str, dict[str, Any] | None]:
    """按提问顺序关联改计划答复与生效计划，None 表示仍等搭档。"""
    replans = {}
    for key, ask in att.asks.items():
        if ask.get("topic") != "主干合并冲突" or not ask.get("repo") or folded.is_ask_voided_by_redo(ask):
            continue
        answer = folded.confirms_by_ask.get(key)
        if answer and answer.get("choice") == "改计划":
            replans[key] = folded.plan_referencing_ask(key)
    return replans


def _conflict_repair_confirm(folded: FoldedIssue, att: UnitAttempt) -> dict[str, Any] | None:
    for ask in reversed(att.asks.values()):
        if ask.get("topic") == "主干合并冲突" and not folded.is_ask_voided_by_redo(ask):
            answer = folded.confirms_by_ask.get(ask["key"])
            if answer and answer.get("decision") == "拒绝" and answer.get("choice") == "转入3.修解冲突":
                return answer
    return None


def _has_fix_batch_done_after(folded: FoldedIssue, after_order: tuple[int, int]) -> bool:
    for uid in folded.unit_attempts.keys():
        if is_fix_batch_unit(uid):
            f_att = folded.effective_latest_attempt(uid)
            if f_att is not None:
                d_ord = _attempt_done_order(folded, uid, f_att)
                if d_ord is not None and d_ord > after_order:
                    return True
    return False


def _has_pending_problem_after(folded: FoldedIssue, after_order: tuple[int, int]) -> bool:
    for p in folded.pending_problems():
        p_ord = folded.record_order(p.latest_record["key"])
        if p_ord > after_order or p.last_marked_todo_order > after_order:
            return True
    return False


def _completion_basis_info(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
) -> tuple[tuple[int, int], str, bool] | None:
    """5.2 做完的条件 — 完成依据（4 条之一）.
    Returns (basis_order, basis_ref_key, is_release_override) or None."""
    # P-1 (Opus Note 5): Unmerged delivery unit invalidated by confirmed design change has NO completion basis
    if is_attempt_invalidated_by_design(folded, unit_id, att):
        return None
    # Path 3 & 4a: Ruling 放行 (only when I3 allows) or user 放行 in 待您裁决
    ruling_info = _latest_ruling_for_parent(folded, unit_id, att.attempt)
    if ruling_info is not None:
        ru_id, ru_att_n, r_rec = ruling_info
        r_idx = folded.record_index.get(r_rec["key"], -1)
        policy = ruling_policy_for_unit(folded, ru_id, at_idx=(r_idx - 1) if r_idx >= 0 else None)
        if r_rec["outcome"] == "放行" and "放行" in policy["allowed_outcomes"]:
            b_ord = folded.record_order(r_rec["key"])
            if unit_id == "4" and (_has_pending_problem_after(folded, b_ord) or _has_fix_batch_done_after(folded, b_ord)):
                return None
            return b_ord, r_rec["key"], True
        if r_rec["outcome"] == "超出授权":
            ask_key = f"ask:待您裁决:{ru_id}#{ru_att_n}"
            conf = folded.confirms_by_ask.get(ask_key)
            if conf and conf.get("choice") == "放行":
                b_ord = folded.record_order(conf["key"])
                if unit_id == "4" and (_has_pending_problem_after(folded, b_ord) or _has_fix_batch_done_after(folded, b_ord)):
                    return None
                return b_ord, conf["key"], True

    # Path 4b: Stage 4 环境验证未过 -> user chose 放行
    if unit_id == "4" and att.receipt is not None and not att.late_delivery:
        fail_ask_key = f"ask:验证未过:{att.receipt['key']}"
        conf = folded.confirms_by_ask.get(fail_ask_key)
        if conf and conf.get("choice") == "放行":
            b_ord = folded.record_order(conf["key"])
            if _has_pending_problem_after(folded, b_ord) or _has_fix_batch_done_after(folded, b_ord):
                return None
            return b_ord, conf["key"], True

    if att.receipt is None or att.late_delivery:
        return None

    if unit_id == "5" and _conflict_repair_confirm(folded, att):
        return None
    if review_limit_exceeded(folded.plan, att):
        return None
    # R4-N5: 这次 attempt 最新一轮评审仍有阻塞项或未通过，不作为完成依据
    if _latest_review_has_blocking(att):
        return None

    def _fix_batch_receipt_ok() -> bool:
        if not is_fix_batch_unit(unit_id):
            return True
        fixes = att.receipt.get("fixes") if att.receipt else None
        if not isinstance(fixes, dict) or not fixes:
            return False
        if att.brief and att.brief.get("problems"):
            if not set(att.brief["problems"]).issubset(set(fixes.keys())):
                return False
        return any(v == "修好" for v in fixes.values())

    def _stage4_pass_ok(b_ord: tuple[int, int]) -> bool:
        if unit_id != "4":
            return True
        if att.receipt is None or att.receipt.get("result") != "通过":
            return False
        # R5-R4 & R5-R9: Pending problems or a subsequent fix batch invalidate stage 4 pass
        if folded.pending_problems():
            return False
        if _has_fix_batch_done_after(folded, b_ord):
            return False
        return True

    status = att.receipt["status"]
    # Path 1: 最新回执“完成” + checks 全 ok + 阶段 4 result=通过(且无未结问题/未复测批次) + 修复批次至少修好一个 + 评审无阻塞且未到上限
    if status == "完成":
        if not _brief_checks_all_ok(att):
            return None
        b_ord = folded.record_order(att.receipt["key"])
        if not _stage4_pass_ok(b_ord):
            return None
        if not _fix_batch_receipt_ok():
            return None
        return b_ord, att.receipt["key"], False

    # Path 2: 最新回执“待确认” + after_confirm=完成 + 已答复 + 满足路径 1 其余全部条件
    if status == "待确认" and att.receipt.get("after_confirm") == "完成":
        if not _brief_checks_all_ok(att):
            return None
        q_ask_key = f"ask:回执提问:{unit_id}#{att.attempt}"
        q_ask = folded.asks.get(q_ask_key)
        q_conf = (
            _latest_unit_ask_answer(folded, q_ask, unit_id, att.attempt)
            if q_ask is not None
            else folded.confirms_by_ask.get(q_ask_key)
        )
        if q_conf is not None:
            b_ord = folded.record_order(q_conf["key"])
            if not _stage4_pass_ok(folded.record_order(att.receipt["key"])):
                return None
            if not _fix_batch_receipt_ok():
                return None
            return b_ord, q_conf["key"], False

    return None


def has_release_override(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> bool:
    """True iff completion basis came from ruling 放行 or user 放行 (I2: overrides checks & review)."""
    basis = _completion_basis_info(folded, unit_id, att)
    return bool(basis and basis[2])


def _merged_pr_order(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> tuple[int, int] | None:
    """R4-N1 & B1/B2: 合并成功以平台上 PR 实际已合、目标基线匹配且具备可信合并顺序证据为准，禁止 (0, 1) 静默兜底。"""
    ua_key = f"{unit_id}#{att.attempt}"
    pr_entry = (folded.issue.get("prs") or {}).get(ua_key)
    if not isinstance(pr_entry, dict):
        return None
    if pr_entry.get("error") or pr_entry.get("merge_order_unknown") is True:
        return None
    if not (pr_entry.get("state") == "merged" and bool(pr_entry.get("merged"))):
        return None
    if delivery_pr_problem(att, pr_entry) is not None:
        return None
    if pr_entry.get("merged_by") and pr_entry.get("merged_by") != ua_key:
        return None
    info = folded.merged_prs.get(ua_key)
    if not isinstance(info, dict):
        return None
    actual_base = str(pr_entry.get("base_branch") or info.get("base_branch") or "")
    if actual_base and not is_valid_issue_baseline_branch(folded.issue, actual_base):
        return None
    after_cid = info.get("after_comment_id")
    if not isinstance(after_cid, int) or isinstance(after_cid, bool):
        return None
    return (after_cid, 1)


def _attempt_done_order(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> tuple[int, int] | None:
    """5.2 做完的条件 (I2 & I7, R4-N6, R5-H4): 完成依据 + 确认节点（按拿到完成依据时有效的路线）全过 + PR 已合进基线。"""
    if unit_id.startswith("裁决:"):
        if att.ruling is not None and not att.late_delivery:
            return folded.record_order(att.ruling["key"])
        return None
    if unit_id == "跟进":
        return None

    basis = _completion_basis_info(folded, unit_id, att)
    if basis is None:
        return None

    basis_idx = folded.record_index.get(basis[1], -1)
    eff_plan = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan

    # I2: 确认节点不能绕过（无论走哪条路径，包括放行）
    if not _all_confirm_nodes_approved(folded, unit_id, att, eff_plan):
        return None

    done_ord = basis[0]
    for node in effective_unit_confirm_nodes(folded, eff_plan, unit_id, att):
        if node == "合并进基线":
            conf = _valid_merge_confirm_for_attempt(folded, unit_id, att, eff_plan)
        elif node == "合并主分支" and unit_id == "5":
            accepted = latest_valid_mainline_confirm(folded)
            conf = accepted[1] if accepted is not None else None
        else:
            conf = _unit_node_confirmed_record(
                folded, unit_id, att, node, eff_plan, basis_idx=basis_idx
            )
        if conf is not None:
            done_ord = max(done_ord, folded.record_order(conf["key"]))

    # I7 & B10: 交付小阶段和修复单元的 PR 必须已合进基线
    if is_merge_unit(unit_id):
        m_ord = _merged_pr_order(folded, unit_id, att)
        if m_ord is None:
            return None
        done_ord = max(done_ord, m_ord)

    return done_ord


def is_unit_done(folded: FoldedIssue, unit_id: str) -> bool:
    att = folded.effective_latest_attempt(unit_id)
    if att is None:
        return False
    if att.brief and att.brief["key"] in folded.inflight_briefs and att.stopped is None:
        return False
    return _attempt_done_order(folded, unit_id, att) is not None


FoldedIssue.bind_design_policies(
    is_attempt_design_blocked=_is_attempt_design_blocked,
    is_attempt_invalidated_by_design=is_attempt_invalidated_by_design,
    latest_valid_mainline_ask=latest_valid_mainline_ask,
)
