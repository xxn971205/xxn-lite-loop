"""Chronological event folding (Pass 1/2/2b) from Git issue comments into FoldedIssue."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from ..schema import (
    CorruptedRecord,
    DESIGN_RECONFIRM_ASK_KEY_RE,
    DESIGN_RECONFIRM_AUTO_KEY_RE,
    DOWNGRADE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    MERGE_AUTO_CONFIRM_KEY_RE,
    VALID_RULING_TRIAGE_VALUES,
    check_record_role_authorization,
    evaluate_void_chain,
    is_fix_batch_unit,
    parse_comment_record,
)

from .state import (
    BRIEF_KEY_RE,
    ENTRY_ASK_RE,
    FoldedIssue,
    FoldedProblem,
    RECEIPT_KEY_RE,
    REVIEW_KEY_RE,
    UnitAttempt,
    _design_hash_of,
    _entry_stage_group,
    _extract_comment_human_body,
    _is_plan_effective,
    _problem_pid_from_ruling_trigger,
    _ruling_unit_parent,
    _te_hash_of,
    _unit_has_delivery,
    _unit_record_target_brief,
    _valid_patrols_for_attempt,
    effective_plan_tier,
    first_delivery_stage_id,
    is_retro_on,
    collect_merge_evidence_errors,
)
from .policies import (
    _attempt_done_order,
    _is_retro_ended,
    _non_current_running_stop_reason,
    _review_limit_trigger_key,
    _unresolved_reconcile_bell,
    evaluate_reviews_against_limit,
    review_limit_exceeded,
    ruling_policy_for_unit,
)
from .unit_eval import _handover_trigger

def running_session_stop_reason(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> tuple[str, str, list[str]] | None:
    """P-1: Single authoritative stop-reason predicate for an undelivered, unstopped non-follow brief.
    Reuses the exact same stop conditions as `evaluate_issue` & `_evaluate_unit` (close, stop-fail,
    `_non_current_running_stop_reason` incl. design-changed / noncurrent-stage / pending-problems / redo /
    dropped / obsolete-ruling, `_handover_trigger`, patrol 失联 / 2nd+ 偏离·轮数过多, and review_limit)."""
    if unit_id == "跟进" or att is None or att.brief is None:
        return None
    if att.stopped is not None or _unit_has_delivery(unit_id, att):
        return None

    b_idx = folded.record_index.get(att.brief["key"], att.first_idx)

    # 0a. A1: Unvoided corrupted record exists -> all running sessions must stop
    if folded.corrupted:
        first_bad = folded.corrupted[0]
        return (
            f"corrupt:{first_bad.comment_id}",
            f"发现坏记录（评论 #{first_bad.comment_id}），需求暂停，结束会话",
            [],
        )

    # 0b. A2: Externally closed issue without close record -> all running sessions must stop
    if folded.close is None and folded.issue.get("state") == "closed":
        closed_at = folded.issue.get("closed_at") or "unknown"
        return (
            f"external-close:{closed_at}",
            "需求已被外部关闭（对账不符），结束会话",
            [],
        )

    # 0c. D2=A: Unvoided reconcile-mismatch patrol or bell -> all running sessions must stop first
    if folded.reconcile_patrols:
        latest_rp = folded.reconcile_patrols[-1]
        return (
            f"reconcile-mismatch:{latest_rp['key']}",
            f"对账不符（{latest_rp['key']}），需求暂停，结束会话",
            [latest_rp["key"]],
        )
    rec_bell = _unresolved_reconcile_bell(folded)
    if rec_bell is not None:
        return (
            f"reconcile-mismatch:{rec_bell['key']}",
            f"对账不符（{rec_bell['key']}），需求暂停，结束会话",
            [rec_bell["key"]],
        )

    # 1. Close recorded (A4 / A5)
    in_retro = False
    if folded.close is not None:
        retro_ended = _is_retro_ended(folded)
        if b_idx < folded.close_index or not is_retro_on(folded.plan) or retro_ended:
            return ("close", "需求已收尾，结束在跑会话", [folded.close["key"]])
        in_retro = True

    # 2. Active stop-fail bell (I4 / R5-H4)
    if att.stop_fail_bell is not None:
        return ("stop-fail", "此前结束会话失败，会话已处于待结束状态", [att.stop_fail_bell["key"]])

    # 3. Non-current running session (redo, superseded, basis, design-changed, dropped,
    #    noncurrent-stage, pending-problems, obsolete-ruling, retro-noncurrent)
    nc = _non_current_running_stop_reason(folded, unit_id, att, in_retro=in_retro)
    if nc is not None:
        return nc

    # 4. Unit-level stop triggers shared with `_evaluate_unit`
    ho = _handover_trigger(folded, unit_id, att)
    if ho is not None:
        tkey, reason, _ = ho
        return (f"handover:{tkey}", f"{reason}，结束旧会话", [tkey])

    valid_patrols = _valid_patrols_for_attempt(unit_id, att)
    lost_patrols = [p for p in valid_patrols if p["finding"] == "失联"]
    if lost_patrols:
        p = lost_patrols[-1]
        return (f"lost:{p['key']}", "巡检报失联，结束会话确认已退出", [p["key"]])

    drift_patrols = [p for p in valid_patrols if p["finding"] in {"偏离", "轮数过多"}]
    if len(drift_patrols) >= 2:
        latest_p = drift_patrols[-1]
        return (
            f"drift:{latest_p['key']}",
            f"{latest_p['finding']}第 {len(drift_patrols)} 次，结束会话",
            [latest_p["key"]],
        )

    if review_limit_exceeded(folded.plan, att):
        tk = _review_limit_trigger_key(folded.plan, att)
        return (f"review-limit:{tk}", f"{unit_id}#{att.attempt} 评审已到上限仍未通过，结束会话", [tk])

    return None


def has_stop_trigger_before_delivery(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt | None,
) -> bool:
    """R5-H4 (option a) & P-1: Single-source late-delivery check on pre-delivery state `folded`.
    Returns True iff the undelivered & unstopped brief already satisfies `running_session_stop_reason`."""
    if att is None or att.brief is None:
        return False
    return running_session_stop_reason(folded, unit_id, att) is not None


def fold_issue(
    issue: dict[str, Any],
    owner: str,
    *,
    exclude_comment_ids: Collection[int] | None = None,
) -> FoldedIssue:
    """Fold an issue's comments into structured state per 5.1 & 5.2 (R5)."""
    ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    folded = FoldedIssue(issue=issue, ref=ref, owner=owner)
    folded.merged_prs = dict(issue.get("merged_prs") or {})
    exclude_ids: set[int] = {int(x) for x in exclude_comment_ids} if exclude_comment_ids else set()

    void_pairs: list[tuple[int, int]] = []
    unindexed_voided: set[int] = set()
    for comment in issue.get("comments", []):
        if exclude_ids and comment.get("id") in exclude_ids:
            continue
        if comment.get("author") != owner:
            continue
        parsed = parse_comment_record(comment)
        if isinstance(parsed, dict) and parsed.get("kind") == "void" and parsed.get("by") == "搭档":
            cid = parsed.get("comment")
            if isinstance(cid, int) and not isinstance(cid, bool):
                v_cid = comment.get("id")
                if isinstance(v_cid, int) and not isinstance(v_cid, bool):
                    void_pairs.append((v_cid, cid))
                else:
                    unindexed_voided.add(cid)
    active_voided, voided_at_cid = evaluate_void_chain(void_pairs)
    folded.voided_comment_ids = active_voided | unindexed_voided

    # Pass 2: collect non-voided owner records & corrupted / unauthorized blocks
    stopped_briefs_seen: set[str] = set()
    delivered_briefs_seen: set[str] = set()
    voided_corrupted: list[tuple[int, int, CorruptedRecord]] = []
    for comment in issue.get("comments", []):
        if exclude_ids and comment.get("id") in exclude_ids:
            continue
        if comment.get("author") != owner:
            continue
        c_id = comment.get("id")
        if c_id in folded.voided_comment_ids:
            # Track corrupted records voided later so historical pre_state replay before void_cid sees A1
            if isinstance(c_id, int) and c_id in voided_at_cid:
                v_parsed = parse_comment_record(comment)
                if isinstance(v_parsed, CorruptedRecord):
                    voided_corrupted.append((c_id, voided_at_cid[c_id], v_parsed))
                elif isinstance(v_parsed, dict) and v_parsed.get("kind") != "ledger":
                    v_role_err = check_record_role_authorization(v_parsed, folded.by_key)
                    if v_role_err:
                        voided_corrupted.append(
                            (
                                c_id,
                                voided_at_cid[c_id],
                                CorruptedRecord(
                                    comment_id=c_id,
                                    url=comment.get("url", ""),
                                    error=f"权限校验失败（I5）：{v_role_err}",
                                ),
                            )
                        )
            continue
        parsed = parse_comment_record(comment)
        if parsed is None:
            continue
        if isinstance(parsed, CorruptedRecord):
            folded.corrupted.append(parsed)
            continue
        if parsed["kind"] == "ledger":
            folded.ledger_comment_id = comment["id"]
            continue

        # 5.1 剩余风险 & I5 & R5-S1: 折叠时校验种类×角色与简报归属，不符按坏记录（A1）处理
        role_err = check_record_role_authorization(parsed, folded.by_key)
        if role_err:
            folded.corrupted.append(
                CorruptedRecord(
                    comment_id=comment.get("id", -1),
                    url=comment.get("url", ""),
                    error=f"权限校验失败（I5）：{role_err}",
                )
            )
            continue

        # R5-S1 & R5-H1 & I4: 在 receipt / ruling / stopped 之后出现的同 <u#a> 单元记录一律按坏记录（A1）处理
        # （跟进仅限 stopped 之后）
        target_bkey = _unit_record_target_brief(parsed)
        if target_bkey is not None:
            is_follow_unit = parsed.get("by") == "跟进"
            frozen_set = stopped_briefs_seen if is_follow_unit else (stopped_briefs_seen | delivered_briefs_seen)
            hit_frozen = target_bkey in frozen_set or any(
                isinstance(rk, str) and rk in frozen_set for rk in (parsed.get("refs") or [])
            )
            if hit_frozen:
                reason_tag = "已记 stopped" if target_bkey in stopped_briefs_seen else "已交回执/裁决冻结写权限"
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=comment.get("id", -1),
                        url=comment.get("url", ""),
                        error=f"简报 {target_bkey} {reason_tag}，后续注入记录 {parsed.get('key')!r} 违反 R5-H1/I4",
                    )
                )
                continue

        # 5.1 & 5.3: 折叠时校验绕过脚本注入的非法完成回执（含待确认 after_confirm=完成），不符按坏记录（A1）处理
        if parsed["kind"] == "receipt":
            r_status = parsed.get("status")
            is_comp = r_status == "完成" or (r_status == "待确认" and parsed.get("after_confirm") == "完成")
            if is_comp:
                r_checks = parsed.get("checks")
                bad_receipt_err: str | None = None
                if not isinstance(r_checks, list) or not r_checks:
                    bad_receipt_err = "完成/待确认(完成)回执缺少 checks"
                elif any(not isinstance(c, dict) or c.get("ok") is not True for c in r_checks):
                    bad_receipt_err = "完成/待确认(完成)回执包含 ok=false 的检查项"
                else:
                    r_stage = parsed.get("stage") or ""
                    r_att = parsed.get("attempt")
                    if r_stage == "4" and parsed.get("result") not in {"通过", "有问题"}:
                        bad_receipt_err = "阶段 4 完成/待确认(完成)回执缺少合法 result"
                    elif r_stage and r_att is not None:
                        b_rec = folded.by_key.get(f"brief:{r_stage}#{r_att}")
                        if b_rec and b_rec.get("done_when"):
                            dw = b_rec["done_when"]
                            expected_ids = {
                                (str(item["id"]) if isinstance(item, dict) and item.get("id") else f"C{i + 1}")
                                for i, item in enumerate(dw)
                            }
                            present_ids = {c.get("id") for c in r_checks if isinstance(c, dict)}
                            if not expected_ids.issubset(present_ids):
                                bad_receipt_err = f"回执 checks 漏覆盖简报完成判定 {sorted(expected_ids - present_ids)}"
                if bad_receipt_err:
                    folded.corrupted.append(
                        CorruptedRecord(
                            comment_id=comment.get("id", -1),
                            url=comment.get("url", ""),
                            error=f"回执校验失败（5.3）：{bad_receipt_err}",
                        )
                    )
                    continue

        key = parsed["key"]
        if key in folded.by_key:
            continue
        if parsed["kind"] == "stopped" and isinstance(parsed.get("brief"), str):
            stopped_briefs_seen.add(parsed["brief"])
        elif parsed["kind"] in {"receipt", "ruling"}:
            tb = _unit_record_target_brief(parsed)
            if tb:
                delivered_briefs_seen.add(tb)
        idx = len(folded.records)
        folded.by_key[key] = parsed
        folded.record_index[key] = idx
        folded.comment_url_by_key[key] = comment.get("url", "")
        folded.comment_id_by_key[key] = comment.get("id", -1)
        folded.comment_body_by_key[key] = _extract_comment_human_body(comment.get("body", ""))
        folded.records.append(parsed)

    # Pass 2b (R5-S1): 任何 by in {"阶段", "修复"} 的 design/review/problem 若无排在其后的同 <u#a> receipt，按坏记录（A1）拦截
    orphan_keys: set[str] = set()
    for idx, rec in enumerate(folded.records):
        if rec.get("by") in {"阶段", "修复"} and rec.get("kind") in {"design", "review", "problem"}:
            st = rec.get("stage") or ""
            att_n = rec.get("attempt")
            rkey = f"receipt:{st}#{att_n}" if (st and att_n is not None) else ""
            r_idx = folded.record_index.get(rkey, -1) if rkey else -1
            if r_idx <= idx:
                k = rec["key"]
                orphan_keys.add(k)
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=folded.comment_id_by_key.get(k, -1),
                        url=folded.comment_url_by_key.get(k, ""),
                        error=f"孤立工作会话记录 {k!r}（缺少排在其后的同次尝试回执 {rkey!r}，违反 R5-S1）",
                    )
                )
    if orphan_keys:
        clean_records = [r for r in folded.records if r["key"] not in orphan_keys]
    else:
        clean_records = list(folded.records)

    return _fold_clean_records(
        issue=issue,
        owner=owner,
        records=clean_records,
        comment_url_by_key=folded.comment_url_by_key,
        comment_id_by_key=folded.comment_id_by_key,
        comment_body_by_key=folded.comment_body_by_key,
        voided_comment_ids=folded.voided_comment_ids,
        ledger_comment_id=folded.ledger_comment_id,
        corrupted=folded.corrupted,
        voided_corrupted=voided_corrupted,
    )


def _fold_clean_records(
    *,
    issue: dict[str, Any],
    owner: str,
    records: list[dict[str, Any]],
    comment_url_by_key: dict[str, str],
    comment_id_by_key: dict[str, int],
    comment_body_by_key: dict[str, str],
    voided_comment_ids: set[int],
    ledger_comment_id: int | None,
    corrupted: list[CorruptedRecord],
    voided_corrupted: list[tuple[int, int, CorruptedRecord]] | None = None,
    precomputed_late: frozenset[tuple[str, int]] | None = None,
    as_of_max_cid: int | None = None,
) -> FoldedIssue:
    """Fold validated owner records chronologically, computing `late_delivery` against exact `pre_state`."""
    ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    if as_of_max_cid is not None:
        orig_merged = issue.get("merged_prs") or {}
        orig_prs = issue.get("prs") or {}
        filtered_merged = {
            k: v
            for k, v in orig_merged.items()
            if int(v.get("after_comment_id", 0)) <= as_of_max_cid
        }
        filtered_prs: dict[str, Any] = {}
        for k, v in orig_prs.items():
            if not isinstance(v, dict):
                continue
            if k in orig_merged and k not in filtered_merged:
                cp = dict(v)
                cp["state"] = "open"
                cp["merged"] = False
                filtered_prs[k] = cp
            else:
                filtered_prs[k] = v
        eff_issue = dict(issue)
        eff_issue["merged_prs"] = filtered_merged
        eff_issue["prs"] = filtered_prs
        eff_issue["state"] = "open"
        eff_issue["closed_at"] = None
    else:
        eff_issue = issue

    folded = FoldedIssue(issue=eff_issue, ref=ref, owner=owner)
    folded.merged_prs = dict(eff_issue.get("merged_prs") or {})
    folded.voided_comment_ids = set(voided_comment_ids)
    folded.ledger_comment_id = ledger_comment_id
    folded.corrupted = list(corrupted)
    folded.records = list(records)
    folded.by_key = {r["key"]: r for r in records}
    folded.record_index = {r["key"]: i for i, r in enumerate(records)}
    folded.comment_url_by_key = {r["key"]: comment_url_by_key.get(r["key"], "") for r in records}
    folded.comment_id_by_key = {r["key"]: comment_id_by_key.get(r["key"], -1) for r in records}
    folded.comment_body_by_key = {r["key"]: comment_body_by_key.get(r["key"], "") for r in records}

    # Pre-scan asks and confirms so plan effectiveness can be determined accurately
    all_asks: dict[str, dict[str, Any]] = {}
    all_confirms_by_ask: dict[str, dict[str, Any]] = {}
    for rec in folded.records:
        if rec["kind"] == "ask":
            all_asks[rec["key"]] = rec
        elif rec["kind"] == "confirm":
            for rk in rec.get("refs") or []:
                if rk in all_asks or (isinstance(rk, str) and rk.startswith("ask:")):
                    all_confirms_by_ask[rk] = rec

    def _ensure_attempt(unit_id: str, att_num: int, idx: int) -> UnitAttempt:
        by_att = folded.unit_attempts.setdefault(unit_id, {})
        if att_num not in by_att:
            by_att[att_num] = UnitAttempt(attempt=att_num, first_idx=idx)
        return by_att[att_num]

    problem_events: list[tuple[tuple[int, int], str, Any]] = []
    stop_fail_prefix = f"stop-fail:{ref}:"
    late_delivery_attempts: set[tuple[str, int]] = set()
    design_records_seen: list[tuple[int, dict[str, Any]]] = []

    def _refresh_latest_valid_design() -> None:
        valid_designs = [
            drec
            for _, drec in design_records_seen
            if not (
                drec.get("by") == "阶段"
                and (drec.get("stage") or "", drec.get("attempt")) in late_delivery_attempts
            )
        ]
        folded.design = valid_designs[-1] if valid_designs else None

    def _check_delivery_late(kind_name: str, delivery_idx: int, u_id: str, att_n: int) -> bool:
        if precomputed_late is not None:
            return (u_id, att_n) in precomputed_late
        delivery_cid = comment_id_by_key.get(records[delivery_idx]["key"], -1)
        bundle_cids: set[int] = set()
        prefix_recs: list[dict[str, Any]] = []
        for r in records[:delivery_idx]:
            if (
                kind_name == "receipt"
                and r.get("by") in {"阶段", "修复"}
                and r.get("kind") in {"design", "review", "problem"}
                and (r.get("stage") or "") == u_id
                and r.get("attempt") == att_n
            ):
                rcid = comment_id_by_key.get(r["key"], -1)
                if rcid > 0:
                    bundle_cids.add(rcid)
                continue
            prefix_recs.append(r)
        prefix_max_cid = (
            delivery_cid - 1
            if delivery_cid > 0
            else max((comment_id_by_key.get(r["key"], 0) for r in prefix_recs), default=0)
        )
        pre_corrupted: list[CorruptedRecord] = []
        if delivery_cid > 0:
            for bad in corrupted:
                if 0 < bad.comment_id < delivery_cid and bad.comment_id not in bundle_cids:
                    pre_corrupted.append(bad)
            if voided_corrupted:
                for bad_cid, v_cid, bad_obj in voided_corrupted:
                    if 0 < bad_cid < delivery_cid and v_cid > delivery_cid and bad_cid not in bundle_cids:
                        pre_corrupted.append(bad_obj)
        pre_state = _fold_clean_records(
            issue=issue,
            owner=owner,
            records=prefix_recs,
            comment_url_by_key=comment_url_by_key,
            comment_id_by_key=comment_id_by_key,
            comment_body_by_key=comment_body_by_key,
            voided_comment_ids=voided_comment_ids,
            ledger_comment_id=ledger_comment_id,
            corrupted=pre_corrupted,
            precomputed_late=frozenset(late_delivery_attempts),
            as_of_max_cid=prefix_max_cid,
        )
        pre_ua = (pre_state.unit_attempts.get(u_id) or {}).get(att_n)
        return has_stop_trigger_before_delivery(pre_state, u_id, pre_ua)

    # Pass 3: Fold chronologically
    for idx, rec in enumerate(folded.records):
        kind = rec["kind"]
        key = rec["key"]
        stage = rec.get("stage") or ""
        attempt = rec.get("attempt")
        refs = rec.get("refs") or []
        cid = folded.comment_id_by_key.get(key, -1)

        if kind == "intake":
            folded.intake = rec
        elif kind == "design":
            folded.design = rec
            design_records_seen.append((idx, rec))
        elif kind == "plan":
            eff, waiting_asks, eff_idx = _is_plan_effective(
                rec,
                idx,
                all_asks,
                all_confirms_by_ask,
                folded.record_index,
                prev_effective_plan=folded.plan,
                prev_effective_tier=folded.effective_plan_tier if folded.plan is not None else None,
            )
            if not eff:
                folded.ineffective_plans.append((rec, waiting_asks))
                continue
            folded.plans.append((eff_idx, rec))
            folded.plans.sort(key=lambda item: item[0])
            folded.plan_index, folded.plan = folded.plans[-1]
            cur_tier = "定型"
            for _, pl in folded.plans:
                cur_tier = effective_plan_tier(pl, cur_tier)
            folded.effective_plan_tier = cur_tier
            # 5.2 主线: 截点只由列出它的那一版路线设定，后来的版本不列 redo 不会再触发重做
            for r_stage in rec.get("redo") or []:
                folded.redo_cutoff[r_stage] = max(folded.redo_cutoff.get(r_stage, -1), eff_idx)
                folded.redo_plan_version[r_stage] = int(rec["version"])
                if r_stage == "2":
                    folded.confirmed_design_hash = None
                    folded.confirmed_te_hash = None
                    folded.design_baseline_established = False
                if r_stage == "4":
                    folded.problems.clear()
                    problem_events.clear()
        elif kind == "run":
            folded.run = rec
        elif kind == "close":
            folded.close = rec
            folded.close_index = idx
        elif kind == "follow":
            folded.follows.append(rec)
        elif kind == "bell":
            folded.bells.append(rec)
            folded.bell_for_keys.add(rec["for"])
            for_val = rec.get("for") or ""
            if for_val.startswith(f"reconcile-mismatch:{ref}:"):
                folded.reconcile_bells.append(rec)
            elif for_val.startswith(stop_fail_prefix):
                rest = for_val[len(stop_fail_prefix) :]
                if "#" in rest:
                    u_part, a_part = rest.rsplit("#", 1)
                    if u_part and a_part.isdigit():
                        ua = _ensure_attempt(u_part, int(a_part), idx)
                        if ua.stopped is None:
                            ua.stop_fail_bell = rec
        elif kind == "stopped":
            bkey = rec.get("brief") or ""
            m_b = BRIEF_KEY_RE.match(bkey)
            u_id = stage or (m_b.group(1) if m_b else "")
            att_n = attempt if attempt is not None else (int(m_b.group(2)) if m_b else 1)
            if u_id:
                ua = _ensure_attempt(u_id, att_n, idx)
                ua.stopped = rec
                ua.stop_fail_bell = None
        elif kind == "merge":
            u_id = rec.get("unit") or stage
            att_n = attempt if attempt is not None else 1
            if u_id:
                _ensure_attempt(u_id, att_n, idx).merge_failure = rec
        elif kind == "problem":
            problem_events.append(((cid, 0), "problem", (idx, rec)))
        elif kind == "brief":
            m_b = BRIEF_KEY_RE.match(key)
            u_id = stage or (m_b.group(1) if m_b else "")
            att_n = attempt if attempt is not None else (int(m_b.group(2)) if m_b else 1)
            if u_id:
                ua = _ensure_attempt(u_id, att_n, idx)
                ua.brief = rec
                if folded.design is not None:
                    ua.brief_design_hash = _design_hash_of(folded.design)
                    ua.brief_te_hash = _te_hash_of(folded.design)
                if u_id.startswith("裁决:"):
                    trigger = u_id.split("裁决:", 1)[1]
                    if trigger.startswith("认不出:"):
                        if u_id not in folded.unrecognized_ruling_units:
                            folded.unrecognized_ruling_units.append(u_id)
                    else:
                        prob_pid = _problem_pid_from_ruling_trigger(folded, trigger)
                        if prob_pid is not None:
                            lst = folded.ruling_units_by_problem.setdefault(prob_pid, [])
                            if u_id not in lst:
                                lst.append(u_id)
                        else:
                            parent = _ruling_unit_parent(folded, u_id)
                            if parent is not None:
                                lst = folded.ruling_units_by_parent.setdefault(parent, [])
                                if u_id not in lst:
                                    lst.append(u_id)
        elif kind == "receipt":
            m_r = RECEIPT_KEY_RE.match(key)
            u_id = stage or (m_r.group(1) if m_r else "")
            att_n = attempt if attempt is not None else (int(m_r.group(2)) if m_r else 1)
            if u_id:
                ua = _ensure_attempt(u_id, att_n, idx)
                if rec.get("late") is True or _check_delivery_late("receipt", idx, u_id, att_n):
                    ua.late_delivery = True
                    late_delivery_attempts.add((u_id, att_n))
                    ua.reviews.clear()
                    ua.review_limit_locked = False
                    ua.review_limit_trigger_key = None
                    _refresh_latest_valid_design()
                elif ua.reviews:
                    # P-6: Anchor review_limit strictly at delivery time (`plan_effective_at(delivery_idx)`)
                    eff_pl = folded.plan_effective_at(idx)
                    if eff_pl and eff_pl.get("review_limit"):
                        hit_lim, trig_k = evaluate_reviews_against_limit(ua.reviews, int(eff_pl["review_limit"]))
                        if hit_lim and not ua.review_limit_locked:
                            ua.review_limit_locked = True
                            ua.review_limit_trigger_key = trig_k
                ua.receipt = rec
        elif kind == "review":
            m_rv = REVIEW_KEY_RE.match(key)
            u_id = stage or (m_rv.group(1) if m_rv else "")
            att_n = attempt if attempt is not None else (int(m_rv.group(2)) if m_rv else 1)
            if u_id:
                ua = _ensure_attempt(u_id, att_n, idx)
                ua.reviews.append(rec)
                # R5-R3: Evaluate review_limit against the plan effective at review write time and lock permanently
                eff_pl = folded.plan_effective_at(idx)
                if eff_pl and eff_pl.get("review_limit"):
                    lim = int(eff_pl["review_limit"])
                    rnd = int(rec.get("round", 0))
                    passed = bool(rec.get("pass", False)) and int(rec.get("blocking", 0)) == 0
                    if (rnd == lim and not passed) or rnd > lim:
                        if not ua.review_limit_locked:
                            ua.review_limit_locked = True
                            ua.review_limit_trigger_key = key
        elif kind == "ruling":
            u_id = stage
            att_n = attempt if attempt is not None else 1
            if not u_id and key.startswith("ruling:"):
                rest = key.split("ruling:", 1)[1]
                if "#" in rest:
                    u_id, n_str = rest.rsplit("#", 1)
                    if n_str.isdigit():
                        att_n = int(n_str)
            if u_id:
                ua = _ensure_attempt(u_id, att_n, idx)
                if rec.get("late") is True or _check_delivery_late("ruling", idx, u_id, att_n):
                    ua.late_delivery = True
                    late_delivery_attempts.add((u_id, att_n))
                ua.ruling = rec
                if u_id.startswith("裁决:"):
                    trigger = u_id.split("裁决:", 1)[1]
                    if trigger.startswith("认不出:"):
                        if u_id not in folded.unrecognized_ruling_units:
                            folded.unrecognized_ruling_units.append(u_id)
                    else:
                        prob_pid = _problem_pid_from_ruling_trigger(folded, trigger)
                        if prob_pid is not None:
                            lst = folded.ruling_units_by_problem.setdefault(prob_pid, [])
                            if u_id not in lst:
                                lst.append(u_id)
                        else:
                            parent = _ruling_unit_parent(folded, u_id)
                            if parent is not None:
                                lst = folded.ruling_units_by_parent.setdefault(parent, [])
                                if u_id not in lst:
                                    lst.append(u_id)
                if not ua.late_delivery and rec.get("outcome") == "问题分诊" and isinstance(rec.get("triage"), dict):
                    problem_events.append(((cid, 0), "ruling_triage", (idx, rec)))
        elif kind == "patrol":
            folded.patrols.append(rec)
            if rec.get("finding") == "对账不符":
                folded.reconcile_patrols.append(rec)
            target = rec.get("target") or ""
            m_b = BRIEF_KEY_RE.match(target)
            if m_b:
                u_id, att_n = m_b.group(1), int(m_b.group(2))
                _ensure_attempt(u_id, att_n, idx).patrols.append(rec)
            elif stage and attempt:
                _ensure_attempt(stage, attempt, idx).patrols.append(rec)
        elif kind == "ask":
            folded.asks[key] = rec
            m_ma = MERGE_ASK_KEY_RE.match(key)
            if m_ma:
                ua_str, ptok, h8 = m_ma.group(1), m_ma.group(2), m_ma.group(3)
                u_part, a_part = ua_str.rsplit("#", 1)
                if a_part.isdigit():
                    ua_obj = _ensure_attempt(u_part, int(a_part), idx)
                    ua_obj.asks[key] = rec
                    ua_obj.merge_asks[(ptok, h8)] = rec
            elif (
                stage
                and attempt is not None
                and not ENTRY_ASK_RE.match(key)
                and not key.startswith("ask:改设计:")
                and not key.startswith("ask:验证未过:")
                and not DESIGN_RECONFIRM_ASK_KEY_RE.match(key)
                and not DOWNGRADE_ASK_KEY_RE.match(key)
            ):
                _ensure_attempt(stage, attempt, idx).asks[key] = rec
        elif kind == "confirm":
            folded.confirms.append(rec)
            eff_plan_now = folded.plan_effective_at(idx)
            plan_sids_now = {str(s.get("id", "")) for s in (eff_plan_now.get("stages") or [])} if eff_plan_now else set()
            first_deliv_now = first_delivery_stage_id(eff_plan_now)

            for rkey in refs:
                if rkey in folded.asks:
                    folded.confirms_by_ask[rkey] = rec
                    choice = rec.get("choice")
                    # 5.2 Table C: 改设计（问题 Pn）答复直接更新分诊
                    if rkey.startswith("ask:改设计:"):
                        prob_key = rkey.split("ask:改设计:", 1)[1]
                        prob_rec = folded.by_key.get(prob_key)
                        if prob_rec and prob_rec.get("pid"):
                            problem_events.append(((cid, 0), "confirm_triage", (idx, prob_rec["pid"], choice, rec)))
                    # 5.2 Table C: 待您裁决（问题触发，含连续两批没修好）答复直接更新分诊
                    elif rkey.startswith("ask:待您裁决:裁决:"):
                        ru_part = rkey.split("ask:待您裁决:", 1)[1]
                        ru_unit = ru_part.rsplit("#", 1)[0] if "#" in ru_part else ru_part
                        trig_key = ru_unit.split("裁决:", 1)[1] if ru_unit.startswith("裁决:") else ""
                        prob_pid = _problem_pid_from_ruling_trigger(folded, trig_key)
                        if prob_pid is not None:
                            problem_events.append(((cid, 0), "confirm_triage", (idx, prob_pid, choice, rec)))
                    # R5-R11: Lock confirmed design / TE hashes on approval
                    if rec.get("decision") == "同意":
                        m_dr = DESIGN_RECONFIRM_ASK_KEY_RE.match(rkey)
                        if m_dr:
                            node_n, dkey = m_dr.group(1), m_dr.group(2)
                            target_d = folded.by_key.get(dkey) or folded.design
                            if target_d is not None:
                                if node_n == "需求设计":
                                    folded.confirmed_design_hash = _design_hash_of(target_d)
                                else:
                                    folded.confirmed_te_hash = _te_hash_of(target_d)
                                folded.design_baseline_established = True
                                folded.design_confirmed_at_idx = idx
                        elif rkey.startswith("ask:需求设计:2#") and folded.design is not None:
                            folded.confirmed_design_hash = _design_hash_of(folded.design)
                            folded.design_baseline_established = True
                            folded.design_confirmed_at_idx = idx
                        elif rkey.startswith("ask:测试期望:2#") and folded.design is not None:
                            folded.confirmed_te_hash = _te_hash_of(folded.design)
                            folded.design_baseline_established = True
                            folded.design_confirmed_at_idx = idx
                        else:
                            m_ent = ENTRY_ASK_RE.match(rkey)
                            if m_ent and "2" not in plan_sids_now and first_deliv_now is not None:
                                if m_ent.group(1) in _entry_stage_group(first_deliv_now, eff_plan_now):
                                    if not folded.design_baseline_established and folded.design is not None:
                                        folded.confirmed_design_hash = _design_hash_of(folded.design)
                                        folded.confirmed_te_hash = _te_hash_of(folded.design)
                                        folded.design_baseline_established = True
                                        folded.design_confirmed_at_idx = idx

            if rec.get("by") == "偏好" and key.startswith("confirm:自动:"):
                m_mac = MERGE_AUTO_CONFIRM_KEY_RE.match(key)
                m_dra = DESIGN_RECONFIRM_AUTO_KEY_RE.match(key)
                if m_mac:
                    ua_str, ptok, h8 = m_mac.group(1), m_mac.group(2), m_mac.group(3)
                    u_part, a_part = ua_str.rsplit("#", 1)
                    if a_part.isdigit():
                        _ensure_attempt(u_part, int(a_part), idx).merge_auto_confirms[(ptok, h8)] = rec
                elif m_dra:
                    node_n, dkey = m_dra.group(1), m_dra.group(2)
                    target_d = folded.by_key.get(dkey) or folded.design
                    if target_d is not None and rec.get("decision") == "同意":
                        if node_n == "需求设计":
                            folded.confirmed_design_hash = _design_hash_of(target_d)
                        else:
                            folded.confirmed_te_hash = _te_hash_of(target_d)
                        folded.design_baseline_established = True
                        folded.design_confirmed_at_idx = idx
                else:
                    rest = key.split("confirm:自动:", 1)[1]
                    if ":" in rest:
                        node_name, target_part = rest.split(":", 1)
                        if target_part.startswith("ask:入口:"):
                            if node_name == "确认开工" and "2" not in plan_sids_now and rec.get("decision") == "同意":
                                if not folded.design_baseline_established and folded.design is not None:
                                    folded.confirmed_design_hash = _design_hash_of(folded.design)
                                    folded.confirmed_te_hash = _te_hash_of(folded.design)
                                    folded.design_baseline_established = True
                                    folded.design_confirmed_at_idx = idx
                        elif "#" in target_part:
                            u_part, a_part = target_part.rsplit("#", 1)
                            if a_part.isdigit():
                                _ensure_attempt(u_part, int(a_part), idx).auto_confirms[node_name] = rec
                                if u_part == "2" and rec.get("decision") == "同意" and folded.design is not None:
                                    if node_name == "需求设计":
                                        folded.confirmed_design_hash = _design_hash_of(folded.design)
                                        folded.design_baseline_established = True
                                        folded.design_confirmed_at_idx = idx
                                    elif node_name == "测试期望":
                                        folded.confirmed_te_hash = _te_hash_of(folded.design)
                                        folded.design_baseline_established = True
                                        folded.design_confirmed_at_idx = idx

    # R5-H4: Ignore any bundled design/reviews/problems from late_delivery attempts
    if late_delivery_attempts:
        for u_id, att_n in late_delivery_attempts:
            ua = (folded.unit_attempts.get(u_id) or {}).get(att_n)
            if ua is not None:
                ua.reviews.clear()
                ua.review_limit_locked = False
                ua.review_limit_trigger_key = None
        problem_events = [
            ev
            for ev in problem_events
            if not (
                ev[1] == "problem"
                and ev[2][1].get("by") == "阶段"
                and (ev[2][1].get("stage") or "", ev[2][1].get("attempt")) in late_delivery_attempts
            )
        ]
        valid_designs = [
            drec
            for _, drec in design_records_seen
            if not (
                drec.get("by") == "阶段"
                and (drec.get("stage") or "", drec.get("attempt")) in late_delivery_attempts
            )
        ]
        folded.design = valid_designs[-1] if valid_designs else None

    # Pass 4a: I3 fold-time validation of ruling outcomes against "裁决能交什么"
    if as_of_max_cid is None:
        for rec in folded.records:
            if rec["kind"] != "ruling":
                continue
            ru_id = rec.get("stage") or ""
            if not ru_id.startswith("裁决:"):
                continue
            policy = ruling_policy_for_unit(folded, ru_id)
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

    # Pass 4b: Chronological replay of problem events + done fix batches (3.修-B<k>, R4-S2 & I7)
    for uid in sorted(folded.unit_attempts.keys()):
        if not is_fix_batch_unit(uid):
            continue
        att = folded.effective_latest_attempt(uid)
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
    stage4_cutoff = folded.redo_cutoff.get("4", -1)
    for ev_ord, ev_kind, payload in problem_events:
        if ev_kind == "problem":
            p_idx, rec = payload
            if stage4_cutoff >= 0 and p_idx <= stage4_cutoff:
                continue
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
            folded.problems[pid] = FoldedProblem(
                pid=pid,
                latest_record=rec,
                triage=rec["triage"],
                state=rec["state"],
                baseline=rec["baseline"],
                repro=repro,
                last_marked_todo_idx=marked_todo_idx,
                last_marked_todo_order=marked_todo_order,
                last_triage_change_idx=triage_change_idx,
                last_triage_change_order=triage_change_order,
                unfixed_streak=streak,
                unfixed_trigger_receipt=streak_rec,
            )
        elif ev_kind == "ruling_triage":
            r_idx, rec = payload
            if stage4_cutoff >= 0 and r_idx <= stage4_cutoff:
                continue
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
            c_idx, pid, choice, rec = payload
            if stage4_cutoff >= 0 and c_idx <= stage4_cutoff:
                continue
            if pid in folded.problems:
                fp = folded.problems[pid]
                if choice in {"改为修", "修"}:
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

    folded.merge_evidence_errors = collect_merge_evidence_errors(folded)
    return folded
