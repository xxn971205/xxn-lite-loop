"""Core folded data models, constants, regexes, and unit/session state helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar

from ..paths import (
    FIX_BATCH_RE,
    default_workdir,
    encode_repo_path,
    is_delivery_substage,
    is_fix_batch_unit,
    is_merge_unit,
)
from ..schema import (
    CorruptedRecord,
    DOWNGRADE_ASK_KEY_RE,
    LOOP_BLOCK_RE,
    MAINLINE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    TIER_ORDER,
    pr_token,
)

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
    "确认开工": "开",
    "合并进基线": "关",
    "合并主分支": "开",
}


ENTRY_ASK_RE = re.compile(r"^ask:入口:([^:]+):p(\d+):r(\d+)$")

MAINLINE_ASK_RE = re.compile(r"^ask:合并主分支:mainline:p(\d+):r([1-9]\d*)$")


BRIEF_KEY_RE = re.compile(r"^brief:(.+)#(\d+)$")


RECEIPT_KEY_RE = re.compile(r"^receipt:(.+)#(\d+)$")


REVIEW_KEY_RE = re.compile(r"^review:(.+)#(\d+)-r(\d+)$")


MERGE_FAIL_KEY_RE = re.compile(r"^merge:(.+)#(\d+):失败$")


UNFIXED_PROBLEM_TRIGGER_RE = re.compile(r"^(receipt:3\.修-B[1-9]\d*#\d+):([^:#]+)$")


PLAN_CHANGING_CHOICES = {"按裁决改计划", "改计划", "回需求规划"}


CLOSE_CHOICES = {"收尾（暂停）", "收尾（放弃）"}


RULING_UNIT_OPTIONS = ["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"]
MERGE_RELEASE_NOTICE = "合并只接受回执锁定的 PR 提交。若本轮没有锁定提交的回执，放行后会重新安排一轮交回。"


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
        return ["需求设计"]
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


def _branch_reset_requested(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> bool:
    if att.first_idx <= folded.cutoff_for(unit_id):
        return True
    ask_keys = list(att.asks)
    ruling_info = _latest_ruling_for_parent(folded, unit_id, att.attempt)
    if ruling_info is not None:
        ru_id, ru_att_n, _ = ruling_info
        ask_keys.extend(f"ask:{topic}:{ru_id}#{ru_att_n}" for topic in ("待您裁决", "改计划"))
    return any((folded.confirms_by_ask.get(key) or {}).get("reset") is True for key in ask_keys)


def compute_branch_lineage(
    folded: FoldedIssue,
    unit_id: str,
    next_attempt: int,
) -> tuple[int, bool, int | None]:
    """R5-R8 & P-4: Compute (lineage_round, should_carry_over_pr, prev_attempt_num) for `unit_id#next_attempt`.
    Default rework/handover keeps `-r<k>` and carries over open PR.
    A stop without host verification, redo cutoff, or explicit reset starts a new branch."""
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
    if prev_att.stop_unverified or _branch_reset_requested(folded, unit_id, prev_att):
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
    """Extract persisted human-readable text from a comment rendered by `render_record_comment`.

    Strips only the generated header line (`**【Loop】...**`) and the trailing
    `<!-- loop:v1 ... -->` protocol block so ordinary HTML comments and in-body
    lines starting with `**【Loop】` stay intact.
    """
    text = raw_body.strip()
    matches = list(LOOP_BLOCK_RE.finditer(text))
    if matches:
        last = matches[-1]
        if last.end() == len(text):
            text = text[:last.start()].rstrip()
        else:
            before = text[:last.start()].rstrip()
            after = text[last.end():].lstrip()
            text = f"{before}\n\n{after}".strip() if (before and after) else (before or after)
    head, sep, rest = text.partition("\n")
    head_clean = head.rstrip("\r")
    if head_clean.startswith("**【Loop】") and head_clean.endswith("**"):
        return rest.strip() if sep else ""
    return text.strip()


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
    claims: list[dict[str, Any]] = field(default_factory=list)
    active_root_claim: dict[str, Any] | None = None
    active_claims: dict[str, dict[str, Any]] = field(default_factory=dict)
    claim_high_water_seq: int = 0
    had_any_claim: bool = False

    @property
    def stop_unverified(self) -> bool:
        return self.stopped is not None and self.stopped.get("host_verified") is False


@dataclass
class FoldedProblem:
    pid: str
    latest_record: dict[str, Any]
    triage: str
    state: str
    baseline: str
    repro: str = ""
    smoke_repro: str = ""
    repo: str = ""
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
    _design_blocked_policy: ClassVar[Callable[[FoldedIssue, str, UnitAttempt | None], bool] | None] = None
    _design_invalidated_policy: ClassVar[Callable[[FoldedIssue, str, UnitAttempt | None], bool] | None] = None
    _latest_mainline_ask_policy: ClassVar[Callable[[FoldedIssue], dict[str, Any] | None] | None] = None

    @classmethod
    def bind_design_policies(
        cls,
        *,
        is_attempt_design_blocked: Callable[[FoldedIssue, str, UnitAttempt | None], bool],
        is_attempt_invalidated_by_design: Callable[[FoldedIssue, str, UnitAttempt | None], bool],
        latest_valid_mainline_ask: Callable[[FoldedIssue], dict[str, Any] | None] | None = None,
    ) -> None:
        """Register design & mainline policies from `engine.policies` without cyclic imports."""
        cls._design_blocked_policy = staticmethod(is_attempt_design_blocked)
        cls._design_invalidated_policy = staticmethod(is_attempt_invalidated_by_design)
        if latest_valid_mainline_ask is not None:
            cls._latest_mainline_ask_policy = staticmethod(latest_valid_mainline_ask)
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
    merge_evidence_errors: list[dict[str, Any]] = field(default_factory=list)

    confirmed_design_hash: str | None = None
    confirmed_te_hash: str | None = None
    confirmed_design_cid: int = 0
    confirmed_te_cid: int = 0
    design_baseline_established: bool = False
    design_confirmed_at_idx: int = -1

    unit_attempts: dict[str, dict[int, UnitAttempt]] = field(default_factory=dict)
    ruling_units_by_parent: dict[tuple[str, int], list[str]] = field(default_factory=dict)
    ruling_units_by_problem: dict[str, list[str]] = field(default_factory=dict)
    unrecognized_ruling_units: list[str] = field(default_factory=list)
    inflight_briefs: set[str] = field(default_factory=set)
    takeover_pending: bool = False
    claim_high_water: dict[tuple[str, int], int] = field(default_factory=dict)
    claim_latest_root_key: dict[tuple[str, int], str] = field(default_factory=dict)
    attempts_with_any_claim: set[tuple[str, int]] = field(default_factory=set)

    def record_order(self, key: str) -> tuple[int, int]:
        return (self.comment_id_by_key.get(key, -1), 0)

    def plan_repos(self, plan: dict[str, Any]) -> dict[str, str]:
        """Index participants by case-insensitive identity, preferring issue and intake spelling."""
        repos = {}
        for repo in (self.issue["repo"], *resolve_brief_repos(self)):
            repos.setdefault(repo.casefold(), repo)
        for stage in plan["stages"]:
            repo = stage.get("repo")
            if isinstance(repo, str) and repo.strip():
                repos.setdefault(repo.strip().casefold(), repo.strip())
        return repos

    def repo_track(self, repo: str) -> dict[str, Any]:
        tracks = (self.plan or {}).get("repo_tracks", {})
        return next((binding for name, binding in tracks.items() if name.casefold() == repo.casefold()), {})

    def upstream_branches(self, repo: str) -> tuple[str, ...] | None:
        binding = self.repo_track(repo)
        if not binding:
            return None
        return tuple(dict.fromkeys((binding["release_branch"], binding["base_branch"])))

    def previous_plan_bases(self) -> dict[str, str | None]:
        """Remember the last effective start per participant, including default-branch plans."""
        bases: dict[str, str | None] = {}
        for _, plan in self.plans:
            bases.update(dict.fromkeys(self.plan_repos(plan)))
            for repo, binding in plan.get("repo_tracks", {}).items():
                bases[repo.casefold()] = binding["base_branch"]
        return bases

    def plan_effective_up_to(self, at_idx: int) -> dict[str, Any] | None:
        """Return the latest effective plan with `eff_idx <= at_idx` without falling back to future plans."""
        chosen: dict[str, Any] | None = None
        for eff_idx, pl in self.plans:
            if eff_idx <= at_idx:
                chosen = pl
        return chosen

    def plan_effective_at(self, at_idx: int) -> dict[str, Any] | None:
        """5.2 I2 (R4-N6): Return the effective plan at record index `at_idx`."""
        chosen = self.plan_effective_up_to(at_idx)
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
                if self._design_blocked_policy is None:
                    raise RuntimeError("FoldedIssue design policies are not bound")
                if self._design_blocked_policy(self, u_part, att_obj):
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
        if self._design_invalidated_policy is None:
            raise RuntimeError("FoldedIssue design policies are not bound")
        out = []
        for k, a in self.asks.items():
            if k in self.confirms_by_ask:
                continue
            if self.is_ask_voided_by_redo(a):
                continue
            if self.is_merge_ask_superseded(k):
                continue
            if MAINLINE_ASK_KEY_RE.fullmatch(k) and self._latest_mainline_ask_policy is not None:
                latest_ml = self._latest_mainline_ask_policy(self)
                if latest_ml is None or latest_ml.get("key") != k:
                    continue
            st = a.get("stage") or ""
            att_n = a.get("attempt")
            if st and att_n is not None:
                if is_merge_unit(st):
                    att_obj = (self.unit_attempts.get(st) or {}).get(int(att_n))
                    if self._design_invalidated_policy(self, st, att_obj):
                        continue
                elif st.startswith("裁决:"):
                    parent = _ruling_unit_parent(self, st)
                    if parent is not None:
                        p_u, p_a = parent
                        p_att = (self.unit_attempts.get(p_u) or {}).get(p_a)
                        if self._design_invalidated_policy(self, p_u, p_att):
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
        kind in {"receipt", "ruling", "review", "claim"}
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


def is_inflight_delivered(folded: FoldedIssue, unit_id: str, att: UnitAttempt) -> bool:
    return bool(att.brief and att.brief["key"] in folded.inflight_briefs and att.receipt is not None and att.stopped is None)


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


def _expected_issue_base_branch(issue: dict[str, Any]) -> str:
    explicit = issue.get("baseline_branch")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return default_baseline_branch(issue)


def is_valid_issue_baseline_branch(issue: dict[str, Any], actual_base: str) -> bool:
    """Validate that a non-empty `actual_base` exactly matches the issue's `loop/*` demand baseline."""
    expected_base = _expected_issue_base_branch(issue)
    return bool(actual_base) and actual_base.startswith("loop/") and actual_base == expected_base


def resolve_brief_repos(folded: FoldedIssue, brief_rec: dict[str, Any] | None = None) -> list[str]:
    """Deduplicated order-preserving participating repos for a brief/open-session action."""
    if isinstance(brief_rec, dict):
        rec_repos = brief_rec.get("repos")
        if isinstance(rec_repos, list):
            cleaned = list(dict.fromkeys(r.strip() for r in rec_repos if isinstance(r, str) and r.strip()))
            if cleaned:
                return cleaned
    intake_repos = (folded.intake or {}).get("repos")
    if isinstance(intake_repos, list):
        cleaned = list(dict.fromkeys(r.strip() for r in intake_repos if isinstance(r, str) and r.strip()))
        if cleaned:
            return cleaned
    return [folded.issue["repo"]]


def delivery_pr_problem(att: UnitAttempt, pr: dict[str, Any] | None) -> str | None:
    receipt = att.receipt
    already_merged = pr is not None and pr.get("merged") is True and pr.get("state") == "merged"
    if not already_merged and (receipt is None or att.late_delivery):
        return "本轮没有有效回执，请重新交回"
    if receipt is None or "delivery_pr" not in receipt:
        return None if already_merged else "回执未记录交回时的 PR 提交，请重新交回"
    bound = receipt["delivery_pr"]
    if bound is None:
        return "交回时未找到 PR，请先创建 PR，再重新交回"
    if pr and pr.get("head") and (pr.get("pr"), pr["head"]) != (bound["pr"], bound["head"]):
        return f"PR 或提交与交回时绑定的 {bound['pr']} @ {bound['head']} 不一致，请重新交回"
    return None


def collect_merge_evidence_errors(folded: FoldedIssue) -> list[dict[str, Any]]:
    """B1/B2: Collect merge evidence anomalies on each merge unit's active latest attempt only."""
    prs = folded.issue.get("prs") or {}
    expected_base = _expected_issue_base_branch(folded.issue)
    errors: list[dict[str, Any]] = []
    for unit_id in sorted(folded.unit_attempts.keys()):
        if not is_merge_unit(unit_id):
            continue
        att = folded.effective_latest_attempt(unit_id)
        if att is None or att.merge_failure is not None:
            continue
        ua_key = f"{unit_id}#{att.attempt}"
        pr_entry = prs.get(ua_key)
        if not isinstance(pr_entry, dict):
            continue
        if pr_entry.get("merged_by") and pr_entry.get("merged_by") != ua_key:
            continue
        if pr_entry.get("error"):
            errors.append({"unit": unit_id, "attempt": att.attempt, "ua_key": ua_key, "reason": str(pr_entry["error"])})
            continue
        if pr_entry.get("merge_order_unknown") is True:
            reason = str(pr_entry.get("detail") or f"{ua_key} 合并时间与关键评论同秒或缺少可信顺序证据，拿不准就停")
            errors.append({"unit": unit_id, "attempt": att.attempt, "ua_key": ua_key, "reason": reason})
            continue
        if pr_entry.get("state") == "merged" and bool(pr_entry.get("merged")):
            delivery_problem = delivery_pr_problem(att, pr_entry)
            if delivery_problem:
                errors.append({"unit": unit_id, "attempt": att.attempt, "ua_key": ua_key, "reason": delivery_problem})
                continue
            info = folded.merged_prs.get(ua_key)
            actual_base = str(
                pr_entry.get("base_branch")
                or (info.get("base_branch") if isinstance(info, dict) else "")
                or ""
            )
            if actual_base and not is_valid_issue_baseline_branch(folded.issue, actual_base):
                errors.append(
                    {
                        "unit": unit_id,
                        "attempt": att.attempt,
                        "ua_key": ua_key,
                        "reason": f"{ua_key} 已合并 PR 的目标基线为 {actual_base!r}，与期望基线 {expected_base!r} 不符",
                    }
                )
                continue
            after_cid = info.get("after_comment_id") if isinstance(info, dict) else None
            if not isinstance(after_cid, int) or isinstance(after_cid, bool):
                errors.append(
                    {
                        "unit": unit_id,
                        "attempt": att.attempt,
                        "ua_key": ua_key,
                        "reason": f"{ua_key} 平台 PR 已合并但缺少可信合并顺序证据（after_comment_id），禁止兜底猜测",
                    }
                )
    for ml_key, ml_entry in sorted(prs.items()):
        if (
            isinstance(ml_key, str)
            and ml_key.startswith("mainline:")
            and isinstance(ml_entry, dict)
            and ml_entry.get("merge_order_unknown") is True
        ):
            errors.append(
                {
                    "unit": "mainline",
                    "attempt": 0,
                    "ua_key": ml_key,
                    "reason": str(ml_entry.get("detail") or f"{ml_key} 存在未决主干合并记录，请先恢复后再推进"),
                }
            )
    return errors
