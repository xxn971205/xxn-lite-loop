"""Loop state-machine policies: design reconfirm, review limits, ruling, merge order, D1, and lifecycle."""

from __future__ import annotations

from typing import Any

from ..forge import HostSessionSnapshot
from ..schema import is_fix_batch_unit, pr_token
from ..store import format_fq_key

from .state import (
    BRIEF_KEY_RE, CLOSE_CHOICES, FoldedIssue, MERGE_FAIL_KEY_RE,
    RULING_FOLLOW_OPTIONS, RULING_MERGE_FAIL_OPTIONS, RULING_PROBLEM_OPTIONS,
    RULING_UNIT_OPTIONS, RULING_UNRECOGNIZED_OPTIONS, UnitAttempt,
    _design_hash_of, _latest_ruling_for_parent, _problem_pid_from_ruling_trigger,
    _ruling_unit_parent, _te_hash_of, _unit_has_delivery, _valid_patrols_for_attempt,
    all_unstopped_briefs, collect_merge_evidence_errors, is_confirm_node_off,
    is_mainline_unit, is_merge_unit, is_retro_on, is_session_running,
    is_stage_unit, is_valid_issue_baseline_branch, plan_has_stage3_or_later,
    unit_confirm_nodes,
)

def design_reconfirm_needed(folded: FoldedIssue) -> list[str]:
    """R5-R11: Return list of confirm nodes ('需求设计', '测试期望') that require re-confirmation
    after design baseline was established and a newer design changed design_hash or te_hash."""
    if not folded.design_baseline_established or folded.design is None:
        return []
    # Do not trigger re-confirmation while currently executing stage 1 or redoing stage 2 itself
    if folded.plan:
        for st in folded.plan.get("stages") or []:
            if st["id"] not in {"1", "2"}:
                break
            if not is_unit_done(folded, st["id"]):
                return []
    needed: list[str] = []
    cur_d = _design_hash_of(folded.design)
    cur_t = _te_hash_of(folded.design)
    if folded.confirmed_design_hash is not None and cur_d != folded.confirmed_design_hash:
        needed.append("需求设计")
    if folded.confirmed_te_hash is not None and cur_t != folded.confirmed_te_hash:
        needed.append("测试期望")
    return needed


def evaluate_reviews_against_limit(
    reviews: list[dict[str, Any]],
    limit: int | None,
) -> tuple[bool, str | None]:
    """R5-R3: Check a list of review dicts against review_limit `limit`.
    Returns (limit_exceeded, trigger_key)."""
    if limit is None or not reviews:
        return False, None
    for rev in reviews:
        rnd = int(rev.get("round", 0))
        passed = bool(rev.get("pass", False)) and int(rev.get("blocking", 0)) == 0
        if (rnd == limit and not passed) or rnd > limit:
            return True, rev.get("key")
    return False, None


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


def ruling_policy_for_unit(folded: FoldedIssue, ruling_unit_id: str) -> dict[str, Any]:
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
    if MERGE_FAIL_KEY_RE.match(trigger) or (trig_rec and trig_rec["kind"] == "merge"):
        return {
            "category": "merge_fail",
            "allowed_outcomes": {"返工", "改计划", "超出授权"},
            "ask_options": list(RULING_MERGE_FAIL_OPTIONS),
            "parent": parent,
            "target_pid": None,
        }
    restricted = False
    if parent is not None:
        p_unit, p_att_n = parent
        if p_unit == "5":
            restricted = True
        else:
            p_att = (folded.unit_attempts.get(p_unit) or {}).get(p_att_n)
            if review_limit_exceeded(folded.plan, p_att):
                restricted = True
    if restricted:
        return {
            "category": "unit_restricted",
            "allowed_outcomes": {"超出授权"},
            "ask_options": list(RULING_UNIT_OPTIONS),
            "parent": parent,
            "target_pid": None,
        }
    return {
        "category": "unit_normal",
        "allowed_outcomes": {"返工", "放行", "改计划", "超出授权"},
        "ask_options": list(RULING_UNIT_OPTIONS),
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


def _brief_checks_all_ok(att: UnitAttempt) -> bool:
    if att.receipt is None:
        return False
    checks = att.receipt.get("checks") or []
    if not checks or not all(c.get("ok") is True for c in checks):
        return False
    if att.brief and att.brief.get("done_when"):
        dw = att.brief["done_when"]
        expected = {
            (str(item["id"]) if isinstance(item, dict) and item.get("id") else f"C{i + 1}")
            for i, item in enumerate(dw)
        }
        present = {c["id"] for c in checks if isinstance(c, dict) and "id" in c}
        if not expected.issubset(present):
            return False
    return True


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
    node_off = is_confirm_node_off(eff_plan, "合并进基线")

    if isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head"):
        pr_id = str(pr_info["pr"])
        head_full = str(pr_info["head"])
        ptok = pr_token(pr_id)
        h8 = head_full[:8]
        if node_off:
            ac = att.merge_auto_confirms.get((ptok, h8))
            if (
                ac is not None
                and ac.get("decision") == "同意"
                and str(ac.get("pr")) == pr_id
                and str(ac.get("head")) == head_full
            ):
                return ac
        ask_key = f"ask:合并进基线:{ua_key}:{ptok}:{h8}"
        conf = folded.confirms_by_ask.get(ask_key)
        if (
            conf is not None
            and conf.get("decision") == "同意"
            and str(conf.get("pr")) == pr_id
            and str(conf.get("head")) == head_full
        ):
            if node_off or conf.get("by") in {"用户", "模拟用户"}:
                return conf
        return None

    # Platform has no PR right now: return any prior approved confirm so B10 runs loop merge -> 找不到 PR
    if node_off:
        for ac in reversed(list(att.merge_auto_confirms.values())):
            if ac.get("decision") == "同意" and ac.get("head") and ac.get("pr"):
                return ac
    for _, ask_rec in reversed(list(att.merge_asks.items())):
        conf = folded.confirms_by_ask.get(ask_rec["key"])
        if conf is not None and conf.get("decision") == "同意" and conf.get("head") and conf.get("pr"):
            if node_off or conf.get("by") in {"用户", "模拟用户"}:
                return conf
    return None


def _all_confirm_nodes_approved(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    eff_plan: dict[str, Any] | None = None,
) -> bool:
    plan_to_use = eff_plan
    if plan_to_use is None:
        basis = _completion_basis_info(folded, unit_id, att)
        basis_idx = folded.record_index.get(basis[1], -1) if basis else -1
        plan_to_use = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
    nodes = unit_confirm_nodes(plan_to_use, unit_id)
    for node in nodes:
        if node == "合并进基线":
            if _valid_merge_confirm_for_attempt(folded, unit_id, att, plan_to_use) is None:
                return False
            continue
        node_off = is_confirm_node_off(plan_to_use, node)
        if node_off and node in att.auto_confirms and att.auto_confirms[node].get("decision") == "同意":
            continue
        ask_key = f"ask:{node}:{unit_id}#{att.attempt}"
        conf = folded.confirms_by_ask.get(ask_key)
        if conf is not None and conf.get("decision") == "同意":
            if node_off or conf.get("by") in {"用户", "模拟用户"}:
                continue
        return False
    return True


def _stage4_has_problems_ready(folded: FoldedIssue, att: UnitAttempt | None) -> bool:
    if att is None or att.receipt is None or att.late_delivery:
        return False
    if att.receipt.get("result") != "有问题":
        return False
    if not _brief_checks_all_ok(att):
        return False
    if att.receipt["status"] == "完成":
        return True
    if att.receipt["status"] == "待确认" and att.receipt.get("after_confirm") == "完成":
        return folded.confirms_by_ask.get(f"ask:回执提问:4#{att.attempt}") is not None
    return False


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
        policy = ruling_policy_for_unit(folded, ru_id)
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
        q_conf = folded.confirms_by_ask.get(q_ask_key)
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
    for node in unit_confirm_nodes(eff_plan, unit_id):
        if node == "合并进基线":
            m_conf = _valid_merge_confirm_for_attempt(folded, unit_id, att, eff_plan)
            if m_conf is not None:
                done_ord = max(done_ord, folded.record_order(m_conf["key"]))
        elif node in att.auto_confirms:
            done_ord = max(done_ord, folded.record_order(att.auto_confirms[node]["key"]))
        else:
            conf = folded.confirms_by_ask.get(f"ask:{node}:{unit_id}#{att.attempt}")
            if conf:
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


def _resolve_host_snapshot(host_snapshot: HostSessionSnapshot | dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    if isinstance(host_snapshot, HostSessionSnapshot):
        if bool(host_snapshot.trusted) and isinstance(host_snapshot.sessions, dict):
            return True, host_snapshot.sessions
        return False, {}
    if isinstance(host_snapshot, dict):
        return True, host_snapshot
    return False, {}


def check_d1_completion_conditions(
    folded: FoldedIssue,
    host_snapshot: HostSessionSnapshot | dict[str, Any] | None = None,
    *,
    require_host_snapshot: bool = True,
) -> list[str]:
    """R5-R1 / Astra B2: Unified D1 completion check shared by `cmd_close(result='完成')` and `_evaluate_mainline`."""
    errors: list[str] = []
    if folded.corrupted:
        errors.append(f"存在 {len(folded.corrupted)} 条未作废坏记录")
    if folded.reconcile_patrols or _unresolved_reconcile_bell(folded) is not None:
        errors.append("存在未解决的对账不符异常")
    merge_errs = folded.merge_evidence_errors or collect_merge_evidence_errors(folded)
    if merge_errs:
        errors.append("存在未解决的合并证据异常：" + "；".join(f"{e['ua_key']}（{e['reason']}）" for e in merge_errs))
    if folded.plan is None:
        errors.append("缺少有效路线 plan")
    else:
        if not plan_has_stage3_or_later(folded.plan):
            errors.append("有效路线缺少阶段 3 及之后内容")
        for st in folded.plan.get("stages") or []:
            if not is_unit_done(folded, st["id"]):
                errors.append(f"阶段 {st['id']}（{st.get('name', '')}）尚未做完或确认节点未全通过")
    reconf = design_reconfirm_needed(folded)
    if reconf:
        errors.append(f"新版设计变更尚未重新确认：{reconf}")
    pending = folded.pending_problems()
    if pending:
        errors.append(f"有效问题台账仍有未结待处理问题：{[p.pid for p in pending]}")
    for uid in sorted(folded.unit_attempts.keys()):
        if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
            errors.append(f"修复批次 {uid} 尚未完成并合进基线")
    unstopped_mainline = [f"{u}#{a.attempt}" for u, a in all_unstopped_briefs(folded) if is_mainline_unit(u)]
    if unstopped_mainline:
        errors.append(f"存在尚未停妥（未记 stopped）的主线会话：{unstopped_mainline}")
    trusted, sessions = _resolve_host_snapshot(host_snapshot)
    if require_host_snapshot and not trusted:
        errors.append("宿主会话状态（H6）不可用，拿不准是否仍有运行中主线会话")
    elif trusted:
        host_mainline = [fq for fq, h_u, _ in _host_running_briefs_for_issue(folded, sessions) if is_mainline_unit(h_u)]
        if host_mainline:
            errors.append(f"宿主上仍有运行中的主线会话：{host_mainline}")
    return errors


def is_unit_pending_open(folded: FoldedIssue, unit_id: str) -> bool:
    if unit_id == "跟进":
        latest_toggle = folded.latest_follow_toggle()
        if not latest_toggle or latest_toggle["action"] != "开始":
            return False
        start_idx = folded.record_index.get(latest_toggle["key"], -1)
        att = folded.effective_latest_attempt("跟进")
        return att is None or att.first_idx < start_idx

    att = folded.effective_latest_attempt(unit_id)
    return att is None


def _unresolved_reconcile_bell(folded: FoldedIssue) -> dict[str, Any] | None:
    """R4-I3 / R5-R7: Any unvoided bell:reconcile-mismatch:... halts progression until voided."""
    return folded.reconcile_bells[-1] if folded.reconcile_bells else None


def current_stage_obj(folded: FoldedIssue) -> dict[str, Any] | None:
    if not folded.plan:
        return None
    for st in folded.plan["stages"]:
        if not is_unit_done(folded, st["id"]):
            return st
    return None


def _running_follow_attempt(folded: FoldedIssue) -> UnitAttempt | None:
    """Return latest follow attempt if its session is still running (has brief, no stopped)."""
    att = folded.effective_latest_attempt("跟进")
    if att is None or att.brief is None:
        return None
    if not is_session_running("跟进", att):
        return None
    return att


def _follow_needs_stop_record(folded: FoldedIssue) -> bool:
    if _running_follow_attempt(folded) is None:
        return False
    toggle = folded.latest_follow_toggle()
    return bool(toggle and toggle["action"] == "开始")


def _follow_needs_stop_session(folded: FoldedIssue) -> bool:
    if _running_follow_attempt(folded) is None:
        return False
    toggle = folded.latest_follow_toggle()
    if toggle and toggle["action"] == "停":
        return True
    return folded.close is not None


def _is_retro_ended(folded: FoldedIssue) -> bool:
    """5.2 生命周期 & A5 & I7: 复盘单元做完，或在复盘的待您裁决/改计划里选了收尾，即算结束。"""
    if is_unit_done(folded, "6"):
        return True
    # Check any ruling unit attached to stage 6 (or unrecognized ruling during retro) where user chose 收尾
    for (p_unit, _), ru_ids in folded.ruling_units_by_parent.items():
        if p_unit != "6":
            continue
        for ru_id in ru_ids:
            ru_att = folded.effective_latest_attempt(ru_id)
            if ru_att is None or ru_att.ruling is None or ru_att.late_delivery:
                continue
            for topic in ("待您裁决", "改计划"):
                ak = f"ask:{topic}:{ru_id}#{ru_att.attempt}"
                conf = folded.confirms_by_ask.get(ak)
                if conf and conf.get("choice") in CLOSE_CHOICES:
                    return True
    if folded.close is not None:
        for ru_id in folded.unrecognized_ruling_units:
            ru_att = folded.effective_latest_attempt(ru_id)
            if ru_att is None or ru_att.ruling is None or ru_att.late_delivery or ru_att.first_idx <= folded.close_index:
                continue
            ak = f"ask:待您裁决:{ru_id}#{ru_att.attempt}"
            conf = folded.confirms_by_ask.get(ak)
            if conf and conf.get("choice") in CLOSE_CHOICES:
                return True
    return False


def _a4_step12_done(folded: FoldedIssue) -> bool:
    """A4 ①② done: all pre-close sessions have been stopped (R5-H2) & issue closed."""
    for unit_id, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        b_idx = folded.record_index.get(att.brief["key"], att.first_idx)
        if b_idx < folded.close_index:
            return False
    if folded.issue.get("state") != "closed":
        return False
    return True


def issue_lifecycle(folded: FoldedIssue) -> str:
    """5.2 需求的生命周期（自上而下，第一条成立的就是当前状态）."""
    labels = set(folded.issue.get("labels", []))
    # 1. 已结束: 只认 loop:已结束 标签
    if "loop:已结束" in labels:
        return "已结束"

    # 2. 复盘中 / 3. 收尾中
    if folded.close is not None:
        if (
            _a4_step12_done(folded)
            and is_retro_on(folded.plan)
            and "loop:待复盘" in labels
            and not _is_retro_ended(folded)
        ):
            return "复盘中"
        return "收尾中"

    # 4. 被外部关闭
    if folded.issue.get("state") == "closed":
        return "被外部关闭"

    # 5. 未开工 / 已停
    if folded.run is None or folded.run["state"] == "off":
        return "未开工/已停"

    # 6. 在跑
    return "在跑"


def _stage4_needs_fix_or_retest(folded: FoldedIssue, att: UnitAttempt | None) -> bool:
    """R5-R4 & R5-R9: Return True if stage 4 needs fix-batch dispatch or retest (either 4 reported 有问题
    and any 待确认 ask is answered, or user acceptance added pending problems / a fix batch completed
    after 4's last answered pass receipt)."""
    if _stage4_has_problems_ready(folded, att):
        return True
    if att is None or att.receipt is None or att.late_delivery:
        return False
    rec = att.receipt
    if rec.get("result") != "通过":
        return False
    st = rec.get("status")
    if st == "待确认":
        if rec.get("after_confirm") != "完成":
            return False
        ask_key = f"ask:回执提问:4#{att.attempt}"
        if ask_key not in folded.confirms_by_ask:
            return False
    elif st != "完成":
        return False
    r4_order = folded.record_order(rec["key"])
    return bool(folded.pending_problems()) or _has_fix_batch_done_after(folded, r4_order)


def _is_obsolete_ruling_unit(folded: FoldedIssue, ru_id: str) -> bool:
    """Return True if a ruling unit's parent stage/unit was dropped, completed, or superseded."""
    plan_stage_ids = {st["id"] for st in (folded.plan.get("stages") or [])} if folded.plan else set()
    cur_st = current_stage_obj(folded)
    cur_st_id = cur_st["id"] if cur_st is not None else None
    parent = _ruling_unit_parent(folded, ru_id)
    if parent is not None:
        p_unit, p_att_n = parent
        if is_stage_unit(p_unit) and p_unit not in plan_stage_ids:
            return True
        if is_unit_done(folded, p_unit):
            return True
        latest_p = folded.effective_latest_attempt(p_unit)
        if latest_p is not None and latest_p.attempt > p_att_n:
            return True
        p_att = (folded.unit_attempts.get(p_unit) or {}).get(p_att_n)
        if is_attempt_invalidated_by_design(folded, p_unit, p_att):
            return True
        return False
    trigger = ru_id.split("裁决:", 1)[1] if ru_id.startswith("裁决:") else ""
    if trigger and not trigger.startswith("认不出:"):
        if "4" in plan_stage_ids and cur_st_id != "4":
            return True
        if "4" not in plan_stage_ids and not folded.pending_problems():
            return True
    return False


def _non_current_running_stop_reason(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    *,
    in_retro: bool = False,
) -> tuple[str, str, list[str]] | None:
    """5.2 I4 通用结束会话规则 (R4 Task 1 & R5-R9/R11): 若在跑会话所属单元不再是当前单元，返回 (trigger_tag, reason, refs)。"""
    assert att.brief is not None
    if unit_id == "跟进":
        return None
    b_idx = folded.record_index.get(att.brief["key"], att.first_idx)

    if in_retro:
        # In 复盘中, only stage 6 (latest attempt, no completion basis) or active ruling for 6 is current
        if unit_id == "6":
            latest6 = folded.effective_latest_attempt("6")
            if latest6 is None or att.attempt != latest6.attempt:
                return f"noncurrent:{unit_id}#{att.attempt}", "旧复盘会话已换新，结束旧会话", []
            if _completion_basis_info(folded, "6", att) is not None:
                return f"done-basis:{unit_id}#{att.attempt}", "复盘已有完成依据，结束旧会话", []
            return None
        if unit_id.startswith("裁决:"):
            parent = _ruling_unit_parent(folded, unit_id)
            if parent is not None and parent[0] == "6" and not is_unit_done(folded, unit_id):
                latest_ru = folded.effective_latest_attempt(unit_id)
                if latest_ru is not None and att.attempt == latest_ru.attempt:
                    return None
        c_key = folded.close["key"] if folded.close else "close"
        return f"retro-noncurrent:{c_key}", "需求已进入复盘，旧会话不再是当前单元，结束旧会话", [c_key]

    # 1. 被 redo 截点作废
    cutoff = folded.cutoff_for(unit_id)
    if cutoff >= 0 and b_idx <= cutoff:
        p_refs = [folded.plan["key"]] if folded.plan else []
        return f"redo:{cutoff}", "路线 redo 截点作废了本单元旧会话，结束旧会话", p_refs

    # 2. 换新（不再是最新 attempt）
    latest_att = folded.effective_latest_attempt(unit_id)
    if latest_att is None or att.attempt != latest_att.attempt:
        return f"superseded:{unit_id}#{att.attempt}", "单元已换新，旧会话不再是当前 attempt，结束旧会话", []

    # 3. 单元已经有了完成依据（例如裁决放行/用户放行）
    basis = _completion_basis_info(folded, unit_id, att)
    if basis is not None:
        return f"basis:{basis[1]}", "单元已有完成依据，结束旧会话", [basis[1]]

    # 3b. R5-R11: 新版设计改了 design_hash / te_hash 待重新确认 -> 停下基于旧设计开出的阶段 3+/修复/上线准备会话
    if design_reconfirm_needed(folded) and folded.design is not None:
        d_idx = folded.record_index.get(folded.design["key"], -1)
        if b_idx < d_idx and (is_merge_unit(unit_id) or unit_id in {"3", "4", "5"}):
            return (
                f"design-changed:{folded.design['key']}",
                f"设计已更新为 {folded.design['key']} 需重新确认，先结束基于旧设计的会话",
                [folded.design["key"]],
            )

    plan_stage_ids = {st["id"] for st in (folded.plan.get("stages") or [])} if folded.plan else set()
    cur_st = current_stage_obj(folded)
    cur_st_id = cur_st["id"] if cur_st is not None else None

    # 4. 阶段单元：从有效路线删掉，或不再是当前阶段
    if is_stage_unit(unit_id):
        p_refs = [folded.plan["key"]] if folded.plan else []
        if unit_id not in plan_stage_ids:
            return f"dropped:{folded.plan['key'] if folded.plan else 'plan'}", "该阶段已从有效路线删掉，结束旧会话", p_refs
        if unit_id != cur_st_id:
            return f"noncurrent-stage:{unit_id}", "该阶段不再是当前阶段，结束旧会话", p_refs
        if "4" not in plan_stage_ids and folded.pending_problems():
            return f"pending-problems:{unit_id}", "存在用户验收待修问题需先走修复批次，结束旧会话", []
        return None

    # 5. 修复批次单元：已完成，或（路线含 4 时当前阶段不再是 4）
    if is_fix_batch_unit(unit_id):
        if is_unit_done(folded, unit_id) or ("4" in plan_stage_ids and cur_st_id != "4"):
            return f"noncurrent-fix:{unit_id}", "修复批次不再是当前单元，结束旧会话", []
        return None

    # 6. 裁决单元：已结束、父单元已删/已完成/被设计作废/已换新，或问题裁决已失效
    if unit_id.startswith("裁决:"):
        if is_unit_done(folded, unit_id):
            return f"done-ruling:{unit_id}", "裁决单元已结束，结束旧会话", []
        if _is_obsolete_ruling_unit(folded, unit_id):
            return f"obsolete-ruling:{unit_id}", "裁决目标已失效，结束旧会话", []
        return None

    return None


def _has_active_stop_fail(folded: FoldedIssue) -> bool:
    """I4 / R5-S2: True when any unstopped brief on this issue has an unvoided bell:stop-fail."""
    return any(att.stop_fail_bell is not None and att.stopped is None for _, att in all_unstopped_briefs(folded))
