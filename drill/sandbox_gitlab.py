"""Orchestrate the gitlab_diff_pack local drill sandbox (G_E2E, G_ABANDON, G_GITLAB_NATIVE, G_E3, G_E4, G_E7)."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

from xxn_lite_loop.schema import parse_comment_record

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


def _run_local_unittest_probe(h: SandboxHarness, *, issue_ref: str, pr_iid: str, head_sha: str) -> dict[str, Any]:
    argv = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    rc, combined = run_readonly_cmd(argv, cwd=h.repo_dir)
    match = re.search(r"Ran\s+(\d+)\s+test", combined)
    tests_run = int(match.group(1)) if match else 0
    if rc != 0 or tests_run <= 0:
        raise RuntimeError(f"local template unittest failed (rc={rc}, tests_run={tests_run}):\n{combined}")
    entry = {
        "issue": issue_ref,
        "pr": pr_iid,
        "sha": head_sha,
        "argv": argv,
        "tests_run": tests_run,
        "rc": rc,
        "observed_at": h.clock.now_iso(),
    }
    h.gitlab_local_tests.append(entry)
    h.clock.advance(seconds=1)
    return entry


def run_gitlab_sandbox(out_dir: Path) -> dict[str, Any]:
    """Run gitlab_diff_pack local drill sandbox and write evidence-pack.v1 to `out_dir`."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    bound = bind_playbook({r: f"{GITLAB_REPO}#{n}" for r, n in GITLAB_ISSUE_NUMBERS.items()}, profile="gitlab_diff_pack")
    repos_cfg = {GITLAB_REPO: {"forge": "gitlab", "allow_no_ci": True}}

    with SandboxHarness(profile="gitlab_diff_pack", repo=GITLAB_REPO, repos_config=repos_cfg) as h:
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

        # R1 Stage 1 -> Stage 2 -> Stage 3.1 (no CI pipelines, local unittest pass, allow_no_ci merge)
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
        pr_info = h.open_pr_for_unit(
            "R1",
            "3.1#1",
            pr_id=f"{GITLAB_REPO}!10",
            branch=str(b31["branch"]),
            rel_path="app/gitlab_delivery.txt",
            content="GitLab allow_no_ci verified delivery\n",
            commit_msg="feat: gitlab local test delivery",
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

        # Run real local unittest on template_repo BEFORE merging without CI pipelines
        _run_local_unittest_probe(h, issue_ref=r1_ref, pr_iid="10", head_sha=str(pr_info["head"]))

        h.submit_receipt(
            "R1",
            b31,
            {
                "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "本地 unittest 全量通过"}],
                "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
            },
            "阶段 3.1 交付完成，本地单测全量通过",
        )
        _, nxt = h.run_next("R1")
        h.stop_session("R1", find_action(nxt, issue_ref=r1_ref, action_type="结束会话")["key"], b31["fq_key"])
        nxt = drain_asks_and_auto_confirms(h, "R1", stop_before_types={"合进基线"})
        merge_frame, merge_info = h.merge_unit_pr(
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

        # E7 outside-root guard pass for glab
        h.run_guard_probe(
            event="E7",
            cmd_argv=["glab", "issue", "comment", "1", "--body", "outside check"],
            cwd=h.outside_dir,
            shell="posix",
        )

        h.record_support_sessions_exit()
        finished_at = h.clock.now_iso()

        # Build GitLab native API trace aligned with final R1 ledger comment and exact MR merge SHA
        r1_final = h.get_issue("R1")
        ledger_comment = next(
            c for c in r1_final["comments"] if (parse_comment_record(c) or {}).get("kind") == "ledger"
        )
        issue_url = f"/api/v4/projects/123/issues/{r1_num}"
        h.gitlab_api_trace.extend(
            [
                {
                    "issue": r1_ref,
                    "method": "PUT",
                    "path": issue_url,
                    "status": 200,
                    "labels_before": ["team:store", "loop:需求承接"],
                    "request": {
                        "assignee_ids": [101],
                        "add_labels": "loop:需求规划",
                        "remove_labels": "loop:需求承接",
                    },
                    "response": {
                        "assignees": [{"id": 101, "username": h.owner}],
                        "labels": ["team:store", "loop:需求规划"],
                    },
                },
                {
                    "issue": r1_ref,
                    "method": "POST",
                    "path": f"{issue_url}/notes",
                    "status": 201,
                    "request": {"body": ledger_comment["body"]},
                    "response": {"id": ledger_comment["id"], "body": ledger_comment["body"]},
                },
                {
                    "issue": r1_ref,
                    "method": "GET",
                    "path": f"{issue_url}/notes?per_page=100",
                    "status": 200,
                    "hydrated_comment_ids": [ledger_comment["id"]],
                    "response": [
                        {"id": 999001, "system": True, "body": "changed the description"},
                        {**ledger_comment, "system": False},
                    ],
                },
                {
                    "issue": r1_ref,
                    "method": "PUT",
                    "path": "/api/v4/projects/123/merge_requests/10/merge",
                    "status": 200,
                    "observed_at": merge_frame["observed_at"],
                    "request": {"sha": merge_info["head"]},
                    "response": {
                        "state": "merged",
                        "merge_commit_sha": merge_info["merge_commit_sha"],
                    },
                },
            ]
        )

        # Export evidence-pack.v1 artifacts
        playbook_sha = h.copy_playbook_snapshot(out_dir)
        h.copy_raw_write_log(out_dir)
        write_jsonl(out_dir / "steps.jsonl", h.steps)
        write_jsonl(out_dir / "host_sessions_timeline.jsonl", h.timeline)
        write_json(out_dir / "final_git_snapshot.json", h.load_store())
        write_jsonl(out_dir / "guard_events.jsonl", h.guards)
        write_jsonl(out_dir / "gitlab_api_trace.jsonl", h.gitlab_api_trace)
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
