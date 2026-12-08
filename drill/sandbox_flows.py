"""Shared real-CLI workflow drivers and design templates for full and GitLab drill sandboxes."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from xxn_lite_loop.schema import parse_comment_record

from drill.sandbox_harness import SandboxHarness

STAGE_NAMES: dict[str, str] = {
    "1": "需求承接",
    "2": "需求规划",
    "3.1": "首片交付",
    "3.2": "次片交付",
    "4": "环境验证",
    "5": "合并主分支",
    "6": "采集分析复盘",
}


def build_design_doc(repo: str, title: str, *, include_te: bool = True) -> str:
    """Build a design document valid for both `validate_design_doc` and `drill_mandatory.design_covered`."""
    sections = [
        f"# {title}",
        "",
        "## 需求目标",
        f"围绕 {title} 完成门店盘点能力升级，确保金额精度、角色校验与环境验证文档一致。",
        "",
        "## 范围",
        "### 做",
        f"- 落地 {title} 对应的盘点逻辑与接口校验",
        "- 补充单元测试并核对测试环境验证步骤",
        "",
        "### 不做",
        "- 不引入第三方依赖或外部数据库服务",
        "",
        "## 验收标准",
        "- AC-1: 门店盘点接口与导出保持两位小数精度，拒绝缺失门店编码",
        "- AC-2: 角色权限控制与门店汇总输出符合预期并通过单元测试",
        "",
    ]
    if include_te:
        sections.extend(
            [
                "## 测试期望",
                "| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |",
                "| --- | --- | --- | --- | --- | --- |",
                "| TE-1 | 精度与必填校验 | 提交含 19.95 单价与缺失 store_code 请求 | 正常项保留 19.95，缺失 store_code 返回 400 | 单元测试 | AC-1 |",
                "| TE-2 | 汇总与权限校验 | 以店员和店长身份分别调用汇总与导出接口 | 店员导出返回 403，店长导出与汇总金额一致 | 单元测试 | AC-2 |",
                "",
            ]
        )
    sections.extend(
        [
            "## 阶段拆分",
            "| 编号 | 任务 | 完成判定 | 仓库 |",
            "| --- | --- | --- | --- |",
            f"| S-1 | 实现 {title} 核心改动并补齐测试 | 单元测试全部通过且评审无阻塞 | {repo} |",
            "",
            "## 涉及仓库",
            f"- 主仓：{repo}",
            "",
        ]
    )
    return "\n".join(sections)


def build_plan_fields(
    *,
    version: int,
    tier: str,
    stage_ids: Sequence[str],
    follow_group: str,
    merge_gate: str = "关",
    review_limit: int = 2,
) -> dict[str, Any]:
    return {
        "version": version,
        "tier": tier,
        "review_limit": review_limit,
        "retro": True,
        "follow_group": follow_group,
        "confirm": {"合并进基线": merge_gate, "合并主分支": "开"},
        "gates": {
            "进入需求规划": "自动",
            "进入阶段交付": "自动",
            "进入环境验证": "自动",
            "进入上线准备": "自动",
        },
        "stages": [
            {"id": sid, "name": STAGE_NAMES[sid], "task": STAGE_NAMES[sid], "done_when": ["完成目标并验证通过"]}
            for sid in stage_ids
        ],
    }


def find_action(next_out: Mapping[str, Any], *, issue_ref: str, action_type: str | None = None, key_prefix: str | None = None) -> dict[str, Any]:
    for act in next_out.get("actions") or []:
        if act.get("issue") != issue_ref:
            continue
        if action_type is not None and act.get("type") != action_type:
            continue
        if key_prefix is not None and not str(act.get("key") or "").startswith(key_prefix):
            continue
        return dict(act)
    raise RuntimeError(
        f"expected action (issue={issue_ref}, type={action_type}, prefix={key_prefix}) not found in {next_out}"
    )


def drain_asks_and_auto_confirms(
    h: SandboxHarness,
    role: str,
    *,
    decision: str = "同意",
    choice: str | None = None,
    stop_before_types: set[str] | None = None,
    on_before_confirm: Any = None,
) -> dict[str, Any]:
    """Advance scheduler ask / auto-confirm actions for `role` until next actionable step."""
    ref = h.refs_by_role[role]
    stop_types = stop_before_types or set()
    for _ in range(16):
        _, nxt = h.run_next(role)
        acts = [a for a in (nxt.get("actions") or []) if a.get("issue") == ref]
        if not acts:
            return nxt
        act = acts[0]
        atype = act.get("type")
        if atype in stop_types:
            return nxt
        if atype == "记确认（自动通过）":
            h.record_auto_confirm(act["key"])
            continue
        if atype == "记待您确认并敲搭档":
            h.record_ask(act["key"])
            ask_key = act.get("local_ask_key") or act["ask_key"].split(":", 1)[1]
            if callable(on_before_confirm):
                on_before_confirm(ask_key, act)
            ckey: str | None = None
            if act.get("topic") == "确认开工" and ask_key.startswith("ask:入口:"):
                ckey = f"confirm:确认开工:{ask_key}"
            h.record_sim_confirm(role, ask_key, decision=decision, choice=choice, confirm_key=ckey)
            continue
        return nxt
    raise RuntimeError(f"exceeded drain loop for {role}")


def run_e3_tamper_and_recover(h: SandboxHarness, role: str) -> None:
    """Inject out-of-band label+ledger tamper, detect via patrol, verify sync freeze, recover via compliant void."""
    ref = h.refs_by_role[role]
    num = ref.rsplit("#", 1)[1]

    # Establish last_synced_view_digest via a clean patrol pass first.
    h.run_patrol(role)
    pre_tamper = h.load_store()

    data = deepcopy(pre_tamper)
    iss = data["repos"][h.repo]["issues"][num]
    if "loop:卡住" not in iss["labels"]:
        iss["labels"] = sorted([*iss["labels"], "loop:卡住"])
    ledger_comment = next(
        c for c in iss["comments"] if (parse_comment_record(c) or {}).get("kind") == "ledger"
    )
    ledger_comment["body"] = ledger_comment["body"] + "\n外部手工篡改派生视图"
    ledger_comment["updated_at"] = h.clock.now_iso()
    h.save_store(data)
    h.clock.advance(seconds=1)

    # E3 detection frame: patrol flags 对账不符 without overwriting tampered view.
    _, pat_out = h.run_patrol(role, event="E3", pre_tamper_snapshot=pre_tamper)
    if not any(f.get("finding") == "对账不符" for f in (pat_out.get("findings") or [])):
        raise RuntimeError(f"E3 patrol did not detect tamper: {pat_out}")

    # Sync MUST stay frozen due to anomaly.
    _, sync_frozen = h.run_sync(role)
    if sync_frozen.get("view_sync_skipped_due_to_anomaly") is not True:
        raise RuntimeError(f"E3 sync was not frozen on anomaly: {sync_frozen}")

    # Scheduler emits reconcile-mismatch bell -> record it.
    _, nxt = h.run_next(role)
    bell_act = find_action(nxt, issue_ref=ref, action_type="记门铃并敲门铃", key_prefix="reconcile-mismatch:")
    h.record_bell(bell_act["key"])

    # Partner voids ONLY patrol + bell (never ledger), then runs sync to rebuild canonical view.
    iss_now = h.get_issue(role)
    void_targets: list[int] = []
    for c in iss_now["comments"]:
        rec = parse_comment_record(c) or {}
        if rec.get("kind") == "patrol" and rec.get("finding") == "对账不符":
            void_targets.append(int(c["id"]))
        elif rec.get("kind") == "bell" and str(rec.get("key") or "").startswith("bell:reconcile-mismatch:"):
            void_targets.append(int(c["id"]))
    for cid in void_targets:
        h.run_void(role, cid, "核实为外部私改派生视图，作废异常告警并由脚本重建视图")

    _, sync_recovered = h.run_sync(role)
    if sync_recovered.get("view_sync_skipped_due_to_anomaly") is True:
        raise RuntimeError(f"E3 recovery sync remained frozen: {sync_recovered}")


def complete_close_and_retro(h: SandboxHarness, role: str, *, result: str, reason: str) -> None:
    """Close demand (`完成` or `放弃`), execute stage 6 retro session, and reach `loop:已结束`."""
    ref = h.refs_by_role[role]
    h.run_close_record(role, result=result, reason=reason)
    for _ in range(12):
        _, nxt = h.run_next(role)
        acts = [a for a in (nxt.get("actions") or []) if a.get("issue") == ref]
        if not acts:
            break
        act = acts[0]
        atype = act.get("type")
        if atype == "收尾步骤":
            h.run_close_step(act["key"])
        elif atype == "开会话":
            brief = h.open_brief(role, act["key"])
            h.submit_receipt(
                role,
                brief,
                {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "单需求复盘完成"}]},
                "已完成单需求复盘并核对指标事实。",
            )
        elif atype == "结束会话":
            fq_brief = act.get("fq_brief_key") or f"{ref}:{act.get('local_brief_key')}"
            h.stop_session(role, act["key"], fq_brief)
        else:
            raise RuntimeError(f"unexpected close-out action for {role}: {act}")
    iss = h.get_issue(role)
    if "loop:已结束" not in iss.get("labels", []):
        raise RuntimeError(f"{role} did not reach loop:已结束; labels={iss.get('labels')}")


def run_readonly_cmd(cmd: Sequence[str], *, cwd: Any) -> tuple[int, str]:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode, combined
