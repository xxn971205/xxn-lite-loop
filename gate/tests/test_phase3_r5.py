"""Unit tests for Phase 3 deterministic R5 items (Opus Note 7, Astra B2)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from xxn_lite_loop.engine import (
    _model_for_role,
    check_d1_completion_conditions,
    default_baseline_branch,
    evaluate_issue,
    fold_issue,
)
from xxn_lite_loop.forge import HostSessionSnapshot
from xxn_lite_loop.schema import pr_token, render_record_comment
from xxn_lite_loop.store import FakeForge


def _seed_completed_issue(forge: FakeForge, *, stopped: bool = True, with_follow: bool = False) -> str:
    iss = forge.create_issue("team/api", "d1-unit", "design body", "alice", ["loop"])
    ref = iss["ref"]
    records: list[dict[str, Any]] = [
        {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
            "follow_group": "g1", "redo": [],
            "gates": {"进入阶段交付": "自动"},
            "confirm": {"确认开工": "关", "合并进基线": "关"},
            "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
            "at": "2026-12-06T00:00:00Z",
        },
        {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-12-06T00:00:01Z",
        },
        {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "t", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
            "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:02Z",
        },
        {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0, "at": "2026-12-06T00:00:02Z",
        },
        {
            "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "result": "通过",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "at": "2026-12-06T00:00:03Z",
        },
        {
            "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#10')}:{'a' * 8}", "by": "偏好",
            "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "topic": "合并进基线",
            "decision": "同意", "pr": "team/api#10", "head": "a" * 40, "at": "2026-12-06T00:00:04Z",
        },
    ]
    if stopped:
        records.append(
            {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度",
                "stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "refs": ["brief:3.1#1"], "at": "2026-12-06T00:00:05Z",
            }
        )
    if with_follow:
        records.extend(
            [
                {
                    "v": 1, "kind": "follow", "key": "follow:1", "by": "搭档", "stage": "",
                    "refs": [], "action": "开始", "group": "g1", "at": "2026-12-06T00:00:06Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
                    "refs": ["follow:1"], "title": "follow", "session": "跟进",
                    "workdir": "~/.xxn-loop/work/team+api-1/跟进#1/team+api",
                    "done_when": ["跟进"], "at": "2026-12-06T00:00:07Z",
                },
            ]
        )
    for rec in records:
        forge.add_comment(ref, render_record_comment("d1-unit", rec, rec["kind"]), author="alice")
    base = default_baseline_branch(iss)
    forge.set_pr(ref, "3.1#1", pr_id="team/api#10", head="a" * 40, repo="team/api", base_branch=base)
    forge.mark_pr_merged(ref, "3.1#1", pr_id="team/api#10", head="a" * 40, repo="team/api", base_branch=base)
    return ref


class TestOpusNote7ModelForRole(unittest.TestCase):
    def test_model_for_role_exact_mapping_and_no_stage_fallback(self) -> None:
        cfg_stage_only = {"models": {"stage": "m-stage"}}
        self.assertEqual(_model_for_role(cfg_stage_only, "阶段"), "m-stage")
        for other_role in ("修复", "裁决", "跟进", "复盘", "未知角色", ""):
            self.assertIsNone(_model_for_role(cfg_stage_only, other_role))

        cfg_all = {
            "models": {
                "stage": "  m-stage  ",
                "fix": "m-fix",
                "ruling": "m-ruling",
                "follow": "m-follow",
                "retro": "m-retro",
            }
        }
        self.assertEqual(_model_for_role(cfg_all, "阶段"), "m-stage")
        self.assertEqual(_model_for_role(cfg_all, "修复"), "m-fix")
        self.assertEqual(_model_for_role(cfg_all, "裁决"), "m-ruling")
        self.assertEqual(_model_for_role(cfg_all, "跟进"), "m-follow")
        self.assertEqual(_model_for_role(cfg_all, "复盘"), "m-retro")
        self.assertIsNone(_model_for_role(cfg_all, "调度"))

        cfg_blanks = {
            "models": {
                "stage": "   ",
                "fix": "",
                "ruling": None,
                "follow": True,
                "retro": "\n\t",
            }
        }
        for role in ("阶段", "修复", "裁决", "跟进", "复盘"):
            self.assertIsNone(_model_for_role(cfg_blanks, role))

        # R1 Note 1: non-string values (0, [], {}, False) must return None, never stringify
        cfg_non_str = {"models": {"stage": 0, "fix": [], "ruling": {}, "follow": False, "retro": 42}}
        for role in ("阶段", "修复", "裁决", "跟进", "复盘"):
            self.assertIsNone(_model_for_role(cfg_non_str, role))

        self.assertIsNone(_model_for_role({}, "阶段"))
        self.assertIsNone(_model_for_role({"models": None}, "阶段"))


class TestAstraB2UnifiedD1AndTrustedH6(unittest.TestCase):
    def test_check_d1_and_evaluate_mainline_enforce_trusted_h6_and_mainline_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=True)
            folded = fold_issue(forge.get_issue(ref), "alice")

            # Trusted empty snapshot & trusted snapshot with ONLY follow running -> PASS
            self.assertEqual(check_d1_completion_conditions(folded, HostSessionSnapshot(trusted=True, sessions={})), [])
            follow_only = HostSessionSnapshot(
                trusted=True,
                sessions={f"{ref}:brief:跟进#1": {"state": "running"}},
            )
            self.assertEqual(check_d1_completion_conditions(folded, follow_only), [])

            # Untrusted snapshot or None -> rejected when require_host_snapshot=True, bypassed only when False
            untrusted = HostSessionSnapshot(trusted=False, sessions={}, error="H6 down")
            errs_untrusted = check_d1_completion_conditions(folded, untrusted, require_host_snapshot=True)
            self.assertTrue(any("H6" in e for e in errs_untrusted), errs_untrusted)
            self.assertTrue(any("H6" in e for e in check_d1_completion_conditions(folded, None)), "None must fail H6")
            self.assertEqual(check_d1_completion_conditions(folded, None, require_host_snapshot=False), [])

            # Mainline session still running on host -> rejected
            mainline_running = HostSessionSnapshot(
                trusted=True,
                sessions={f"{ref}:brief:3.1#1": {"state": "running"}},
            )
            errs_running = check_d1_completion_conditions(folded, mainline_running)
            self.assertTrue(any("主线会话" in e for e in errs_running), errs_running)

            # evaluate_issue with H6 unavailable -> emits host-unavailable bell first, then waiting(on=搭档), never 记收尾
            cfg = {"owner": "alice", "repos": ["team/api"]}
            acts1, wait1 = evaluate_issue(folded, cfg, host_sessions=None)
            self.assertEqual(len(acts1), 1, acts1)
            self.assertEqual(acts1[0]["type"], "记门铃并敲门铃")
            self.assertEqual(acts1[0]["for"], f"host-unavailable:{ref}:d1")

            # Record that bell -> subsequent evaluate_issue waits on 搭档 without emitting duplicate bell or 记收尾
            bell_rec = {
                "v": 1, "kind": "bell", "key": f"bell:host-unavailable:{ref}:d1", "by": "调度",
                "stage": "", "refs": [], "to": "搭档", "for": f"host-unavailable:{ref}:d1",
                "at": "2026-12-06T00:00:10Z",
            }
            forge.add_comment(ref, render_record_comment("d1-unit", bell_rec, "bell"), author="alice")
            folded_with_bell = fold_issue(forge.get_issue(ref), "alice")
            acts2, wait2 = evaluate_issue(folded_with_bell, cfg, host_sessions=None)
            self.assertEqual(acts2, [], acts2)
            self.assertTrue(
                any(w.get("on") == "搭档" and f"bell:host-unavailable:{ref}:d1" in str(w.get("ref", "")) for w in wait2),
                wait2,
            )

            # Once H6 recovers (even with follow still running), evaluate_issue emits 记收尾(完成)
            acts3, _ = evaluate_issue(folded_with_bell, cfg, host_sessions={f"{ref}:brief:跟进#1": {"state": "running"}})
            self.assertTrue(any(a.get("type") == "记收尾" and a.get("result") == "完成" for a in acts3), acts3)

            # R1 Note 2: malformed HostSessionSnapshot(trusted=True, sessions=None) must be treated as untrusted
            bad_snap = HostSessionSnapshot(trusted=True, sessions=None)  # type: ignore[arg-type]
            errs_bad = check_d1_completion_conditions(folded, bad_snap, require_host_snapshot=True)
            self.assertTrue(any("H6" in e for e in errs_bad), errs_bad)

    def test_check_d1_rejects_git_unstopped_mainline_even_when_host_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=False, with_follow=False)
            folded = fold_issue(forge.get_issue(ref), "alice")
            errs = check_d1_completion_conditions(folded, HostSessionSnapshot(trusted=True, sessions={}))
            self.assertTrue(any("stopped" in e and "3.1#1" in e for e in errs), errs)

    def test_r1_regressions_h6_bell_replay_log_mismatch_zero_write_and_post_close_pre_void(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            partner_dir = loop_home / "roles" / "搭档"
            sched_dir.mkdir(parents=True)
            partner_dir.mkdir(parents=True)
            store_path = root / "forge.json"
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }

            def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "xxn_lite_loop", "--store", str(store_path), "--config", str(cfg_path), *args],
                    cwd=str(cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )

            forge = FakeForge(store_path, default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=False)
            # Intentionally do NOT populate write-log.jsonl so local write-log has mismatches simultaneously with H6 down!
            forge.data["sessions"] = None
            forge.save()

            pre_comments = len(forge.get_issue(ref)["comments"])
            wl_file = loop_home / "write-log.jsonl"
            pre_wl = wl_file.read_text(encoding="utf-8") if wl_file.exists() else ""

            # R1 Blocker 2: Scheduler `loop close --result 完成` when BOTH H6 down & write-log missing -> rc=1, ZERO writes!
            res_sched_close = _cli(
                "close", "--issue", ref, "--result", "完成", "--reason", "H6失联且缺日志", cwd=sched_dir
            )
            self.assertEqual(res_sched_close.returncode, 1, res_sched_close.stdout + res_sched_close.stderr)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)
            post_wl = wl_file.read_text(encoding="utf-8") if wl_file.exists() else ""
            self.assertEqual(post_wl, pre_wl)

            # R1 Note 4: `loop record close` with result=完成 also enforces unified D1 -> rc=1, ZERO writes!
            close_md = root / "close.md"
            close_md.write_text("---\nresult: 完成\nreason: 通用记账尝试绕过\nat_stage: ''\n---\n完成\n", encoding="utf-8")
            res_rec_close = _cli("record", "close", "--issue", ref, "--file", str(close_md), cwd=partner_dir)
            self.assertEqual(res_rec_close.returncode, 1, res_rec_close.stdout + res_rec_close.stderr)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)

            # R1 Blocker 1: `host-unavailable` bell replay returns 已存在 (NOT 已失效)
            res_next = _cli("next", "--issue", ref, cwd=sched_dir)
            self.assertEqual(res_next.returncode, 0, res_next.stderr)
            next_data = json.loads(res_next.stdout)
            bell_act = next_data["actions"][0]
            self.assertEqual(bell_act["type"], "记门铃并敲门铃")
            self.assertEqual(bell_act["for"], f"host-unavailable:{ref}:d1")

            res_b1 = _cli("record", "bell", "--action", bell_act["key"], cwd=sched_dir)
            self.assertEqual(res_b1.returncode, 0, res_b1.stderr)
            self.assertIn("\t新记", res_b1.stdout)
            res_b2 = _cli("record", "bell", "--action", bell_act["key"], cwd=sched_dir)
            self.assertEqual(res_b2.returncode, 0, res_b2.stderr)
            self.assertIn("\t已存在", res_b2.stdout)

            # Post-close void of a pre-close completion receipt does not break engine lifecycle progression
            # (PR 3C will upgrade indep_checker `_d1(state, until)` historical slicing and switch V3-B2 to this exact check)
            forge.reload()
            forge.data["sessions"] = {}
            forge.save()
            # Sync write-log for seeded comments so `loop close` can legitimately commit
            from xxn_lite_loop.schema import parse_comment_record
            from xxn_lite_loop.write_log import JsonlWriteLogStore

            wl_store = JsonlWriteLogStore(wl_file)
            for c in forge.get_issue(ref)["comments"]:
                parsed = parse_comment_record(c)
                if isinstance(parsed, dict):
                    wl_store.append(ref, c, parsed)

            res_close_ok = _cli("close", "--issue", ref, "--result", "完成", "--reason", "正常完成", cwd=partner_dir)
            self.assertEqual(res_close_ok.returncode, 0, res_close_ok.stderr)

            forge.reload()
            folded_after_close = fold_issue(forge.get_issue(ref), "alice")
            # Void a pre-close D1 prerequisite (`confirm:自动:合并进基线:...`) after close
            confirm_key = f"confirm:自动:合并进基线:3.1#1:{pr_token('team/api#10')}:{'a' * 8}"
            confirm_cid = folded_after_close.comment_id_by_key[confirm_key]
            res_void = _cli(
                "void", "--issue", ref, "--comment", str(confirm_cid), "--reason", "收尾后经确认作废收尾前确认", cwd=partner_dir
            )
            self.assertEqual(res_void.returncode, 0, res_void.stderr)

            res_next_post = _cli("next", "--issue", ref, cwd=sched_dir)
            self.assertEqual(res_next_post.returncode, 0, res_next_post.stderr)
            post_data = json.loads(res_next_post.stdout)
            self.assertTrue(
                any(a.get("type") == "收尾步骤" and a.get("step") == "close_issue" for a in post_data["actions"]),
                post_data,
            )

            # R2 Blocker 2: Idempotent replay of an already-recorded `loop record close --key close:1` succeeds under H6 down
            forge.reload()
            forge.data["sessions"] = None
            forge.save()
            res_replay_close = _cli(
                "record", "close", "--issue", ref, "--key", "close:1", "--file", str(close_md), cwd=partner_dir
            )
            self.assertEqual(res_replay_close.returncode, 0, res_replay_close.stdout + res_replay_close.stderr)
            self.assertIn("\t已存在", res_replay_close.stdout)

    def test_r2_legacy_two_segment_host_unavailable_bell_does_not_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=True, with_follow=False)
            legacy_bell = {
                "v": 1, "kind": "bell", "key": f"bell:host-unavailable:{ref}", "by": "调度",
                "stage": "", "refs": [], "to": "搭档", "for": f"host-unavailable:{ref}",
                "at": "2026-12-06T00:00:10Z",
            }
            forge.add_comment(ref, render_record_comment("d1-unit", legacy_bell, "bell"), author="alice")
            folded = fold_issue(forge.get_issue(ref), "alice")
            acts, wait = evaluate_issue(folded, {"owner": "alice", "repos": ["team/api"]}, host_sessions=None)
            self.assertEqual(acts, [], acts)
            self.assertTrue(
                any(w.get("on") == "搭档" and f"bell:host-unavailable:{ref}" in str(w.get("ref", "")) for w in wait),
                wait,
            )


class TestOpusNote12ObsoletePrCleanup(unittest.TestCase):
    def test_bound_known_pr_narrows_scope_and_main_base_or_other_repo_never_closed(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_unit

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-unit", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            records: list[dict[str, Any]] = [
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "副仓交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+web",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token('team/web#10')}:{'a' * 8}",
                    "by": "偏好", "stage": "3.1", "attempt": 1, "refs": [], "topic": "合并进基线",
                    "decision": "同意", "pr": "team/web#10", "head": "a" * 40, "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": [], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+web",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ]
            for rec in records:
                forge.add_comment(ref, render_record_comment("p12-unit", rec, rec["kind"]), author="alice")

            # Seed target PR team/web#10 + unrelated extra open PR on same branch (bound known_pr_id narrows!)
            # + same-number PR on main repo team/api#10 + unrelated PR targeting main branch
            forge.set_pr(
                ref, "3.1#1", pr_id="team/web#10", head="a" * 40, repo="team/web",
                branch="loopwork/team+api-1-3.1", base_branch=base,
            )
            forge.add_repo_pr(
                "team/web", pr_id="team/web#11", head="b" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
            )
            forge.add_repo_pr(
                "team/api", pr_id="team/api#10", head="c" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
            )
            forge.add_repo_pr(
                "team/web", pr_id="team/web#12", head="d" * 40,
                head_branch="loopwork/team+api-1-3.1-r2", base_branch="main", state="open",
            )

            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_unit(
                forge, fresh, folded, "3.1",
                current_attempt=3, current_branch="loopwork/team+api-1-3.1-r3", reason="test",
            )
            self.assertEqual(warns, [], warns)
            self.assertEqual([c["pr"] for c in closed], ["team/web#10"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/web", pr_id="team/web#10")["state"], "closed")
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/web", pr_id="team/web#11")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/api", pr_id="team/api#10")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#2", repo="team/web", pr_id="team/web#12")["state"], "open")

    def test_sync_cleanup_after_redo_then_normal_rework_preserves_active_lineage_pr(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_issue

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-sync", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            records: list[dict[str, Any]] = [
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#3", "by": "调度", "stage": "3.1", "attempt": 3,
                    "refs": [], "title": "t3", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#3/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:04Z",
                },
            ]
            for rec in records:
                forge.add_comment(ref, render_record_comment("p12-sync", rec, rec["kind"]), author="alice")

            forge.set_pr(ref, "3.1#1", pr_id="team/api#1", head="1" * 40, repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base)
            forge.set_pr(ref, "3.1#2", pr_id="team/api#2", head="2" * 40, repo="team/api", branch="loopwork/team+api-1-3.1-r2", base_branch=base)
            forge.carry_over_pr(ref, "3.1#2", "3.1#3")

            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
            self.assertEqual(warns, [])
            self.assertEqual([c["pr"] for c in closed], ["team/api#1"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1")["state"], "closed")
            self.assertEqual(forge.get_pr(ref, "3.1#2")["state"], "open")
            self.assertEqual(forge.get_pr(ref, "3.1#3")["state"], "open")

    def test_external_adapter_missing_base_branch_is_never_closed_blindly(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_unit

        class _NoBaseForge:
            self_hydrated_prs = False

            def __init__(self) -> None:
                self.close_calls = 0

            def get_pr(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                return {"pr": "team/api#99", "repo": "team/api", "state": "open", "merged": False, "base_branch": ""}

            def close_pr(self, *args: Any, **kwargs: Any) -> Any:
                self.close_calls += 1
                raise AssertionError("must not close PR with unknown base_branch on real adapter")

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-ext", "body", "alice", ["loop"])
            ref = iss["ref"]
            forge.add_comment(
                ref,
                render_record_comment(
                    "p12-ext",
                    {
                        "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                        "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                        "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                    },
                    "brief",
                ),
                author="alice",
            )
            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            ext = _NoBaseForge()
            closed, warns = cleanup_obsolete_prs_for_unit(
                ext, fresh, folded, "3.1", current_attempt=2, current_branch="loopwork/team+api-1-3.1-r2", reason="test"
            )
            self.assertEqual(closed, [])
            self.assertEqual(warns, [])
            self.assertEqual(ext.close_calls, 0)

    def test_r1_b1_brief_cleanup_get_issue_timeout_still_returns_rc0_with_warning(self) -> None:
        from xxn_lite_loop.commands_session import cmd_brief
        from xxn_lite_loop.forge import ForgeNetworkError
        import argparse, io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            forge = FakeForge(root / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-b1", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
            ):
                forge.add_comment(ref, render_record_comment("p12-b1", rec, rec["kind"]), author="alice")
            forge.set_pr(ref, "3.1#1", pr_id="team/api#10", head="1" * 40, repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base)

            orig_get_issue = forge.get_issue
            state = {"fail_after_brief": False}

            def _wrapped_get_issue(issue_ref: str) -> dict[str, Any]:
                if state["fail_after_brief"]:
                    raise ForgeNetworkError("simulated post-brief get_issue timeout", sent=None)
                return orig_get_issue(issue_ref)

            orig_add_comment = forge.add_comment

            def _wrapped_add_comment(*args: Any, **kwargs: Any) -> dict[str, Any]:
                c = orig_add_comment(*args, **kwargs)
                if "brief:3.1#2" in str(c.get("body", "")):
                    state["fail_after_brief"] = True
                return c

            forge.get_issue = _wrapped_get_issue  # type: ignore[method-assign]
            forge.add_comment = _wrapped_add_comment  # type: ignore[method-assign]

            old_cwd = os.getcwd()
            old_home = os.environ.get("XXN_LOOP_HOME")
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            try:
                os.environ["XXN_LOOP_HOME"] = str(loop_home)
                os.chdir(sched_dir)
                ns = argparse.Namespace(
                    action=None, issue=ref, stage="3.1", attempt=2, session="阶段",
                    key=None, refs="plan:v2", title=None, workdir=None,
                )
                with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                    rc = cmd_brief(ns, forge, {"owner": "alice", "repos": ["team/api"]})
            finally:
                os.chdir(old_cwd)
                if old_home is None:
                    os.environ.pop("XXN_LOOP_HOME", None)
                else:
                    os.environ["XXN_LOOP_HOME"] = old_home

            self.assertEqual(rc, 0, stderr_buf.getvalue())
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["key"], "brief:3.1#2")
            warns = payload.get("obsolete_pr_close_warnings") or []
            self.assertEqual(len(warns), 1, payload)
            self.assertEqual(warns[0]["stage"], "lookup")
            self.assertEqual(warns[0]["issue"], ref)
            self.assertIn("--cleanup-obsolete-prs", warns[0]["recovery"])
            self.assertIn("WARNING:", stderr_buf.getvalue())

    def test_r1_b2_repo_change_across_plan_versions_closes_old_repo_pr(self) -> None:
        from xxn_lite_loop.pr_hydration import cleanup_obsolete_prs_for_issue

        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "p12-b2-repo-change", "body", "alice", ["loop"])
            ref = iss["ref"]
            base = default_baseline_branch(iss)

            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/backend"}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段",
                    "workdir": {"team/backend": "~/.xxn-loop/work/team+api-1/3.1#1/team+backend", "team/web": "~/.xxn-loop/work/team+api-1/3.1#1/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段",
                    "workdir": {"team/backend": "~/.xxn-loop/work/team+api-1/3.1#2/team+backend", "team/web": "~/.xxn-loop/work/team+api-1/3.1#2/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref, render_record_comment("p12-b2-repo-change", rec, rec["kind"]), author="alice")

            forge.add_repo_pr(
                "team/backend", pr_id="team/backend#77", head="7" * 40,
                head_branch="loopwork/team+api-1-3.1", base_branch=base, state="open",
            )
            fresh = forge.get_issue(ref)
            folded = fold_issue(fresh, "alice")
            closed, warns = cleanup_obsolete_prs_for_issue(forge, fresh, folded)
            self.assertEqual(warns, [], warns)
            self.assertEqual([(c["issue"], c["repo"], c["pr"]) for c in closed], [(ref, "team/backend", "team/backend#77")])
            forge.reload()
            self.assertEqual(forge.get_pr(ref, "3.1#1", repo="team/backend", pr_id="team/backend#77")["state"], "closed")

            # Case B (R2 B2): plan v1 omits stage repo (defaults to main repo team/api), plan v2 switches to team/web + redo
            iss2 = forge.create_issue("team/api", "p12-b2-omitted-repo", "body", "alice", ["loop"])
            ref2 = iss2["ref"]
            base2 = default_baseline_branch(iss2)
            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段",
                    "workdir": {"team/api": "~/.xxn-loop/work/team+api-2/3.1#1/team+api", "team/web": "~/.xxn-loop/work/team+api-2/3.1#1/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-2-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"], "repo": "team/web"}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段",
                    "workdir": {"team/api": "~/.xxn-loop/work/team+api-2/3.1#2/team+api", "team/web": "~/.xxn-loop/work/team+api-2/3.1#2/team+web"},
                    "done_when": ["C1"], "branch": "loopwork/team+api-2-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref2, render_record_comment("p12-b2-omitted-repo", rec, rec["kind"]), author="alice")
            forge.add_repo_pr(
                "team/api", pr_id="team/api#78", head="8" * 40,
                head_branch="loopwork/team+api-2-3.1", base_branch=base2, state="open",
            )
            fresh2 = forge.get_issue(ref2)
            folded2 = fold_issue(fresh2, "alice")
            closed2, warns2 = cleanup_obsolete_prs_for_issue(forge, fresh2, folded2)
            self.assertEqual(warns2, [], warns2)
            self.assertEqual([(c["issue"], c["repo"], c["pr"]) for c in closed2], [(ref2, "team/api", "team/api#78")])
            forge.reload()
            self.assertEqual(forge.get_pr(ref2, "3.1#1", repo="team/api", pr_id="team/api#78")["state"], "closed")

    def test_r1_b3_guard_and_r1_b4_finished_issue_explicit_cleanup(self) -> None:
        from xxn_lite_loop.tooling import evaluate_guard_command

        # R1 B3: loop guard blocks partner on --cleanup-obsolete-prs and allows scheduler
        ok_partner, reason_partner, _ = evaluate_guard_command(
            "loop sync --issue team/api#1 --cleanup-obsolete-prs", role="搭档"
        )
        self.assertFalse(ok_partner)
        self.assertIn("cleanup-obsolete-prs", reason_partner)
        ok_partner_normal, _, _ = evaluate_guard_command("loop sync --issue team/api#1", role="搭档")
        self.assertTrue(ok_partner_normal)
        ok_sched, _, _ = evaluate_guard_command(
            "loop sync --issue team/api#1 --cleanup-obsolete-prs", role="调度"
        )
        self.assertTrue(ok_sched)

        # R1 B4: Finished (`loop:已结束`) issue owned by owner still cleans up via explicit --issue --cleanup-obsolete-prs,
        # while an issue assigned to another user is strictly skipped.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            sched_dir = loop_home / "roles" / "调度"
            sched_dir.mkdir(parents=True)
            store_path = root / "forge.json"
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")

            forge = FakeForge(store_path, default_author="alice")
            iss_done = forge.create_issue("team/api", "p12-done", "body", "alice", ["loop", "loop:已结束"])
            ref_done = iss_done["ref"]
            base_done = default_baseline_branch(iss_done)
            for rec in (
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "version": 1, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": [], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:00Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "title": "t1", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#1/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1", "at": "2026-12-06T00:00:01Z",
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v2", "by": "搭档", "stage": "", "refs": [],
                    "version": 2, "retro": False, "prod_verify": False, "review_limit": 2,
                    "follow_group": "", "redo": ["3.1"], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [{"id": "3.1", "name": "交付", "task": "做", "done_when": ["C1"]}],
                    "at": "2026-12-06T00:00:02Z",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#2", "by": "调度", "stage": "3.1", "attempt": 2,
                    "refs": ["plan:v2"], "title": "t2", "session": "阶段", "workdir": "~/.xxn-loop/work/team+api-1/3.1#2/team+api",
                    "done_when": ["C1"], "branch": "loopwork/team+api-1-3.1-r2", "at": "2026-12-06T00:00:03Z",
                },
            ):
                forge.add_comment(ref_done, render_record_comment("p12-done", rec, rec["kind"]), author="alice")
            forge.set_pr(
                ref_done, "3.1#1", pr_id="team/api#88", head="8" * 40,
                repo="team/api", branch="loopwork/team+api-1-3.1", base_branch=base_done,
            )

            # Another owner's finished issue must remain untouched
            iss_other = forge.create_issue("team/api", "p12-other", "body", "bob", ["loop", "loop:已结束"])
            ref_other = iss_other["ref"]
            forge.set_pr(
                ref_other, "3.1#1", pr_id="team/api#89", head="9" * 40,
                repo="team/api", branch="loopwork/team+api-2-3.1", base_branch=default_baseline_branch(iss_other),
            )

            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "sync", "--issue", ref_done, "--cleanup-obsolete-prs",
                ],
                cwd=str(sched_dir), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["synced"], [ref_done])
            self.assertEqual([c["pr"] for c in out["closed_obsolete_prs"]], ["team/api#88"])
            forge.reload()
            self.assertEqual(forge.get_pr(ref_done, "3.1#1")["state"], "closed")

            proc_other = subprocess.run(
                [
                    sys.executable, "-m", "xxn_lite_loop",
                    "--store", str(store_path), "--config", str(cfg_path),
                    "sync", "--issue", ref_other, "--cleanup-obsolete-prs",
                ],
                cwd=str(sched_dir), env=env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_other.returncode, 0, proc_other.stderr)
            self.assertEqual(json.loads(proc_other.stdout)["synced"], [])
            forge.reload()
            self.assertEqual(forge.get_pr(ref_other, "3.1#1")["state"], "open")


class TestRunScenariosObservationHardening(unittest.TestCase):
    def test_snapshot_prs_captures_repo_standalone_extra_prs(self) -> None:
        from gate.scenarios.run_scenarios import _snapshot_prs

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "forge.json"
            forge = FakeForge(store_path, default_author="alice")
            iss = forge.create_issue("team/api", "demo", "body", "alice", ["loop"])
            base = default_baseline_branch(iss)
            forge.add_repo_pr(
                "team/api",
                pr_id="team/api#77",
                head="7" * 40,
                head_branch="loopwork/team+api-1-3.1",
                base_branch=base,
                state="open",
            )
            snap = _snapshot_prs(store_path)
            self.assertIn(iss["ref"], snap)
            self.assertEqual(snap[iss["ref"]], {})
            repo_prs = snap.get("__repo_prs__", {}).get("team/api", [])
            self.assertEqual([p["pr"] for p in repo_prs], ["team/api#77"])

    def test_diff_write_log_detects_deletions_modifications_and_snapshot_tolerates_half_utf8(self) -> None:
        from gate.checker.indep_checker import CheckerViolation, check_after_write
        from gate.scenarios.run_scenarios import _diff_write_log, _snapshot_write_log

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            iss = forge.create_issue("team/api", "demo", "body", "alice", ["loop"])

            e1 = {"issue": iss["ref"], "comment_id": 1, "kind": "intake", "key": "intake", "digest": "a" * 64}
            e2 = {"issue": iss["ref"], "comment_id": 2, "kind": "run", "key": "run:1", "digest": "b" * 64}
            log_file = home / "write-log.jsonl"
            good_bytes = (
                json.dumps(e1, ensure_ascii=False) + "\n" + json.dumps(e2, ensure_ascii=False) + "\n"
            ).encode("utf-8")

            # 1) Truncated half multi-byte UTF-8 Chinese character at EOF must not raise UnicodeDecodeError
            half_utf8 = '{"issue":"team/api#1","comment_id":3,"kind":"开'.encode("utf-8")[:-1]
            log_file.write_bytes(good_bytes + half_utf8)
            snap = _snapshot_write_log(str(home))
            self.assertEqual(snap, [e1, e2])

            # 2) Deleting or modifying an existing log entry produces non-empty delta and fails rc=1 zero-write check
            log_file.write_bytes((json.dumps(e1, ensure_ascii=False) + "\n").encode("utf-8"))
            post_deleted = _snapshot_write_log(str(home))
            del_delta = _diff_write_log(snap, post_deleted)
            self.assertTrue(del_delta)
            with self.assertRaises(CheckerViolation) as caught_del:
                check_after_write(
                    forge.data,
                    str(home),
                    "alice",
                    ["loop", "record", "run", "--issue", iss["ref"]],
                    str(partner_dir),
                    {"rc": 1, "written_records": [], "body_changed": False, "body_changed_issues": [], "log_delta": del_delta},
                    "test-del",
                )
            self.assertEqual(caught_del.exception.code, "I5")

            e2_mod = dict(e2, digest="c" * 64)
            mod_delta = _diff_write_log(snap, [e1, e2_mod])
            self.assertTrue(mod_delta)
            with self.assertRaises(CheckerViolation) as caught_mod:
                check_after_write(
                    forge.data,
                    str(home),
                    "alice",
                    ["loop", "record", "run", "--issue", iss["ref"]],
                    str(partner_dir),
                    {"rc": 1, "written_records": [], "body_changed": False, "body_changed_issues": [], "log_delta": mod_delta},
                    "test-mod",
                )
            self.assertEqual(caught_mod.exception.code, "I5")


if __name__ == "__main__":
    unittest.main()
