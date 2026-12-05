"""Pure state folding and 5.2 state machine aligned to ch5-r4.md (Invariants I1–I8 + Tables A–D)."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .schema import (
    CorruptedRecord,
    DESIGN_RECONFIRM_ASK_KEY_RE,
    DESIGN_RECONFIRM_AUTO_KEY_RE,
    DOWNGRADE_ASK_KEY_RE,
    FIX_BATCH_RE,
    MERGE_ASK_KEY_RE,
    MERGE_AUTO_CONFIRM_KEY_RE,
    TIER_ORDER,
    VALID_RULING_TRIAGE_VALUES,
    ValidationError,
    active_loop_home,
    check_record_role_authorization,
    encode_repo_path,
    encode_unit_dir_segment,
    extract_test_expectations,
    is_delivery_substage,
    is_fix_batch_unit,
    is_windows_style_path,
    parse_comment_record,
    pr_token,
    unit_to_session_role,
)
from .store import format_fq_key, issue_assignees

STAGE_GROUP_LABEL: dict[str, str] = {
    "1": "需求承接",
    "2": "需求规划",
    "4": "环境验证",
    "5": "上线准备",
    "6": "采集分析复盘",
}

DEFAULT_GATES: dict[str, str] = {
    "进入需求规划": "自动",
    "进入阶段交付": "停",
    "进入环境验证": "停",
    "进入上线准备": "停",
}

DEFAULT_CONFIRM: dict[str, str] = {
    "承接": "开",
    "需求设计": "开",
    "测试期望": "开",
    "确认开工": "开",
    "合并进基线": "关",
    "合并主分支": "开",
}

ENTRY_ASK_RE = re.compile(r"^ask:入口:([^:]+):p(\d+):r(\d+)$")
BRIEF_KEY_RE = re.compile(r"^brief:(.+)#(\d+)$")
RECEIPT_KEY_RE = re.compile(r"^receipt:(.+)#(\d+)$")
REVIEW_KEY_RE = re.compile(r"^review:(.+)#(\d+)-r(\d+)$")
MERGE_FAIL_KEY_RE = re.compile(r"^merge:(.+)#(\d+):失败$")
UNFIXED_PROBLEM_TRIGGER_RE = re.compile(r"^(receipt:3\.修-B[1-9]\d*#\d+):([^:#]+)$")

PLAN_CHANGING_CHOICES = {"按裁决改计划", "改计划", "回需求规划"}
CLOSE_CHOICES = {"收尾（暂停）", "收尾（放弃）"}

RULING_UNIT_OPTIONS = ["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"]
RULING_MERGE_FAIL_OPTIONS = ["返工", "改计划", "收尾（暂停）", "收尾（放弃）"]
RULING_PROBLEM_OPTIONS = ["修", "不修", "回需求规划", "收尾（暂停）", "收尾（放弃）"]
RULING_FOLLOW_OPTIONS = ["重开跟进", "停跟"]
RULING_UNRECOGNIZED_OPTIONS = ["交搭档处理", "收尾（暂停）", "收尾（放弃）"]


def _pid_sort_key(pid: str) -> tuple[int, str]:
    m = re.match(r"^[Pp](\d+)$", pid)
    return (int(m.group(1)), pid) if m else (10**9, pid)


def is_mainline_unit(unit_id: str) -> bool:
    """5.2 I8: 阶段、修复、裁决、复盘为主线会话；跟进不算。"""
    return unit_id != "跟进"


def stage_to_label(stage_id: str) -> str:
    if stage_id in STAGE_GROUP_LABEL:
        return STAGE_GROUP_LABEL[stage_id]
    if stage_id == "3" or is_delivery_substage(stage_id):
        return "阶段交付"
    return stage_id


def is_stage_unit(unit_id: str) -> bool:
    if unit_id in {"1", "2", "3", "4", "5"}:
        return True
    return is_delivery_substage(unit_id)


def is_merge_unit(unit_id: str) -> bool:
    """5.2 B10 & I7: Delivery sub-stages (3.1..3.N) and fix batch units (3.修-B<k>) require baseline merge."""
    return is_delivery_substage(unit_id) or is_fix_batch_unit(unit_id)


def first_delivery_stage_id(plan: dict[str, Any] | None) -> str | None:
    """5.2 主线: 第一个交付单元指路线里阶段 2 之后的第一个交付单元（占位 3 或 3.1）。"""
    if not plan:
        return None
    for st in plan.get("stages") or []:
        sid = str(st.get("id", ""))
        if sid == "3" or is_delivery_substage(sid):
            return sid
    return None


def stage_entry_spec(stage_id: str, plan: dict[str, Any] | None = None) -> tuple[str | None, str | None, bool]:
    """5.2 entry table: returns (gate_name, confirm_node, requires_design)."""
    if stage_id == "2":
        return "进入需求规划", None, False
    first_deliv = first_delivery_stage_id(plan)
    if (first_deliv is not None and stage_id == first_deliv) or (first_deliv is None and stage_id in {"3", "3.1"}):
        return "进入阶段交付", "确认开工", True
    if stage_id == "4":
        return "进入环境验证", None, False
    if stage_id == "5":
        return "进入上线准备", None, False
    return None, None, False


def unit_confirm_nodes(plan: dict[str, Any] | None, unit_id: str) -> list[str]:
    """5.2 confirm nodes required before unit is done."""
    if unit_id == "1":
        return ["承接"]
    if unit_id == "2":
        return ["需求设计", "测试期望"]
    if unit_id == "5":
        return ["合并主分支"]
    if unit_id == "3" or is_delivery_substage(unit_id) or is_fix_batch_unit(unit_id):
        return ["合并进基线"]
    return []


def plan_gate_value(plan: dict[str, Any] | None, gate: str) -> str:
    if not plan:
        return DEFAULT_GATES.get(gate, "停")
    return (plan.get("gates") or {}).get(gate, DEFAULT_GATES.get(gate, "停"))


def is_confirm_node_off(plan: dict[str, Any] | None, node: str) -> bool:
    """Return True iff this confirm node is '关' (explicitly in plan or by 5.7 default)."""
    if node == "合并主分支":
        return False
    cfg = (plan.get("confirm") or {}) if plan else {}
    return cfg.get(node, DEFAULT_CONFIRM.get(node, "开")) == "关"


def is_retro_on(plan: dict[str, Any] | None) -> bool:
    return bool(plan and plan.get("retro", False))


def plan_has_stage3_or_later(plan: dict[str, Any] | None) -> bool:
    """5.2 Table D1: 路线里有 3 及之后的内容才算全部做完。"""
    if not plan:
        return False
    for st in plan.get("stages") or []:
        sid = str(st.get("id", ""))
        if sid == "3" or is_delivery_substage(sid) or sid in {"4", "5"}:
            return True
    return False


def default_workdir(
    issue: dict[str, Any],
    unit_id: str,
    attempt: int,
    repos: list[str] | None = None,
) -> str | dict[str, str]:
    """5.10 (rev 1154): <loop_home>/work/<主仓路径>-<号>/<单元目录名>#<attempt>/<参与仓路径>/
    where <仓路径> replaces every '/' with '+' and <单元目录名> replaces every ':' with '+'."""
    root = active_loop_home() if os.environ.get("XXN_LOOP_HOME") else "~/.xxn-loop"
    main_repo = issue["repo"]
    main_slug = encode_repo_path(main_repo)
    unit_dir = encode_unit_dir_segment(unit_id)
    num = issue["number"]
    repo_list = repos if repos and len(repos) > 1 else None
    if repo_list:
        return {
            r: f"{root}/work/{main_slug}-{num}/{unit_dir}#{attempt}/{encode_repo_path(r)}/"
            for r in repo_list
        }
    return f"{root}/work/{main_slug}-{num}/{unit_dir}#{attempt}/{main_slug}/"


def default_baseline_branch(issue: dict[str, Any], slug: str = "main") -> str:
    """R5-R5: 需求基线分支 loop/<主仓路径+>-<号>-<短名>."""
    main_slug = encode_repo_path(issue["repo"])
    clean_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", slug).strip(".-") or "main"
    while ".." in clean_slug:
        clean_slug = clean_slug.replace("..", "-")
    return f"loop/{main_slug}-{issue['number']}-{clean_slug}"


def default_work_branch(issue: dict[str, Any], unit_id: str, lineage_round: int = 1) -> str | None:
    """R5-R5 & R5-R8: Only delivery sub-stages (3.1..3.N) and fix batches (3.修-B<k>)
    create `loopwork/<主仓路径+>-<号>-<单元分支名>-r<血统轮次>` branches. Other units return None."""
    if not is_merge_unit(unit_id):
        return None
    main_slug = encode_repo_path(issue["repo"])
    unit_slug = unit_id.replace("3.修-", "修")
    branch = f"loopwork/{main_slug}-{issue['number']}-{unit_slug}-r{lineage_round}"
    if any(bad in branch for bad in (":", "~", "^", "?", "*", "[", "\\", " ", "..", "@{")):
        raise ValueError(f"非法干活分支名: {branch!r}")
    return branch


def _confirm_requests_reset(folded: FoldedIssue, conf: dict[str, Any] | None) -> bool:
    """R5-R8 & P-4: Return True iff user confirm explicitly set structured `reset: true`."""
    if not conf:
        return False
    return conf.get("reset") is True


def compute_branch_lineage(
    folded: FoldedIssue,
    unit_id: str,
    next_attempt: int,
) -> tuple[int, bool, int | None]:
    """R5-R8 & P-4: Compute (lineage_round, should_carry_over_pr, prev_attempt_num) for `unit_id#next_attempt`.
    Default rework/handover keeps `-r<k>` and carries over open PR.
    Only redo cutoff or explicit structured `reset: true` increments `-r<k+1>` without carry-over."""
    if not is_merge_unit(unit_id):
        return 1, False, None
    atts = folded.unit_attempts.get(unit_id) or {}
    prev_nums = sorted(a for a in atts.keys() if a < next_attempt)
    if not prev_nums:
        return 1, False, None
    prev_num = prev_nums[-1]
    prev_att = atts[prev_num]
    prev_round = 1
    if prev_att.brief and isinstance(prev_att.brief.get("branch"), str):
        m = re.search(r"-r(\d+)$", prev_att.brief["branch"])
        if m:
            prev_round = int(m.group(1))
    # 1. Redo cutoff voided previous attempt -> new lineage
    if prev_att.first_idx <= folded.cutoff_for(unit_id):
        return prev_round + 1, False, prev_num
    # 2. Explicit reset requested on previous attempt's confirm or ruling confirm -> new lineage
    for ask_rec in prev_att.asks.values():
        conf = folded.confirms_by_ask.get(ask_rec["key"])
        if _confirm_requests_reset(folded, conf):
            return prev_round + 1, False, prev_num
    ruling_info = _latest_ruling_for_parent(folded, unit_id, prev_num)
    if ruling_info is not None:
        ru_id, ru_att_n, _ = ruling_info
        for topic in ("待您裁决", "改计划"):
            conf = folded.confirms_by_ask.get(f"ask:{topic}:{ru_id}#{ru_att_n}")
            if _confirm_requests_reset(folded, conf):
                return prev_round + 1, False, prev_num
    return prev_round, True, prev_num


def session_title(
    issue_title: str,
    unit_id: str,
    attempt: int,
    stage_name: str = "",
    reason_label: str = "",
) -> str:
    """5.4 session title conventions."""
    if unit_id.startswith("裁决:"):
        topic = reason_label or unit_id.split("裁决:", 1)[1]
        base = f"裁决·{issue_title}·{topic}"
    elif is_fix_batch_unit(unit_id):
        batch_tag = unit_id.split("3.修-", 1)[1]
        base = f"{issue_title}·修复 {batch_tag}"
    elif unit_id == "跟进":
        base = f"{issue_title}·群跟进"
    elif unit_id == "6":
        base = f"{issue_title}·采集分析复盘"
    else:
        base = f"{issue_title}·{stage_name or stage_to_label(unit_id)}"
    if attempt > 1:
        base += f"·第 {attempt} 次"
    return base


def _entry_stage_group(stage_id: str, plan: dict[str, Any] | None = None) -> set[str]:
    first_deliv = first_delivery_stage_id(plan)
    if stage_id in {"3", "3.1"} or (first_deliv is not None and stage_id == first_deliv):
        grp = {"3", "3.1"}
        if first_deliv:
            grp.add(first_deliv)
        return grp
    return {stage_id}


def _extract_comment_human_body(raw_body: str) -> str:
    """Extract human-readable text from a rendered record comment."""
    idx = raw_body.find("<!--")
    text = raw_body[:idx] if idx >= 0 else raw_body
    lines = [ln for ln in text.strip().splitlines() if not ln.startswith("**【Loop】")]
    return "\n".join(lines).strip()


@dataclass
class UnitAttempt:
    attempt: int
    first_idx: int
    brief: dict[str, Any] | None = None
    brief_design_hash: str | None = None
    brief_te_hash: str | None = None
    receipt: dict[str, Any] | None = None
    ruling: dict[str, Any] | None = None
    stopped: dict[str, Any] | None = None
    stop_fail_bell: dict[str, Any] | None = None
    merge_failure: dict[str, Any] | None = None
    late_delivery: bool = False
    review_limit_locked: bool = False
    review_limit_trigger_key: str | None = None
    reviews: list[dict[str, Any]] = field(default_factory=list)
    patrols: list[dict[str, Any]] = field(default_factory=list)
    asks: dict[str, dict[str, Any]] = field(default_factory=dict)
    merge_asks: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    auto_confirms: dict[str, dict[str, Any]] = field(default_factory=dict)
    merge_auto_confirms: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)


@dataclass
class FoldedProblem:
    pid: str
    latest_record: dict[str, Any]
    triage: str
    state: str
    baseline: str
    repro: str = ""
    last_marked_todo_idx: int = -1
    last_marked_todo_order: tuple[int, int] = (-1, 0)
    last_triage_change_idx: int = -1
    last_triage_change_order: tuple[int, int] = (-1, 0)
    unfixed_streak: int = 0
    unfixed_trigger_receipt: str | None = None


@dataclass
class FoldedIssue:
    issue: dict[str, Any]
    ref: str
    owner: str
    records: list[dict[str, Any]] = field(default_factory=list)
    by_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    record_index: dict[str, int] = field(default_factory=dict)
    comment_url_by_key: dict[str, str] = field(default_factory=dict)
    comment_id_by_key: dict[str, int] = field(default_factory=dict)
    comment_body_by_key: dict[str, str] = field(default_factory=dict)
    voided_comment_ids: set[int] = field(default_factory=set)
    ledger_comment_id: int | None = None
    corrupted: list[CorruptedRecord] = field(default_factory=list)

    intake: dict[str, Any] | None = None
    design: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None
    plan_index: int = -1
    effective_plan_tier: str = "定型"
    plans: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    ineffective_plans: list[tuple[dict[str, Any], list[str]]] = field(default_factory=list)
    run: dict[str, Any] | None = None
    close: dict[str, Any] | None = None
    close_index: int = -1

    redo_cutoff: dict[str, int] = field(default_factory=dict)
    redo_plan_version: dict[str, int] = field(default_factory=dict)

    problems: dict[str, FoldedProblem] = field(default_factory=dict)
    asks: dict[str, dict[str, Any]] = field(default_factory=dict)
    confirms: list[dict[str, Any]] = field(default_factory=list)
    confirms_by_ask: dict[str, dict[str, Any]] = field(default_factory=dict)
    patrols: list[dict[str, Any]] = field(default_factory=list)
    reconcile_patrols: list[dict[str, Any]] = field(default_factory=list)
    bells: list[dict[str, Any]] = field(default_factory=list)
    bell_for_keys: set[str] = field(default_factory=set)
    reconcile_bells: list[dict[str, Any]] = field(default_factory=list)
    follows: list[dict[str, Any]] = field(default_factory=list)
    merged_prs: dict[str, dict[str, Any]] = field(default_factory=dict)

    confirmed_design_hash: str | None = None
    confirmed_te_hash: str | None = None
    design_baseline_established: bool = False
    design_confirmed_at_idx: int = -1

    unit_attempts: dict[str, dict[int, UnitAttempt]] = field(default_factory=dict)
    ruling_units_by_parent: dict[tuple[str, int], list[str]] = field(default_factory=dict)
    ruling_units_by_problem: dict[str, list[str]] = field(default_factory=dict)
    unrecognized_ruling_units: list[str] = field(default_factory=list)

    def record_order(self, key: str) -> tuple[int, int]:
        return (self.comment_id_by_key.get(key, -1), 0)

    def plan_effective_at(self, at_idx: int) -> dict[str, Any] | None:
        """5.2 I2 (R4-N6): Return the effective plan at record index `at_idx`."""
        chosen: dict[str, Any] | None = None
        for eff_idx, pl in self.plans:
            if eff_idx <= at_idx:
                chosen = pl
        return chosen if chosen is not None else self.plan

    def cutoff_for(self, unit_id: str) -> int:
        if is_fix_batch_unit(unit_id):
            return self.redo_cutoff.get("4", -1)
        if unit_id.startswith("裁决:"):
            trigger = unit_id.split("裁决:", 1)[1]
            if trigger.startswith("认不出:"):
                return -1
            if UNFIXED_PROBLEM_TRIGGER_RE.match(trigger):
                return self.redo_cutoff.get("4", -1)
            trig_rec = self.by_key.get(trigger)
            if trig_rec and trig_rec["kind"] == "problem":
                return self.redo_cutoff.get("4", -1)
            parent = _ruling_unit_parent(self, unit_id)
            if parent is not None:
                return self.cutoff_for(parent[0])
            return -1
        return self.redo_cutoff.get(unit_id, -1)

    def entry_redo_version(self, stage_id: str) -> int:
        grp = _entry_stage_group(stage_id, self.plan)
        return max((self.redo_plan_version.get(s, 0) for s in grp), default=0)

    def max_attempt_num(self, unit_id: str) -> int:
        atts = self.unit_attempts.get(unit_id)
        return max(atts.keys()) if atts else 0

    def effective_attempts(self, unit_id: str) -> list[UnitAttempt]:
        atts = self.unit_attempts.get(unit_id)
        if not atts:
            return []
        cutoff = self.cutoff_for(unit_id)
        return [att for _, att in sorted(atts.items()) if att.first_idx > cutoff]

    def effective_latest_attempt(self, unit_id: str) -> UnitAttempt | None:
        valid = self.effective_attempts(unit_id)
        return valid[-1] if valid else None

    def has_bell_for(self, action_key: str) -> bool:
        return action_key in self.bell_for_keys or f"bell:{action_key}" in self.by_key

    def latest_follow_toggle(self) -> dict[str, Any] | None:
        for f in reversed(self.follows):
            if f.get("action") in {"开始", "停"}:
                return f
        return None

    def plan_referencing_ask(self, ask_key: str) -> dict[str, Any] | None:
        """Return latest EFFECTIVE plan whose refs includes ask_key."""
        for _, pl in reversed(self.plans):
            if ask_key in (pl.get("refs") or []):
                return pl
        return None

    def is_ask_voided_by_redo(self, ask: dict[str, Any]) -> bool:
        ask_idx = self.record_index.get(ask["key"], -1)
        m = ENTRY_ASK_RE.match(ask["key"])
        if m:
            st = m.group(1)
            cutoff = max((self.redo_cutoff.get(s, -1) for s in _entry_stage_group(st, self.plan)), default=-1)
            return ask_idx <= cutoff
        if ask["key"].startswith("ask:改设计:") or ask["key"].startswith("ask:验证未过:"):
            return ask_idx <= self.redo_cutoff.get("4", -1)
        st = ask.get("stage") or ""
        if st:
            return ask_idx <= self.cutoff_for(st)
        return False

    def is_merge_ask_superseded(self, ask_key: str) -> bool:
        """R5-R6 & P-1 (Opus Note 5): Superseded if platform PR id or head SHA differs from ask,
        OR if the unmerged delivery attempt is blocked/invalidated by a newer design change."""
        m = MERGE_ASK_KEY_RE.match(ask_key)
        if not m:
            return False
        ua_key, ptok, h8 = m.group(1), m.group(2), m.group(3)
        if "#" in ua_key:
            u_part, a_part = ua_key.rsplit("#", 1)
            if a_part.isdigit():
                att_obj = (self.unit_attempts.get(u_part) or {}).get(int(a_part))
                if _is_attempt_design_blocked(self, u_part, att_obj):
                    return True
        ask_rec = self.asks.get(ask_key)
        pr_info = (self.issue.get("prs") or {}).get(ua_key)
        if isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head"):
            cur_pr = str(pr_info["pr"])
            cur_head = str(pr_info["head"])
            if pr_token(cur_pr) != ptok:
                return True
            if ask_rec and ask_rec.get("pr") and str(ask_rec["pr"]) != cur_pr:
                return True
            if cur_head[:8] != h8:
                return True
            if ask_rec and ask_rec.get("head") and str(ask_rec["head"]) != cur_head:
                return True
        return False

    @property
    def active_unanswered_asks(self) -> list[dict[str, Any]]:
        out = []
        for k, a in self.asks.items():
            if k in self.confirms_by_ask:
                continue
            if self.is_ask_voided_by_redo(a):
                continue
            if self.is_merge_ask_superseded(k):
                continue
            st = a.get("stage") or ""
            att_n = a.get("attempt")
            if st and att_n is not None:
                if is_merge_unit(st):
                    att_obj = (self.unit_attempts.get(st) or {}).get(int(att_n))
                    if is_attempt_invalidated_by_design(self, st, att_obj):
                        continue
                elif st.startswith("裁决:"):
                    parent = _ruling_unit_parent(self, st)
                    if parent is not None:
                        p_u, p_a = parent
                        p_att = (self.unit_attempts.get(p_u) or {}).get(p_a)
                        if is_attempt_invalidated_by_design(self, p_u, p_att):
                            continue
            out.append(a)
        return out

    def pending_problems(self) -> list[FoldedProblem]:
        """Problems that are pending (待修 with triage=修, or 有争议, or 改设计)."""
        res: list[FoldedProblem] = []
        for pid in sorted(self.problems.keys(), key=_pid_sort_key):
            p = self.problems[pid]
            if p.state == "关闭":
                continue
            if (p.triage == "修" and p.state == "待修") or p.triage in {"有争议", "改设计"}:
                res.append(p)
        return res


def max_fix_batch_num(folded: FoldedIssue) -> int:
    """5.2 工作单元表: 3.修-B<k> 的 k 在一个需求里从 1 起递增，redo 后接着数。"""
    best = 0
    for uid in folded.unit_attempts.keys():
        m = FIX_BATCH_RE.match(uid)
        if m:
            best = max(best, int(m.group(1)))
    return best


def _problem_pid_from_ruling_trigger(folded: FoldedIssue, trigger: str) -> str | None:
    m_unf = UNFIXED_PROBLEM_TRIGGER_RE.match(trigger)
    if m_unf:
        return m_unf.group(2)
    trig_rec = folded.by_key.get(trigger)
    if trig_rec and trig_rec["kind"] == "problem":
        return trig_rec["pid"]
    return None


def _ruling_unit_parent(folded: FoldedIssue, ruling_unit_id: str) -> tuple[str, int] | None:
    """Resolve a unit-triggered ruling unit ID `裁决:<trigger_key>` to its parent (unit_id, attempt)."""
    if not ruling_unit_id.startswith("裁决:"):
        return None
    trigger = ruling_unit_id.split("裁决:", 1)[1]
    if trigger.startswith("认不出:"):
        return None
    if UNFIXED_PROBLEM_TRIGGER_RE.match(trigger):
        return None
    m_rec = RECEIPT_KEY_RE.match(trigger)
    if m_rec:
        return m_rec.group(1), int(m_rec.group(2))
    m_rev = REVIEW_KEY_RE.match(trigger)
    if m_rev:
        return m_rev.group(1), int(m_rev.group(2))
    m_mf = MERGE_FAIL_KEY_RE.match(trigger)
    if m_mf:
        return m_mf.group(1), int(m_mf.group(2))
    trig_rec = folded.by_key.get(trigger)
    if trig_rec:
        if trig_rec["kind"] == "problem":
            return None
        if trig_rec["kind"] == "patrol":
            target = trig_rec.get("target") or ""
            m_b = BRIEF_KEY_RE.match(target)
            if m_b:
                return m_b.group(1), int(m_b.group(2))
            if trig_rec.get("stage") and trig_rec.get("attempt"):
                return trig_rec["stage"], int(trig_rec["attempt"])
        elif trig_rec["kind"] == "merge":
            return trig_rec["unit"], int(trig_rec["attempt"])
        elif trig_rec.get("stage") and trig_rec.get("attempt"):
            return trig_rec["stage"], int(trig_rec["attempt"])
    return None


def plan_supports_back_to_planning(plan_rec: dict[str, Any]) -> tuple[bool, str]:
    """R5-R2: 「回需求规划」新路线须同时满足 redo 含 2 和 4，且 stages 中同时存在 2 和 4 且 2 在 4 前。"""
    redo_set = set(plan_rec.get("redo") or [])
    if not {"2", "4"}.issubset(redo_set):
        return False, "回需求规划的新路线 redo 必须至少包含 2 和 4"
    stage_ids = [str(s.get("id", "")) for s in (plan_rec.get("stages") or [])]
    if "2" not in stage_ids or "4" not in stage_ids:
        return False, "回需求规划的新路线 stages 必须同时包含阶段 2 和阶段 4（R5-R2）"
    if stage_ids.index("2") >= stage_ids.index("4"):
        return False, "回需求规划的新路线 stages 中阶段 2 必须排在阶段 4 之前（R5-R2）"
    return True, ""


def effective_plan_tier(plan_rec: dict[str, Any] | None, prev_tier: str | None = None) -> str:
    """R5-P3 & P-3: Resolve effective tier of a plan.
    - Explicit valid tier on `plan_rec` wins.
    - Omitted/null tier inherits `prev_tier` if a prior effective plan existed, else defaults to '定型'."""
    if plan_rec is not None:
        t = plan_rec.get("tier")
        if t in TIER_ORDER:
            return str(t)
    if prev_tier in TIER_ORDER:
        return str(prev_tier)
    return "定型"


def _is_plan_effective(
    plan_rec: dict[str, Any],
    plan_idx: int,
    all_asks: dict[str, dict[str, Any]],
    all_confirms_by_ask: dict[str, dict[str, Any]],
    record_index: dict[str, int],
    prev_effective_plan: dict[str, Any] | None = None,
    prev_effective_tier: str | None = None,
) -> tuple[bool, list[str], int]:
    """5.2 主线 (R4-N2, R5-R2, R5-P3, P-3): refs 里引用了某条待您确认的路线，要等那条确认答了且答的是改路线的那一项才生效；
    生效那一刻再按最终答复复查表 C 条件（如答的是回需求规划，redo 须含 2 和 4 且 stages 中 2 在 4 前）；
    档位自动只升不降，省略可选 tier 自动继承上一版有效档位，显式降档须引用用户已同意的 ask:降档:<目标档位>:*。
    Returns (is_effective, blocking_reasons, effective_idx)."""
    refs = plan_rec.get("refs") or []
    blocking_reasons: list[str] = []
    eff_idx = plan_idx
    approved_downgrade_tiers: set[str] = set()
    for rk in refs:
        if not isinstance(rk, str):
            continue
        m_dg = DOWNGRADE_ASK_KEY_RE.match(rk)
        if m_dg:
            conf = all_confirms_by_ask.get(rk)
            if conf is None or not (conf.get("choice") == "同意降档" or conf.get("decision") == "同意"):
                blocking_reasons.append(f"{rk}(降档未获用户同意)")
            else:
                approved_downgrade_tiers.add(m_dg.group(1))
                c_idx = record_index.get(conf["key"], plan_idx)
                if c_idx > eff_idx:
                    eff_idx = c_idx
            continue
        if rk.startswith("ask:") or rk in all_asks:
            conf = all_confirms_by_ask.get(rk)
            if conf is None or conf.get("choice") not in PLAN_CHANGING_CHOICES:
                blocking_reasons.append(rk)
            else:
                if conf.get("choice") == "回需求规划":
                    ok_bp, bp_err = plan_supports_back_to_planning(plan_rec)
                    if not ok_bp:
                        blocking_reasons.append(f"{rk}({bp_err})")
                        continue
                c_idx = record_index.get(conf["key"], plan_idx)
                if c_idx > eff_idx:
                    eff_idx = c_idx

    # R5-P3 & P-3: Automatic upgrade-only tier check; omitted/null tier inherits prev_tier
    if prev_effective_plan is not None:
        old_tier = (
            prev_effective_tier
            if prev_effective_tier in TIER_ORDER
            else effective_plan_tier(prev_effective_plan)
        )
        new_tier = plan_rec.get("tier")
        if new_tier is not None:
            if new_tier not in TIER_ORDER:
                blocking_reasons.append(f"tier({new_tier!r}非法)")
            elif TIER_ORDER[new_tier] < TIER_ORDER[old_tier]:
                if new_tier not in approved_downgrade_tiers:
                    blocking_reasons.append(f"tier({old_tier}->{new_tier}未获用户同意降档)")

    return (len(blocking_reasons) == 0), blocking_reasons, eff_idx


def _unit_record_target_brief(rec: dict[str, Any]) -> str | None:
    """Return `brief:<stage>#<attempt>` if `rec` is a unit-session record, else None."""
    kind = rec.get("kind")
    by = rec.get("by")
    is_unit_rec = (
        kind in {"receipt", "ruling", "review"}
        or (kind == "problem" and by == "阶段")
        or (kind == "design" and by == "阶段")
        or (kind == "follow" and by == "跟进")
    )
    if not is_unit_rec:
        return None
    st = rec.get("stage") or ""
    att = rec.get("attempt")
    if st and att is not None:
        return f"brief:{st}#{att}"
    key = rec.get("key") or ""
    if kind == "receipt":
        m = RECEIPT_KEY_RE.match(key)
        if m:
            return f"brief:{m.group(1)}#{m.group(2)}"
    elif kind == "review":
        m = REVIEW_KEY_RE.match(key)
        if m:
            return f"brief:{m.group(1)}#{m.group(2)}"
    elif kind == "ruling" and key.startswith("ruling:"):
        rest = key.split("ruling:", 1)[1]
        if "#" in rest:
            u_id, n_str = rest.rsplit("#", 1)
            if n_str.isdigit():
                return f"brief:{u_id}#{n_str}"
    for rk in rec.get("refs") or []:
        if isinstance(rk, str) and rk.startswith("brief:"):
            return rk
    return None


def _design_hash_of(design_rec: dict[str, Any]) -> str:
    return str(design_rec.get("design_hash") or design_rec["hash"])


def _te_hash_of(design_rec: dict[str, Any]) -> str:
    return str(design_rec.get("te_hash") or design_rec["hash"])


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


def _delivery_bundle_start_idx(
    records: list[dict[str, Any]],
    delivery_idx: int,
    unit_id: str,
    attempt: int,
) -> int:
    """Return index of the first record belonging to the same atomic `loop receipt` bundle."""
    start_idx = delivery_idx
    for j in range(delivery_idx - 1, -1, -1):
        prev_r = records[j]
        if (
            prev_r.get("by") in {"阶段", "修复"}
            and prev_r.get("kind") in {"design", "review", "problem"}
            and (prev_r.get("stage") or "") == unit_id
            and prev_r.get("attempt") == attempt
        ):
            start_idx = j
    return start_idx


def fold_issue(issue: dict[str, Any], owner: str) -> FoldedIssue:
    """Fold an issue's comments into structured state per 5.1 & 5.2 (R5)."""
    ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    folded = FoldedIssue(issue=issue, ref=ref, owner=owner)
    folded.merged_prs = dict(issue.get("merged_prs") or {})

    # Pass 1: find all valid void records from owner WITH by == 搭档 (I5)
    voided_at_cid: dict[int, int] = {}
    for comment in issue.get("comments", []):
        if comment.get("author") != owner:
            continue
        parsed = parse_comment_record(comment)
        if isinstance(parsed, dict) and parsed.get("kind") == "void":
            if parsed.get("by") == "搭档":
                cid = parsed.get("comment")
                if isinstance(cid, int) and not isinstance(cid, bool):
                    folded.voided_comment_ids.add(cid)
                    v_cid = comment.get("id")
                    if isinstance(v_cid, int) and not isinstance(v_cid, bool):
                        if cid not in voided_at_cid or v_cid < voided_at_cid[cid]:
                            voided_at_cid[cid] = v_cid

    # Pass 2: collect non-voided owner records & corrupted / unauthorized blocks
    stopped_briefs_seen: set[str] = set()
    delivered_briefs_seen: set[str] = set()
    voided_corrupted: list[tuple[int, int, CorruptedRecord]] = []
    for comment in issue.get("comments", []):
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
        bundle_start = (
            _delivery_bundle_start_idx(records, delivery_idx, u_id, att_n)
            if kind_name == "receipt"
            else delivery_idx
        )
        prefix_recs = records[:bundle_start]
        prefix_max_cid = max(
            (comment_id_by_key.get(r["key"], 0) for r in prefix_recs),
            default=0,
        )
        bundle_first_cid = comment_id_by_key.get(records[bundle_start]["key"], -1)
        pre_corrupted: list[CorruptedRecord] = []
        if bundle_first_cid > 0:
            for bad in corrupted:
                if 0 < bad.comment_id < bundle_first_cid:
                    pre_corrupted.append(bad)
            if voided_corrupted:
                for bad_cid, v_cid, bad_obj in voided_corrupted:
                    if 0 < bad_cid < bundle_first_cid and v_cid > bundle_first_cid:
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

    return folded


# ---------------------------------------------------------------------------
# Design Re-confirmation (R5-R11) & Ruling Policy (I3: "裁决能交什么")
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Running Sessions & Unit State & Done Evaluation (5.2 I2, I4, I7)
# ---------------------------------------------------------------------------

def _unit_has_delivery(unit_id: str, att: UnitAttempt) -> bool:
    if unit_id.startswith("裁决:"):
        return att.ruling is not None
    if unit_id == "跟进":
        return False
    return att.receipt is not None


def _valid_patrols_for_attempt(unit_id: str, att: UnitAttempt) -> list[dict[str, Any]]:
    """5.2 & R5-H4: 巡检发现只对它 target 指向的那次简报有效；正常交回（非迟到）后发现作废；
    迟到交回（late_delivery=True）不抹掉已有巡检发现。"""
    if _unit_has_delivery(unit_id, att) and not att.late_delivery:
        return []
    if att.brief is None:
        return []
    bkey = att.brief["key"]
    return [p for p in att.patrols if p.get("target") == bkey]


def is_session_unstopped(unit_id: str, att: UnitAttempt) -> bool:
    """R5-H2: 有简报且尚未记 stopped（无论是否已交回执/裁决，宿主会话仍需由调度结束）。"""
    return att.brief is not None and att.stopped is None


def is_delivered_unstopped(unit_id: str, att: UnitAttempt) -> bool:
    """R5-H2: 非跟进工作会话已交回执/裁决，但尚未记 stopped。"""
    return unit_id != "跟进" and att.brief is not None and _unit_has_delivery(unit_id, att) and att.stopped is None


def is_session_running(unit_id: str, att: UnitAttempt) -> bool:
    """在跑干活中 = 有简报、无回执/裁决记录、无 stopped（用于巡检与等待会话）。"""
    if att.brief is None:
        return False
    if _unit_has_delivery(unit_id, att):
        return False
    if att.stopped is not None:
        return False
    return True


def all_running_briefs(folded: FoldedIssue) -> list[tuple[str, UnitAttempt]]:
    """Return all currently working (undelivered & unstopped) (unit_id, attempt) pairs in chronological order."""
    out: list[tuple[int, str, UnitAttempt]] = []
    for unit_id, by_att in folded.unit_attempts.items():
        for att in by_att.values():
            if is_session_running(unit_id, att):
                b_idx = folded.record_index.get(att.brief["key"], att.first_idx) if att.brief else att.first_idx
                out.append((b_idx, unit_id, att))
    out.sort(key=lambda x: x[0])
    return [(u, a) for _, u, a in out]


def all_unstopped_briefs(folded: FoldedIssue) -> list[tuple[str, UnitAttempt]]:
    """R5-H2: Return ALL unstopped (unit_id, attempt) pairs (working OR delivered-unstopped) in chronological order."""
    out: list[tuple[int, str, UnitAttempt]] = []
    for unit_id, by_att in folded.unit_attempts.items():
        for att in by_att.values():
            if is_session_unstopped(unit_id, att):
                b_idx = folded.record_index.get(att.brief["key"], att.first_idx) if att.brief else att.first_idx
                out.append((b_idx, unit_id, att))
    out.sort(key=lambda x: x[0])
    return [(u, a) for _, u, a in out]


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


def _latest_ruling_for_parent(
    folded: FoldedIssue,
    unit_id: str,
    att_num: int,
) -> tuple[str, int, dict[str, Any]] | None:
    ru_ids = folded.ruling_units_by_parent.get((unit_id, att_num)) or []
    latest: tuple[int, str, int, dict[str, Any]] | None = None
    for ru_id in ru_ids:
        ru_att = folded.effective_latest_attempt(ru_id)
        if ru_att and ru_att.ruling is not None and not ru_att.late_delivery:
            r_idx = folded.record_index.get(ru_att.ruling["key"], -1)
            if latest is None or r_idx > latest[0]:
                latest = (r_idx, ru_id, ru_att.attempt, ru_att.ruling)
    if latest is None:
        return None
    return latest[1], latest[2], latest[3]


def _pending_ruling_unit_for_parent(folded: FoldedIssue, unit_id: str, att_num: int) -> str | None:
    ru_ids = folded.ruling_units_by_parent.get((unit_id, att_num)) or []
    for ru_id in ru_ids:
        ru_att = folded.effective_latest_attempt(ru_id)
        if ru_att is None or ru_att.ruling is None or ru_att.late_delivery:
            return ru_id
    return None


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
    """R4-N1: 合并成功以平台上 PR 实际已合为准。"""
    ua_key = f"{unit_id}#{att.attempt}"
    pr_entry = (folded.issue.get("prs") or {}).get(ua_key)
    if not isinstance(pr_entry, dict):
        return None
    if not (pr_entry.get("state") == "merged" and bool(pr_entry.get("merged"))):
        return None
    info = folded.merged_prs.get(ua_key)
    if info:
        return (int(info.get("after_comment_id", 0)), 1)
    if pr_entry.get("merged_by") and pr_entry.get("merged_by") != ua_key:
        return None
    return (0, 1)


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
    return _attempt_done_order(folded, unit_id, att) is not None


def check_d1_completion_conditions(folded: FoldedIssue) -> list[str]:
    """R5-R1: Verify all D1 completion prerequisites for `close(result='完成')`.
    Returns list of unmet condition descriptions (empty list = all satisfied)."""
    errors: list[str] = []
    if folded.corrupted:
        errors.append(f"存在 {len(folded.corrupted)} 条未作废坏记录")
    if folded.reconcile_patrols or _unresolved_reconcile_bell(folded) is not None:
        errors.append("存在未解决的对账不符异常")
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


# ---------------------------------------------------------------------------
# Follow session, Retro end check & Lifecycle (5.2 I4 & I7)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Action Constructors (5.2 output format, I6)
# ---------------------------------------------------------------------------

def _batch_problems_for_unit(folded: FoldedIssue, unit_id: str, problems_override: list[str] | None = None) -> list[str]:
    """5.2 工作单元表 (R4-S2): 修复批次的问题清单在开单元时冻结，同一批次换新时清单不变。"""
    if problems_override:
        return list(problems_override)
    atts = folded.unit_attempts.get(unit_id) or {}
    for _, att in sorted(atts.items()):
        if att.brief and att.brief.get("problems"):
            return list(att.brief["problems"])
    return [
        pid
        for pid in sorted(folded.problems.keys(), key=_pid_sort_key)
        if folded.problems[pid].triage == "修"
        and folded.problems[pid].state == "待修"
        and folded.problems[pid].unfixed_streak < 2
    ]


def _unit_task_and_done_when(
    folded: FoldedIssue,
    unit_id: str,
    problems_override: list[str] | None = None,
) -> tuple[str, list[str], str]:
    """Return (task, done_when, stage_name) for any of the 5 unit types (5.2 工作单元表, R4)."""
    if folded.plan:
        for st in folded.plan["stages"]:
            if st["id"] == unit_id:
                return st["task"], list(st["done_when"]), st["name"]
    if is_fix_batch_unit(unit_id):
        batch_tag = unit_id.split("3.修-", 1)[1]
        pids = _batch_problems_for_unit(folded, unit_id, problems_override)
        parts = []
        for pid in pids:
            prob = folded.problems.get(pid)
            repro_note = f"（复现：{prob.repro}）" if (prob and prob.repro) else ""
            parts.append(f"{pid}{repro_note}")
        list_str = "、".join(parts) if parts else "本批待修问题"
        # 5.2 工作单元表 (R4-S2): 判定：PR 可合、相关测试期望通过；回执逐个问题写修好没有
        return (
            f"一次修完本批清单里的全部问题，一个 PR：{list_str}",
            ["PR 可合", "相关测试期望通过"],
            f"修复 {batch_tag}",
        )
    if unit_id.startswith("裁决:"):
        trigger = unit_id.split("裁决:", 1)[1]
        return f"裁决 {trigger} 指向的事项", ["交回裁决记录"], "裁决"
    if unit_id == "跟进":
        return "按 5.6 规则跟进群消息并记账", ["按 5.6 规则跟进群消息并记账"], "群跟进"
    if unit_id == "6":
        return "按 5.11 采集数据、分析异常并输出复盘建议", ["完成过程数据采集与复盘建议"], "采集分析复盘"
    return f"执行单元 {unit_id}", [f"完成 {unit_id}"], stage_to_label(unit_id)


def _model_for_role(config: dict[str, Any], role: str) -> str | None:
    """R5-P1: Return configured model for role, or None (host default) when models not configured."""
    models = config.get("models")
    if not isinstance(models, dict) or not models:
        return None
    mapping = {
        "阶段": "stage",
        "修复": "fix",
        "裁决": "ruling",
        "跟进": "follow",
        "复盘": "retro",
    }
    key = mapping.get(role, "stage")
    val = models.get(key) or models.get("stage")
    return str(val) if val else None


def _open_unit_action(
    folded: FoldedIssue,
    config: dict[str, Any],
    unit_id: str,
    attempt: int,
    refs: list[str] | None = None,
    reason_label: str = "",
    note: str = "",
    problems: list[str] | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    role = unit_to_session_role(unit_id)
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems) if is_fix_batch_unit(unit_id) else None
    _, done_when, st_name = _unit_task_and_done_when(folded, unit_id, problems_override=batch_problems)
    repos = (folded.intake or {}).get("repos")
    wd = default_workdir(folded.issue, unit_id, attempt, repos=repos)
    title = session_title(folded.issue["title"], unit_id, attempt, stage_name=st_name, reason_label=reason_label)
    brief_key = f"brief:{unit_id}#{attempt}"
    fq_brief = format_fq_key(ref, brief_key)
    action_key = f"open:{ref}:{unit_id}#{attempt}"
    act: dict[str, Any] = {
        "key": action_key,
        "brief_key": fq_brief,
        "local_brief_key": brief_key,
        "fq_brief_key": fq_brief,
        "type": "开会话",
        "session": role,
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "refs": list(refs or []),
        "done_when": done_when,
        "title": title,
        "workdir": wd,
        "model": _model_for_role(config, role),
        "record": f"loop brief --action {action_key}",
        "then": note or "用 record 打印的简报全文开一个顶层会话，标题和工作目录如上",
    }
    lineage_round, _, _ = compute_branch_lineage(folded, unit_id, attempt)
    branch = default_work_branch(folded.issue, unit_id, lineage_round)
    if branch:
        act["branch"] = branch
    if batch_problems is not None:
        act["problems"] = list(batch_problems)
    return act


def _ask_action(
    folded: FoldedIssue,
    ask_key: str,
    unit_id: str,
    attempt: int | None,
    topic: str,
    options: list[str],
    recommendation: str,
    refs: list[str] | None = None,
    summary: str = "",
    pr: str | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    fq_ask = format_fq_key(ref, ask_key)
    action_key = f"ask:{ref}:{ask_key}"
    act: dict[str, Any] = {
        "key": action_key,
        "ask_key": fq_ask,
        "local_ask_key": ask_key,
        "fq_ask_key": fq_ask,
        "type": "记待您确认并敲搭档",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "topic": topic,
        "options": list(options),
        "recommendation": recommendation,
        "refs": list(refs or []),
        "summary": summary or topic,
        "record": f"loop record ask --action {action_key}",
        "then": f"记待您确认（{topic}）后敲搭档：{_format_bell_text(folded.issue['title'], unit_id, f'待您确认（{topic}）')}",
    }
    if pr is not None:
        act["pr"] = pr
    if head is not None:
        act["head"] = head
    return act


def _auto_confirm_action(
    folded: FoldedIssue,
    confirm_key: str,
    unit_id: str,
    attempt: int | None,
    refs: list[str],
    topic: str,
    pr: str | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"auto-confirm:{ref}:{confirm_key}"
    act: dict[str, Any] = {
        "key": action_key,
        "confirm_key": confirm_key,
        "type": "记确认（自动通过）",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "by": "偏好",
        "decision": "同意",
        "answer": "按个人偏好自动通过",
        "refs": list(refs),
        "topic": topic,
        "record": f"loop record confirm --action {action_key}",
        "then": f"路线中确认节点「{topic}」已关闭，按偏好记自动通过确认",
    }
    if pr is not None:
        act["pr"] = pr
    if head is not None:
        act["head"] = head
    return act


def _merge_action(
    folded: FoldedIssue,
    unit_id: str,
    attempt: int,
    refs: list[str],
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"merge:{ref}:{unit_id}#{attempt}"
    return {
        "key": action_key,
        "type": "合进基线",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "refs": list(refs),
        "record": f"loop merge --action {action_key}",
        "then": f"由调度执行 loop merge 将 {unit_id}#{attempt} PR 合进基线分支（算同一次 attempt）",
    }


def _bell_action(
    folded: FoldedIssue,
    action_key: str,
    to: str,
    unit_id: str,
    refs: list[str],
    message: str,
    attempt: int | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    bell_key = f"bell:{action_key}"
    return {
        "key": action_key,
        "bell_key": bell_key,
        "type": "记门铃并敲门铃",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": attempt,
        "to": to,
        "for": action_key,
        "refs": list(refs),
        "message": message,
        "bell_text": _format_bell_text(folded.issue["title"], unit_id, message),
        "record": f"loop record bell --action {action_key}",
        "then": f"先记门铃，再敲{to}：{_format_bell_text(folded.issue['title'], unit_id, message)}",
    }


def _stop_session_action(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    reason: str,
    trigger_refs: list[str] | None = None,
) -> dict[str, Any]:
    """5.2 I4 & task1-contract 3.1: 统一“结束会话”动作，由调度调 loop stop 执行。"""
    assert att.brief is not None
    ref = folded.ref
    bkey = att.brief["key"]
    fq_brief = format_fq_key(ref, bkey)
    action_key = f"stop:{ref}:{unit_id}#{att.attempt}"
    refs = [bkey]
    for r in trigger_refs or []:
        if r and r not in refs:
            refs.append(r)
    return {
        "key": action_key,
        "type": "结束会话",
        "issue": ref,
        "unit": unit_id,
        "stage": unit_id,
        "attempt": att.attempt,
        "brief_key": fq_brief,
        "local_brief_key": bkey,
        "fq_brief_key": fq_brief,
        "title": att.brief["title"],
        "refs": refs,
        "reason": reason or "调度结束会话",
        "record": f"loop stop --action {action_key}",
        "then": "调宿主结束该会话，查宿主状态确认已不在运行后运行 record 记下会话已结束",
    }


def _add_stop_fail_waiting(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    waiting: list[dict[str, Any]],
) -> None:
    if att.stop_fail_bell is None or att.stopped is not None:
        return
    fq_bell = format_fq_key(folded.ref, att.stop_fail_bell["key"])
    if not any(w.get("on") == "搭档" and w.get("ref") == fq_bell for w in waiting):
        waiting.append(
            {
                "issue": folded.ref,
                "unit": unit_id,
                "on": "搭档",
                "ref": fq_bell,
                "why": "宿主结束会话失败，等搭档处理",
            }
        )
    if att.brief is not None:
        if not any(w.get("on") == "会话" and w.get("brief") == att.brief["key"] for w in waiting):
            waiting.append(_session_waiting_item(folded, unit_id, att))


def _emit_or_wait_stop(
    folded: FoldedIssue,
    unit_id: str,
    att: UnitAttempt,
    reason: str,
    trigger_refs: list[str] | None,
    actions: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
) -> bool:
    """Emit `结束会话` action unless this attempt has an active `stop-fail` bell awaiting partner."""
    if att.stop_fail_bell is not None and att.stopped is None:
        _add_stop_fail_waiting(folded, unit_id, att, waiting)
        return False
    actions.append(_stop_session_action(folded, unit_id, att, reason=reason, trigger_refs=trigger_refs))
    return True


def _close_record_action(
    folded: FoldedIssue,
    result: str,
    reason: str,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"close:{ref}:{result}"
    return {
        "key": action_key,
        "type": "记收尾",
        "issue": ref,
        "result": result,
        "reason": reason,
        "refs": list(refs or []),
        "record": f"loop close --action {action_key}",
        "then": f"记收尾记录（{result}：{reason}），随后按表 A4 逐步收尾",
    }


def _close_step_action(
    folded: FoldedIssue,
    step: str,
    description: str,
    *,
    label_add: str | None = None,
    label_remove: str | None = None,
) -> dict[str, Any]:
    ref = folded.ref
    action_key = f"close-step:{ref}:{step}"
    return {
        "key": action_key,
        "type": "收尾步骤",
        "step": step,
        "issue": ref,
        "label_add": label_add,
        "label_remove": label_remove,
        "record": f"loop close --action {action_key}",
        "then": description,
    }


def _follow_stop_record_action(folded: FoldedIssue, group: Any, follow_brief_key: str) -> dict[str, Any]:
    ref = folded.ref
    next_n = len(folded.follows) + 1
    follow_key = f"follow:停:{next_n}"
    action_key = f"follow-stop-rec:{ref}:{follow_brief_key}"
    return {
        "key": action_key,
        "follow_key": follow_key,
        "type": "收尾步骤",
        "step": "follow_stop_record",
        "issue": ref,
        "group": group,
        "refs": [follow_brief_key] + ([folded.close["key"]] if folded.close else []),
        "record": f"loop record follow --action {action_key}",
        "then": "记跟进“停”记录",
    }


def _format_bell_text(issue_title: str, unit_id: str, event: str, url: str = "<记录链接>") -> str:
    if not issue_title:
        obj = "Loop"
    elif unit_id:
        obj = f"{issue_title}·{unit_id}"
    else:
        obj = issue_title
    if url:
        return f"【Loop】{obj}：{event}，见 {url}"
    return f"【Loop】{obj}：{event}"


# ---------------------------------------------------------------------------
# Handover Trigger & Table B Unit Evaluator
# ---------------------------------------------------------------------------

def _handover_trigger(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> tuple[str, str, list[str]] | None:
    """Detect if `att` has an active handover trigger (5.2 单元状态 & B1–B9 & P-1):
    0. 未合进基线的交付单元遇改设计重新确认通过 -> 旧尝试一律作废重开 (Opus Note 5)
    1. 上下文过长 (B4)
    2. 失联第 1 次 (B3, 非停妥确认)
    3. 裁决返工 / 改计划(按原计划返工或已生效新路线) / 超出授权(返工或已生效新路线) (B7 & Table C)
    4. 确认节点拒绝（承接除外）或回执提问 after_confirm=继续 (Table C)
    5. 合进基线第 1 次失败（自上次裁决以来）(B9)
    6. 被 I4 其他迁移停掉（已有停手门铃或已停妥，无交付），之后单元仍需继续（5.2 单元状态 换新·待开新）
    """
    # 0. P-1 (Opus Note 5): Unmerged delivery unit invalidated after confirmed design change -> void & reopen
    if is_attempt_invalidated_by_design(folded, unit_id, att):
        d_key = folded.design["key"] if folded.design else (att.brief["key"] if att.brief else f"brief:{unit_id}#{att.attempt}")
        extra_refs = [d_key]
        if 0 <= folded.design_confirmed_at_idx < len(folded.records):
            c_key = folded.records[folded.design_confirmed_at_idx]["key"]
            if c_key not in extra_refs:
                extra_refs.append(c_key)
        return d_key, "设计已变更并重新确认，旧未合入尝试作废重开", extra_refs

    valid_patrols = _valid_patrols_for_attempt(unit_id, att)

    # 1. 上下文过长 (B4)
    for p in valid_patrols:
        if p["finding"] == "上下文过长":
            return p["key"], "上下文过长换新", [p["key"]]

    # 2. 连续第 1 次失联 (B2 -> B1)
    lost_patrols = [p for p in valid_patrols if p["finding"] == "失联"]
    if lost_patrols and _consecutive_lost_streak(folded, unit_id) == 1:
        p = lost_patrols[-1]
        return p["key"], "失联第 1 次换新", [p["key"]]

    # 3. Ruling outcome=返工 / 重开跟进 / 改计划 / 超出授权 (B8 & Table C)
    ruling_info = _latest_ruling_for_parent(folded, unit_id, att.attempt)
    if ruling_info is not None:
        ru_id, ru_att_n, r_rec = ruling_info
        outcome = r_rec["outcome"]
        if outcome == "返工":
            return r_rec["key"], "裁决返工", [r_rec["key"]]
        if outcome == "重开跟进":
            return r_rec["key"], "裁决重开跟进", [r_rec["key"]]
        if outcome == "改计划":
            ask_key = f"ask:改计划:{ru_id}#{ru_att_n}"
            conf = folded.confirms_by_ask.get(ask_key)
            if conf is not None:
                choice = conf.get("choice")
                if choice == "按原计划返工":
                    return conf["key"], "用户选择按原计划返工", [r_rec["key"], conf["key"]]
                if choice == "按裁决改计划":
                    new_plan = folded.plan_referencing_ask(ask_key)
                    if new_plan is not None:
                        return new_plan["key"], "已按裁决改计划，重开单元", [new_plan["key"], r_rec["key"], conf["key"]]
        if outcome == "超出授权":
            ask_key = f"ask:待您裁决:{ru_id}#{ru_att_n}"
            conf = folded.confirms_by_ask.get(ask_key)
            if conf is not None:
                choice = conf.get("choice")
                if choice == "返工":
                    return conf["key"], "用户裁决返工", [r_rec["key"], conf["key"]]
                if choice == "重开跟进":
                    return conf["key"], "用户裁决重开跟进", [r_rec["key"], conf["key"]]
                if choice == "改计划":
                    new_plan = folded.plan_referencing_ask(ask_key)
                    if new_plan is not None:
                        return new_plan["key"], "已按用户裁决改计划，重开单元", [new_plan["key"], r_rec["key"], conf["key"]]

    # 4. Unit confirm nodes rejected (works for ALL completion bases including 放行!) or receipt question after_confirm=继续
    if not att.late_delivery:
        unit_asks = [
            a for a in att.asks.values()
            if not folded.is_ask_voided_by_redo(a) and not folded.is_merge_ask_superseded(a["key"])
        ]
        if unit_asks and all(a["key"] in folded.confirms_by_ask for a in unit_asks):
            basis_ref = [att.receipt["key"]] if att.receipt else ([att.brief["key"]] if att.brief else [])
            for node in unit_confirm_nodes(folded.plan, unit_id):
                if node == "承接":
                    continue
                if node == "合并进基线":
                    for ask_rec in att.merge_asks.values():
                        if folded.is_merge_ask_superseded(ask_rec["key"]):
                            continue
                        conf = folded.confirms_by_ask.get(ask_rec["key"])
                        if conf and conf.get("decision") == "拒绝":
                            return conf["key"], "合并进基线被拒绝，换新重做", basis_ref + [conf["key"]]
                    continue
                ask_key = f"ask:{node}:{unit_id}#{att.attempt}"
                conf = folded.confirms_by_ask.get(ask_key)
                if conf and conf.get("decision") == "拒绝":
                    return conf["key"], f"{node}被拒绝，换新重做", basis_ref + [conf["key"]]
            if att.receipt is not None and att.receipt["status"] == "待确认" and att.receipt.get("after_confirm") == "继续":
                q_ask_key = f"ask:回执提问:{unit_id}#{att.attempt}"
                q_conf = folded.confirms_by_ask.get(q_ask_key)
                if q_conf is not None:
                    return q_conf["key"], "回执提问已答（after_confirm=继续）", [att.receipt["key"], q_conf["key"]]

    # 5. Merge failure 1st time since last ruling (B10)
    if att.merge_failure is not None:
        failures = _merge_failures_since_last_ruling(folded, unit_id)
        if len(failures) == 1 and failures[0][1]["key"] == att.merge_failure["key"]:
            mf = att.merge_failure
            return mf["key"], f"合进基线失败（{mf['reason']}），返工重开", [mf["key"]]

    # 6. Stopped by other I4 migrations (e.g., A1 voided / A2 reopened / design reconfirm / stop-fail resolved) and unit continues
    # Exclude attempts that already have a ruling unit, or need B2 (2nd+ lost) / B4 (2nd drift) / B5 (review_limit).
    drift_patrols = [p for p in valid_patrols if p["finding"] in {"偏离", "轮数过多"}]
    has_or_needs_ruling = (
        ruling_info is not None
        or len(drift_patrols) >= 2
        or review_limit_exceeded(folded.plan, att)
    )
    if (not _unit_has_delivery(unit_id, att) or att.late_delivery) and att.brief is not None and not has_or_needs_ruling:
        if not lost_patrols and att.stopped is not None:
            return att.stopped["key"], "旧会话已结束，重开接手", [att.stopped["key"]]

    return None


def _evaluate_standalone_ruling_outcome(
    folded: FoldedIssue,
    ru_id: str,
    ru_att: UnitAttempt,
    *,
    in_retro: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate B7/B10/Table C for problem-triggered (`裁决:problem:...`) and unrecognized (`裁决:认不出:...`) rulings."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    r_rec = ru_att.ruling
    if r_rec is None or ru_att.late_delivery:
        return actions, waiting

    policy = ruling_policy_for_unit(folded, ru_id)
    outcome = r_rec["outcome"]
    if outcome != "超出授权":
        # 问题分诊 already folded into folded.problems during fold_issue
        return actions, waiting

    ask_key = f"ask:待您裁决:{ru_id}#{ru_att.attempt}"
    if ask_key not in folded.asks:
        rec_choice = r_rec.get("recommendation") if r_rec.get("recommendation") in policy["ask_options"] else policy["ask_options"][0]
        actions.append(
            _ask_action(
                folded,
                ask_key=ask_key,
                unit_id=ru_id,
                attempt=ru_att.attempt,
                topic="待您裁决",
                options=policy["ask_options"],
                recommendation=rec_choice,
                refs=[r_rec["key"]],
                summary=r_rec["instructions"],
            )
        )
        return actions, waiting

    conf = folded.confirms_by_ask.get(ask_key)
    if conf is None:
        waiting.append({"issue": ref, "unit": ru_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
        return actions, waiting

    choice = conf.get("choice")
    if policy["category"] == "problem":
        if choice in {"修", "不修"}:
            # Already folded into folded.problems; D6/D7 handles next step
            return actions, waiting
        if choice == "回需求规划":
            # Waiting for partner to record new plan with refs=[ask_key] and redo incl. 2 & 4
            waiting.append(
                {
                    "issue": ref,
                    "unit": ru_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, conf["key"]),
                    "why": f"等待搭档记新路线（refs 需指向 {ask_key}，redo 至少含 2 和 4）",
                }
            )
            return actions, waiting
        if choice == "收尾（暂停）":
            if not in_retro:
                actions.append(_close_record_action(folded, "暂停", "问题裁决超出授权，用户选择暂停收尾", refs=[conf["key"]]))
            return actions, waiting
        if choice == "收尾（放弃）":
            if not in_retro:
                actions.append(_close_record_action(folded, "放弃", "问题裁决超出授权，用户选择放弃收尾", refs=[conf["key"]]))
            return actions, waiting

    elif policy["category"] == "unrecognized":
        if choice == "交搭档处理":
            waiting.append(
                {
                    "issue": ref,
                    "unit": ru_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, conf["key"]),
                    "why": "认不出状态已交搭档处理，等待搭档记新记录",
                }
            )
            return actions, waiting
        if choice == "收尾（暂停）":
            if not in_retro:
                actions.append(_close_record_action(folded, "暂停", "认不出状态裁决，用户选择暂停收尾", refs=[conf["key"]]))
            return actions, waiting
        if choice == "收尾（放弃）":
            if not in_retro:
                actions.append(_close_record_action(folded, "放弃", "认不出状态裁决，用户选择放弃收尾", refs=[conf["key"]]))
            return actions, waiting

    return actions, waiting


def _evaluate_unit(
    folded: FoldedIssue,
    config: dict[str, Any],
    unit_id: str,
    *,
    paused: bool,
    spawned_ruling_units: list[tuple[str, str]],
    in_retro: bool = False,
    host_sessions: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate a single work unit strictly following 5.2 Table B (B1–B14) & Table C (R5)."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    # Follow unit special handling
    if unit_id == "跟进":
        running_follow = _running_follow_attempt(folded)
        if _follow_needs_stop_session(folded) and running_follow is not None and running_follow.brief is not None:
            toggle = folded.latest_follow_toggle()
            stop_refs = [toggle["key"]] if toggle else []
            _emit_or_wait_stop(
                folded,
                "跟进",
                running_follow,
                reason="跟进已停，结束跟进会话",
                trigger_refs=stop_refs,
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        if paused:
            if running_follow is not None:
                ho = _handover_trigger(folded, "跟进", running_follow)
                if ho is not None:
                    tkey, reason, _ = ho
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason=f"{reason}，结束旧会话",
                        trigger_refs=[tkey],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                valid_fp = _valid_patrols_for_attempt("跟进", running_follow)
                lost_f = [p for p in valid_fp if p["finding"] == "失联"]
                if lost_f:
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason="巡检报失联，结束跟进会话确认已退出",
                        trigger_refs=[lost_f[-1]["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                drift_f = [p for p in valid_fp if p["finding"] in {"偏离", "轮数过多"}]
                if len(drift_f) >= 2:
                    _emit_or_wait_stop(
                        folded,
                        "跟进",
                        running_follow,
                        reason=f"跟进会话{drift_f[-1]['finding']}第 {len(drift_f)} 次，结束会话",
                        trigger_refs=[drift_f[-1]["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
            return actions, waiting

    # Standalone ruling units (problem-triggered / unrecognized) with delivered ruling -> B7/B10/Table C
    if unit_id.startswith("裁决:") and _ruling_unit_parent(folded, unit_id) is None:
        att_ru = folded.effective_latest_attempt(unit_id)
        if att_ru is not None and att_ru.ruling is not None and not att_ru.late_delivery:
            if att_ru.stopped is None:
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att_ru,
                    reason="裁决会话已交回，先结束宿主会话再推进",
                    trigger_refs=[att_ru.ruling["key"]],
                    actions=actions,
                    waiting=waiting,
                )
                return actions, waiting
            return _evaluate_standalone_ruling_outcome(folded, unit_id, att_ru, in_retro=in_retro)

    # B12: Done
    if is_unit_done(folded, unit_id):
        return actions, waiting

    # B14: Pending open
    if is_unit_pending_open(folded, unit_id):
        if paused:
            return actions, waiting
        if is_stage_unit(unit_id):
            return actions, waiting
        next_att = folded.max_attempt_num(unit_id) + 1
        open_refs: list[str] = []
        reason_label = ""
        if is_fix_batch_unit(unit_id):
            pids = _batch_problems_for_unit(folded, unit_id)
            open_refs = [folded.problems[p].latest_record["key"] for p in pids if p in folded.problems]
        elif unit_id.startswith("裁决:"):
            trigger = unit_id.split("裁决:", 1)[1]
            if not trigger.startswith("认不出:"):
                m_unf = UNFIXED_PROBLEM_TRIGGER_RE.match(trigger)
                open_refs = [m_unf.group(1)] if m_unf else [trigger]
            for ru_id, r_lbl in spawned_ruling_units:
                if ru_id == unit_id:
                    reason_label = r_lbl
                    break
        elif unit_id == "跟进":
            toggle = folded.latest_follow_toggle()
            if toggle:
                open_refs = [toggle["key"]]
        actions.append(_open_unit_action(folded, config, unit_id, next_att, refs=open_refs, reason_label=reason_label))
        return actions, waiting

    att = folded.effective_latest_attempt(unit_id)
    if att is None:
        return actions, waiting

    next_att = folded.max_attempt_num(unit_id) + 1
    running_now = is_session_running(unit_id, att)
    unstopped_now = is_session_unstopped(unit_id, att)

    # R5-H2: Delivered non-follow session MUST be stopped before any further progression
    if is_delivered_unstopped(unit_id, att):
        dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
        _emit_or_wait_stop(
            folded,
            unit_id,
            att,
            reason="会话已交回，先结束宿主会话再推进",
            trigger_refs=[dkey] if dkey else [],
            actions=actions,
            waiting=waiting,
        )
        return actions, waiting

    # B1: Handover (换新: 旧会话还在跑 -> 结束会话；旧会话已结束 -> 开 attempt+1)
    ho = _handover_trigger(folded, unit_id, att)
    if ho is not None:
        tkey, reason, extra_refs = ho
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"{reason}，结束旧会话",
                trigger_refs=[tkey],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        if paused:
            return actions, waiting
        actions.append(
            _open_unit_action(
                folded,
                config,
                unit_id,
                next_att,
                refs=extra_refs,
                note=f"{reason}，用 record 打印的简报全文开 attempt={next_att} 接手",
            )
        )
        return actions, waiting

    valid_patrols = _valid_patrols_for_attempt(unit_id, att)
    lost_patrols = [p for p in valid_patrols if p["finding"] == "失联"]
    drift_patrols = [p for p in valid_patrols if p["finding"] in {"偏离", "轮数过多"}]
    rev_exceeded = review_limit_exceeded(folded.plan, att)

    # Paused mode (Table A8 & R5-S2): no new sessions/asks; STILL stop lost / 2nd-drift / review-locked sessions!
    if paused:
        if unstopped_now:
            if lost_patrols:
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason="巡检报失联，结束会话确认已退出",
                    trigger_refs=[lost_patrols[-1]["key"]],
                    actions=actions,
                    waiting=waiting,
                )
            elif len(drift_patrols) >= 2:
                latest_p = drift_patrols[-1]
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason=f"{latest_p['finding']}第 {len(drift_patrols)} 次，结束会话",
                    trigger_refs=[latest_p["key"]],
                    actions=actions,
                    waiting=waiting,
                )
            elif rev_exceeded:
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason=f"{unit_id}#{att.attempt} 评审已到上限仍未通过，结束会话",
                    trigger_refs=[_review_limit_trigger_key(folded.plan, att)],
                    actions=actions,
                    waiting=waiting,
                )
        return actions, waiting

    # B2 (连续第 2 次起失联): 先按 I4 结束会话记 stopped，再开裁决单元（或裁决单元自身敲搭档）
    lost_streak = _consecutive_lost_streak(folded, unit_id)
    if lost_patrols and lost_streak >= 2:
        p = lost_patrols[-1]
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"连续第 {lost_streak} 次失联，先结束会话确认已退出",
                trigger_refs=[p["key"]],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        if unit_id.startswith("裁决:"):
            act_key = f"ruling-lost:{ref}:{p['key']}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": f"裁决单元连续第 {lost_streak} 次失联，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=unit_id,
                        attempt=att.attempt,
                        refs=[p["key"]],
                        message=f"裁决单元 {unit_id} 连续第 {lost_streak} 次失联，请搭档介入",
                    )
                )
            return actions, waiting
        ru_id = f"裁决:{p['key']}"
        if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is None and _latest_ruling_for_parent(folded, unit_id, att.attempt) is None:
            spawned_ruling_units.append((ru_id, f"{unit_id} 连续失联第 {lost_streak} 次"))
            return actions, waiting

    # R5-S2 priority: Forced stop (review_limit_locked or 2nd+ drift) ALWAYS precedes 1st-drift patrol-warn bell!
    ruling_info = _latest_ruling_for_parent(folded, unit_id, att.attempt)
    if rev_exceeded and ruling_info is None and unstopped_now:
        trigger_key = att.receipt["key"] if (att.receipt is not None and not att.late_delivery) else _review_limit_trigger_key(folded.plan, att)
        _emit_or_wait_stop(
            folded,
            unit_id,
            att,
            reason=f"{unit_id}#{att.attempt} 评审已到上限仍未通过，需转裁决，先结束会话",
            trigger_refs=[trigger_key],
            actions=actions,
            waiting=waiting,
        )
        return actions, waiting

    # B4: 偏离 / 轮数过多（合在一起按同一 attempt 累计; 第 2 次先按 I4 结束会话记 stopped，再开裁决）
    if drift_patrols:
        total_drift = len(drift_patrols)
        latest_p = drift_patrols[-1]
        if total_drift == 1:
            warn_key = f"patrol-warn:{ref}:{latest_p['key']}"
            if not folded.has_bell_for(warn_key):
                target_title = att.brief["title"] if att.brief else session_title(folded.issue["title"], unit_id, att.attempt)
                actions.append(
                    _bell_action(
                        folded,
                        action_key=warn_key,
                        to=target_title,
                        unit_id=unit_id,
                        attempt=att.attempt,
                        refs=[latest_p["key"]],
                        message=f"巡检提醒（{latest_p['finding']}）：{latest_p['evidence']}",
                    )
                )
                return actions, waiting
        else:
            if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is None and ruling_info is None:
                if unstopped_now:
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason=f"{latest_p['finding']}第 {total_drift} 次，需转裁决，先结束会话",
                        trigger_refs=[latest_p["key"]],
                        actions=actions,
                        waiting=waiting,
                    )
                    return actions, waiting
                ru_id = f"裁决:{latest_p['key']}"
                spawned_ruling_units.append((ru_id, f"{unit_id}#{att.attempt} {latest_p['finding']}第 {total_drift} 次"))
                return actions, waiting

    # B8: Attached ruling unit delivered a ruling (改计划 / 超出授权; 返工/重开跟进 handled above, 放行 flows into B9/B10!)
    if ruling_info is not None:
        ru_id, ru_att_n, r_rec = ruling_info
        outcome = r_rec["outcome"]
        if outcome == "改计划":
            ask_key = f"ask:改计划:{ru_id}#{ru_att_n}"
            if ask_key not in folded.asks:
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=unit_id,
                        attempt=att.attempt,
                        topic="改计划",
                        options=["按裁决改计划", "按原计划返工", "收尾（暂停）", "收尾（放弃）"],
                        recommendation="按裁决改计划",
                        refs=[r_rec["key"]],
                        summary=r_rec["instructions"],
                    )
                )
                return actions, waiting
            conf = folded.confirms_by_ask.get(ask_key)
            if conf is None:
                waiting.append({"issue": ref, "unit": unit_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                return actions, waiting
            choice = conf.get("choice")
            if choice == "按裁决改计划":
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, conf["key"]),
                        "why": f"等待搭档记新路线（refs 需指向 {ask_key}）",
                    }
                )
                return actions, waiting
            if choice == "收尾（暂停）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "暂停", "用户对改计划裁决选择暂停收尾", refs=[conf["key"]]))
                return actions, waiting
            if choice == "收尾（放弃）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "放弃", "用户对改计划裁决选择放弃收尾", refs=[conf["key"]]))
                return actions, waiting

        if outcome == "超出授权":
            ask_key = f"ask:待您裁决:{ru_id}#{ru_att_n}"
            policy = ruling_policy_for_unit(folded, ru_id)
            if ask_key not in folded.asks:
                rec_choice = r_rec.get("recommendation") if r_rec.get("recommendation") in policy["ask_options"] else policy["ask_options"][0]
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=ru_id,
                        attempt=ru_att_n,
                        topic="待您裁决",
                        options=policy["ask_options"],
                        recommendation=rec_choice,
                        refs=[r_rec["key"]],
                        summary=r_rec["instructions"],
                    )
                )
                return actions, waiting
            conf = folded.confirms_by_ask.get(ask_key)
            if conf is None:
                waiting.append({"issue": ref, "unit": unit_id, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                return actions, waiting
            choice = conf.get("choice")
            if unit_id == "跟进" and choice == "停跟":
                # R5-S2 (exhaustive livelock fix): If latest_follow_toggle() is ALREADY "停", do NOT re-emit follow-stop-rec!
                toggle = folded.latest_follow_toggle()
                if not (toggle and toggle["action"] == "停"):
                    grp = toggle.get("group", "") if toggle else ""
                    bkey = att.brief["key"] if att.brief else f"brief:跟进#{att.attempt}"
                    act = _follow_stop_record_action(folded, grp, bkey)
                    act["refs"] = [conf["key"], bkey]
                    actions.append(act)
                return actions, waiting
            if choice == "改计划":
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, conf["key"]),
                        "why": f"等待搭档记新路线（refs 需指向 {ask_key}）",
                    }
                )
                return actions, waiting
            if choice == "收尾（暂停）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "暂停", "用户对超出授权裁决选择暂停收尾", refs=[conf["key"]]))
                return actions, waiting
            if choice == "收尾（放弃）":
                if not in_retro and unit_id != "6":
                    actions.append(_close_record_action(folded, "放弃", "用户对超出授权裁决选择放弃收尾", refs=[conf["key"]]))
                return actions, waiting
            # Note: choice == "放行" falls through into B9/B10 below (I2)!

    # If a ruling unit for this (unit_id, att.attempt) is already open/running, wait for it
    if _pending_ruling_unit_for_parent(folded, unit_id, att.attempt) is not None:
        return actions, waiting

    # B10 (2nd+ merge failure since last ruling -> open ruling unit 裁决:<merge_fail_key>)
    if att.merge_failure is not None:
        failures = _merge_failures_since_last_ruling(folded, unit_id)
        if len(failures) >= 2 and ruling_info is None:
            mf = att.merge_failure
            ru_id = f"裁决:{mf['key']}"
            spawned_ruling_units.append((ru_id, f"{unit_id} 合并失败第 {len(failures)} 次（{mf['reason']}）"))
            return actions, waiting

    # B5: 交回·卡住；或评审记录已到上限仍未通过（不论回执怎么写）；且还没有它的裁决单元
    # 会话还在跑（跑中到评审上限）-> 先按 I4 结束会话记 stopped，再开裁决单元
    is_stuck = att.receipt is not None and not att.late_delivery and att.receipt["status"] == "卡住"
    if (is_stuck or rev_exceeded) and ruling_info is None:
        trigger_key = att.receipt["key"] if (att.receipt is not None and not att.late_delivery) else _review_limit_trigger_key(folded.plan, att)
        if unstopped_now:
            _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=f"{unit_id}#{att.attempt} 评审已到上限仍未通过，需转裁决，先结束会话",
                trigger_refs=[trigger_key],
                actions=actions,
                waiting=waiting,
            )
            return actions, waiting
        ru_id = f"裁决:{trigger_key}"
        reason_lbl = (
            f"{unit_id}#{att.attempt} 卡住（{att.receipt.get('reason', '')}）"
            if is_stuck
            else f"{unit_id}#{att.attempt} 评审超上限"
        )
        spawned_ruling_units.append((ru_id, reason_lbl))
        return actions, waiting

    # B13: Stage 4 需要修复或复测（result=有问题，或用户验收新增问题 / 修复批次待复测）-> 交给主线 D6/D7
    if unit_id == "4" and _stage4_needs_fix_or_retest(folded, att) and _completion_basis_info(folded, unit_id, att) is None:
        return actions, waiting

    # B9: 有完成依据但确认节点还有没过的；或交回·待确认且带提问
    basis = _completion_basis_info(folded, unit_id, att)
    basis_idx = folded.record_index.get(basis[1], -1) if basis is not None else -1
    eff_plan = folded.plan_effective_at(basis_idx) if basis_idx >= 0 else folded.plan
    has_pending_receipt_q = (
        att.receipt is not None
        and not att.late_delivery
        and att.receipt["status"] == "待确认"
        and f"ask:回执提问:{unit_id}#{att.attempt}" not in folded.asks
    )
    need_unit_nodes = basis is not None or (
        att.receipt is not None
        and not att.late_delivery
        and att.receipt["status"] == "待确认"
        and att.receipt.get("after_confirm") == "完成"
        and _brief_checks_all_ok(att)
        and not rev_exceeded
        and not _latest_review_has_blocking(att)
        and not (unit_id == "4" and (att.receipt.get("result") == "有问题" or bool(folded.pending_problems())))
    )

    if need_unit_nodes or (att.receipt is not None and not att.late_delivery and att.receipt["status"] == "待确认"):
        b9_actions: list[dict[str, Any]] = []
        basis_ref = basis[1] if basis is not None else (att.receipt["key"] if att.receipt else (att.brief["key"] if att.brief else ""))
        ua_key = f"{unit_id}#{att.attempt}"
        if need_unit_nodes:
            for node in unit_confirm_nodes(eff_plan, unit_id):
                if node == "合并进基线":
                    if _valid_merge_confirm_for_attempt(folded, unit_id, att, eff_plan) is not None:
                        continue
                    pr_info = (folded.issue.get("prs") or {}).get(ua_key)
                    if not (isinstance(pr_info, dict) and pr_info.get("pr") and pr_info.get("head")):
                        # 5.2 B9 (rev 1134 R4): 平台上查不到这次 attempt 的 PR 时，不问合并进基线确认，直接交 B10 按“找不到 PR”合并失败处理
                        continue
                    pr_id = str(pr_info["pr"])
                    head_full = str(pr_info["head"])
                    ptok = pr_token(pr_id)
                    h8 = head_full[:8]
                    if is_confirm_node_off(eff_plan, "合并进基线"):
                        b9_actions.append(
                            _auto_confirm_action(
                                folded,
                                confirm_key=f"confirm:自动:合并进基线:{ua_key}:{ptok}:{h8}",
                                unit_id=unit_id,
                                attempt=att.attempt,
                                refs=[basis_ref] if basis_ref else [],
                                topic="合并进基线",
                                pr=pr_id,
                                head=head_full,
                            )
                        )
                    else:
                        ask_key = f"ask:合并进基线:{ua_key}:{ptok}:{h8}"
                        if ask_key not in folded.asks:
                            b9_actions.append(
                                _ask_action(
                                    folded,
                                    ask_key=ask_key,
                                    unit_id=unit_id,
                                    attempt=att.attempt,
                                    topic="合并进基线",
                                    options=[],
                                    recommendation="同意",
                                    refs=[basis_ref] if basis_ref else [],
                                    summary=f"请确认单元 {unit_id} 的「合并进基线」节点（{pr_id} @ {h8}）",
                                    pr=pr_id,
                                    head=head_full,
                                )
                            )
                    continue
                if node in att.auto_confirms and is_confirm_node_off(eff_plan, node):
                    continue
                ask_key = f"ask:{node}:{ua_key}"
                if ask_key in folded.asks:
                    continue
                if is_confirm_node_off(eff_plan, node):
                    b9_actions.append(
                        _auto_confirm_action(
                            folded,
                            confirm_key=f"confirm:自动:{node}:{ua_key}",
                            unit_id=unit_id,
                            attempt=att.attempt,
                            refs=[basis_ref] if basis_ref else [],
                            topic=node,
                        )
                    )
                else:
                    b9_actions.append(
                        _ask_action(
                            folded,
                            ask_key=ask_key,
                            unit_id=unit_id,
                            attempt=att.attempt,
                            topic=node,
                            options=[],
                            recommendation="同意",
                            refs=[basis_ref] if basis_ref else [],
                            summary=f"请确认单元 {unit_id} 的「{node}」节点",
                        )
                    )
        if has_pending_receipt_q and att.receipt is not None:
            q_ask_key = f"ask:回执提问:{ua_key}"
            opts = list(att.receipt.get("options") or [])
            b9_actions.append(
                _ask_action(
                    folded,
                    ask_key=q_ask_key,
                    unit_id=unit_id,
                    attempt=att.attempt,
                    topic="回执提问",
                    options=opts,
                    recommendation=opts[0] if opts else "",
                    refs=[att.receipt["key"]],
                    summary=att.receipt.get("question") or "请确认回执提问",
                )
            )
        if b9_actions:
            actions.extend(b9_actions)
            return actions, waiting

        # B11: 有未答的待您确认（排除已被新 head 取代的旧合并确认 ask）
        unanswered_unit_asks = [
            a
            for a in att.asks.values()
            if a["key"] not in folded.confirms_by_ask
            and not folded.is_ask_voided_by_redo(a)
            and not folded.is_merge_ask_superseded(a["key"])
        ]
        if unanswered_unit_asks:
            for a in unanswered_unit_asks:
                waiting.append(
                    {
                        "issue": ref,
                        "unit": unit_id,
                        "on": "用户",
                        "ref": format_fq_key(ref, a["key"]),
                        "ask": a["key"],
                    }
                )
            return actions, waiting

        # B12: 待您确认都答了 -> Table C 出口（承接拒绝 -> 记收尾 放弃/不承接）
        if unit_id == "1":
            intake_ask_key = f"ask:承接:1#{att.attempt}"
            intake_conf = folded.confirms_by_ask.get(intake_ask_key)
            if intake_conf and intake_conf.get("decision") == "拒绝":
                actions.append(_close_record_action(folded, "放弃", "不承接", refs=[intake_conf["key"]]))
                return actions, waiting

    # B10: 交付小阶段或修复单元：有完成依据，确认节点都过了，PR 还没合进基线；
    # 或平台上查不到这次 attempt 的 PR（rev 1134 B9：跳过合并确认直接按 B10 记“找不到 PR”失败）；
    # 或确认后新增阻塞评审（R4-N5 / 5.10 ④：由 loop merge 记“评审仍有阻塞”）。
    ua_key_b10 = f"{unit_id}#{att.attempt}"
    pr_info_b10 = (folded.issue.get("prs") or {}).get(ua_key_b10)
    pr_missing_b10 = not (isinstance(pr_info_b10, dict) and pr_info_b10.get("pr") and pr_info_b10.get("head"))
    post_confirm_blocking_merge = (
        is_merge_unit(unit_id)
        and basis is None
        and att.receipt is not None
        and not att.late_delivery
        and att.receipt["status"] == "完成"
        and _latest_review_has_blocking(att)
        and not rev_exceeded
        and _valid_merge_confirm_for_attempt(folded, unit_id, att, folded.plan) is not None
    )
    if (
        is_merge_unit(unit_id)
        and (
            (basis is not None and (_all_confirm_nodes_approved(folded, unit_id, att, eff_plan) or pr_missing_b10))
            or post_confirm_blocking_merge
        )
        and _merged_pr_order(folded, unit_id, att) is None
        and att.merge_failure is None
    ):
        rec_bell = _unresolved_reconcile_bell(folded)
        if rec_bell is not None:
            waiting.append(
                {
                    "issue": ref,
                    "unit": unit_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, rec_bell["key"]),
                    "why": "本机写入日志对账不符，已敲搭档",
                }
            )
            return actions, waiting
        b_ref = basis[1] if basis is not None else (att.receipt["key"] if att.receipt else f"brief:{unit_id}#{att.attempt}")
        actions.append(_merge_action(folded, unit_id, att.attempt, refs=[b_ref]))
        return actions, waiting

    # B15: 在跑 -> 等会话（或 R5-H3 宿主缺失/退出 -> 等巡检）
    if running_now:
        waiting.append(_session_waiting_item(folded, unit_id, att, host_sessions=host_sessions))
        return actions, waiting

    # Fallback: valid records but unrecognized unit state -> 裁决:认不出:<8-char-hash> (5.2, no '/')
    digest = hashlib.sha256(f"{unit_id}#{att.attempt}:{att.receipt}:{att.ruling}:{att.merge_failure}".encode("utf-8")).hexdigest()[:8]
    ru_id = f"裁决:认不出:{digest}"
    existing_ru = folded.effective_latest_attempt(ru_id)
    if existing_ru is None:
        spawned_ruling_units.append((ru_id, f"认不出 {unit_id}#{att.attempt}"))
    return actions, waiting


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


def _dispatch_pending_problems_d6(
    folded: FoldedIssue,
    config: dict[str, Any],
    spawned_ruling_units: list[tuple[str, str]],
    *,
    ask_unit: str = "4",
    ask_attempt: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """D6 ①②③ shared by stage 4 and no-stage-4 R5-R9 fix loop. Returns (actions, waiting, handled)."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    sorted_pids = sorted(folded.problems.keys(), key=_pid_sort_key)

    # D6 ①: 有争议或连续两批没修好的问题 -> 按 pid 顺序取第一个，一次只开一个裁决单元
    ruling_candidates: list[tuple[str, str, str]] = []
    for pid in sorted_pids:
        prob = folded.problems[pid]
        if prob.state == "关闭":
            continue
        if prob.triage == "有争议":
            ruling_candidates.append((pid, f"裁决:{prob.latest_record['key']}", f"问题 {pid} 分诊争议"))
        elif prob.triage == "修" and prob.state == "待修" and prob.unfixed_streak >= 2 and prob.unfixed_trigger_receipt:
            ruling_candidates.append(
                (pid, f"裁决:{prob.unfixed_trigger_receipt}:{pid}", f"问题 {pid} 连续两批没修好")
            )
    if ruling_candidates:
        _, ru_id, r_lbl = ruling_candidates[0]
        spawned_ruling_units.append((ru_id, r_lbl))
        return actions, waiting, True

    # D6 ②: 改设计的问题 -> 记待您确认“改设计”，可以一次问多个，等全部答完
    redesign_pids = [
        pid
        for pid in sorted_pids
        if folded.problems[pid].state != "关闭" and folded.problems[pid].triage == "改设计"
    ]
    if redesign_pids:
        for pid in redesign_pids:
            prob = folded.problems[pid]
            ask_key = f"ask:改设计:{prob.latest_record['key']}"
            if ask_key not in folded.asks:
                actions.append(
                    _ask_action(
                        folded,
                        ask_key=ask_key,
                        unit_id=ask_unit,
                        attempt=ask_attempt,
                        topic="改设计",
                        options=["回需求规划", "改为修", "不修"],
                        recommendation="回需求规划",
                        refs=[prob.latest_record["key"]],
                        summary=f"问题 {pid} 需要改设计，请确认处理方式",
                    )
                )
            else:
                conf = folded.confirms_by_ask.get(ask_key)
                if conf is None:
                    waiting.append({"issue": ref, "unit": ask_unit, "on": "用户", "ref": format_fq_key(ref, ask_key), "ask": ask_key})
                elif conf.get("choice") == "回需求规划":
                    waiting.append(
                        {
                            "issue": ref,
                            "unit": ask_unit,
                            "on": "搭档",
                            "ref": format_fq_key(ref, conf["key"]),
                            "why": f"等待搭档记新路线（refs 需指向 {ask_key}，redo 至少含 2 和 4）",
                        }
                    )
        return actions, waiting, True

    # D6 ③: 以上都没有了，待修清单不为空 -> 开修复单元 3.修-B<k>，清单是此刻全部待修问题
    todo_pids = [
        pid
        for pid in sorted_pids
        if folded.problems[pid].state != "关闭"
        and folded.problems[pid].triage == "修"
        and folded.problems[pid].state == "待修"
    ]
    if todo_pids:
        next_k = max_fix_batch_num(folded) + 1
        batch_uid = f"3.修-B{next_k}"
        todo_refs = [folded.problems[pid].latest_record["key"] for pid in todo_pids]
        actions.append(
            _open_unit_action(
                folded,
                config,
                batch_uid,
                1,
                refs=todo_refs,
                problems=todo_pids,
            )
        )
        return actions, waiting, True

    return actions, waiting, False


# ---------------------------------------------------------------------------
# Table D: Mainline Evaluator (for lifecycle == 在跑)
# ---------------------------------------------------------------------------

def _evaluate_mainline(
    folded: FoldedIssue,
    config: dict[str, Any],
    spawned_ruling_units: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """5.2 Table D (D1–D7) for an issue in lifecycle '在跑'."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    plan_stage_ids = {str(s.get("id", "")) for s in (folded.plan.get("stages") or [])} if folded.plan else set()
    has_stage4 = "4" in plan_stage_ids

    # R5-R9 (plan without stage 4): If unfinished fix batch or pending problems exist, resolve via 3.修-B<k> first!
    if not has_stage4:
        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting
        if folded.pending_problems():
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(folded, config, spawned_ruling_units, ask_unit="", ask_attempt=None)
            if handled:
                return a_d6, w_d6

    st_obj = current_stage_obj(folded)

    # D1: 路线里的阶段全部做完（路线里有 3 及之后的内容；交付小阶段都已合进基线）
    if st_obj is None:
        if plan_has_stage3_or_later(folded.plan):
            rec_bell = _unresolved_reconcile_bell(folded)
            if rec_bell is not None:
                waiting.append(
                    {
                        "issue": ref,
                        "on": "搭档",
                        "ref": format_fq_key(ref, rec_bell["key"]),
                        "why": "本机写入日志对账不符，已敲搭档",
                    }
                )
                return actions, waiting
            actions.append(_close_record_action(folded, "完成", "路线里的阶段全部做完"))
            return actions, waiting
        plan_key = folded.plan["key"] if folded.plan else "plan"
        act_key = f"plan-incomplete:{ref}:{plan_key}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "路线缺少阶段 3 及之后内容，已敲搭档",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[plan_key],
                    message="路线里没有阶段 3 及之后的内容，请搭档补充新版路线",
                )
            )
        return actions, waiting

    st_id = st_obj["id"]
    att = folded.effective_latest_attempt(st_id)

    # D6 & D7: 当前阶段是 4，需要修复或复测 (R4-S2 批量修 & R4-S3 串行裁决再修 & R5-R9 用户验收问题)
    if st_id == "4" and _stage4_needs_fix_or_retest(folded, att) and not is_unit_done(folded, "4"):
        assert att is not None and att.receipt is not None

        # If a fix batch unit is already open and unfinished (after redo cutoff), let Table B finish it first.
        for uid in sorted(folded.unit_attempts.keys()):
            if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
                return actions, waiting

        sorted_pids = sorted(folded.problems.keys(), key=_pid_sort_key)

        # 5.2 D6/D7 (rev 1134): 这次环境验证回执之后已有修复批次做完 -> 直接进 D7 复测（没修好的问题和复测新发现的问题一起进下一批）
        r4_order = folded.record_order(att.receipt["key"])
        fix_done_after = _has_fix_batch_done_after(folded, r4_order)

        if not fix_done_after:
            a_d6, w_d6, handled = _dispatch_pending_problems_d6(
                folded, config, spawned_ruling_units, ask_unit="4", ask_attempt=att.attempt
            )
            if handled:
                return a_d6, w_d6

        # D7: 阶段 4 有问题，且这次回执之后已有修复批次做完，或已没有待修、有争议、改设计的问题
        triage_changed_after = any(p.last_triage_change_order > r4_order for p in folded.problems.values())

        if fix_done_after or triage_changed_after:
            next_att = folded.max_attempt_num("4") + 1
            retest_refs = [att.receipt["key"]] + [
                folded.problems[pid].latest_record["key"] for pid in sorted_pids
            ]
            actions.append(
                _open_unit_action(
                    folded,
                    config,
                    "4",
                    next_att,
                    refs=retest_refs,
                    note="修复批次或分诊已完成，开环境验证 attempt+1（复测）",
                )
            )
            return actions, waiting

        fail_ask_key = f"ask:验证未过:{att.receipt['key']}"
        if fail_ask_key not in folded.asks:
            actions.append(
                _ask_action(
                    folded,
                    ask_key=fail_ask_key,
                    unit_id="4",
                    attempt=att.attempt,
                    topic="环境验证未过",
                    options=["放行", "收尾（暂停）", "收尾（放弃）"],
                    recommendation="收尾（暂停）",
                    refs=[att.receipt["key"]],
                    summary="环境验证未过且无新修复或分诊变化，请决定放行或收尾",
                )
            )
            return actions, waiting
        conf = folded.confirms_by_ask.get(fail_ask_key)
        if conf is None:
            waiting.append({"issue": ref, "unit": "4", "on": "用户", "ref": format_fq_key(ref, fail_ask_key), "ask": fail_ask_key})
            return actions, waiting
        choice = conf.get("choice")
        if choice == "收尾（暂停）":
            actions.append(_close_record_action(folded, "暂停", "环境验证未过，用户选择暂停收尾", refs=[conf["key"]]))
        elif choice == "收尾（放弃）":
            actions.append(_close_record_action(folded, "放弃", "环境验证未过，用户选择放弃收尾", refs=[conf["key"]]))
        return actions, waiting

    # D2–D5: only when current stage unit is 待开
    if att is not None:
        return actions, waiting

    gate, confirm_node, requires_design = stage_entry_spec(st_id, folded.plan)
    gate_stop = bool(gate and plan_gate_value(folded.plan, gate) == "停")
    confirm_open = bool(confirm_node and not is_confirm_node_off(folded.plan, confirm_node))
    confirm_off = bool(confirm_node and is_confirm_node_off(folded.plan, confirm_node))
    p_ver = folded.entry_redo_version(st_id)
    st_group = _entry_stage_group(st_id, folded.plan)

    entry_asks: list[tuple[int, dict[str, Any]]] = []
    for k, a in folded.asks.items():
        m = ENTRY_ASK_RE.match(k)
        if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
            entry_asks.append((int(m.group(3)), a))
    entry_asks.sort(key=lambda x: x[0])

    has_entry_auto_confirm = False
    if confirm_node:
        for c in folded.confirms:
            if c.get("by") == "偏好" and c.get("decision") == "同意":
                ck = c["key"]
                prefix = f"confirm:自动:{confirm_node}:ask:入口:"
                if ck.startswith(prefix):
                    m = ENTRY_ASK_RE.match(ck.split(f"confirm:自动:{confirm_node}:", 1)[1])
                    if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
                        has_entry_auto_confirm = True
                        break

    # D2: Entry gate / confirm_node check
    entry_passed = False
    need_ask = gate_stop or confirm_open
    entry_next_att = folded.max_attempt_num(st_id) + 1
    if need_ask:
        if confirm_off and not has_entry_auto_confirm:
            ask_ref_key = entry_asks[-1][1]["key"] if entry_asks else f"ask:入口:{st_id}:p{p_ver}:r1"
            actions.append(
                _auto_confirm_action(
                    folded,
                    confirm_key=f"confirm:自动:{confirm_node}:{ask_ref_key}",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    refs=[folded.plan["key"]] if folded.plan else [],
                    topic=confirm_node or "",
                )
            )
        if not entry_asks:
            topic = confirm_node if confirm_open else (gate or f"进入阶段 {st_id}")
            summary = f"请确认：{gate} + {confirm_node}" if (gate_stop and confirm_open) else topic
            actions.append(
                _ask_action(
                    folded,
                    ask_key=f"ask:入口:{st_id}:p{p_ver}:r1",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    topic=topic,
                    options=[],
                    recommendation="同意",
                    refs=[folded.plan["key"]] if folded.plan else [],
                    summary=summary,
                )
            )
            return actions, waiting
        _, latest_ask = entry_asks[-1]
        conf = folded.confirms_by_ask.get(latest_ask["key"])
        if conf is None:
            waiting.append({"issue": ref, "unit": st_id, "on": "用户", "ref": format_fq_key(ref, latest_ask["key"]), "ask": latest_ask["key"]})
            return actions, waiting
        if conf.get("decision") == "拒绝":
            waiting.append(
                {
                    "issue": ref,
                    "unit": st_id,
                    "on": "搭档",
                    "ref": format_fq_key(ref, latest_ask["key"]),
                    "why": f"入口卡点 {latest_ask['key']} 被拒绝，等搭档后续用 loop reask 重发",
                }
            )
            return actions, waiting
        if conf.get("decision") == "同意":
            if actions:
                return actions, waiting
            entry_passed = True
    elif confirm_off:
        if not has_entry_auto_confirm:
            entry_ask_ref = f"ask:入口:{st_id}:p{p_ver}:r1"
            actions.append(
                _auto_confirm_action(
                    folded,
                    confirm_key=f"confirm:自动:{confirm_node}:{entry_ask_ref}",
                    unit_id=st_id,
                    attempt=entry_next_att,
                    refs=[folded.plan["key"]] if folded.plan else [],
                    topic=confirm_node or "",
                )
            )
            return actions, waiting
        entry_passed = True
    else:
        entry_passed = True

    if not entry_passed:
        return actions, waiting

    # D3: 第一个交付单元（占位 3 或 3.1），但没有设计记录，或最新设计记录的 missing 里有必填项
    if requires_design:
        if folded.design is None or bool(folded.design.get("missing")):
            missing_list = folded.design.get("missing") if folded.design else ["设计记录"]
            design_tag = folded.design["key"] if folded.design else "no-design"
            act_key = f"design-missing:{ref}:{st_id}:{design_tag}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": st_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": f"进入阶段交付前设计缺失必填项 {missing_list}，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=st_id,
                        refs=[folded.design["key"]] if folded.design else [],
                        message=f"进入阶段交付前设计缺失必填项：{missing_list}，请补齐并记新版 design",
                    )
                )
            return actions, waiting

    # D4: 卡点和确认都过了，当前阶段仍是占位的“3”
    if st_id == "3":
        plan_key = folded.plan["key"] if folded.plan else "plan"
        act_key = f"placeholder-3:{ref}:{plan_key}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "unit": "3",
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "阶段 3 仍为占位，已敲搭档补第二版路线",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="3",
                    refs=[plan_key],
                    message="卡点和确认已过，阶段 3 仍为占位，请搭档记第二版路线（展开 3.1…3.N）",
                )
            )
        return actions, waiting

    # D5: 都过了 -> 开阶段会话
    next_att = folded.max_attempt_num(st_id) + 1
    open_refs: list[str] = []
    if folded.plan and folded.cutoff_for(st_id) >= 0:
        open_refs.append(folded.plan["key"])
    actions.append(_open_unit_action(folded, config, st_id, next_att, refs=open_refs))
    return actions, waiting


# ---------------------------------------------------------------------------
# Table A: Issue-Level Evaluator (A1–A9) + I1/I4 Enforcement
# ---------------------------------------------------------------------------

def _ensure_running_sessions_in_waiting(
    folded: FoldedIssue,
    waiting: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None = None,
) -> None:
    """I4 & R5-H3: Ensure EVERY active working session (and any active stop-fail bell) is reflected in `waiting`."""
    present_briefs = {w.get("brief") for w in waiting if w.get("on") in {"会话", "巡检"}}
    for unit_id, att in all_unstopped_briefs(folded):
        if att.stop_fail_bell is not None:
            _add_stop_fail_waiting(folded, unit_id, att, waiting)
            if att.brief:
                present_briefs.add(att.brief["key"])
    for unit_id, att in all_running_briefs(folded):
        if att.brief and att.brief["key"] not in present_briefs:
            waiting.append(_session_waiting_item(folded, unit_id, att, host_sessions=host_sessions))
            present_briefs.add(att.brief["key"])


def _apply_i8_mainline_gate(
    folded: FoldedIssue,
    actions: list[dict[str, Any]],
    host_sessions: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """5.2 I8 & R5-H2: 一个需求同一时刻最多一个主线会话（阶段/修复/裁决/复盘）在跑；跟进不算。
    只要存在未记 stopped 的主线简报，或宿主会话表中存在 state=='running' 的主线会话（含已交回尚未结束的），
    不给出任何开主线会话的动作；若没有在跑主线会话，同一轮也最多只给出一个开主线会话的动作。"""
    running_mainline = [u for u, _ in all_unstopped_briefs(folded) if is_mainline_unit(u)]
    if not running_mainline and host_sessions is not None:
        for _, h_unit, _ in _host_running_briefs_for_issue(folded, host_sessions):
            if is_mainline_unit(h_unit):
                running_mainline.append(h_unit)
                break
    filtered: list[dict[str, Any]] = []
    emitted_mainline_open = False
    for act in actions:
        if act.get("type") == "开会话" and is_mainline_unit(act.get("unit", "")):
            if running_mainline or emitted_mainline_open:
                continue
            emitted_mainline_open = True
        filtered.append(act)
    return filtered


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


def evaluate_issue(
    folded: FoldedIssue,
    config: dict[str, Any],
    host_sessions: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate a single issue strictly following 5.2 Table A (A1–A9) & Invariants I1–I8 & R5 rules."""
    ref = folded.ref
    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    # A1: 有没被作废的坏记录（数据块解析失败，或种类和角色对不上，或冻结后注入写入，或孤立子记录）
    # I4: 先由调度逐个结束所有未 stopped 会话并确认已结束（记 stopped）；全部结束后再记门铃敲搭档
    if folded.corrupted:
        first_bad = folded.corrupted[0]
        unstopped = all_unstopped_briefs(folded)
        if unstopped:
            for unit_id, att in unstopped:
                if att.stop_fail_bell is None:
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason=f"发现坏记录（评论 #{first_bad.comment_id}），需求暂停，结束会话",
                        trigger_refs=[],
                        actions=actions,
                        waiting=waiting,
                    )
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        act_key = f"corrupt:{ref}:{first_bad.comment_id}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": f"评论 #{first_bad.comment_id} 损坏，等搭档经用户确认后作废",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[],
                    message=f"评论 #{first_bad.comment_id} 坏记录（{first_bad.error}），请经用户确认后用 loop void 作废",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    lifecycle = issue_lifecycle(folded)

    # A6: 已结束 -> 无
    if lifecycle == "已结束":
        return actions, waiting

    # A2: 被外部关闭
    # I4: 先由调度逐个结束所有未 stopped 会话并确认已结束（记 stopped）；全部结束后再记“对账不符”门铃敲搭档
    if lifecycle == "被外部关闭":
        closed_at = folded.issue.get("closed_at") or "unknown"
        unstopped = all_unstopped_briefs(folded)
        if unstopped:
            for unit_id, att in unstopped:
                if att.stop_fail_bell is None:
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason="需求已被外部关闭（对账不符），结束会话",
                        trigger_refs=[],
                        actions=actions,
                        waiting=waiting,
                    )
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        act_key = f"external-close:{ref}:{closed_at}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "issue 被外部关闭（对账不符），等搭档重开 issue 或补记收尾",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[],
                    message="对账不符：issue 已被外部关闭但无收尾记录，请重开 issue 或补记收尾",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # R5-S2: 宿主状态与 Git 记录矛盾 -> 立即暂停推进，发 host-contradict 门铃敲搭档并 waiting(on="搭档")
    contradictions = _host_contradictions_for_issue(folded, host_sessions)
    if contradictions:
        c_u, c_a, c_msg = contradictions[0]
        act_key = f"host-contradict:{ref}:{c_u}#{c_a}"
        bkey = f"brief:{c_u}#{c_a}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "unit": c_u,
                    "attempt": c_a,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": f"宿主状态与 Git 记录矛盾：{c_msg}",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id=c_u,
                    attempt=c_a,
                    refs=[bkey] if bkey in folded.by_key else [],
                    message=f"宿主状态与 Git 记录矛盾：{c_msg}，已暂停推进，请搭档排查处理",
                )
            )
        return actions, waiting

    # R5-S2 & R5-R7: 未作废的对账不符巡检发现或对账不符门铃 -> 立即暂停推进敲搭档
    if folded.reconcile_patrols:
        latest_rp = folded.reconcile_patrols[-1]
        act_key = f"reconcile-mismatch:{ref}:{latest_rp['key']}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "巡检发现对账不符，已敲搭档",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[latest_rp["key"]],
                    message=f"对账不符（{latest_rp['key']}）：{latest_rp.get('evidence')}，已暂停推进，请搭档核查并在用户确认后作废异常记录",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    rec_bell_top = _unresolved_reconcile_bell(folded)
    if rec_bell_top is not None:
        waiting.append(
            {
                "issue": ref,
                "on": "搭档",
                "ref": format_fq_key(ref, rec_bell_top["key"]),
                "why": "本机写入日志对账不符，已敲搭档",
            }
        )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    has_active_stop_fail = _has_active_stop_fail(folded)

    # A3: issue 的 assignee 不止本人一个 -> 记门铃敲搭档；其余照常（存在未解除 stop-fail 时暂停非停动作）
    assignees = issue_assignees(folded.issue)
    if len(assignees) > 1 and not has_active_stop_fail:
        act_key = f"multi-assignee:{ref}:{','.join(sorted(assignees))}"
        if not folded.has_bell_for(act_key):
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[],
                    message=f"对账提醒：issue 有多个负责人 {assignees}（第 40 条规定一个需求一个负责人）",
                )
            )

    # A4: 收尾中
    # ① 收尾前开出尚未 stopped 的会话（及复盘已结束尚未 stopped 的会话）：跟进先记 follow(停)，再逐个由调度结束会话并记 stopped
    # ② 关 issue
    # ③ retro 开着、复盘没结束、还没打 loop:待复盘 -> 打 loop:待复盘
    # ④ 还有会话没结束（Git 未 stopped 或宿主仍在运行）-> 等搭档和该会话
    # ⑤ 以上都满足 -> 去掉 loop:待复盘，打 loop:已结束
    if lifecycle == "收尾中":
        retro_ended = _is_retro_ended(folded)
        target_unstopped: list[tuple[str, UnitAttempt]] = []
        for unit_id, att in all_unstopped_briefs(folded):
            assert att.brief is not None
            b_idx = folded.record_index.get(att.brief["key"], att.first_idx)
            # Before retro starts, stop pre-close sessions; if retro off or ended, stop ALL unstopped sessions
            if b_idx >= folded.close_index and is_retro_on(folded.plan) and not retro_ended:
                continue
            target_unstopped.append((unit_id, att))

        if target_unstopped:
            for unit_id, att in target_unstopped:
                assert att.brief is not None
                if unit_id == "跟进" and _follow_needs_stop_record(folded):
                    if has_active_stop_fail:
                        continue
                    toggle = folded.latest_follow_toggle()
                    grp = toggle.get("group", "") if toggle else ""
                    actions.append(_follow_stop_record_action(folded, grp, att.brief["key"]))
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
                if att.stop_fail_bell is None:
                    c_key = folded.close["key"] if folded.close else "close"
                    if unit_id == "跟进":
                        toggle = folded.latest_follow_toggle()
                        t_refs = ([toggle["key"]] if toggle else []) + ([c_key] if folded.close else [])
                        reason = "需求已收尾，结束跟进会话"
                    elif is_delivered_unstopped(unit_id, att):
                        dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else c_key)
                        t_refs = [dkey]
                        reason = "会话已交回，结束宿主会话完成收尾"
                    else:
                        t_refs = [c_key] if folded.close else []
                        reason = "需求已收尾，结束在跑会话"
                    _emit_or_wait_stop(
                        folded,
                        unit_id,
                        att,
                        reason=reason,
                        trigger_refs=t_refs,
                        actions=actions,
                        waiting=waiting,
                    )
                    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                    return actions, waiting
            # All target_unstopped sessions failed to stop -> wait on partner & sessions, block step ②/⑤
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        if has_active_stop_fail:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        # Step ②: Close issue
        if folded.issue.get("state") != "closed":
            actions.append(_close_step_action(folded, "close_issue", "关闭需求 issue"))
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        # Step ③: If retro on & not ended & no loop:待复盘 -> add loop:待复盘
        labels = set(folded.issue.get("labels", []))
        if is_retro_on(folded.plan) and not retro_ended:
            if "loop:待复盘" not in labels:
                actions.append(
                    _close_step_action(folded, "label_retro", "给 issue 打上 loop:待复盘 标签", label_add="loop:待复盘")
                )
                _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
                return actions, waiting

        # Step ④: Still have sessions unstopped on Git OR running on host -> wait (I4)
        unstopped_now = all_unstopped_briefs(folded)
        host_running = _host_running_briefs_for_issue(folded, host_sessions)
        if unstopped_now or host_running:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            present_refs = {w.get("ref") for w in waiting if w.get("on") in {"会话", "巡检"}}
            for fq_key, h_unit, h_att_n in host_running:
                if fq_key not in present_refs:
                    waiting.append(
                        {
                            "issue": ref,
                            "unit": h_unit,
                            "attempt": h_att_n,
                            "on": "会话",
                            "ref": fq_key,
                            "brief": f"brief:{h_unit}#{h_att_n}",
                            "why": "宿主上该会话仍在运行",
                        }
                    )
                    present_refs.add(fq_key)
            return actions, waiting

        # Step ⑤: All satisfied -> remove loop:待复盘 (if present), add loop:已结束
        actions.append(
            _close_step_action(
                folded,
                "label_done",
                "收尾与复盘步骤全部完成且所有会话已结束，去掉 loop:待复盘 并打上 loop:已结束",
                label_add="loop:已结束",
                label_remove="loop:待复盘" if "loop:待复盘" in labels else None,
            )
        )
        return actions, waiting

    # A5: 复盘中 -> 复盘单元按表 B、表 C（含超出授权和待您裁决）; I4 通用结束会话 + R5-H2 交回先结束 + I8 单主线会话
    if lifecycle == "复盘中":
        retro_stops: list[dict[str, Any]] = []
        has_stop_fail = False
        for unit_id, att in all_unstopped_briefs(folded):
            if is_delivered_unstopped(unit_id, att):
                dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
                if not _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason="会话已交回，先结束宿主会话再推进",
                    trigger_refs=[dkey] if dkey else [],
                    actions=retro_stops,
                    waiting=waiting,
                ):
                    has_stop_fail = True
                continue
            stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=True)
            if stop_info is not None:
                _, reason, s_refs = stop_info
                if not _emit_or_wait_stop(folded, unit_id, att, reason=reason, trigger_refs=s_refs, actions=retro_stops, waiting=waiting):
                    has_stop_fail = True
        if retro_stops:
            actions.extend(retro_stops)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        if has_stop_fail or has_active_stop_fail:
            dummy_ru_retro: list[tuple[str, str]] = []
            for uid in sorted(folded.unit_attempts.keys()):
                au, wu = _evaluate_unit(
                    folded,
                    config,
                    uid,
                    paused=True,
                    spawned_ruling_units=dummy_ru_retro,
                    in_retro=True,
                    host_sessions=host_sessions,
                )
                actions.extend(a for a in au if a.get("type") == "结束会话")
                waiting.extend(wu)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        spawned_ru: list[tuple[str, str]] = []
        a6, w6 = _evaluate_unit(
            folded, config, "6", paused=False, spawned_ruling_units=spawned_ru, in_retro=True, host_sessions=host_sessions
        )
        actions.extend(a6)
        waiting.extend(w6)
        ru_seen: set[str] = set()
        for ru_id in _collect_ruling_units_for_stage(folded, "6", spawned_ru):
            if ru_id in ru_seen:
                continue
            ru_seen.add(ru_id)
            ar, wr = _evaluate_unit(
                folded, config, ru_id, paused=False, spawned_ruling_units=spawned_ru, in_retro=True, host_sessions=host_sessions
            )
            actions.extend(ar)
            waiting.extend(wr)
        actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A8: 未开工或已停 -> 不开新会话、不发新 ask；照常处理全部强制结束会话（已交回/换新/失联/二次偏离/停跟/删阶段/redo）；waiting 等搭档开工 + 在跑会话
    if lifecycle == "未开工/已停":
        ref_key = folded.run["key"] if folded.run else (folded.intake["key"] if folded.intake else "intake")
        waiting.append(
            {
                "issue": ref,
                "on": "搭档",
                "ref": format_fq_key(ref, ref_key),
                "why": "需求未开工或已停，等搭档开工",
            }
        )
        # First stop any delivered-unstopped or non-current (deleted stage / redo / superseded) unstopped sessions!
        paused_stops: list[dict[str, Any]] = []
        for unit_id, att in all_unstopped_briefs(folded):
            if is_delivered_unstopped(unit_id, att):
                dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
                _emit_or_wait_stop(
                    folded,
                    unit_id,
                    att,
                    reason="会话已交回，先结束宿主会话",
                    trigger_refs=[dkey] if dkey else [],
                    actions=paused_stops,
                    waiting=waiting,
                )
                continue
            stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=False)
            if stop_info is not None:
                _, reason, s_refs = stop_info
                _emit_or_wait_stop(folded, unit_id, att, reason=reason, trigger_refs=s_refs, actions=paused_stops, waiting=waiting)
        if paused_stops:
            actions.extend(paused_stops)
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting

        dummy_ru: list[tuple[str, str]] = []
        for uid in sorted(folded.unit_attempts.keys()):
            au, wu = _evaluate_unit(
                folded, config, uid, paused=True, spawned_ruling_units=dummy_ru, host_sessions=host_sessions
            )
            actions.extend(au)
            waiting.extend(wu)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A7: run 为 on，但没有有效路线 -> 记门铃敲搭档；waiting 等搭档
    if folded.plan is None:
        if has_active_stop_fail:
            _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
            return actions, waiting
        act_key = f"no-plan:{ref}:{folded.run['key'] if folded.run else 'run'}"
        if folded.has_bell_for(act_key):
            waiting.append(
                {
                    "issue": ref,
                    "on": "搭档",
                    "ref": format_fq_key(ref, f"bell:{act_key}"),
                    "why": "run=on 但尚未有有效路线，已敲搭档",
                }
            )
        else:
            actions.append(
                _bell_action(
                    folded,
                    action_key=act_key,
                    to="搭档",
                    unit_id="",
                    refs=[folded.run["key"]] if folded.run else [],
                    message="需求已开工（run=on）但尚未有有效路线（plan），请搭档补记路线",
                )
            )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # A9: 在跑
    # First (R5-H2 + I4 通用结束会话规则):
    # 1) 任何非跟进工作会话已交回执/裁决但尚未记 stopped -> 必须先结束会话（若有 stop-fail 则等搭档，严禁继续推进）
    # 2) 不再属于当前单元仍在跑的会话（含 R5-R11 旧设计会话）-> 先结束会话
    i4_stop_actions: list[dict[str, Any]] = []
    blocking_stop_fail = False
    for unit_id, att in all_unstopped_briefs(folded):
        if is_delivered_unstopped(unit_id, att):
            dkey = att.ruling["key"] if (unit_id.startswith("裁决:") and att.ruling) else (att.receipt["key"] if att.receipt else "")
            if not _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason="会话已交回，先结束宿主会话再推进",
                trigger_refs=[dkey] if dkey else [],
                actions=i4_stop_actions,
                waiting=waiting,
            ):
                blocking_stop_fail = True
            continue
        stop_info = _non_current_running_stop_reason(folded, unit_id, att, in_retro=False)
        if stop_info is not None:
            _, reason, s_refs = stop_info
            if not _emit_or_wait_stop(
                folded,
                unit_id,
                att,
                reason=reason,
                trigger_refs=s_refs,
                actions=i4_stop_actions,
                waiting=waiting,
            ):
                blocking_stop_fail = True
    if i4_stop_actions:
        actions.extend(i4_stop_actions)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # I4 & R5-S2: 存在未作废且尚未记 stopped 的 stop-fail 门铃时，暂停本需求一切推进动作，
    # 仅允许对本需求其他尚未失败的待停会话发出「结束会话」，严禁发出开会话（含跟进）/合并/确认/收尾等动作。
    if blocking_stop_fail or has_active_stop_fail:
        dummy_ru_sf: list[tuple[str, str]] = []
        for uid in sorted(folded.unit_attempts.keys()):
            au, wu = _evaluate_unit(
                folded,
                config,
                uid,
                paused=True,
                spawned_ruling_units=dummy_ru_sf,
                host_sessions=host_sessions,
            )
            actions.extend(a for a in au if a.get("type") == "结束会话")
            waiting.extend(wu)
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    # Second (R5-R11): 基准已建后新版设计改了 design_hash 或 te_hash -> 按开关发重新确认或自动确认，未通过前暂停推进
    reconf_nodes = design_reconfirm_needed(folded)
    if reconf_nodes and folded.design is not None:
        dkey = folded.design["key"]
        for node in reconf_nodes:
            if is_confirm_node_off(folded.plan, node):
                auto_key = f"confirm:自动:{node}:{dkey}"
                if auto_key not in folded.by_key:
                    actions.append(
                        _auto_confirm_action(
                            folded,
                            confirm_key=auto_key,
                            unit_id="",
                            attempt=None,
                            refs=[dkey],
                            topic=node,
                        )
                    )
            else:
                ask_key = f"ask:{node}:{dkey}"
                if ask_key not in folded.asks:
                    actions.append(
                        _ask_action(
                            folded,
                            ask_key=ask_key,
                            unit_id="",
                            attempt=None,
                            topic=node,
                            options=[],
                            recommendation="同意",
                            refs=[dkey],
                            summary=f"设计已更新为 {dkey}，请重新确认「{node}」",
                        )
                    )
                else:
                    conf = folded.confirms_by_ask.get(ask_key)
                    if conf is None:
                        waiting.append(
                            {
                                "issue": ref,
                                "on": "用户",
                                "ref": format_fq_key(ref, ask_key),
                                "ask": ask_key,
                            }
                        )
                    elif conf.get("decision") == "拒绝":
                        waiting.append(
                            {
                                "issue": ref,
                                "on": "搭档",
                                "ref": format_fq_key(ref, conf["key"]),
                                "why": f"新版设计 {dkey} 的「{node}」确认被拒绝，等搭档修改并记新版 design",
                            }
                        )
        _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)
        return actions, waiting

    spawned_ru = []

    # 1. Mainline (Table D)
    ad, wd = _evaluate_mainline(folded, config, spawned_ru)
    actions.extend(ad)
    waiting.extend(wd)

    # 2. Active units list
    units_to_eval: list[str] = []
    seen_units: set[str] = set()

    def _add_unit(uid: str) -> None:
        if uid not in seen_units:
            seen_units.add(uid)
            units_to_eval.append(uid)

    plan_stage_ids = {str(s.get("id", "")) for s in (folded.plan.get("stages") or [])} if folded.plan else set()
    unfinished_fix_batches = [
        uid
        for uid in sorted(folded.unit_attempts.keys())
        if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid)
    ]
    suppress_stage_for_nostage4_fix = ("4" not in plan_stage_ids) and (
        bool(folded.pending_problems()) or bool(unfinished_fix_batches)
    )

    cur_st = current_stage_obj(folded)
    if cur_st is not None and not suppress_stage_for_nostage4_fix:
        _add_unit(cur_st["id"])

    for uid in unfinished_fix_batches:
        _add_unit(uid)

    latest_toggle = folded.latest_follow_toggle()
    if (latest_toggle and latest_toggle["action"] == "开始") or _follow_needs_stop_session(folded):
        _add_unit("跟进")
    else:
        # Also evaluate follow if its latest attempt has a ruling unit (e.g., 2nd lost -> 待您裁决 停跟)
        f_att = folded.effective_latest_attempt("跟进")
        if f_att is not None and _latest_ruling_for_parent(folded, "跟进", f_att.attempt) is not None:
            _add_unit("跟进")

    for uid in list(units_to_eval):
        au, wu = _evaluate_unit(
            folded, config, uid, paused=False, spawned_ruling_units=spawned_ru, host_sessions=host_sessions
        )
        actions.extend(au)
        waiting.extend(wu)

    # Collect all active (non-obsolete) ruling units to evaluate
    ruling_units_to_eval: list[str] = []
    seen_ru: set[str] = set()
    for uid in sorted(folded.unit_attempts.keys()):
        if not uid.startswith("裁决:"):
            continue
        ru_att = folded.effective_latest_attempt(uid)
        if ru_att is None:
            continue
        if _is_obsolete_ruling_unit(folded, uid):
            continue
        is_standalone = _ruling_unit_parent(folded, uid) is None
        if not is_unit_done(folded, uid) or (is_standalone and ru_att.ruling is not None and not ru_att.late_delivery and ru_att.ruling.get("outcome") == "超出授权"):
            if uid not in seen_ru:
                seen_ru.add(uid)
                ruling_units_to_eval.append(uid)
    for ru_id, _ in spawned_ru:
        if ru_id not in seen_ru:
            seen_ru.add(ru_id)
            ruling_units_to_eval.append(ru_id)

    for ru_id in ruling_units_to_eval:
        ar, wr = _evaluate_unit(
            folded, config, ru_id, paused=False, spawned_ruling_units=spawned_ru, host_sessions=host_sessions
        )
        actions.extend(ar)
        waiting.extend(wr)

    # I4 priority: if any 结束会话 action was emitted for this issue in this tick, emit only 结束会话 first
    stop_actions_now = [a for a in actions if a.get("type") == "结束会话"]
    if stop_actions_now:
        actions = stop_actions_now

    # I8: 开主线会话的动作只在没有别的主线会话在跑时给出
    actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
    _ensure_running_sessions_in_waiting(folded, waiting, host_sessions=host_sessions)

    # I1 self-check: non-已结束 issue MUST NOT have both actions and waiting empty!
    if not actions and not waiting:
        state_summary = f"{ref}:{lifecycle}:{len(folded.records)}:{folded.records[-1]['key'] if folded.records else 'empty'}"
        digest = hashlib.sha256(state_summary.encode("utf-8")).hexdigest()[:8]
        ru_id = f"裁决:认不出:{digest}"
        existing_ru = folded.effective_latest_attempt(ru_id)
        if existing_ru is None:
            actions.append(_open_unit_action(folded, config, ru_id, 1, refs=[], reason_label=f"认不出 {digest}"))
            actions = _apply_i8_mainline_gate(folded, actions, host_sessions=host_sessions)
        else:
            # 5.2 输出: 这个裁决单元已经结束仍认不出，记门铃敲搭档，waiting 等搭档
            act_key = f"unrecognized:{ref}:{digest}"
            if folded.has_bell_for(act_key):
                waiting.append(
                    {
                        "issue": ref,
                        "unit": ru_id,
                        "on": "搭档",
                        "ref": format_fq_key(ref, f"bell:{act_key}"),
                        "why": "裁决单元已结束仍认不出，已敲搭档",
                    }
                )
            else:
                actions.append(
                    _bell_action(
                        folded,
                        action_key=act_key,
                        to="搭档",
                        unit_id=ru_id,
                        refs=[existing_ru.ruling["key"]] if existing_ru.ruling else [],
                        message=f"需求处于无法识别的状态（{digest}），裁决单元已结束仍无法推进，请搭档介入",
                    )
                )

    return actions, waiting


def _collect_ruling_units_for_stage(
    folded: FoldedIssue,
    stage_id: str,
    spawned_ru: list[tuple[str, str]],
) -> list[str]:
    out: list[str] = []
    for (p_unit, _), ru_ids in folded.ruling_units_by_parent.items():
        if p_unit == stage_id:
            for ru_id in ru_ids:
                if not is_unit_done(folded, ru_id):
                    out.append(ru_id)
    for ru_id in folded.unrecognized_ruling_units:
        ru_att = folded.effective_latest_attempt(ru_id)
        if ru_att is not None and (not is_unit_done(folded, ru_id) or (ru_att.ruling and not ru_att.late_delivery and ru_att.ruling.get("outcome") == "超出授权")):
            if ru_id not in out:
                out.append(ru_id)
    for ru_id, _ in spawned_ru:
        if ru_id not in out:
            out.append(ru_id)
    return out


# ---------------------------------------------------------------------------
# Concurrency Limits & Public Entrypoint: loop_next (5.2 & R5-R10)
# ---------------------------------------------------------------------------

def parse_session_limit(config: dict[str, Any], field_name: str) -> int | None:
    """R5-R10: Validate optional positive-integer concurrency limit in config."""
    if field_name not in config or config[field_name] is None:
        return None
    val = config[field_name]
    if not isinstance(val, int) or isinstance(val, bool) or val < 1:
        raise ValidationError(f"配置项 {field_name}={val!r} 非法：必须为正整数或 null（R5-R10）")
    return val


def _open_action_readiness(folded: FoldedIssue, act: dict[str, Any]) -> tuple[int, str]:
    """R5-R10: Compute (readiness_comment_id, real_trigger_record_key) for FIFO ordering of `开会话` actions."""
    real_candidates: list[tuple[int, str]] = []
    extra_cids: list[int] = []

    def _add_key(k: str | None) -> None:
        if k and k in folded.comment_id_by_key:
            real_candidates.append((int(folded.comment_id_by_key[k]), k))

    if folded.run:
        _add_key(folded.run["key"])
    if folded.plan:
        _add_key(folded.plan["key"])
        for rk in folded.plan.get("refs") or []:
            conf = folded.confirms_by_ask.get(rk)
            if conf:
                _add_key(conf["key"])
    for rk in act.get("refs") or []:
        _add_key(rk)

    unit_id = act.get("unit") or ""
    if unit_id == "跟进":
        toggle = folded.latest_follow_toggle()
        if toggle:
            _add_key(toggle["key"])
    elif unit_id == "6":
        if folded.close:
            _add_key(folded.close["key"])

    # Previous attempts stopped on this unit
    for prev_att in (folded.unit_attempts.get(unit_id) or {}).values():
        if prev_att.stopped:
            _add_key(prev_att.stopped["key"])
        if prev_att.receipt:
            _add_key(prev_att.receipt["key"])

    # Entry confirms & auto-confirms for this stage, plus previous stage completion/stopped/merged_prs
    if is_stage_unit(unit_id):
        p_ver = folded.entry_redo_version(unit_id)
        st_group = _entry_stage_group(unit_id, folded.plan)
        for ak, ask_rec in folded.asks.items():
            m = ENTRY_ASK_RE.match(ak)
            if m and m.group(1) in st_group and int(m.group(2)) == p_ver:
                conf = folded.confirms_by_ask.get(ak)
                if conf:
                    _add_key(conf["key"])
        for c in folded.confirms:
            if c.get("by") == "偏好" and c["key"].startswith("confirm:自动:"):
                if "ask:入口:" in c["key"]:
                    _add_key(c["key"])
        if folded.plan:
            prev_st_id: str | None = None
            for st in folded.plan.get("stages") or []:
                if st["id"] == unit_id:
                    break
                prev_st_id = st["id"]
            if prev_st_id:
                p_att = folded.effective_latest_attempt(prev_st_id)
                if p_att:
                    if p_att.stopped:
                        _add_key(p_att.stopped["key"])
                    if p_att.receipt:
                        _add_key(p_att.receipt["key"])
                    for ak in p_att.asks:
                        conf = folded.confirms_by_ask.get(ak)
                        if conf:
                            _add_key(conf["key"])
                    for ac in p_att.auto_confirms.values():
                        _add_key(ac["key"])
                    for mac in p_att.merge_auto_confirms.values():
                        _add_key(mac["key"])
                    ua_k = f"{prev_st_id}#{p_att.attempt}"
                    mp = folded.merged_prs.get(ua_k)
                    if mp and mp.get("after_comment_id") is not None:
                        extra_cids.append(int(mp["after_comment_id"]))

    if folded.design_confirmed_at_idx >= 0 and folded.design_confirmed_at_idx < len(folded.records):
        _add_key(folded.records[folded.design_confirmed_at_idx]["key"])

    if not real_candidates and folded.records:
        _add_key(folded.records[-1]["key"])

    if real_candidates:
        best_cid, best_key = max(real_candidates, key=lambda x: x[0])
    else:
        best_cid, best_key = (0, folded.intake["key"] if folded.intake else "intake")

    ready_cid = max([best_cid] + extra_cids)
    return ready_cid, best_key


def loop_next(
    issues: list[dict[str, Any]],
    config: dict[str, Any],
    issue_filter: str | None = None,
    host_sessions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure function: (issues, config, host_sessions) -> 5.2 JSON output (with R5-R10 concurrency limits)."""
    owner = config["owner"]
    max_mainline = parse_session_limit(config, "max_mainline_sessions")
    max_follow = parse_session_limit(config, "max_follow_sessions")

    folded_map: dict[str, FoldedIssue] = {}
    lc_map: dict[str, str] = {}
    eval_actions: dict[str, list[dict[str, Any]]] = {}
    eval_waiting: dict[str, list[dict[str, Any]]] = {}

    # Evaluate ALL visible issues so global concurrency quotas & FIFO ordering work even with issue_filter!
    ordered_refs: list[str] = []
    for issue in issues:
        ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
        if ref in folded_map:
            continue
        ordered_refs.append(ref)
        folded = fold_issue(issue, owner)
        lc = issue_lifecycle(folded)
        folded_map[ref] = folded
        lc_map[ref] = lc
        iss_actions, iss_waiting = evaluate_issue(folded, config, host_sessions=host_sessions)
        eval_actions[ref] = iss_actions
        eval_waiting[ref] = iss_waiting

    # R5-R10: Enforce max_mainline_sessions & max_follow_sessions globally across all non-ended issues
    if max_mainline is not None or max_follow is not None:
        used_mainline_keys: set[tuple[str, str, int]] = set()
        used_follow_keys: set[tuple[str, str, int]] = set()
        for ref in ordered_refs:
            if lc_map[ref] == "已结束":
                continue
            folded = folded_map[ref]
            for u_id, att in all_unstopped_briefs(folded):
                if is_mainline_unit(u_id):
                    used_mainline_keys.add((ref, u_id, att.attempt))
                else:
                    used_follow_keys.add((ref, u_id, att.attempt))
            if host_sessions is not None:
                for _, h_u, h_a in _host_running_briefs_for_issue(folded, host_sessions):
                    if is_mainline_unit(h_u):
                        used_mainline_keys.add((ref, h_u, h_a))
                    else:
                        used_follow_keys.add((ref, h_u, h_a))

        mainline_candidates: list[tuple[int, str, str, int, str, dict[str, Any]]] = []
        follow_candidates: list[tuple[int, str, str, int, str, dict[str, Any]]] = []
        for ref in ordered_refs:
            folded = folded_map[ref]
            for act in eval_actions[ref]:
                if act.get("type") != "开会话":
                    continue
                ready_cid, trig_key = _open_action_readiness(folded, act)
                item = (ready_cid, ref, str(act.get("unit", "")), int(act.get("attempt", 1)), trig_key, act)
                if is_mainline_unit(str(act.get("unit", ""))):
                    mainline_candidates.append(item)
                else:
                    follow_candidates.append(item)

        queued_info: dict[str, tuple[str, dict[str, Any]]] = {}

        if max_mainline is not None:
            rem_main = max(0, max_mainline - len(used_mainline_keys))
            mainline_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            for _, ref, _, _, trig_key, act in mainline_candidates[rem_main:]:
                queued_info[act["key"]] = (trig_key, act)

        if max_follow is not None:
            rem_fol = max(0, max_follow - len(used_follow_keys))
            follow_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            for _, ref, _, _, trig_key, act in follow_candidates[rem_fol:]:
                queued_info[act["key"]] = (trig_key, act)

        if queued_info:
            for ref in ordered_refs:
                kept_actions: list[dict[str, Any]] = []
                for act in eval_actions[ref]:
                    if act["key"] in queued_info:
                        trig_key, _ = queued_info[act["key"]]
                        eval_waiting[ref].append(
                            {
                                "issue": ref,
                                "unit": act["unit"],
                                "attempt": act["attempt"],
                                "on": "会话",
                                "session": act["session"],
                                "ref": format_fq_key(ref, trig_key),
                                "why": "等名额",
                            }
                        )
                    else:
                        kept_actions.append(act)
                eval_actions[ref] = kept_actions

    target_refs = [ref for ref in ordered_refs if issue_filter is None or ref == issue_filter]

    actions: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    any_non_ended_has_action = False
    any_session_running = False

    for ref in target_refs:
        folded = folded_map[ref]
        lc = lc_map[ref]
        iss_actions = eval_actions[ref]
        iss_waiting = eval_waiting[ref]
        actions.extend(iss_actions)
        waiting.extend(iss_waiting)
        if lc != "已结束":
            if iss_actions:
                any_non_ended_has_action = True
            if all_unstopped_briefs(folded):
                any_session_running = True
            elif host_sessions is not None and _host_running_briefs_for_issue(folded, host_sessions):
                any_session_running = True

    any_patrol_wait = any(w.get("on") == "巡检" for w in waiting)
    if any(w.get("on") == "会话" for w in waiting):
        any_session_running = True

    # 5.2 输出 & R5-H3:
    # - idle: 没有动作，没有任何会话在跑，也没有等巡检核实
    # - patrol_needed: 任何会话在跑、等巡检核实，或任何没结束的需求有动作，为真
    idle = (len(actions) == 0) and (not any_session_running) and (not any_patrol_wait)
    patrol_needed = any_session_running or any_non_ended_has_action or any_patrol_wait

    return {
        "actions": actions,
        "waiting": waiting,
        "idle": idle,
        "patrol_needed": patrol_needed,
    }


# ---------------------------------------------------------------------------
# Label Sync, Ledger Rendering, Brief Rendering (5.1, 5.3, 5.4)
# ---------------------------------------------------------------------------

def compute_labels(folded: FoldedIssue) -> list[str]:
    """Compute synchronized labels per 5.1 Labels table."""
    existing = set(folded.issue.get("labels", []))
    labels: set[str] = {"loop"}

    if "loop:已结束" in existing:
        labels.add("loop:已结束")
        return sorted(labels)
    if "loop:待复盘" in existing:
        labels.add("loop:待复盘")
        labels.add("loop:采集分析复盘")
        att6 = folded.effective_latest_attempt("6")
        if att6 and att6.receipt and not att6.late_delivery and att6.receipt["status"] == "卡住" and _latest_ruling_for_parent(folded, "6", att6.attempt) is None:
            labels.add("loop:卡住")
        if any(a.get("stage") == "6" for a in folded.active_unanswered_asks):
            labels.add("loop:等您")
        return sorted(labels)

    if folded.run is not None and folded.run["state"] == "off":
        labels.add("loop:已停")

    if folded.active_unanswered_asks:
        labels.add("loop:等您")

    st_obj = current_stage_obj(folded)
    if st_obj is not None:
        labels.add(f"loop:{stage_to_label(st_obj['id'])}")
        att = folded.effective_latest_attempt(st_obj["id"])
        if att and att.receipt and not att.late_delivery and att.receipt["status"] == "卡住" and _latest_ruling_for_parent(folded, st_obj["id"], att.attempt) is None:
            labels.add("loop:卡住")

    return sorted(labels)


def render_ledger_body(folded: FoldedIssue) -> str:
    lc = issue_lifecycle(folded)
    st_obj = current_stage_obj(folded)
    run_str = "已停" if (folded.run is None or folded.run["state"] == "off") else "开工"
    plan_v = f"v{folded.plan['version']}" if folded.plan else "无"
    if lc == "复盘中":
        cur_stage_str = "6 采集分析复盘"
    elif st_obj is not None:
        cur_stage_str = f"{st_obj['id']} {st_obj['name']}"
    else:
        cur_stage_str = "全部完成"

    open_probs = len(folded.pending_problems())
    lines = [
        f"- 生命周期：{lc} | 开关：{run_str} | 计划：{plan_v} | 当前阶段：{cur_stage_str}",
        f"- 未答待您确认：{len(folded.active_unanswered_asks)} | 未结问题：{open_probs}",
    ]
    for pl, waiting_asks in folded.ineffective_plans:
        lines.append(f"- 路线 v{pl['version']} 未生效，等 {', '.join(waiting_asks)} 的答复")
    if folded.plan:
        lines.append("- 阶段进度：")
        for st in folded.plan["stages"]:
            mark = "已完成" if is_unit_done(folded, st["id"]) else "未完成"
            lines.append(f"  - `{st['id']}` {st['name']}：{mark}")
    return "\n".join(lines)


METHODS_REPO_DIR = Path(__file__).resolve().parent / "methods"


def _stage_method_filename(session: str, unit_id: str) -> str:
    if unit_id == "1":
        return "需求承接.md"
    if unit_id == "2":
        return "需求规划.md"
    if unit_id == "3" or is_delivery_substage(unit_id):
        return "阶段交付.md"
    if is_fix_batch_unit(unit_id):
        return "修复.md"
    if unit_id == "4":
        return "环境验证.md"
    if unit_id == "5":
        return "上线准备.md"
    if unit_id == "6":
        return "采集分析复盘.md"
    if session == "裁决":
        return "裁决.md"
    if session == "跟进":
        return "跟进.md"
    return "阶段交付.md"


def load_methods_for_unit(
    session: str,
    unit_id: str,
    loop_home: str | None = None,
) -> dict[str, Any]:
    """R5-P1: Load 通用.md and <阶段或会话>.md.
    If <loop_home>/methods/<name> exists, it replaces the repo default whole-file."""
    user_methods_dir: Path | None = None
    try:
        home_str = loop_home if loop_home is not None else active_loop_home()
        if home_str and not (os.name != "nt" and is_windows_style_path(home_str)):
            user_methods_dir = Path(home_str) / "methods"
    except ValueError:
        user_methods_dir = None

    def _load_one(filename: str) -> tuple[str, str, str]:
        if user_methods_dir is not None:
            user_file = user_methods_dir / filename
            if user_file.is_file():
                return str(user_file), "个人", user_file.read_text(encoding="utf-8").strip()
        repo_file = METHODS_REPO_DIR / filename
        if repo_file.is_file():
            return str(repo_file), "默认", repo_file.read_text(encoding="utf-8").strip()
        return str(repo_file), "缺失", ""

    stage_fname = _stage_method_filename(session, unit_id)
    common_path, common_source, common_text = _load_one("通用.md")
    stage_path, stage_source, stage_text = _load_one(stage_fname)
    return {
        "common_file": "通用.md",
        "common_path": common_path,
        "common_source": common_source,
        "common_text": common_text,
        "stage_file": stage_fname,
        "stage_path": stage_path,
        "stage_source": stage_source,
        "stage_text": stage_text,
    }


def _render_methods_block(session: str, unit_id: str, tier: str, loop_home: str | None = None) -> str:
    m = load_methods_for_unit(session, unit_id, loop_home=loop_home)
    lines = [
        f"档位：{tier}（三档：直行 / 定型 / 实证）",
        "规则优先级（四层）：Loop 规范 > 工程规范 > 个人方法论 > Loop 默认方法论。",
        "方法论覆盖规则：本机 `<loop_home>/methods/` 同名文件整份替换仓库默认版；"
        "个人 `通用.md` 优先于个人 `<阶段>.md`（除非个人 `<阶段>.md` 写明「本阶段例外：」）；"
        "个人 `<阶段>.md` 优先于默认 `通用.md`。",
        "冲突声明：全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准。",
        f"--- 方法论：{m['common_file']}（来源：{m['common_source']}，路径：{m['common_path']}） ---",
        m["common_text"] or "（空）",
        f"--- 方法论：{m['stage_file']}（来源：{m['stage_source']}，路径：{m['stage_path']}） ---",
        m["stage_text"] or "（空）",
    ]
    return "\n".join(lines)


def render_brief_body(
    folded: FoldedIssue,
    session: str,
    unit_id: str,
    attempt: int,
    refs: list[str],
    workdir: str | dict[str, str] = "",
    reason_label: str = "",
    problems: list[str] | None = None,
    branch: str | None = None,
    carried_over_pr: dict[str, Any] | None = None,
    loop_home: str | None = None,
) -> tuple[str, str, list[str]]:
    """Render 5.3 brief with R5-S1, R5-P1, R5-P3, R5-R5, R5-R8 rules. Returns (title, body, done_when_list)."""
    issue_title = folded.issue["title"]
    issue_ref = folded.ref
    repos = (folded.intake or {}).get("repos")
    wd = workdir or default_workdir(folded.issue, unit_id, attempt, repos=repos)
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems) if is_fix_batch_unit(unit_id) else None
    task, done_when, st_name = _unit_task_and_done_when(folded, unit_id, problems_override=batch_problems)
    brief_key = f"brief:{unit_id}#{attempt}"
    fq_brief_key = format_fq_key(issue_ref, brief_key)
    title = session_title(issue_title, unit_id, attempt, stage_name=st_name, reason_label=reason_label)
    tier = folded.effective_plan_tier
    methods_block = _render_methods_block(session, unit_id, tier, loop_home=loop_home)

    if session == "裁决":
        policy = ruling_policy_for_unit(folded, unit_id)
        allowed_str = "、".join(sorted(policy["allowed_outcomes"]))
        opts_str = " / ".join(policy["ask_options"])
        body = "\n".join(
            [
                f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | 工作目录：{wd} | 身份：裁决会话 | 第 {attempt} 次 | 档位：{tier}",
                f"2. 要裁的事：refs={refs}",
                f"3. 授权范围：本次可交结论：{allowed_str}（越权结论脚本会拒收，5.2 I3）；超出授权时可在裁决文件写 recommendation（须在脚本固定选项 {opts_str} 内），待您裁决统一由调度代记，裁决会话禁止调用 loop ask。",
                f"4. 方法论与规则：\n{methods_block}",
                (
                    f"5. 交回：整个会话只允许运行一次 `loop ruling --brief {fq_brief_key} --file 裁决.md`；"
                    f"随后敲门铃：`{_format_bell_text(issue_title, unit_id, '裁决已记')}`。"
                    f"交回后立即冻结写权限并等待调度结束会话，简报已交回或已记 stopped 后不再接收任何记录。"
                ),
            ]
        )
        return title, body, done_when

    if session == "跟进":
        body = "\n".join(
            [
                f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | 工作目录：{wd} | 身份：跟进会话 | 第 {attempt} 次 | 档位：{tier}",
                f"2. 任务：{task}",
                f"3. 依据：refs={refs}",
                f"4. 方法论与规则：\n{methods_block}",
                (
                    f"5. 交回：在未记 stopped 前，有摘要或新承诺时记 `loop record follow --issue {issue_ref}`，新承诺敲搭档。"
                    f"停跟或收尾时由调度直接结束会话并清理拉取定时，简报已记 stopped 后不再接收任何记录。"
                ),
            ]
        )
        return title, body, done_when

    design_info = f"v{folded.design['version']} ({folded.design['hash']})" if folded.design else "见 issue 正文"
    dw_lines = "\n".join(f"  - C{i + 1}: {c}" for i, c in enumerate(done_when))
    if unit_id == "4":
        te_block = extract_test_expectations(folded.issue.get("body") or "")
        if te_block:
            dw_lines += f"\n  测试期望（TE）：\n{te_block}"

    ref_notes: list[str] = []
    for rk in refs:
        rec = folded.by_key.get(rk)
        if not rec:
            continue
        if rec["kind"] == "confirm":
            ref_notes.append(
                f"用户答复（{rk}）：decision={rec.get('decision', '')} choice={rec.get('choice', '')} answer={rec.get('answer', '')}"
            )
        elif rec["kind"] == "ruling":
            ref_notes.append(f"裁决（{rk}）：outcome={rec.get('outcome')} instructions={rec.get('instructions')}")
        elif rec["kind"] == "patrol":
            ref_notes.append(f"巡检（{rk}）：finding={rec.get('finding')} evidence={rec.get('evidence')}")
        elif rec["kind"] == "problem":
            ref_notes.append(f"问题（{rk}）：pid={rec.get('pid')} repro={rec.get('repro', '')}")
        elif rec["kind"] == "merge":
            detail = folded.comment_body_by_key.get(rk, "")
            ref_notes.append(
                f"合进基线失败（{rk}）：pr={rec.get('pr', '')} reason={rec.get('reason', '')}"
                + (f" 详情={detail}" if detail else "")
            )
    commitments = [f for f in folded.follows if f.get("action") == "新承诺"]
    if commitments:
        ref_notes.append(f"群新承诺：{len(commitments)} 条")
    if branch:
        ref_notes.append(f"干活分支：{branch}")
    if carried_over_pr is not None:
        ref_notes.append(
            f"沿用原分支与原 PR 接着改，保留既有审查意见（PR={carried_over_pr.get('pr')} @ {str(carried_over_pr.get('head', ''))[:8]}）"
        )
    ref_detail = ("；" + "；".join(ref_notes)) if ref_notes else ""

    boundary_extra = (
        "交付小阶段和修复会话不自己合基线：完成判定只到 PR 可合（CI 过、评审无阻塞），合进基线由调度在确认后执行，算同一次 attempt。"
        if is_merge_unit(unit_id)
        else ""
    )
    bundle_hint = ""
    if unit_id in {"1", "2"}:
        bundle_hint = "（设计正文通过回执 `design` 字段或 `--design-file` 一并交上，禁止直接调用 `loop design`）"
    elif is_merge_unit(unit_id):
        bundle_hint = "（逐轮评审结论通过回执 `reviews` 列表一并交上，禁止单独调用 `loop record review`）"
    elif unit_id == "4":
        bundle_hint = "（发现的问题与复测更新通过回执 `problems` 列表一并交上，禁止直接调用 `loop problem`）"

    head_branch_str = f" | 分支：{branch}" if branch else ""
    body = "\n".join(
        [
            f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | 工作目录：{wd}{head_branch_str} | 身份：{session}会话 | 第 {attempt} 次 | 档位：{tier}",
            f"2. 任务：{task}",
            f"3. 完成判定：\n{dw_lines}",
            f"4. 依据：设计版本 {design_info}；关联记录 refs={refs}{ref_detail}",
            f"5. 做法与方法论：\n{methods_block}",
            f"6. 边界：Git 操作只走 loop 脚本；工作会话全周期只允许提交一次 `loop receipt`，禁止直接调用 `loop design`/`loop problem`/`loop ask`/`loop record`；改需求、计划、验收要经搭档；子代理不写 Git、不对外说话。{boundary_extra}",
            (
                f"7. 交回：写回执文件并只运行一次 `loop receipt --brief {fq_brief_key} --file 回执.md`{bundle_hint}；"
                f"随后敲门铃：`{_format_bell_text(issue_title, unit_id, '回执已记')}`。"
                f"交回后立即冻结写权限并等待调度结束会话，简报已交回或已记 stopped 后不再接收任何记录。"
            ),
        ]
    )
    return title, body, done_when
