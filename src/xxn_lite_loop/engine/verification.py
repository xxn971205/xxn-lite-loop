"""Derive verification requirements from the ordered ledger, independently of redo cutoffs."""
from __future__ import annotations

from typing import Any, NamedTuple

from ..design_validate import ValidationError, compute_design_hashes, validate_design_doc
from ..schema import expected_done_when_ids, is_delivery_substage
from ..verification_scope import impact_ids, scope_error
from .policies import Landing, _latest_unit_ask_answer, baseline, baselines, verification_history
from .state import FoldedIssue, UnitAttempt, _design_hash_of, _te_hash_of

Record = dict[str, Any]


def reported(folded: FoldedIssue, att: UnitAttempt) -> bool:
    r = att.receipt
    if not r or not att.brief or att.late_delivery or r.get("late") or r.get("result") not in ("通过", "有问题"):
        return False
    if r.get("status") == "完成":
        return True
    ask = folded.asks.get(f"ask:回执提问:4#{att.attempt}")
    return bool(r.get("status") == "待确认" and r.get("after_confirm") == "完成"
                and _latest_unit_ask_answer(folded, ask, "4", att.attempt))


def _impact(event: Landing, ids: list[str]) -> tuple[set[str], str]:
    att = event.attempt
    criteria = (att.brief or {}).get("done_when", [])
    proofs = [c["evidence"] for c in (att.receipt or {}).get("checks", []) if c["id"] == "impact" and c["ok"]]
    if len(proofs) == 1 and any(isinstance(c, dict) and c.get("id") == "impact" and c.get("impact_ids") == ids
                                for c in criteria):
        try:
            return impact_ids(proofs[0], ids), proofs[0]
        except ValidationError:
            pass
    return set(ids), "缺少有效影响声明"


class Run(NamedTuple):
    source: str
    baseline: str
    covered: int


def _runs(folded: FoldedIssue, ids: list[str], events: list[Landing], impacts: list[tuple[set[str], str]]):
    runs: dict[str, Run] = {}
    checked = set()
    reasons = {}
    design = folded.design or {}
    for att in sorted(folded.unit_attempts.get("4", {}).values(), key=lambda a: a.first_idx):
        if not reported(folded, att):
            continue
        brief, receipt = att.brief, att.receipt
        if not design or (att.brief_design_hash, att.brief_te_hash) != (_design_hash_of(design), _te_hash_of(design)):
            runs.clear()
            reasons = dict.fromkeys(ids, "设计或测试期望变更")
            continue
        cutoff = folded.record_order(brief["key"])
        covered = sum(e.order < cutoff for e in events)
        tip = baseline(events[:covered])
        frozen = {c["id"]: c for c in brief.get("done_when", []) if isinstance(c, dict) and "verify_from" in c}
        rows = receipt.get("checks", [])
        checks = {c["id"]: c for c in rows}
        failed = {c["id"] for c in rows if not c["ok"]}
        unbounded = receipt["result"] == "有问题" and not failed.intersection(ids)
        valid = len(checks) == len(rows) and not scope_error(brief, receipt)
        for te in ids:
            item = frozen.get(te, {})
            check = checks.get(te, {})
            proof = check.get("evidence", "")
            reason = "缺少可核实实测"
            if not valid or "verify_from" not in item or item.get("verify_at", "") != tip:
                reason = "缺少有效清单或基线不符"
            elif unbounded:
                reason = "原问题影响范围不明"
            elif te in failed:
                reason = "上次失败或未测"
            elif check.get("ok"):
                fields = [field.strip() for field in proof.split("|", 3)]
                if fields[0] in ("实跑", "扩验"):
                    tested_at = fields[1] if fields[0] == "实跑" else fields[2]
                    runs[te] = Run(receipt["key"], tested_at, covered)
                    reasons.pop(te, None)
                    continue
                original = runs.get(te)
                if (original and item["verify_from"] == original.source
                        and not any(te in affected for affected, _ in impacts[original.covered:covered])):
                    continue
                reason = "复用来源失效"
            runs.pop(te, None)
            reasons[te] = reason
        if valid and brief.get("verification"):
            for cid, c in frozen.items():
                if (isinstance(c.get("change"), dict) and "unit" in c["change"]
                        and checks.get(cid, {}).get("ok") and c.get("verify_at") == tip):
                    checked.add(c["change"]["unit"])
    return runs, reasons, checked


class Scope(NamedTuple):
    items: list[Record]
    change_checks: list[Record]
    merges: list[Record]
    baselines: dict[str, str]
    gaps: list[str]


def verification_scope(folded: FoldedIssue, stage: Record, ids: list[str]) -> Scope:
    events, gaps = verification_history(folded)
    if not ids:
        gaps.append("缺少设计或测试期望，请补齐设计")
    impacts = [_impact(e, ids) for e in events]
    runs, reasons, checked = _runs(folded, ids, events, impacts)
    tip = baseline(events)
    items = []
    for te in ids:
        run = runs.get(te)
        start = run.covered if run else 0
        related = [dict(e.reference(), impact=proof, affected=te in affected)
                   for e, (affected, proof) in zip(events[start:], impacts[start:])]
        affected_by = [m["unit"] for m in related if m["affected"]]
        if gaps:
            reason = gaps[0]
        elif stage.get("full_retest"):
            reason = "计划要求全量"
        elif not run:
            reason = reasons.get(te, "首次验收，尚无实测")
        elif affected_by:
            reason = "受合入影响：" + "、".join(affected_by)
        else:
            reason = "原实测可追溯，后续合入未影响此项"
        reuse = bool(run and not affected_by and not gaps and not stage.get("full_retest"))
        items.append(dict(id=te, decision="未知" if gaps else "可复用" if reuse else "必验", reason=reason,
                          merges=related, source=run.source if run else "", source_baseline=run.baseline if run else "",
                          baseline=tip, missing=not run))
    changes = []
    occupied = set(expected_done_when_ids(stage))
    n = 1
    for event, (affected, proof) in zip(events, impacts):
        if affected or event.unit in checked:
            continue
        while f"CHANGE-{n}" in occupied:
            n += 1
        changes.append(dict(id=f"CHANGE-{n}", change=event.reference(), impact=proof, baseline=tip))
        n += 1
    return Scope(items, changes, [e.reference() for e in events], baselines(events), gaps)


def verification_checks(folded: FoldedIssue, stage: Record, ids: list[str]) -> list[Any]:
    checks = list(stage.get("done_when") or [])
    if not ids:
        return checks
    scope = verification_scope(folded, stage, ids)
    by_id = {c.get("id"): i for i, c in enumerate(checks) if isinstance(c, dict)}
    for row in scope.items:
        te = row["id"]
        check = dict(id=te, verify_from=row["source"] if row["decision"] == "可复用" else "", reason=row["reason"])
        if scope.gaps or row["baseline"]:
            check["verify_at"] = None if scope.gaps else row["baseline"]
        if te in by_id:
            checks[by_id[te]] = {**checks[by_id[te]], **check}
        else:
            checks.append(check)
    for change in scope.change_checks:
        checks.append(dict(id=change["id"], change=change["change"], impact=change["impact"],
                           verify_at=change["baseline"], verify_from=""))
    return checks


def freeze_verification(folded: FoldedIssue, uid: str) -> Record | None:
    if uid != "4" and not (is_delivery_substage(uid) and folded.unit_attempts.get("4")):
        return None
    design = folded.design
    body = folded.issue.get("body") or ""
    ids = validate_design_doc(body).te_ids
    if not design or design.get("missing") or not ids or (design.get("te_hash") and compute_design_hashes(body)[1:] != (
            _design_hash_of(design), _te_hash_of(design))):
        raise ValidationError("请核实设计、测试期望与台账摘要后再签发简报")
    mode = "verification" if uid == "4" else "impact" if any(
        st["id"] == "4" for st in folded.plan["stages"]) else "delivery"
    result = dict(mode=mode, design_hash=_design_hash_of(design), te_hash=_te_hash_of(design), ids=ids)
    if uid == "4":
        events, gaps = verification_history(folded)
        if gaps:
            raise ValidationError(gaps[0])
        result["merges"] = [e.reference() for e in events]
    return result


def delivery_checks(stage: Record, ids: list[str], standalone: bool) -> list[Any]:
    dw = list(stage["done_when"])
    by_id = {cid: i for i, cid in enumerate(expected_done_when_ids(stage))}
    fields = [{"id": "impact", "impact_ids": ids}]
    if standalone:
        fields.extend({"id": te, "verify_from": ""} for te in ids)
    for check in fields:
        if check["id"] in by_id:
            i = by_id[check["id"]]
            dw[i] = {**dw[i], **check}
        else:
            dw.append(check)
    return dw


def frozen_error(prefix: FoldedIssue, brief: Record) -> str | None:
    """Replay issuance from its own ledger prefix, never today's plan or later merges."""
    frozen = brief["verification"]
    uid = brief["stage"]
    stages = {s["id"]: s for s in (prefix.plan or {}).get("stages", [])}
    design = prefix.design
    if not design or uid not in stages or (uid != "4" and not is_delivery_substage(uid)):
        return "复验简报缺少有效设计或计划"
    mode = "verification" if uid == "4" else "impact" if "4" in stages else "delivery"
    ids = frozen.get("ids")
    if (not ids or frozen.get("mode") != mode or frozen.get("design_hash") != _design_hash_of(design)
            or frozen.get("te_hash") != _te_hash_of(design)):
        return "复验简报设计或 TE 摘要不符"
    body = prefix.issue.get("body") or ""
    if compute_design_hashes(body)[2] == frozen["te_hash"] and validate_design_doc(body).te_ids != ids:
        return "复验简报的 TE 编号与设计不符"
    if uid == "4":
        events, gaps = verification_history(prefix)
        if gaps:
            return None
        refs = [e.reference() for e in events]
        if frozen.get("merges") != refs:
            if any(m["receipt"] in prefix.by_key
                   for m in frozen.get("merges", []) if m["unit"] not in prefix.merged_prs):
                return None
            return "复验简报覆盖的合入与当时基线不符"
        expected = verification_checks(prefix, stages[uid], ids)
    else:
        expected = delivery_checks(stages[uid], ids, mode == "delivery")
    if brief.get("done_when") != expected:
        return "复验清单、基线或实测引用与签发时台账不符"
    return None
