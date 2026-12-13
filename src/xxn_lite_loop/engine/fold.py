"""Chronological event folding (Pass 1/2/2b) from Git issue comments into FoldedIssue."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from ..schema import (
    CLAIM_KEY_RE,
    CorruptedRecord,
    DESIGN_RECONFIRM_ASK_KEY_RE,
    DESIGN_RECONFIRM_AUTO_KEY_RE,
    DOWNGRADE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    MERGE_AUTO_CONFIRM_KEY_RE,
    check_record_role_authorization,
    evaluate_void_chain,
    parse_comment_record,
    validate_record_core_schema,
)

from .fold_passes import (
    _filter_orphan_unit_records,
    _prevalidate_pass2_record,
    _replay_pass4b_problems,
    _validate_pass4a_rulings,
)
from .lifecycle import (
    _is_retro_ended,
    _non_current_running_stop_reason,
    _unresolved_reconcile_bell,
)
from .state import (
    BRIEF_KEY_RE,
    ENTRY_ASK_RE,
    FoldedIssue,
    MAINLINE_ASK_RE,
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
    _review_limit_trigger_key,
    evaluate_reviews_against_limit,
    review_limit_exceeded,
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


def _parse_local_claim_key(raw_key: Any, issue_ref: str) -> tuple[str, int, int] | None:
    if not isinstance(raw_key, str) or not raw_key.strip():
        return None
    text = raw_key.strip()
    prefix = f"{issue_ref}:"
    local = text[len(prefix) :] if text.startswith(prefix) else text
    m = CLAIM_KEY_RE.fullmatch(local)
    if not m:
        return None
    return m.group(1), int(m.group(2)), int(m.group(3))


def _claim_target_repo_from_context(
    issue: dict[str, Any],
    ref: str,
    brief: dict[str, Any],
    unit_id: str,
    plan_at_brief: dict[str, Any] | None,
    latest_plan: dict[str, Any] | None,
) -> str:
    """Resolve expected target repo matching `resolve_unit_target_repo` and `indep_checker._claim_target_repo`."""
    default = str(issue.get("repo") or ref.rsplit("#", 1)[0])
    b_repo = brief.get("repo")
    if isinstance(b_repo, str) and b_repo.strip():
        return b_repo.strip()
    workdir = brief.get("workdir")
    if isinstance(workdir, dict) and len(workdir) == 1:
        only_repo = next(iter(workdir))
        if isinstance(only_repo, str) and only_repo.strip():
            return only_repo.strip()
    for plan in (plan_at_brief, latest_plan):
        if not isinstance(plan, dict):
            continue
        for stage in plan.get("stages") or ():
            if isinstance(stage, dict) and str(stage.get("id") or "") == unit_id:
                s_repo = stage.get("repo")
                return s_repo.strip() if isinstance(s_repo, str) and s_repo.strip() else default
    return default


def _claim_participating_repos_from_context(
    issue: dict[str, Any],
    ref: str,
    brief: dict[str, Any],
    plan_at_brief: dict[str, Any] | None,
    intake: dict[str, Any] | None,
) -> set[str]:
    repos: set[str] = {str(issue.get("repo") or ref.rsplit("#", 1)[0])}
    eff_plan = plan_at_brief if isinstance(plan_at_brief, dict) else {}
    for container in (
        brief.get("repos"),
        brief.get("workdir"),
        eff_plan.get("repos"),
        intake.get("repos") if isinstance(intake, dict) else None,
        issue.get("repos"),
    ):
        if isinstance(container, (list, dict)):
            repos.update(name.strip() for name in container if isinstance(name, str) and name.strip())
    for stage in eff_plan.get("stages") or ():
        if isinstance(stage, dict) and isinstance(stage.get("repo"), str) and stage["repo"].strip():
            repos.add(stage["repo"].strip())
    return repos


def _normalize_ref_simple(value: str) -> str:
    text = value.strip().lower()
    if "#" in text:
        repo, _, num = text.rpartition("#")
        if repo and num.isdecimal():
            return f"{repo}#{int(num)}"
    return text


def _logged_claim_seqs_for_issue(
    issue_ref: str,
    write_log_entries: Collection[dict[str, Any]] | None,
) -> list[tuple[int, str, int, int]]:
    if not write_log_entries:
        return []
    norm_ref = _normalize_ref_simple(issue_ref)
    out: list[tuple[int, str, int, int]] = []
    for entry in write_log_entries:
        if not isinstance(entry, dict):
            continue
        raw_iss = entry.get("issue")
        if not isinstance(raw_iss, str) or _normalize_ref_simple(raw_iss) != norm_ref:
            continue
        cid = entry.get("comment_id")
        if type(cid) is not int:
            continue
        parsed_k = _parse_local_claim_key(entry.get("key"), issue_ref)
        if parsed_k is not None:
            out.append((cid, parsed_k[0], parsed_k[1], parsed_k[2]))
    return out


def fold_issue(
    issue: dict[str, Any],
    owner: str,
    *,
    exclude_comment_ids: Collection[int] | None = None,
    write_log_entries: Collection[dict[str, Any]] | None = None,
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
    claim_high_water: dict[tuple[str, int], int] = {}
    latest_root_claim_all: dict[tuple[str, int], tuple[int, int, str, dict[str, Any]]] = {}
    accepted_claim_cids: set[int] = set()
    attempts_with_any_claim: set[tuple[str, int]] = set()
    logged_claim_seqs = _logged_claim_seqs_for_issue(ref, write_log_entries)
    prior_void_pairs: list[tuple[int, int]] = []

    for comment in issue.get("comments", []):
        if exclude_ids and comment.get("id") in exclude_ids:
            continue
        if comment.get("author") != owner:
            continue
        c_id = comment.get("id")
        c_id_int = c_id if isinstance(c_id, int) and not isinstance(c_id, bool) else -1
        parsed_raw = parse_comment_record(comment)
        if isinstance(parsed_raw, dict) and parsed_raw.get("kind") == "claim":
            ck = _parse_local_claim_key(parsed_raw.get("key"), ref)
            if ck is not None:
                c_u, c_a, c_seq = ck
                attempts_with_any_claim.add((c_u, c_a))
                prev_hw = claim_high_water.get((c_u, c_a), 0)
                if c_seq > prev_hw:
                    claim_high_water[(c_u, c_a)] = c_seq
                if parsed_raw.get("parent_claim") is None:
                    prev_root = latest_root_claim_all.get((c_u, c_a))
                    if prev_root is None or c_seq >= prev_root[0]:
                        latest_root_claim_all[(c_u, c_a)] = (c_seq, c_id_int, str(parsed_raw["key"]), parsed_raw)

        if c_id in folded.voided_comment_ids:
            # Track corrupted records voided later so historical pre_state replay before void_cid sees A1
            if isinstance(c_id, int) and c_id in voided_at_cid:
                v_parsed = parsed_raw
                if isinstance(v_parsed, CorruptedRecord):
                    voided_corrupted.append((c_id, voided_at_cid[c_id], v_parsed))
                elif isinstance(v_parsed, dict) and v_parsed.get("kind") != "ledger":
                    v_schema_err = validate_record_core_schema(v_parsed)
                    if v_schema_err:
                        voided_corrupted.append(
                            (
                                c_id,
                                voided_at_cid[c_id],
                                CorruptedRecord(
                                    comment_id=c_id,
                                    url=comment.get("url", ""),
                                    error=f"记录结构校验失败：{v_schema_err}",
                                ),
                            )
                        )
                    else:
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
            if isinstance(parsed_raw, dict) and parsed_raw.get("kind") == "void" and parsed_raw.get("by") == "搭档":
                v_tgt = parsed_raw.get("comment")
                if isinstance(v_tgt, int) and not isinstance(v_tgt, bool) and c_id_int > 0:
                    prior_void_pairs.append((c_id_int, v_tgt))
            continue

        parsed = parsed_raw
        if parsed is None:
            continue
        if isinstance(parsed, CorruptedRecord):
            folded.corrupted.append(parsed)
            continue
        if parsed["kind"] == "ledger":
            folded.ledger_comment_id = comment["id"]
            continue

        if parsed["kind"] == "void" and parsed.get("by") == "搭档":
            v_tgt = parsed.get("comment")
            if isinstance(v_tgt, int) and not isinstance(v_tgt, bool) and c_id_int > 0:
                prior_void_pairs.append((c_id_int, v_tgt))

        if parsed["kind"] == "claim":
            corrupt_rec = _prevalidate_pass2_record(
                parsed, comment, folded, stopped_briefs_seen, delivered_briefs_seen
            )
            if corrupt_rec is not None:
                folded.corrupted.append(corrupt_rec)
                continue
            ck = _parse_local_claim_key(parsed.get("key"), ref)
            assert ck is not None
            c_u, c_a, c_seq = ck
            bkey = f"brief:{c_u}#{c_a}"
            brief_rec = folded.by_key.get(bkey)
            prior_claim_err: str | None = None
            if brief_rec is None or brief_rec.get("kind") != "brief":
                prior_claim_err = f"认领 {parsed['key']} 找不到对应有效简报 {bkey}"
            else:
                # High-water check against all earlier platform claims (incl. voided) & earlier logged claims
                prior_hw = 0
                for prev_c in issue.get("comments", []):
                    prev_cid = prev_c.get("id")
                    if prev_c is comment or (isinstance(prev_cid, int) and c_id_int > 0 and prev_cid >= c_id_int):
                        break
                    if exclude_ids and prev_cid in exclude_ids:
                        continue
                    if prev_c.get("author") != owner:
                        continue
                    prev_p = parse_comment_record(prev_c)
                    if isinstance(prev_p, dict) and prev_p.get("kind") == "claim":
                        prev_ck = _parse_local_claim_key(prev_p.get("key"), ref)
                        if prev_ck is not None and prev_ck[:2] == (c_u, c_a):
                            prior_hw = max(prior_hw, prev_ck[2])
                logged_prior_hw = max(
                    (
                        l_seq
                        for l_cid, l_u, l_a, l_seq in logged_claim_seqs
                        if (l_u, l_a) == (c_u, c_a) and (c_id_int <= 0 or l_cid < c_id_int)
                    ),
                    default=0,
                )
                if c_seq <= max(prior_hw, logged_prior_hw):
                    prior_claim_err = (
                        f"认领 {parsed['key']} 的 seq={c_seq} 未严格高于历史高水位 {max(prior_hw, logged_prior_hw)}"
                    )
                else:
                    parent_claim = parsed.get("parent_claim")
                    if parent_claim is not None:
                        prior_voided_now, _ = evaluate_void_chain(prior_void_pairs)
                        # Find latest root claim strictly before this comment
                        prior_root_seq = 0
                        prior_root_cid = -1
                        prior_root_rec: dict[str, Any] | None = None
                        for prev_c in issue.get("comments", []):
                            prev_cid = prev_c.get("id")
                            if prev_c is comment or (isinstance(prev_cid, int) and c_id_int > 0 and prev_cid >= c_id_int):
                                break
                            if exclude_ids and prev_cid in exclude_ids:
                                continue
                            if prev_c.get("author") != owner:
                                continue
                            prev_p = parse_comment_record(prev_c)
                            if (
                                isinstance(prev_p, dict)
                                and prev_p.get("kind") == "claim"
                                and prev_p.get("parent_claim") is None
                            ):
                                prev_ck = _parse_local_claim_key(prev_p.get("key"), ref)
                                if prev_ck is not None and prev_ck[:2] == (c_u, c_a) and prev_ck[2] >= prior_root_seq:
                                    prior_root_seq = prev_ck[2]
                                    prior_root_cid = prev_cid if isinstance(prev_cid, int) else -1
                                    prior_root_rec = prev_p
                        prefix = f"{ref}:"
                        local_parent = (
                            parent_claim[len(prefix) :]
                            if isinstance(parent_claim, str) and parent_claim.startswith(prefix)
                            else parent_claim
                        )
                        if (
                            prior_root_rec is None
                            or prior_root_cid not in accepted_claim_cids
                            or prior_root_cid in prior_voided_now
                            or local_parent != prior_root_rec.get("key")
                        ):
                            prior_claim_err = f"加入认领 {parsed['key']} 的 parent_claim={parent_claim!r} 不是当前有效根认领"
                        elif parsed.get("repo") == prior_root_rec.get("repo"):
                            prior_claim_err = (
                                f"加入认领 {parsed['key']} 的 repo={parsed.get('repo')!r} 不能与根认领仓重复"
                            )
            if prior_claim_err is not None:
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=c_id_int,
                        url=comment.get("url", ""),
                        error=f"认领校验失败（I5）：{prior_claim_err}",
                    )
                )
                continue
            key = parsed["key"]
            if key in folded.by_key:
                folded.corrupted.append(
                    CorruptedRecord(
                        comment_id=c_id_int,
                        url=comment.get("url", ""),
                        error=f"重复的认领记录键 {key!r}",
                    )
                )
                continue
            accepted_claim_cids.add(c_id_int)
            idx = len(folded.records)
            folded.by_key[key] = parsed
            folded.record_index[key] = idx
            folded.comment_url_by_key[key] = comment.get("url", "")
            folded.comment_id_by_key[key] = c_id_int
            folded.comment_body_by_key[key] = _extract_comment_human_body(comment.get("body", ""))
            folded.records.append(parsed)
            continue

        corrupt_rec = _prevalidate_pass2_record(
            parsed, comment, folded, stopped_briefs_seen, delivered_briefs_seen
        )
        if corrupt_rec is not None:
            folded.corrupted.append(corrupt_rec)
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

    clean_records = _filter_orphan_unit_records(folded)
    latest_root_keys = {ua_key: info[2] for ua_key, info in latest_root_claim_all.items()}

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
        claim_high_water=claim_high_water,
        claim_latest_root_key=latest_root_keys,
        attempts_with_any_claim=attempts_with_any_claim,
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
    claim_high_water: dict[tuple[str, int], int] | None = None,
    claim_latest_root_key: dict[tuple[str, int], str] | None = None,
    attempts_with_any_claim: set[tuple[str, int]] | None = None,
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
    folded.claim_high_water = dict(claim_high_water or {})
    folded.claim_latest_root_key = dict(claim_latest_root_key or {})
    folded.attempts_with_any_claim = set(attempts_with_any_claim or ())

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

    def _register_ruling_unit(u_id: str) -> None:
        if not u_id.startswith("裁决:"):
            return
        trigger = u_id.split("裁决:", 1)[1]
        if trigger.startswith("认不出:"):
            if u_id not in folded.unrecognized_ruling_units:
                folded.unrecognized_ruling_units.append(u_id)
            return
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

    def _lock_confirmed_design(node_name: str, target_design: dict[str, Any], at_idx: int) -> None:
        if node_name in {"需求设计", "both"}:
            folded.confirmed_design_hash = _design_hash_of(target_design)
        if node_name in {"测试期望", "both"}:
            folded.confirmed_te_hash = _te_hash_of(target_design)
        folded.design_baseline_established = True
        folded.design_confirmed_at_idx = at_idx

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

    def _effective_plan_up_to(at_idx: int) -> dict[str, Any] | None:
        """Return the latest *effective* plan with `eff_idx <= at_idx` (never falling back to future `folded.plan`
        and never including `ineffective_plans`)."""
        chosen: dict[str, Any] | None = None
        for eff_idx, pl in folded.plans:
            if eff_idx <= at_idx:
                chosen = pl
        return chosen

    invalid_claim_keys: set[str] = set()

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
                ua.brief = rec if isinstance(rec.get("session"), str) else {**rec, "session": ""}
                if folded.design is not None:
                    ua.brief_design_hash = _design_hash_of(folded.design)
                    ua.brief_te_hash = _te_hash_of(folded.design)
                _register_ruling_unit(u_id)
        elif kind == "claim":
            ck = _parse_local_claim_key(key, ref)
            u_id = stage or (ck[0] if ck else "")
            att_n = attempt if attempt is not None else (ck[1] if ck else 1)
            if u_id:
                bkey = f"brief:{u_id}#{att_n}"
                brief_idx = folded.record_index.get(bkey, -1)
                brief_rec = folded.by_key.get(bkey)
                claim_repo_err: str | None = None
                if brief_rec is not None and brief_rec.get("kind") == "brief":
                    plan_at_brief = _effective_plan_up_to(brief_idx) if brief_idx >= 0 else None
                    plan_at_claim = _effective_plan_up_to(idx)
                    parent_claim = rec.get("parent_claim")
                    if parent_claim is None:
                        expected_repo = _claim_target_repo_from_context(
                            eff_issue, ref, brief_rec, u_id, plan_at_brief, plan_at_claim
                        )
                        if rec.get("repo") != expected_repo:
                            claim_repo_err = (
                                f"根认领 {key} 的 repo={rec.get('repo')!r} 与目标仓 {expected_repo!r} 不符"
                            )
                    else:
                        prefix = f"{ref}:"
                        local_parent = (
                            parent_claim[len(prefix) :]
                            if isinstance(parent_claim, str) and parent_claim.startswith(prefix)
                            else parent_claim
                        )
                        if not isinstance(local_parent, str) or local_parent in invalid_claim_keys:
                            claim_repo_err = f"加入认领 {key} 的 parent_claim={parent_claim!r} 不是当前有效根认领"
                        else:
                            part_repos = _claim_participating_repos_from_context(
                                eff_issue, ref, brief_rec, plan_at_brief or plan_at_claim, folded.intake
                            )
                            if rec.get("repo") not in part_repos:
                                claim_repo_err = (
                                    f"加入认领 {key} 的 repo={rec.get('repo')!r} 不在参与仓集合 {sorted(part_repos)} 中"
                                )
                if claim_repo_err is not None:
                    invalid_claim_keys.add(key)
                    folded.corrupted.append(
                        CorruptedRecord(
                            comment_id=cid,
                            url=folded.comment_url_by_key.get(key, ""),
                            error=f"认领校验失败（I5）：{claim_repo_err}",
                        )
                    )
                    continue
                ua = _ensure_attempt(u_id, att_n, idx)
                ua.claims.append(rec)
                ua.had_any_claim = True
                if ck is not None and ck[2] > ua.claim_high_water_seq:
                    ua.claim_high_water_seq = ck[2]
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
                _register_ruling_unit(u_id)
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
                and not MAINLINE_ASK_RE.match(key)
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
                                _lock_confirmed_design(node_n, target_d, idx)
                        elif rkey.startswith("ask:需求设计:2#") and folded.design is not None:
                            _lock_confirmed_design("需求设计", folded.design, idx)
                        elif rkey.startswith("ask:测试期望:2#") and folded.design is not None:
                            _lock_confirmed_design("测试期望", folded.design, idx)
                        else:
                            m_ent = ENTRY_ASK_RE.match(rkey)
                            if m_ent and "2" not in plan_sids_now and first_deliv_now is not None:
                                if m_ent.group(1) in _entry_stage_group(first_deliv_now, eff_plan_now):
                                    if not folded.design_baseline_established and folded.design is not None:
                                        _lock_confirmed_design("both", folded.design, idx)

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
                        _lock_confirmed_design(node_n, target_d, idx)
                else:
                    rest = key.split("confirm:自动:", 1)[1]
                    if ":" in rest:
                        node_name, target_part = rest.split(":", 1)
                        if target_part.startswith("ask:入口:"):
                            if node_name == "确认开工" and "2" not in plan_sids_now and rec.get("decision") == "同意":
                                if not folded.design_baseline_established and folded.design is not None:
                                    _lock_confirmed_design("both", folded.design, idx)
                        elif "#" in target_part:
                            u_part, a_part = target_part.rsplit("#", 1)
                            if a_part.isdigit():
                                _ensure_attempt(u_part, int(a_part), idx).auto_confirms[node_name] = rec
                                if u_part == "2" and rec.get("decision") == "同意" and folded.design is not None:
                                    if node_name in {"需求设计", "测试期望"}:
                                        _lock_confirmed_design(node_name, folded.design, idx)

    if invalid_claim_keys:
        clean_after_claims = [r for r in records if r["key"] not in invalid_claim_keys]
        if len(clean_after_claims) < len(records):
            return _fold_clean_records(
                issue=issue,
                owner=owner,
                records=clean_after_claims,
                comment_url_by_key=comment_url_by_key,
                comment_id_by_key=comment_id_by_key,
                comment_body_by_key=comment_body_by_key,
                voided_comment_ids=voided_comment_ids,
                ledger_comment_id=ledger_comment_id,
                corrupted=list(folded.corrupted),
                voided_corrupted=voided_corrupted,
                precomputed_late=precomputed_late,
                as_of_max_cid=as_of_max_cid,
                claim_high_water=claim_high_water,
                claim_latest_root_key=claim_latest_root_key,
                attempts_with_any_claim=attempts_with_any_claim,
            )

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
        _refresh_latest_valid_design()

    if as_of_max_cid is None:
        _validate_pass4a_rulings(folded)
    _replay_pass4b_problems(folded, problem_events)

    # Compute active claims per UnitAttempt (D1.1: highest-seq root claim is sole authority; voiding it never revives older roots)
    for (u_id, att_n), hw_seq in folded.claim_high_water.items():
        ua_obj = (folded.unit_attempts.get(u_id) or {}).get(att_n)
        if ua_obj is not None:
            ua_obj.claim_high_water_seq = max(ua_obj.claim_high_water_seq, hw_seq)
    for u_id, att_n in folded.attempts_with_any_claim:
        ua_obj = (folded.unit_attempts.get(u_id) or {}).get(att_n)
        if ua_obj is not None:
            ua_obj.had_any_claim = True
    for u_id, by_att in folded.unit_attempts.items():
        for att_n, ua_obj in by_att.items():
            latest_root_key = folded.claim_latest_root_key.get((u_id, att_n))
            if latest_root_key is None:
                roots = [r for r in ua_obj.claims if r.get("parent_claim") is None]
                if roots:
                    latest_root_rec = max(roots, key=lambda r: int(r.get("seq", 0)))
                    latest_root_key = str(latest_root_rec["key"])
            if latest_root_key is not None and latest_root_key in folded.by_key:
                root_rec = folded.by_key[latest_root_key]
                if root_rec.get("kind") == "claim" and root_rec.get("parent_claim") is None:
                    ua_obj.active_root_claim = root_rec
                    ua_obj.active_claims = {latest_root_key: root_rec}
                    prefix = f"{ref}:"
                    for c_rec in ua_obj.claims:
                        p_val = c_rec.get("parent_claim")
                        if isinstance(p_val, str):
                            p_local = p_val[len(prefix) :] if p_val.startswith(prefix) else p_val
                            if p_local == latest_root_key:
                                ua_obj.active_claims[str(c_rec["key"])] = c_rec

    folded.merge_evidence_errors = collect_merge_evidence_errors(folded)
    return folded
