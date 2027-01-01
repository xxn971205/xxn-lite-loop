"""Fold Pass 2 prevalidation/orphan filtering and Pass 4a/4b ruling I3 & problem-event replay."""

from __future__ import annotations

from typing import Any

from ..verification_scope import scope_error
from ..schema import (
    CorruptedRecord,
    VALID_RULING_TRIAGE_VALUES,
    check_record_role_authorization,
    expected_done_when_ids,
    is_fix_batch_unit,
    validate_record_core_schema,
    validate_unit_brief_refs,
)
from .policies import (
    _attempt_done_order,
    ruling_policy_for_unit,
)
from .state import (
    FoldedIssue,
    FoldedProblem,
    _unit_record_target_brief,
)


def _prevalidate_pass2_record(
    parsed: dict[str, Any],
    comment: dict[str, Any],
    folded: FoldedIssue,
    stopped_briefs_seen: set[str],
    delivered_briefs_seen: set[str],
) -> CorruptedRecord | None:
    """Pass 2 record-level authorization, freeze-window (R5-H1/I4), and receipt completeness checks."""
    cid = comment.get("id", -1)
    url = comment.get("url", "")

    schema_err = validate_record_core_schema(parsed)
    if schema_err:
        return CorruptedRecord(
            comment_id=cid,
            url=url,
            error=f"记录结构校验失败：{schema_err}",
        )

    role_err = check_record_role_authorization(parsed, folded.by_key)
    if role_err:
        return CorruptedRecord(
            comment_id=cid,
            url=url,
            error=f"权限校验失败（I5）：{role_err}",
        )

    brief_ref_err = validate_unit_brief_refs(parsed, folded.ref, folded.by_key)
    if brief_ref_err:
        return CorruptedRecord(
            comment_id=cid,
            url=url,
            error=f"简报引用校验失败（I5/I6）：{brief_ref_err}",
        )

    target_bkey = _unit_record_target_brief(parsed)
    if target_bkey is not None:
        is_follow_unit = parsed.get("by") == "跟进"
        frozen_set = stopped_briefs_seen if is_follow_unit else (stopped_briefs_seen | delivered_briefs_seen)
        hit_frozen = target_bkey in frozen_set or any(
            isinstance(rk, str) and rk in frozen_set for rk in (parsed.get("refs") or [])
        )
        if hit_frozen:
            reason_tag = "已记 stopped" if target_bkey in stopped_briefs_seen else "已交回执/裁决冻结写权限"
            return CorruptedRecord(
                comment_id=cid,
                url=url,
                error=f"简报 {target_bkey} {reason_tag}，后续注入记录 {parsed.get('key')!r} 违反 R5-H1/I4",
            )

    if parsed["kind"] == "receipt":
        r_status = parsed.get("status")
        is_comp = r_status == "完成" or (r_status == "待确认" and parsed.get("after_confirm") == "完成")
        if is_comp:
            r_checks = parsed.get("checks")
            r_stage = parsed.get("stage") or ""
            reports_problems = r_stage == "4" and parsed.get("result") == "有问题"
            bad_receipt_err: str | None = None
            if not isinstance(r_checks, list) or not r_checks:
                bad_receipt_err = "完成/待确认(完成)回执缺少 checks"
            elif any(not isinstance(c, dict) or not isinstance(c.get("ok"), bool) for c in r_checks):
                bad_receipt_err = "回执检查项 ok 必须为布尔值"
            elif not reports_problems and any(not c["ok"] for c in r_checks):
                bad_receipt_err = "完成/待确认(完成)回执包含 ok=false 的检查项"
            else:
                r_att = parsed.get("attempt")
                if r_stage == "4" and parsed.get("result") not in {"通过", "有问题"}:
                    bad_receipt_err = "阶段 4 完成/待确认(完成)回执缺少合法 result"
                elif r_stage and r_att is not None:
                    b_rec = folded.by_key.get(f"brief:{r_stage}#{r_att}")
                    expected_ids = set(expected_done_when_ids(b_rec))
                    if expected_ids:
                        present_ids = {c.get("id") for c in r_checks if isinstance(c, dict)}
                        if not expected_ids.issubset(present_ids):
                            bad_receipt_err = f"回执 checks 漏覆盖简报完成判定 {sorted(expected_ids - present_ids)}"
                    if b_rec and not bad_receipt_err:
                        bad_receipt_err = scope_error(b_rec, parsed)
            if bad_receipt_err:
                return CorruptedRecord(
                    comment_id=cid,
                    url=url,
                    error=f"回执校验失败（5.3）：{bad_receipt_err}",
                )

    return None


def _filter_orphan_unit_records(folded: FoldedIssue, pending_receipt: str | None = None) -> list[dict[str, Any]]:
    """Pass 2b (R5-S1): Reject unit design/review/problem records lacking a subsequent receipt for the same <u#a>."""
    excluded_keys: set[str] = set()
    for idx, rec in enumerate(folded.records):
        if rec.get("by") in {"阶段", "修复"} and rec.get("kind") in {"design", "review", "problem"}:
            st = rec.get("stage") or ""
            att_n = rec.get("attempt")
            rkey = f"receipt:{st}#{att_n}" if (st and att_n is not None) else ""
            # Exclude the entire pending bundle, including attachments restored by historical replay.
            if rkey == pending_receipt:
                excluded_keys.add(rec["key"])
                continue
            r_idx = folded.record_index.get(rkey, -1) if rkey else -1
            if r_idx <= idx:
                k = rec["key"]
                excluded_keys.add(k)
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=folded.comment_id_by_key.get(k, -1),
                        url=folded.comment_url_by_key.get(k, ""),
                        error=f"孤立工作会话记录 {k!r}（缺少排在其后的同次尝试回执 {rkey!r}，违反 R5-S1）",
                    )
                )
    if excluded_keys:
        return [r for r in folded.records if r["key"] not in excluded_keys]
    return list(folded.records)


def _validate_pass4a_rulings(folded: FoldedIssue) -> None:
    """Pass 4a: I3 fold-time validation of ruling outcomes against '裁决能交什么'."""
    for r_idx, rec in enumerate(folded.records):
        if rec["kind"] != "ruling":
            continue
        ru_id = rec.get("stage") or ""
        if not ru_id.startswith("裁决:"):
            continue
        policy = ruling_policy_for_unit(folded, ru_id, at_idx=r_idx - 1)
        outcome = rec.get("outcome")
        r_cid = folded.comment_id_by_key.get(rec["key"], -1)
        r_url = folded.comment_url_by_key.get(rec["key"], "")
        if outcome not in policy["allowed_outcomes"]:
            folded.corrupted.append(
                CorruptedRecord(
                    comment_id=r_cid,
                    url=r_url,
                    error=f"裁决越权（I3）：{ru_id} 只允许 {sorted(policy['allowed_outcomes'])}，收到 {outcome!r}",
                )
            )
        elif outcome == "问题分诊":
            triage = rec.get("triage") or {}
            tpid = policy["target_pid"]
            if not isinstance(triage, dict) or (tpid and tpid not in triage):
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=r_cid,
                        url=r_url,
                        error=f"裁决问题分诊（I3）未覆盖触发问题 {tpid!r}",
                    )
                )
            elif any(v not in VALID_RULING_TRIAGE_VALUES for v in triage.values()):
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=r_cid,
                        url=r_url,
                        error=f"裁决问题分诊（I3）包含非法分诊值：{triage}",
                    )
                )


def _replay_pass4b_problems(
    folded: FoldedIssue,
    problem_events: list[tuple[tuple[int, int], str, Any]],
) -> None:
    """Pass 4b: Chronological replay of problem events + done fix batches (3.修-B<k>, R4-S2 & I7)."""
    for uid in sorted(folded.unit_attempts.keys()):
        if not is_fix_batch_unit(uid):
            continue
        att = max(folded.unit_attempts[uid].values(), key=lambda a: a.first_idx, default=None)
        if att is None:
            continue
        done_ord = _attempt_done_order(folded, uid, att)
        if done_ord is None:
            continue
        fixes = (att.receipt or {}).get("fixes") or {}
        receipt_key = att.receipt["key"] if att.receipt else ""
        if fixes:
            problem_events.append((done_ord, "batch_done", (uid, receipt_key, fixes)))

    problem_events.sort(key=lambda item: item[0])
    for ev_ord, ev_kind, payload in problem_events:
        if ev_kind == "problem":
            p_idx, rec = payload
            pid = rec["pid"]
            prev = folded.problems.get(pid)
            marked_todo_idx = (
                p_idx
                if (rec["triage"] == "修" and rec["state"] == "待修")
                else (prev.last_marked_todo_idx if prev else -1)
            )
            marked_todo_order = (
                ev_ord
                if (rec["triage"] == "修" and rec["state"] == "待修")
                else (prev.last_marked_todo_order if prev else (-1, 0))
            )
            triage_change_idx = prev.last_triage_change_idx if prev else -1
            triage_change_order = prev.last_triage_change_order if prev else (-1, 0)
            streak = prev.unfixed_streak if prev else 0
            streak_rec = prev.unfixed_trigger_receipt if prev else None
            if prev is not None and prev.triage != rec["triage"]:
                triage_change_idx = p_idx
                triage_change_order = ev_ord
                streak = 0
                streak_rec = None
            repro = rec.get("repro") or (prev.repro if prev else "")
            smoke_repro = rec.get("smoke_repro", "")
            if prev and "smoke_repro" not in rec and rec["by"] == "搭档" and not rec.get("repro"):
                smoke_repro = prev.smoke_repro
            folded.problems[pid] = FoldedProblem(
                pid=pid,
                latest_record=rec,
                triage=rec["triage"],
                state=rec["state"],
                baseline=rec["baseline"],
                repro=repro,
                smoke_repro=smoke_repro if smoke_repro.strip() else "",
                repo=rec.get("repo") or (prev.repo if prev else ""),
                last_marked_todo_idx=marked_todo_idx,
                last_marked_todo_order=marked_todo_order,
                last_triage_change_idx=triage_change_idx,
                last_triage_change_order=triage_change_order,
                unfixed_streak=streak,
                unfixed_trigger_receipt=streak_rec,
            )
        elif ev_kind == "ruling_triage":
            r_idx, rec = payload
            for pid, new_triage in (rec.get("triage") or {}).items():
                if pid in folded.problems and new_triage in VALID_RULING_TRIAGE_VALUES:
                    fp = folded.problems[pid]
                    if fp.triage != new_triage or fp.unfixed_streak >= 2:
                        fp.last_triage_change_idx = r_idx
                        fp.last_triage_change_order = ev_ord
                    fp.triage = new_triage
                    fp.unfixed_streak = 0
                    fp.unfixed_trigger_receipt = None
                    if new_triage == "不修":
                        fp.state = "关闭"
                    elif new_triage == "修":
                        fp.state = "待修"
                        fp.last_marked_todo_idx = r_idx
                        fp.last_marked_todo_order = ev_ord
        elif ev_kind == "confirm_triage":
            c_idx, pid, choice, ask_key = payload
            if pid in folded.problems:
                fp = folded.problems[pid]
                if (choice == "回需求规划" and folded.plan_referencing_ask(ask_key)
                        and folded.record_index[fp.latest_record["key"]] < folded.record_index[ask_key]):
                    del folded.problems[pid]
                elif choice in {"改为修", "修"}:
                    fp.triage = "修"
                    fp.state = "待修"
                    fp.unfixed_streak = 0
                    fp.unfixed_trigger_receipt = None
                    fp.last_marked_todo_idx = c_idx
                    fp.last_marked_todo_order = ev_ord
                    fp.last_triage_change_idx = c_idx
                    fp.last_triage_change_order = ev_ord
                elif choice == "不修":
                    fp.triage = "不修"
                    fp.state = "关闭"
                    fp.unfixed_streak = 0
                    fp.unfixed_trigger_receipt = None
                    fp.last_triage_change_idx = c_idx
                    fp.last_triage_change_order = ev_ord
        elif ev_kind == "batch_done":
            uid, receipt_key, fixes = payload
            for pid, fix_val in fixes.items():
                fp = folded.problems.get(pid)
                if fp is None:
                    continue
                if fix_val == "修好":
                    if fp.triage == "修" and fp.state == "待修":
                        fp.state = "已修"
                    fp.unfixed_streak = 0
                    fp.unfixed_trigger_receipt = None
                elif fix_val == "没修好":
                    if fp.triage == "修" and fp.state == "待修":
                        fp.unfixed_streak += 1
                        fp.unfixed_trigger_receipt = receipt_key
