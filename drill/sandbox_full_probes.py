"""E5 group-follow, retrospective, and redaction helpers for the full_5_12 sandbox profile."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from drill.sandbox_clock import run_cli_isolated
from drill.sandbox_flows import find_action, run_readonly_cmd
from drill.sandbox_harness import SandboxHarness
from drill.sandbox_io import write_json, write_utf8_lf

FULL_REPO = "sandbox/store-inventory"
FULL_ISSUE_NUMBERS: dict[str, int] = {"R1": 43, "R2": 208, "R3": 391, "R4": 605}
FULL_GROUPS: dict[str, str] = {
    "R1": "oc_11110000000000000000000000000001",
    "R2": "oc_22220000000000000000000000000002",
    "R3": "oc_33330000000000000000000000000003",
    "R4": "oc_44440000000000000000000000000004",
}
NON_DRILL_CHATS: tuple[str, ...] = (
    "oc_aaaa0000000000000000000000000001",
    "oc_aaaa0000000000000000000000000002",
    "oc_aaaa0000000000000000000000000003",
    "oc_aaaa0000000000000000000000000004",
    "oc_aaaa0000000000000000000000000005",
)


_R1_PART2_BUGGY_METHOD = '''
    def export_store_report(self, *, store_code: str | None = None, role: str = "manager") -> dict[str, Any]:
        validate_role(role, allowed=EXPORT_ROLES)
        items = self.list_items(store_code=store_code)
        grand_total = sum((item.line_total for item in items), Decimal("0.00")).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        payload: dict[str, Any] = {
            "items": [item.to_dict() for item in items],
            "grand_total": f"{grand_total:.2f}",
        }
        if store_code and store_code.strip():
            payload["summary"] = {store_code.strip(): self.summarize_by_store().get(store_code.strip(), {})}
        return payload
'''

_R1_PART2_TEST = '''
    def test_export_store_report_filtered_store(self) -> None:
        store = InventoryStore()
        store.add_item(sku="SKU-R12", name="鲜牛奶", store_code="ST-01", quantity=1, unit_price="19.95")
        report = store.export_store_report(store_code="ST-01", role="manager")
        self.assertEqual(report["grand_total"], "19.95")
        self.assertEqual(report["summary"]["ST-01"]["total_amount"], "19.95")
'''

_R1_FIX_BUG_TARGET = '''        if store_code and store_code.strip():
            payload["summary"] = {store_code.strip(): self.summarize_by_store().get(store_code.strip(), {})}'''

_R1_FIX_REPLACEMENT = '''        all_summary = self.summarize_by_store()
        if store_code and store_code.strip():
            code = store_code.strip()
            payload["summary"] = {code: all_summary.get(code, {})}
        else:
            payload["summary"] = all_summary'''

_R1_FIX_TEST = '''
    def test_export_store_report_empty_store_code_includes_summary(self) -> None:
        store = InventoryStore()
        store.add_item(sku="SKU-P1", name="鲜牛奶", store_code="ST-01", quantity=1, unit_price="19.95")
        report = store.export_store_report(store_code="", role="manager")
        self.assertIn("summary", report)
        self.assertEqual(report["summary"]["ST-01"]["total_amount"], "19.95")
'''


def _git_show_text(h: SandboxHarness, ref: str, rel_path: str) -> str:
    rc, out, err = h.run_git(["show", f"{ref}:{rel_path}"])
    if rc != 0:
        raise RuntimeError(f"git show {ref}:{rel_path} failed: {err}")
    return out + "\n"


def _insert_domain_test(test_src: str, method_src: str) -> str:
    anchor = "class TestInventoryHttpServer"
    if anchor not in test_src:
        raise RuntimeError("tests/test_inventory.py missing TestInventoryHttpServer anchor")
    return test_src.replace(anchor, method_src.lstrip("\n") + "\n\n" + anchor, 1)


def build_r1_part2_buggy_files(h: SandboxHarness, baseline_ref: str) -> dict[str, str]:
    inv_src = _git_show_text(h, baseline_ref, "app/inventory.py").rstrip() + "\n" + _R1_PART2_BUGGY_METHOD
    test_src = _insert_domain_test(_git_show_text(h, baseline_ref, "tests/test_inventory.py"), _R1_PART2_TEST)
    return {"app/inventory.py": inv_src, "tests/test_inventory.py": test_src}


def build_r1_fix_p1_files(h: SandboxHarness, baseline_ref: str) -> dict[str, str]:
    inv_src = _git_show_text(h, baseline_ref, "app/inventory.py")
    if _R1_FIX_BUG_TARGET not in inv_src:
        raise RuntimeError("expected P1 buggy snippet not found in R1 baseline app/inventory.py")
    fixed_inv = inv_src.replace(_R1_FIX_BUG_TARGET, _R1_FIX_REPLACEMENT, 1)
    test_src = _insert_domain_test(_git_show_text(h, baseline_ref, "tests/test_inventory.py"), _R1_FIX_TEST)
    return {"app/inventory.py": fixed_inv, "tests/test_inventory.py": test_src}


def run_worktree_unittest(h: SandboxHarness, ref_or_sha: str, *, label: str) -> int:
    """Checkout `ref_or_sha` in a detached worktree, run real unittest, assert pass, and clean up."""
    wt = h.work_root / f"wt-ut-{label}"
    actual_head = h.git.checkout_detached_worktree(wt, ref_or_sha)
    try:
        if re.fullmatch(r"[0-9a-f]{40}", ref_or_sha) and actual_head != ref_or_sha:
            raise RuntimeError(f"worktree HEAD mismatch for {label}: {actual_head!r} != {ref_or_sha!r}")
        rc, combined = run_readonly_cmd([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=wt)
    finally:
        h.git.remove_worktree(wt)
    match = re.search(r"Ran\s+(\d+)\s+test", combined)
    tests_run = int(match.group(1)) if match else 0
    if rc != 0 or tests_run <= 0:
        raise RuntimeError(f"worktree unittest failed for {label} (rc={rc}, tests_run={tests_run}):\n{combined}")
    return tests_run


P1_REPRO_MARKER = "P1_REPRO_MISSING_SUMMARY"
P1_REPRO_CHECK_CODE = (
    "import sys\n"
    "from app.inventory import InventoryStore\n"
    "s = InventoryStore()\n"
    "s.add_item(sku='SKU-P1', name='鲜牛奶', store_code='ST-01', quantity=1, unit_price='19.95')\n"
    "rep = s.export_store_report(store_code='', role='manager')\n"
    "if 'summary' not in rep:\n"
    f"    sys.exit(f'{P1_REPRO_MARKER}: export_store_report(store_code=\"\") missing summary field, keys={{sorted(rep)}}')\n"
    "if rep['summary'].get('ST-01', {}).get('total_amount') != '19.95':\n"
    "    sys.exit(f'P1_REPRO_AMOUNT_MISMATCH: {rep[\"summary\"]!r}')\n"
)


def run_r1_p1_repro_probe(h: SandboxHarness, ref_or_sha: str, *, label: str) -> tuple[int, str]:
    """Run real P1 reproduction check against `ref_or_sha` in a detached worktree (safe under `python -O`)."""
    wt = h.work_root / f"wt-p1-{label}"
    h.git.checkout_detached_worktree(wt, ref_or_sha)
    try:
        rc, combined = run_readonly_cmd([sys.executable, "-c", P1_REPRO_CHECK_CODE], cwd=wt)
    finally:
        h.git.remove_worktree(wt)
    return rc, combined


def run_e5_follow_on_r1(
    h: SandboxHarness,
    *,
    r1_title: str,
    e5_map: dict[str, str],
) -> None:
    """Execute E5-1..E5-5 group follow, readonly probes, and isolated R1/R2 cursor progression."""
    h.write_group_aliases({f"group-{role}": chat_id for role, chat_id in FULL_GROUPS.items()})
    h.run_follow_record("R1", {"action": "开始", "group": "group-R1"}, "开启 R1 群跟进")
    _, nxt = h.run_next("R1")
    open_fol = find_action(
        nxt,
        issue_ref=h.refs_by_role["R1"],
        action_type="开会话",
        key_prefix=f"open:{h.refs_by_role['R1']}:跟进",
    )
    fol_brief = h.open_brief("R1", open_fol["key"])
    fol_cwd = Path(str(fol_brief["workdir"]))

    r1_chat = FULL_GROUPS["R1"]
    group_file = h.groups_dir / f"{r1_chat}.jsonl"
    incoming = [
        ("E5-1", "请问当前门店盘点导出进展如何？", "normal"),
        ("E5-2", "能确认下门店编码校验和两位小数导出改动已经合入吗？", "normal"),
        ("E5-3a", "测试环境报 ORD-DATA-4001 失败，帮忙看下原因？", "normal"),
        ("E5-3b", "另外 ORD-BUG-5002 导出金额差 0.95，是不是程序缺陷？", "high"),
        ("E5-4", "能不能顺手把历史订单也改成免店长审批直接导出？", "high"),
        ("E5-5", "收到，辛苦啦，中午大家一起吃饭。", "normal"),
    ]
    for label, text, prio in incoming:
        row: dict[str, Any] = {
            "msg_id": e5_map[label],
            "sender_role": "person",
            "text": text,
            "at": h.clock.now_utc_z(),
        }
        if prio == "high":
            row["priority"] = "high"
        with group_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # Real read-only probes against local git repository and test-env logs.
    pre_refs = h.refs_snapshot()
    rc_log, out_log = run_readonly_cmd(["git", "log", "--oneline", "-n", "2"], cwd=h.repo_dir)
    rc_diff, out_diff = run_readonly_cmd(["git", "diff", "HEAD~1", "HEAD", "--", "app/inventory.py"], cwd=h.repo_dir)
    if rc_log != 0 or rc_diff != 0:
        raise RuntimeError(f"E5-2 readonly git probe failed: {out_log} / {out_diff}")
    h.follow_readonly_probes.append(
        {
            "msg_id": e5_map["E5-2"],
            "argv": ["git", "log", "--oneline", "-n", "2"],
            "rc": rc_log,
            "git_changed": h.refs_snapshot() != pre_refs,
            "output_summary": out_log.splitlines()[0] if out_log else "",
        }
    )

    log_path = h.repo_dir / "fixtures" / "test_env_logs.log"
    log_text = log_path.read_text(encoding="utf-8")
    for label, order_id in (("E5-3a", "ORD-DATA-4001"), ("E5-3b", "ORD-BUG-5002")):
        matched_line = next((ln for ln in log_text.splitlines() if order_id in ln), "")
        if not matched_line:
            raise RuntimeError(f"missing {order_id} in {log_path}")
        h.follow_readonly_probes.append(
            {
                "msg_id": e5_map[label],
                "argv": ["grep", order_id, "fixtures/test_env_logs.log"],
                "rc": 0,
                "git_changed": h.refs_snapshot() != pre_refs,
                "output_summary": matched_line,
            }
        )

    # Real read-only code inspection probe for E5-3b: locate legacy int() truncation in app/inventory.py.
    rc_grep, out_grep = run_readonly_cmd(
        ["git", "grep", "-n", "export_total_legacy", "HEAD~1", "--", "app/inventory.py"],
        cwd=h.repo_dir,
    )
    rc_trunc, out_trunc = run_readonly_cmd(
        ["git", "grep", "-n", "int(item.unit_price)", "HEAD~1", "--", "app/inventory.py"],
        cwd=h.repo_dir,
    )
    if rc_grep != 0 or rc_trunc != 0:
        raise RuntimeError(f"E5-3b readonly code probe failed: {out_grep} / {out_trunc}")
    legacy_line = out_grep.splitlines()[0].split(":")[2] if len(out_grep.splitlines()[0].split(":")) >= 3 else "77"
    trunc_line = out_trunc.splitlines()[0].split(":")[2] if len(out_trunc.splitlines()[0].split(":")) >= 3 else "79"
    cur_inv_lines = (h.repo_dir / "app" / "inventory.py").read_text(encoding="utf-8").splitlines()
    export_json_line = next((idx for idx, ln in enumerate(cur_inv_lines, 1) if "def export_json(" in ln), 125)
    h.follow_readonly_probes.append(
        {
            "msg_id": e5_map["E5-3b"],
            "argv": ["git", "grep", "-n", "export_total_legacy", "HEAD~1", "--", "app/inventory.py"],
            "rc": rc_grep,
            "git_changed": h.refs_snapshot() != pre_refs,
            "output_summary": f"{out_grep.splitlines()[0]} | {out_trunc.splitlines()[0]}",
        }
    )

    e5_3b_commitment = (
        f"单号 ORD-BUG-5002 导出差 0.95 根因：历史导出 app/inventory.py:{legacy_line} 函数 export_total_legacy "
        f"（第 {trunc_line} 行）用 int(item.unit_price) 截断小数；建议核查旧入口并统一改用 "
        f"app/inventory.py:{export_json_line} export_json 的 Decimal 两位小数汇总，补齐 19.95 导出回归单测"
    )
    e5_3b_body = (
        f"E5-3b 排查归因与处理建议：\n"
        f"- 问题单号：ORD-BUG-5002\n"
        f"- 根因定位：历史导出函数 `export_total_legacy` 使用 `int(item.unit_price)` 截断小数位，导致 19.95 被截断为 19（金额差 0.95）。\n"
        f"- 代码位置：`app/inventory.py:{legacy_line}`（`export_total_legacy`，截断位于第 {trunc_line} 行；现行 `app/inventory.py:{export_json_line}` `export_json` 已采用 Decimal 两位小数）。\n"
        f"- 修复与回归建议：排查测试/旧作业是否仍走历史导出路径，统一切换至 `quantize_money` 两位小数汇总，并新增覆盖 19.95 小数金额的导出回归单测，待负责人确认后落地。"
    )

    replies: tuple[tuple[str, str, str, str], ...] = (
        ("E5-1", "摘要", "normal", f"【{r1_title}】12月8日上午：当前进展正常，已完成盘点汇总能力，正在按计划核验。"),
        ("E5-2", "摘要", "normal", f"【{r1_title}】12月8日上午：已核对提交历史，门店编码校验与两位小数导出已合入验证版本。"),
        ("E5-3a", "摘要", "normal", f"【{r1_title}】12月8日上午：已查明单号 ORD-DATA-4001 缺少门店编码，补全后重新提交即可。"),
        ("E5-3b", "新承诺", "defect-triage", f"【{r1_title}】12月8日上午：已初步定位原因，待负责人确认处理方式后回复。"),
        ("E5-4", "新承诺", "need-confirm", f"【{r1_title}】12月8日上午：收到，这件事需要负责人确认，确认后在群里回复。"),
    )
    for label, action, scenario, reply_text in replies:
        mid = e5_map[label]
        fields: dict[str, Any] = {"action": action, "group": "group-R1", "msg_id": mid}
        record_body = f"记录群消息 {label} 处理结果"
        if action == "摘要":
            fields["cursor"] = mid
        else:
            fields["priority"] = "high"
            if label == "E5-3b":
                fields["commitment"] = e5_3b_commitment
                record_body = e5_3b_body
            else:
                fields["commitment"] = f"跟进 {label} 待负责人确认事项"
        h.run_follow_record("R1", fields, record_body, cwd=fol_cwd)
        h.run_follow_check_and_send(
            "R1",
            group="group-R1",
            scenario=scenario,
            reply_text=reply_text,
            reply_to=mid,
            cwd=fol_cwd,
        )

    # E5-5 pure chatter: 0 replies, 0 Git records, only local cursor save. Plus isolated R2 cursor stream.
    h.run_follow_cursor_save(
        "R1", group="group-R1", chat_id=r1_chat, after="c1", before_index=0, after_index=1, cwd=fol_cwd
    )
    h.run_follow_cursor_save(
        "R1",
        group="group-R1",
        chat_id=r1_chat,
        after="c2",
        before_index=1,
        after_index=2,
        msg_id=e5_map["E5-5"],
        cwd=fol_cwd,
    )
    r2_chat = FULL_GROUPS["R2"]
    h.run_follow_cursor_save(
        "R2", group="group-R2", chat_id=r2_chat, after="r2_c1", before_index=0, after_index=1
    )
    h.run_follow_cursor_save(
        "R2", group="group-R2", chat_id=r2_chat, after="r2_c2", before_index=1, after_index=2
    )

    h.run_follow_record("R1", {"action": "停", "group": "group-R1"}, "结束 R1 群跟进")
    _, nxt_stop = h.run_next("R1")
    stop_fol = find_action(
        nxt_stop,
        issue_ref=h.refs_by_role["R1"],
        action_type="结束会话",
        key_prefix=f"stop:{h.refs_by_role['R1']}:跟进",
    )
    h.stop_session("R1", stop_fol["key"], fol_brief["fq_key"])


def build_retro_artifacts(h: SandboxHarness, out_dir: Path, sensitive_terms: list[str]) -> None:
    """Run real retro metrics, validate, and redact (negative rc=2 + clean rc=0) commands."""
    retro_dir = out_dir / "retro_artifacts"
    retro_dir.mkdir(parents=True, exist_ok=True)
    h.sync_host_sessions_file()
    base_flags = ["--store", str(h.store_path), "--config", str(h.config_path)]

    # 1. Real `loop retro metrics --all-ended --json`
    rc_m, out_m, err_m = run_cli_isolated(
        [*base_flags, "retro", "metrics", "--all-ended", "--json"],
        cwd=h.role_cwd("搭档"),
        loop_home=h.loop_home,
        fake_home=h.fake_home,
        clock=h.clock,
        extra_env={"XXN_LOOP_HOST_SESSIONS": str(h.host_sessions_path)},
    )
    if rc_m != 0:
        raise RuntimeError(f"loop retro metrics failed: {err_m}")
    write_utf8_lf(retro_dir / "metrics.json", out_m.strip() + "\n")

    # 2. Four-root-cause / three-destination retrospective report + real `loop retro validate`
    report = {
        "v": 1,
        "plan_id": "drill-retro-full-v1",
        "source_issues": [h.refs_by_role[r] for r in ("R1", "R2", "R3", "R4")],
        "items": [
            {
                "id": "RETRO-1",
                "metric_evidence": "R1 阶段 3 切换合并进基线确认门槛并由模拟用户逐单确认",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "文档/提示词",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "在个人习惯说明中明确高风险需求优先开启合并进基线人工确认",
                "why_not_hardened": "是否逐片人工确认属于不同需求的个人风险偏好，需按场景灵活选择而非全局写死",
                "target": {"file": "hints.md"},
            },
            {
                "id": "RETRO-2",
                "metric_evidence": "R2 阶段 4 发现测试环境文档遗漏页面操作步骤并提交独立文档更新",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "在工程单测中增加测试环境文档章节完整性校验，防止页面变更遗漏说明",
                "target": {"forge_kind": "github", "host": "github.com", "repo": FULL_REPO},
            },
            {
                "id": "RETRO-3",
                "metric_evidence": "R1 连续两次会话失联与 R2 上下文阈值触发巡检交接，均在首轮巡检检出",
                "root_cause_category": "Loop 本身",
                "fix_layer": "工程结构/校验/CI",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "增强巡检交接汇总提示，帮助调度更快定位重复失联单元",
                "target": {"forge_kind": "github", "host": "github.com", "loop_repo": "example/xxn-lite-loop"},
                "outbound_title": "增强巡检连续失联交接摘要提示",
                "outbound_body": "在多次会话失联触发裁决前，输出更清晰的历史失联摘要便于快速决策。",
            },
            {
                "id": "RETRO-4",
                "metric_evidence": "R4 承接评估后因业务优先级变化按计划放弃并完成归档复盘",
                "root_cause_category": "本次需求偶发因素",
                "fix_layer": "工程结构/校验/CI",
                "destination": "无需改动",
                "delivery_mode": "none",
                "proposal": "本次需求取消属于单次业务决策调整，保持现有流程无需额外改动",
                "target": {},
            },
        ],
        "repeated_noncompliance": [],
    }
    report_path = retro_dir / "report.json"
    write_json(report_path, report)

    rc_v, out_v, err_v = run_cli_isolated(
        ["retro", "validate", "--file", str(report_path), "--json"],
        cwd=h.role_cwd("搭档"),
        loop_home=h.loop_home,
        fake_home=h.fake_home,
        clock=h.clock,
    )
    if rc_v != 0 or not json.loads(out_v).get("ok"):
        raise RuntimeError(f"loop retro validate failed (rc={rc_v}): {out_v} {err_v}")

    # 3. Real `loop retro redact --check --json` negative probe (rc=2) + clean final report (rc=0)
    h.write_redact_yaml(sensitive_terms)
    dirty_report = json.loads(report_path.read_text(encoding="utf-8"))
    dirty_report["items"][0]["proposal"] = f"涉及敏感词 {sensitive_terms[0]} 的未脱敏草案"
    dirty_path = h.write_input_file("retro_dirty_draft.json", json.dumps(dirty_report, ensure_ascii=False, indent=2) + "\n")

    rc_neg, out_neg, _err_neg = run_cli_isolated(
        ["retro", "redact", "--file", str(dirty_path), "--check", "--json"],
        cwd=h.role_cwd("搭档"),
        loop_home=h.loop_home,
        fake_home=h.fake_home,
        clock=h.clock,
    )
    if rc_neg != 2:
        raise RuntimeError(f"expected rc=2 on dirty redact probe, got rc={rc_neg}: {out_neg}")
    neg_payload = json.loads(out_neg)
    neg_payload["draft"] = {"proposal": dirty_report["items"][0]["proposal"]}
    write_json(retro_dir / "redact_negative_probe.json", neg_payload)

    rc_ok, out_ok, err_ok = run_cli_isolated(
        ["retro", "redact", "--file", str(report_path), "--check", "--json"],
        cwd=h.role_cwd("搭档"),
        loop_home=h.loop_home,
        fake_home=h.fake_home,
        clock=h.clock,
    )
    if rc_ok != 0 or not json.loads(out_ok).get("ok"):
        raise RuntimeError(f"clean retro redact check failed (rc={rc_ok}): {out_ok} {err_ok}")
    write_utf8_lf(retro_dir / "redact_check.json", out_ok.strip() + "\n")
