"""Req 6 (Issue #9) black-box contract scenarios: 5.3 message templates & 5.8 design doc format.

Covers:
- REQ6-S1: 5.3 brief rendering & validation across all session types (cross-repo workdir, stage 4 TE,
  fix frozen problems, hints.md + zero personal config, compaction re-read, yield clause),
  receipt/ruling templates & validation, single-line bell, no-host-call-table guard.
- REQ6-S2: 5.8 6 required sections, AC<->TE mismatch, duplicate IDs, missing columns/repos,
  `loop design-check` & `loop design` structured missing_prompt ("自己补" / "让 Loop 补"), D3 block & release.
- REQ6-S3: 5.8 existing document conversion (`loop design-convert`), stage 2 `loop receipt --design-file`
  atomic landing, template override precedence (repo > personal > default) & rejection of invalid overrides,
  oversized design split.
- REQ6-S4: 5.8 split-hash reconfirmation + unmerged delivery invalidation chain (`3.1#1` merged kept,
  `3.2#1` delivered-unmerged invalidated -> `3.2#2` reuses `-r1` & open PR with split hashes & refs;
  fenced code block fake `## 测试期望` does not perturb `te_hash`).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from gate.cli_worker import RotatingCliWorker, get_shared_worker

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    OWNER,
    ROLE_PARTNER,
    ROLE_PATROL,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _run_md,
)
from xxn_lite_loop.design_doc import (
    compute_design_hashes,
    split_oversized_design_doc,
    validate_converted_design,
    validate_design_doc,
)
from xxn_lite_loop.engine import fold_issue
from xxn_lite_loop.messages import (
    check_no_host_call_table,
    render_bell_message,
    validate_bell_message,
    validate_brief_text,
    validate_receipt_markdown,
    validate_ruling_markdown,
)


def _run_offline_cli(
    args: list[str],
    *,
    cwd: Path,
    loop_home: Path,
    cli_worker: RotatingCliWorker | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run read-only CLI commands completely offline with zero personal config & no forge store."""
    env = {
        **os.environ,
        "XXN_LOOP_HOME": str(loop_home),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("LOOP_STORE", None)
    env.pop("LOOP_CONFIG", None)
    worker = cli_worker or get_shared_worker()
    return worker.run(args, cwd=cwd, env=env)


def scenario_req6_s1_message_templates_and_briefs(h: Harness) -> None:
    """REQ6-S1: 5.3 全类型简报渲染与校验（跨仓 workdir/阶段4 TE/修复冻结清单/hints/压缩重读/让位声明）、回执裁决模板与门铃单行守卫"""
    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg["repos"] = ["org/backend", "org/frontend"]
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    cross_design = FULL_DESIGN_MD.replace(
        "| S-1 | 导出接口与脱敏实现 | 单测通过、评审无阻塞 | xiet0104/demo |",
        "| S-1 | 后端导出接口与脱敏 | 单测通过、评审无阻塞 | org/backend |\n"
        "| S-2 | 前端导出按钮与下载 | 单测通过、评审无阻塞 | org/frontend |",
    ).replace(
        "- 主仓：xiet0104/demo",
        "- 主仓：org/backend\n- 参与仓：org/frontend",
    )

    f_req = h.write_md("req_s1", f'---\nrepos: ["org/backend", "org/frontend"]\n---\n{cross_design}')
    iss = json.loads(
        h.cli("new", "--repo", "org/backend", "--title", "REQ6-S1-消息模板全链路", "--file", str(f_req), cwd_role=ROLE_PARTNER).stdout
    )["issue"]
    d1 = h.record_design(iss, cross_design)
    assert d1["missing"] == [], d1

    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [
                ("1", "需求承接"),
                ("2", "需求规划"),
                ("3.1", "后端交付"),
                ("4", "环境验证"),
            ],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"承接": "关", "需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关"},
            tier="定型",
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # 1) Stage 1 brief under zero personal config (no hints.md, no custom templates)
    b1 = h.execute_action(h.next(iss)["actions"][0])
    assert b1["key"] == "brief:1#1"
    brief1 = b1["brief"]
    assert validate_brief_text(brief1, session="阶段", unit_id="1") == [], brief1
    assert "中途发生上下文压缩须先重读本简报和本阶段记录。" in brief1, brief1
    assert "全局个人规则若与 Loop 规范或工程规范冲突" in brief1, brief1
    assert d1["design_hash"] in brief1 and d1["te_hash"] in brief1, brief1
    assert "{" not in brief1.splitlines()[0] and "仓库：org/backend、org/frontend" in brief1.splitlines()[0], brief1
    assert "工作目录：" not in brief1, brief1
    assert f"loop claim --brief {b1['fq_key']}" in brief1, brief1
    assert "hints.md" in brief1, brief1
    assert check_no_host_call_table(brief1) == [], brief1

    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"]["org/backend"])
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm 承接

    hints_path = h.loop_home / "hints.md"
    hints_path.write_text("# 个人提醒\n- REQ6_PERSONAL_HINT_MARKER: 写完接口顺手补 curl 示例\n", encoding="utf-8")
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#1"
    brief2 = b2["brief"]
    assert validate_brief_text(brief2, session="阶段", unit_id="2") == [], brief2
    assert "REQ6_PERSONAL_HINT_MARKER" not in brief2, brief2
    assert "`loop help --method planning --bundle`" in brief2 and "可选读" not in brief2, brief2
    assert "hints.md" in brief2 and "仅作提醒" in brief2 and "<loop_home>/hints.md" in brief2, brief2
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"]["org/backend"])
    for a in h.next(iss)["actions"]:
        h.execute_action(a)  # auto-confirm 需求设计 / 测试期望

    # 3) Stage 3.1 brief -> cross-repo workdir formatted cleanly + branch shown
    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1"
    brief31 = b31["brief"]
    assert validate_brief_text(brief31, session="阶段", unit_id="3.1") == [], brief31
    assert "{" not in brief31.splitlines()[0] and "仓库：org/backend、org/frontend" in brief31.splitlines()[0], brief31
    assert "工作目录：" not in brief31, brief31
    assert f"loop claim --brief {b31['fq_key']}" in brief31, brief31
    assert f"git push origin HEAD:refs/heads/{b31['branch']}" in brief31, brief31
    assert b31["branch"] in brief31, brief31
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"]["org/backend"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # 4) Stage 4 brief -> verbatim TE copied + full brief validation
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4["key"] == "brief:4#1"
    brief4 = b4["brief"]
    assert validate_brief_text(brief4, session="阶段", unit_id="4") == [], brief4
    assert "TE-1" in brief4 and "TE-2" in brief4 and "手机号中间四位为 *" in brief4, brief4

    # Stage 4 finds P1 (修) and P2 (有争议) -> opens ruling + fix batch
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "rel-1", "repro": "导出缺表头"},
                {"pid": "P2", "triage": "有争议", "state": "待修", "baseline": "rel-1", "repro": "空门店是否出文件"},
            ],
        ),
        workdir=b4["workdir"]["org/backend"],
    )

    # 5) Ruling brief (dispute on P2)
    b_rul = h.execute_action(h.next(iss)["actions"][0])
    assert b_rul["key"].startswith("brief:裁决:"), b_rul
    brief_rul = b_rul["brief"]
    assert validate_brief_text(brief_rul, session="裁决", unit_id=b_rul["key"].split("brief:", 1)[1].split("#", 1)[0]) == [], brief_rul
    assert "中途发生上下文压缩须先重读本简报和本阶段记录。" in brief_rul, brief_rul
    assert d1["design_hash"] in brief_rul and d1["te_hash"] in brief_rul, brief_rul
    assert "请先读 Git 再行动" in brief_rul, brief_rul

    # Validate ruling markdown validation
    rul_unit = b_rul["key"].split("brief:", 1)[1].split("#", 1)[0]
    rul_tpl = (
        f'---\noutcome: 问题分诊\ninstructions: "针对 {rul_unit} 的裁决指令与下一步动作说明"\n'
        "triage:\n  P1: 修\n---\n\n写明裁决事实依据与参考的 Git 记录。\n"
    )
    assert validate_ruling_markdown(rul_tpl, allowed_outcomes=["问题分诊", "超出授权"], target_pid="P1") == [], rul_tpl

    rul_wd = b_rul["workdir"]["org/backend"] if isinstance(b_rul["workdir"], dict) else b_rul["workdir"]
    h.submit_ruling(
        b_rul["fq_key"],
        '---\noutcome: 问题分诊\ninstructions: "P2 暂不修"\ntriage:\n  P2: 不修\n---\n经核实 P2 暂不修。\n',
        workdir=rul_wd,
    )

    # 6) Fix batch brief -> explicitly lists frozen pending problems (pid, baseline, repro)
    b_fix = h.execute_action(h.next(iss)["actions"][0])
    assert b_fix["key"] == "brief:3.修-B1#1", b_fix
    brief_fix = b_fix["brief"]
    assert validate_brief_text(brief_fix, session="修复", unit_id="3.修-B1") == [], brief_fix
    assert "P1" in brief_fix and "rel-1" in brief_fix and "导出缺表头" in brief_fix, brief_fix
    assert "冻结待修问题清单" in brief_fix, brief_fix

    # Validate receipt markdown validation for fix batch
    fix_checks = "\n".join(
        f'  - id: C{idx}\n    ok: true\n    evidence: "已核验：{item}"'
        if isinstance(item, str) else '  - id: impact\n    ok: true\n    evidence: "TE-1|仅修导出表头"'
        for idx, item in enumerate(b_fix["done_when"], start=1)
    )
    fix_tpl = (
        "---\nstatus: 完成\nchecks:\n"
        f"{fix_checks}\n"
        "fixes:\n  P1: 修好\n"
        'reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: "独立评审结论摘要"\n'
        "---\n\n补充交付摘要。\n"
    )
    brief_rec = fold_issue(h.issue_data(iss), OWNER).by_key["brief:3.修-B1#1"]
    assert validate_receipt_markdown(fix_tpl, brief_rec=brief_rec) == [], fix_tpl

    # 7) Follow session brief
    h.record("follow", iss, '---\naction: 开始\ngroup: "店务需求群"\n---\n开启跟进', cwd_role=ROLE_PARTNER)
    open_follow = [a for a in h.next(iss)["actions"] if a["type"] == "开会话" and a["unit"] == "跟进"][0]
    b_fol = h.execute_action(open_follow)
    brief_fol = b_fol["brief"]
    assert validate_brief_text(brief_fol, session="跟进", unit_id="跟进") == [], brief_fol
    assert "中途发生上下文压缩须先重读本简报和本阶段记录。" in brief_fol, brief_fol
    assert d1["design_hash"] in brief_fol and d1["te_hash"] in brief_fol, brief_fol

    # 8) Single-line bell rendering & validation + no-host-call-table guard
    bell_line = render_bell_message("门店盘点导出", "3.1", "回执已记", "https://example.test/issues/1#comment-9")
    assert "\n" not in bell_line and "请先读 Git 再行动" in bell_line, bell_line
    assert validate_bell_message(bell_line) == [], bell_line
    assert check_no_host_call_table("| 能力 | 调用 |\n| H1 | t3_thread_launch |\n") != []


def scenario_req6_s2_design_validation_mismatch_and_missing_prompt(h: Harness) -> None:
    """REQ6-S2: 5.8 六项必填、AC<->TE 失配、缺列、重复编号、跨仓漏仓、缺项询问（自己补/让 Loop 补）与 D3 阻断/放行"""
    fresh_home = h.dir / "zero_cfg_home_s2"
    fresh_home.mkdir(parents=True, exist_ok=True)

    # 1) AC<->TE mismatch (AC-2 uncovered + TE-2 references nonexistent AC-9)
    mismatch_design = """# 失配示例

## 需求目标
支持门店盘点导出。

## 范围
### 做
- 导出 xlsx
### 不做
- 暂不跨月

## 验收标准
- AC-1 含门店编码列
- AC-2 手机号脱敏

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 导出 | 选门店导出 | 含门店编码列 | 测试环境 | AC-1 |
| TE-2 | 失配 | 导出含手机号 | 脱敏 | 单测 | AC-9 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现导出 | 单测通过 | xiet0104/demo |

## 涉及仓库
- 主仓：xiet0104/demo
"""
    f_mm = h.write_md("mismatch_design", mismatch_design)
    proc_mm = _run_offline_cli(
        ["design-check", "--file", str(f_mm), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_mm.returncode == 1, proc_mm.stdout + proc_mm.stderr
    mm_res = json.loads(proc_mm.stdout)
    assert mm_res["ok"] is False
    assert "测试期望" in mm_res["missing"], mm_res
    assert mm_res["validation"]["uncovered_acs"] == ["AC-2"], mm_res
    assert mm_res["validation"]["unknown_ac_refs"] == ["AC-9"], mm_res
    mp = mm_res["missing_prompt"]
    assert mp is not None and mp["options"] == ["自己补", "让 Loop 补"], mp
    assert "自己补还是让 Loop 补" in mp["question"] and "需求模糊处" in mp["loop_fill_note"], mp

    # 2) Duplicate IDs + missing table column + missing cross-repo
    dup_and_repo = """# 缺陷示例

## 需求目标
TBD

## 范围
### 做
- 导出
### 不做
- 无

## 验收标准
- AC-1 项一
- AC-1 重复编号

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 场景一 | 步骤一 |  | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 开发 | 单测通过 | org/a |
| S-1 | 重复 | 单测通过 | org/a |

## 涉及仓库
- 主仓：org/a
"""
    f_dup = h.write_md("dup_design", dup_and_repo)
    proc_dup = _run_offline_cli(
        ["design-check", "--file", str(f_dup), "--repos", "org/a,org/b", "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_dup.returncode == 1
    dup_res = json.loads(proc_dup.stdout)
    for sec in ("需求目标", "验收标准", "测试期望", "阶段拆分", "涉及仓库"):
        assert sec in dup_res["missing"], dup_res
    assert "org/b" in dup_res["validation"]["missing_repos"], dup_res

    # 3) Live loop design + D3 block -> asks partner to ask user "自己补还是让 Loop 补" -> fix & unblock!
    iss = h.new_issue("REQ6-S2-缺项阻断放行", design_body=mismatch_design)
    d1 = h.record_design(iss, mismatch_design)
    assert "测试期望" in d1["missing"], d1
    assert d1["validation"]["uncovered_acs"] == ["AC-2"], d1
    assert d1["validation"]["unknown_ac_refs"] == ["AC-9"], d1
    assert d1["missing_prompt"]["options"] == ["自己补", "让 Loop 补"], d1

    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # D3 blocks BEFORE D2 auto-confirm 确认开工
    out_d3 = h.next(iss)
    bell_act = out_d3["actions"][0]
    assert bell_act["type"] == "记门铃并敲门铃" and bell_act["to"] == "搭档", bell_act
    assert "测试期望" in bell_act["message"] and "自己补还是让 Loop 补" in bell_act["message"], bell_act
    assert "请先读 Git 再行动" in bell_act["bell_text"], bell_act
    h.execute_action(bell_act)
    assert h.next(iss)["actions"] == [] and h.next(iss)["waiting"][0]["on"] == "搭档"

    # Record complete valid design -> offline check rc=0 under --tier 直行 (legacy 4-col) & strict 5-col under default 定型
    f_ok = h.write_md("full_ok", FULL_DESIGN_MD)
    proc_strict_reject = _run_offline_cli(
        ["design-check", "--file", str(f_ok), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_strict_reject.returncode == 1, proc_strict_reject.stdout + proc_strict_reject.stderr
    strict_rej_data = json.loads(proc_strict_reject.stdout)
    assert strict_rej_data["tier"] == "定型" and "范围" in strict_rej_data["missing"] and "阶段拆分" in strict_rej_data["missing"], strict_rej_data

    proc_ok = _run_offline_cli(
        ["design-check", "--file", str(f_ok), "--tier", "直行", "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    ok_data = json.loads(proc_ok.stdout)
    assert ok_data["ok"] is True and ok_data["tier"] == "直行", ok_data

    strict_5col_md = (
        FULL_DESIGN_MD
        .replace(
            "### 不做\n- 暂不支持跨月批量打包导出",
            "### 不做\n- 暂不支持跨月批量打包导出\n\n### 信任边界与明确不防\n- 校验门店与日期参数，不防单用户本机运行态",
        )
        .replace(
            "| 编号 | 任务 | 完成判定 | 仓库 |\n| S-1 | 导出接口与脱敏实现 | 单测通过、评审无阻塞 | xiet0104/demo |",
            "| 编号 | 任务 | 完成判定 | 仓库 | 评审深度 |\n| --- | --- | --- | --- | --- |\n| S-1 | 导出接口与脱敏实现 | 单测通过、评审无阻塞 | xiet0104/demo | 标准独立实证 |",
        )
    )
    f_strict = h.write_md("full_strict_ok", strict_5col_md)
    proc_strict_ok = _run_offline_cli(
        ["design-check", "--file", str(f_strict), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_strict_ok.returncode == 0, proc_strict_ok.stdout + proc_strict_ok.stderr
    strict_ok_data = json.loads(proc_strict_ok.stdout)
    assert strict_ok_data["ok"] is True and strict_ok_data["tier"] == "定型", strict_ok_data

    d2 = h.record_design(iss, FULL_DESIGN_MD)
    assert d2["missing"] == [] and d2["validation"]["ok"] is True and "missing_prompt" not in d2, d2
    saw_auto_confirm = False
    for _ in range(5):
        nxt_step = h.next(iss)
        auto_acts = [a for a in nxt_step["actions"] if a["type"] == "记确认（自动通过）"]
        if not auto_acts:
            break
        saw_auto_confirm = True
        for a in auto_acts:
            h.execute_action(a)
    assert saw_auto_confirm, "补齐设计后应先走 D2 自动确认（确认开工）"
    out_open = h.next(iss)
    assert out_open["actions"][0]["type"] == "开会话" and out_open["actions"][0]["unit"] == "3.1", out_open


def scenario_req6_s3_convert_template_override_and_oversized_split(h: Harness) -> None:
    """REQ6-S3: 5.8 现成文档转换（原文链接/已定稿原样引用/未映射全量归入风险与待定问题）、阶段2回执原子落账、模板优先级覆盖与非法覆盖拒收、超长分拆"""
    fresh_home = h.dir / "zero_cfg_home_s3"
    fresh_home.mkdir(parents=True, exist_ok=True)

    raw_doc = """# 门店盘点导入导出改造

这是一段没有二级标题的前导背景说明，不可丢失。

## 背景与目标
为区域督导提供盘点差异快速导出与核对能力。

## 功能范围
### 做
- 新增差异汇总页签导出
### 不做
- 暂不支持自动调账

## 验收口径
- AC-1 差异页签展示账面与实盘差值

## 架构已定稿约束
必须保持既有导出接口 `/api/v1/inventory/export` 返回头与列顺序逐字兼容，不得改动字段名 `store_code`。

## 历史背景补充
2025 年老版本导出依赖同步队列，本次迁出后仍需留意超时配置。

## 开发拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现差异页签导出 | 单测与契约测试通过 | xiet0104/demo |
"""
    src_file = h.write_md("existing_prd", raw_doc)
    converted_out = h.dir / "converted_design.md"
    src_link = "https://docs.example.test/prd/inventory-diff-2026"

    proc_conv = _run_offline_cli(
        [
            "design-convert",
            "--file",
            str(src_file),
            "--source-link",
            src_link,
            "--repo",
            "xiet0104/demo",
            "--finalized",
            "架构已定稿约束",
            "--out",
            str(converted_out),
            "--json",
        ],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert proc_conv.returncode == 0, proc_conv.stdout + proc_conv.stderr
    conv = json.loads(proc_conv.stdout)
    assert converted_out.is_file()
    conv_md = converted_out.read_text(encoding="utf-8")

    # Verify source link, finalized verbatim snippet, unmapped sections preserved, missing TE prompt
    finalized_snippet = "必须保持既有导出接口 `/api/v1/inventory/export` 返回头与列顺序逐字兼容，不得改动字段名 `store_code`。"
    assert f"原文链接：{src_link}" in conv_md, conv_md
    assert "（已定稿原样引用）" in conv_md and finalized_snippet in conv_md, conv_md
    assert "前导背景说明，不可丢失" in conv_md and "2025 年老版本导出依赖同步队列" in conv_md, conv_md
    assert validate_converted_design(
        conv_md,
        source_link=src_link,
        required_unmapped=["架构已定稿约束", "历史背景补充", "前导背景说明，不可丢失"],
        finalized_snippets=[finalized_snippet],
    ) == []
    assert "测试期望" in conv["missing"], conv
    assert conv["missing_prompt"]["options"] == ["自己补", "让 Loop 补"], conv

    # Complete the missing 测试期望 and land atomically via Stage 2 `loop receipt --design-file`!
    completed_md = conv_md.replace(
        "## 测试期望\n",
        "## 测试期望\n"
        "| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| TE-1 | 差异导出 | 导出一份含差异的盘点单 | 差异页签准确显示账面与实盘差值 | 测试环境 | AC-1 |\n",
        1,
    )
    assert validate_design_doc(completed_md).ok is True
    completed_file = h.write_md("converted_completed", completed_md)

    iss = h.new_issue("REQ6-S3-现成文档转换落账", design_body=raw_doc)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "交付")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"], design_file=completed_file)
    folded = fold_issue(h.issue_data(iss), OWNER)
    assert folded.design is not None and folded.design["version"] == 1 and folded.design["missing"] == []
    assert f"原文链接：{src_link}" in h.issue_data(iss)["body"]

    # Template override priority: repo (.xxn-loop/templates/design.md) > personal (<loop_home>/templates/design.md) > default
    repo_dir = h.dir / "biz_repo"
    repo_tpl_dir = repo_dir / ".xxn-loop" / "templates"
    personal_tpl_dir = fresh_home / "templates"

    # Default (zero config)
    p_def = _run_offline_cli(
        ["template", "design", "--repo-dir", str(repo_dir), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert p_def.returncode == 0, p_def.stderr
    assert json.loads(p_def.stdout)["source"] == "默认"

    # Personal overrides default
    personal_tpl_dir.mkdir(parents=True, exist_ok=True)
    personal_design = FULL_DESIGN_MD + "\n<!-- PERSONAL_TPL_MARKER -->\n"
    (personal_tpl_dir / "design.md").write_text(personal_design, encoding="utf-8")
    p_per = _run_offline_cli(
        ["template", "design", "--repo-dir", str(repo_dir), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert p_per.returncode == 0, p_per.stderr
    per_data = json.loads(p_per.stdout)
    assert per_data["source"] == "个人" and "PERSONAL_TPL_MARKER" in per_data["content"]

    # Repo overrides personal (Decision #29)
    repo_tpl_dir.mkdir(parents=True, exist_ok=True)
    repo_design = FULL_DESIGN_MD + "\n<!-- REPO_TPL_MARKER -->\n"
    (repo_tpl_dir / "design.md").write_text(repo_design, encoding="utf-8")
    p_rep = _run_offline_cli(
        ["template", "design", "--repo-dir", str(repo_dir), "--json"],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert p_rep.returncode == 0, p_rep.stderr
    rep_data = json.loads(p_rep.stdout)
    assert rep_data["source"] == "仓库" and "REPO_TPL_MARKER" in rep_data["content"]

    # Invalid override removing required section -> rejected!
    (repo_tpl_dir / "design.md").write_text(FULL_DESIGN_MD.replace("## 测试期望", "## 其他说明"), encoding="utf-8")
    p_bad_sec = _run_offline_cli(
        ["template", "design", "--repo-dir", str(repo_dir)],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert p_bad_sec.returncode == 1 and "测试期望" in p_bad_sec.stderr

    # Invalid override containing forbidden host call table -> rejected!
    (repo_tpl_dir / "design.md").write_text(
        FULL_DESIGN_MD + "\n## 宿主调用对照表\n| H1 | t3_thread_launch | spawn_agent |\n",
        encoding="utf-8",
    )
    p_bad_host = _run_offline_cli(
        ["template", "design", "--repo-dir", str(repo_dir)],
        cwd=h.dir,
        loop_home=fresh_home,
        cli_worker=h.cli_worker,
    )
    assert p_bad_host.returncode == 1, p_bad_host.stdout + p_bad_host.stderr

    # Oversized design split keeps 6 required sections + detail link in issue body
    huge_doc = FULL_DESIGN_MD + "\n## 风险与待定问题\n" + ("长文附录内容记录。" * 200) + "\n"
    split = split_oversized_design_doc(
        huge_doc,
        max_chars=len(FULL_DESIGN_MD) + 200,
        detail_link="docs/design-detail.md",
    )
    assert split.was_split is True
    assert len(split.issue_body) <= len(FULL_DESIGN_MD) + 200
    assert "docs/design-detail.md" in split.issue_body
    assert "风险与待定问题" in split.moved_sections
    assert "长文附录内容记录。" in split.companion_doc
    assert split.validation.ok is True


def scenario_req6_s4_split_hash_reconfirm_and_unmerged_invalidation(h: Harness) -> None:
    """REQ6-S4: 5.8 分摘要精准重审 + 未合入改设计作废全链路（3.1已合入保留、3.2已交回执未合入作废重开沿用-r1与原PR、代码块假标题不误扰te_hash）"""
    iss = h.new_issue("REQ6-S4-分摘要重审与未合入作废")
    d1 = h.record_design(iss, FULL_DESIGN_MD)
    assert d1["missing"] == []

    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "交付一"), ("3.2", "交付二")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # Complete stage 2 & approve initial 需求设计 + 测试期望
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    for a in h.next(iss)["actions"]:
        ak = h.execute_action(a)["ask_key"]
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)

    # 3.1#1 completes and MERGES into baseline
    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1"
    h.ensure_pr(iss, "3.1#1", pr="PR #11", head="1111aaaa" * 5)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    ak_m31 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_m31], cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss)["actions"][0])["merged"] is True

    # 3.2#1 completes (delivers receipt!) and holds open PR #20, NOT merged yet!
    b32_1 = h.execute_action(h.next(iss)["actions"][0])
    assert b32_1["key"] == "brief:3.2#1"
    h.ensure_pr(iss, "3.2#1", pr="PR #20", head="2020cccc3030dddd")
    h.submit_receipt(
        b32_1["fq_key"],
        _receipt_done_md(reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}]),
        workdir=b32_1["workdir"],
    )

    # 1) Change ONLY 测试期望 -> te_hash changes, design_hash UNCHANGED!
    te_only_v2 = FULL_DESIGN_MD.replace(
        "| TE-2 | 字段脱敏 | 导出含员工手机号 | 手机号中间四位为 * | 单测 | AC-2 |",
        "| TE-2 | 字段脱敏 | 导出含员工手机号 | 手机号中间四位为 * | 单测 | AC-2 |\n"
        "| TE-3 | 空数据边界 | 选择无数据门店导出 | 导出仅含表头且不报错 | 单测 | AC-1 |",
    )
    d2 = h.record_design(iss, te_only_v2)
    assert d2["design_hash"] == d1["design_hash"], (d1, d2)
    assert d2["te_hash"] != d1["te_hash"], (d1, d2)

    # Single-switch Stage 2: TE-only change asks 需求设计:design:v2, blocks merge & blocks close(完成)!
    out_v2 = h.next(iss)
    assert len(out_v2["actions"]) == 1 and out_v2["actions"][0]["ask_key"] == f"{iss}:ask:需求设计:design:v2", out_v2
    h.cli("close", "--issue", iss, "--result", "完成", "--reason", "未重审偷关", cwd_role=ROLE_PARTNER, expect_ok=False)

    # Approve ask:需求设计:design:v2
    ak_te2 = h.execute_action(out_v2["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_te2], cwd_role=ROLE_PARTNER)

    # 3.1#1 (merged) stays DONE; 3.2#1 (unmerged despite receipt) is voided -> opens 3.2#2 reusing -r1 & PR #20!
    open_32_2 = h.next(iss)["actions"][0]
    assert open_32_2["type"] == "开会话" and open_32_2["unit"] == "3.2" and open_32_2["attempt"] == 2, open_32_2
    b32_2 = h.execute_action(open_32_2)
    assert b32_2["branch"] == "loopwork/xiet0104+demo-1-3.2-r1", b32_2
    assert b32_2.get("carried_over_pr") == "PR #20", b32_2
    brief_32_2 = b32_2["brief"]
    assert d2["design_hash"] in brief_32_2 and d2["te_hash"] in brief_32_2, brief_32_2
    assert "PR #20" in brief_32_2 and "沿用原分支与原 PR 接着改" in brief_32_2, brief_32_2
    assert "design:v2" in brief_32_2 and "confirm:ask:需求设计:design:v2" in brief_32_2, brief_32_2

    # 2) Change ONLY main design body INCLUDING a fenced code block containing fake `## 测试期望` ->
    #    design_hash MUST change while te_hash MUST stay IDENTICAL to v2!
    fenced_body_v3 = (
        te_only_v2
        + "\n## 风险与待定问题\n以下示例说明导出模板片段：\n```markdown\n## 测试期望\n假标题在代码块里不得影响 te_hash\n```\n"
    )
    _, d3_hash, t3_hash = compute_design_hashes(fenced_body_v3)
    assert d3_hash != d2["design_hash"] and t3_hash == d2["te_hash"], (d2, d3_hash, t3_hash)

    d3 = h.record_design(iss, fenced_body_v3)
    assert d3["design_hash"] != d2["design_hash"] and d3["te_hash"] == d2["te_hash"], (d2, d3)

    # Stop running 3.2#2 first (I4), then ONLY ask 需求设计:design:v3 (NOT 测试期望)!
    stop_32_2 = h.next(iss)["actions"][0]
    assert stop_32_2["type"] == "结束会话" and stop_32_2["key"] == f"stop:{iss}:3.2#2", stop_32_2
    assert h.execute_action(stop_32_2)["stopped"] is True

    out_v3 = h.next(iss)
    assert len(out_v3["actions"]) == 1 and out_v3["actions"][0]["ask_key"] == f"{iss}:ask:需求设计:design:v3", out_v3
    ak_d3 = h.execute_action(out_v3["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_d3], cwd_role=ROLE_PARTNER)

    # Reopen 3.2#3 (still -r1 + PR #20), deliver, approve merge, merge, and close cleanly!
    open_32_3 = h.next(iss)["actions"][0]
    assert open_32_3["type"] == "开会话" and open_32_3["unit"] == "3.2" and open_32_3["attempt"] == 3, open_32_3
    b32_3 = h.execute_action(open_32_3)
    assert b32_3["branch"] == "loopwork/xiet0104+demo-1-3.2-r1", b32_3
    assert b32_3.get("carried_over_pr") == "PR #20", b32_3
    h.set_pr_state(iss, "3.2#3", pr="PR #20", head="3030eeee4040ffff")
    h.submit_receipt(b32_3["fq_key"], _receipt_done_md(), workdir=b32_3["workdir"])
    ak_m32 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_m32], cwd_role=ROLE_PARTNER)
    assert h.execute_action(h.next(iss)["actions"][0])["merged"] is True

    out_close = h.next(iss)
    assert out_close["actions"][0]["type"] == "记收尾" and out_close["actions"][0]["result"] == "完成", out_close


def scenario_req6_s5_r1_review_regressions_live_cli(h: Harness) -> None:
    """REQ6-S5: PR #30 R1 审查回归（跨仓写入入口自动校验漏仓、design/receipt --max-chars 超长分拆落盘、升级后原样重记不误触发重审/作废、待确认答复后重开简报保留原问题与正文摘要）"""
    # 1) Blocker 3: Live `loop design` and `loop receipt --design-file` automatically detect missing cross-repo from intake.repos
    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg["repos"] = ["org/backend", "org/frontend"]
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    only_backend_design = FULL_DESIGN_MD.replace("xiet0104/demo", "org/backend")
    full_cross_design = only_backend_design.replace(
        "- 主仓：org/backend",
        "- 主仓：org/backend\n- 参与仓：org/frontend",
    )
    f_cross = h.write_md("cross_intake", f'---\nrepos: ["org/backend", "org/frontend"]\n---\n{only_backend_design}')
    iss_c = json.loads(
        h.cli("new", "--repo", "org/backend", "--title", "REQ6-S5-跨仓漏列校验", "--file", str(f_cross), cwd_role=ROLE_PARTNER).stdout
    )["issue"]
    d_miss = h.record_design(iss_c, only_backend_design)
    assert "涉及仓库" in d_miss["missing"], d_miss
    assert d_miss["validation"]["missing_repos"] == ["org/frontend"], d_miss

    # Stage 2 receipt --design-file also detects missing cross-repo, then succeeds cleanly when fixed AND supports --max-chars split!
    h.record(
        "plan",
        iss_c,
        _plan_md(1, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动", "进入阶段交付": "自动"}, confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_c, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2_c = h.execute_action(h.next(iss_c)["actions"][0])
    bad_df = h.write_md("stage2_missing_repo", only_backend_design)
    h.submit_receipt(b2_c["fq_key"], _receipt_done_md(), workdir=b2_c["workdir"]["org/backend"], design_file=bad_df)
    assert "涉及仓库" in fold_issue(h.issue_data(iss_c), OWNER).design["missing"]

    # 2) Blocker 4: `loop design --max-chars` and `loop receipt --design-file --max-chars` split oversized docs & write companion file
    huge_cross = full_cross_design + "\n## 风险与待定问题\n" + ("超长伴随文档段落。" * 150) + "\n"
    f_huge = h.write_md("huge_cross_design", huge_cross)
    comp_design = h.dir / "design_companion.md"
    # Missing --detail-link rejected cleanly without mutating issue body
    h.cli("design", "--issue", iss_c, "--file", str(f_huge), "--max-chars", "800", cwd_role=ROLE_PARTNER, expect_ok=False)
    p_ds = h.cli(
        "design", "--issue", iss_c, "--file", str(f_huge),
        "--max-chars", str(len(full_cross_design) + 200),
        "--detail-link", "docs/cross-detail.md",
        "--companion-out", str(comp_design),
        cwd_role=ROLE_PARTNER,
    )
    d_split = json.loads(p_ds.stdout)
    assert d_split["missing"] == [] and d_split["oversized_split"]["was_split"] is True, d_split
    assert "docs/cross-detail.md" in h.issue_data(iss_c)["body"]
    assert comp_design.is_file() and "超长伴随文档段落。" in comp_design.read_text(encoding="utf-8")

    # Also test `loop receipt --design-file --max-chars --detail-link --companion-out`
    iss_rc = h.new_issue("REQ6-S5-回执超长分拆", repo="org/backend")
    h.record(
        "plan",
        iss_rc,
        _plan_md(1, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动", "进入阶段交付": "自动"}, confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_rc, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2_rc = h.execute_action(h.next(iss_rc)["actions"][0])
    huge_single = only_backend_design + "\n## 风险与待定问题\n" + ("回执迁出附录。" * 150) + "\n"
    f_rc_design = h.write_md("rc_huge_design", huge_single)
    f_rc_md = h.write_md("rc_done", _receipt_done_md())
    comp_rc = h.dir / "rc_companion.md"
    p_rc = h.cli(
        "receipt", "--brief", b2_rc["fq_key"], "--file", str(f_rc_md),
        "--design-file", str(f_rc_design),
        "--max-chars", str(len(only_backend_design) + 200),
        "--detail-link", "docs/rc-detail.md",
        "--companion-out", str(comp_rc),
        cwd_role=b2_rc["workdir"],
    )
    rc_out = json.loads(p_rc.stdout)
    assert rc_out["oversized_split"]["was_split"] is True, rc_out
    assert "docs/rc-detail.md" in h.issue_data(iss_rc)["body"]
    assert comp_rc.is_file() and "回执迁出附录。" in comp_rc.read_text(encoding="utf-8")
    h.stop_delivered(b2_rc["fq_key"])

    # 3) Blocker 5: Upgrade-safe identical re-record preserves legacy split hashes and NEVER triggers spurious re-review or invalidation
    fenced_doc = (
        only_backend_design
        + "\n## 风险与待定问题\n```markdown\n## 测试期望\n代码块里的假标题\n```\n"
    )
    iss_up = h.new_issue("REQ6-S5-升级原样重记免误审", design_body=fenced_doc, repo="org/backend")
    d_up1 = h.record_design(iss_up, fenced_doc)
    # Simulate a legacy pre-upgrade design:v1 record whose design_hash/te_hash differed from fenced-aware hash while raw hash matches
    h.forge.reload()
    raw_iss = h.forge.get_issue(iss_up)
    for c in raw_iss["comments"]:
        if '"kind":"design"' in c["body"] and '"version":1' in c["body"]:
            c["body"] = c["body"].replace(d_up1["design_hash"], "aaaa1111bbbb").replace(d_up1["te_hash"], "cccc2222dddd")
    h.forge.save()

    h.record(
        "plan",
        iss_up,
        _plan_md(1, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动", "进入阶段交付": "自动"}, confirm={"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "开"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_up, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2_up = h.execute_action(h.next(iss_up)["actions"][0])
    h.submit_receipt(b2_up["fq_key"], _receipt_done_md(), workdir=b2_up["workdir"])
    for a in h.next(iss_up)["actions"]:
        ak = h.execute_action(a)["ask_key"]
        h.record("confirm", iss_up, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)

    b31_up = h.drain_auto_open(iss_up)
    h.ensure_pr(iss_up, "3.1#1", pr="PR #88", head="8888aaaa9999bbbb")
    h.submit_receipt(b31_up["fq_key"], _receipt_done_md(), workdir=b31_up["workdir"])

    # Re-record byte-identical design after upgrade -> MUST preserve legacy hashes, NOT ask re-review, NOT void 3.1#1!
    d_up2 = h.record_design(iss_up, fenced_doc)
    assert d_up2["hash"] == d_up1["hash"]
    assert d_up2["design_hash"] == "aaaa1111bbbb" and d_up2["te_hash"] == "cccc2222dddd", d_up2
    next_up = h.next(iss_up)
    assert next_up["actions"][0]["type"] == "记待您确认并敲搭档" and next_up["actions"][0]["topic"] == "合并进基线", next_up

    # 4) Blocker 8: Reopened brief after user confirms a `待确认` receipt preserves original question, options, after_confirm, and body summary
    iss_q = h.new_issue("REQ6-S5-答复重开保原问题", repo="org/backend")
    h.record_design(iss_q, only_backend_design)
    h.record(
        "plan",
        iss_q,
        _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_q, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31_q1 = h.drain_auto_open(iss_q)
    ask_rcpt_md = (
        "---\n"
        "status: 待确认\n"
        'question: "导出文件编码选 UTF-8 还是 GBK？"\n'
        "options:\n"
        '  - "UTF-8 带 BOM"\n'
        '  - "GBK 兼容旧 Excel"\n'
        "after_confirm: 继续\n"
        "checks:\n"
        '  - {id: C1, ok: false, evidence: "待确认编码方案"}\n'
        "---\n"
        "门店老旧收银机 Excel 2013 打开无 BOM UTF-8 会乱码，需确认最终导出编码。\n"
    )
    h.submit_receipt(b31_q1["fq_key"], ask_rcpt_md, workdir=b31_q1["workdir"])
    ak_q = h.execute_action(h.next(iss_q)["actions"][0])["ask_key"]
    h.record("confirm", iss_q, _confirm_md(choice="UTF-8 带 BOM", answer="统一用 UTF-8 带 BOM"), refs=[ak_q], cwd_role=ROLE_PARTNER)
    b31_q2 = h.execute_action(h.next(iss_q)["actions"][0])
    assert b31_q2["key"] == "brief:3.1#2", b31_q2
    brief_q2 = b31_q2["brief"]
    assert "导出文件编码选 UTF-8 还是 GBK？" in brief_q2, brief_q2
    assert "UTF-8 带 BOM" in brief_q2 and "GBK 兼容旧 Excel" in brief_q2, brief_q2
    assert "after_confirm=继续" in brief_q2, brief_q2
    assert "正文摘要=" in brief_q2 and "Excel 2013" in brief_q2, brief_q2


def scenario_req6_s6_r2_review_regressions_live_cli(h: Harness) -> None:
    """REQ6-S6: PR #30 R2 审查回归（companion-out 目录写入前原子拦截零远端污染/零 intent 残留、仅改伴随文档触发 design 重审+未合入交付失效且 patrol 零误报、design-convert/design-split 拒绝缩写参数）"""
    # 1) Blocker 3: `loop design` and `loop receipt` with --companion-out pointing to an existing dir fail cleanly BEFORE any remote write or intent save
    iss_b3 = h.new_issue("REQ6-S6-伴随文档目录失败零污染")
    h.record_design(iss_b3, FULL_DESIGN_MD)
    bad_comp_dir = h.dir / "existing_companion_dir"
    bad_comp_dir.mkdir()
    huge_v1 = FULL_DESIGN_MD + "\n## 风险与待定问题\n" + ("超长伴随文档首版内容。" * 150) + "\n"
    f_huge_v1 = h.write_md("s6_huge_v1", huge_v1)
    max_limit = str(len(FULL_DESIGN_MD) + 260)

    before_design_iss = h.issue_data(iss_b3)
    before_body = before_design_iss["body"]
    before_comment_count = len(before_design_iss["comments"])
    p_bad_des = h.cli(
        "design", "--issue", iss_b3, "--file", str(f_huge_v1),
        "--max-chars", max_limit,
        "--detail-link", "docs/s6-detail.md",
        "--companion-out", str(bad_comp_dir),
        cwd_role=ROLE_PARTNER,
        expect_ok=False,
    )
    assert p_bad_des.returncode == 1, p_bad_des.stderr
    assert "Traceback" not in p_bad_des.stderr and "已有目录" in p_bad_des.stderr, p_bad_des.stderr
    after_bad_des_iss = h.issue_data(iss_b3)
    assert after_bad_des_iss["body"] == before_body, "Failed --companion-out must NOT mutate issue body"
    assert len(after_bad_des_iss["comments"]) == before_comment_count, "Failed --companion-out must NOT post design comment"

    # Also test `loop receipt --design-file --max-chars --detail-link --companion-out <existing_dir>` -> rc=1, zero remote change, zero intent residue
    h.record(
        "plan",
        iss_b3,
        _plan_md(
            1,
            [("2", "需求规划"), ("3.1", "交付")],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动"},
            confirm={"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_b3, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss_b3)["actions"][0])
    f_rc_done = h.write_md("s6_rc_done", _receipt_done_md())

    before_rc_iss = h.issue_data(iss_b3)
    before_rc_body = before_rc_iss["body"]
    before_rc_comments = len(before_rc_iss["comments"])
    intents_dir = h.loop_home / "receipt-intents"
    p_bad_rc = h.cli(
        "receipt", "--brief", b2["fq_key"], "--file", str(f_rc_done),
        "--design-file", str(f_huge_v1),
        "--max-chars", max_limit,
        "--detail-link", "docs/s6-detail.md",
        "--companion-out", str(bad_comp_dir),
        cwd_role=b2["workdir"],
        expect_ok=False,
    )
    assert p_bad_rc.returncode == 1, p_bad_rc.stderr
    assert "Traceback" not in p_bad_rc.stderr and "已有目录" in p_bad_rc.stderr, p_bad_rc.stderr
    after_bad_rc_iss = h.issue_data(iss_b3)
    assert after_bad_rc_iss["body"] == before_rc_body, "Failed receipt --companion-out must NOT mutate issue body"
    assert len(after_bad_rc_iss["comments"]) == before_rc_comments, "Failed receipt --companion-out must NOT post comments"
    leftover_intents = list(intents_dir.glob("*.json")) if intents_dir.is_dir() else []
    assert leftover_intents == [], f"Failed receipt --companion-out must leave zero intents, got {leftover_intents}"

    # Fixing --companion-out to a valid file path succeeds cleanly!
    good_comp = h.dir / "s6_companion_v1.md"
    p_ok_rc = h.cli(
        "receipt", "--brief", b2["fq_key"], "--file", str(f_rc_done),
        "--design-file", str(f_huge_v1),
        "--max-chars", max_limit,
        "--detail-link", "docs/s6-detail.md",
        "--companion-out", str(good_comp),
        cwd_role=b2["workdir"],
    )
    rc_ok_data = json.loads(p_ok_rc.stdout)
    assert rc_ok_data["oversized_split"]["was_split"] is True
    comp_sha_v1 = rc_ok_data["oversized_split"]["companion_sha256"]
    assert comp_sha_v1 and f"companion_sha256={comp_sha_v1}" in h.issue_data(iss_b3)["body"]
    assert good_comp.is_file() and "超长伴随文档首版内容。" in good_comp.read_text(encoding="utf-8")
    h.stop_delivered(b2["fq_key"])

    # Approve 需求设计 and 测试期望, then deliver 3.1#1 (unmerged PR)
    for act in h.next(iss_b3)["actions"]:
        ak = h.execute_action(act)["ask_key"]
        h.record("confirm", iss_b3, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss_b3)
    h.ensure_pr(iss_b3, "3.1#1", pr="PR #66", head="6666aaaa7777bbbb")
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])

    folded_v1 = fold_issue(h.issue_data(iss_b3), OWNER)
    assert folded_v1.design is not None
    d_hash_v1 = folded_v1.design["design_hash"]
    te_hash_v1 = folded_v1.design["te_hash"]

    # 2) Blocker 4: Modify ONLY moved companion section (same detail_link & identical 6 required sections) ->
    #    design_hash changes, te_hash unchanged, loop patrol passes cleanly, triggers 需求设计 re-review & invalidates unmerged 3.1#1!
    huge_v2 = FULL_DESIGN_MD + "\n## 风险与待定问题\n" + ("超长伴随文档修订二版内容！" * 150) + "\n"
    f_huge_v2 = h.write_md("s6_huge_v2", huge_v2)
    good_comp_v2 = h.dir / "s6_companion_v2.md"
    p_des_v2 = h.cli(
        "design", "--issue", iss_b3, "--file", str(f_huge_v2),
        "--max-chars", max_limit,
        "--detail-link", "docs/s6-detail.md",
        "--companion-out", str(good_comp_v2),
        cwd_role=ROLE_PARTNER,
    )
    des_v2 = json.loads(p_des_v2.stdout)
    assert des_v2["design_hash"] != d_hash_v1, des_v2
    assert des_v2["te_hash"] == te_hash_v1, des_v2
    assert des_v2["oversized_split"]["companion_sha256"] != comp_sha_v1, des_v2
    assert good_comp_v2.is_file() and "超长伴随文档修订二版内容！" in good_comp_v2.read_text(encoding="utf-8")

    # `loop patrol` must pass cleanly without any body-tampering alarm (full_hash matches actual issue["body"])
    p_patrol = h.cli("patrol", "--issue", iss_b3, cwd_role=ROLE_PATROL)
    assert "正文被" not in p_patrol.stdout and "异常" not in p_patrol.stdout, p_patrol.stdout

    # `loop next` must ask for 需求设计 re-review ONLY (not 测试期望!)
    next_after_comp = h.next(iss_b3)
    ask_topics = [a.get("topic") for a in next_after_comp["actions"] if a.get("type") == "记待您确认并敲搭档"]
    assert ask_topics == ["需求设计"], f"Expected only 需求设计 re-review, got {next_after_comp}"
    ak_re = h.execute_action(next_after_comp["actions"][0])["ask_key"]
    assert ak_re.startswith("ask:需求设计:design:v"), ak_re
    h.record("confirm", iss_b3, _confirm_md(decision="同意"), refs=[ak_re], cwd_role=ROLE_PARTNER)

    # After approving the companion-doc design revision, unmerged 3.1#1 MUST be invalidated and reopened as 3.1#2!
    next_reopen = h.next(iss_b3)
    assert next_reopen["actions"][0]["type"] == "开会话" and next_reopen["actions"][0]["unit"] == "3.1" and next_reopen["actions"][0]["attempt"] == 2, next_reopen

    # 3) Note 1: `design-convert` and `design-split` reject abbreviated flags (allow_abbrev=False)
    abbr_out = h.dir / "abbr_blocked.md"
    p_ab1 = h.cli(
        "design-convert", "--file", str(f_huge_v2), "--source-link", "https://wiki.test/s6", "--ou", str(abbr_out),
        cwd_role=ROLE_PARTNER, expect_ok=False,
    )
    assert p_ab1.returncode != 0 and not abbr_out.exists(), p_ab1.stderr
    p_ab2 = h.cli(
        "design-split", "--file", str(f_huge_v2), "--max-chars", max_limit, "--detail-link", "docs/s6-detail.md", "--out-b", str(abbr_out),
        cwd_role=ROLE_PARTNER, expect_ok=False,
    )
    assert p_ab2.returncode != 0 and not abbr_out.exists(), p_ab2.stderr


REQ6_SCENARIOS = [
    ("REQ6-S1", "5.3 全类型简报渲染与校验（跨仓/阶段4 TE/修复冻结/hints/压缩重读/让位）、回执裁决模板与门铃守卫", scenario_req6_s1_message_templates_and_briefs),
    ("REQ6-S2", "5.8 六项必填、AC↔TE 失配、重复编号/缺列/漏仓、缺项询问（自己补/让 Loop 补）与 D3 阻断放行", scenario_req6_s2_design_validation_mismatch_and_missing_prompt),
    ("REQ6-S3", "5.8 现成文档转换、阶段2回执原子落账、模板优先级覆盖（仓库>个人>默认）与非法覆盖拒收、超长分拆", scenario_req6_s3_convert_template_override_and_oversized_split),
    ("REQ6-S4", "5.8 分摘要精准重审 + 未合入改设计作废全链路（已合入保留、未合入作废沿用-r1与原PR、代码块假标题免疫）", scenario_req6_s4_split_hash_reconfirm_and_unmerged_invalidation),
    ("REQ6-S5", "PR #30 R1 审查回归：跨仓漏列写入入口校验、design/receipt 超长分拆、升级原样重记免误审、重开简报保原问题", scenario_req6_s5_r1_review_regressions_live_cli),
    ("REQ6-S6", "PR #30 R2 审查回归：companion-out 目录写入零远端污染/零 intent、仅改伴随文档触发重审与作废且 patrol 通过、禁缩写参数", scenario_req6_s6_r2_review_regressions_live_cli),
]
