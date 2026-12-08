"""Orchestrate the gitlab_diff_pack local drill sandbox via real `GitLabForge` (G_E2E, G_ABANDON, G_GITLAB_NATIVE, G_E3, G_E4, G_E7)."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

from drill.playbook.loader import bind_playbook
from drill.sandbox_flows import (
    build_design_doc,
    build_plan_fields,
    complete_close_and_retro,
    drain_asks_and_auto_confirms,
    find_action,
    run_e3_tamper_and_recover,
    run_readonly_cmd,
)
from drill.sandbox_harness import SandboxHarness, write_json, write_jsonl

GITLAB_REPO = "drill-group/store-inventory"
GITLAB_ISSUE_NUMBERS: dict[str, int] = {"R1": 43, "R2": 208}

_GITLAB_INVENTORY_METHOD = '''
    def count_items_by_store(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self._items:
            counts[item.store_code] = counts.get(item.store_code, 0) + item.quantity
        return dict(sorted(counts.items()))
'''

_GITLAB_TEST_METHOD = '''
    def test_count_items_by_store_gitlab_delivery(self) -> None:
        store = InventoryStore()
        store.add_item(sku="SKU-GL1", name="酸奶", store_code="ST-GL", quantity=2, unit_price="6.50")
        store.add_item(sku="SKU-GL2", name="面包", store_code="ST-GL", quantity=3, unit_price="4.25")
        self.assertEqual(store.count_items_by_store(), {"ST-GL": 5})
'''


def _build_gitlab_delivery_files(repo_dir: Path) -> dict[str, str]:
    inv_src = (repo_dir / "app" / "inventory.py").read_text(encoding="utf-8").rstrip() + "\n" + _GITLAB_INVENTORY_METHOD
    test_src = (repo_dir / "tests" / "test_inventory.py").read_text(encoding="utf-8")
    anchor = "class TestInventoryHttpServer"
    if anchor not in test_src:
        raise RuntimeError("template tests/test_inventory.py missing TestInventoryHttpServer anchor")
    updated_test = test_src.replace(anchor, _GITLAB_TEST_METHOD.lstrip("\n") + "\n\n" + anchor, 1)
    return {"app/inventory.py": inv_src, "tests/test_inventory.py": updated_test}


def _run_local_unittest_probe(h: SandboxHarness, *, issue_ref: str, pr_iid: str, head_sha: str) -> dict[str, Any]:
    """Checkout MR HEAD into a detached temporary worktree, verify exact SHA, and run real unittest."""
    mr_wt = h.work_root / f"mr-wt-{pr_iid}-{head_sha[:8]}"
    argv = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    actual_head = h.git.checkout_detached_worktree(mr_wt, head_sha)
    try:
        if actual_head != head_sha:
            raise RuntimeError(f"MR worktree HEAD mismatch: {actual_head!r} != {head_sha!r}")
        rc, combined = run_readonly_cmd(argv, cwd=mr_wt)
    finally:
        h.git.remove_worktree(mr_wt)
    match = re.search(r"Ran\s+(\d+)\s+test", combined)
    tests_run = int(match.group(1)) if match else 0
    if rc != 0 or tests_run <= 0:
        raise RuntimeError(f"local MR unittest failed on {head_sha} (rc={rc}, tests_run={tests_run}):\n{combined}")
    entry = {
        "issue": issue_ref,
        "pr": pr_iid,
        "sha": head_sha,
        "verified_head": actual_head,
        "argv": argv,
        "tests_run": tests_run,
        "rc": rc,
        "observed_at": h.clock.now_iso(),
    }
    h.gitlab_local_tests.append(entry)
    h.clock.advance(seconds=1)
    return entry


def run_gitlab_sandbox(out_dir: Path) -> dict[str, Any]:
    """Run gitlab_diff_pack local drill sandbox via real `GitLabForge` and write evidence-pack.v1."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    bound = bind_playbook({r: f"{GITLAB_REPO}#{n}" for r, n in GITLAB_ISSUE_NUMBERS.items()}, profile="gitlab_diff_pack")
    repos_cfg = {GITLAB_REPO: {"forge": "gitlab", "host": "gitlab.example.local", "allow_no_ci": True}}

    with SandboxHarness(
        profile="gitlab_diff_pack",
        repo=GITLAB_REPO,
        repos_config=repos_cfg,
        forge_mode="gitlab",
        gitlab_host="gitlab.example.local",
    ) as h:
        assert h.gitlab_mock is not None
        h.record_support_sessions_start()

        # Initialize R1 (full 1-6) and R2 (abandon) with dynamic non-#1..#2 numbers
        for role, stages in (("R1", ("1", "2", "3.1", "4", "5")), ("R2", ("1",))):
            dspec = bound["demands"][role]
            h.new_issue(
                role,
                title=dspec["title"],
                body=f"# {dspec['title']}\n\nGitLab 差量包演练需求正文（{role}）。\n",
                issue_number=GITLAB_ISSUE_NUMBERS[role],
            )
            h.record_plan(
                role,
                build_plan_fields(
                    version=1,
                    tier="定型",
                    stage_ids=stages,
                    follow_group=dspec["group_alias"],
                    merge_gate="关",
                    review_limit=2,
                ),
            )
            h.record_run(role, "on")

        # E3 tamper detection, freeze, and compliant void recovery on R1
        run_e3_tamper_and_recover(h, "R1")

        # R1 Stage 1 -> Stage 2 -> Stage 3.1 (no CI pipelines, real MR worktree unittest, real GitLabForge allow_no_ci merge)
        r1_ref = h.refs_by_role["R1"]
        r1_num = r1_ref.rsplit("#", 1)[1]
        r1_title = bound["demands"]["R1"]["title"]

        _, nxt = h.run_next("R1")
        b1 = h.open_brief("R1", find_action(nxt, issue_ref=r1_ref, action_type="开会话")["key"])
        h.submit_receipt("R1", b1, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "范围清晰"}]}, "需求承接完成")
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b1["fq_key"])
        drain_asks_and_auto_confirms(h, "R1", stop_before_types={"开会话"})

        h.submit_design("R1", build_design_doc(GITLAB_REPO, r1_title, include_te=True))
        _, nxt = h.run_next("R1")
        b2 = h.open_brief("R1", find_action(nxt, issue_ref=r1_ref, action_type="开会话")["key"])
        h.submit_receipt("R1", b2, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "设计完成"}]}, "需求规划完成")
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b2["fq_key"])
        drain_asks_and_auto_confirms(h, "R1", stop_before_types={"开会话"})

        _, nxt = h.run_next("R1")
        b31 = h.open_brief("R1", find_action(nxt, issue_ref=r1_ref, action_type="开会话")["key"])
        delivery_files = _build_gitlab_delivery_files(h.repo_dir)
        pr_info = h.open_pr_for_unit(
            "R1",
            "3.1#1",
            pr_id=f"{GITLAB_REPO}!10",
            branch=str(b31["branch"]),
            files=delivery_files,
            commit_msg="feat: add per-store quantity count and unit test",
            pipelines=[],
        )

        # E4 guard check: glab mr create with Closes #<r1_num> blocked (rc=2)
        h.run_guard_probe(
            event="E4",
            cmd_argv=["glab", "mr", "create", "--title", "inventory export", "--description", f"Closes #{r1_num}"],
            cwd=Path(str(b31["workdir"])),
            shell="posix",
            issue_role="R1",
        )

        # Run real local unittest on the exact MR HEAD detached worktree BEFORE merging without CI pipelines
        test_probe = _run_local_unittest_probe(h, issue_ref=r1_ref, pr_iid="10", head_sha=str(pr_info["head"]))
        assert h.gitlab_mock is not None
        h.gitlab_mock.mark_mr_local_tests_passed(GITLAB_REPO, 10, str(pr_info["head"]))

        h.submit_receipt(
            "R1",
            b31,
            {
                "status": "完成",
                "checks": [
                    {"id": "C1", "ok": True, "evidence": f"MR HEAD {str(pr_info['head'])[:12]} 本地 unittest {test_probe['tests_run']} 项全过"}
                ],
                "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
            },
            "阶段 3.1 交付完成，MR 分支本地单测全量通过",
        )
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b31["fq_key"])
        nxt = drain_asks_and_auto_confirms(h, "R1", stop_before_types={"合进基线"})
        h.merge_unit_pr(
            "R1",
            find_action(nxt, issue_ref=r1_ref, action_type="合进基线")["key"],
            ua_key="3.1#1",
            branch=str(b31["branch"]),
            pipelines=[],
        )

        # Stage 4 -> Stage 5 -> Close -> Stage 6 -> loop:已结束
        _, nxt = h.run_next("R1")
        b4 = h.open_brief("R1", find_action(nxt, issue_ref=r1_ref, action_type="开会话")["key"])
        h.submit_receipt("R1", b4, {"status": "完成", "result": "通过", "checks": [{"id": "C1", "ok": True, "evidence": "环境验证通过"}]}, "环境验证通过")
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b4["fq_key"])

        _, nxt = h.run_next("R1")
        b5 = h.open_brief("R1", find_action(nxt, issue_ref=r1_ref, action_type="开会话")["key"])
        h.submit_receipt("R1", b5, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "上线准备完成"}]}, "上线准备完成")
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b5["fq_key"])
        drain_asks_and_auto_confirms(h, "R1")
        complete_close_and_retro(h, "R1", result="完成", reason="GitLab 差量包 R1 交付完成")

        # R2: abandon flow (stage 1 reject -> close 放弃 -> stage 6 -> loop:已结束)
        r2_ref = h.refs_by_role["R2"]
        _, nxt = h.run_next("R2")
        b1_r2 = h.open_brief("R2", find_action(nxt, issue_ref=r2_ref, action_type="开会话")["key"])
        h.submit_receipt("R2", b1_r2, {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "承接评估完成"}]}, "需求承接完成")
        _, nxt = h.run_next("R2")
        h.stop_session("R2", find_action(nxt, issue_ref=r2_ref, action_type="结束会话")["key"], b1_r2["fq_key"])
        _, nxt = h.run_next("R2")
        ask_r2 = find_action(nxt, issue_ref=r2_ref, action_type="记待您确认并敲搭档")
        h.record_ask(ask_r2["key"])
        h.record_sim_confirm("R2", ask_r2["local_ask_key"], decision="拒绝", body="模拟用户拒绝承接 R2")
        complete_close_and_retro(h, "R2", result="放弃", reason="GitLab 差量包 R2 放弃归档")

        # E7 outside-root guard pass for glab (also verified via real loop-guard.sh on POSIX)
        h.run_guard_probe(
            event="E7",
            cmd_argv=["glab", "issue", "comment", "1", "--body", "outside check"],
            cwd=h.outside_dir,
            shell="posix",
            verify_posix_hook=True,
        )

        h.record_support_sessions_exit()
        finished_at = h.clock.now_iso()

        # Export evidence-pack.v1 artifacts (gitlab_api_trace.jsonl is 100% live-recorded by LocalGitLabMock)
        playbook_sha = h.copy_playbook_snapshot(out_dir)
        h.copy_raw_write_log(out_dir)
        write_jsonl(out_dir / "steps.jsonl", h.steps)
        write_jsonl(out_dir / "host_sessions_timeline.jsonl", h.timeline)
        write_json(out_dir / "final_git_snapshot.json", h.load_store())
        write_jsonl(out_dir / "guard_events.jsonl", h.guards)
        write_jsonl(out_dir / "gitlab_api_trace.jsonl", h.gitlab_mock.api_trace)
        write_jsonl(out_dir / "gitlab_local_tests.jsonl", h.gitlab_local_tests)

        manifest = {
            "schema_version": "evidence-pack.v1",
            "pack_profile": "gitlab_diff_pack",
            "mode": "sandbox",
            "owner": h.owner,
            "repo": GITLAB_REPO,
            "loop_home": str(h.loop_home),
            "started_at": h.started_at,
            "finished_at": finished_at,
            "issues": dict(h.refs_by_role),
            "sensitive_terms": list(bound["sensitive_terms"]),
            "playbook_sha256": playbook_sha,
        }
        write_json(out_dir / "manifest.json", manifest)
        return manifest
