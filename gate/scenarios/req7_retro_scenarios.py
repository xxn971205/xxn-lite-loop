"""Req 7 / 5.11 (Issue #10 Phase 2 PR 2C) mandatory 3 black-box scenarios:
- REQ7-RETRO-1: 4D objective metrics accuracy (void exclusion, checks vs CI, Stage 5 escape, merged human wait union,
                patrol effectiveness, honest host session coverage / "未提供") + `loop retro validate`.
- REQ7-RETRO-2: 3-destination selective approval, fingerprint tamper lock, branch_pr / new_loop_demand (incl. Stage B
                rc=4 fault injection & Harness.next + check_after_next), 复盘 cd-escape double-layer block,
                personal baseline lock, and Loop 5-lock enforcement.
- REQ7-RETRO-3: Multi-source outbound mandatory redaction (`source_issues` + `<loop_home>/redact.yaml` + multi-repo
                `.xxn-loop/redact.yaml` union + built-in secrets/code/SQL), missing source/repo fail-closed,
                `redact --check` & `apply` rc=2 hard blocker (zero partial writes), and invalid `redact.yaml` rejection.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

from gate.checker.indep_checker import check_after_write
from gate.cli_worker import get_shared_worker
from gate.scenarios.run_scenarios import (
    OWNER,
    REPO,
    ROLE_PARTNER,
    Harness,
    _diff_write_log,
    _diff_written_records,
    _snapshot_bodies,
    _snapshot_comments,
    _snapshot_intents,
    _snapshot_prs,
    _snapshot_write_log,
)
from xxn_lite_loop.forge import ForgeNetworkError
from xxn_lite_loop.retro_apply import apply_retro_plan, compute_item_fingerprint, compute_outbound_envelope_sha256
from xxn_lite_loop.schema import render_record_comment
from xxn_lite_loop.store import FakeForge, now_iso
from xxn_lite_loop.write_ops import CommitStageError


def _init_git_repo(path: Path, slug: str, host: str = "fake.local") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://{host}/{slug}.git"], check=True)
    return path


def _snapshot_file_sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _snapshot_tree(root: Path) -> list[tuple[str, str, str]]:
    if not root.exists():
        return []
    entries: list[tuple[str, str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for d in dirnames:
            entries.append(("D", d if rel_dir == "." else f"{rel_dir}/{d}", ""))
        for f in filenames:
            fp = Path(dirpath) / f
            digest = hashlib.sha256(fp.read_bytes()).hexdigest() if fp.is_file() else ""
            entries.append(("F", f if rel_dir == "." else f"{rel_dir}/{f}", digest))
    return entries


def _run_retro_cli(
    h: Harness,
    args: list[str],
    *,
    cwd: Path,
    env_extra: dict[str, str] | None = None,
    expect_readonly: bool = False,
    audit_write_indep: bool = False,
    step: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run real `loop` CLI through RotatingCliWorker with byte-level readonly / indep-checker write audit."""
    label = step or f"retro:{' '.join(args[:4])}"
    env = {
        **os.environ,
        "XXN_LOOP_HOME": str(h.loop_home),
        "LOOP_STORE": str(h.store),
        "LOOP_CONFIG": str(h.config),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("XXN_LOOP_SESSION_ROOT", None)
    env.pop("LOOP_FORGE", None)
    if env_extra:
        env.update(env_extra)

    pre_store_sha = _snapshot_file_sha(h.store)
    pre_comments = _snapshot_comments(h.store)
    pre_bodies = _snapshot_bodies(h.store)
    pre_prs = _snapshot_prs(h.store)
    pre_intents = _snapshot_intents(str(h.loop_home))
    pre_log = _snapshot_write_log(str(h.loop_home))
    pre_home_tree = _snapshot_tree(h.loop_home) if expect_readonly else None

    worker = h.cli_worker or get_shared_worker()
    proc = worker.run(args, cwd=cwd, env=env)
    h.forge.reload()

    if expect_readonly:
        assert _snapshot_file_sha(h.store) == pre_store_sha, f"[{label}] readonly command mutated store"
        assert _snapshot_tree(h.loop_home) == pre_home_tree, f"[{label}] readonly command mutated loop_home"
        assert _diff_written_records(pre_comments, h.forge) == [], f"[{label}] readonly command wrote comments"
        assert _snapshot_bodies(h.store) == pre_bodies, f"[{label}] readonly command mutated bodies"
        assert _snapshot_prs(h.store) == pre_prs, f"[{label}] readonly command mutated PRs"
        assert _snapshot_intents(str(h.loop_home)) == pre_intents, f"[{label}] readonly command mutated intents"
        assert _diff_write_log(pre_log, _snapshot_write_log(str(h.loop_home))) == [], f"[{label}] mutated write-log"
    elif audit_write_indep:
        # Blueprint §6 Note #5: distinguish newly created issues vs existing body changes; derive body_changed cleanly
        post_bodies = _snapshot_bodies(h.store)
        existing_body_changed_issues = sorted(
            ref for ref in pre_bodies if post_bodies.get(ref) != pre_bodies[ref]
        )
        body_changed = bool(existing_body_changed_issues)
        written = _diff_written_records(pre_comments, h.forge)
        check_after_write(
            h.forge,
            h.real_home,
            OWNER,
            ["loop", *args],
            str(cwd),
            {
                "rc": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "written_records": written,
                "body_changed": body_changed,
                "body_changed_issues": existing_body_changed_issues,
                "pre_prs": pre_prs,
                "post_prs": _snapshot_prs(h.store),
                "pre_intents": pre_intents,
                "log_delta": _diff_write_log(pre_log, _snapshot_write_log(str(h.loop_home))),
            },
            label,
            config=h._load_config(),
        )
    return proc


def _add_rec(forge: FakeForge, ref: str, rec: dict[str, Any], human: str = "测试", author: str = OWNER) -> dict[str, Any]:
    return forge.add_comment(ref, render_record_comment("需求", rec, human), author=author, created_at=rec.get("at"))


def _make_plan_and_approval(
    plan_id: str,
    source_issues: list[str],
    items: list[dict[str, Any]],
    approval_items: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    plan = {
        "v": 1,
        "plan_id": plan_id,
        "source_issues": list(source_issues),
        "summary": "端到端复盘总结",
        "repeated_noncompliance": [],
        "items": items,
    }
    by_id = {it["id"]: it for it in items}
    enriched: list[dict[str, Any]] = []
    for entry in approval_items:
        e = dict(entry)
        if e.get("approved") is True and "expected_item_sha256" not in e:
            e["expected_item_sha256"] = compute_item_fingerprint(plan_id, by_id[e["id"]], source_issues=source_issues)
        enriched.append(e)
    return plan, {"v": 1, "plan_id": plan_id, "items": enriched}


def scenario_req7_retro_1(h: Harness) -> None:
    """REQ7-RETRO-1: 4D objective metrics accuracy, void exclusion, host coverage honesty, and `retro validate`."""
    forge = h.forge
    # Issue 1: rich lifecycle with checks-pass/CI-fail, reopen, blocking reviews, Stage 5 escape,
    # overlapping parallel waits + >3d wait, normal vs abnormal patrol stops, context handover, and 5 voided records.
    iss1 = forge.create_issue(repo=REPO, title="结算报表重构", body="init", assignee=OWNER, labels=["loop", "loop:已结束"])
    ref1 = iss1["ref"]
    _add_rec(forge, ref1, {
        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
        "at": "2026-12-01T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
        "at": "2026-12-01T00:10:00Z", "version": 1, "tier": "定型",
        "stages": [
            {"id": "3.1", "name": "交付实现"},
            {"id": "5", "name": "上线验收"},
        ],
        "gates": {
            "进入需求规划": "自动",
            "进入阶段交付": "自动",
            "进入环境验证": "自动",
            "进入上线准备": "自动",
        },
        "confirm": {
            "承接": "关", "需求设计": "关", "测试期望": "关",
            "确认开工": "关", "合并进基线": "关", "合并主分支": "开",
        },
        "retro": True,
    })
    # Overlapping parallel design review asks: [01:00, 06:00] union [03:00, 07:00] => 6h (21600s), NOT 9h!
    _add_rec(forge, ref1, {
        "v": 1, "kind": "ask", "key": "ask:需求设计:design:v2", "by": "调度", "stage": "1", "refs": ["plan:v1"],
        "at": "2026-12-01T01:00:00Z", "topic": "需求设计", "options": ["通过", "修改"],
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "ask", "key": "ask:测试期望:design:v2", "by": "调度", "stage": "2", "refs": ["plan:v1"],
        "at": "2026-12-01T03:00:00Z", "topic": "测试期望", "options": ["通过", "修改"],
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "confirm", "key": "confirm:ask:需求设计:design:v2", "by": "用户", "stage": "1",
        "refs": ["ask:需求设计:design:v2"], "at": "2026-12-01T06:00:00Z", "choice": "通过",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "confirm", "key": "confirm:ask:测试期望:design:v2", "by": "用户", "stage": "2",
        "refs": ["ask:测试期望:design:v2"], "at": "2026-12-01T07:00:00Z", "choice": "通过",
    })
    # >3d wait (80h = 288000s)
    _add_rec(forge, ref1, {
        "v": 1, "kind": "ask", "key": "ask:进交付:v1", "by": "调度", "stage": "3.1", "refs": ["plan:v1"],
        "at": "2026-12-01T08:00:00Z", "topic": "进交付", "options": ["开工", "暂缓"],
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "confirm", "key": "confirm:ask:进交付:v1", "by": "用户", "stage": "3.1",
        "refs": ["ask:进交付:v1"], "at": "2026-12-04T16:00:00Z", "choice": "开工",
    })
    # Unit 3.1 attempt 1: checks PASS, PR #111 fails platform merge with reason="CI 不过"
    _add_rec(forge, ref1, {
        "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["plan:v1"],
        "at": "2026-12-04T17:00:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-1/3.1#1/xiet0104+demo",
    })
    forge.set_pr(ref1, "3.1#1", pr_id="#111", repo=REPO, state="open", ci="fail", head="sha111", base_branch="loop/xiet0104-demo-1")
    _add_rec(forge, ref1, {
        "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
        "at": "2026-12-04T17:50:00Z", "round": 1, "pass": False, "blocking": 2,
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
        "at": "2026-12-04T18:00:00Z", "status": "完成",
        "checks": [{"id": "unit", "ok": True, "evidence": "ok"}],
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "merge", "key": "merge:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"],
        "at": "2026-12-04T18:10:00Z", "unit": "3.1", "pr": "#111", "reason": "CI 不过",
    })
    # Patrol reminder followed by NORMAL stop (`正常交回`) -> must NOT be counted as abnormal patrol stop!
    _add_rec(forge, ref1, {
        "v": 1, "kind": "patrol", "key": "patrol:3.1#1:1", "by": "巡检", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
        "at": "2026-12-04T18:12:00Z", "finding": "轮数过多", "target": "brief:3.1#1", "evidence": "轮数偏高提醒",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "stopped", "key": "stopped:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"],
        "at": "2026-12-04T18:15:00Z", "brief": "brief:3.1#1", "reason": "正常交回",
    })
    # Unit 3.1 attempt 2 (reopened): context handover + patrol abnormal stop -> attempt 3 merges cleanly
    _add_rec(forge, ref1, {
        "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#1"],
        "at": "2026-12-04T18:20:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-1/3.1#2/xiet0104+demo",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "patrol", "key": "patrol:3.1#2:1", "by": "巡检", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2"],
        "at": "2026-12-04T18:30:00Z", "finding": "上下文过长", "target": "brief:3.1#2", "evidence": "上下文超阈值",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "stopped", "key": "stopped:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2, "refs": ["brief:3.1#2"],
        "at": "2026-12-04T18:32:00Z", "brief": "brief:3.1#2", "reason": "上下文过长",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "brief", "key": "brief:3.1#3", "by": "调度", "stage": "3.1", "attempt": 3, "refs": ["brief:3.1#2"],
        "at": "2026-12-04T18:40:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-1/3.1#3/xiet0104+demo",
    })
    forge.set_pr(ref1, "3.1#3", pr_id="#112", repo=REPO, state="open", ci="pass", head="sha112", base_branch="loop/xiet0104-demo-1")
    _add_rec(forge, ref1, {
        "v": 1, "kind": "review", "key": "review:3.1#3-r1", "by": "阶段", "stage": "3.1", "attempt": 3, "refs": ["brief:3.1#3"],
        "at": "2026-12-04T18:55:00Z", "round": 1, "pass": True, "blocking": 0,
    })
    c_v_rev = _add_rec(forge, ref1, {
        "v": 1, "kind": "review", "key": "review:3.1#3-r2", "by": "阶段", "stage": "3.1", "attempt": 3, "refs": ["brief:3.1#3"],
        "at": "2026-12-04T18:57:00Z", "round": 2, "pass": False, "blocking": 99,
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "receipt", "key": "receipt:3.1#3", "by": "阶段", "stage": "3.1", "attempt": 3, "refs": ["brief:3.1#3"],
        "at": "2026-12-04T19:00:00Z", "status": "完成",
        "checks": [{"id": "unit", "ok": True, "evidence": "ok"}],
    })
    forge.merge_pr(ref1, "3.1#3", repo=REPO, pr_id="#112", expected_head="sha112", expected_base_branch="loop/xiet0104-demo-1")
    # Stage 5 acceptance escaped defect (Stage 4 was skipped -> attributed to Stage 5 escape!)
    _add_rec(forge, ref1, {
        "v": 1, "kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["receipt:3.1#3"],
        "at": "2026-12-04T19:10:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-1/5#1/xiet0104+demo",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "problem", "key": "problem:p1", "by": "搭档", "stage": "", "refs": ["brief:5#1"],
        "at": "2026-12-04T19:15:00Z", "pid": "p1", "triage": "修", "state": "待修", "baseline": "loop/xiet0104-demo-1",
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"],
        "at": "2026-12-04T19:20:00Z", "status": "完成", "result": "有问题",
        "checks": [{"id": "accept", "ok": True, "evidence": "recorded p1"}],
    })
    _add_rec(forge, ref1, {
        "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": ["receipt:5#1"],
        "at": "2026-12-04T20:00:00Z", "result": "完成", "reason": "验收收尾完成",
    })

    # Inject remaining noisy records and VOID all 5 via real `loop void` CLI!
    c_v_prob = _add_rec(forge, ref1, {
        "v": 1, "kind": "problem", "key": "problem:bogus", "by": "搭档", "stage": "", "refs": ["brief:5#1"],
        "at": "2026-12-04T19:16:00Z", "pid": "bogus", "triage": "修", "state": "待修", "baseline": "loop/xiet0104-demo-1",
    })
    c_v_pat = _add_rec(forge, ref1, {
        "v": 1, "kind": "patrol", "key": "patrol:3.1#3:bogus", "by": "巡检", "stage": "3.1", "attempt": 3, "refs": ["brief:3.1#3"],
        "at": "2026-12-04T19:04:00Z", "finding": "失联", "target": "brief:3.1#3", "evidence": "误报",
    })
    c_v_ask = _add_rec(forge, ref1, {
        "v": 1, "kind": "ask", "key": "ask:bogus:1", "by": "调度", "stage": "5", "refs": ["brief:5#1"],
        "at": "2026-12-04T19:17:00Z", "topic": "误发提问", "options": ["A", "B"],
    })
    c_v_brief = _add_rec(forge, ref1, {
        "v": 1, "kind": "brief", "key": "brief:5#99", "by": "调度", "stage": "5", "attempt": 99, "refs": ["brief:5#1"],
        "at": "2026-12-04T19:18:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-1/5#99/xiet0104+demo",
    })
    for cid in (c_v_rev["id"], c_v_prob["id"], c_v_pat["id"], c_v_ask["id"], c_v_brief["id"]):
        h.cli("void", "--issue", ref1, "--comment", str(cid), "--reason", "误记测试噪音", cwd_role=ROLE_PARTNER)

    # Issue 2 (ended): 2 valid briefs, only 1 reported in host snapshot -> total denominator MUST be 6!
    iss2 = forge.create_issue(repo=REPO, title="导出缓存优化", body="init", assignee=OWNER, labels=["loop", "loop:已结束"])
    ref2 = iss2["ref"]
    _add_rec(forge, ref2, {
        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
        "at": "2026-12-05T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    })
    _add_rec(forge, ref2, {
        "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["intake"],
        "at": "2026-12-05T01:00:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-2/3.1#1/xiet0104+demo",
    })
    _add_rec(forge, ref2, {
        "v": 1, "kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:3.1#1"],
        "at": "2026-12-05T02:00:00Z",
        "workdir": "~/.xxn-loop/work/xiet0104+demo-2/5#1/xiet0104+demo",
    })
    _add_rec(forge, ref2, {
        "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": ["brief:5#1"],
        "at": "2026-12-05T03:00:00Z", "result": "完成", "reason": "完成",
    })

    # 1) Single-issue `loop retro metrics` (NO host sessions -> "未提供", byte-level 0 writes)
    proc1 = _run_retro_cli(
        h, ["retro", "metrics", "--issue", ref1, "--json"],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-1:metrics-single",
    )
    assert proc1.returncode == 0, f"metrics failed: {proc1.stderr}"
    m1 = json.loads(proc1.stdout)
    assert m1["excluded_void_count"] >= 5, f"expected >=5 voided records excluded: {m1['excluded_void_count']}"
    assert m1["quality_defects"]["checks_first_pass"]["passed"] == 1, f"checks_first_pass: {m1['quality_defects']['checks_first_pass']}"
    assert m1["quality_defects"]["checks_first_pass"]["total"] == 1
    assert m1["quality_defects"]["ci_first_pass"]["passed"] == 0, f"CI 不过 must fail ci_first_pass: {m1['quality_defects']['ci_first_pass']}"
    assert m1["quality_defects"]["ci_first_pass"]["total"] == 1
    assert m1["quality_defects"]["ci_first_pass"]["scope"] == "按第 1 轮最终 head 判定"
    assert m1["quality_defects"]["stage5_escape_count"] == 1, f"voided P1 leaked: {m1['quality_defects']}"
    assert m1["quality_defects"]["total_review_blocking"] == 2, f"voided blocking=99 leaked: {m1['quality_defects']}"
    assert "3.1" in m1["rework_rejections"]["reopen_ge_2_units"], f"3.1 reopened 2 times: {m1['rework_rejections']}"
    assert m1["rework_rejections"]["design_reconfirm_count"] == 1, f"design:v2 reconfirm: {m1['rework_rejections']}"
    # Merged union human wait: 6h (21600s) + 80h (288000s) = 309600s (NOT 9h + 80h!)
    assert m1["duration_bottlenecks"]["gate_wait_seconds"] == 309600.0, f"wait union mismatch: {m1['duration_bottlenecks']}"
    assert len(m1["duration_bottlenecks"]["long_waits_over_3d"]) == 1
    assert m1["duration_bottlenecks"]["patrol_effectiveness"]["effective"] == 1, (
        f"normal stop must NOT count as abnormal patrol stop: {m1['duration_bottlenecks']['patrol_effectiveness']}"
    )
    assert m1["duration_bottlenecks"]["patrol_effectiveness"]["total"] == 2
    assert m1["cost_efficiency"]["sessions_started"] == 4, f"voided brief#99 leaked: {m1['cost_efficiency']}"
    assert m1["cost_efficiency"]["context_handover_count"] == 1
    for f_name in ("turns", "tokens", "cost"):
        assert m1["cost_efficiency"][f_name]["total"] == "未提供", f"missing host metric {f_name} must be 未提供"

    # Also verify non-json human-readable output succeeds cleanly
    proc_txt = _run_retro_cli(
        h, ["retro", "metrics", "--issue", ref1],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-1:metrics-text",
    )
    assert proc_txt.returncode == 0 and ref1 in proc_txt.stdout

    # 2) Cross-issue `--all-ended` with HostSessionSnapshot (1 of 2 briefs on ref2 -> total denominator is 6!)
    hs_path = h.files / "host-sessions.json"
    hs_path.write_text(
        json.dumps({
            "v": 1,
            "trusted": True,
            "updated_at": now_iso(),
            "sessions": {
                f"{ref2}:brief:3.1#1": {
                    "state": "exited",
                    "turns": 12,
                    "tokens": 4500,
                    "cost": 0.18,
                }
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    proc_all = _run_retro_cli(
        h, ["--host-sessions", str(hs_path), "retro", "metrics", "--all-ended", "--json"],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-1:metrics-all-ended",
    )
    assert proc_all.returncode == 0, f"all-ended metrics failed: {proc_all.stderr}"
    mall = json.loads(proc_all.stdout)
    assert mall["summary"]["issue_count"] == 2
    assert mall["summary"]["cost_efficiency"]["turns"]["total"] == 12
    assert mall["summary"]["cost_efficiency"]["turns"]["covered_sessions"] == 1
    assert mall["summary"]["cost_efficiency"]["turns"]["total_sessions"] == 6, (
        f"host coverage denominator must be ALL valid briefs (6): {mall['summary']['cost_efficiency']['turns']}"
    )

    # 3) `loop retro validate` black-box check (valid vs missing why_not_hardened / missing counterexample_summary)
    good_rep = {
        "v": 1,
        "plan_id": "retro-req7-1",
        "source_issues": [ref1, ref2],
        "summary": "四维指标复盘摘要",
        "repeated_noncompliance": [
            {
                "rule_name": "先校验后提交",
                "occurrences": 3,
                "can_harden": False,
                "reason_cannot_harden": "语义判断无法静态脚本穷举",
                "target_method_file": "methods/采集分析复盘.md",
                "item_id": "R-LOOP-1",
                "counterexample_summary": "某次交付跳过预检直接收尾导致验收逃逸。",
            }
        ],
        "items": [
            {
                "id": "R-LOOP-1",
                "metric_evidence": "acceptance_escaped_defects=1",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "语义判断无法静态脚本穷举",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "在复盘方法论补充反例提醒",
                "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop", "method_file": "methods/采集分析复盘.md"},
                "outbound_title": "复盘方法论补充反例提示",
                "outbound_body": "已脱敏通用流程改进正文。",
                "counterexample_summary": "某次交付跳过预检直接收尾导致验收逃逸。",
            }
        ],
    }
    good_f = h.files / "retro_valid.json"
    good_f.write_text(json.dumps(good_rep, ensure_ascii=False), encoding="utf-8")
    p_val_ok = _run_retro_cli(
        h, ["retro", "validate", "--file", str(good_f), "--json"],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-1:validate-ok",
    )
    assert p_val_ok.returncode == 0 and json.loads(p_val_ok.stdout)["ok"] is True

    bad_rep = dict(good_rep, repeated_noncompliance=[{**good_rep["repeated_noncompliance"][0], "counterexample_summary": ""}])
    bad_f = h.files / "retro_bad.json"
    bad_f.write_text(json.dumps(bad_rep, ensure_ascii=False), encoding="utf-8")
    p_val_bad = _run_retro_cli(
        h, ["retro", "validate", "--file", str(bad_f), "--json"],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-1:validate-bad",
    )
    assert p_val_bad.returncode == 1 and json.loads(p_val_bad.stdout)["ok"] is False


def scenario_req7_retro_2(h: Harness) -> None:
    """REQ7-RETRO-2: 3-destination selective approval, anti-escalation, Stage B rc=4, and `复盘` cd-escape block."""
    forge = h.forge
    iss = forge.create_issue(repo=REPO, title="库存调拨改造", body="init", assignee=OWNER, labels=["loop"])
    ref = iss["ref"]
    _add_rec(forge, ref, {
        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
        "at": "2026-12-06T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    })
    repo_dir = _init_git_repo(h.dir / "demo-repo", REPO)
    partner_dir = h._resolve_target_cwd(ROLE_PARTNER, None)
    retro_dir = h._resolve_target_cwd("~/.xxn-loop/work/xiet0104+demo-1/6#1/xiet0104+demo", None)
    env_partner = {"XXN_LOOP_SESSION_ROOT": str(partner_dir)}
    env_retro = {"XXN_LOOP_SESSION_ROOT": str(retro_dir)}

    item_per = {
        "id": "R-PER", "metric_evidence": "wait=4d", "root_cause_category": "个人规范与偏好",
        "fix_layer": "硬配置", "destination": "个人", "delivery_mode": "update_personal_config",
        "proposal": "关闭合并基线确认", "target": {"file": "preferences.yaml"},
        "content": "confirm:\n  合并进基线: 关\n",
    }
    item_eng = {
        "id": "R-ENG", "metric_evidence": "ci=0", "root_cause_category": "工程规范与基建",
        "fix_layer": "工程结构/校验/CI", "destination": "工程", "delivery_mode": "issue",
        "proposal": "补契约测试", "target": {"forge_kind": "fake", "host": "fake.local", "repo": REPO},
        "title": "补齐契约测试", "body": "基于指标数据建议补齐契约测试", "labels": ["tech-debt"],
    }
    item_new = {
        "id": "R-NEW", "metric_evidence": "escape=1", "root_cause_category": "工程规范与基建",
        "fix_layer": "工程结构/校验/CI", "destination": "工程", "delivery_mode": "new_loop_demand",
        "proposal": "新开环境验证改造需求", "target": {"forge_kind": "fake", "host": "fake.local", "repo": REPO},
        "title": "环境验证自动化改造", "body": "需求说明：补齐阶段 4 自动验证。",
    }
    item_bpr = {
        "id": "R-BPR", "metric_evidence": "reopen=2", "root_cause_category": "工程规范与基建",
        "fix_layer": "工程结构/校验/CI", "destination": "工程", "delivery_mode": "branch_pr",
        "proposal": "补单测脚本", "target": {"forge_kind": "fake", "host": "fake.local", "repo": REPO, "target_branch": "feat/retro-ci"},
        "title": "补单测脚本", "body": "详情",
    }
    item_loop = {
        "id": "R-LOOP", "metric_evidence": "noncompliance=2", "root_cause_category": "Loop 本身",
        "fix_layer": "文档/提示词", "why_not_hardened": "语义提醒", "destination": "Loop",
        "delivery_mode": "fork_pr", "proposal": "补充通用复盘反例",
        "target": {
            "forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop",
            "fork_repo": "demo-fork/xxn-lite-loop", "head_branch": "docs/retro-tip",
        },
        "outbound_title": "复盘方法论补充反例", "outbound_body": "已彻底脱敏的通用流程改进建议。",
    }
    item_skip = {
        "id": "R-SKIP", "metric_evidence": "x=1", "root_cause_category": "工程规范与基建",
        "fix_layer": "工程结构/校验/CI", "destination": "工程", "delivery_mode": "issue",
        "proposal": "未勾选不应执行", "target": {"forge_kind": "fake", "host": "fake.local", "repo": REPO},
        "title": "绝对不应创建", "body": "不应落单",
    }
    env_sha = compute_outbound_envelope_sha256(item_loop, [ref])

    def _write_pair(tag: str, plan: dict[str, Any], app: dict[str, Any]) -> tuple[Path, Path]:
        pf = h.files / f"{tag}_plan.json"
        af = h.files / f"{tag}_approval.json"
        pf.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        af.write_text(json.dumps(app, ensure_ascii=False), encoding="utf-8")
        return pf, af

    # 1) Plan tampering (modified content without recomputing expected_item_sha256) -> rc=1, 0 writes
    p_tmp, a_tmp = _make_plan_and_approval("p2-tamper", [ref], [item_per], [{"id": "R-PER", "approved": True}])
    p_tmp["items"][0]["content"] = "confirm:\n  合并进基线: 开\n"
    pf, af = _write_pair("tamper", p_tmp, a_tmp)
    r_tmp = _run_retro_cli(
        h, ["retro", "apply", "--plan", str(pf), "--approval", str(af), "--json"],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-2:tamper",
    )
    assert r_tmp.returncode == 1

    # 2) branch_pr missing explicit_direct_edit_approved OR targeting main -> rc=1, 0 writes
    for tag, b_item, b_app in (
        ("bpr_noflag", item_bpr, {"id": "R-BPR", "approved": True}),
        ("bpr_main", dict(item_bpr, target={**item_bpr["target"], "target_branch": "main"}),
         {"id": "R-BPR", "approved": True, "explicit_direct_edit_approved": True}),
    ):
        p_b, a_b = _make_plan_and_approval(f"p2-{tag}", [ref], [b_item], [b_app])
        pf, af = _write_pair(tag, p_b, a_b)
        rb = _run_retro_cli(
            h, ["retro", "apply", "--plan", str(pf), "--approval", str(af), "--json"],
            cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step=f"REQ7-RETRO-2:{tag}",
        )
        assert rb.returncode == 1

    # 3) Personal config attempting to turn off `confirm.合并主分支` -> rc=1, 0 writes
    bad_per = dict(item_per, content="confirm:\n  合并主分支: 关\n")
    p_bp, a_bp = _make_plan_and_approval("p2-badper", [ref], [bad_per], [{"id": "R-PER", "approved": True}])
    pf, af = _write_pair("badper", p_bp, a_bp)
    rbp = _run_retro_cli(
        h, ["retro", "apply", "--plan", str(pf), "--approval", str(af), "--json"],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-2:bad-personal-baseline",
    )
    assert rbp.returncode == 1

    # 4) `new_loop_demand` outside 搭档 dir -> rc=1, 0 writes
    p_nd, a_nd = _make_plan_and_approval("p2-nd", [ref], [item_new], [{"id": "R-NEW", "approved": True}])
    pf, af = _write_pair("nd_outside", p_nd, a_nd)
    rnd = _run_retro_cli(
        h, ["retro", "apply", "--plan", str(pf), "--approval", str(af), "--json"],
        cwd=h.outside_dir, expect_readonly=True, step="REQ7-RETRO-2:new-demand-outside",
    )
    assert rnd.returncode == 1

    # 5) `复盘` session even after `cd` to outside_dir: blocked by BOTH `loop guard` AND `retro apply` AND illegal `redact --out`
    g_proc = _run_retro_cli(
        h, ["guard", "--session-root", str(retro_dir), "--", "loop", "--forge", "fake", "retro", "apply", "--plan", str(pf), "--approval", str(af)],
        cwd=h.outside_dir, env_extra=env_retro, expect_readonly=True, step="REQ7-RETRO-2:guard-retro-apply",
    )
    assert g_proc.returncode != 0
    r_ret_app = _run_retro_cli(
        h, ["retro", "apply", "--plan", str(pf), "--approval", str(af)],
        cwd=h.outside_dir, env_extra=env_retro, expect_readonly=True, step="REQ7-RETRO-2:cmd-retro-apply-blocked",
    )
    assert r_ret_app.returncode == 1
    draft_f = retro_dir / "src.md"
    draft_f.write_text("普通内容", encoding="utf-8")
    r_ret_out = _run_retro_cli(
        h, ["retro", "redact", "--file", str(draft_f), "--out", str(h.loop_home / "preferences.yaml")],
        cwd=h.outside_dir, env_extra=env_retro, expect_readonly=True, step="REQ7-RETRO-2:cmd-retro-out-blocked",
    )
    assert r_ret_out.returncode == 1

    # 6) Loop destination: missing user_reviewed_redacted / tampered envelope / mismatched --loop-repo -> rc=1, 0 writes
    for tag, l_app, extra_cli in (
        ("loop_no_rev", {"id": "R-LOOP", "approved": True, "reviewed_redacted_sha256": env_sha}, []),
        ("loop_bad_sha", {"id": "R-LOOP", "approved": True, "user_reviewed_redacted": True, "reviewed_redacted_sha256": "0" * 64}, []),
        ("loop_mismatch_repo", {"id": "R-LOOP", "approved": True, "user_reviewed_redacted": True, "reviewed_redacted_sha256": env_sha}, ["--loop-repo", "evil/repo"]),
    ):
        p_l, a_l = _make_plan_and_approval(f"p2-{tag}", [ref], [item_loop], [l_app])
        pf, af = _write_pair(tag, p_l, a_l)
        rl = _run_retro_cli(
            h, ["retro", "apply", "--plan", str(pf), "--approval", str(af), "--issue", ref, "--repo-dir", str(repo_dir), *extra_cli, "--json"],
            cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step=f"REQ7-RETRO-2:{tag}",
        )
        assert rl.returncode == 1

    # 7) Selective 3-destination compliant batch execution + `Harness.next` & `check_after_next` verification of `new_loop_demand`
    p_all, a_all = _make_plan_and_approval(
        "p2-all", [ref],
        [item_per, item_eng, item_new, item_bpr, item_loop, item_skip],
        [
            {"id": "R-PER", "approved": True},
            {"id": "R-ENG", "approved": True},
            {"id": "R-NEW", "approved": True},
            {"id": "R-BPR", "approved": True, "explicit_direct_edit_approved": True},
            {"id": "R-LOOP", "approved": True, "user_reviewed_redacted": True, "reviewed_redacted_sha256": env_sha},
            {"id": "R-SKIP", "approved": False},
        ],
    )
    pf_all, af_all = _write_pair("all", p_all, a_all)
    r_all = _run_retro_cli(
        h,
        ["retro", "apply", "--plan", str(pf_all), "--approval", str(af_all), "--issue", ref, "--repo-dir", str(repo_dir), "--json"],
        cwd=partner_dir, env_extra=env_partner, audit_write_indep=True, step="REQ7-RETRO-2:apply-all",
    )
    assert r_all.returncode == 0, f"apply-all failed: {r_all.stderr}"
    res_all = json.loads(r_all.stdout)
    assert res_all["skipped_ids"] == ["R-SKIP"]
    by_id = {r["id"]: r for r in res_all["results"]}
    assert by_id["R-PER"]["execution_status"] == "applied"
    assert (h.loop_home / "preferences.yaml").is_file()
    assert by_id["R-ENG"]["execution_status"] == "applied"
    assert by_id["R-NEW"]["execution_status"] == "applied"
    assert by_id["R-BPR"]["execution_status"] == "prepared_bundle"
    assert by_id["R-LOOP"]["execution_status"] == "prepared_bundle"
    assert "audit_map" not in json.loads(Path(by_id["R-LOOP"]["bundle_path"]).read_text(encoding="utf-8"))

    # Verify the newly created `new_loop_demand` issue enters real `loop next` & passes `check_after_next` (invoked by Harness.next)
    new_issue_ref = by_id["R-NEW"]["issue"]
    nxt = h.next(issue=new_issue_ref)
    assert any(
        w.get("issue") == new_issue_ref and w.get("ref") == f"{new_issue_ref}:intake"
        for w in (nxt.get("waiting") or [])
    ), f"new_loop_demand intake not recognized by loop next: {nxt}"

    # 8) Stage B rc=4 fault injection on `new_loop_demand` (Blueprint §6 Note #4: after create_issue, before add_comment, NO --issue)
    class _StageBFailForge(FakeForge):
        def add_comment(self, issue_ref: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise ForgeNetworkError("injected Stage B failure before intake comment")

    fail_forge = _StageBFailForge(h.store)
    p_sb, a_sb = _make_plan_and_approval(
        "p2-stageb", [ref], [item_new, item_eng],
        [{"id": "R-NEW", "approved": True}, {"id": "R-ENG", "approved": True}],
    )
    pre_issues_count = len((h.forge.data.get("repos") or {}).get(REPO, {}).get("issues", {}))
    caught: CommitStageError | None = None
    try:
        apply_retro_plan(
            p_sb, a_sb, forge=fail_forge, config=h._load_config(),
            cwd=str(partner_dir), env={**os.environ, "XXN_LOOP_HOME": str(h.loop_home), "XXN_LOOP_SESSION_ROOT": str(partner_dir)},
        )
    except CommitStageError as exc:
        caught = exc
    assert caught is not None and caught.exit_code == 4, f"expected CommitStageError rc=4, got {caught}"
    assert caught.details.get("failed_item_id") == "R-NEW"
    # Verify remaining batch item (R-ENG) was aborted (only 1 issue created, NOT 2)
    h.forge.reload()
    post_issues_count = len((h.forge.data.get("repos") or {}).get(REPO, {}).get("issues", {}))
    assert post_issues_count == pre_issues_count + 1, "remaining batch item must abort on Stage B rc=4"


def scenario_req7_retro_3(h: Harness) -> None:
    """REQ7-RETRO-3: Multi-source outbound mandatory redaction hard blocker (rc=2) & invalid redact.yaml fail-closed."""
    repo_a = "team/api"
    repo_b = "team/web"
    h.update_config(repos=[repo_a, repo_b])
    forge = h.forge
    iss_a = forge.create_issue(repo=repo_a, title="门店账单核心导出", body="init", assignee=OWNER, labels=["loop"])
    iss_b = forge.create_issue(repo=repo_b, title="收银台看板", body="init", assignee=OWNER, labels=["loop"])
    ref_a, ref_b = iss_a["ref"], iss_b["ref"]
    for ref, rp, grp in ((ref_a, repo_a, "账单告警群"), (ref_b, repo_b, "收银值班群")):
        _add_rec(forge, ref, {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-06T00:00:00Z", "owner": OWNER, "source": "用户", "repos": [rp],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        })
        _add_rec(forge, ref, {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": ["intake"],
            "at": "2026-12-06T00:05:00Z", "version": 1, "follow_group": grp,
            "stages": [{"id": "3.1", "title": "交付", "status": "待做", "repo": rp}],
        })

    dir_a = _init_git_repo(h.dir / "repo-a", repo_a)
    dir_b = _init_git_repo(h.dir / "repo-b", repo_b)
    (dir_a / ".xxn-loop").mkdir()
    (dir_b / ".xxn-loop").mkdir()
    (dir_a / ".xxn-loop" / "redact.yaml").write_text("v: 1\nterms:\n  - 核心密词A\n", encoding="utf-8")
    (dir_b / ".xxn-loop" / "redact.yaml").write_text("v: 1\nterms:\n  - 前端密词B\n", encoding="utf-8")
    (h.loop_home / "redact.yaml").write_text("v: 1\ndomains:\n  - pay.corp.local\n", encoding="utf-8")

    partner_dir = h._resolve_target_cwd(ROLE_PARTNER, None)
    env_partner = {"XXN_LOOP_SESSION_ROOT": str(partner_dir)}

    # 1) Multi-source `loop retro redact` redacts 6 categories + multi-repo redact.yaml + secrets/paths/fenced code
    raw_draft = h.files / "raw_outbound.md"
    raw_draft.write_text(
        "来源 team/api 与 门店账单核心导出（账单告警群 / 收银值班群），涉及 核心密词A、前端密词B、pay.corp.local、\n"
        "token ghp_1234567890abcdefghijklmnop1234567890 和 /Users/alice/work/secret.py\n"
        "```python\nsecret_biz_calc(42)\n```\n",
        encoding="utf-8",
    )
    p_red = _run_retro_cli(
        h,
        [
            "retro", "redact", "--file", str(raw_draft),
            "--issue", ref_a, "--issue", ref_b,
            "--repo-dir", str(dir_a), "--repo-dir", str(dir_b), "--json",
        ],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-3:redact-union",
    )
    assert p_red.returncode == 0, f"redact union failed: {p_red.stderr}"
    red_out = json.loads(p_red.stdout)
    for secret in ("team/api", "门店账单核心导出", "账单告警群", "收银值班群", "核心密词A", "前端密词B", "pay.corp.local", "ghp_", "/Users/alice", "secret_biz_calc"):
        assert secret not in red_out["redacted_text"], f"failed to redact {secret!r}"
    assert red_out["ok"] is True

    # 2) Residual leaks (`redact --check` -> rc=2): auto vocab, repo_b redact.yaml, bare SQL (incl. H1 apostrophe + ';'), inline code
    for tag, leaky_text in (
        ("vocab", "通用说明但漏了 门店账单核心导出"),
        ("repo_b_yaml", "通用说明但漏了 前端密词B"),
        ("sql_h1", "We select the repo's branch.\nSELECT 'a;b' FROM \"订单表\" WHERE status = 'open'"),
        ("inline_code", "调用了 `orderSvc.calcTax(userId)` 造成错误"),
    ):
        lf = h.files / f"leak_{tag}.md"
        lf.write_text(leaky_text, encoding="utf-8")
        p_chk = _run_retro_cli(
            h,
            [
                "retro", "redact", "--file", str(lf),
                "--issue", ref_a, "--issue", ref_b,
                "--repo-dir", str(dir_a), "--repo-dir", str(dir_b), "--check", "--json",
            ],
            cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step=f"REQ7-RETRO-3:check-{tag}",
        )
        assert p_chk.returncode == 2, f"[{tag}] expected rc=2, got {p_chk.returncode}: {p_chk.stdout} {p_chk.stderr}"
        assert json.loads(p_chk.stdout)["ok"] is False

    # 3) `loop retro apply` with sibling personal config + Loop item leaking in counterexample_summary -> rc=2 & 0 writes!
    item_hints = {
        "id": "R-H", "metric_evidence": "reopen=1", "root_cause_category": "个人规范与偏好",
        "fix_layer": "文档/提示词", "why_not_hardened": "提示", "destination": "个人",
        "delivery_mode": "update_personal_config", "proposal": "写提示",
        "target": {"file": "hints.md"}, "content": "# 提示\n先校验。\n",
    }
    item_loop_leak = {
        "id": "R-L", "metric_evidence": "noncompliance=2", "root_cause_category": "Loop 本身",
        "fix_layer": "文档/提示词", "why_not_hardened": "提示", "destination": "Loop",
        "delivery_mode": "issue", "proposal": "补充反例",
        "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
        "outbound_title": "通用流程建议",
        "outbound_body": "干净正文内容",
        "counterexample_summary": "某次在 前端密词B 流程漏校验",
    }
    leak_env_sha = compute_outbound_envelope_sha256(item_loop_leak, [ref_a, ref_b])
    p_lk, a_lk = _make_plan_and_approval(
        "p3-leak", [ref_a, ref_b], [item_hints, item_loop_leak],
        [
            {"id": "R-H", "approved": True},
            {"id": "R-L", "approved": True, "user_reviewed_redacted": True, "reviewed_redacted_sha256": leak_env_sha},
        ],
    )
    pf_lk = h.files / "p3_leak_plan.json"
    af_lk = h.files / "p3_leak_app.json"
    pf_lk.write_text(json.dumps(p_lk, ensure_ascii=False), encoding="utf-8")
    af_lk.write_text(json.dumps(a_lk, ensure_ascii=False), encoding="utf-8")

    # (a) Missing second repo dir OR missing second --issue -> fail-closed rc=1, 0 writes
    p_miss_repo = _run_retro_cli(
        h,
        ["retro", "apply", "--plan", str(pf_lk), "--approval", str(af_lk), "--issue", ref_a, "--issue", ref_b, "--repo-dir", str(dir_a)],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-3:missing-repo-b",
    )
    assert p_miss_repo.returncode == 1
    p_miss_iss = _run_retro_cli(
        h,
        ["retro", "apply", "--plan", str(pf_lk), "--approval", str(af_lk), "--issue", ref_a, "--repo-dir", str(dir_a), "--repo-dir", str(dir_b)],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-3:missing-issue-b",
    )
    assert p_miss_iss.returncode == 1

    # (b) Complete bindings -> counterexample_summary leak hits repo_b redact.yaml -> rc=2 & 0 writes (hints.md NOT created!)
    p_blk = _run_retro_cli(
        h,
        [
            "retro", "apply", "--plan", str(pf_lk), "--approval", str(af_lk),
            "--issue", ref_a, "--issue", ref_b, "--repo-dir", str(dir_a), "--repo-dir", str(dir_b), "--json",
        ],
        cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step="REQ7-RETRO-3:apply-rc2-all-or-nothing",
    )
    assert p_blk.returncode == 2, f"expected rc=2 redaction block, got {p_blk.returncode}: {p_blk.stderr}"
    assert not (h.loop_home / "hints.md").exists()

    # 4) Malformed redact.yaml (unknown key `allowlist`, duplicate key, zero-width regex `.*` / `(?=example)`) -> fail-closed rc=1
    clean_f = h.files / "clean.md"
    clean_f.write_text("干净正文", encoding="utf-8")
    for tag, bad_yaml in (
        ("allowlist", "v: 1\nallowlist:\n  - bypass\n"),
        ("dup_key", "v: 1\nterms:\n  - a\nterms:\n  - b\n"),
        ("empty_regex", "v: 1\nregex:\n  - '.*'\n"),
        ("lookahead_regex", "v: 1\nregex:\n  - '(?=example)'\n"),
    ):
        bf = h.files / f"bad_redact_{tag}.yaml"
        bf.write_text(bad_yaml, encoding="utf-8")
        pb = _run_retro_cli(
            h, ["retro", "redact", "--file", str(clean_f), "--redact-config", str(bf), "--check"],
            cwd=partner_dir, env_extra=env_partner, expect_readonly=True, step=f"REQ7-RETRO-3:bad-yaml-{tag}",
        )
        assert pb.returncode == 1, f"[{tag}] invalid redact.yaml must fail closed with rc=1, got {pb.returncode}"


REQ7_RETRO_SCENARIOS = [
    (
        "REQ7-RETRO-1",
        "5.11 四维复盘指标精确计算（排作废、checks vs CI、阶段5逃逸、人工等待并集、巡检有效率、宿主覆盖分母/未提供）与 retro validate",
        scenario_req7_retro_1,
    ),
    (
        "REQ7-RETRO-2",
        "5.11 三去向分项勾选防越权、指纹防篡改、branch_pr/new_loop_demand（含 Stage B rc=4 与 next 校验）及复盘 cd 逃逸双层拦截",
        scenario_req7_retro_2,
    ),
    (
        "REQ7-RETRO-3",
        "5.11 多仓强绑定出仓强制脱敏并集、漏仓/漏单阻断、残余词/SQL/代码/反例摘要 rc=2 整批零写入与非法 redact.yaml 拒收",
        scenario_req7_retro_3,
    ),
]
