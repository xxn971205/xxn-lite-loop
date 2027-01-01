"""Role authorization matrix and structural/contextual record validation (5.1 & 5.3)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .design_validate import ValidationError, _is_placeholder
from .follow import validate_follow_record
from .follow_state import validate_interval_minutes
from .paths import (
    DELIVERY_SUBSTAGE_RE,
    is_delivery_substage,
    is_fix_batch_unit,
    is_merge_unit,
    unit_to_session_role,
)
from .verification_scope import scope_error
from .track_rules import matches_branch, parse_repo_tracks
from .schema_core import (
    AUTO_CLOSE_RE,
    CLAIM_KEY_RE,
    COMMON_FIELDS,
    DOWNGRADE_ASK_KEY_RE,
    ENTRY_ASK_KEY_RE,
    ENUM_RULES,
    KIND_SCHEMAS,
    MAINLINE_ASK_KEY_RE,
    VALID_BY,
    VALID_CLAIM_MODES,
    VALID_CONFIRM_NODES,
    VALID_CONFIRM_SWITCH_VALUES,
    VALID_FIX_VALUES,
    VALID_GATES,
    VALID_GATE_VALUES,
    VALID_RULING_TRIAGE_VALUES,
    expected_done_when_ids,
    is_valid_mainline_targets,
    is_valid_pid,
    is_valid_stage_id,
    plan_tracks_error,
    validate_record_core_schema,
    validate_repair_fields,
    validate_review_blocking_items,
)


def check_record_role_authorization(
    record: dict[str, Any],
    by_key: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """5.1 '谁能写' matrix & I5 check. Returns error message if unauthorized, else None."""
    kind = record.get("kind")
    by = record.get("by")
    stage = record.get("stage") or ""
    attempt = record.get("attempt")
    key = record.get("key") or ""
    refs = record.get("refs") or []

    if kind == "intake":
        if by != "搭档":
            return f"intake 只能由搭档写入，收到 by={by!r}"
    elif kind == "design":
        if by == "搭档":
            pass
        elif by == "阶段" and stage in {"1", "2"}:
            pass
        else:
            return f"design 只能由搭档或阶段 1/2 会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "plan":
        if by != "搭档":
            return f"plan 只能由搭档写入，收到 by={by!r}"
    elif kind == "run":
        if by != "搭档":
            return f"run 只能由搭档写入，收到 by={by!r}"
    elif kind == "brief":
        if by != "调度":
            return f"brief 只能由调度写入，收到 by={by!r}"
    elif kind == "receipt":
        if by not in {"阶段", "修复", "复盘"}:
            return f"receipt 只能由阶段/修复/复盘会话写入，收到 by={by!r}"
        if not stage or unit_to_session_role(stage) != by:
            return f"receipt 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "review":
        if by not in {"阶段", "修复"}:
            return f"review 只能由交付小阶段或修复会话写入，收到 by={by!r}"
        if not (is_delivery_substage(stage) or is_fix_batch_unit(stage)):
            return f"review 只能由交付小阶段或修复批次（3.修-B<k>）会话写入，收到 stage={stage!r}"
        if unit_to_session_role(stage) != by:
            return f"review 角色 {by!r} 与单元 {stage!r} 不匹配"
    elif kind == "problem":
        if by == "阶段" and stage == "4":
            pass
        elif by == "搭档":
            if record.get("triage") != "修" or record.get("state") != "待修":
                return f"搭档代记 problem 必须固定为 triage='修' 且 state='待修'，收到 triage={record.get('triage')!r}, state={record.get('state')!r}（R5-R9）"
        else:
            return f"problem 只能由阶段 4 会话随回执提交或搭档代记，收到 by={by!r}, stage={stage!r}"
    elif kind == "ruling":
        if by != "裁决" or not stage.startswith("裁决:"):
            return f"ruling 只能由裁决会话写入，收到 by={by!r}, stage={stage!r}"
    elif kind == "ask":
        if by == "调度":
            pass
        elif by == "搭档":
            if not (
                ENTRY_ASK_KEY_RE.match(key)
                or DOWNGRADE_ASK_KEY_RE.match(key)
                or MAINLINE_ASK_KEY_RE.fullmatch(key)
            ):
                return f"搭档只能用 loop reask 重问入口卡点/主干合并确认或用 loop ask-downgrade 发起降档确认，收到 key={key!r}"
        else:
            return f"ask 不能由 {by!r} 写入（R5-S1：裁决会话禁止自写 ask，待您裁决统一由调度代记）"
    elif kind == "confirm":
        if by in {"用户", "模拟用户"}:
            pass
        elif by == "偏好":
            if not key.startswith("confirm:自动:") or record.get("decision") != "同意" or record.get("choice"):
                return f"by=偏好 只能用于自动通过确认，收到 key={key!r}"
        else:
            return f"confirm 的 by 只能是 用户/模拟用户/偏好，收到 by={by!r}"
    elif kind == "follow":
        action = record.get("action")
        if by == "搭档":
            if action not in {"开始", "停"}:
                return f"搭档只能写 follow 开始/停，收到 action={action!r}"
        elif by == "调度":
            if action != "停":
                return f"调度只能写收尾时的 follow 停，收到 action={action!r}"
        elif by == "跟进":
            if action not in {"摘要", "新承诺"}:
                return f"跟进会话只能写 follow 摘要/新承诺，收到 action={action!r}"
            if stage and stage != "跟进":
                return f"跟进会话写 follow 时 stage 必须为 '跟进'，收到 stage={stage!r}"
        else:
            return f"follow 不能由 {by!r} 写入"
    elif kind == "patrol":
        if by != "巡检":
            return f"patrol 只能由巡检写入，收到 by={by!r}"
    elif kind == "bell":
        if by != "调度":
            return f"bell 只能由调度写入，收到 by={by!r}"
    elif kind == "merge":
        if by != "调度":
            return f"merge 失败记录只能由调度经 loop merge 写入，收到 by={by!r}"
    elif kind == "stopped":
        if by != "调度":
            return f"stopped 只能由调度经 loop stop 写入，收到 by={by!r}"
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            return f"stopped 必须包含非空 stage 与正整数 attempt，收到 stage={stage!r}, attempt={attempt!r}"
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            return f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}"
        if expected_brief not in refs:
            return f"stopped.refs 必须包含 {expected_brief!r}，收到 refs={refs!r}"
    elif kind == "void":
        if by != "搭档":
            return f"void 只能由搭档写入，收到 by={by!r}"
    elif kind == "close":
        if by not in {"搭档", "调度"}:
            return f"close 只能由搭档或调度写入，收到 by={by!r}"
    elif kind == "ledger":
        pass
    elif kind == "claim":
        if by not in {"阶段", "修复", "裁决", "复盘", "跟进"}:
            return f"claim 只能由单元会话角色（阶段/修复/裁决/复盘/跟进）写入，收到 by={by!r}"
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            return f"claim 必须包含非空 stage 与正整数 attempt，收到 stage={stage!r}, attempt={attempt!r}"
        if unit_to_session_role(stage) != by:
            return f"claim 角色 {by!r} 与单元 {stage!r} 不匹配"
    else:
        return f"未知记录类型 kind={kind!r}"

    # Unit session brief-ownership cross-check (5.1 剩余风险 & I5 & R5-S1)
    is_unit_record = (
        kind in {"receipt", "review", "ruling", "claim"}
        or (kind == "problem" and by == "阶段")
        or (kind == "design" and by == "阶段")
        or (kind == "follow" and by == "跟进")
    )
    if is_unit_record and stage and attempt is not None:
        own_brief_key = f"brief:{stage}#{attempt}"
        for rk in refs:
            if isinstance(rk, str) and rk.startswith("brief:") and rk != own_brief_key:
                return f"单元会话记录 {key!r} 引用了他人简报 {rk!r}（自身简报应为 {own_brief_key!r}）"
        if by_key is not None and own_brief_key in by_key:
            b_rec = by_key[own_brief_key]
            if b_rec.get("session") and b_rec.get("session") != by:
                return f"记录 {key!r} 的角色 {by!r} 与简报 {own_brief_key!r} 的 session={b_rec.get('session')!r} 不符"

    return None


def _check_auto_close_keywords(record: dict[str, Any], body: str) -> None:
    if AUTO_CLOSE_RE.search(body or ""):
        raise ValidationError("正文包含自动关单关键词（Close/Fix/Resolve #<num>），请改用 Loop: <主仓>#<号>")
    for item in record.get("outputs") or []:
        if isinstance(item, str) and AUTO_CLOSE_RE.search(item):
            raise ValidationError("outputs 包含自动关单关键词（Close/Fix/Resolve #<num>），已拒绝")


_EVIDENCE_PREFIX = re.compile(r"^(?:(?:[-*+•·>]|\[[ xX]?\])\s*|\d+[.)](?:\s+|$))+")


def _is_placeholder_receipt_evidence(evidence: Any) -> bool:
    if not isinstance(evidence, str):
        return True
    return all(_is_placeholder(_EVIDENCE_PREFIX.sub("", line.strip())) for line in evidence.splitlines())


def resolve_plan_tracks(
    plan: Mapping[str, Any], repos: Mapping[str, str], entries: Mapping[str, Any],
) -> dict[str, dict[str, str | None]]:
    requested = {name.casefold(): value for name, value in plan.get("repo_tracks", {}).items()}
    if unknown := requested.keys() - repos:
        raise ValidationError(f"plan.repo_tracks 含非参与仓 {sorted(unknown)}")
    configs = {name.strip().casefold(): entry for name, entry in entries.items()}
    resolved = {}
    for key, repo in sorted(repos.items()):
        path = f"plan.repo_tracks[{repo!r}]"
        rules = parse_repo_tracks(configs.get(key, {}), repo=repo)
        if not rules.tracks:
            if key in requested:
                raise ValidationError(f"{path} 未配置 tracks，请省略该仓并沿用平台默认分支")
            continue
        binding = requested.get(key, {})
        track = binding.get("track", rules.default_track)
        if track not in rules.tracks:
            raise ValidationError(f"{path}.track 必须指定该仓已声明的轨道")
        spec = rules.tracks[track]
        base = binding.get("base_branch", spec.default_base)
        test = binding.get("test_branch", spec.default_test)
        release = binding.get("release_branch", spec.default_release or base)
        for field, branch, patterns in (
            ("base_branch", base, spec.base),
            ("test_branch", test, spec.test),
            ("release_branch", release, spec.release),
        ):
            if field == "test_branch" and branch is None:
                continue
            if not branch or not matches_branch(patterns, branch):
                raise ValidationError(f"{path}.{field} 必须指定命中轨道 {track!r} 规则的分支，收到 {branch!r}")
        resolved[repo] = {"track": track, "base_branch": base, "test_branch": test, "release_branch": release}
    if error := plan_tracks_error(resolved, snapshot=True):
        raise ValidationError(error)
    return resolved


def validate_record(
    record: dict[str, Any],
    body: str = "",
    *,
    carry_over_rework: bool = False,
    require_receipt_evidence: bool = False,
) -> dict[str, Any]:
    """Validate a record payload strictly against 5.1 / 5.3 rules."""
    kind = record.get("kind")
    if kind not in KIND_SCHEMAS:
        raise ValidationError(f"未知的记录类型 kind={kind!r}")

    if record.get("v") != 1:
        raise ValidationError(f"不支持的版本 v={record.get('v')!r}")

    key = record.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ValidationError("缺少必填公共字段 key")

    by = record.get("by")
    if by not in VALID_BY:
        raise ValidationError(f"非法的公共字段 by={by!r}，允许值：{sorted(VALID_BY)}")

    stage = record.get("stage", "")
    if not isinstance(stage, str):
        raise ValidationError(f"stage 必须为字符串，收到 {stage!r}")
    if stage and ("/" in stage or "+" in stage):
        raise ValidationError(f"逻辑单元 ID（stage）禁止包含 '/' 或 '+'，收到 {stage!r}")

    attempt = record.get("attempt")
    if attempt is not None and (not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0):
        raise ValidationError(f"attempt 必须为非负整数，收到 {attempt!r}")

    refs = record.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
        raise ValidationError("refs 必须为字符串列表")

    schema = KIND_SCHEMAS[kind]
    allowed_fields = COMMON_FIELDS | schema["required"] | schema["optional"]
    unknown = set(record.keys()) - allowed_fields
    if unknown:
        raise ValidationError(f"kind={kind} 包含定稿未定义的未知字段：{sorted(unknown)}")

    missing = [
        f
        for f in sorted(schema["required"])
        if f not in record or record[f] is None or (record[f] == "" and f != "missing")
    ]
    if missing:
        raise ValidationError(f"kind={kind} 缺少必填字段：{missing}")

    # Enum checks
    for (ekind, efield), valid_vals in ENUM_RULES.items():
        if kind == ekind and efield in record and record[efield] is not None:
            if not isinstance(record[efield], str) or record[efield] not in valid_vals:
                raise ValidationError(
                    f"kind={kind} 字段 {efield}={record[efield]!r} 非法，允许值：{sorted(valid_vals)}"
                )

    if error := validate_repair_fields(record):
        raise ValidationError(error)

    # Kind-specific deep checks
    if kind == "confirm":
        if by not in {"用户", "模拟用户", "偏好"}:
            raise ValidationError(f"confirm 记录的 by 必须为 '用户'、'模拟用户' 或 '偏好'，收到 {by!r}")
        if not record.get("decision") and not record.get("choice"):
            raise ValidationError("confirm 记录必须填写 decision（同意/拒绝）或 choice（ask 选项）")
        if by == "偏好":
            if record.get("decision") != "同意" or record.get("choice"):
                raise ValidationError("by=偏好 的自动确认记录必须固定为 decision=同意 且不能填 choice")
        is_merge_confirm = key.startswith("confirm:ask:合并进基线:") or key.startswith("confirm:自动:合并进基线:")
        if is_merge_confirm and record.get("decision") == "同意":
            if not isinstance(record.get("pr"), str) or not record["pr"].strip():
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 pr（R4-I2/R5-R6）")
            if not isinstance(record.get("head"), str) or len(record["head"].strip()) < 8:
                raise ValidationError("合并进基线的确认记录（含自动通过）必须绑定 head SHA（至少 8 位）（R4-I2/R5-R6）")
        if "reset" in record and record["reset"] is not None:
            if not isinstance(record["reset"], bool):
                raise ValidationError("confirm.reset 必须为布尔值（R5-R8）")
        if "targets" in record:
            if not is_valid_mainline_targets(record["targets"]):
                raise ValidationError("confirm.targets 必须为非空映射 {repo: {base_branch, head(40位SHA)}}")
        if "delegate_merge" in record:
            if type(record["delegate_merge"]) is not bool:
                raise ValidationError("confirm.delegate_merge 必须为布尔值")
            if record["delegate_merge"] is True:
                if by not in {"用户", "模拟用户"}:
                    raise ValidationError("confirm.delegate_merge=true 仅允许由用户或模拟用户确认")
                if record.get("decision") != "同意":
                    raise ValidationError("confirm.delegate_merge=true 仅允许用于 decision='同意' 的确认")
                if not is_valid_mainline_targets(record.get("targets")):
                    raise ValidationError("confirm.delegate_merge=true 必须绑定完整有效的 confirm.targets 快照")

    elif kind == "plan":
        if error := plan_tracks_error(record.get("repo_tracks", {})):
            raise ValidationError(error)
        stages = record["stages"]
        if not isinstance(stages, list) or not stages:
            raise ValidationError("plan.stages 必须为非空列表")
        seen_ids: set[str] = set()
        delivery_nums: list[int] = []
        has_placeholder_3 = False
        for s in stages:
            if not isinstance(s, dict):
                raise ValidationError("plan.stages 元素必须为对象")
            for req in ("id", "name", "task", "done_when"):
                if req not in s:
                    raise ValidationError(f"plan.stages 项缺少字段 {req}")
            sid = str(s["id"])
            if sid == "6":
                raise ValidationError("plan.stages 不能含 6（复盘由 retro 开关决定，收尾后才注入）")
            if not is_valid_stage_id(sid):
                raise ValidationError(f"plan.stages[].id={sid!r} 非法，只能是 1、2、3、3.1…3.N、4、5")
            if sid in seen_ids:
                raise ValidationError(f"plan.stages 包含重复阶段 id={sid!r}")
            seen_ids.add(sid)
            if sid == "3":
                has_placeholder_3 = True
            else:
                m_sub = DELIVERY_SUBSTAGE_RE.match(sid)
                if m_sub:
                    delivery_nums.append(int(m_sub.group(1)))
            if "full_retest" in s and (sid != "4" or type(s["full_retest"]) is not bool):
                raise ValidationError("full_retest 仅允许阶段 4 的布尔值")
            done_when = s["done_when"]
            if not isinstance(done_when, list):
                raise ValidationError("plan.stages[].done_when 必须为列表")
            for idx, item in enumerate(done_when):
                if isinstance(item, str):
                    if not item.strip():
                        raise ValidationError(
                            f"plan.stages[{sid}].done_when[{idx}] 必须为非空字符串，收到 {item!r}"
                        )
                elif isinstance(item, dict):
                    if "id" in item and (not isinstance(item["id"], str) or not item["id"].strip()):
                        raise ValidationError(
                            f"plan.stages[{sid}].done_when[{idx}].id 必须为非空字符串，收到 {item['id']!r}"
                        )
                    has_non_empty_desc = any(
                        isinstance(v, str) and bool(v.strip())
                        for k, v in item.items()
                        if k != "id"
                    )
                    if not has_non_empty_desc:
                        raise ValidationError(
                            f"plan.stages[{sid}].done_when[{idx}] 对象必须包含非空判定说明，收到 {item!r}"
                        )
                else:
                    raise ValidationError(
                        f"plan.stages[{sid}].done_when[{idx}] 必须为非空字符串或有效判定对象，收到 {item!r}"
                    )
            if any(isinstance(c, dict) and {"verify_from", "verify_at", "impact_ids", "change"} & c.keys()
                   for c in done_when):
                raise ValidationError("计划不可预填引擎生成的复验字段")
            if sid != "3" and not done_when:
                raise ValidationError(
                    f"plan.stages[{sid}].done_when 不能为空，非占位阶段至少需 1 条完成判定"
                )
        if has_placeholder_3 and delivery_nums:
            raise ValidationError("plan.stages 中占位 3 不能和 3.k 同时出现")
        if delivery_nums:
            expected_nums = list(range(1, len(delivery_nums) + 1))
            if delivery_nums != expected_nums:
                raise ValidationError(
                    f"plan.stages 交付小阶段必须从 3.1 起连续编号，不能跳号（收到 {[f'3.{n}' for n in delivery_nums]}）"
                )
        gates = record["gates"]
        if not isinstance(gates, dict):
            raise ValidationError("plan.gates 必须为对象")
        unknown_gates = set(gates.keys()) - VALID_GATES
        if unknown_gates:
            raise ValidationError(f"plan.gates 包含未知卡点：{sorted(unknown_gates)}")
        for gk, gv in gates.items():
            if gv not in VALID_GATE_VALUES:
                raise ValidationError(f"plan.gates[{gk}]={gv!r} 非法，应为 停 或 自动")
        if "confirm" in record and record["confirm"] is not None:
            confirm_cfg = record["confirm"]
            if not isinstance(confirm_cfg, dict):
                raise ValidationError("plan.confirm 必须为对象")
            unknown_nodes = set(confirm_cfg.keys()) - VALID_CONFIRM_NODES
            if unknown_nodes:
                raise ValidationError(f"plan.confirm 包含未知确认节点：{sorted(unknown_nodes)}")
            for ck, cv in confirm_cfg.items():
                if cv not in VALID_CONFIRM_SWITCH_VALUES:
                    raise ValidationError(f"plan.confirm[{ck}]={cv!r} 非法，应为 开 或 关")
            if confirm_cfg.get("合并主分支") == "关":
                raise ValidationError("plan.confirm.合并主分支 不能为关（第 8 条：合并主分支由人执行）")
        for bfield in ("retro", "prod_verify"):
            if bfield in record and record[bfield] is not None:
                if not isinstance(record[bfield], bool):
                    raise ValidationError(f"plan.{bfield} 必须为布尔值")
        if "mainline_merge" in record and type(record["mainline_merge"]) is not bool:
            raise ValidationError("plan.mainline_merge 必须为布尔值")
        if "review_limit" in record and record["review_limit"] is not None:
            if (
                not isinstance(record["review_limit"], int)
                or isinstance(record["review_limit"], bool)
                or record["review_limit"] < 1
            ):
                raise ValidationError("plan.review_limit 必须为正整数")
        if "follow_interval_minutes" in record and record["follow_interval_minutes"] is not None:
            validate_interval_minutes(record["follow_interval_minutes"], "plan.follow_interval_minutes")
        if "redo" in record and record["redo"] is not None:
            if not isinstance(record["redo"], list) or not all(isinstance(x, str) for x in record["redo"]):
                raise ValidationError("plan.redo 必须为阶段 id 字符串列表")

    elif kind == "brief":
        if "follow_mode" in record and record.get("session") != "跟进":
            raise ValidationError("仅跟进简报可指定 follow_mode")
        dw = record["done_when"]
        if not isinstance(dw, list) or not dw:
            raise ValidationError("brief.done_when 必须为非空列表")
        wd = record.get("workdir")
        if wd is not None and not isinstance(wd, (str, dict, list)):
            raise ValidationError("brief.workdir 必须为字符串、列表或跨仓映射")
        probs = record.get("problems")
        if probs is not None:
            if not isinstance(probs, list) or not probs or not all(isinstance(p, str) and p.strip() for p in probs):
                raise ValidationError("brief.problems 必须为非空问题 pid 字符串列表")
        if "repos" in record:
            b_repos = record["repos"]
            if not isinstance(b_repos, list) or not b_repos or not all(isinstance(r, str) and r.strip() for r in b_repos):
                raise ValidationError("brief.repos 必须为非空仓名字符串列表")
        if is_fix_batch_unit(stage) and not probs:
            raise ValidationError("修复批次（3.修-B<k>）简报必须包含冻结的问题清单 problems（R4-S2）")

    elif kind == "receipt":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("receipt.late 必须为布尔值（P-1）")
        if "delivery_pr" in record:
            delivery = record["delivery_pr"]
            if not (is_delivery_substage(stage) or is_fix_batch_unit(stage)) or (
                delivery is not None
                and (
                    not isinstance(delivery, dict)
                    or delivery.keys() != {"pr", "head"}
                    or any(not isinstance(v, str) or not v.strip() for v in delivery.values())
                )
            ):
                raise ValidationError("receipt.delivery_pr 仅用于交付或修复回执，须为 {pr, head} 或 null")
        status = record["status"]
        checks = record.get("checks")
        if checks is not None:
            if not isinstance(checks, list):
                raise ValidationError("receipt.checks 必须为列表")
            seen_ids: set[str | int] = set()
            for idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    raise ValidationError(f"receipt.checks[{idx}] 必须为对象")
                if set(chk.keys()) - {"id", "ok", "evidence"}:
                    raise ValidationError(f"receipt.checks[{idx}] 包含未知字段")
                if "id" not in chk or "ok" not in chk or "evidence" not in chk:
                    raise ValidationError(f"receipt.checks[{idx}] 缺少 id/ok/evidence")
                cid = chk["id"]
                archived_number = record.get("late") is True and type(cid) is int
                if not archived_number and (not isinstance(cid, str) or not cid.strip()):
                    raise ValidationError(f"receipt.checks[{idx}].id 必须为非空字符串")
                if cid in seen_ids:
                    raise ValidationError(f"receipt.checks[{idx}].id 重复：{cid!r}")
                seen_ids.add(cid)
                if not isinstance(chk["ok"], bool):
                    raise ValidationError(f"receipt.checks[{idx}].ok 必须为布尔值")

        fixes = record.get("fixes")
        if is_fix_batch_unit(stage):
            if not isinstance(fixes, dict) or not fixes:
                raise ValidationError("修复批次（3.修-B<k>）回执必填 fixes（清单里每个问题写 修好/没修好）（5.1/5.3 R4）")
            for pid, fv in fixes.items():
                if not isinstance(pid, str) or not pid.strip() or fv not in VALID_FIX_VALUES:
                    raise ValidationError(
                        f"receipt.fixes[{pid!r}]={fv!r} 非法，修复结果只能是 {sorted(VALID_FIX_VALUES)}"
                    )
            if status == "完成" or (status == "待确认" and record.get("after_confirm") == "完成"):
                if not any(v == "修好" for v in fixes.values()):
                    raise ValidationError("修复批次交完成至少要修好一个问题，一个都没修好请交卡住（reason: 失败）（5.1/5.3 R4）")
        else:
            if fixes is not None:
                raise ValidationError("fixes 字段只能在修复批次（3.修-B<k>）回执中填写")

        if status == "完成" or (status == "待确认" and record.get("after_confirm") == "完成"):
            mode = "status=完成" if status == "完成" else "status=待确认 且 after_confirm=完成"
            if not checks:
                raise ValidationError(f"{mode} 时必须提供 checks")
            reports_problems = stage == "4" and record.get("result") == "有问题"
            if reports_problems or require_receipt_evidence:
                for idx, check in enumerate(checks):
                    cid = check["id"]
                    evidence = check["evidence"]
                    missing = (
                        _is_placeholder_receipt_evidence(evidence) if require_receipt_evidence
                        else not isinstance(evidence, str) or _is_placeholder(evidence)
                    )
                    if missing:
                        raise ValidationError(f"回执 {cid} 的 evidence 不能为空或占位符：{evidence!r}")
            failed = [c["id"] for c in checks if not c["ok"]]
            if failed and not reports_problems:
                raise ValidationError(f"{mode} 时存在 ok=false 的检查项 {failed}，不能自放行，请改成 status=卡住")

        if status == "完成":
            for forbidden in ("reason", "question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=完成 时不能填写 {forbidden}")
            if stage == "4":
                if record.get("result") not in {"通过", "有问题"}:
                    raise ValidationError("环境验证（阶段 4）完成回执必须填写 result（通过/有问题）")
            else:
                if record.get("result"):
                    raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

        elif status == "卡住":
            if not record.get("reason"):
                raise ValidationError("status=卡住 时必须填写 reason（卡住/争议/失败）")
            if not (body or "").strip():
                raise ValidationError("status=卡住 时正文必须写明尝试过什么")
            for forbidden in ("question", "options", "after_confirm"):
                if record.get(forbidden):
                    raise ValidationError(f"status=卡住 时不能填写 {forbidden}")

        elif status == "待确认":
            if not record.get("question"):
                raise ValidationError("status=待确认 时必须填写 question")
            opts = record.get("options")
            if not isinstance(opts, list) or not opts or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("status=待确认 时必须填写非空字符串列表 options")
            if not record.get("after_confirm"):
                raise ValidationError("status=待确认 时必须填写 after_confirm（继续/完成）")
            if record.get("reason"):
                raise ValidationError("status=待确认 时不能填写 reason")
            if record.get("after_confirm") == "完成":
                if stage == "4":
                    if record.get("result") not in {"通过", "有问题"}:
                        raise ValidationError("环境验证（阶段 4）交待确认且 after_confirm=完成 时必须填写 result（通过/有问题）")
                else:
                    if record.get("result"):
                        raise ValidationError("result 字段只能在环境验证（阶段 4）填写")

    elif kind == "problem":
        pid = record.get("pid")
        if not is_valid_pid(pid):
            raise ValidationError(
                f"problem.pid={pid!r} 非法：必须匹配 ^[A-Za-z0-9._-]+$，禁止首尾句点、保留字符及 Windows 保留设备名（5.1 rev 1154）"
            )

    elif kind == "ruling":
        if "late" in record and record["late"] is not None:
            if not isinstance(record["late"], bool):
                raise ValidationError("ruling.late 必须为布尔值（P-1）")
        if record["outcome"] == "问题分诊":
            triage = record.get("triage")
            if not isinstance(triage, dict) or not triage:
                raise ValidationError("ruling outcome=问题分诊 时必须提供 triage 映射")
            for pid, tv in triage.items():
                if tv not in VALID_RULING_TRIAGE_VALUES:
                    raise ValidationError(
                        f"ruling.triage[{pid}]={tv!r} 非法，问题分诊只能是 {sorted(VALID_RULING_TRIAGE_VALUES)}"
                    )

    elif kind == "merge":
        if not isinstance(record["unit"], str) or not record["unit"].strip():
            raise ValidationError("merge.unit 必须为非空字符串")
        if attempt is None or attempt < 1:
            raise ValidationError("merge.attempt 必须为正整数")
        if not isinstance(record["pr"], str) or not record["pr"].strip():
            raise ValidationError("merge.pr 必须为非空字符串")

    elif kind == "stopped":
        if not stage or attempt is None or isinstance(attempt, bool) or attempt < 1:
            raise ValidationError("stopped 必须提供非空 stage 和正整数 attempt")
        expected_brief = f"brief:{stage}#{attempt}"
        if record.get("brief") != expected_brief:
            raise ValidationError(f"stopped.brief={record.get('brief')!r} 必须等于 {expected_brief!r}")
        reason = record.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("stopped.reason 必须为非空字符串")
        note = record.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationError("stopped.note 必须为字符串")
        if "host_verified" in record and record["host_verified"] is not False:
            raise ValidationError("stopped.host_verified 只记录未获宿主确认的情况，须为 false")

    elif kind == "ask":
        opts = record.get("options")
        if opts is not None:
            if not isinstance(opts, list) or not all(isinstance(o, str) and o for o in opts):
                raise ValidationError("ask.options 必须为字符串列表")
        if "targets" in record:
            if not is_valid_mainline_targets(record["targets"]):
                raise ValidationError("ask.targets 必须为非空映射 {repo: {base_branch, head(40位SHA)}}")
            if not MAINLINE_ASK_KEY_RE.fullmatch(key):
                raise ValidationError(f"ask.targets 仅允许用于主干合并提问（ask:合并主分支:...），收到 key={key!r}")
            if opts != []:
                raise ValidationError("主干合并提问携带 targets 时 options 必须为空列表 []")

    elif kind == "bell":
        if not isinstance(record["to"], str) or not record["to"].strip():
            raise ValidationError("bell.to 必须为非空字符串")
        if not isinstance(record["for"], str) or not record["for"].strip():
            raise ValidationError("bell.for 必须为非空字符串")

    elif kind == "void":
        cid = record["comment"]
        if not isinstance(cid, int) or isinstance(cid, bool) or cid < 1:
            raise ValidationError("void.comment 必须为正整数评论 ID")
        if not isinstance(record["reason"], str) or not record["reason"].strip():
            raise ValidationError("void.reason 必须为非空字符串")

    elif kind == "review":
        if not isinstance(record["round"], int) or isinstance(record["round"], bool) or record["round"] < 1:
            raise ValidationError("review.round 必须为正整数")
        if not isinstance(record["pass"], bool):
            raise ValidationError("review.pass 必须为布尔值")
        if not isinstance(record["blocking"], int) or isinstance(record["blocking"], bool) or record["blocking"] < 0:
            raise ValidationError("review.blocking 必须为非负整数")
        if record["pass"] is True and record["blocking"] > 0:
            raise ValidationError("review.pass 为 true 时 blocking 必须为 0（R5-S1）")
        if "blocking_items" in record and record["blocking_items"] is None:
            raise ValidationError("review.blocking_items 必须为列表，收到 None")
        bi_err = validate_review_blocking_items(
            record.get("blocking_items"),
            blocking=record["blocking"],
            round_num=record["round"],
            carry_over_rework=carry_over_rework,
            require_when_blocking=True,
        )
        if bi_err:
            raise ValidationError(bi_err)

    elif kind == "intake":
        if not isinstance(record["repos"], list) or not record["repos"]:
            raise ValidationError("intake.repos 必须为非空列表")

    elif kind == "follow":
        validate_follow_record(record)

    elif kind == "claim":
        core_err = validate_record_core_schema(record, strict=True)
        if core_err:
            raise ValidationError(core_err)
        if not CLAIM_KEY_RE.fullmatch(key):
            raise ValidationError(f"claim.key 格式非法：{key!r}")
        if is_merge_unit(stage) and record.get("mode") != "worktree":
            raise ValidationError(f"交付/修复单元 {stage!r} 的 claim.mode 必须为 'worktree'")
        if record.get("mode") not in VALID_CLAIM_MODES:
            raise ValidationError(f"claim.mode 非法：{record.get('mode')!r}")

    role_err = check_record_role_authorization(record)
    if role_err:
        raise ValidationError(role_err)

    _check_auto_close_keywords(record, body)
    return record


def validate_confirm_against_ask(record: dict[str, Any], target_ask: dict[str, Any] | None) -> None:
    """5.1 confirm validation:
    - decision（同意 / 拒绝）：ask 没有 options 时必填
    - choice：ask 有 options 时必填，且必须是其中一项
    - by=偏好 时固定为 decision=同意
    """
    if record.get("by") == "偏好":
        if record.get("decision") != "同意" or record.get("choice"):
            raise ValidationError("by=偏好 时固定为 decision=同意")
        return
    if target_ask is None:
        if record.get("delegate_merge") is True:
            raise ValidationError("confirm.delegate_merge=true 必须指向有效的主干合并提问（ask:合并主分支:...）")
        return
    opts = target_ask.get("options") or []
    if opts:
        choice = record.get("choice")
        if not choice:
            raise ValidationError(f"ask({target_ask['key']}) 有 options={opts}，confirm 必须填写 choice")
        if choice not in opts:
            raise ValidationError(f"confirm.choice={choice!r} 不在 ask({target_ask['key']}) 的 options={opts} 中")
        conflict_repair = (
            target_ask.get("topic") == "主干合并冲突"
            and target_ask["key"].startswith("ask:主干合并冲突:")
            and choice == "转入3.修解冲突"
            and record.get("decision") == "拒绝"
        )
        if record.get("decision") is not None and not conflict_repair:
            raise ValidationError(f"ask({target_ask['key']}) 有 options，confirm 应填 choice 而非 decision")
    else:
        decision = record.get("decision")
        if decision not in {"同意", "拒绝"}:
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 必须填写 decision（同意/拒绝）")
        if record.get("choice") is not None:
            raise ValidationError(f"ask({target_ask['key']}) 没有 options，confirm 应填 decision 而非 choice")
    if record.get("delegate_merge") is True:
        if target_ask is None or not MAINLINE_ASK_KEY_RE.fullmatch(str(target_ask.get("key") or "")):
            raise ValidationError("confirm.delegate_merge=true 必须指向有效的主干合并提问（ask:合并主分支:...）")
        if not is_valid_mainline_targets(target_ask.get("targets")):
            raise ValidationError(f"主干合并提问 {target_ask['key']} 缺少有效 targets 快照，禁止开启 delegate_merge=true")
        if record.get("targets") != target_ask["targets"]:
            raise ValidationError(
                f"confirm.targets 必须与所答主干提问 {target_ask['key']} 的 ask.targets 逐仓完全相等"
            )
    elif "targets" in record and target_ask is not None and "targets" in target_ask:
        if record["targets"] != target_ask["targets"]:
            raise ValidationError(
                f"confirm.targets 与所答主干提问 {target_ask['key']} 的 ask.targets 不一致"
            )


def evaluate_reviews_against_limit(
    reviews: Sequence[Mapping[str, Any]],
    limit: int | None,
) -> tuple[bool, str | None]:
    """Return `(exceeded, trigger_key)` when a review hits `round > limit` or fails at `round == limit`.

    `trigger_key` is the `key` of the first triggering review in input order, or `None` if absent.
    """
    if limit is None or not reviews:
        return False, None
    for rev in reviews:
        rnd = int(rev.get("round", 0))
        passed = bool(rev.get("pass", False)) and int(rev.get("blocking", 0)) == 0
        if (rnd == limit and not passed) or rnd > limit:
            return True, rev.get("key")
    return False, None


def validate_receipt_coverage(record: dict[str, Any], brief: dict[str, Any] | None) -> None:
    if brief is not None:
        expected_ids = expected_done_when_ids(brief)
        if expected_ids:
            checks = record.get("checks") or []
            present = {c["id"] for c in checks if isinstance(c, dict) and "id" in c}
            missing = [cid for cid in expected_ids if cid not in present]
            extra = sorted(present.difference(expected_ids), key=str)
            if missing or extra:
                raise ValidationError(f"receipt.checks 缺少简报完成判定：{missing}，多余项：{extra}（简报要求 {expected_ids}）")

        if error := scope_error(brief, record):
            raise ValidationError(error)

        if is_fix_batch_unit(record.get("stage") or ""):
            batch_probs = brief.get("problems") or []
            if batch_probs:
                fixes = record.get("fixes") or {}
                missing_pids = [p for p in batch_probs if p not in fixes]
                extra_pids = [p for p in fixes if p not in batch_probs]
                if missing_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 缺少本批清单中的问题：{missing_pids}（清单：{batch_probs}）")
                if extra_pids:
                    raise ValidationError(f"修复批次 receipt.fixes 包含不在本批清单中的问题：{extra_pids}（清单：{batch_probs}）")


def validate_receipt_against_context(
    record: dict[str, Any],
    brief: dict[str, Any] | None,
    pending_problems: list[dict[str, Any]],
    *,
    latest_review: dict[str, Any] | None = None,
    review_limit_hit: bool = False,
    require_delivery_review: bool = True,
) -> None:
    """5.1 & 5.3 contextual checks on receipt:
    - checks 必须覆盖简报里的全部完成判定，缺一条就拒绝。
    - 阶段 4 交“完成”且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）。
    - 修复批次回执 fixes 必须覆盖简报 problems 清单中的全部问题（R4-S2）。
    - 这次 attempt 最新一轮评审还有阻塞项（或已达评审上限未通过）时，拒收“完成”（R4-N5）。
    """
    validate_receipt_coverage(record, brief)

    is_completing = record.get("status") == "完成" or (
        record.get("status") == "待确认" and record.get("after_confirm") == "完成"
    )
    if review_limit_hit and record.get("status") in {"完成", "待确认"}:
        raise ValidationError(
            f"本次 attempt 评审已达或超过上限，拒收 status={record.get('status')!r} 回执，仅允许提交 status='卡住'（R5-R3/P-6）"
        )
    if is_completing:
        stage_id = str(record.get("stage") or "")
        if (
            require_delivery_review
            and not record.get("late")
            and (is_delivery_substage(stage_id) or is_fix_batch_unit(stage_id))
            and latest_review is None
        ):
            raise ValidationError(
                f"交付小阶段/修复批次（{stage_id}）提交完成回执时必须附带非空 reviews 评审结论"
                "（常规改动可记录非作者独立实证验收结论）或已有评审记录"
            )
        if latest_review is not None:
            if int(latest_review.get("blocking", 0)) > 0 or not latest_review.get("pass"):
                raise ValidationError(
                    f"本次 attempt 最新一轮评审（r{latest_review.get('round')}）仍有阻塞项或未通过，拒收「完成」回执（5.1/5.3 R4-N5）"
                )

    if record.get("stage") == "4" and is_completing:
        if record.get("result") == "有问题" and not pending_problems:
            raise ValidationError("阶段 4 交完成（含待确认 after_confirm=完成）且 result=有问题 时，至少要有一个待处理的问题记录（待修、有争议或改设计）")
        if record.get("result") == "通过" and pending_problems:
            pids = [
                (p.pid if hasattr(p, "pid") else str(p.get("pid", "?")))
                for p in pending_problems
            ]
            raise ValidationError(
                f"阶段 4 有效问题台账中仍有未结待处理问题 {pids}，拒收 result=通过（R5-R4）"
            )
