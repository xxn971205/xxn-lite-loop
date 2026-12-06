"""Unit tests for Phase 3 deterministic R5 items (Opus Note 7, Astra B2)."""

from __future__ import annotations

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

        cfg_blanks = {"models": {"stage": "   ", "fix": "", "ruling": None, "follow": True, "retro": "\n\t"}}
        for role in ("阶段", "修复", "裁决", "跟进", "复盘"):
            self.assertIsNone(_model_for_role(cfg_blanks, role))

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
            self.assertEqual(acts1[0]["for"], f"host-unavailable:{ref}")

            # Record that bell -> subsequent evaluate_issue waits on 搭档 without emitting duplicate bell or 记收尾
            bell_rec = {
                "v": 1, "kind": "bell", "key": f"bell:host-unavailable:{ref}", "by": "调度",
                "stage": "", "refs": [], "to": "搭档", "for": f"host-unavailable:{ref}",
                "at": "2026-12-06T00:00:10Z",
            }
            forge.add_comment(ref, render_record_comment("d1-unit", bell_rec, "bell"), author="alice")
            folded_with_bell = fold_issue(forge.get_issue(ref), "alice")
            acts2, wait2 = evaluate_issue(folded_with_bell, cfg, host_sessions=None)
            self.assertEqual(acts2, [], acts2)
            self.assertTrue(any(w.get("on") == "搭档" and f"bell:host-unavailable:{ref}" in str(w.get("ref", "")) for w in wait2), wait2)

            # Once H6 recovers (even with follow still running), evaluate_issue emits 记收尾(完成)
            acts3, _ = evaluate_issue(folded_with_bell, cfg, host_sessions={f"{ref}:brief:跟进#1": {"state": "running"}})
            self.assertTrue(any(a.get("type") == "记收尾" and a.get("result") == "完成" for a in acts3), acts3)

    def test_check_d1_rejects_git_unstopped_mainline_even_when_host_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            forge = FakeForge(Path(td) / "forge.json", default_author="alice")
            ref = _seed_completed_issue(forge, stopped=False, with_follow=False)
            folded = fold_issue(forge.get_issue(ref), "alice")
            errs = check_d1_completion_conditions(folded, HostSessionSnapshot(trusted=True, sessions={}))
            self.assertTrue(any("stopped" in e and "3.1#1" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
