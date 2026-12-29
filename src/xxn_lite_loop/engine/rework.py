from __future__ import annotations

from dataclasses import dataclass

from ..paths import is_fix_batch_unit
from .policies import _handover_trigger
from .state import FoldedIssue, UnitAttempt, _latest_ruling_for_parent, _valid_patrols_for_attempt, is_merge_unit


@dataclass(frozen=True)
class ReworkEvidence:
    assessment: str
    counterexample: str = ""
    verification: str = ""
    first_error: str = ""


@dataclass(frozen=True)
class _Failures:
    pids: set[str]
    anchors: set[str]
    checks: set[str]


def _failures(att: UnitAttempt | None) -> _Failures:
    if not att or att.late_delivery:
        return _Failures(set(), set(), set())
    receipt = att.receipt or {}
    return _Failures(
        {pid for pid, result in (receipt.get("fixes") or {}).items() if result == "没修好"},
        {item["anchor"] for review in att.reviews for item in review.get("blocking_items") or []},
        {check["id"] for check in receipt.get("checks") or [] if not check["ok"]},
    )


def _assess_failure(att: UnitAttempt, prior: UnitAttempt | None, instructions: str) -> str:
    failed, old = _failures(att), _failures(prior)
    seen = set(old.anchors)
    repeated = bool(failed.pids & old.pids)
    for review in att.reviews:
        items = review.get("blocking_items") or []
        if any(i["anchor"] in seen or i["scope_origin"] in {"r1_unfixed", "r1_fix_regression"} for i in items):
            repeated = True
        seen.update(i["anchor"] for i in items)
    receipt = att.receipt or {}
    fixed = {pid for pid, result in (receipt.get("fixes") or {}).items() if result == "修好"}
    passed = {c["id"] for c in receipt.get("checks") or [] if c["ok"]}
    common = "疑似同一未验证前提回归，优先核验共同前提"
    if repeated or "共同前提" in instructions:
        return common
    if failed.pids - old.pids and fixed & old.pids:
        return "独立新故障"
    if failed.checks & old.checks:
        return common
    resolved = bool(passed & old.checks or fixed & old.pids or (old.anchors and any(r["pass"] for r in att.reviews)))
    if resolved and (failed.anchors - old.anchors or failed.pids - old.pids or failed.checks - old.checks):
        return "独立新故障"
    return "证据不足待复现，缺少可核对的跨轮归因证据"


def derive_rework_evidence(folded: FoldedIssue, unit: str, attempt: int) -> ReworkEvidence | None:
    if attempt < 2 or not is_merge_unit(unit):
        return None
    attempts = folded.unit_attempts.get(unit, {})
    att = attempts.get(attempt - 1)
    if not att or not att.brief:
        return ReworkEvidence(f"证据缺口：缺少 brief:{unit}#{attempt - 1}，请先核对台账")
    brief = att.brief["key"]
    if att.first_idx <= folded.cutoff_for(unit):
        stage = "4" if is_fix_batch_unit(unit) else unit
        return ReworkEvidence(f"非失败重开：按 plan:v{folded.redo_plan_version[stage]} 重做（{brief}）")
    trigger = _handover_trigger(folded, unit, att)
    receipt = att.receipt or {}
    if trigger:
        key, reason, _ = trigger
        if (folded.record(key) or {}).get("kind") in {"design", "plan"} or (
            receipt.get("after_confirm") == "继续" and not att.late_delivery
        ):
            return ReworkEvidence(f"非失败重开：{reason}（{key}）")
    late = f"；{receipt['key']} 迟到，未采信" if att.late_delivery and receipt else ""
    if att.stopped:
        for patrol in reversed(_valid_patrols_for_attempt(unit, att)):
            if patrol["finding"] in {"失联", "上下文过长"}:
                return ReworkEvidence(
                    f"会话异常退出换新：{patrol['finding']}（{patrol['key']}，{att.stopped['key']}）"
                    f"；证据缺口：{brief} 无有效回执{late}"
                )
    if not receipt or att.late_delivery:
        return ReworkEvidence(f"证据不足待复现：{brief} 无有效回执{late}")

    prior = attempts.get(attempt - 2)
    if prior and (
        prior.first_idx <= folded.cutoff_for(unit)
        or (prior.brief_design_hash, prior.brief_te_hash) != (att.brief_design_hash, att.brief_te_hash)
    ):
        prior = None
    ruling = _latest_ruling_for_parent(folded, unit, att.attempt)
    instructions = ruling[2]["instructions"] if ruling else ""
    assessment = _assess_failure(att, prior, instructions)
    bodies = folded.comment_body_by_key
    source = receipt["key"]
    failures = []
    results = []
    examples = []
    for pid, result in (receipt.get("fixes") or {}).items():
        results.append(f"{pid}={result}")
        if result == "没修好":
            failures.append(pid)
            problem = folded.problem(pid)
            if problem and (problem.smoke_repro or problem.repro):
                examples.append(f"（{problem.latest_record['key']}）{pid}：{problem.smoke_repro or problem.repro}")
    for check in receipt.get("checks") or []:
        result = f"{check['id']} {'通过' if check['ok'] else '失败'}：{check['evidence']}"
        results.append(result)
        if not check["ok"]:
            failures.append(result)
    for review in reversed(att.reviews):
        key = review["key"]
        items = review.get("blocking_items") or []
        anchors = "、".join(f"{i['anchor']} {i['trigger_surface']} {i['scope_origin']}" for i in items)
        summary = f"（{key}）第 {review['round']} 轮，阻塞 {review['blocking']} 项 {anchors} {bodies.get(key, '')}"
        if review["blocking"]:
            examples.append(summary)
            if not items:
                assessment += "；证据缺口：旧评审未记录阻塞锚点"
        else:
            results.append(summary)
    body = bodies.get(source) or "未记录修法"
    if att.merge_failure:
        merge = att.merge_failure
        error = f"（{merge['key']}）{merge['reason']} {bodies.get(merge['key'], '')}"
    elif failures:
        error = f"（{source}）{'、'.join(failures)}"
    elif examples:
        error = examples[0]
    else:
        error = f"（{source}）未记录首错点，需复现"
    if ruling and "共同前提" in instructions:
        assessment += f"（{ruling[2]['key']}）"
    return ReworkEvidence(
        assessment,
        "；".join(examples) or f"（{source}）未单列反例，核对回执：{body}",
        f"（{source}）{body[:130]}；{'；'.join(results)}",
        error,
    )
