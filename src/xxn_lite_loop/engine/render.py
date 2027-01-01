"""Derived label computation, ledger rendering, methodology loading, and brief rendering."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
from typing import Any

from ..design_validate import ValidationError, compute_design_hashes, extract_test_expectations
from ..follow import resolve_follow_brief_metadata
from ..forge import format_fq_key
from ..messages import COMPACTION_REREAD_CLAUSE, GLOBAL_YIELD_DECLARATION, PRIORITY_DECLARATION
from ..paths import is_delivery_substage, is_fix_batch_unit
from ..skills_catalog import EXPECTED_METHOD_FILES, METHODS_REPO_DIR

from .derived import DerivedIssueState, derive_issue_state
from .state import (
    MERGE_RELEASE_NOTICE,
    FoldedIssue,
    UnitAttempt,
    _branch_reset_requested,
    resolve_expected_base_branch,
    is_merge_unit,
    resolve_brief_repos,
    session_title,
    stage_to_label,
)
from .policies import ruling_policy_for_unit
from .rework import ReworkEvidence, derive_rework_evidence
from .actions import mainline_routes, _batch_problems_for_unit, _batch_target_repo, _format_bell_text, _unit_task_and_done_when

def compute_labels(folded: FoldedIssue, *, derived: DerivedIssueState | None = None) -> list[str]:
    """Compute synchronized labels per 5.1 Labels table, preserving non-loop business labels."""
    derived = derived or derive_issue_state(folded)
    existing = set(folded.issue.get("labels", []))
    preserved = {lb for lb in existing if lb != "loop" and not lb.startswith("loop:")}
    labels: set[str] = preserved | {"loop"}

    if "loop:已结束" in existing:
        labels.add("loop:已结束")
        return sorted(labels)
    if "loop:待复盘" in existing:
        labels.add("loop:待复盘")
        labels.add("loop:采集分析复盘")
        if derived.unit("6").stuck:
            labels.add("loop:卡住")
        if any(a.get("stage") == "6" for a in derived.confirmations.active_unanswered):
            labels.add("loop:等您")
        return sorted(labels)

    if folded.run is not None and folded.run["state"] == "off":
        labels.add("loop:已停")

    if derived.confirmations.active_unanswered:
        labels.add("loop:等您")

    st_obj = derived.current_stage
    if st_obj is not None:
        labels.add(f"loop:{stage_to_label(st_obj['id'])}")
        if derived.unit(st_obj["id"]).stuck:
            labels.add("loop:卡住")

    return sorted(labels)


def render_ledger_body(folded: FoldedIssue) -> str:
    derived = derive_issue_state(folded)
    lc = derived.lifecycle
    st_obj = derived.current_stage
    run_str = "已停" if (folded.run is None or folded.run["state"] == "off") else "开工"
    plan_v = f"v{folded.plan['version']}" if folded.plan else "无"
    if lc == "复盘中":
        cur_stage_str = "6 采集分析复盘"
    elif st_obj is not None:
        cur_stage_str = f"{st_obj['id']} {st_obj['name']}"
    else:
        cur_stage_str = "全部完成"

    open_probs = len(derived.problems.pending)
    lines = [
        f"- 生命周期：{lc} | 开关：{run_str} | 计划：{plan_v} | 当前阶段：{cur_stage_str}",
        f"- 未答待您确认：{len(derived.confirmations.active_unanswered)} | 未结问题：{open_probs}",
    ]
    for pl, waiting_asks in folded.ineffective_plans:
        lines.append(f"- 路线 v{pl['version']} 未生效，等 {', '.join(waiting_asks)} 的答复")
    if folded.plan:
        lines.append("- 阶段进度：")
        for st in folded.plan["stages"]:
            mark = "已完成" if derived.unit(st["id"]).done else "未完成"
            lines.append(f"  - `{st['id']}` {st['name']}：{mark}")
    return "\n".join(lines)


METHOD_NAMES = tuple(filename.removesuffix(".md") for filename in EXPECTED_METHOD_FILES)


def _stage_method_filename(session: str, unit_id: str) -> str:
    if unit_id == "1":
        return "intake.md"
    if unit_id == "2":
        return "planning.md"
    if unit_id == "3" or is_delivery_substage(unit_id):
        return "delivery.md"
    if is_fix_batch_unit(unit_id):
        return "fix.md"
    if unit_id == "4":
        return "verification.md"
    if unit_id == "5":
        return "release.md"
    if unit_id == "6":
        return "retro.md"
    if session == "裁决":
        return "ruling.md"
    if session == "跟进":
        return "follow.md"
    return "delivery.md"


def resolve_method_file(
    name: str,
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, str, str]:
    """Read only the packaged method, regardless of local configuration."""
    if not isinstance(name, str) or name not in METHOD_NAMES:
        raise ValidationError(
            f"非法方法论名称：{name!r}（仅支持去掉 .md 后缀的 13 份内置名称：{', '.join(METHOD_NAMES)}）"
        )
    filename = f"{name}.md"
    repo_file = METHODS_REPO_DIR / filename
    if repo_file.is_symlink() or repo_file.exists():
        resolved_repo_dir = METHODS_REPO_DIR.resolve()
        resolved_repo = repo_file.resolve()
        if not resolved_repo.is_relative_to(resolved_repo_dir):
            raise ValidationError(f"随包方法论符号链接越界：{repo_file}")
        if not repo_file.is_file():
            raise FileNotFoundError(f"随包方法论路径不可读取：{repo_file}")
        return resolved_repo, "默认", repo_file.read_text(encoding="utf-8")
    raise FileNotFoundError(f"未找到默认方法论文件：{repo_file}")


def read_method_markdown(
    name: str,
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Read one method Markdown text strictly read-only for `loop help --method <name>`."""
    _, _, text = resolve_method_file(name, loop_home=loop_home, env=env)
    return text


def load_methods_for_unit(
    session: str,
    unit_id: str,
    loop_home: str | None = None,
) -> dict[str, Any]:
    """Load the packaged common and unit protocols for diagnostics."""

    def _load_one(filename: str) -> tuple[str, str, str]:
        name = filename.removesuffix(".md")
        try:
            path, source, text = resolve_method_file(name, loop_home=loop_home)
            return str(path), source, text.strip()
        except FileNotFoundError:
            return str(METHODS_REPO_DIR / filename), "缺失", ""

    stage_fname = _stage_method_filename(session, unit_id)
    common_path, common_source, common_text = _load_one("common.md")
    stage_path, stage_source, stage_text = _load_one(stage_fname)
    return {
        "common_file": "common.md",
        "common_path": common_path,
        "common_source": common_source,
        "common_text": common_text,
        "stage_file": stage_fname,
        "stage_path": stage_path,
        "stage_source": stage_source,
        "stage_text": stage_text,
    }


def _format_design_info(folded: FoldedIssue) -> str:
    if not folded.design:
        return "见 issue 正文"
    full_h = folded.design.get("hash") or ""
    d_h = folded.design.get("design_hash")
    t_h = folded.design.get("te_hash")
    if not d_h or not t_h:
        calc_full, calc_d, calc_t = compute_design_hashes(folded.issue.get("body") or "")
        full_h = full_h or calc_full
        d_h = d_h or calc_d
        t_h = t_h or calc_t
    return f"v{folded.design['version']} (hash={full_h}, design_hash={d_h}, te_hash={t_h})"


def _render_methods_block(session: str, unit_id: str) -> str:
    stage_fname = _stage_method_filename(session, unit_id)
    stage_name = stage_fname.removesuffix(".md")
    lines = [
        PRIORITY_DECLARATION,
        "开工必读仓根 `AGENTS.md`（如有）。随包上半段或全篇标注的 Loop 硬协议不可覆盖。已装本地完整工程方法论或辅助技能时，下半段默认内环实践自动让位，无需重复执行。未配置时按默认步骤执行，例如用 `loop help --skill tdd` 查询技能。",
        f"冲突声明：{GLOBAL_YIELD_DECLARATION}。交付与修复不盯远端 CI、不私合、子代理不写 Git、内部升级不代裁决。保留结构标题，工作树不留临时清单。",
        "开工必读方法论与提示词（只读随包方法论，正文不内联进共享简报）："
        f"先运行 `loop help --method {stage_name} --bundle` 一次加载 `common.md`、`{stage_fname}` 及本机存在的 `hints.md`（单查某份可用 `loop help --method common` 或 `loop help --method {stage_name}`）。",
        "提示词边界（`hints.md`）：仅作提醒，冲突时让位于 Loop 规范与工程规范；"
        "上述 `--bundle` 会自动并入存在的仓库 `.xxn-loop/hints.md`、本机分仓 `.xxn-loop/hints.local.md` 与个人 `<loop_home>/hints.md`（缺文件静默跳过，正文不内联进共享简报）。",
    ]
    return "\n".join(lines)


_OUTER_RULING_BOUNDARY_CLAUSE = (
    "外环裁决边界：评审未通过达路线 `review_limit` 上限或遇方案僵局/争议时，"
    "严禁继续私开下一轮复审或用内部子代理代替正式裁决，必须直接交 `loop receipt`（`status: 卡住`）由调度拉起独立裁决会话。"
)


def _format_review_limit_clause(plan: Mapping[str, Any] | None, *, require_reviews: bool = True) -> str:
    raw = plan.get("review_limit") if isinstance(plan, Mapping) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        if require_reviews:
            return (
                f"评审轮次上限：当前生效路线为 {raw} 轮（第 {raw} 轮通过且 blocking=0 仍可交 `status: 完成`；"
                f"第 {raw} 轮未通过或出现第 {raw + 1} 轮即永久锁定本 attempt，仅可交 `status: 卡住` 并附全量连续评审；"
                "非阶段 5 首次尝试触限时裁决允许 `返工` 或 `超出授权`，二次及以后尝试或阶段 5 触限仅允许 `超出授权`）。"
            )
        return (
            f"评审轮次上限：当前生效路线为 {raw} 轮（规划评审与对抗核查最多 {raw} 轮，达上限仍未收敛不得继续私开新轮）。"
        )
    if require_reviews:
        return "评审轮次上限：当前生效路线未设上限（非迟到完成回执仍须附非空、轮次连续且最新一轮 `pass: true, blocking: 0` 的 `reviews`）。"
    return "评审轮次上限：当前生效路线未设上限（规划评审与对抗核查仍须克制，不陷入无休止循环）。"


def _format_unit_protocol_clauses(
    session: str,
    unit_id: str,
    *,
    issue_ref: str,
    fq_brief_key: str,
    plan: Mapping[str, Any] | None,
    tier: str,
    push_branch: str | None = None,
    external: bool = False,
) -> str:
    if session == "裁决":
        return "裁决硬契约：禁止手写公共字段 `by`；子代理不写 Git、不对外说话；不改业务代码或路线。"
    if session == "跟进":
        claim = " --claim '<fq_claim_id>'" if external else ""
        return (
            "五不红线：只读、不写代码、不改环境数据、不改计划、不私自承诺；子代理不写 Git、不回群。"
            f"受控发群与看图：对外回复仅经 `loop follow send --issue {issue_ref}{claim} --group '<群名>' --file 回复稿.md --scenario '<场景>'`"
            "（按实际场景选 `normal` / `need-confirm` / `defect-triage` / `tech-sync`，禁直调外部发群命令），"
            f"看图仅经 `loop follow fetch-media --issue {issue_ref}{claim} --message-id '<消息ID>' --file-key '<文件键>'`，"
            f"拉取前查 `loop follow cursor --issue {issue_ref} --json`；禁止手写公共字段 `by`。"
        )
    if is_merge_unit(unit_id):
        target_branch = push_branch or "loopwork/..."
        if is_fix_batch_unit(unit_id):
            receipt_clause = (
                "回执硬契约：`delivery_pr` 由交回命令自动读取平台 PR 填充，严禁手写 `delivery_pr` 或公共字段 `by`；"
                "无独立审稿子命令，逐轮评审/非作者实证结论须写入 `reviews` 列表，"
                "凡 `blocking > 0` 须附等长 `blocking_items`（`anchor`/`trigger_surface`/`scope_origin`，`round >= 2` 及沿用原分支返工 `attempt >= 2` 禁填 `r1_initial`），"
                "且 `fixes` 逐题标明 `修好`/`没修好`（全未修好交 `status: 卡住`）随回执原子落盘。"
                "R1 申诉通道：路线未在首轮触限时，若 `round == 1` 遇违背设计或明确不防的阻塞项，可在推分支并 `loop pr create` 锁定候选 PR 后附反证交 `status: 卡住`（`reason: 争议`）直通完整权限独立裁决。"
            )
        else:
            receipt_clause = (
                "回执硬契约：`delivery_pr` 由交回命令自动读取平台 PR 填充，严禁手写 `delivery_pr` 或公共字段 `by`；"
                "无独立审稿子命令，逐轮评审/非作者实证结论须写入 `reviews` 列表随回执原子落盘，"
                "凡 `blocking > 0` 须附等长 `blocking_items`（`anchor`/`trigger_surface`/`scope_origin`，`round >= 2` 及沿用原分支返工 `attempt >= 2` 禁填 `r1_initial`）。"
                "R1 申诉通道：路线未在首轮触限时，若 `round == 1` 遇违背设计或明确不防的阻塞项，可在推分支并 `loop pr create` 锁定候选 PR 后附反证交 `status: 卡住`（`reason: 争议`）直通完整权限独立裁决。"
            )
        return (
            f"代码交付协议：在独立 linked worktree 先认领并从需求基线提交起步，推送干活分支统一用 `git push origin HEAD:refs/heads/{target_branch}`"
            "（禁直推默认分支或 `loop/*` 基线，禁私自合并 PR），"
            f"再用 `loop pr create --brief {fq_brief_key} --title '<标题>'` 创建或幂等复用指向需求基线 `loop/*` 的 PR（禁直调裸平台建 PR 命令）。"
            "推送、建/复用 PR 且完成本地快检与非作者独立实证后即交回，勿在交付/修复会话内同步等待远端 PR CI（远端 required CI 门禁由调度合并入口校验）；"
            "由调度确认并合并交回时的提交，算同一次 attempt。"
            f"{receipt_clause}"
            f"{_format_review_limit_clause(plan, require_reviews=True)}"
            f"{_OUTER_RULING_BOUNDARY_CLAUSE}"
        )

    base = "回执硬契约：严禁手写公共字段 `by`；本单元为非代码轻量会话，严禁修改业务代码或推送提交。"
    if unit_id == "1":
        return base + "回执正文写明可行性、已确认事实、涉及仓库、范围边界与风险。完整设计与测试期望由阶段 2 定稿。"
    if unit_id == "2":
        return (
            base
            + f"交回前先运行 `loop design-check --tier {tier} --file 设计.md` 校验设计。"
            + "设计正文须随回执 `design` 字段或 `--design-file` 一并原子交回，禁止直接调用 `loop design`。"
            + _format_review_limit_clause(plan, require_reviews=False)
            + _OUTER_RULING_BOUNDARY_CLAUSE
        )
    if unit_id == "4":
        return base + "发现的问题与复测更新须随回执 `problems` 列表一并原子交回（禁止直接调用 `loop problem`）；有效问题台账仍有待修/有争议/改设计项时严禁交 `result: 通过`。"
    if unit_id == "5":
        return base + "本阶段只读，禁止手工解冲突、私自合入默认分支或执行生产发布。回执附上线与回滚清单及主干合并五要素（目标分支、候选版本、改动范围、检查结果、合并方式）。"
    if unit_id == "6":
        return (
            base
            + "仅采集指标与归因建议，交回前运行 `loop retro validate --file 复盘.md`。"
            + f"拟出仓草案须运行 `loop retro redact --check --file 草案.md --issue {issue_ref} --repo-dir '<本地仓路径>'`"
            "（列全来源需求与仓库）。严禁执行 `loop retro apply` 或修改历史台账。"
        )
    return base


_SUBMISSION_RETRY = (
    "「一次」指远端成功落账一次。Stage A 前置拒绝（`rc=1`，远端零写入）时，修正文件并重新通过离线 `--validate` 后可直接重交。"
    "已落账（`rc=0`）或写入异常（`rc=3` / `rc=4`）禁止盲目重交，异常时按退出码指引恢复。"
)


def _historical_text(value: str) -> str:
    text = value.replace("<!--", "&lt;!--")
    return re.sub(r"(?<![\w-])loop(?=\s)", "loop_cmd", text)


def _rework_lines(evidence: ReworkEvidence) -> list[str]:
    lines = []
    for label, value in (
        ("重开判断", evidence.assessment),
        ("前次最小反例", evidence.counterexample),
        ("已试修法与验证结果", evidence.verification),
        ("本次新暴露首错点", evidence.first_error),
    ):
        if value:
            text = _historical_text(" ".join(value.split()))
            lines.append(f"  - {label}：{text[:297] + '...' if len(text) > 300 else text}")
    return lines


def render_brief_body(
    folded: FoldedIssue,
    session: str,
    unit_id: str,
    attempt: int,
    refs: list[str],
    reason_label: str = "",
    problems: list[str] | None = None,
    branch: str | None = None,
    carried_over_pr: dict[str, Any] | None = None,
    loop_home: str | None = None,
    repo_dir: str | Path | None = None,
    *,
    unverified_stop: UnitAttempt | None = None,
) -> tuple[str, str, list[Any]]:
    """Render 5.3 brief with R5-S1, R5-P1, R5-P3, R5-R5, R5-R8 rules. Returns (title, body, done_when_list)."""
    issue_title = folded.issue["title"]
    issue_ref = folded.ref
    derived = derive_issue_state(folded) if is_fix_batch_unit(unit_id) else None
    batch_problems = _batch_problems_for_unit(folded, unit_id, problems, derived=derived) if derived else None
    target_repo = _batch_target_repo(folded, batch_problems)
    brief_repos = [target_repo] if target_repo else resolve_brief_repos(folded)
    repos_str = "、".join(brief_repos)
    task, done_when, st_name = _unit_task_and_done_when(folded, unit_id, problems_override=batch_problems, derived=derived)
    brief_key = f"brief:{unit_id}#{attempt}"
    fq_brief_key = format_fq_key(issue_ref, brief_key)
    workspace_mode = "worktree" if is_merge_unit(unit_id) else "light"
    mode_hint = "" if workspace_mode == "worktree" else "（轻量认领，禁自造多余 worktree）"
    claim_part = f"仓库：{repos_str} | 认领：`loop claim --brief {fq_brief_key}`{mode_hint}"
    multi_repo_extra = (
        f"多仓需求：目标仓认领后，其余参与仓在各自 worktree 执行 `loop claim --brief {fq_brief_key} --join '<根认领ID>'`。"
        if len(brief_repos) > 1
        else ""
    )
    title = session_title(issue_title, unit_id, attempt, stage_name=st_name, reason_label=reason_label)
    tier = folded.effective_plan_tier
    methods_block = _render_methods_block(session, unit_id)
    design_info = _format_design_info(folded)

    if session == "裁决":
        policy = ruling_policy_for_unit(folded, unit_id)
        parent = policy["parent"]
        release_notice = (
            MERGE_RELEASE_NOTICE if parent and is_merge_unit(parent[0]) and "放行" in policy["ask_options"] else ""
        )
        allowed_str = "、".join(sorted(policy["allowed_outcomes"]))
        opts_str = " / ".join(policy["ask_options"])
        design_part = f"；设计版本 {design_info}" if folded.design else ""
        ruling_protocol = _format_unit_protocol_clauses(
            session, unit_id, issue_ref=issue_ref, fq_brief_key=fq_brief_key, plan=folded.plan, tier=tier
        )
        body = "\n".join(
            [
                f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | {claim_part} | 身份：裁决会话 | 第 {attempt} 次 | 档位：{tier}",
                f"2. 要裁的事：refs={refs}{design_part}",
                (
                    f"3. 授权范围：本次可交结论：{allowed_str}（越权结论脚本会拒收，5.2 I3）；"
                    f"超出授权时可在裁决文件写 recommendation（须在脚本固定选项 {opts_str} 内），待您裁决统一由调度代记，裁决会话禁止调用 `loop ask`。"
                    f"{ruling_protocol}{release_notice}{multi_repo_extra}"
                ),
                f"4. 方法论与规则：\n{methods_block}",
                (
                    f"5. 交回：可先运行 `loop template ruling --validate --brief {fq_brief_key} --file 裁决.md` 离线校验，"
                    f"整个会话只允许运行一次 `loop ruling --brief {fq_brief_key} --claim '<认领ID>' --file 裁决.md`"
                    "（将 `'<认领ID>'` 替换为 `loop claim` 返回的 `claim_id` 或 `fq_claim_id`）；"
                    f"{_SUBMISSION_RETRY}成功后敲门铃：`{_format_bell_text(issue_title, unit_id, '裁决已记')}`。"
                    f"交回后立即冻结写权限并等待调度结束会话，简报已交回或已记 stopped 后不再接收任何记录。"
                    f"{COMPACTION_REREAD_CLAUSE}"
                ),
            ]
        )
        return title, body, done_when

    if session == "跟进":
        design_part = f"；设计版本 {design_info}" if folded.design else ""
        f_group, f_cursor, f_interval = resolve_follow_brief_metadata(folded, loop_home=loop_home)
        mode = (folded.latest_follow_toggle() or {}).get("mode", "native")
        if mode == "external":
            multi_repo_extra = ""
            task = "仅由外部宿主按简报全键去重，在受管根轻量认领成功后独占采集和定时。执行操作均传 --claim <fq_claim_id>，新承诺必带 msg_id。"
        group_part = f" | 群：{f_group}" if f_group else ""
        cursor_part = f" | 当前游标：{f_cursor}" if f_cursor else " | 当前游标：无（首次拉取）"
        interval_part = f" | 拉取间隔：{f_interval}分钟"
        claim_hint = "仅使用完整 fq_claim_id" if mode == "external" else "使用 claim_id 或 fq_claim_id"
        follow_protocol = _format_unit_protocol_clauses(
            session, unit_id, external=mode == "external", issue_ref=issue_ref, fq_brief_key=fq_brief_key, plan=folded.plan, tier=tier
        )
        body = "\n".join(
            [
                f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | {claim_part} | 身份：跟进会话 | 第 {attempt} 次 | 档位：{tier} | follow_mode={mode}{group_part}{cursor_part}{interval_part}",
                f"2. 任务：{task}",
                f"3. 依据：refs={refs}{design_part}",
                f"4. 方法论与规则：\n{methods_block}",
                (
                    f"5. 交回：{follow_protocol}"
                    f"仅跟进有效且未暂停时，有摘要或新承诺时记 `loop record follow --issue {issue_ref} --claim '<认领ID>' --file 跟进.md`"
                    f"（将 `'<认领ID>'` 替换为认领返回值，{claim_hint}），新承诺敲搭档。"
                    f"停跟或收尾时由调度直接结束会话并清理拉取定时，简报已记 stopped 后不再接收任何记录。{multi_repo_extra}"
                    f"{COMPACTION_REREAD_CLAUSE}"
                ),
            ]
        )
        return title, body, done_when

    criteria = []
    verify_at = ""
    for i, item in enumerate(done_when, 1):
        cid = item.get("id", f"C{i}") if isinstance(item, dict) else f"C{i}"
        text = str(item)
        if isinstance(item, dict) and "impact_ids" in item:
            text = ("从 " + ",".join(item["impact_ids"]) + " 中列出全部直接和间接受影响编号。"
                    "evidence 填 编号列表（英文逗号分隔）|依据 或 核心|理由、不明|理由、全量|理由。"
                    "仅测试、文档、构建可填 无业务影响|类别|排除依据|可重复检查。")
        elif isinstance(item, dict) and "change" in item:
            change = item["change"]
            text = (f"核对 {change['repo']} {change['unit']} {change['receipt']} {change['sha']}，"
                    f"{item['impact']}。须填 实跑|本轮基线|核实依据、命令和结果")
        elif isinstance(item, dict) and cid.startswith("TE-") and "verify_from" in item:
            source = item["verify_from"]
            verify_at = item.get("verify_at", "")
            original = {k: v for k, v in item.items() if k not in ("id", "verify_from", "verify_at", "reason")}
            text = (f"可复用，evidence 填 复用|{source}|未受影响依据 或 扩验|原因|基线|命令和结果"
                    if source else "必跑，evidence 填 实跑|基线|命令和结果")
            if item.get("reason"):
                text += "。" + item["reason"]
            if original:
                text += f" {original}"
        criteria.append(f"  - {cid}: {text}")
    if verify_at is None:
        raise ValidationError("缺少已合入的基线提交，须核实合并记录后再开验收简报")
    if verify_at:
        criteria.append(f"  实跑和扩验须核实所测版本，基线栏完整填写 {verify_at}")
    dw_lines = "\n".join(criteria)
    plan_stage_ids = (
        {
            str(st.get("id", ""))
            for st in (folded.plan.get("stages") or [])
            if isinstance(st, dict)
        }
        if isinstance(folded.plan, dict)
        else set()
    )
    attach_te_for_delivery = (
        isinstance(folded.plan, dict)
        and "4" not in plan_stage_ids
        and (unit_id == "3" or is_merge_unit(unit_id))
    )
    if unit_id == "4" or attach_te_for_delivery:
        te_block = extract_test_expectations(folded.issue.get("body") or "")
        if te_block:
            if unit_id == "4":
                dw_lines += f"\n  测试期望（TE）：\n{te_block}"
            else:
                dw_lines += (
                    "\n  测试期望（TE，当前路线不含阶段 4，done_when 须逐条对应以下 TE 实测并附真实证据）：\n"
                    f"{te_block}"
                )
    rework = derive_rework_evidence(folded, unit_id, attempt)
    ref_notes: list[str] = []
    deferred: dict[str, str] = {}
    if batch_problems:
        prob_lines: list[str] = []
        for pid in batch_problems:
            prob = folded.problem(pid)
            if prob is None:
                prob_lines.append(f"  - {pid}")
                continue
            if prob.smoke_repro:
                repro_part = f"，smoke_repro={prob.smoke_repro}"
                if prob.repro:
                    deferred[pid] = prob.repro
            else:
                repro_part = f"，repro={prob.repro}" if prob.repro else ""
            prob_lines.append(f"  - {pid}（baseline={prob.baseline}{repro_part}）")
        if rework:
            task = _historical_text(task)
            prob_lines = [_historical_text(line) for line in prob_lines]
        dw_lines += "\n  冻结待修问题清单：\n" + "\n".join(prob_lines)

    if deferred:
        retest = derived.unit("4").max_attempt + 1
        full_repros = "、".join(f"{pid} repro={cmd}" for pid, cmd in deferred.items())
        ref_notes.append(f"全量复现留给阶段 4#{retest} 复测：{full_repros}")
    for rk in refs:
        rec = folded.record(rk)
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
        elif rec["kind"] == "problem" and rec["pid"] not in deferred:
            ref_notes.append(f"问题（{rk}）：pid={rec.get('pid')} repro={rec.get('repro', '')}")
        elif rec["kind"] == "design":
            ref_notes.append(
                f"设计（{rk}）：v{rec.get('version')} hash={rec.get('hash', '')} "
                f"design_hash={rec.get('design_hash', '')} te_hash={rec.get('te_hash', '')} "
                f"missing={rec.get('missing', [])}"
            )
        elif rec["kind"] == "receipt":
            parts = [f"status={rec.get('status', '')}"]
            if rec.get("reason"):
                parts.append(f"reason={rec.get('reason')}")
            if rec.get("result"):
                parts.append(f"result={rec.get('result')}")
            if rec.get("question"):
                parts.append(f"question={rec.get('question')}")
            if rec.get("options"):
                parts.append(f"options={rec.get('options')}")
            if rec.get("after_confirm"):
                parts.append(f"after_confirm={rec.get('after_confirm')}")
            detail = (folded.comment_body_by_key.get(rk) or "").strip()
            if detail:
                summary = " ".join(detail.splitlines()).strip()
                if len(summary) > 300:
                    summary = summary[:297] + "..."
                parts.append(f"正文摘要={summary}")
            ref_notes.append(f"回执（{rk}）：" + " ".join(parts))
        elif rec["kind"] == "stopped":
            ref_notes.append(f"已结束（{rk}）：brief={rec.get('brief', '')} reason={rec.get('reason', '')}")
        elif rec["kind"] == "plan":
            ref_notes.append(
                f"路线（{rk}）：v{rec.get('version', '')} tier={rec.get('tier', '')} redo={rec.get('redo', [])}"
            )
        elif rec["kind"] == "merge":
            detail = folded.comment_body_by_key.get(rk, "")
            ref_notes.append(
                f"合进基线失败（{rk}）：pr={rec.get('pr', '')} reason={rec.get('reason', '')}"
                + (f" 详情={detail}" if detail else "")
            )
    if rework:
        ref_notes = [_historical_text(note) for note in ref_notes]
    commitments = [f for f in folded.follows if f.get("action") == "新承诺"]
    if commitments:
        ref_notes.append(f"群新承诺：{len(commitments)} 条")
    if branch and is_merge_unit(unit_id):
        ref_notes.append(f"干活分支：{branch}")
    if is_merge_unit(unit_id):
        ref_notes.append(f"需求基线分支：{resolve_expected_base_branch(folded.issue)}")
    if unit_id == "5" and folded.plan and folded.plan.get("repo_tracks"):
        ref_notes.append(mainline_routes(folded, list(folded.plan_repos(folded.plan).values())))
    if carried_over_pr is not None:
        ref_notes.append(
            f"沿用原分支与原 PR 接着改，保留既有审查意见（PR={carried_over_pr.get('pr')} @ {str(carried_over_pr.get('head', ''))[:8]}）"
        )
    if unverified_stop is not None:
        delivery = (unverified_stop.receipt or {}).get("delivery_pr")
        reset = _branch_reset_requested(folded, unit_id, unverified_stop)
        if delivery and not reset:
            ref_notes.append(
                f"上一轮 PR {delivery['pr']} 仅供查阅，交回时的提交为 `{delivery['head']}`。"
                f"需要接着改时，从该提交创建 `{branch}`"
            )
        else:
            previous_pr = delivery or (folded.issue.get("prs") or {}).get(f"{unit_id}#{unverified_stop.attempt}") or {}
            if previous_pr.get("pr") and not previous_pr.get("error"):
                ref_notes.append(f"上一轮 PR {previous_pr['pr']} 仅供查阅")
            reason = "已指定重做" if reset else "上一轮未锁定交回提交"
            ref_notes.append(f"{reason}，请从需求基线创建 `{branch}`")
        if reset:
            ref_notes.append("请只推送到新分支")
        else:
            ref_notes.append("请只推送到新分支，并逐条处理旧 PR 的审查意见")
    ref_detail = ("；" + "；".join(ref_notes)) if ref_notes else ""

    push_branch = branch or "loopwork/..."
    unit_protocol = _format_unit_protocol_clauses(
        session,
        unit_id,
        issue_ref=issue_ref,
        fq_brief_key=fq_brief_key,
        plan=folded.plan,
        tier=tier,
        push_branch=push_branch,
    )
    bundle_hint_suffix = ""
    if unit_id == "2":
        bundle_hint_suffix = "；设计正文通过回执 `design` 字段或 `--design-file` 一并交上，禁止直接调用 `loop design`"
    elif is_merge_unit(unit_id):
        bundle_hint_suffix = "；逐轮评审/实证结论通过回执 `reviews` 列表一并交上，禁止单独调用 `loop record review`"
    elif unit_id == "4":
        bundle_hint_suffix = "；发现的问题与复测更新通过回执 `problems` 列表一并交上，禁止直接调用 `loop problem`"

    if is_merge_unit(unit_id):
        boundary_prefix = (
            "6. 边界：平台写操作（需求单、评论、标签、建 PR/MR、合并与关单）只走 loop 脚本，"
            "常规本地开发提交与推至 `loopwork/...` 干活分支除外；工作会话全周期只允许提交一次 `loop receipt`，"
            "禁止直接调用 `loop design`/`loop problem`/`loop ask`/`loop record`；改需求、计划、验收要经搭档；子代理不写 Git、不对外说话。"
        )
        receipt_cmd = f"loop receipt --brief {fq_brief_key} --file 回执.md"
        claim_note = (
            "worktree 单元认领后自动绑定；亦可显式传 `--claim '<认领ID>'`，"
            "其中 `'<认领ID>'` 替换为 `loop claim` 返回的 `claim_id` 或 `fq_claim_id`"
        )
    else:
        boundary_prefix = (
            "6. 边界：平台写操作（需求单、评论、标签、合并与关单）只走 loop 脚本；"
            "工作会话全周期只允许提交一次 `loop receipt`，禁止直接调用 `loop design`/`loop problem`/`loop ask`/`loop record`；"
            "改需求、计划、验收要经搭档；子代理不写 Git、不对外说话。"
        )
        receipt_cmd = f"loop receipt --brief {fq_brief_key} --claim '<认领ID>' --file 回执.md"
        claim_note = "将 `'<认领ID>'` 替换为 `loop claim` 返回的 `claim_id` 或 `fq_claim_id`"

    head_branch_str = f" | 分支：{branch}" if (branch and is_merge_unit(unit_id)) else ""
    body = "\n".join(
        [
            f"1. 头：{title} | 需求：{issue_ref} | 简报：{fq_brief_key} | {claim_part}{head_branch_str} | 身份：{session}会话 | 第 {attempt} 次 | 档位：{tier}",
            f"2. 任务：{task}",
            f"3. 完成判定：\n{dw_lines}",
            f"4. 依据：设计版本 {design_info}；关联记录 refs={refs}{ref_detail}",
            *(_rework_lines(rework) if rework else []),
            f"5. 做法与方法论：\n{methods_block}",
            f"{boundary_prefix}{unit_protocol}{multi_repo_extra}",
            (
                f"7. 交回：写回执文件后先运行 `loop template receipt --validate --brief {fq_brief_key} --file 回执.md` 离线校验，"
                f"再只运行一次 `{receipt_cmd}`"
                f"（{claim_note}{bundle_hint_suffix}）；"
                f"{_SUBMISSION_RETRY}成功后敲门铃：`{_format_bell_text(issue_title, unit_id, '回执已记')}`。"
                f"交回后立即冻结写权限并等待调度结束会话，简报已交回或已记 stopped 后不再接收任何记录。"
                f"{COMPACTION_REREAD_CLAUSE}"
            ),
        ]
    )
    return title, body, done_when
