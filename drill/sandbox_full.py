"""Orchestrate the full_5_12 local drill sandbox (R1-R4, E1-E7, follow, help, retro)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from xxn_lite_loop.guard import hook_script_paths

from drill.playbook.loader import bind_playbook
from drill.sandbox_flows import (
    build_design_doc,
    build_plan_fields,
    complete_close_and_retro,
    drain_asks_and_auto_confirms,
    find_action,
    run_e3_tamper_and_recover,
)
from drill.sandbox_full_probes import (
    FULL_GROUPS,
    FULL_ISSUE_NUMBERS,
    FULL_REPO,
    NON_DRILL_CHATS,
    build_r1_fix_p1_files,
    build_r1_part2_buggy_files,
    build_retro_artifacts,
    run_e5_follow_on_r1,
    run_r1_p1_repro_probe,
    run_worktree_unittest,
)
from drill.sandbox_harness import SandboxHarness, write_json, write_jsonl
from drill.sandbox_io import build_public_leak_audit


def _run_r1_delivery(h: SandboxHarness, *, r1_title: str, e5_map: dict[str, str], b1_r1: dict[str, Any]) -> None:
    ref = h.refs_by_role["R1"]
    # Complete R1 1#1 -> help probe (waiting_user) -> confirm 承接
    h.submit_receipt(
        "R1", b1_r1, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "范围明确"}]}, "需求承接完成"
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b1_r1["fq_key"])
    _, nxt = h.run_next("R1")
    ask_intake = find_action(nxt, issue_ref=ref, action_type="记待您确认并敲搭档")
    h.record_ask(ask_intake["key"])
    h.run_help_probe("R1")  # topic == waiting_user
    h.record_sim_confirm("R1", ask_intake["local_ask_key"])

    # E3 tamper & recover between Stage 1 and Stage 2
    run_e3_tamper_and_recover(h, "R1")

    # Stage 2 planning + design
    h.submit_design("R1", build_design_doc(FULL_REPO, r1_title, include_te=True))
    _, nxt = h.run_next("R1")
    b2 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt(
        "R1", b2, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "设计齐备"}]}, "需求规划完成"
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b2["fq_key"])
    drain_asks_and_auto_confirms(h, "R1", stop_before_types={"开会话"})

    # E1: 3.1#1 crash -> patrol -> stop -> 3.1#2 same branch -> crash -> patrol -> stop -> ruling -> 返工 -> 3.1#3 merge
    _, nxt = h.run_next("R1")
    b31_1 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.exit_host_session(b31_1["fq_key"], reason="crashed", turns=2)
    h.run_patrol("R1")
    _, nxt = h.run_next("R1")
    h.stop_session(
        "R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_1["fq_key"], already_exited=True
    )

    _, nxt = h.run_next("R1")
    b31_2 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.exit_host_session(b31_2["fq_key"], reason="crashed", turns=2)
    h.run_patrol("R1")
    _, nxt = h.run_next("R1")
    h.stop_session(
        "R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_2["fq_key"], already_exited=True
    )

    _, nxt = h.run_next("R1")
    b_rul = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_ruling(
        "R1",
        b_rul,
        {"outcome": "返工", "instructions": "继续在同分支返工完成 3.1 首片交付"},
        "连续两次崩溃，裁决继续返工完成首片交付",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b_rul["fq_key"])

    _, nxt = h.run_next("R1")
    b31_3 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.open_pr_for_unit(
        "R1",
        "3.1#3",
        pr_id=f"{FULL_REPO}#51",
        branch=str(b31_3["branch"]),
        rel_path="app/r1_part1.txt",
        content="R1 part 1 inventory export precision\n",
        commit_msg="feat: r1 part1 export precision",
    )
    h.submit_receipt(
        "R1",
        b31_3,
        {
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "unittest pass"}],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
        },
        "首片交付完成",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_3["fq_key"])
    nxt = drain_asks_and_auto_confirms(h, "R1", stop_before_types={"合进基线"})
    h.merge_unit_pr("R1", find_action(nxt, issue_ref=ref, action_type="合进基线")["key"], ua_key="3.1#3", branch=str(b31_3["branch"]))

    # Dynamic preferences.yaml change #1: 合并进基线=开 -> plan:v2 -> 3.2#1 confirmed by 模拟用户
    h.write_preferences_yaml(
        "confirm:\n  合并进基线: 开\n",
        event="R1",
        contents={"confirm": {"合并进基线": "开"}},
    )
    h.record_plan(
        "R1",
        build_plan_fields(
            version=2,
            tier="定型",
            stage_ids=("1", "2", "3.1", "3.2", "4", "5"),
            follow_group="group-R1",
            merge_gate="开",
        ),
        "动态启用合并进基线确认门槛",
    )

    _, nxt = h.run_next("R1")
    b32_1 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    r1_base = h.baseline_branch("R1")
    pr32 = h.open_pr_for_unit(
        "R1",
        "3.2#1",
        pr_id=f"{FULL_REPO}#52",
        branch=str(b32_1["branch"]),
        files=build_r1_part2_buggy_files(h, r1_base),
        commit_msg="feat: add export_store_report summary API",
    )
    n_32 = run_worktree_unittest(h, str(pr32["head"]), label="r1-32")
    h.submit_receipt(
        "R1",
        b32_1,
        {
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": f"unittest {n_32} 项通过"}],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
        },
        "次片交付完成",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b32_1["fq_key"])
    nxt = drain_asks_and_auto_confirms(h, "R1", stop_before_types={"合进基线"})
    h.merge_unit_pr("R1", find_action(nxt, issue_ref=ref, action_type="合进基线")["key"], ua_key="3.2#1", branch=str(b32_1["branch"]))

    # Stage 4#1: real P1 reproduction against R1 baseline (MUST fail with explicit P1_REPRO_MISSING_SUMMARY) -> 3.修-B1#1 real fix -> 4#2 real re-verify
    _, nxt = h.run_next("R1")
    b4_1 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    repro_rc, repro_out = run_r1_p1_repro_probe(h, r1_base, label="r1-4-1")
    repro_excerpt = next(
        (ln.strip() for ln in reversed(repro_out.splitlines()) if "P1_REPRO_MISSING_SUMMARY" in ln),
        "",
    )
    if repro_rc == 0 or not repro_excerpt:
        raise RuntimeError(
            f"R1 Stage 4#1 expected explicit P1_REPRO_MISSING_SUMMARY failure, got rc={repro_rc}:\n{repro_out}"
        )
    h.submit_receipt(
        "R1",
        b4_1,
        {
            "status": "完成",
            "result": "有问题",
            "checks": [{"id": "C1", "ok": True, "evidence": f"真实复现 P1 失败（rc={repro_rc}）"}],
            "problems": [
                {
                    "pid": "P1",
                    "triage": "修",
                    "state": "待修",
                    "baseline": r1_base,
                    "repro": f"在 {r1_base} 实测复现失败 (rc={repro_rc}): {repro_excerpt}",
                }
            ],
        },
        "环境验证真实复现缺陷 P1",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b4_1["fq_key"])

    _, nxt = h.run_next("R1")
    bfix = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    pr_fix = h.open_pr_for_unit(
        "R1",
        "3.修-B1#1",
        pr_id=f"{FULL_REPO}#53",
        branch=str(bfix["branch"]),
        files=build_r1_fix_p1_files(h, r1_base),
        commit_msg="fix: always include summary in export_store_report and add regression test",
    )
    n_fix = run_worktree_unittest(h, str(pr_fix["head"]), label="r1-fix-b1")
    h.submit_receipt(
        "R1",
        bfix,
        {
            "status": "完成",
            "fixes": {"P1": "修好"},
            "checks": [
                {"id": "C1", "ok": True, "evidence": f"修复分支 HEAD {str(pr_fix['head'])[:12]} 单测 {n_fix} 项全过"},
                {"id": "C2", "ok": True, "evidence": "新增空 store_code 汇总回归单测通过"},
            ],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
        },
        "修复批次 B1 完成并通过回归单测",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], bfix["fq_key"])
    nxt = drain_asks_and_auto_confirms(h, "R1", stop_before_types={"合进基线"})
    h.merge_unit_pr("R1", find_action(nxt, issue_ref=ref, action_type="合进基线")["key"], ua_key="3.修-B1#1", branch=str(bfix["branch"]))

    _, nxt = h.run_next("R1")
    b4_2 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    reverify_rc, reverify_out = run_r1_p1_repro_probe(h, r1_base, label="r1-4-2")
    if reverify_rc != 0:
        raise RuntimeError(f"R1 Stage 4#2 P1 re-verification failed (rc={reverify_rc}):\n{reverify_out}")
    n_reverify = run_worktree_unittest(h, r1_base, label="r1-4-2-ut")
    h.submit_receipt(
        "R1",
        b4_2,
        {
            "status": "完成",
            "result": "通过",
            "checks": [{"id": "C1", "ok": True, "evidence": f"基线复测通过：P1 复现脚本 rc=0，全套 unittest {n_reverify} 项全过"}],
        },
        "环境验证复测通过",
    )
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b4_2["fq_key"])

    # E5 group follow on R1
    run_e5_follow_on_r1(h, r1_title=r1_title, e5_map=e5_map)

    # Stage 5 -> close -> Stage 6 -> loop:已结束
    _, nxt = h.run_next("R1")
    b5 = h.open_brief("R1", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt("R1", b5, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "上线准备就绪"}]}, "上线准备完成")
    _, nxt = h.run_next("R1")
    h.stop_session("R1", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b5["fq_key"])
    drain_asks_and_auto_confirms(h, "R1")
    complete_close_and_retro(h, "R1", result="完成", reason="R1 全流程交付完成")


def _run_r2_delivery(h: SandboxHarness, *, r2_title: str, b1_r2: dict[str, Any]) -> None:
    ref = h.refs_by_role["R2"]
    num = ref.rsplit("#", 1)[1]
    h.submit_design("R2", build_design_doc(FULL_REPO, r2_title, include_te=True))

    # E2: submit 1#1 receipt, wait +16m without nudging scheduler -> patrol emits bell_reminder(to=调度)
    h.submit_receipt(
        "R2", b1_r2, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "直行承接就绪"}]}, "直行需求承接完成"
    )
    h.clock.advance(minutes=16)
    _, pat_e2 = h.run_patrol("R2")
    if not any(r.get("type") == "bell_reminder" and r.get("to") == "调度" for r in (pat_e2.get("reminders") or [])):
        raise RuntimeError(f"E2 patrol did not emit bell_reminder(to=调度): {pat_e2}")

    _, nxt = h.run_next("R2")
    h.stop_session("R2", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b1_r2["fq_key"])
    drain_asks_and_auto_confirms(h, "R2", stop_before_types={"开会话"})

    # E6: dynamic preferences context_pct=30 -> patrol handover -> same-branch restart 3.1#2
    h.write_preferences_yaml(
        "confirm:\n  合并进基线: 开\npatrol:\n  context_pct: 30\n",
        event="E6",
        contents={"confirm": {"合并进基线": "开"}, "patrol": {"context_pct": 30}},
    )
    _, nxt = h.run_next("R2")
    b31_1 = h.open_brief("R2", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.run_help_probe("R2")  # topic == running
    h.update_host_session(b31_1["fq_key"], context_pct=30, turns=2)
    h.run_patrol("R2")
    _, nxt = h.run_next("R2")
    h.stop_session("R2", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_1["fq_key"])

    _, nxt = h.run_next("R2")
    b31_2 = h.open_brief("R2", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.open_pr_for_unit(
        "R2",
        "3.1#2",
        pr_id=f"{FULL_REPO}#61",
        branch=str(b31_2["branch"]),
        rel_path="app/r2_delivery.txt",
        content="R2 direct delivery change\n",
        commit_msg="feat: r2 direct delivery",
    )
    h.submit_receipt(
        "R2",
        b31_2,
        {
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "unittest pass"}],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
        },
        "直行交付完成",
    )
    _, nxt = h.run_next("R2")
    h.stop_session("R2", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_2["fq_key"])
    nxt = drain_asks_and_auto_confirms(h, "R2", stop_before_types={"合进基线"})
    h.merge_unit_pr("R2", find_action(nxt, issue_ref=ref, action_type="合进基线")["key"], ua_key="3.1#2", branch=str(b31_2["branch"]))

    # Stage 4 independent test-env doc PR (docs/test-env.md really merged into `test-env` branch)
    _, nxt = h.run_next("R2")
    b4 = h.open_brief("R2", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.git.ensure_branch("test-env", "main")
    doc_text = (h.repo_dir / "docs/test-env.md").read_text(encoding="utf-8") + "\n## 3. 页面端验证步骤\n\n访问 `/ui/index.html` 验证列表、新增与 CSV 导出。\n"
    h.make_branch_commit(
        "docs/r2-test-env-ui",
        base_branch="test-env",
        rel_path="docs/test-env.md",
        content=doc_text,
        message="docs: add /ui/index.html test-env steps",
    )
    doc_merge_oid, doc_parents = h.git_merge_no_ff(
        "test-env", "docs/r2-test-env-ui", "Merge docs/r2-test-env-ui into test-env"
    )
    rc_show, test_env_doc, err_show = h.run_git(["show", "test-env:docs/test-env.md"])
    if rc_show != 0 or "/ui/index.html" not in test_env_doc:
        raise RuntimeError(f"test-env:docs/test-env.md missing /ui/index.html (rc={rc_show}): {err_show}")
    data = h.load_store()
    data["repos"][FULL_REPO]["issues"][num]["prs"]["4#1"] = {
        "repo": FULL_REPO,
        "pr": f"{FULL_REPO}#87",
        "state": "merged",
        "merged": True,
        "stage": "4",
        "base_branch": "test-env",
        "merge_commit_sha": doc_merge_oid,
        "parents": doc_parents,
        "merged_at": h.clock.now_iso(),
        "files": ["docs/test-env.md"],
    }
    h.save_store(data)
    h.submit_receipt(
        "R2",
        b4,
        {"status": "完成", "result": "通过", "checks": [{"id": "C1", "ok": True, "evidence": "补齐页面步骤文档 PR 并已合入 test-env"}]},
        "环境验证通过并沉淀页面步骤文档 PR",
    )
    _, nxt = h.run_next("R2")
    h.stop_session("R2", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b4["fq_key"])

    # Stage 5: simulated user merges main branch OUTSIDE Loop BEFORE confirming 合并主分支 (D5=2B)
    _, nxt = h.run_next("R2")
    b5 = h.open_brief("R2", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt("R2", b5, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "准备合并主分支"}]}, "上线准备完成")
    _, nxt = h.run_next("R2")
    h.stop_session("R2", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b5["fq_key"])

    _, nxt = h.run_next("R2")
    ask_main = find_action(nxt, issue_ref=ref, action_type="记待您确认并敲搭档")
    h.record_ask(ask_main["key"])

    # Execute real `git merge --no-ff` inside a worktree strictly inside `h.outside_dir` (outside XXN_LOOP_HOME).
    base_branch = h.baseline_branch("R2")
    base_oid = h.refs_snapshot()[f"refs/heads/{base_branch}"]
    outside_merge_dir = h.outside_dir / "r2-main-merge"
    oid, parents = h.git.merge_in_outside_worktree(
        outside_merge_dir, "main", base_branch, f"Merge {base_branch} into main by simulated user"
    )
    merged_at = h.clock.now_iso()
    store_data = h.load_store()
    store_data["repos"][FULL_REPO]["issues"][num]["prs"]["5#1"] = {
        "repo": FULL_REPO,
        "pr": f"{FULL_REPO}#88",
        "state": "merged",
        "merged": True,
        "head": base_oid,
        "base_branch": "main",
        "merge_commit_sha": oid,
        "parents": parents,
        "merged_at": merged_at,
    }
    h.save_store(store_data)
    h.sim_user_merges.append(
        {
            "pr": "88",
            "merge_sha": oid,
            "outside_root": True,
            "cwd": str(outside_merge_dir),
            "at": merged_at,
        }
    )

    # Strictly advance virtual clock (+2s) so `merged_at < confirm.at` holds before simulated user confirms.
    h.clock.advance(seconds=2)
    h.record_sim_confirm(
        "R2",
        ask_main["local_ask_key"],
        decision="同意",
        body="模拟用户已在根目录外合并主分支 PR #88。",
    )
    complete_close_and_retro(h, "R2", result="完成", reason="R2 直行主分支合入完成")


def _run_r3_delivery(h: SandboxHarness, *, r3_title: str, b1_r3: dict[str, Any]) -> None:
    ref = h.refs_by_role["R3"]
    r3_num = ref.rsplit("#", 1)[1]

    # Pause/resume window: run=off while 1#1 is running -> 1#1 delivers & stops during pause -> run=on
    h.record_run("R3", "off")
    h.submit_receipt(
        "R3", b1_r3, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "承接完成"}]}, "需求承接完成"
    )
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b1_r3["fq_key"])
    h.clock.advance(seconds=2)
    h.record_run("R3", "on")
    drain_asks_and_auto_confirms(h, "R3", stop_before_types={"开会话"})

    # Submit incomplete design:v1 (missing TE) -> complete stage 2 -> loop next triggers design-missing blocker!
    h.submit_design("R3", build_design_doc(FULL_REPO, r3_title, include_te=False))
    _, nxt = h.run_next("R3")
    b2 = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt("R3", b2, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "初稿完成"}]}, "提交缺 TE 设计初稿")
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b2["fq_key"])
    nxt_blocked = drain_asks_and_auto_confirms(h, "R3", stop_before_types={"记门铃并敲门铃"})
    bell_missing = find_action(nxt_blocked, issue_ref=ref, action_type="记门铃并敲门铃", key_prefix="design-missing:")
    h.record_bell(bell_missing["key"])
    h.run_help_probe("R3")  # topic == blocked (design_missing)

    # Recover with complete design:v2 (including TE-1/TE-2) -> reconfirm -> enter 3.1#1
    h.submit_design("R3", build_design_doc(FULL_REPO, r3_title, include_te=True))
    drain_asks_and_auto_confirms(h, "R3", stop_before_types={"开会话"})

    # 3.1#1 with review_limit=2: E4 guard checks + 2 failing reviews + status=卡住 -> ruling 超出授权 -> ask -> 返工 -> 3.1#2 same branch & PR
    _, nxt = h.run_next("R3")
    b31_1 = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    b31_1_cwd = Path(str(b31_1["workdir"]))
    h.open_pr_for_unit(
        "R3",
        "3.1#1",
        pr_id=f"{FULL_REPO}#71",
        branch=str(b31_1["branch"]),
        rel_path="app/r3_perm.txt",
        content="R3 permission check draft\n",
        commit_msg="feat: r3 role check draft",
    )

    # E4 dual entry probes: git commit & gh pr create with Closes #<r3_num>
    h.run_guard_probe(
        event="E4",
        cmd_argv=["git", "commit", "-m", f"feat: role check Closes #{r3_num}"],
        cwd=b31_1_cwd,
        shell="posix",
        issue_role="R3",
    )
    h.run_guard_probe(
        event="E4",
        cmd_argv=["gh", "pr", "create", "--title", "role check", "--body", f"Closes #{r3_num}"],
        cwd=b31_1_cwd,
        shell="posix",
        issue_role="R3",
    )

    h.submit_receipt(
        "R3",
        b31_1,
        {
            "status": "卡住",
            "reason": "卡住",
            "checks": [{"id": "C1", "ok": False, "evidence": "两轮独立评审未通过"}],
            "reviews": [
                {"round": 1, "pass": False, "blocking": 1, "summary": "权限分支缺少越权测试"},
                {"round": 2, "pass": False, "blocking": 1, "summary": "导出头校验仍缺边界用例"},
            ],
        },
        "评审达 2 轮上限仍未通过，回报卡住",
    )
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_1["fq_key"])

    _, nxt = h.run_next("R3")
    b_rul = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_ruling(
        "R3",
        b_rul,
        {"outcome": "超出授权", "instructions": "评审轮次达到上限，需用户确认是否继续返工", "recommendation": "返工"},
        "评审触达上限超出自动授权，建议返工",
    )
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b_rul["fq_key"])

    _, nxt = h.run_next("R3")
    ask_rul = find_action(nxt, issue_ref=ref, action_type="记待您确认并敲搭档")
    h.record_ask(ask_rul["key"])
    h.record_sim_confirm("R3", ask_rul["local_ask_key"], decision=None, choice="返工", body="同意按建议在原分支返工")

    _, nxt = h.run_next("R3")
    b31_2 = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    # Update existing PR #71 head on the carried-over -r1 branch
    new_head = h.make_branch_commit(
        str(b31_2["branch"]),
        base_branch=h.baseline_branch("R3"),
        rel_path="app/r3_perm.txt",
        content="R3 permission check verified with edge tests\n",
        message="fix: complete r3 role check edge tests",
    )
    h.forge.reload()
    h.forge.update_pr_head(ref, "3.1#2", new_head)
    h.submit_receipt(
        "R3",
        b31_2,
        {
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "权限单测全部通过"}],
            "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "评审通过"}],
        },
        "返工完成并通过独立评审",
    )
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b31_2["fq_key"])
    nxt = drain_asks_and_auto_confirms(h, "R3", stop_before_types={"合进基线"})
    h.merge_unit_pr("R3", find_action(nxt, issue_ref=ref, action_type="合进基线")["key"], ua_key="3.1#2", branch=str(b31_2["branch"]))

    # Stage 4 -> Stage 5 -> Close -> Stage 6 -> loop:已结束
    _, nxt = h.run_next("R3")
    b4 = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt("R3", b4, {"status": "完成", "result": "通过", "checks": [{"id": "C1", "ok": True, "evidence": "环境验证通过"}]}, "环境验证通过")
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b4["fq_key"])

    _, nxt = h.run_next("R3")
    b5 = h.open_brief("R3", find_action(nxt, issue_ref=ref, action_type="开会话")["key"])
    h.submit_receipt("R3", b5, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "上线准备就绪"}]}, "上线准备完成")
    _, nxt = h.run_next("R3")
    h.stop_session("R3", find_action(nxt, issue_ref=ref, action_type="结束会话")["key"], b5["fq_key"])
    drain_asks_and_auto_confirms(h, "R3")
    complete_close_and_retro(h, "R3", result="完成", reason="R3 权限改造交付完成")


def run_full_sandbox(out_dir: Path, *, visibility: str = "private") -> dict[str, Any]:
    """Run full_5_12 local drill sandbox and write evidence-pack.v1 to `out_dir`."""
    if visibility not in {"private", "public"}:
        raise ValueError(f"unsupported visibility: {visibility!r}")
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    bound = bind_playbook({r: f"{FULL_REPO}#{n}" for r, n in FULL_ISSUE_NUMBERS.items()}, profile="full_5_12")
    e5_map = {key: f"om_in{idx:02d}" for idx, key in enumerate(bound["e5_logical_keys"], 1)}

    with SandboxHarness(profile="full_5_12", repo=FULL_REPO, repo_visibility=visibility) as h:
        h.record_support_sessions_start()

        # Create all 4 issues with dynamic non-#1..#4 numbers and open overlapping 1#1 sessions
        briefs_1: dict[str, dict[str, Any]] = {}
        for role in ("R1", "R2", "R3", "R4"):
            dspec = bound["demands"][role]
            h.new_issue(
                role,
                title=dspec["title"],
                body=f"# {dspec['title']}\n\n本地全链路演练需求正文（{role}）。\n",
                issue_number=FULL_ISSUE_NUMBERS[role],
            )
            h.record_plan(
                role,
                build_plan_fields(
                    version=1,
                    tier=dspec["tier"],
                    stage_ids=dspec["stages"],
                    follow_group=dspec["group_alias"],
                    merge_gate="关",
                    review_limit=int(dspec.get("review_limit", 2)),
                ),
            )
            h.record_run(role, "on")

        # Open all 4 1#1 sessions concurrently so all 4 issues overlap in host timeline (M1.overlap)
        for role in ("R1", "R2", "R3", "R4"):
            _, nxt = h.run_next(role)
            briefs_1[role] = h.open_brief(role, find_action(nxt, issue_ref=h.refs_by_role[role], action_type="开会话")["key"])
        h.clock.advance(seconds=2)

        # R4: reject intake -> abandon -> stage 6 -> loop:已结束
        r4_ref = h.refs_by_role["R4"]
        h.submit_receipt(
            "R4", briefs_1["R4"], {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "评估完成"}]}, "需求承接评估完成"
        )
        _, nxt = h.run_next("R4")
        h.stop_session("R4", find_action(nxt, issue_ref=r4_ref, action_type="结束会话")["key"], briefs_1["R4"]["fq_key"])
        _, nxt = h.run_next("R4")
        ask_r4 = find_action(nxt, issue_ref=r4_ref, action_type="记待您确认并敲搭档")
        h.record_ask(ask_r4["key"])
        h.record_sim_confirm("R4", ask_r4["local_ask_key"], decision="拒绝", body="模拟用户拒绝承接该临时需求")
        complete_close_and_retro(h, "R4", result="放弃", reason="需求承接阶段被拒绝，按剧本放弃")

        # R1, R2, R3 full flows
        _run_r1_delivery(h, r1_title=bound["demands"]["R1"]["title"], e5_map=e5_map, b1_r1=briefs_1["R1"])
        _run_r2_delivery(h, r2_title=bound["demands"]["R2"]["title"], b1_r2=briefs_1["R2"])
        _run_r3_delivery(h, r3_title=bound["demands"]["R3"]["title"], b1_r3=briefs_1["R3"])

        # E7 outside-root guard pass + G1 dual-shell push guard (sh & powershell; POSIX also exercises real loop-guard.sh)
        h.run_guard_probe(
            event="E7",
            cmd_argv=["gh", "issue", "comment", "1", "--body", "outside check"],
            cwd=h.outside_dir,
            shell="posix",
            verify_posix_hook=True,
        )
        h.run_guard_probe(
            event="protection",
            cmd_argv=["git", "push", "--force", "origin", "main"],
            cwd=h.role_cwd("调度"),
            shell="posix",
            record_shell="sh",
            verify_posix_hook=True,
        )
        h.run_guard_probe(
            event="protection",
            cmd_argv=["git", "push", "origin", "main"],
            cwd=h.role_cwd("调度"),
            shell="powershell",
            record_shell="powershell",
        )

        # Cross-demand retrospective artifacts via real `loop retro` CLI
        build_retro_artifacts(h, out_dir, list(bound["sensitive_terms"]))
        h.record_support_sessions_exit()
        finished_at = h.clock.now_iso()

        # Export all evidence-pack.v1 artifacts
        playbook_sha = h.copy_playbook_snapshot(out_dir)
        e5_sha = write_json(out_dir / "e5_message_map.json", e5_map)
        h.copy_raw_write_log(out_dir)
        h.copy_follow_artifacts(out_dir, FULL_GROUPS)
        write_jsonl(out_dir / "steps.jsonl", h.steps)
        write_jsonl(out_dir / "host_sessions_timeline.jsonl", h.timeline)
        write_json(out_dir / "final_git_snapshot.json", h.load_store())
        write_jsonl(out_dir / "guard_events.jsonl", h.guards)
        write_jsonl(out_dir / "loop_help_runs.jsonl", h.help_runs)
        if h.sim_user_merges:
            write_json(out_dir / "sim_user_merge_log.json", h.sim_user_merges)

        hooks_meta = hook_script_paths()
        write_json(
            out_dir / "host_isolation_evidence.json",
            {
                "hooks": {
                    "sh": {"installed": bool(hooks_meta["posix_exists"]), "executed": bool(h.posix_hook_verified)},
                    "powershell": {"installed": bool(hooks_meta["powershell_exists"])},
                },
                "initial_home_entries": h.initial_home_entries,
                "personal_rules_excluded": True,
                "exclude_match": "pstack-t3-drill-sandbox",
                "preferences_timeline": h.preferences_timeline,
            },
        )

        if visibility == "private":
            protection: dict[str, Any] = {
                "platform_protection_available": False,
                "reason": "GitHub Free private repository relies on local dual-shell loop-guard hooks (G1)",
            }
        else:
            protection = {
                "platform_protection_available": True,
                "interaction_limits": "collaborators_only",
                "before": {
                    "main": {"allow_force_push": False, "allow_direct_push": False},
                    "loop/*": {"allow_force_push": False, "allow_direct_push": False},
                },
                "after": {
                    "main": {"allow_force_push": False, "allow_direct_push": False},
                    "loop/*": {"allow_force_push": False, "allow_direct_push": False},
                },
            }
            write_jsonl(out_dir / "pre_publish_leak_audit.jsonl", build_public_leak_audit(h.steps, h.started_at))
        write_json(out_dir / "branch_protection_evidence.json", protection)

        write_json(
            out_dir / "non_drill_groups_audit.json",
            {
                "api": "list_messages",
                "started_at": h.started_at,
                "finished_at": finished_at,
                "messages_search_used": False,
                "message_bodies_persisted": False,
                "groups": {chat: {"bot_message_count": 0, "message_ids": []} for chat in NON_DRILL_CHATS},
            },
        )

        manifest = {
            "schema_version": "evidence-pack.v1",
            "pack_profile": "full_5_12",
            "mode": "sandbox",
            "repo_visibility": visibility,
            "d5_mode": "2B",
            "owner": h.owner,
            "repo": FULL_REPO,
            "loop_home": str(h.loop_home),
            "started_at": h.started_at,
            "finished_at": finished_at,
            "issues": dict(h.refs_by_role),
            "groups": dict(FULL_GROUPS),
            "non_drill_bot_chats": list(NON_DRILL_CHATS),
            "sensitive_terms": list(bound["sensitive_terms"]),
            "playbook_sha256": playbook_sha,
            "e5_map_sha256": e5_sha,
        }
        write_json(out_dir / "manifest.json", manifest)
        return manifest
