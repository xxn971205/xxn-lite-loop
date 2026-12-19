"""v4.0.0 core black-box contract scenarios (V4-CLAIM-1, V4-BOOTSTRAP-1; PR-1.5+).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from gate.scenarios.run_scenarios import (
    FULL_DESIGN_MD,
    REPO,
    ROLE_PARTNER,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _receipt_fix_md,
    _run_md,
)

SEC_REPO = "xiet0104/web"

MULTI_REPO_DESIGN_MD = f"""# 双仓 ADE Worktree 测试需求

## 需求目标
验证 v4.0.0 原生 worktree 认领、多仓协作与 D4 收尾释放闭环。

## 范围
### 做
- 双仓原生 linked worktree 认领与交付
### 不做
- 无

## 验收标准
- AC-1 仅最新根认领可开 PR 与交回执，收尾保留 ADE worktree 并输出脏文件与未推送提醒

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | ADE 双仓认领收尾 | 认领、并发覆盖、join、交回、收尾 | 全链路通过 | 场景 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 交付双仓改动 | 判定1 | {REPO} |

## 涉及仓库
- 主仓：{REPO}
- 协作仓：{SEC_REPO}
"""


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_offline_repo(root: Path, name: str, *, remote_url: str, baseline_branch: str) -> tuple[Path, Path]:
    bare = root / f"{name}.bare.git"
    bare.mkdir(parents=True, exist_ok=True)
    _git(bare, "init", "--bare", "-b", "main")

    main_repo = root / f"{name}-main"
    main_repo.mkdir(parents=True, exist_ok=True)
    _git(main_repo, "init", "-b", "main")
    (main_repo / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    _git(main_repo, "add", "README.md")
    _git(main_repo, "commit", "-m", "init")
    _git(main_repo, "remote", "add", "origin", remote_url)
    _git(main_repo, "config", f"url.{bare.as_uri()}.insteadOf", remote_url)
    _git(main_repo, "push", "origin", "HEAD:refs/heads/main", f"HEAD:refs/heads/{baseline_branch}")
    return main_repo, bare


def scenario_v4_claim_1(h: Harness) -> None:
    """V4-CLAIM-1: ADE 原生 worktree（含 detached HEAD）多仓 --join、双会话竞态覆盖、已认领拒管理命令、D4 释放与 close worktree_warnings 闭环"""
    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg["repos"] = [REPO, SEC_REPO]
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    intake_md = (
        f"---\nsource: 用户\nrepos:\n  - {REPO}\n  - {SEC_REPO}\n---\n"
        + MULTI_REPO_DESIGN_MD
    )
    iss = h.new_issue("V4-CLAIM-1-ADE双仓与D4收尾", design_body=intake_md, with_design_record=False)
    d_res = h.record_design(iss, MULTI_REPO_DESIGN_MD)
    assert d_res["missing"] == [], d_res
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "双仓交付", ["交付完成"])],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    fq_brief = b31["fq_key"]
    baseline = b31["baseline_branch"]
    branch = b31["branch"]
    assert b31["repos"] == [REPO, SEC_REPO], b31
    assert b31["claim_command"] == f"loop claim --brief {fq_brief}", b31
    assert f"git push origin HEAD:refs/heads/{branch}" in b31["brief"], b31["brief"]
    assert "--join" in b31["brief"], b31["brief"]

    # Prepare offline Git repos & ADE native linked worktrees (including detached HEAD!)
    git_root = h.dir / "ade-git"
    main_a, _ = _init_offline_repo(
        git_root, "demo", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
    )
    main_b, _ = _init_offline_repo(
        git_root, "web", remote_url=f"https://github.com/{SEC_REPO}.git", baseline_branch=baseline
    )
    wt_a1 = git_root / "wt-a1-detached"
    wt_a2 = git_root / "wt-a2-branch"
    wt_b = git_root / "wt-b-detached"
    _git(main_a, "worktree", "add", "--detach", str(wt_a1), "HEAD")
    _git(main_a, "worktree", "add", "-b", "ade/custom-local", str(wt_a2), "HEAD")
    _git(main_b, "worktree", "add", "--detach", str(wt_b), "HEAD")

    # 1) Dual-session claim supersede: wt_a1 (detached) claims seq=1, then wt_a2 claims seq=2
    c1 = json.loads(h.cli("claim", "--brief", fq_brief, "--json", real_cwd=wt_a1).stdout)
    assert c1["claim_id"] == "claim:3.1#1:1" and c1["mode"] == "worktree", c1
    c2 = json.loads(h.cli("claim", "--brief", fq_brief, "--json", real_cwd=wt_a2).stdout)
    assert c2["claim_id"] == "claim:3.1#1:2" and c2["mode"] == "worktree", c2

    # Stale claim wt_a1 CANNOT create PR
    h.cli("pr", "create", "--brief", fq_brief, "--title", "stale pr", real_cwd=wt_a1, expect_ok=False)

    # 2) Multi-repo --join on secondary repo wt_b (detached): joins seq=2, CANNOT create PR
    c3 = json.loads(
        h.cli("claim", "--brief", fq_brief, "--join", c2["fq_claim_id"], "--json", real_cwd=wt_b).stdout
    )
    assert c3["claim_id"] == "claim:3.1#1:3" and c3["parent_claim"] == c2["claim_id"], c3
    h.cli("pr", "create", "--brief", fq_brief, "--title", "join pr", real_cwd=wt_b, expect_ok=False)

    # 3) Claimed worktree CANNOT run management commands
    h.cli("close", "--issue", iss, "--result", "放弃", "--reason", "越权尝试", real_cwd=wt_a2, expect_ok=False)

    # 4) Active root wt_a2 commits, pushes via refspec, creates PR, and submits receipt (leave session unstopped yet!)
    (wt_a2 / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(wt_a2, "add", "feature.py")
    _git(wt_a2, "commit", "-m", "feat: deliver 3.1")
    _git(wt_a2, "push", "origin", f"HEAD:refs/heads/{branch}")
    pr_out = json.loads(
        h.cli("pr", "create", "--brief", fq_brief, "--title", "deliver 3.1", "--json", real_cwd=wt_a2).stdout
    )
    assert pr_out["status"] == "新创建" and pr_out["repo"] == REPO, pr_out
    h.forge.reload()
    h.forge.set_pr(
        iss,
        "3.1#1",
        pr_id=pr_out["pr"],
        head=pr_out["head"],
        repo=REPO,
        head_branch=branch,
        base_branch=baseline,
        required_ci={"build": "pass", "test": "pass"},
    )
    h.submit_receipt(fq_brief, _receipt_done_md(), real_cwd=wt_a2, auto_stop=False, prepare_pr=False)

    # Leave an unpushed local commit + dirty untracked file in wt_a2 BEFORE reconcile/stop/close
    (wt_a2 / "extra.py").write_text("EXTRA = 2\n", encoding="utf-8")
    _git(wt_a2, "add", "extra.py")
    _git(wt_a2, "commit", "-m", "wip: unpushed local commit")
    (wt_a2 / "scratch.tmp").write_text("dirty\n", encoding="utf-8")

    # 5) D4.4: Reconcile before stop MUST pass worktrees (only warnings, NEVER mismatch!)
    rec_out = json.loads(h.cli("reconcile", "--issue", iss, cwd_role=ROLE_PARTNER).stdout)
    rep = rec_out["issues"][0]
    assert rep["ok"] is True and rep["checks"]["worktrees"] == "pass", rep
    warn_codes = {w["code"] for w in rep.get("warnings", [])}
    assert {"dirty_worktree", "unpushed_commits"}.issubset(warn_codes), rep

    # 6) Scheduler stops 3.1#1 (trusted host confirms exited -> deletes markers, keeps index with released_at!)
    stop_res = h.stop_delivered(fq_brief)
    assert stop_res["stopped"] is True, stop_res
    assert not Path(c2["marker_path"]).exists(), "trusted stop must remove wt_a2 marker"
    assert not Path(c3["marker_path"]).exists(), "trusted stop must remove wt_b marker"
    assert not (Path(c1["marker_path"]).exists()), "trusted stop must remove wt_a1 marker"
    idx2 = json.loads(Path(c2["index_path"]).read_text(encoding="utf-8"))
    assert idx2.get("released_at"), f"index must stay retained with released_at until loop:已结束: {idx2}"

    # 7) Merge PR and complete close -> close_issue -> label_done (ADE worktree stays on disk, NOT blocked!)
    h.drain_merge_auto_confirm(iss, "3.1", 1)
    out_close = h.next(iss)
    close_res = h.execute_action(out_close["actions"][0])
    assert close_res["status"] == "新记", close_res
    assert {"dirty_worktree", "unpushed_commits"}.issubset(
        {w["code"] for w in close_res.get("worktree_warnings", [])}
    ), close_res

    # Drain close_issue and label_done
    step_outputs: list[dict[str, Any]] = []
    for _ in range(4):
        nxt = h.next(iss)
        if not nxt["actions"]:
            break
        step_outputs.append(h.execute_action(nxt["actions"][0]))
    label_done_out = next((o for o in step_outputs if o.get("step") == "label_done"), None)
    assert label_done_out is not None and label_done_out["status"] == "新记", step_outputs
    done_warn_codes = {w["code"] for w in label_done_out.get("worktree_warnings", [])}
    assert {"dirty_worktree", "unpushed_commits"}.issubset(done_warn_codes), label_done_out
    assert wt_a2.is_dir(), "ADE worktree directory must remain intact on disk"
    assert not Path(c2["index_path"]).exists(), "released claim index must be cleaned after loop:已结束"


def _assert_wakeup_contract(
    payload: dict[str, Any],
    *,
    sched_needed: bool,
    patrol_needed: bool,
    sched_model: str | None,
    patrol_model: str | None,
    sched_candidates: list[dict[str, str]] | None = None,
    patrol_candidates: list[dict[str, str]] | None = None,
) -> None:
    wakeup = payload.get("wakeup")
    assert isinstance(wakeup, dict) and set(wakeup) == {"scheduler", "patrol"}, payload
    base_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
    for role, needed, model, cands in (
        ("scheduler", sched_needed, sched_model, sched_candidates),
        ("patrol", patrol_needed, patrol_model, patrol_candidates),
    ):
        sig = wakeup[role]
        expected_fields = base_fields | {"model_candidates"} if cands is not None else base_fields
        assert isinstance(sig, dict) and set(sig) == expected_fields, (role, sig)
        assert sig["needed"] is needed, (role, sig)
        assert sig["model"] == model, (role, model, sig)
        if cands is not None:
            assert sig["model_candidates"] == cands, (role, cands, sig)
        if needed:
            for key in ("reason", "title", "run_dir", "first_message"):
                assert isinstance(sig[key], str) and sig[key].strip(), (role, key, sig)
        else:
            assert sig["reason"] == "", (role, sig)
            for key in ("title", "run_dir", "first_message"):
                assert sig[key] is None, (role, key, sig)


def _write_tmp(root: Path, name: str, content: str) -> Path:
    path = root / name
    path.write_text(content, encoding="utf-8")
    return path


def scenario_v4_bootstrap_1(h: Harness) -> None:
    """V4-BOOTSTRAP-1: 三层自举闭环（空闲初始态 -> 零兜底模型负对照 -> 显式模型正对照 -> 搭档命令 wakeup 与复盘重放 -> 活跃复用 -> 全局空闲退场）"""
    h.forge.save()
    # 1) Idle initial state: help --json reports needed=False, next idle=True, patrol should_stop=True, no role_models
    help_idle = json.loads(h.cli("help", "--json", cwd_role=ROLE_PARTNER).stdout)
    _assert_wakeup_contract(
        help_idle,
        sched_needed=False,
        patrol_needed=False,
        sched_model=None,
        patrol_model=None,
    )
    nxt_idle = h.next()
    assert nxt_idle["idle"] is True and nxt_idle["patrol_needed"] is False, nxt_idle
    assert "role_models" not in nxt_idle, nxt_idle
    pat_idle = h.patrol()
    assert pat_idle["patrol_should_stop"] is True, pat_idle
    assert "role_models" not in pat_idle, pat_idle

    h.set_preferences(
        models={
            "stage": ["only-stage-1", "only-stage-2"],
            "intake": [{"model": "only-intake", "use": "承接"}],
            "delivery": ["only-delivery-1", "only-delivery-2"],
        }
    )
    new_file = _write_tmp(h.dir, "v4-bootstrap-new.md", "---\nsource: 用户\n---\n验证 D5 三层自举闭环\n")
    new_out = json.loads(
        h.cli("new", "--repo", REPO, "--title", "V4-BOOTSTRAP-1-三层自举", "--file", str(new_file), cwd_role=ROLE_PARTNER).stdout
    )
    iss = new_out["issue"]
    _assert_wakeup_contract(
        new_out,
        sched_needed=True,
        patrol_needed=True,
        sched_model=None,
        patrol_model=None,
    )
    des_file = _write_tmp(h.dir, "v4-bootstrap-design.md", FULL_DESIGN_MD)
    des_out = json.loads(
        h.cli("design", "--issue", iss, "--file", str(des_file), cwd_role=ROLE_PARTNER).stdout
    )
    assert des_out["missing"] == [], des_out
    _assert_wakeup_contract(
        des_out,
        sched_needed=True,
        patrol_needed=True,
        sched_model=None,
        patrol_model=None,
    )

    # 3) Positive control: explicit models.scheduler & models.patrol -> echoed faithfully across partner write commands
    h.set_preferences(
        models={
            "stage": "only-stage-model",
            "scheduler": "sched-model-v4",
            "patrol": "patrol-model-v4",
        }
    )
    plan_file = _write_tmp(
        h.dir,
        "v4-bootstrap-plan.md",
        _plan_md(
            1,
            [("3.1", "验证自举", ["完成"])],
            gates={"进入阶段交付": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
    )
    rec_new = json.loads(
        h.cli("record", "plan", "--issue", iss, "--file", str(plan_file), "--json", cwd_role=ROLE_PARTNER).stdout
    )
    assert rec_new["status"] == "新记", rec_new
    _assert_wakeup_contract(
        rec_new,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )
    # Replay of same record -> status="已存在" MUST STILL emit needed=True (re-wakeup allowed)
    rec_dup = json.loads(
        h.cli("record", "plan", "--issue", iss, "--file", str(plan_file), "--json", cwd_role=ROLE_PARTNER).stdout
    )
    assert rec_dup["status"] == "已存在", rec_dup
    _assert_wakeup_contract(
        rec_dup,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )

    run_file = _write_tmp(h.dir, "v4-bootstrap-run.md", _run_md("on"))
    rec_run = json.loads(
        h.cli("record", "run", "--issue", iss, "--file", str(run_file), "--json", cwd_role=ROLE_PARTNER).stdout
    )
    assert rec_run["status"] == "新记", rec_run
    _assert_wakeup_contract(
        rec_run,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )

    # ask-downgrade + void --json also expose wakeup
    dg_out = json.loads(
        h.cli("ask-downgrade", "--issue", iss, "--to", "直行", cwd_role=ROLE_PARTNER).stdout
    )
    _assert_wakeup_contract(
        dg_out,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )
    ask_cid = int(str(dg_out["url"]).rsplit("#issuecomment-", 1)[-1])
    void_out = json.loads(
        h.cli(
            "void",
            "--issue",
            iss,
            "--comment",
            str(ask_cid),
            "--reason",
            "演练作废并验证 wakeup",
            "--json",
            cwd_role=ROLE_PARTNER,
        ).stdout
    )
    assert void_out["status"] == "新记", void_out
    _assert_wakeup_contract(
        void_out,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )

    # 4) Active reuse phase: help --json reports needed=True, next idle=False, patrol should_stop=False
    help_active = json.loads(h.cli("help", "--json", cwd_role=ROLE_PARTNER).stdout)
    _assert_wakeup_contract(
        help_active,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-model-v4",
        patrol_model="patrol-model-v4",
    )
    assert "model_candidates" in help_active["wakeup"]["scheduler"]["first_message"], help_active

    sched_pool = [{"model": "sched-pool-1", "use": "复杂卡点调度"}, {"model": "sched-pool-2"}]
    patrol_pool = [{"model": "patrol-pool-1", "use": "常规巡检"}]
    h.set_preferences(
        models={
            "stage": ["only-stage-1", "only-stage-2"],
            "scheduler": [{"model": "sched-pool-1", "use": "复杂卡点调度"}, "sched-pool-2"],
            "patrol": [{"model": "patrol-pool-1", "use": "常规巡检"}],
        }
    )
    help_pool_active = json.loads(h.cli("help", "--json", cwd_role=ROLE_PARTNER).stdout)
    _assert_wakeup_contract(
        help_pool_active,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-pool-1",
        patrol_model="patrol-pool-1",
        sched_candidates=sched_pool,
        patrol_candidates=patrol_pool,
    )
    nxt_active = h.next()
    assert nxt_active["idle"] is False and nxt_active["patrol_needed"] is True, nxt_active
    assert "role_models" not in nxt_active, nxt_active
    pat_active = h.patrol()
    assert pat_active["patrol_should_stop"] is False, pat_active
    assert "role_models" not in pat_active, pat_active

    close_out = json.loads(
        h.cli("close", "--issue", iss, "--result", "放弃", "--reason", "三层自举收尾验证", cwd_role=ROLE_PARTNER).stdout
    )
    assert close_out["status"] == "新记", close_out
    _assert_wakeup_contract(
        close_out,
        sched_needed=True,
        patrol_needed=True,
        sched_model="sched-pool-1",
        patrol_model="patrol-pool-1",
        sched_candidates=sched_pool,
        patrol_candidates=patrol_pool,
    )
    for _ in range(4):
        nxt_step = h.next(iss)
        if not nxt_step["actions"]:
            break
        step_res = h.execute_action(nxt_step["actions"][0])
        assert "wakeup" not in step_res, f"scheduler --action must not emit partner wakeup: {step_res}"

    nxt_done = h.next()
    assert nxt_done["idle"] is True and nxt_done["patrol_needed"] is False, nxt_done
    assert "role_models" not in nxt_done, nxt_done
    pat_done = h.patrol()
    assert pat_done["patrol_should_stop"] is True, pat_done
    assert "role_models" not in pat_done, pat_done
    help_done = json.loads(h.cli("help", "--json", cwd_role=ROLE_PARTNER).stdout)
    _assert_wakeup_contract(
        help_done,
        sched_needed=False,
        patrol_needed=False,
        sched_model="sched-pool-1",
        patrol_model="patrol-pool-1",
        sched_candidates=sched_pool,
        patrol_candidates=patrol_pool,
    )


def scenario_v4_mainline_1(h: Harness) -> None:
    """V4-MAINLINE-1: D1-A 主干合入实证门禁（同意未落盘阻断 close:完成 -> 主干 Squash 落盘并删基线 -> 不可变 target_ref 核验通过并完成收尾）"""
    h.require_mainline_evidence = True
    anchor_sha = "1" * 40
    src_head_sha = "2" * 40
    stage_landed_sha = "3" * 40
    mainline_landed_sha = "4" * 40

    iss = h.new_issue("V4-MAINLINE-1-主干合入实证与删基线收尾", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "实现导出", ["导出通过"]), ("5", "上线准备", ["发布前核对"])],
            gates={"进入阶段交付": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # Open 3.1, prepare squash-merged stage PR with distinct source head vs actual landed SHA
    b31 = h.drain_auto_open(iss)
    baseline = b31["baseline_branch"]

    def _seed_repo_baseline() -> None:
        h.forge.reload()
        repo_obj = h.forge.data["repos"][REPO]
        repo_obj["default_branch"] = "main"
        repo_obj["mainline_enforced"] = True
        repo_obj["branch_heads"] = {"main": anchor_sha, baseline: anchor_sha}
        repo_obj["ancestry"] = {stage_landed_sha: [anchor_sha]}
        repo_obj["baselines"] = {
            baseline: {
                "tip": stage_landed_sha,
                "commits": [{"sha": stage_landed_sha, "via_pr": True, "base_branch": baseline}],
                "require_anchor": True,
            }
        }
        repo_obj["issues"][iss.rsplit("#", 1)[1]]["baseline_anchors"] = {REPO: anchor_sha}
        h.forge.save()

    _seed_repo_baseline()
    h.forge.set_pr(
        iss,
        "3.1#1",
        pr_id=f"{REPO}#31",
        repo=REPO,
        head=src_head_sha,
        head_branch=b31["branch"],
        base_branch=baseline,
        state="open",
        required_ci={"build": "pass", "test": "pass"},
        squash=True,
        squash_commit_sha=stage_landed_sha,
        landed_sha=stage_landed_sha,
        baseline_tip_sha=stage_landed_sha,
    )
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # Complete stage 5 and record human approval for 合并主分支
    b5 = h.execute_action(h.next(iss)["actions"][0])
    assert b5["key"] == "brief:5#1", b5
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])
    act_ask = h.next(iss)["actions"][0]
    assert act_ask["type"] == "记待您确认并敲搭档" and act_ask["topic"] == "合并主分支", act_ask
    ak5 = h.execute_action(act_ask)["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak5], cwd_role=ROLE_PARTNER)

    # Before mainline landing: next MUST wait on 搭档 (NO close:完成), direct close --result 完成 MUST fail rc=1
    nxt_unlanded = h.next(iss)
    assert nxt_unlanded["actions"] == [], nxt_unlanded
    assert any(w.get("on") == "搭档" and "合并主分支" in str(w.get("why", "")) for w in nxt_unlanded["waiting"]), nxt_unlanded
    bad_close = h.cli("close", "--issue", iss, "--result", "完成", "--reason", "未合主干偷跑", cwd_role=ROLE_PARTNER, expect_ok=False)
    assert bad_close.returncode == 1, bad_close.returncode

    # Land baseline onto main via same-repo Squash PR AND delete the baseline branch!
    # Do NOT hardcode `after_comment_id` here so real timestamp/causal derivation is exercised end-to-end.
    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["branch_heads"].pop(baseline, None)
    repo_obj["branch_heads"]["main"] = mainline_landed_sha
    repo_obj["default_branch_head"] = mainline_landed_sha
    repo_obj["default_branch_commits"] = [anchor_sha, mainline_landed_sha]
    repo_obj["ancestry"][mainline_landed_sha] = [anchor_sha]
    repo_obj["baselines"][baseline]["deleted"] = True
    repo_obj["baselines"][baseline]["deleted_tip"] = stage_landed_sha
    from xxn_lite_loop.forge import now_iso

    repo_obj.setdefault("extra_prs", []).append(
        {
            "repo": REPO,
            "pr": f"{REPO}#99",
            "head": stage_landed_sha,
            "head_branch": baseline,
            "base_branch": "main",
            "same_repo": True,
            "state": "merged",
            "merged": True,
            "squash": True,
            "merge_commit_sha": mainline_landed_sha,
            "landed_sha": mainline_landed_sha,
            "merged_at": now_iso(),
        }
    )
    h.forge.save()

    # Now next emits close:完成 -> stepwise close -> label_done (reconciles deleted baseline via target_ref!)
    nxt_landed = h.next(iss)
    assert len(nxt_landed["actions"]) == 1 and nxt_landed["actions"][0]["type"] == "记收尾", nxt_landed
    assert nxt_landed["actions"][0]["result"] == "完成", nxt_landed
    h.execute_action(nxt_landed["actions"][0])

    for _ in range(3):
        nxt_step = h.next(iss)
        if not nxt_step["actions"]:
            break
        h.execute_action(nxt_step["actions"][0])

    final_iss = h.issue_data(iss)
    assert final_iss["state"] == "closed", final_iss
    assert "loop:已结束" in final_iss.get("labels", []), final_iss
    h.check_final(iss)


def scenario_v4_mainline_merge_1(h: Harness) -> None:
    """PR 3B: 提问/确认快照强一致 -> 受控 `loop merge --mainline` 建 PR 待 CI (rc=3) -> 强制 CI 绿后 Squash 合入并删基线 -> 完成收尾。"""
    h.require_mainline_evidence = True
    anchor_sha = "1" * 40
    src_head_sha = "2" * 40
    stage_landed_sha = "3" * 40

    # Lock repo merge strategy to squash in config
    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg.setdefault("repos_config", {})[REPO] = {"merge_method": "squash", "allow_mainline_merge": True}
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    iss = h.new_issue("V4-MAINLINE-MERGE-1-受控主干合并闭环", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "实现核心功能"), ("5", "上线准备")],
            gates={"进入阶段交付": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b31 = h.drain_auto_open(iss)
    baseline = b31["baseline_branch"]

    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["default_branch"] = "main"
    repo_obj["mainline_enforced"] = True
    repo_obj["auto_delete_head_branch"] = True
    repo_obj["mainline_pr_required_ci"] = {"build": "pending"}
    repo_obj["branch_heads"] = {"main": anchor_sha, baseline: stage_landed_sha}
    repo_obj["ancestry"] = {stage_landed_sha: [anchor_sha]}
    repo_obj["baselines"] = {
        baseline: {
            "tip": stage_landed_sha,
            "commits": [{"sha": stage_landed_sha, "via_pr": True, "base_branch": baseline}],
            "require_anchor": True,
        }
    }
    repo_obj["issues"][iss.rsplit("#", 1)[1]]["baseline_anchors"] = {REPO: anchor_sha}
    h.forge.save()

    h.forge.set_pr(
        iss,
        "3.1#1",
        pr_id=f"{REPO}#31",
        repo=REPO,
        head=src_head_sha,
        head_branch=b31["branch"],
        base_branch=baseline,
        state="open",
        required_ci={"build": "pass", "test": "pass"},
        squash=True,
        squash_commit_sha=stage_landed_sha,
        landed_sha=stage_landed_sha,
        baseline_tip_sha=stage_landed_sha,
    )
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    b5 = h.execute_action(h.next(iss)["actions"][0])
    assert b5["key"] == "brief:5#1", b5
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])

    act_ask = h.next(iss)["actions"][0]
    assert act_ask["type"] == "记待您确认并敲搭档" and act_ask["topic"] == "合并主分支", act_ask
    assert act_ask.get("options") == [], act_ask
    expected_targets = {REPO: {"base_branch": "main", "head": stage_landed_sha}}
    assert act_ask.get("targets") == expected_targets, act_ask
    ak5 = h.execute_action(act_ask)["ask_key"]

    # Confirm with delegate_merge=True and exact matching targets snapshot
    confirm_payload = json.dumps(
        {
            "decision": "同意",
            "delegate_merge": True,
            "targets": expected_targets,
            "refs": [ak5],
            "answer": "同意并授权 Loop 按当前快照受控代合",
        },
        ensure_ascii=False,
    )
    h.record("confirm", iss, f"---\n{confirm_payload}\n---\n同意并授权受控代合", cwd_role=ROLE_PARTNER)

    # First `loop merge --mainline`: creates mainline PR, CI is pending -> rc=3 with completed_steps & recovery_cmd
    res_wait = h.cli(
        "merge", "--mainline", "--issue", iss, "--repo", REPO, "--json",
        cwd_role=ROLE_PARTNER, expect_ok=False,
    )
    assert res_wait.returncode == 3, (res_wait.returncode, res_wait.stdout, res_wait.stderr)
    wait_out = json.loads(res_wait.stdout)
    assert wait_out["status"] == "等待CI" and wait_out["merged"] is False, wait_out
    assert wait_out["completed_steps"] == ["create_mainline_pr"], wait_out
    pr_id = wait_out["pr"]
    assert pr_id and wait_out["recovery_cmd"], wait_out

    # Turn mainline PR CI green and retry with --pr
    h.forge.reload()
    for ep in h.forge.data["repos"][REPO].get("extra_prs") or []:
        if ep.get("pr") == pr_id:
            ep["required_ci"] = {"build": "pass", "test": "pass"}
    h.forge.save()

    res_merge = h.cli(
        "merge", "--mainline", "--issue", iss, "--repo", REPO, "--pr", pr_id, "--json",
        cwd_role=ROLE_PARTNER, expect_ok=True,
    )
    merge_out = json.loads(res_merge.stdout)
    assert merge_out["status"] == "已合并" and merge_out["merged"] is True, merge_out
    assert merge_out["delegated"] is True and merge_out["merge_method"] == "squash", merge_out
    assert merge_out["head"] == stage_landed_sha and len(merge_out["landed_sha"]) == 40, merge_out
    assert merge_out.get("witness_path") and isinstance(merge_out.get("wakeup"), dict), merge_out

    # Now next emits close:完成 -> stepwise close -> loop:已结束 -> indep_checker full audit!
    nxt_landed = h.next(iss)
    assert len(nxt_landed["actions"]) == 1 and nxt_landed["actions"][0]["type"] == "记收尾", nxt_landed
    assert nxt_landed["actions"][0]["result"] == "完成", nxt_landed
    h.execute_action(nxt_landed["actions"][0])
    for _ in range(3):
        nxt_step = h.next(iss)
        if not nxt_step["actions"]:
            break
        h.execute_action(nxt_step["actions"][0])

    final_iss = h.issue_data(iss)
    assert final_iss["state"] == "closed", final_iss
    assert "loop:已结束" in final_iss.get("labels", []), final_iss
    h.check_final(iss)


def scenario_v4_fast_lane_1(h: Harness) -> None:
    """Phase 5: 零 preferences.yaml 直行预设 + 无阶段 4 简报附 TE 全文 + 无阶段 5 mainline_merge 拒绝附题修复重问 + 受控代合 + close --all-steps 闭环。"""
    h.require_mainline_evidence = True
    anchor_sha = "1" * 40
    stage_src_sha = "2" * 40
    stage_landed_sha = "3" * 40
    fix_src_sha = "4" * 40
    fix_landed_sha = "5" * 40

    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg.setdefault("repos_config", {})[REPO] = {"merge_method": "squash", "allow_mainline_merge": True}
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    iss = h.new_issue("V4-FAST-LANE-1-直行预设与一键关单", with_design_record=True)

    # Minimal 直行 plan (omits gates/confirm/retro/prod_verify/mainline_merge -> auto-filled by TIER_PLAN_PRESETS["直行"])
    minimal_plan_md = (
        "---\n"
        "version: 1\n"
        "tier: 直行\n"
        "stages:\n"
        "  - id: '3.1'\n"
        "    name: 核心交付\n"
        "    task: 实现功能并逐条验证 TE\n"
        "    done_when:\n"
        "      - 'TE-1 实测通过'\n"
        "---\n"
        "直行单干活单元路线\n"
    )
    h.record("plan", iss, minimal_plan_md, cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1", b31
    assert "TE-1" in b31["brief"] and "当前路线不含阶段 4" in b31["brief"], b31["brief"]
    baseline = b31["baseline_branch"]

    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["default_branch"] = "main"
    repo_obj["mainline_enforced"] = True
    repo_obj["auto_delete_head_branch"] = True
    repo_obj["mainline_pr_required_ci"] = {"build": "pass", "test": "pass"}
    repo_obj["branch_heads"] = {"main": anchor_sha, baseline: stage_landed_sha}
    repo_obj["ancestry"] = {stage_landed_sha: [anchor_sha]}
    repo_obj["baselines"] = {
        baseline: {
            "tip": stage_landed_sha,
            "commits": [{"sha": stage_landed_sha, "via_pr": True, "base_branch": baseline}],
            "require_anchor": True,
        }
    }
    repo_obj["issues"][iss.rsplit("#", 1)[1]]["baseline_anchors"] = {REPO: anchor_sha}
    h.forge.save()

    h.forge.set_pr(
        iss, "3.1#1", pr_id=f"{REPO}#31", repo=REPO, head=stage_src_sha,
        head_branch=b31["branch"], base_branch=baseline, state="open",
        required_ci={"build": "pass", "test": "pending"},
        squash=True, squash_commit_sha=stage_landed_sha,
        landed_sha=stage_landed_sha, baseline_tip_sha=stage_landed_sha,
    )
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # Path 1: No stage 5, mainline_merge: true -> scheduler emits ask:合并主分支:mainline:p1:r1 with full targets
    act_r1 = h.next(iss)["actions"][0]
    assert act_r1["local_ask_key"] == "ask:合并主分支:mainline:p1:r1", act_r1
    assert act_r1["targets"] == {REPO: {"base_branch": "main", "head": stage_landed_sha}}, act_r1
    ak_r1 = h.execute_action(act_r1)["ask_key"]

    # Path 4 (no stage 4): User rejects r1 WITH attached problem -> triggers 3.修-B1
    reject_with_prob = json.dumps(
        {
            "decision": "拒绝",
            "refs": [ak_r1],
            "answer": "边界用例有缺陷，请修复后重问",
            "problems": [{"pid": "P1", "baseline": stage_landed_sha[:8], "repro": "边界空输入失败"}],
        },
        ensure_ascii=False,
    )
    h.record("confirm", iss, f"---\n{reject_with_prob}\n---\n拒绝并附 P1", cwd_role=ROLE_PARTNER)

    b_fix = h.execute_action(h.next(iss)["actions"][0])
    assert b_fix["key"] == "brief:3.修-B1#1", b_fix
    assert "TE-1" in b_fix["brief"], b_fix["brief"]

    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["branch_heads"][baseline] = fix_landed_sha
    repo_obj["ancestry"][fix_landed_sha] = [stage_landed_sha, anchor_sha]
    repo_obj["baselines"][baseline]["tip"] = fix_landed_sha
    repo_obj["baselines"][baseline]["commits"].append({"sha": fix_landed_sha, "via_pr": True, "base_branch": baseline})
    h.forge.save()

    h.forge.set_pr(
        iss, "3.修-B1#1", pr_id=f"{REPO}#32", repo=REPO, head=fix_src_sha,
        head_branch=b_fix["branch"], base_branch=baseline, state="open",
        required_ci={"build": "pass", "test": "pass"},
        squash=True, squash_commit_sha=fix_landed_sha,
        landed_sha=fix_landed_sha, baseline_tip_sha=fix_landed_sha,
    )
    h.submit_receipt(b_fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=b_fix["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    # Path 5 (no stage 4): Fix merged -> auto-emits ask:合并主分支:mainline:p1:r2 with updated baseline SHA!
    act_r2 = h.next(iss)["actions"][0]
    assert act_r2["local_ask_key"] == "ask:合并主分支:mainline:p1:r2", act_r2
    expected_r2_targets = {REPO: {"base_branch": "main", "head": fix_landed_sha}}
    assert act_r2["targets"] == expected_r2_targets, act_r2
    ak_r2 = h.execute_action(act_r2)["ask_key"]

    # Path 7: User approves r2 with delegate_merge=True -> controlled `loop merge --mainline` lands Squash PR
    approve_r2 = json.dumps(
        {
            "decision": "同意",
            "delegate_merge": True,
            "targets": expected_r2_targets,
            "refs": [ak_r2],
            "answer": "同意并授权受控代合",
        },
        ensure_ascii=False,
    )
    h.record("confirm", iss, f"---\n{approve_r2}\n---\n同意并授权代合", cwd_role=ROLE_PARTNER)

    # Before landing: waiting(on="搭档"), not close:完成
    nxt_unlanded = h.next(iss)
    assert nxt_unlanded["actions"] == [] and any(w.get("on") == "搭档" for w in nxt_unlanded["waiting"]), nxt_unlanded

    res_merge = h.cli(
        "merge", "--mainline", "--issue", iss, "--repo", REPO, "--json",
        cwd_role=ROLE_PARTNER, expect_ok=True,
    )
    merge_out = json.loads(res_merge.stdout)
    assert merge_out["merged"] is True and merge_out["merge_method"] == "squash", merge_out

    # D4.3: Single-lock `loop close --all-steps` finishes close_record -> close_issue -> label_done in one shot!
    res_close = h.cli(
        "close", "--issue", iss, "--result", "完成", "--reason", "直行交付与主干合并全部完成", "--all-steps", "--json",
        cwd_role=ROLE_PARTNER, expect_ok=True,
    )
    close_out = json.loads(res_close.stdout)
    assert close_out["ended"] is True and close_out["completed_steps"] == ["close_record", "close_issue", "label_done"], close_out
    assert close_out["wakeup"]["scheduler"]["needed"] is False, close_out

    final_iss = h.issue_data(iss)
    assert final_iss["state"] == "closed" and "loop:已结束" in final_iss.get("labels", []), final_iss
    h.check_final(iss)


def scenario_v4_fast_lane_2(h: Harness) -> None:
    """Phase 5 (B07 + D4.3): 含阶段 4 无阶段 5 mainline_merge 拒绝无附题 reask + 拒绝附题修复后先复测阶段 4 再重问 + retro=True 两段 close --all-steps。"""
    h.require_mainline_evidence = True
    anchor_sha = "a" * 40
    stage_src_sha = "b" * 40
    stage_landed_sha = "c" * 40
    fix_src_sha = "d" * 40
    fix_landed_sha = "e" * 40

    cfg = json.loads(h.config.read_text(encoding="utf-8"))
    cfg.setdefault("repos_config", {})[REPO] = {"merge_method": "squash", "allow_mainline_merge": True}
    h.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    iss = h.new_issue("V4-FAST-LANE-2-阶段4复测与复盘一键关单", with_design_record=True)
    plan_md = (
        "---\n"
        "version: 1\n"
        "tier: 直行\n"
        "stages:\n"
        "  - id: '3.1'\n"
        "    name: 核心交付\n"
        "    task: 核心开发\n"
        "    done_when: ['单测通过']\n"
        "  - id: '4'\n"
        "    name: 环境验证\n"
        "    task: 逐条验证 TE\n"
        "    done_when: ['TE 全部通过']\n"
        "retro: true\n"
        "mainline_merge: true\n"
        "---\n"
        "含阶段 4 且开启复盘的直行路线\n"
    )
    h.record("plan", iss, plan_md, cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1" and "测试期望（TE，当前路线不含阶段 4" not in b31["brief"], b31["brief"]
    baseline = b31["baseline_branch"]

    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["default_branch"] = "main"
    repo_obj["mainline_enforced"] = True
    repo_obj["auto_delete_head_branch"] = True
    repo_obj["mainline_pr_required_ci"] = {"build": "pass", "test": "pass"}
    repo_obj["branch_heads"] = {"main": anchor_sha, baseline: stage_landed_sha}
    repo_obj["ancestry"] = {stage_landed_sha: [anchor_sha]}
    repo_obj["baselines"] = {
        baseline: {
            "tip": stage_landed_sha,
            "commits": [{"sha": stage_landed_sha, "via_pr": True, "base_branch": baseline}],
            "require_anchor": True,
        }
    }
    repo_obj["issues"][iss.rsplit("#", 1)[1]]["baseline_anchors"] = {REPO: anchor_sha}
    h.forge.save()

    h.forge.set_pr(
        iss, "3.1#1", pr_id=f"{REPO}#41", repo=REPO, head=stage_src_sha,
        head_branch=b31["branch"], base_branch=baseline, state="open",
        required_ci={"build": "pass", "test": "pass"},
        squash=True, squash_commit_sha=stage_landed_sha,
        landed_sha=stage_landed_sha, baseline_tip_sha=stage_landed_sha,
    )
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    b4_1 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_1["key"] == "brief:4#1" and "测试期望（TE）：" in b4_1["brief"], b4_1["brief"]
    h.submit_receipt(b4_1["fq_key"], _receipt_done_md(result="通过"), workdir=b4_1["workdir"])

    # r1 -> user rejects WITHOUT problems -> waiting(on="搭档") -> partner runs `loop reask` -> r2!
    act_r1 = h.next(iss)["actions"][0]
    assert act_r1["local_ask_key"] == "ask:合并主分支:mainline:p1:r1", act_r1
    ak_r1 = h.execute_action(act_r1)["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="拒绝", answer="稍后再确认"), refs=[ak_r1], cwd_role=ROLE_PARTNER)
    nxt_rej = h.next(iss)
    assert nxt_rej["actions"] == [] and any(w.get("on") == "搭档" for w in nxt_rej["waiting"]), nxt_rej

    reask_res = h.cli("reask", "--ask", f"{iss}:{ak_r1}", "--json", cwd_role=ROLE_PARTNER, expect_ok=True)
    reask_out = json.loads(reask_res.stdout)
    assert reask_out["key"] == "ask:合并主分支:mainline:p1:r2", reask_out
    ak_r2 = reask_out["key"]

    # B07: Reject r2 WITH problem -> 3.修-B1 -> MUST retest stage 4#2 FIRST -> then auto-emit r3!
    reject_r2 = json.dumps(
        {
            "decision": "拒绝",
            "refs": [ak_r2],
            "answer": "验收发现问题 P1",
            "problems": [{"pid": "P1", "baseline": stage_landed_sha[:8], "repro": "页面提示错位"}],
        },
        ensure_ascii=False,
    )
    h.record("confirm", iss, f"---\n{reject_r2}\n---\n附问题拒绝", cwd_role=ROLE_PARTNER)

    b_fix = h.execute_action(h.next(iss)["actions"][0])
    assert b_fix["key"] == "brief:3.修-B1#1", b_fix

    h.forge.reload()
    repo_obj = h.forge.data["repos"][REPO]
    repo_obj["branch_heads"][baseline] = fix_landed_sha
    repo_obj["ancestry"][fix_landed_sha] = [stage_landed_sha, anchor_sha]
    repo_obj["baselines"][baseline]["tip"] = fix_landed_sha
    repo_obj["baselines"][baseline]["commits"].append({"sha": fix_landed_sha, "via_pr": True, "base_branch": baseline})
    h.forge.save()

    h.forge.set_pr(
        iss, "3.修-B1#1", pr_id=f"{REPO}#42", repo=REPO, head=fix_src_sha,
        head_branch=b_fix["branch"], base_branch=baseline, state="open",
        required_ci={"build": "pass", "test": "pass"},
        squash=True, squash_commit_sha=fix_landed_sha,
        landed_sha=fix_landed_sha, baseline_tip_sha=fix_landed_sha,
    )
    h.submit_receipt(b_fix["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=b_fix["workdir"], prepare_pr=False)
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_2["key"] == "brief:4#2", b4_2
    h.submit_receipt(b4_2["fq_key"], _receipt_done_md(result="通过"), workdir=b4_2["workdir"])

    act_r3 = h.next(iss)["actions"][0]
    assert act_r3["local_ask_key"] == "ask:合并主分支:mainline:p1:r3", act_r3
    expected_r3_targets = {REPO: {"base_branch": "main", "head": fix_landed_sha}}
    assert act_r3["targets"] == expected_r3_targets, act_r3
    ak_r3 = h.execute_action(act_r3)["ask_key"]

    approve_r3 = json.dumps(
        {
            "decision": "同意",
            "delegate_merge": True,
            "targets": expected_r3_targets,
            "refs": [ak_r3],
            "answer": "复测通过，授权受控代合",
        },
        ensure_ascii=False,
    )
    h.record("confirm", iss, f"---\n{approve_r3}\n---\n同意并授权代合", cwd_role=ROLE_PARTNER)
    res_merge = h.cli("merge", "--mainline", "--issue", iss, "--repo", REPO, "--json", cwd_role=ROLE_PARTNER, expect_ok=True)
    assert json.loads(res_merge.stdout)["merged"] is True

    # Two-phase `loop close --all-steps` with retro=True: pauses at loop:待复盘, rejects conflicting result, finishes after retro!
    close_cmd = ["close", "--issue", iss, "--result", "完成", "--reason", "复测合入完成", "--all-steps", "--json"]
    res_c1 = h.cli(*close_cmd, cwd_role=ROLE_PARTNER, expect_ok=True)
    c1_out = json.loads(res_c1.stdout)
    assert c1_out["ended"] is False and c1_out["next_required"] == "retro", c1_out
    assert c1_out["completed_steps"] == ["close_record", "close_issue", "label_retro"], c1_out

    res_conflict = h.cli(
        "close", "--issue", iss, "--result", "放弃", "--reason", "冲突", "--all-steps", "--json",
        cwd_role=ROLE_PARTNER, expect_ok=False,
    )
    assert res_conflict.returncode == 1, res_conflict.returncode

    b6 = h.execute_action(h.next(iss)["actions"][0])
    assert b6["key"] == "brief:6#1", b6
    h.submit_receipt(b6["fq_key"], _receipt_done_md(), workdir=b6["workdir"])

    res_c2 = h.cli(*close_cmd, cwd_role=ROLE_PARTNER, expect_ok=True)
    c2_out = json.loads(res_c2.stdout)
    assert c2_out["ended"] is True and c2_out["completed_steps"] == ["label_done"], c2_out

    final_iss = h.issue_data(iss)
    assert final_iss["state"] == "closed", final_iss
    assert "loop:已结束" in final_iss.get("labels", []) and "loop:待复盘" not in final_iss.get("labels", []), final_iss
    h.check_final(iss)


def scenario_v4_models_1(h: Harness) -> None:
    """V4-MODELS-1: 全部 5 个阶段子阶段（1/2/3.x/4/5）端到端模型解析、占位 3 不开会话、单串/池型互覆与 brief 零泄漏"""
    iss = h.new_issue("V4-MODELS-1-五子阶段候选池闭环", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [
                ("1", "需求承接"),
                ("2", "需求规划"),
                ("3", "阶段交付占位"),
                ("4", "环境验证"),
                ("5", "上线准备"),
            ],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"承接": "关", "需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    def _single_open(unit: str) -> dict[str, Any]:
        out = h.next(iss)
        opens = [a for a in out["actions"] if a.get("type") == "开会话" and a.get("unit") == unit]
        assert len(opens) == 1, f"Expected single 开会话 for {unit}, got: {out}"
        return opens[0]

    def _drain_auto_confirms() -> None:
        out = h.next(iss)
        for act in out["actions"]:
            if act.get("type") == "记确认（自动通过）":
                h.execute_action(act)

    h.set_preferences(
        models={
            "stage": "m-stage-scalar",
            "intake": [{"model": "m-intake-1", "use": "深度可行性评估"}, "m-intake-2"],
        }
    )
    act1 = _single_open("1")
    assert act1["model"] == "m-intake-1", act1
    assert act1["model_candidates"] == [
        {"model": "m-intake-1", "use": "深度可行性评估"},
        {"model": "m-intake-2"},
    ], act1
    b1 = h.execute_action(act1)
    b1_body = h.issue_data(iss)["comments"][-1]["body"]
    assert "model_candidates" not in b1 and "model_candidates" not in b1_body and "深度可行性评估" not in b1_body
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    _drain_auto_confirms()

    h.set_preferences(
        models={
            "stage": ["m-stage-p1", "m-stage-p2"],
            "planning": "m-plan-scalar",
        }
    )
    act2 = _single_open("2")
    assert act2["model"] == "m-plan-scalar" and "model_candidates" not in act2, act2
    b2 = h.execute_action(act2)
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    _drain_auto_confirms()

    _drain_auto_confirms()
    out3_placeholder = h.next(iss)
    assert not any(a.get("type") == "开会话" for a in out3_placeholder["actions"]), out3_placeholder
    assert any(a.get("type") == "记门铃并敲门铃" for a in out3_placeholder["actions"]), out3_placeholder
    h.record(
        "plan",
        iss,
        _plan_md(
            2,
            [
                ("1", "需求承接"),
                ("2", "需求规划"),
                ("3.1", "实现核心改动"),
                ("4", "环境验证"),
                ("5", "上线准备"),
            ],
            gates={"进入需求规划": "自动", "进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
            confirm={"承接": "关", "需求设计": "关", "测试期望": "关", "确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    _drain_auto_confirms()
    h.set_preferences(
        models={
            "stage": "m-stage-scalar",
            "delivery": [{"model": "m-del-1", "use": "后端核心交付"}, "m-del-2"],
        }
    )
    act31 = _single_open("3.1")
    assert act31["model"] == "m-del-1", act31
    assert act31["model_candidates"] == [
        {"model": "m-del-1", "use": "后端核心交付"},
        {"model": "m-del-2"},
    ], act31
    b31 = h.execute_action(act31)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    h.set_preferences(models={"stage": ["m-stage-p1", "m-stage-p2"]})
    act4_fallback = _single_open("4")
    assert act4_fallback["model"] == "m-stage-p1", act4_fallback
    assert act4_fallback["model_candidates"] == [{"model": "m-stage-p1"}, {"model": "m-stage-p2"}], act4_fallback
    h.set_preferences(models={"stage": ["m-stage-p1", "m-stage-p2"], "verification": "m-verify-scalar"})
    act4 = _single_open("4")
    assert act4["model"] == "m-verify-scalar" and "model_candidates" not in act4, act4
    b4 = h.execute_action(act4)
    h.submit_receipt(
        b4["fq_key"],
        "---\nstatus: 完成\nresult: 通过\nchecks:\n  - id: C1\n    ok: true\n    evidence: 环境验证通过\n---\n通过",
        workdir=b4["workdir"],
    )

    h.set_preferences(
        models={
            "stage": "m-stage-scalar",
            "release": [{"model": "m-rel-only", "use": "上线清单核对"}],
        }
    )
    act5 = _single_open("5")
    assert act5["model"] == "m-rel-only", act5
    assert act5["model_candidates"] == [{"model": "m-rel-only", "use": "上线清单核对"}], act5
    b5 = h.execute_action(act5)
    b5_body = h.issue_data(iss)["comments"][-1]["body"]
    assert "model_candidates" not in b5 and "上线清单核对" not in b5_body


V4_SCENARIOS = [
    (
        "V4-CLAIM-1",
        "ADE 原生 worktree（含 detached HEAD）多仓 --join、双会话竞态覆盖、已认领拒管理命令、D4 释放与 close worktree_warnings 闭环",
        scenario_v4_claim_1,
    ),
    (
        "V4-BOOTSTRAP-1",
        "三层自举闭环（空闲初始态 -> 零兜底模型负对照 -> 显式模型正对照 -> 搭档写命令与重放 wakeup -> 候选池活跃与空闲透传 -> 全局空闲退场）",
        scenario_v4_bootstrap_1,
    ),
    (
        "V4-MAINLINE-1",
        "D1-A 主干合入实证门禁（同意未落盘阻断 close:完成 -> 主干 Squash 落盘并删基线 -> 不可变 target_ref 核验通过并完成收尾）",
        scenario_v4_mainline_1,
    ),
    (
        "V4-MAINLINE-MERGE-1",
        "受控 loop merge --mainline 全闭环（ask.targets/confirm.delegate_merge 强一致 -> 建PR待CI rc=3 -> 强制CI绿Squash合入删基线 -> 收尾终审）",
        scenario_v4_mainline_merge_1,
    ),
    (
        "V4-FAST-LANE-1",
        "直行预设 + 无阶段 4 简报附 TE + 无阶段 5 mainline_merge 拒绝修复重问 + 受控代合 + 单锁 close --all-steps 闭环",
        scenario_v4_fast_lane_1,
    ),
    (
        "V4-FAST-LANE-2",
        "含阶段 4 无阶段 5 mainline_merge 拒绝 reask 与修复后复测闭环 + retro=True 两段 close --all-steps 冲突与幂等",
        scenario_v4_fast_lane_2,
    ),
    (
        "V4-MODELS-1",
        "全 5 阶段子阶段（1/2/3.x/4/5）端到端模型解析、占位 3 门铃、单串/池型互覆、单元素池与 brief 零泄漏",
        scenario_v4_models_1,
    ),
]
