from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..schema import is_fix_batch_unit
from .lifecycle import (
    MainlineConflict,
    _is_obsolete_ruling_unit,
    _stage4_needs_fix_or_retest,
    check_d1_completion_conditions,
    check_mainline_landing_status,
    current_stage_obj,
    issue_lifecycle,
    mainline_conflict,
    pending_conflict_choice,
    pending_conflict_repair,
    running_session_stop_reason,
    unit_stuck,
)
from .policies import (
    attempt_completion, outdated_verification,
    completion_is_visible,
    _valid_merge_confirm_for_attempt,
    design_reconfirm_needed,
    is_attempt_invalidated_by_design,
    latest_valid_mainline_ask,
    mainline_answer,
    mainline_targets_drifted,
    review_limit_exceeded,
)
from .state import (
    ENTRY_ASK_RE, FoldedIssue, FoldedProblem, UnitAttempt, _entry_stage_group,
    _pid_sort_key, all_unstopped_briefs, is_merge_unit,
)

Record = dict[str, Any]
Order = tuple[int, int]
Trigger = tuple[str, str, tuple[str, ...]]


@dataclass(frozen=True)
class ConflictSnapshot:
    mainline_conflict: MainlineConflict | None
    pending_choice_ask: Record | None
    pending_repair: bool
    active_fix_batches: tuple[str, ...]


@dataclass(frozen=True)
class ProblemSnapshot:
    pending: tuple[FoldedProblem, ...]
    todo_pids: tuple[str, ...]
    redesign_pids: tuple[str, ...]
    ruling_candidates: tuple[tuple[str, str, str], ...]
    latest_triage_change_order: Order
    by_triage: Mapping[str, int]
    by_state: Mapping[str, int]
    total: int
    ordered: tuple[FoldedProblem, ...]


def derive_problems(folded: FoldedIssue) -> ProblemSnapshot:
    pending = tuple(folded.pending_problems())
    rulings = []
    todo = []
    redesign = []
    for p in pending:
        if p.triage == "有争议":
            rulings.append((p.pid, f"裁决:{p.latest_record['key']}", f"问题 {p.pid} 分诊争议"))
        elif p.triage == "改设计":
            redesign.append(p.pid)
        elif p.unfixed_streak < 2:
            todo.append(p.pid)
        elif p.unfixed_trigger_receipt:
            rulings.append((p.pid, f"裁决:{p.unfixed_trigger_receipt}:{p.pid}", f"问题 {p.pid} 连续两批没修好"))
    problems = sorted(folded.problems.values(), key=lambda p: _pid_sort_key(p.pid))
    triage = Counter(p.triage for p in problems)
    states = Counter(p.state for p in problems)
    return ProblemSnapshot(
        pending, tuple(todo), tuple(redesign), tuple(rulings),
        max((p.last_triage_change_order for p in problems), default=(-1, 0)),
        MappingProxyType({k: triage[k] for k in ("修", "不修", "有争议", "改设计")}),
        MappingProxyType({k: states[k] for k in ("待修", "已修", "已复测", "关闭")}),
        len(problems), tuple(problems),
    )


@dataclass(frozen=True)
class AskConfirmSnapshot:
    ask_keys: frozenset[str]
    answers_by_ask: Mapping[str, Record]
    active_unanswered: tuple[Record, ...]
    entry_asks_by_stage: Mapping[str, tuple[tuple[int, Record], ...]]
    entry_auto_confirmed: frozenset[tuple[str, str]]
    auto_entry_keys: tuple[str, ...]
    latest_mainline_ask: Record | None
    latest_mainline_confirm: tuple[Record, Record] | None
    mainline_confirm_valid: bool
    design_reconfirm_nodes: tuple[str, ...]
    legacy_te_split: bool


@dataclass(frozen=True)
class HistoryCounts:
    total_records: int
    last_key: str | None
    design_confirm_key: str | None
    by_kind: Mapping[str, int]
    redo_units: frozenset[str]
    unit_attempts_total: int
    reopen_count: int
    review_blocking_rounds: int
    problem_seq_by_pid: Mapping[str, int]
    downgrade_ask_seq_by_tier: Mapping[str, int]


def _history(folded: FoldedIssue, legacy_te_split: bool) -> tuple[AskConfirmSnapshot, HistoryCounts]:
    counts = Counter()
    problems = Counter()
    downgrades = Counter()
    blocking = 0
    entries = defaultdict(list)
    approved = set()
    auto_keys = []
    for rec in folded.records:
        kind, key = rec["kind"], rec["key"]
        counts[kind] += 1
        if kind == "review" and (int(rec.get("blocking", 0)) > 0 or not rec.get("pass")):
            blocking += 1
        elif kind == "problem":
            problems[rec["pid"]] += 1
        elif kind == "ask":
            if key.startswith("ask:降档:"):
                downgrades[key.split(":")[2]] += 1
            if m := ENTRY_ASK_RE.match(key):
                for stage in _entry_stage_group(m[1], folded.plan):
                    if int(m[2]) == folded.entry_redo_version(stage):
                        entries[stage].append((int(m[3]), rec))
        elif kind == "confirm" and rec.get("by") == "偏好" and key.startswith("confirm:自动:") and "ask:入口:" in key:
            auto_keys.append(key)
            node, _, ask = key.removeprefix("confirm:自动:").partition(":")
            if rec.get("decision") == "同意" and (m := ENTRY_ASK_RE.match(ask)):
                for stage in _entry_stage_group(m[1], folded.plan):
                    if int(m[2]) == folded.entry_redo_version(stage):
                        approved.add((stage, node))

    idx = folded.design_confirmed_at_idx
    sizes = [len(group) for group in folded.unit_attempts.values()]
    history = HistoryCounts(
        len(folded.records), folded.records[-1]["key"] if folded.records else None,
        folded.records[idx]["key"] if 0 <= idx < len(folded.records) else None,
        MappingProxyType(dict(counts)), frozenset(folded.redo_cutoff),
        sum(sizes), sum(max(0, n - 1) for n in sizes), blocking,
        MappingProxyType(dict(problems)), MappingProxyType(dict(downgrades)),
    )
    latest = latest_valid_mainline_ask(folded)
    accepted = mainline_answer(folded, latest)
    asks = AskConfirmSnapshot(
        frozenset(folded.asks), MappingProxyType(dict(folded.confirms_by_ask)), tuple(folded.active_unanswered_asks),
        MappingProxyType({k: tuple(sorted(v, key=lambda pair: pair[0])) for k, v in entries.items()}),
        frozenset(approved), tuple(auto_keys), latest, accepted,
        accepted is not None and not mainline_targets_drifted(folded, accepted[0]),
        tuple(design_reconfirm_needed(folded)),
        legacy_te_split,
    )
    return asks, history


@dataclass(frozen=True)
class UnitDerivedState:
    latest_attempt: UnitAttempt | None = None
    max_attempt: int = 0
    attempt_count: int = 0
    done: bool = False
    done_order: Order | None = None
    completion_basis: tuple[Order, str, bool] | None = None
    effective_confirm_nodes: tuple[str, ...] = ()
    confirm_nodes_approved: bool = False
    merge_confirm: Record | None = None
    basis_merge_confirm: Record | None = None
    merged_pr_order: Order | None = None
    review_limit_exceeded: bool = False
    design_invalidated: bool = False
    is_obsolete_ruling: bool = False
    stop_reason: Trigger | None = None
    needs_new_brief: bool = False
    stage4_needs_fix_or_retest: bool = False
    stuck: bool = False
    batch_pids: tuple[str, ...] = ()
    prior_keys: tuple[str, ...] = ()


def _trigger(value: tuple[str, str, list[str]] | None) -> Trigger | None:
    return (value[0], value[1], tuple(value[2])) if value else None


def _unit(folded: FoldedIssue, uid: str, conflict: MainlineConflict | None,
          pending_choice: Record | None) -> UnitDerivedState:
    attempts = folded.unit_attempts[uid]
    att = folded.effective_latest_attempt(uid)
    completion = attempt_completion(folded, uid, att)
    merge = completion.merge_confirm
    if att and is_merge_unit(uid):
        idx = folded.record_index.get(completion.basis[1], -1) if completion.basis else -1
        if not completion.basis or (idx >= 0 and folded.plan_effective_at(idx) is not folded.plan):
            merge = _valid_merge_confirm_for_attempt(folded, uid, att, folded.plan)
    return UnitDerivedState(
        latest_attempt=att, max_attempt=folded.max_attempt_num(uid), attempt_count=len(attempts),
        done=completion_is_visible(folded, att, completion.done_order),
        done_order=completion.done_order, completion_basis=completion.basis,
        effective_confirm_nodes=completion.nodes, confirm_nodes_approved=completion.approved,
        merge_confirm=merge, basis_merge_confirm=completion.merge_confirm,
        merged_pr_order=completion.merged_order,
        review_limit_exceeded=review_limit_exceeded(folded.plan, att),
        design_invalidated=is_attempt_invalidated_by_design(folded, uid, att),
        is_obsolete_ruling=uid.startswith("裁决:") and _is_obsolete_ruling_unit(folded, uid),
        stop_reason=_trigger(running_session_stop_reason(folded, uid, att)),
        needs_new_brief=bool(att and att.stopped and outdated_verification(folded, uid, att)
                             and (not att.receipt or att.receipt["status"] != "待确认"
                                  or f"ask:回执提问:{uid}#{att.attempt}" in folded.confirms_by_ask)),
        stage4_needs_fix_or_retest=uid == "4" and _stage4_needs_fix_or_retest(folded, att),
        stuck=unit_stuck(folded, uid, att, conflict, pending_choice),
        batch_pids=next((tuple(a.brief["problems"]) for _, a in sorted(attempts.items())
                         if a.brief and a.brief.get("problems")), ()),
        prior_keys=tuple(r["key"] for a in attempts.values() for r in (a.stopped, a.receipt) if r),
    )


@dataclass(frozen=True)
class DerivedIssueState:
    conflicts: ConflictSnapshot
    problems: ProblemSnapshot
    confirmations: AskConfirmSnapshot
    units: Mapping[str, UnitDerivedState]
    history: HistoryCounts
    lifecycle: str
    current_stage: Record | None
    d1_errors: tuple[str, ...]
    mainline_landing: tuple[bool, str]
    unstopped_briefs: tuple[tuple[str, UnitAttempt], ...]

    def unit(self, uid: str) -> UnitDerivedState:
        return self.units.get(uid) or UnitDerivedState()


def derive_issue_state(folded: FoldedIssue, *, host_sessions: Any = None) -> DerivedIssueState:
    conflict = mainline_conflict(folded)
    pending_choice = pending_conflict_choice(folded)
    units = {uid: _unit(folded, uid, conflict, pending_choice) for uid in folded.unit_attempts}
    active = tuple(uid for uid, unit in sorted(units.items())
                   if is_fix_batch_unit(uid) and unit.latest_attempt and not unit.done)
    stage2 = units.get("2")
    asks, history = _history(folded, bool(stage2 and "测试期望" in stage2.effective_confirm_nodes))
    return DerivedIssueState(
        ConflictSnapshot(conflict, pending_choice, pending_conflict_repair(folded), active),
        derive_problems(folded), asks, MappingProxyType(units), history,
        issue_lifecycle(folded), current_stage_obj(folded),
        tuple(check_d1_completion_conditions(folded, host_sessions)),
        check_mainline_landing_status(folded), tuple(all_unstopped_briefs(folded)),
    )
