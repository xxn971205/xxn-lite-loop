"""Comprehensive tests for 0.3 cold-machine takeover-pending semantics & atomic `loop sync --adopt-log`
(Ruling #111 comment 7604970993 D1 clauses 1-6 + independent checker cross-checks)."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (str(SRC_DIR), str(CHECKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import indep_checker  # noqa: E402
from gate.tests.test_record_schema_hardening import (  # noqa: E402
    iter_field_mutations,
    make_issue_and_write_log,
    make_mutation_base_records,
)
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.action_recheck import collect_eval_inputs  # noqa: E402
from xxn_lite_loop.body_hash import issue_body_sha256  # noqa: E402
from xxn_lite_loop.commands_query import _run_adopt_log  # noqa: E402
from xxn_lite_loop.engine import (  # noqa: E402
    default_baseline_branch,
    default_work_branch,
    default_workdir,
    fold_issue,
    loop_next,
    loop_status,
)
from xxn_lite_loop.paths import encode_unit_dir_segment  # noqa: E402
from xxn_lite_loop.patrol_runtime import _is_ended_label_legitimate  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue, reconcile_issue_with_state  # noqa: E402
from xxn_lite_loop.schema import COMMON_FIELDS, KIND_SCHEMAS, ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    comment_semantic_hash,
    content_digest,
    derive_write_log_inflight,
    is_issue_takeover_pending,
)
from xxn_lite_loop.write_log_reconcile import _analyze_issue_write_log_entries  # noqa: E402

OWNER = "alice"
REPO = "team/api"
TS = "2026-12-06T00:00:00Z"


@contextmanager
def _chdir(path: Path) -> Iterator[None]:
    prev = os.getcwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(prev)


def _intake_rec() -> dict[str, Any]:
    return {
        "v": 1,
        "kind": "intake",
        "key": "intake",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "at": TS,
        "owner": OWNER,
        "source": "用户",
        "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    }


def _design_rec(body: str, *, version: int = 1, by: str = "搭档", stage: str = "", attempt: int | None = None, refs: list[str] | None = None) -> dict[str, Any]:
    h = issue_body_sha256(body)[:12]
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "design",
        "key": f"design:v{version}",
        "by": by,
        "stage": stage,
        "refs": list(refs or []),
        "at": TS,
        "version": version,
        "hash": h,
        "design_hash": h,
        "te_hash": h,
        "origin": "issue",
        "missing": [],
    }
    if attempt is not None:
        rec["attempt"] = attempt
    return rec


def _plan_rec(version: int = 1, *, retro: bool = False, follow_group: str = "") -> dict[str, Any]:
    return {
        "v": 1,
        "kind": "plan",
        "key": f"plan:v{version}",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "at": TS,
        "version": version,
        "tier": "定型",
        "retro": retro,
        "prod_verify": False,
        "follow_group": follow_group,
        "redo": [],
        "gates": {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
        "confirm": {"确认开工": "关", "合并进基线": "关"},
        "stages": [{"id": "3.1", "name": "交付 1", "task": "实现", "done_when": ["C1"]}],
        "review_limit": 2,
    }


def _brief_rec(unit: str, attempt: int, workdir: str, *, session: str = "阶段", branch: str | None = None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "v": 1,
        "kind": "brief",
        "key": f"brief:{unit}#{attempt}",
        "by": "调度",
        "stage": unit,
        "attempt": attempt,
        "refs": ["plan:v1"],
        "at": TS,
        "title": f"demo·{unit}",
        "session": session,
        "workdir": workdir,
        "done_when": ["C1"],
    }
    if branch:
        rec["branch"] = branch
    return rec


class _ColdMachineHarness:
    """In-process CLI harness simulating old-machine vs cold-machine `XXN_LOOP_HOME`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.store_path = root / "forge.json"
        self.config_path = root / "config.json"
        self.old_home = root / "old-home"
        self.cold_home = root / "cold-home"
        for h in (self.old_home, self.cold_home):
            for role in ("搭档", "调度", "巡检"):
                (h / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.config: dict[str, Any] = {"owner": OWNER, "repos": [REPO]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path, default_author=OWNER)

    def role_dir(self, home: Path, role: str) -> Path:
        d = home / "roles" / role
        d.mkdir(parents=True, exist_ok=True)
        return d

    def unit_dir(self, home: Path, issue_num: int, unit: str, attempt: int = 1) -> Path:
        d = home / "work" / f"team+api-{issue_num}" / f"{encode_unit_dir_segment(unit)}#{attempt}" / "team+api"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def seed_comment(
        self,
        ref: str,
        rec: dict[str, Any],
        body: str = "",
        *,
        home: Path | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rendered = render_record_comment("demo", rec, body or rec.get("kind", "record"))
        c = self.forge.add_comment(ref, rendered, author=OWNER)
        if home is not None and rec.get("kind") != "ledger":
            JsonlWriteLogStore(path=home / "write-log.jsonl").append(ref, c, rec, extra=extra)
        return c

    def run_cli(
        self,
        argv: list[str],
        *,
        home: Path,
        cwd: Path | None = None,
    ) -> tuple[int, str, str, list[dict[str, Any]]]:
        wl_path = home / "write-log.jsonl"
        before_entries = JsonlWriteLogStore(path=wl_path).load_all_entries() if wl_path.exists() else []
        eff_cwd = cwd or self.role_dir(home, "搭档")
        out_buf, err_buf = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in {"XXN_LOOP_SESSION_ROOT", "LOOP_STORE", "LOOP_CONFIG"}}
        env["XXN_LOOP_HOME"] = str(home)
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        with _chdir(eff_cwd), mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = loop_mod.main(full_argv)
        after_entries = JsonlWriteLogStore(path=wl_path).load_all_entries() if wl_path.exists() else []
        delta = self._compute_log_delta(before_entries, after_entries)
        self.forge.refresh()
        return rc, out_buf.getvalue(), err_buf.getvalue(), delta

    @staticmethod
    def _compute_log_delta(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rem_before = list(before)
        added: list[dict[str, Any]] = []
        for item in after:
            if item in rem_before:
                rem_before.remove(item)
            else:
                added.append({"op": "added", "entry": item})
        removed = [{"op": "removed", "entry": item} for item in rem_before]
        return [*removed, *added]


class TestColdMachineTakeover(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.h = _ColdMachineHarness(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_running_issue(self, title: str = "RunningDemo", *, body: str = "## 正文\n内容\n") -> tuple[str, int, Path]:
        iss = self.h.forge.create_issue(REPO, title, body, OWNER, ["loop"])
        ref = iss["ref"]
        num = int(iss["number"])
        work_dir = self.h.unit_dir(self.h.cold_home, num, "3.1", 1)
        branch = default_work_branch(iss, "3.1", 1)
        self.h.seed_comment(ref, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref, _design_rec(body), home=self.h.old_home)
        self.h.seed_comment(ref, _plan_rec(), home=self.h.old_home)
        self.h.seed_comment(ref, {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"}, home=self.h.old_home)
        self.h.seed_comment(ref, _brief_rec("3.1", 1, str(work_dir), branch=branch), home=self.h.old_home)
        return ref, num, work_dir

    # ------------------------------------------------------------------
    # D1.1: Priority over anomalies + 0 actions + patrol/next/status/reconcile
    # ------------------------------------------------------------------
    def test_d1_1_cold_machine_zero_actions_and_patrol_does_not_stop_old_session(self) -> None:
        ref, _, _ = self._create_running_issue("OldMachineRunning")
        # Another issue already logged on cold machine must NOT mask this issue's cold state
        other = self.h.forge.create_issue(REPO, "OtherLoggedOnCold", "body", OWNER, ["loop"])
        self.h.seed_comment(other["ref"], _intake_rec(), home=self.h.cold_home)

        before_store = self.h.store_path.read_bytes()

        # 1) `loop next` on cold machine: 0 actions, 1 waiting on 搭档 for <ref>:intake with "待接管"
        rc_nx, out_nx, err_nx, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_nx, 0, err_nx)
        nx = json.loads(out_nx)
        self.assertEqual(nx["actions"], [])
        self.assertEqual(len(nx["waiting"]), 1)
        w = nx["waiting"][0]
        self.assertEqual(w["on"], "搭档")
        self.assertEqual(w["ref"], f"{ref}:intake")
        self.assertIn("待接管", w["why"])
        self.assertIn("整体拷入该需求的全部条目", w["why"])
        # Cross-check with independent checker
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref, nx, step="cold-next",
        )

        # 2) `loop patrol` on cold machine with missing host session -> 0 findings (NO 对账不符, NO 失联), 0 Git writes
        rc_pat, out_pat, err_pat, _ = self.h.run_cli(
            ["patrol", "--issue", ref, "--ignore-grace"],
            home=self.h.cold_home,
            cwd=self.h.role_dir(self.h.cold_home, "巡检"),
        )
        self.assertEqual(rc_pat, 0, err_pat)
        pat = json.loads(out_pat)
        self.assertEqual(pat["findings"], [])
        self.assertEqual(pat["view_sync"], [])
        self.assertEqual(len(pat.get("takeover_pending") or []), 1)
        self.assertEqual(pat["takeover_pending"][0]["issue"], ref)
        self.assertEqual(self.h.store_path.read_bytes(), before_store, "cold patrol must emit zero Git writes")

        # 3) `loop reconcile` on cold machine reports takeover_pending=True and ok=True without write_log mismatches
        rc_rec, out_rec, err_rec, _ = self.h.run_cli(["reconcile", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_rec, 0, err_rec)
        rec_out = json.loads(out_rec)
        self.assertTrue(rec_out["ok"])
        self.assertTrue(rec_out["issues"][0]["takeover_pending"])
        self.assertEqual(rec_out["issues"][0]["checks"]["write_log"], "takeover_pending")
        self.assertEqual(self.h.store_path.read_bytes(), before_store)

    def test_d1_1_takeover_priority_beats_corrupted_external_close_body_hash_and_host_contradiction(self) -> None:
        # Build 4 cold-machine issues with each anomaly type + 1 ended issue
        cases: list[tuple[str, str]] = []

        # (a) Unvoided corrupted record on cold machine with running session
        ref_bad, _, _ = self._create_running_issue("ColdCorrupted")
        self.h.forge.add_comment(ref_bad, "**【Loop】坏**\n\n<!-- loop:v1\n{not-json\n-->", author=OWNER)
        cases.append((ref_bad, "坏记录"))

        # (b) Externally closed issue on cold machine with running session
        ref_ext, _, _ = self._create_running_issue("ColdExternalClose")
        self.h.forge.update_issue(ref_ext, state="closed")
        cases.append((ref_ext, "外部关闭"))

        # (c) Body hash mismatch on cold machine
        ref_body, _, _ = self._create_running_issue("ColdBodyMismatch", body="## 原始设计\nA\n")
        self.h.forge.update_issue(ref_body, body="## 被修改的正文\nB\n")
        cases.append((ref_body, "正文摘要"))

        # (d) Host contradiction on cold machine (stopped session still running on host)
        ref_host, num_host, wd_host = self._create_running_issue("ColdHostContradict")
        self.h.seed_comment(
            ref_host,
            {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度",
                "stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "reason": "stop", "refs": ["brief:3.1#1"], "at": TS,
            },
            home=self.h.old_home,
        )
        self.h.forge.set_session(f"{ref_host}:brief:3.1#1", state="running")
        cases.append((ref_host, "宿主状态矛盾"))

        # (e) Ended issue (`loop:已结束`) takes precedence over takeover_pending -> 0 actions, 0 waiting
        iss_end = self.h.forge.create_issue(REPO, "ColdEnded", "body", OWNER, ["loop", "loop:已结束"])
        ref_end = iss_end["ref"]
        self.h.seed_comment(ref_end, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(
            ref_end,
            {"v": 1, "kind": "close", "key": "close:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "result": "放弃", "reason": "done", "at_stage": ""},
            home=self.h.old_home,
        )
        self.h.forge.update_issue(ref_end, state="closed")

        # (f) Closing (`收尾中`) and Retro (`复盘中`) issues on cold machine are still takeover_pending
        iss_closing = self.h.forge.create_issue(REPO, "ColdClosing", "body", OWNER, ["loop"])
        ref_closing = iss_closing["ref"]
        self.h.seed_comment(ref_closing, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(
            ref_closing,
            {"v": 1, "kind": "close", "key": "close:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "result": "暂停", "reason": "p", "at_stage": ""},
            home=self.h.old_home,
        )

        before_store = self.h.store_path.read_bytes()
        for target_ref, expected_hint in cases:
            with self.subTest(ref=target_ref, hint=expected_hint):
                rc, out, err, _ = self.h.run_cli(["next", "--issue", target_ref], home=self.h.cold_home)
                self.assertEqual(rc, 0, err)
                nx = json.loads(out)
                self.assertEqual(nx["actions"], [], f"cold {target_ref} must emit 0 actions even with {expected_hint}")
                self.assertEqual(len(nx["waiting"]), 1)
                self.assertEqual(nx["waiting"][0]["on"], "搭档")
                self.assertEqual(nx["waiting"][0]["ref"], f"{target_ref}:intake")
                self.assertIn("待接管", nx["waiting"][0]["why"])
                self.assertIn(expected_hint, nx["waiting"][0]["why"])
                indep_checker.check_after_next(
                    self.h.store_path, self.h.cold_home, OWNER, target_ref, nx, step=f"cold-{expected_hint}",
                )

                # Patrol must NOT record any bell/patrol finding for these cold anomalies
                rc_p, out_p, err_p, _ = self.h.run_cli(
                    ["patrol", "--issue", target_ref, "--ignore-grace"],
                    home=self.h.cold_home,
                    cwd=self.h.role_dir(self.h.cold_home, "巡检"),
                )
                self.assertEqual(rc_p, 0, err_p)
                pat = json.loads(out_p)
                if target_ref == ref_ext:
                    finding, = pat["findings"]
                    self.assertFalse(finding["recorded"])
                    self.assertIn("closed_without_ended_label", str(finding["evidence"]))
                else:
                    self.assertEqual(pat["findings"], [])
                self.assertEqual(pat["takeover_pending"][0]["issue"], target_ref)

        # Closing issue is also takeover_pending
        rc_cl, out_cl, err_cl, _ = self.h.run_cli(["next", "--issue", ref_closing], home=self.h.cold_home)
        self.assertEqual(rc_cl, 0, err_cl)
        nx_cl = json.loads(out_cl)
        self.assertEqual(nx_cl["actions"], [])
        self.assertEqual(nx_cl["waiting"][0]["ref"], f"{ref_closing}:intake")
        self.assertIn("待接管", nx_cl["waiting"][0]["why"])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref_closing, nx_cl, step="cold-closing",
        )

        # Ended issue has 0 actions and 0 waiting (not takeover_pending)
        rc_end, out_end, err_end, _ = self.h.run_cli(["next", "--issue", ref_end], home=self.h.cold_home)
        self.assertEqual(rc_end, 0, err_end)
        nx_end = json.loads(out_end)
        self.assertEqual(nx_end["actions"], [])
        self.assertEqual(nx_end["waiting"], [])
        self.assertEqual(self.h.store_path.read_bytes(), before_store)

    def test_d1_1_historical_voided_corrupt_record_does_not_resurrect_on_cold_machine(self) -> None:
        ref, _, _ = self._create_running_issue("VoidedCorruptHistory")
        bad_c = self.h.forge.add_comment(ref, "**【Loop】坏**\n\n<!-- loop:v1\n{bad\n-->", author=OWNER)
        self.h.seed_comment(
            ref,
            {"v": 1, "kind": "void", "key": f"void:{bad_c['id']}", "by": "搭档", "stage": "", "refs": [], "at": TS, "comment": bad_c["id"], "reason": "修"},
            home=self.h.old_home,
        )
        # On cold machine, bad_c is voided via require_logged=False and does not show as unvoided corrupted
        rc, out, err, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc, 0, err)
        nx = json.loads(out)
        self.assertEqual(nx["actions"], [])
        self.assertNotIn("坏记录", nx["waiting"][0]["why"])

        # Adopt log succeeds cleanly and preserves void chain
        rc_ad, out_ad, err_ad, delta = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_ad, 0, err_ad)
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "sync", "--adopt-log", "--issue", ref],
            self.h.role_dir(self.h.cold_home, "搭档"),
            {"rc": rc_ad, "stdout": out_ad, "log_delta": delta},
            step="adopt-voided-history",
        )

    # ------------------------------------------------------------------
    # D1.2: In-flight sub-comment takeover rebuilds brief_key & semantic_hash
    # ------------------------------------------------------------------
    def test_d1_2_inflight_subcomment_takeover_rebuilds_brief_key_and_semantic_hash_without_stopping_session(self) -> None:
        ref, _, _ = self._create_running_issue("InflightSubcommentTakeover")
        # Stage 3.1#1 posted an in-flight review sub-comment before terminal receipt
        rev_rec = {
            "v": 1,
            "kind": "review",
            "key": "review:3.1#1-r1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "round": 1,
            "blocking": 0,
            "pass": True,
            "refs": ["brief:3.1#1"],
            "at": TS,
        }
        rev_c = self.h.seed_comment(ref, rev_rec, body="第 1 轮评审通过", home=self.h.old_home)

        # Before adopt: cold machine outputs 0 actions + waiting(搭档, 待接管)
        rc_pre, out_pre, err_pre, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_pre, 0, err_pre)
        nx_pre = json.loads(out_pre)
        self.assertEqual(nx_pre["actions"], [])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref, nx_pre, step="inflight-cold-pre",
        )

        # Partner runs `--adopt-log`
        store_before = self.h.store_path.read_bytes()
        rc_ad, out_ad, err_ad, delta = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_ad, 0, err_ad)
        self.assertEqual(self.h.store_path.read_bytes(), store_before, "--adopt-log must emit zero platform writes")
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "sync", "--adopt-log", "--issue", ref],
            self.h.role_dir(self.h.cold_home, "搭档"),
            {"rc": rc_ad, "stdout": out_ad, "log_delta": delta},
            step="adopt-inflight-subcomment",
        )

        # Inspect adopted log entry for rev_c: MUST have brief_key & semantic_hash, MUST NOT fabricate pre_write_max_comment_id or plan_hash
        wl = JsonlWriteLogStore(path=self.h.cold_home / "write-log.jsonl")
        entries = wl.load_issue_entries(ref)
        rev_entry = entries[int(rev_c["id"])]
        self.assertEqual(rev_entry.get("brief_key"), f"{ref}:brief:3.1#1")
        self.assertEqual(rev_entry.get("semantic_hash"), comment_semantic_hash(rev_c))
        self.assertNotIn("pre_write_max_comment_id", rev_entry)
        self.assertNotIn("plan_hash", rev_entry)
        self.assertTrue(rev_entry.get("adopted"))

        # After adopt: derive_write_log_inflight recognizes rev_c as in-flight and `loop next` does NOT stop session
        iss = self.h.forge.get_issue(ref)
        inflight = derive_write_log_inflight(iss, OWNER, wl.load_all_entries())
        self.assertIn(int(rev_c["id"]), inflight.partial_cids)

        self.h.forge.set_session(f"{ref}:brief:3.1#1", state="running")
        rc_post, out_post, err_post, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_post, 0, err_post)
        nx_post = json.loads(out_post)
        self.assertFalse(any(a.get("type") == "结束会话" for a in nx_post["actions"]), nx_post)
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref, nx_post, step="inflight-cold-post",
        )

        # Idempotent second run -> status="已存在", 0 writes
        wl_bytes_before = (self.h.cold_home / "write-log.jsonl").read_bytes()
        rc_idem, out_idem, err_idem, delta_idem = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_idem, 0, err_idem)
        self.assertEqual(json.loads(out_idem)["status"], "已存在")
        self.assertEqual(delta_idem, [])
        self.assertEqual((self.h.cold_home / "write-log.jsonl").read_bytes(), wl_bytes_before)

    # ------------------------------------------------------------------
    # D1.3 & D1.4: Duplicate-key rejection, partner takeover `loop void`,
    # corrupted==0 rehearsal, and strict Attack 1/2/3 restoration after adopt
    # ------------------------------------------------------------------
    def test_d1_3_and_d1_4_duplicate_review_rejected_then_takeover_void_then_adopt_and_strict_reconcile(self) -> None:
        ref, _, _ = self._create_running_issue("DuplicateReviewDeadlock")
        rev_rec = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
            "stage": "3.1", "attempt": 1, "round": 1, "blocking": 0, "pass": True,
            "refs": ["brief:3.1#1"], "at": TS,
        }
        rev_c1 = self.h.seed_comment(ref, rev_rec, body="评审 1", home=self.h.old_home)
        rev_c2 = self.h.seed_comment(ref, rev_rec, body="评审 1 重复投递", home=self.h.old_home)

        # 1) `--adopt-log` MUST reject duplicate key BEFORE construction (rc=1, zero writes)
        wl_path = self.h.cold_home / "write-log.jsonl"
        rc_dup, _, err_dup, delta_dup = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_dup, 1)
        self.assertEqual(delta_dup, [])
        self.assertFalse(wl_path.exists())
        self.assertIn("review:3.1#1-r1", err_dup)
        self.assertIn(str(rev_c2["id"]), err_dup)
        self.assertIn("整体拷入该需求的全部条目", err_dup)

        # 2) Partner executes `loop void` while takeover_pending -> allowed, writes `takeover_void: True`, skips view sync
        pre_labels = list(self.h.forge.get_issue(ref)["labels"])
        rc_void, out_void, err_void, delta_void = self.h.run_cli(
            ["void", "--issue", ref, "--comment", str(rev_c2["id"]), "--reason", "作废重复评审"],
            home=self.h.cold_home,
        )
        self.assertEqual(rc_void, 0, err_void)
        self.assertIn("新记", out_void)
        self.assertEqual(self.h.forge.get_issue(ref)["labels"], pre_labels, "takeover void must not overwrite labels")
        self.assertFalse(
            any("ledger" in str(c.get("body", "")) for c in self.h.forge.get_issue(ref)["comments"]),
            "takeover void must not write ledger comment",
        )
        self.assertEqual(len(delta_void), 1)
        void_entry = delta_void[0]["entry"]
        self.assertTrue(void_entry.get("takeover_void"))
        self.assertEqual(void_entry.get("kind"), "void")
        self.assertEqual(void_entry.get("key"), f"void:{rev_c2['id']}")

        # Independent checker validates partner takeover_void write
        void_cid = int(void_entry["comment_id"])
        void_rec_written = {
            "v": 1, "kind": "void", "key": f"void:{rev_c2['id']}", "by": "搭档",
            "comment": rev_c2["id"], "comment_id": void_cid, "issue": ref,
        }
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "void", "--issue", ref, "--comment", str(rev_c2["id"]), "--reason", "作废重复评审"],
            self.h.role_dir(self.h.cold_home, "搭档"),
            {"rc": rc_void, "stdout": out_void, "written_records": [void_rec_written], "log_delta": delta_void},
            step="takeover-void",
        )

        # 3) Issue is STILL takeover_pending when only `takeover_void` entry exists
        wl_cold = JsonlWriteLogStore(path=wl_path)
        self.assertTrue(is_issue_takeover_pending(self.h.forge.get_issue(ref), OWNER, wl_cold.load_all_entries()))
        rc_nx2, out_nx2, _, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_nx2, 0)
        nx2 = json.loads(out_nx2)
        self.assertEqual(nx2["actions"], [])
        self.assertIn("待接管", nx2["waiting"][0]["why"])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref, nx2, step="post-takeover-void-still-cold",
        )

        # 4) Now `--adopt-log` succeeds, keeping the existing `takeover_void` line without duplicating comment_id
        rc_ad, out_ad, err_ad, delta_ad = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_ad, 0, err_ad)
        ad_payload = json.loads(out_ad)
        self.assertEqual(ad_payload["status"], "新记")
        self.assertEqual(ad_payload["kept_takeover_void_ids"], [void_cid])
        self.assertNotIn(void_cid, ad_payload["adopted_comment_ids"])
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "sync", "--adopt-log", "--issue", ref],
            self.h.role_dir(self.h.cold_home, "搭档"),
            {"rc": rc_ad, "stdout": out_ad, "log_delta": delta_ad},
            step="adopt-after-takeover-void",
        )

        # 5) Strict Attack 1/2/3 is restored immediately after adopt; tampering fails reconcile & `--adopt-log` rejects washing
        self.assertFalse(is_issue_takeover_pending(self.h.forge.get_issue(ref), OWNER, wl_cold.load_all_entries()))
        self.h.seed_comment(ref, {"v": 1, "kind": "run", "key": "run:2", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "off"}, home=None)
        rep = reconcile_issue(self.h.forge.get_issue(ref), OWNER, write_log=wl_cold, check_body=False, check_worktrees=False)
        self.assertFalse(rep.ok)
        self.assertEqual(rep.checks["write_log"], "fail")

        wl_bytes_tamper = wl_path.read_bytes()
        rc_wash, _, err_wash, delta_wash = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_wash, 1)
        self.assertEqual(delta_wash, [])
        self.assertEqual(wl_path.read_bytes(), wl_bytes_tamper)
        self.assertIn("洗白", err_wash)

    def test_d1_4_rehearsal_rejects_folded_corrupted_record_and_cli_flag_rules(self) -> None:
        # Valid JSON comment that becomes CorruptedRecord during fold_issue (unauthorized role I5: 阶段 writing plan)
        ref, _, _ = self._create_running_issue("FoldCorruptedRehearsal")
        unauth_rec = {
            "v": 1, "kind": "plan", "key": "plan:v99", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": [], "at": TS, "version": 99, "stages": [{"id": "3.1", "name": "x", "task": "x", "done_when": ["C1"]}],
        }
        bad_c = self.h.seed_comment(ref, unauth_rec, home=self.h.old_home)

        wl_path = self.h.cold_home / "write-log.jsonl"
        rc_bad, _, err_bad, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_bad, 1)
        self.assertFalse(wl_path.exists())
        self.assertIn(str(bad_c["id"]), err_bad)
        self.assertIn("loop void", err_bad)

        # CLI restrictions: missing --issue, mutual exclusion with --cleanup-obsolete-prs, non-partner role
        rc_no_iss, _, err_no_iss, _ = self.h.run_cli(["sync", "--adopt-log"], home=self.h.cold_home)
        self.assertEqual(rc_no_iss, 1)
        self.assertIn("--issue", err_no_iss)

        rc_mutex, _, err_mutex, _ = self.h.run_cli(
            ["sync", "--adopt-log", "--cleanup-obsolete-prs", "--issue", ref], home=self.h.cold_home
        )
        self.assertEqual(rc_mutex, 1)
        self.assertIn("互斥", err_mutex)

        for role in ("调度", "巡检"):
            rc_role, _, err_role, _ = self.h.run_cli(
                ["sync", "--adopt-log", "--issue", ref],
                home=self.h.cold_home,
                cwd=self.h.role_dir(self.h.cold_home, role),
            )
            self.assertEqual(rc_role, 1)
            self.assertIn("搭档", err_role)

        # Tampered local takeover_void comment on platform must be rejected by --adopt-log (no washing)
        rc_v, _, err_v, delta_v = self.h.run_cli(
            ["void", "--issue", ref, "--comment", str(bad_c["id"]), "--reason", "作废坏记录"],
            home=self.h.cold_home,
        )
        self.assertEqual(rc_v, 0, err_v)
        tv_cid = int(delta_v[0]["entry"]["comment_id"])
        orig_tv_body = next(
            str(c["body"]) for c in self.h.forge.get_issue(ref)["comments"] if c.get("id") == tv_cid
        )
        self.h.forge.update_comment(ref, tv_cid, orig_tv_body + "\nTAMPERED")
        wl_before_tamper = wl_path.read_bytes()
        rc_tv_tamper, _, err_tv_tamper, delta_tv_tamper = self.h.run_cli(
            ["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home
        )
        self.assertEqual(rc_tv_tamper, 1)
        self.assertEqual(delta_tv_tamper, [])
        self.assertEqual(wl_path.read_bytes(), wl_before_tamper)
        self.assertIn("篡改", err_tv_tamper)

    # ------------------------------------------------------------------
    # D1.5: Atomic replacement preserves other issues' exact raw bytes,
    # invalidates cache, retries transient reader lock, and returns rc=3 on failure
    # ------------------------------------------------------------------
    def test_d1_5_atomic_replace_preserves_other_issue_raw_bytes_invalidates_cache_retries_and_rc3_on_fail(self) -> None:
        ref, _, _ = self._create_running_issue("AtomicReplaceDemo")
        wl_path = self.h.cold_home / "write-log.jsonl"

        # Seed other-issue raw bytes with custom key order, extra spaces, and literal unicode escapes
        other_raw_1 = b'{"comment_id":  9001, "issue": "other/repo#7", "key": "intake", "kind": "intake", "digest": "aaa", "note": "\\u4fdd\\u7559\\u539f\\u5b57\\u8282"}\n'
        other_raw_2 = b'{"kind": "plan",   "issue": "other/repo#8", "comment_id": 9002, "key": "plan:v1", "digest": "bbb"}\n'
        initial_raw = other_raw_1 + other_raw_2
        wl_path.write_bytes(initial_raw)

        # Warm up JsonlWriteLogStore cache before atomic replace
        store = JsonlWriteLogStore(path=wl_path)
        self.assertEqual(len(store.load_all_entries()), 2)

        # 1) Persistent replace failure -> rc=3 (NOT rc=4), original file untouched, zero leftover tmp files
        with mock.patch("xxn_lite_loop.write_log.os.replace", side_effect=PermissionError("WinError 32 busy")), mock.patch(
            "xxn_lite_loop.write_log.time.sleep", return_value=None
        ):
            rc_fail, out_fail, err_fail, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_fail, 3, f"expected rc=3 on atomic replace failure, got rc={rc_fail} err={err_fail}")
        self.assertEqual(json.loads(out_fail)["exit_code"], 3)
        self.assertEqual(wl_path.read_bytes(), initial_raw, "original write-log.jsonl must remain unchanged on replace failure")
        leftover_tmps = list(self.h.cold_home.glob("*.adopt-*.tmp"))
        self.assertEqual(leftover_tmps, [], f"leftover temp files found: {leftover_tmps}")

        # 2) Transient Windows reader lock (2 PermissionErrors then success) -> retries succeed & preserves other bytes verbatim
        real_replace = os.replace
        attempts = {"n": 0}

        def _flaky_replace(src: Any, dst: Any) -> None:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise PermissionError("simulated Windows reader lock")
            real_replace(src, dst)

        with mock.patch("xxn_lite_loop.write_log.os.replace", side_effect=_flaky_replace), mock.patch(
            "xxn_lite_loop.write_log.time.sleep", return_value=None
        ):
            rc_ok, out_ok, err_ok, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(attempts["n"], 3)
        new_raw = wl_path.read_bytes()
        self.assertTrue(new_raw.startswith(initial_raw), "other issues' raw bytes must be preserved verbatim at prefix")
        self.assertEqual(list(self.h.cold_home.glob("*.adopt-*.tmp")), [])

        # Direct store-level cache invalidation check
        other_raw_after = wl_path.read_bytes()
        store2 = JsonlWriteLogStore(path=wl_path)
        before_cnt = len(store2.load_all_entries())
        store2.atomic_adopt_issue_entries(
            "extra/repo#99",
            [{"issue": "extra/repo#99", "comment_id": 500, "key": "intake", "kind": "intake", "digest": "ccc", "adopted": True, "at": TS}],
        )
        self.assertTrue(wl_path.read_bytes().startswith(other_raw_after))
        after_entries = store2.load_all_entries()
        self.assertEqual(len(after_entries), before_cnt + 1)
        self.assertEqual(after_entries[-1]["issue"], "extra/repo#99")

    # ------------------------------------------------------------------
    # D1.6: Single-issue write gates reject Stage A (rc=1); batch sync skips
    # ------------------------------------------------------------------
    def test_d1_6_single_write_entries_reject_and_batch_sync_skips_takeover_pending(self) -> None:
        # Hot issue logged on cold_home
        iss_hot = self.h.forge.create_issue(REPO, "HotOnCold", "body", OWNER, ["loop"])
        ref_hot = iss_hot["ref"]
        self.h.seed_comment(ref_hot, _intake_rec(), home=self.h.cold_home)

        # Cold issue NOT logged on cold_home
        ref_cold, num_cold, _ = self._create_running_issue("ColdBlockedWrites")
        cold_unit_dir = self.h.unit_dir(self.h.cold_home, num_cold, "3.1", 1)
        # Update brief workdir on cold issue so unit workdir checks would pass if not blocked by takeover
        iss_cold_obj = self.h.forge.get_issue(ref_cold)
        base_br = default_baseline_branch(iss_cold_obj)
        head_br = default_work_branch(iss_cold_obj, "3.1", 1)
        self.h.forge.set_pr(ref_cold, "3.1#1", pr_id="team/api#77", head="a" * 40, repo=REPO, branch=head_br, base_branch=base_br)

        # Prepare small input files
        run_md = self.h.root / "run.md"
        run_md.write_text('---\nstate: "off"\n---\n暂停\n', encoding="utf-8")
        design_md = self.h.root / "design.md"
        design_md.write_text("# 需求说明\nX\n# 设计\nY\n# 测试期望\nZ\n", encoding="utf-8")
        rcpt_md = self.h.root / "rcpt.md"
        rcpt_md.write_text("---\nstatus: 卡住\nreason: 缺信息\n---\n卡住\n", encoding="utf-8")

        before_store = self.h.store_path.read_bytes()
        before_wl = (self.h.cold_home / "write-log.jsonl").read_bytes()

        # Every single-issue write command MUST reject rc=1 with zero Git/write-log writes
        blocked_cmds: list[tuple[str, list[str], Path]] = [
            ("record run", ["record", "run", "--issue", ref_cold, "--file", str(run_md)], self.h.role_dir(self.h.cold_home, "搭档")),
            ("design", ["design", "--issue", ref_cold, "--file", str(design_md)], self.h.role_dir(self.h.cold_home, "搭档")),
            ("close", ["close", "--issue", ref_cold, "--result", "暂停", "--reason", "test"], self.h.role_dir(self.h.cold_home, "搭档")),
            ("brief", ["brief", "--issue", ref_cold, "--stage", "3.1", "--attempt", "2", "--session", "阶段"], self.h.role_dir(self.h.cold_home, "调度")),
            ("stop", ["stop", "--action", f"stop:{ref_cold}:3.1#1"], self.h.role_dir(self.h.cold_home, "调度")),
            ("merge", ["merge", "--action", f"merge:{ref_cold}:3.1#1"], self.h.role_dir(self.h.cold_home, "调度")),
            ("sync --issue", ["sync", "--issue", ref_cold], self.h.role_dir(self.h.cold_home, "搭档")),
            ("sync --issue --cleanup", ["sync", "--issue", ref_cold, "--cleanup-obsolete-prs"], self.h.role_dir(self.h.cold_home, "调度")),
            ("patrol --record-finding", ["patrol", "--issue", ref_cold, "--record-finding", "失联", "--target", "brief:3.1#1"], self.h.role_dir(self.h.cold_home, "巡检")),
        ]
        for label, argv, cwd in blocked_cmds:
            with self.subTest(cmd=label):
                rc, _, err, _ = self.h.run_cli(argv, home=self.h.cold_home, cwd=cwd)
                self.assertEqual(rc, 1, f"{label} must fail Stage A rc=1 on cold takeover_pending")
                self.assertIn("待接管", err)
                self.assertIn("整体拷入该需求的全部条目", err)
                self.assertEqual(self.h.store_path.read_bytes(), before_store, f"{label} mutated store!")
                self.assertEqual((self.h.cold_home / "write-log.jsonl").read_bytes(), before_wl, f"{label} mutated write-log!")

        # Follow write gates (`follow send`, `follow cursor --save-poll-cursor`, `follow poll --save-empty-cursor`)
        iss_fol = self.h.forge.create_issue(REPO, "ColdFollowIssue", "body", OWNER, ["loop"])
        ref_fol = iss_fol["ref"]
        num_fol = int(iss_fol["number"])
        fol_dir = self.h.unit_dir(self.h.cold_home, num_fol, "跟进", 1)
        self.h.seed_comment(ref_fol, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref_fol, _plan_rec(follow_group="联调群"), home=self.h.old_home)
        self.h.seed_comment(
            ref_fol,
            {"v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "action": "开始", "group": "联调群"},
            home=self.h.old_home,
        )
        self.h.seed_comment(ref_fol, _brief_rec("跟进", 1, str(fol_dir), session="跟进"), home=self.h.old_home)
        reply_md = self.h.root / "reply.md"
        reply_md.write_text("【ColdFollowIssue】12月6日上午：进展正常。\n", encoding="utf-8")

        rc_fs, _, err_fs, _ = self.h.run_cli(
            ["follow", "send", "--issue", ref_fol, "--group", "联调群", "--file", str(reply_md), "--scenario", "normal", "--dry-run"],
            home=self.h.cold_home,
            cwd=fol_dir,
        )
        self.assertEqual(rc_fs, 1)
        self.assertIn("待接管", err_fs)

        rc_fc, _, err_fc, _ = self.h.run_cli(
            ["follow", "cursor", "--issue", ref_fol, "--group", "联调群", "--expected-cursor", "", "--save-poll-cursor", "c1"],
            home=self.h.cold_home,
            cwd=fol_dir,
        )
        self.assertEqual(rc_fc, 1)
        self.assertIn("待接管", err_fc)

        rc_fp, _, err_fp, _ = self.h.run_cli(
            ["follow", "poll", "--issue", ref_fol, "--save-empty-cursor"],
            home=self.h.cold_home,
            cwd=fol_dir,
        )
        self.assertEqual(rc_fp, 1)
        self.assertIn("待接管", err_fp)

        # Receipt & pr create on cold issue whose brief workdir points to cold_home
        iss_u = self.h.forge.create_issue(REPO, "ColdUnitWrites", "body", OWNER, ["loop"])
        ref_u = iss_u["ref"]
        num_u = int(iss_u["number"])
        u_dir = self.h.unit_dir(self.h.cold_home, num_u, "3.1", 1)
        self.h.seed_comment(ref_u, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref_u, _plan_rec(), home=self.h.old_home)
        self.h.seed_comment(ref_u, _brief_rec("3.1", 1, str(u_dir), branch=default_work_branch(iss_u, "3.1", 1)), home=self.h.old_home)

        rc_rcpt, _, err_rcpt, _ = self.h.run_cli(
            ["receipt", "--brief", f"{ref_u}:brief:3.1#1", "--file", str(rcpt_md)],
            home=self.h.cold_home,
            cwd=u_dir,
        )
        self.assertEqual(rc_rcpt, 1)
        self.assertIn("待接管", err_rcpt)

        rc_pr, _, err_pr, _ = self.h.run_cli(
            ["pr", "create", "--brief", f"{ref_u}:brief:3.1#1", "--title", "demo"],
            home=self.h.cold_home,
            cwd=u_dir,
        )
        self.assertEqual(rc_pr, 1)
        self.assertIn("待接管", err_pr)

        # Batch `loop sync` (without --issue): syncs hot issue, skips all cold takeover_pending issues with zero writes
        cold_comments_before = {r: list(self.h.forge.get_issue(r)["comments"]) for r in (ref_cold, ref_fol, ref_u)}
        rc_batch, out_batch, err_batch, _ = self.h.run_cli(["sync"], home=self.h.cold_home)
        self.assertEqual(rc_batch, 0, err_batch)
        batch_data = json.loads(out_batch)
        self.assertEqual(batch_data["synced"], [ref_hot])
        skipped = set(batch_data.get("skipped_takeover_pending") or [])
        self.assertEqual(skipped, {ref_cold, ref_fol, ref_u})
        for r in (ref_cold, ref_fol, ref_u):
            self.assertEqual(self.h.forge.get_issue(r)["comments"], cold_comments_before[r])

    def test_d2_4_cold_issue_without_intake_requires_adopt_before_intake_and_blocks_void(self) -> None:
        # Cold issue has a non-intake Loop comment (e.g. plan) but no intake
        iss = self.h.forge.create_issue(REPO, "ColdNoIntake", "body", OWNER, ["loop"])
        ref = iss["ref"]
        c_plan = self.h.seed_comment(ref, _plan_rec(), home=self.h.old_home)

        # `loop record intake` is rejected until adopted (Ruling D2.4)
        rc_in, _, err_in, _ = self.h.run_cli(["record", "intake", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_in, 1)
        self.assertIn("待接管", err_in)

        # `loop void` without intake is also rejected (matches indep_checker)
        rc_v, _, err_v, _ = self.h.run_cli(
            ["void", "--issue", ref, "--comment", str(c_plan["id"]), "--reason", "r"],
            home=self.h.cold_home,
        )
        self.assertEqual(rc_v, 1)
        self.assertIn("intake", err_v)

        # `loop sync --adopt-log` succeeds without intake, then `loop record intake` succeeds
        rc_ad, out_ad, err_ad, delta_ad = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_ad, 0, err_ad)
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "sync", "--adopt-log", "--issue", ref],
            self.h.role_dir(self.h.cold_home, "搭档"),
            {"rc": rc_ad, "stdout": out_ad, "log_delta": delta_ad},
            step="adopt-no-intake",
        )
        rc_in2, out_in2, err_in2, _ = self.h.run_cli(["record", "intake", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_in2, 0, err_in2)
        self.assertIn("新记", out_in2)

    def test_unauthorized_inflight_subcomment_and_unclosed_loop_block_rejected(self) -> None:
        # Case 1: Unauthorized in-flight sub-comment (`by=修复` writing stage 1 `design`) must NOT bypass `--adopt-log`
        iss1 = self.h.forge.create_issue(REPO, "UnauthorizedInflight", "body", OWNER, ["loop"])
        ref1 = iss1["ref"]
        self.h.seed_comment(ref1, _intake_rec(), home=self.h.old_home)
        wd1 = self.h.unit_dir(self.h.cold_home, int(iss1["number"]), "1", 1)
        self.h.seed_comment(ref1, _brief_rec("1", 1, str(wd1)), home=self.h.old_home)
        bad_design = self.h.seed_comment(
            ref1,
            _design_rec("body", by="修复", stage="1", attempt=1, refs=["brief:1#1"]),
            home=self.h.old_home,
        )
        wl_path = self.h.cold_home / "write-log.jsonl"
        rc1, _, err1, delta1 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc1, 1)
        self.assertEqual(delta1, [])
        self.assertFalse(wl_path.exists())
        self.assertIn(str(bad_design["id"]), err1)
        self.assertIn("loop void", err1)
        # Even if logged directly, derive_write_log_inflight must NOT hide unauthorized sub-comments
        old_entries = JsonlWriteLogStore(path=self.h.old_home / "write-log.jsonl").load_all_entries()
        self.assertNotIn(
            bad_design["id"],
            derive_write_log_inflight(self.h.forge.get_issue(ref1), OWNER, old_entries).partial_cids,
        )

        # Case 2: Unclosed `<!-- loop:v1` block alongside valid intake -> `--adopt-log` MUST reject with rc=1, zero writes
        iss2 = self.h.forge.create_issue(REPO, "UnclosedBlockWithIntake", "body", OWNER, ["loop"])
        ref2 = iss2["ref"]
        self.h.seed_comment(ref2, _intake_rec(), home=self.h.old_home)
        bad_unclosed = self.h.forge.add_comment(ref2, '<!-- loop:v1\n{"v":1,"kind":"plan"', author=OWNER)
        rc2, _, err2, delta2 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref2], home=self.h.cold_home)
        self.assertEqual(rc2, 1)
        self.assertEqual(delta2, [])
        self.assertFalse(wl_path.exists())
        self.assertIn(str(bad_unclosed["id"]), err2)
        self.assertIn("loop void", err2)

        # Case 3: Issue with ONLY an unclosed `<!-- loop:v1` block -> cold `loop next` MUST emit takeover waiting
        iss3 = self.h.forge.create_issue(REPO, "OnlyUnclosedBlock", "body", OWNER, ["loop"])
        ref3 = iss3["ref"]
        self.h.forge.add_comment(ref3, '<!-- loop:v1\n{"v":1,"kind":"plan"', author=OWNER)
        rc3, out3, err3, _ = self.h.run_cli(["next", "--issue", ref3], home=self.h.cold_home)
        self.assertEqual(rc3, 0, err3)
        nx3 = json.loads(out3)
        self.assertEqual(nx3["actions"], [])
        self.assertEqual(len(nx3["waiting"]), 1)
        self.assertEqual(nx3["waiting"][0]["on"], "搭档")
        self.assertEqual(nx3["waiting"][0]["ref"], f"{ref3}:intake")
        self.assertIn("待接管", nx3["waiting"][0]["why"])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref3, nx3, step="only-unclosed-loop-block",
        )

    def test_cross_issue_brief_ref_and_malformed_run_state_rejected_without_crashing_queries(self) -> None:
        # Case A: In-flight review carrying both own brief ref and a cross-issue `:brief:` ref MUST be rejected
        iss_a = self.h.forge.create_issue(REPO, "CrossIssueBriefRef", "body", OWNER, ["loop"])
        ref_a = iss_a["ref"]
        self.h.seed_comment(ref_a, _intake_rec(), home=self.h.old_home)
        wd_a = self.h.unit_dir(self.h.cold_home, int(iss_a["number"]), "3.1", 1)
        self.h.seed_comment(ref_a, _brief_rec("3.1", 1, str(wd_a)), home=self.h.old_home)
        cross_rev = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段",
            "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1", "other/repo#99:brief:3.1#1"],
            "round": 1, "pass": True, "blocking": 0, "at": TS,
        }
        bad_rev = self.h.seed_comment(ref_a, cross_rev, body="cross-ref review", home=self.h.old_home)
        wl_path = self.h.cold_home / "write-log.jsonl"
        rc_a, _, err_a, delta_a = self.h.run_cli(["sync", "--adopt-log", "--issue", ref_a], home=self.h.cold_home)
        self.assertEqual(rc_a, 1)
        self.assertEqual(delta_a, [])
        self.assertFalse(wl_path.exists())
        self.assertIn(str(bad_rev["id"]), err_a)
        self.assertIn("跨需求", err_a)
        old_entries = JsonlWriteLogStore(path=self.h.old_home / "write-log.jsonl").load_all_entries()
        self.assertNotIn(
            bad_rev["id"],
            derive_write_log_inflight(self.h.forge.get_issue(ref_a), OWNER, old_entries).partial_cids,
        )

        # Case B: Cold issue with `run` missing required `state` MUST NOT crash next/status (own or sibling hot issue),
        # MUST emit takeover waiting on cold machine, and MUST be rejected by `--adopt-log`
        iss_b, _, _ = self._create_running_issue("MalformedRunState")
        run_c = next(
            c for c in self.h.forge.get_issue(iss_b)["comments"]
            if '"kind":"run"' in str(c.get("body", ""))
        )
        self.h.forge.update_comment(iss_b, run_c["id"], str(run_c["body"]).replace(',"state":"on"', ""))

        hot = self.h.forge.create_issue(REPO, "SiblingHotIssue", "body", OWNER, ["loop"])
        ref_hot = hot["ref"]
        self.h.seed_comment(ref_hot, _intake_rec(), home=self.h.cold_home)

        rc_nb, out_nb, err_nb, _ = self.h.run_cli(["next", "--issue", iss_b], home=self.h.cold_home)
        self.assertEqual(rc_nb, 0, err_nb)
        nb = json.loads(out_nb)
        self.assertEqual(nb["actions"], [])
        self.assertEqual(len(nb["waiting"]), 1)
        self.assertEqual(nb["waiting"][0]["on"], "搭档")
        self.assertIn("待接管", nb["waiting"][0]["why"])
        self.assertIn("坏记录", nb["waiting"][0]["why"])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, iss_b, nb, step="bad-run-cold-next",
        )

        rc_hot_n, out_hot_n, err_hot_n, _ = self.h.run_cli(["next", "--issue", ref_hot], home=self.h.cold_home)
        self.assertEqual(rc_hot_n, 0, err_hot_n)
        self.assertIsInstance(json.loads(out_hot_n)["actions"], list)
        rc_hot_s, out_hot_s, err_hot_s, _ = self.h.run_cli(["status", "--json", "--issue", ref_hot], home=self.h.cold_home)
        self.assertEqual(rc_hot_s, 0, err_hot_s)
        self.assertEqual(json.loads(out_hot_s)["issues"][0]["issue"], ref_hot)

        wl_before = wl_path.read_bytes()
        rc_ab, _, err_ab, delta_ab = self.h.run_cli(["sync", "--adopt-log", "--issue", iss_b], home=self.h.cold_home)
        self.assertEqual(rc_ab, 1)
        self.assertEqual(delta_ab, [])
        self.assertEqual(wl_path.read_bytes(), wl_before)
        self.assertIn(str(run_c["id"]), err_ab)
        self.assertIn("state", err_ab)

    # ------------------------------------------------------------------
    # Ruling 7610805999 §五.1 + Ruling 7611617727 §二:
    # Cold-machine & adopt-log field-mutation matrix reusing PR-1b-1 base data,
    # with mandatory positive control (rc=0) before running mutations and
    # explicit adopted_ok / rejected counts.
    # ------------------------------------------------------------------
    def test_ruling_7610805999_field_mutation_matrix_zero_crashes(self) -> None:
        cfg = {"owner": OWNER, "repos": [REPO]}
        all_non_ledger_kinds = sorted(k for k in KIND_SCHEMAS if k != "ledger")
        base_records = make_mutation_base_records(self.h.cold_home, number=1)
        present_kinds = sorted({label for label, _ in base_records if label in KIND_SCHEMAS})
        self.assertEqual(present_kinds, all_non_ledger_kinds)

        class _InMemForge:
            def __init__(self, issue_obj: dict[str, Any]) -> None:
                self._issue = issue_obj

            def refresh(self) -> None:
                pass

            def list_loop_issues(
                self,
                repos: list[str],
                owner: str,
                *,
                include_closed: bool = False,
                include_ended: bool = False,
                include_comments: bool = True,
            ) -> list[dict[str, Any]]:
                if include_comments:
                    return [self._issue]
                meta = dict(self._issue)
                meta["comments_count"] = len(self._issue.get("comments") or [])
                meta["comments"] = []
                return [meta]

            def list_issues(self, repos: list[str], *, state: str = "all", labels: list[str] | None = None) -> list[dict[str, Any]]:
                return [self._issue]

            def get_issue(self, ref: str) -> dict[str, Any]:
                return self._issue

            def list_prs(self, repo: str, *, state: str = "all") -> list[dict[str, Any]]:
                return []

            def get_pr(self, *args: Any, **kwargs: Any) -> None:
                return None

            def get_pr_by_id(self, *args: Any, **kwargs: Any) -> None:
                return None

            def find_prs_by_head(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            def list_sessions(self) -> dict[str, Any]:
                return {}

            def get_host_sessions(self) -> dict[str, Any]:
                return {}

        class _InMemWL:
            def __init__(self, entries: list[dict[str, Any]]) -> None:
                self._entries = list(entries)
                self.path = Path(tempfile.gettempdir()) / "inmem-write-log.jsonl"
                self.written = False

            @contextmanager
            def write_session(self) -> Iterator[None]:
                yield

            def load_all_entries(self) -> list[dict[str, Any]]:
                return list(self._entries)

            def atomic_adopt_issue_entries(
                self, issue_ref: str, entries: Any, *, keep_issue_comment_ids: Any = ()
            ) -> list[dict[str, Any]]:
                self.written = True
                keep_set = {int(c) for c in keep_issue_comment_ids}
                kept = [e for e in self._entries if e.get("comment_id") in keep_set]
                self._entries = kept + list(entries)
                return list(entries)

        tested_variants = 0
        adopted_ok_count = 0
        rejected_count = 0
        with tempfile.TemporaryDirectory() as lock_td:
            lock_dir = Path(lock_td)
            base_dicts = [r for _, r in base_records]

            # Positive control: unmutated baseline MUST adopt cleanly with rc=0 before running variants
            iss_base, _ = make_issue_and_write_log(base_dicts)
            f_base = _InMemForge(iss_base)
            w_base = _InMemWL([])
            w_base.path = lock_dir / "write-log.jsonl"
            with redirect_stdout(io.StringIO()):
                rc_base = _run_adopt_log("team/api#1", f_base, cfg, write_log=w_base)
            self.assertEqual(rc_base, 0, "unmutated baseline must adopt cleanly (rc=0)")
            self.assertTrue(w_base.written, "positive control adopt must persist entries")
            issues_b, inf_b, hs_b = collect_eval_inputs(f_base, cfg, write_log=w_base)
            loop_next(issues_b, cfg, host_sessions=hs_b, inflight_by_issue=inf_b)
            loop_status(issues_b, cfg, host_sessions=hs_b, inflight_by_issue=inf_b)
            rep_base = reconcile_issue(iss_base, OWNER, write_log=w_base, check_body=False, check_worktrees=False)
            self.assertTrue(rep_base.ok, rep_base.to_dict())

            for mut_idx, mutated_rec, desc in iter_field_mutations(base_records):
                tested_variants += 1
                recs = list(base_dicts)
                recs[mut_idx] = mutated_rec

                iss_hot, _wl_hot = make_issue_and_write_log(recs)
                f_hot = _InMemForge(iss_hot)

                # 1) Cold machine: next + status must not crash
                w_cold = _InMemWL([])
                issues_c, inf_c, hs_c = collect_eval_inputs(f_hot, cfg, write_log=w_cold)
                loop_next(issues_c, cfg, host_sessions=hs_c, inflight_by_issue=inf_c)
                loop_status(issues_c, cfg, host_sessions=hs_c, inflight_by_issue=inf_c)

                # 2) Adopt-log: either rc=1 (ValidationError) with zero writes naming comment id,
                #    or succeeds (rc=0) and post-adopt next/status/reconcile do not crash
                w_ad = _InMemWL([])
                w_ad.path = lock_dir / "write-log.jsonl"
                try:
                    with redirect_stdout(io.StringIO()):
                        rc = _run_adopt_log("team/api#1", f_hot, cfg, write_log=w_ad)
                    self.assertEqual(rc, 0, desc)
                except ValidationError as exc:
                    rejected_count += 1
                    self.assertFalse(w_ad.written, f"{desc}: failed adopt must not write log")
                    self.assertTrue(
                        bool(re.search(r"#\d+|\[\d+", str(exc)))
                        or "没有可接管" in str(exc)
                        or "重复" in str(exc),
                        f"{desc}: expected comment id in error: {exc}",
                    )
                else:
                    adopted_ok_count += 1
                    issues_a, inf_a, hs_a = collect_eval_inputs(f_hot, cfg, write_log=w_ad)
                    loop_next(issues_a, cfg, host_sessions=hs_a, inflight_by_issue=inf_a)
                    loop_status(issues_a, cfg, host_sessions=hs_a, inflight_by_issue=inf_a)
                    reconcile_issue(iss_hot, OWNER, write_log=w_ad, check_body=False, check_worktrees=False)

        print(
            f"[PR-1b-2 mutation-adopt] tested={tested_variants} "
            f"adopted_ok={adopted_ok_count} rejected={rejected_count}",
            flush=True,
        )
        self.assertGreater(tested_variants, 1800)
        self.assertGreater(adopted_ok_count, 0, "mutation table must have valid adopted variants")
        self.assertGreater(rejected_count, 0, "mutation table must have rejected invalid variants")

    # ------------------------------------------------------------------
    # Ruling 7610805999 §五.2: Anti-false-positive on legacy plan / brief
    # ------------------------------------------------------------------
    def test_ruling_7610805999_legacy_plan_and_brief_not_misclassified_on_hot_machine(self) -> None:
        iss = self.h.forge.create_issue(REPO, "LegacyRecordsHot", "body", OWNER, ["loop"])
        ref = iss["ref"]
        self.h.seed_comment(ref, _intake_rec(), home=self.h.cold_home)
        self.h.seed_comment(ref, _design_rec("body"), home=self.h.cold_home)
        # Legacy plan missing task & done_when (and name)
        legacy_plan = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "at": TS,
            "version": 1, "stages": [{"id": "3.1"}], "gates": {},
        }
        self.h.seed_comment(ref, legacy_plan, home=self.h.cold_home)
        self.h.seed_comment(
            ref, {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
            home=self.h.cold_home,
        )
        # Legacy brief missing done_when & session
        wd = self.h.unit_dir(self.h.cold_home, int(iss["number"]), "3.1", 1)
        legacy_brief = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": ["plan:v1"], "at": TS, "workdir": str(wd),
        }
        self.h.seed_comment(ref, legacy_brief, home=self.h.cold_home)
        self.h.forge.set_session(f"{ref}:brief:3.1#1", state="running")

        folded = fold_issue(self.h.forge.get_issue(ref), OWNER)
        self.assertEqual(folded.corrupted, [])

        rc_n, out_n, err_n, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_n, 0, err_n)
        self.assertIsInstance(json.loads(out_n)["waiting"], list)

        rc_s, out_s, err_s, _ = self.h.run_cli(["status", "--json", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_s, 0, err_s)
        st = json.loads(out_s)["issues"][0]
        self.assertFalse(any(b["kind"] == "corrupted_record" for b in st["blockers"]))
        self.assertEqual(st["active_sessions"][0]["session"], "")

    # ------------------------------------------------------------------
    # Ruling 7610805999 §五.3 & §三: Five no-intake cold-machine closed loops
    # + step-by-step independent checker + guidance wording checks
    # ------------------------------------------------------------------
    def test_ruling_7610805999_five_no_intake_closed_loop_recoveries_and_guidance(self) -> None:
        wl_path = self.h.cold_home / "write-log.jsonl"

        def _assert_no_intake_guidance(err_text: str) -> None:
            self.assertNotIn("loop void", err_text)
            self.assertIn("整体拷入该需求的全部条目", err_text)
            self.assertIn("用户本人", err_text)
            self.assertIn("<!-- loop:v1 ... -->", err_text)
            self.assertIn("请勿删除整条评论", err_text)
            self.assertIn("顺序不可颠倒", err_text)

        def _check_adopt_ok(ref: str, step: str) -> None:
            rc, out, err, delta = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
            self.assertEqual(rc, 0, f"{step}: {err}")
            indep_checker.check_after_write(
                self.h.store_path, self.h.cold_home, OWNER,
                ["loop", "sync", "--adopt-log", "--issue", ref],
                self.h.role_dir(self.h.cold_home, "搭档"),
                {"rc": rc, "stdout": out, "log_delta": delta},
                step=step,
            )

        def _check_intake_ok(ref: str, step: str) -> None:
            rc, out, err, delta = self.h.run_cli(["record", "intake", "--issue", ref], home=self.h.cold_home)
            self.assertEqual(rc, 0, f"{step}: {err}")
            self.assertIn("新记", out)
            self.assertEqual(len(delta), 1)
            intake_entry = delta[0]["entry"]
            indep_checker.check_after_write(
                self.h.store_path, self.h.cold_home, OWNER,
                ["loop", "record", "intake", "--issue", ref],
                self.h.role_dir(self.h.cold_home, "搭档"),
                {
                    "rc": rc,
                    "stdout": out,
                    "written_records": [{
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档",
                        "comment_id": intake_entry["comment_id"], "issue": ref,
                    }],
                    "log_delta": delta,
                },
                step=step,
            )

        def _assert_reconcile_ok(ref: str) -> None:
            wl_cold = JsonlWriteLogStore(path=wl_path)
            rep = reconcile_issue(self.h.forge.get_issue(ref), OWNER, write_log=wl_cold, check_body=False, check_worktrees=False)
            self.assertTrue(rep.ok, rep.to_dict())

        # Case 1: Bad JSON + valid plan (no intake)
        iss1 = self.h.forge.create_issue(REPO, "NoIntakeBadJsonPlan", "body", OWNER, ["loop"])
        ref1 = iss1["ref"]
        self.h.seed_comment(ref1, _plan_rec(), home=self.h.old_home)
        bad1 = self.h.forge.add_comment(ref1, "讨论文字\n\n<!-- loop:v1\n{bad\n-->", author=OWNER)

        # Check evaluate.py cold `why` wording & write_ops.py require_issue_not_takeover_pending wording
        rc_n1, out_n1, _, _ = self.h.run_cli(["next", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc_n1, 0)
        n1 = json.loads(out_n1)
        self.assertEqual(n1["actions"], [])
        self.assertIn("待接管", n1["waiting"][0]["why"])
        self.assertIn("须先处理才能接管，接管命令会给出办法", n1["waiting"][0]["why"])
        indep_checker.check_after_next(
            self.h.store_path, self.h.cold_home, OWNER, ref1, n1, step="no-intake-1-next",
        )

        rc_in1, _, err_in1, _ = self.h.run_cli(["record", "intake", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc_in1, 1)
        self.assertNotIn("loop void", err_in1)
        self.assertIn("--adopt-log", err_in1)

        rc_v1, _, err_v1, _ = self.h.run_cli(
            ["void", "--issue", ref1, "--comment", str(bad1["id"]), "--reason", "r"], home=self.h.cold_home
        )
        self.assertEqual(rc_v1, 1)
        _assert_no_intake_guidance(err_v1)

        rc_a1, _, err_a1, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc_a1, 1)
        _assert_no_intake_guidance(err_a1)

        # User strips `<!-- loop:v1 ... -->` keeping text -> adopt -> record intake -> reconcile ok
        self.h.forge.update_comment(ref1, bad1["id"], "讨论文字")
        _check_adopt_ok(ref1, "no-intake-1-adopt")
        _check_intake_ok(ref1, "no-intake-1-intake")
        _assert_reconcile_ok(ref1)

        # Case 2: Only a malformed comment (no intake, no other records)
        iss2 = self.h.forge.create_issue(REPO, "NoIntakeOnlyBad", "body", OWNER, ["loop"])
        ref2 = iss2["ref"]
        bad2 = self.h.forge.add_comment(ref2, "仅文字保留\n\n<!-- loop:v1\n{broken\n-->", author=OWNER)
        rc_a2, _, err_a2, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref2], home=self.h.cold_home)
        self.assertEqual(rc_a2, 1)
        _assert_no_intake_guidance(err_a2)
        self.h.forge.update_comment(ref2, bad2["id"], "仅文字保留")
        rc_a2b, _, err_a2b, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref2], home=self.h.cold_home)
        self.assertEqual(rc_a2b, 1)
        self.assertIn("没有可接管", err_a2b)
        _check_intake_ok(ref2, "no-intake-2-intake")
        _assert_reconcile_ok(ref2)

        # Case 3: Duplicate key without intake
        iss3 = self.h.forge.create_issue(REPO, "NoIntakeDupKey", "body", OWNER, ["loop"])
        ref3 = iss3["ref"]
        self.h.seed_comment(ref3, _plan_rec(), home=self.h.old_home)
        dup3 = self.h.seed_comment(ref3, _plan_rec(), body="重复路线", home=self.h.old_home)
        rc_a3, _, err_a3, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref3], home=self.h.cold_home)
        self.assertEqual(rc_a3, 1)
        _assert_no_intake_guidance(err_a3)
        self.h.forge.update_comment(ref3, dup3["id"], "重复路线")
        _check_adopt_ok(ref3, "no-intake-3-adopt")
        _check_intake_ok(ref3, "no-intake-3-intake")
        _assert_reconcile_ok(ref3)

        # Case 4: Corrupted intake cleaned up by stripping `<!-- loop:v1 ... -->` + valid plan
        iss4 = self.h.forge.create_issue(REPO, "NoIntakeCorruptIntakeClean", "body", OWNER, ["loop"])
        ref4 = iss4["ref"]
        bad_in4 = self.h.forge.add_comment(ref4, "原登记说明\n\n<!-- loop:v1\n{\"v\":1,\"kind\":\"intake\"\n-->", author=OWNER)
        self.h.seed_comment(ref4, _plan_rec(), home=self.h.old_home)
        rc_a4, _, err_a4, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref4], home=self.h.cold_home)
        self.assertEqual(rc_a4, 1)
        _assert_no_intake_guidance(err_a4)
        self.h.forge.update_comment(ref4, bad_in4["id"], "原登记说明")
        _check_adopt_ok(ref4, "no-intake-4-adopt")
        _check_intake_ok(ref4, "no-intake-4-intake")
        _assert_reconcile_ok(ref4)

        # Case 5: Corrupted intake restored to original valid text from edit history
        iss5 = self.h.forge.create_issue(REPO, "NoIntakeCorruptIntakeRestore", "body", OWNER, ["loop"])
        ref5 = iss5["ref"]
        orig_in5 = self.h.seed_comment(ref5, _intake_rec(), body="原登记", home=self.h.old_home)
        orig_in5_body = str(orig_in5["body"])
        self.h.seed_comment(ref5, _plan_rec(), home=self.h.old_home)
        self.h.forge.update_comment(ref5, orig_in5["id"], "原登记\n\n<!-- loop:v1\n{broken\n-->")
        rc_a5, _, err_a5, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref5], home=self.h.cold_home)
        self.assertEqual(rc_a5, 1)
        _assert_no_intake_guidance(err_a5)
        self.h.forge.update_comment(ref5, orig_in5["id"], orig_in5_body)
        _check_adopt_ok(ref5, "no-intake-5-adopt")
        _assert_reconcile_ok(ref5)

    # ------------------------------------------------------------------
    # Ruling 7610805999 §五.4: Old-machine log copy -> record intake -> void -> reconcile
    # ------------------------------------------------------------------
    def test_ruling_7610805999_no_intake_old_machine_log_copy_then_intake_then_void_then_reconcile(self) -> None:
        iss = self.h.forge.create_issue(REPO, "NoIntakeOldLogCopy", "body", OWNER, ["loop"])
        ref = iss["ref"]
        self.h.seed_comment(ref, _plan_rec(), home=self.h.old_home)
        bad_c = self.h.forge.add_comment(ref, "**【Loop】坏**\n\n<!-- loop:v1\n{bad\n-->", author=OWNER)

        # Copy all old-machine entries for this issue into cold_home write-log.jsonl
        old_lines = (self.h.old_home / "write-log.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
        copied = [ln for ln in old_lines if json.loads(ln).get("issue") == ref]
        self.assertEqual(len(copied), 1)
        wl_path = self.h.cold_home / "write-log.jsonl"
        wl_path.write_text("".join(copied), encoding="utf-8")

        # Now `record intake` succeeds -> `void` succeeds -> `reconcile` passes!
        rc_in, out_in, err_in, _ = self.h.run_cli(["record", "intake", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_in, 0, err_in)
        self.assertIn("新记", out_in)

        rc_v, out_v, err_v, _ = self.h.run_cli(
            ["void", "--issue", ref, "--comment", str(bad_c["id"]), "--reason", "作废坏记录"],
            home=self.h.cold_home,
        )
        self.assertEqual(rc_v, 0, err_v)
        self.assertIn("新记", out_v)

        wl_cold = JsonlWriteLogStore(path=wl_path)
        rep = reconcile_issue(self.h.forge.get_issue(ref), OWNER, write_log=wl_cold, check_body=False, check_worktrees=False)
        self.assertTrue(rep.ok, rep.to_dict())

    # ------------------------------------------------------------------
    # Ruling 7611617727 §三.2: No adoptable records (empty & ledger-only)
    # ------------------------------------------------------------------
    def test_ruling_7611617727_no_adoptable_records_empty_and_ledger_only(self) -> None:
        wl_path = self.h.cold_home / "write-log.jsonl"

        for label, seed_ledger in (("empty", False), ("ledger_only", True)):
            with self.subTest(case=label):
                iss = self.h.forge.create_issue(REPO, f"NoAdopt_{label}", "body", OWNER, ["loop"])
                ref = iss["ref"]
                if seed_ledger:
                    self.h.seed_comment(
                        ref,
                        {"v": 1, "kind": "ledger", "key": "ledger", "by": "调度", "stage": "", "refs": [], "at": TS},
                        body="台账摘要",
                        home=None,
                    )
                wl_before = wl_path.read_bytes() if wl_path.exists() else None
                rc, _, err, delta = self.h.run_cli(["sync", "--adopt-log", "--issue", ref], home=self.h.cold_home)
                self.assertEqual(rc, 1)
                self.assertEqual(delta, [])
                self.assertEqual(wl_path.read_bytes() if wl_path.exists() else None, wl_before)
                expected_msg = (
                    f"需求 {ref} 平台上没有可接管的本负责人 Loop 记录，无需接管；"
                    f"请由搭档直接执行 loop record intake --issue {ref} 登记需求"
                )
                self.assertIn(expected_msg, err)
                self.assertNotIn("loop void", err)
                self.assertNotIn("整体拷入", err)

                # Partner runs `loop record intake` -> reconcile passes
                rc_in, out_in, err_in, _ = self.h.run_cli(["record", "intake", "--issue", ref], home=self.h.cold_home)
                self.assertEqual(rc_in, 0, err_in)
                self.assertIn("新记", out_in)
                wl_cold = JsonlWriteLogStore(path=wl_path)
                rep = reconcile_issue(
                    self.h.forge.get_issue(ref), OWNER, write_log=wl_cold, check_body=False, check_worktrees=False
                )
                self.assertTrue(rep.ok, rep.to_dict())

    # ------------------------------------------------------------------
    # Ruling 7611617727 §三.3: `takeover_void` comment tampered or deleted
    # (4 mandatory counterexamples, checked ahead of no-records/bad/dup)
    # ------------------------------------------------------------------
    def test_ruling_7611617727_takeover_void_tampered_and_deleted_four_cases(self) -> None:
        wl_path = self.h.cold_home / "write-log.jsonl"

        def _setup_issue_with_takeover_void(title: str) -> tuple[str, int, str, int, str]:
            iss = self.h.forge.create_issue(REPO, title, "body", OWNER, ["loop"])
            ref = iss["ref"]
            intake_c = self.h.seed_comment(ref, _intake_rec(), body="原登记", home=self.h.old_home)
            self.h.seed_comment(ref, _plan_rec(), home=self.h.old_home)
            bad_c = self.h.forge.add_comment(ref, "**【Loop】坏**\n\n<!-- loop:v1\n{bad\n-->", author=OWNER)
            rc_v, _, err_v, delta_v = self.h.run_cli(
                ["void", "--issue", ref, "--comment", str(bad_c["id"]), "--reason", "作废坏记录"],
                home=self.h.cold_home,
            )
            self.assertEqual(rc_v, 0, err_v)
            tv_cid = int(delta_v[0]["entry"]["comment_id"])
            tv_body = next(
                str(c["body"]) for c in self.h.forge.get_issue(ref)["comments"] if c.get("id") == tv_cid
            )
            return ref, int(intake_c["id"]), str(intake_c["body"]), tv_cid, tv_body

        # Case 1: With valid intake, tamper takeover_void comment -> takeover_void error first -> restore -> adopt & reconcile ok
        ref1, _, _, tv_cid1, tv_body1 = _setup_issue_with_takeover_void("TvTamperWithIntake")
        self.h.forge.update_comment(ref1, tv_cid1, tv_body1 + "\nEDITED")
        wl_before1 = wl_path.read_bytes()
        rc1, _, err1, delta1 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc1, 1)
        self.assertEqual(delta1, [])
        self.assertEqual(wl_path.read_bytes(), wl_before1)
        self.assertIn("takeover_void", err1)
        self.assertIn(f"#{tv_cid1}", err1)
        self.assertIn("编辑历史", err1)
        self.assertIn(f"loop sync --adopt-log --issue {ref1}", err1)
        self.assertNotIn("整体拷入", err1)
        self.assertNotIn("loop void", err1)
        # Restore original comment text -> adopt & reconcile pass
        self.h.forge.update_comment(ref1, tv_cid1, tv_body1)
        rc1_ok, _, err1_ok, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref1], home=self.h.cold_home)
        self.assertEqual(rc1_ok, 0, err1_ok)
        rep1 = reconcile_issue(
            self.h.forge.get_issue(ref1), OWNER, write_log=JsonlWriteLogStore(path=wl_path),
            check_body=False, check_worktrees=False,
        )
        self.assertTrue(rep1.ok, rep1.to_dict())

        # Case 2: Tamper BOTH intake (corrupted) AND takeover_void -> MUST report takeover_void FIRST -> restore both -> adopt & reconcile ok
        ref2, in_cid2, in_body2, tv_cid2, tv_body2 = _setup_issue_with_takeover_void("TvAndIntakeTamper")
        self.h.forge.update_comment(ref2, in_cid2, "原登记\n\n<!-- loop:v1\n{broken\n-->")
        self.h.forge.update_comment(ref2, tv_cid2, tv_body2 + "\nEDITED")
        wl_before2 = wl_path.read_bytes()
        rc2, _, err2, delta2 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref2], home=self.h.cold_home)
        self.assertEqual(rc2, 1)
        self.assertEqual(delta2, [])
        self.assertEqual(wl_path.read_bytes(), wl_before2)
        self.assertIn("takeover_void", err2)
        self.assertIn(f"#{tv_cid2}", err2)
        self.assertIn("编辑历史", err2)
        self.assertNotIn("整体拷入", err2)
        # Restore BOTH intake & takeover_void -> adopt & reconcile pass
        self.h.forge.update_comment(ref2, tv_cid2, tv_body2)
        self.h.forge.update_comment(ref2, in_cid2, in_body2)
        rc2_ok, _, err2_ok, _ = self.h.run_cli(["sync", "--adopt-log", "--issue", ref2], home=self.h.cold_home)
        self.assertEqual(rc2_ok, 0, err2_ok)
        rep2 = reconcile_issue(
            self.h.forge.get_issue(ref2), OWNER, write_log=JsonlWriteLogStore(path=wl_path),
            check_body=False, check_worktrees=False,
        )
        self.assertTrue(rep2.ok, rep2.to_dict())

        # Case 3: Rewrite ALL platform comments to plain text -> MUST report takeover_void FIRST (ahead of no-records)
        ref3, _, _, tv_cid3, _ = _setup_issue_with_takeover_void("TvAllPlainText")
        for c in list(self.h.forge.get_issue(ref3)["comments"]):
            self.h.forge.update_comment(ref3, int(c["id"]), "普通讨论文字")
        wl_before3 = wl_path.read_bytes()
        rc3, _, err3, delta3 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref3], home=self.h.cold_home)
        self.assertEqual(rc3, 1)
        self.assertEqual(delta3, [])
        self.assertEqual(wl_path.read_bytes(), wl_before3)
        self.assertIn("takeover_void", err3)
        self.assertIn(f"#{tv_cid3}", err3)
        self.assertNotIn("没有可接管", err3)
        self.assertNotIn("整体拷入", err3)

        # Case 4: Delete takeover_void comment from platform -> distinct unrecoverable message, no void/copy/edit-log advice
        ref4, _, _, tv_cid4, _ = _setup_issue_with_takeover_void("TvDeleted")
        num4 = ref4.rsplit("#", 1)[1]
        store_data = json.loads(self.h.store_path.read_text(encoding="utf-8"))
        before_comments = store_data["repos"][REPO]["issues"][num4]["comments"]
        after_comments = [c for c in before_comments if c.get("id") != tv_cid4]
        self.assertEqual(len(after_comments), len(before_comments) - 1)
        store_data["repos"][REPO]["issues"][num4]["comments"] = after_comments
        self.h.store_path.write_text(json.dumps(store_data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.h.forge.refresh()
        wl_before4 = wl_path.read_bytes()
        rc4, _, err4, delta4 = self.h.run_cli(["sync", "--adopt-log", "--issue", ref4], home=self.h.cold_home)
        self.assertEqual(rc4, 1)
        self.assertEqual(delta4, [])
        self.assertEqual(wl_path.read_bytes(), wl_before4)
        self.assertIn("takeover_void", err4)
        self.assertIn(f"#{tv_cid4}", err4)
        self.assertIn("已删除", err4)
        self.assertIn("无法恢复", err4)
        self.assertIn("停止接管", err4)
        self.assertNotIn("loop void", err4)
        self.assertNotIn("整体拷入", err4)
        self.assertNotIn("write-log.jsonl", err4)
        self.assertNotIn("编辑历史", err4)

    def test_cold_empty_home_status_json_waiting_and_ended_without_creating_home(self) -> None:
        ref_run, _, _ = self._create_running_issue("ColdStatusRunning")
        iss_end = self.h.forge.create_issue(REPO, "ColdStatusEnded", "body", OWNER, ["loop", "loop:已结束"])
        ref_end = iss_end["ref"]
        self.h.seed_comment(ref_end, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(
            ref_end,
            {"v": 1, "kind": "close", "key": "close:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "result": "放弃", "reason": "done", "at_stage": ""},
            home=self.h.old_home,
        )
        self.h.forge.update_issue(ref_end, state="closed")

        empty_home = self.h.root / "never-created-empty-home"
        self.assertFalse(empty_home.exists())
        rc, out, err, _ = self.h.run_cli(
            ["status", "--json", "--include-ended"],
            home=empty_home,
            cwd=self.h.root,
        )
        self.assertEqual(rc, 0, err)
        self.assertFalse(empty_home.exists(), "status --json must not create empty XXN_LOOP_HOME")
        by_ref = {it["issue"]: it for it in json.loads(out)["issues"]}
        self.assertEqual(by_ref[ref_run]["pending_actions"], [])
        self.assertEqual(len(by_ref[ref_run]["waiting"]), 1)
        w_cold = by_ref[ref_run]["waiting"][0]
        self.assertEqual(w_cold["on"], "搭档")
        self.assertEqual(w_cold["ref"], f"{ref_run}:intake")
        self.assertIn("待接管", w_cold["why"])
        self.assertEqual(by_ref[ref_end]["lifecycle"], "已结束")
        self.assertEqual(by_ref[ref_end]["pending_actions"], [])
        self.assertEqual(by_ref[ref_end]["waiting"], [])

    # ------------------------------------------------------------------
    # Issue #143: Cold-machine patrol on legitimately ended issue with historical void
    # ------------------------------------------------------------------
    def test_issue_143_pure_analyze_ended_issue_cold_vs_hot_void_trust(self) -> None:
        """Pure unit test: ended issue + empty log trusts owner void; adding one non-takeover_void
        local log entry immediately switches back to strict `require_logged=True`."""
        iss = self.h.forge.create_issue(REPO, "PureEndedVoidSwitch", "body", OWNER, ["loop", "loop:已结束"])
        ref = iss["ref"]
        num = int(iss["number"])
        work_dir = self.h.unit_dir(self.h.old_home, num, "3.1", 1)

        intake_c = self.h.seed_comment(ref, _intake_rec(), home=None)
        target_c = self.h.seed_comment(ref, _brief_rec("3.1", 1, str(work_dir)), home=None)
        void_c = self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "void",
                "key": f"void:{target_c['id']}",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "comment": target_c["id"],
                "reason": "历史作废",
            },
            home=None,
        )
        fresh = self.h.forge.get_issue(ref)
        target_cid = int(target_c["id"])
        void_cid = int(void_c["id"])

        # Cold machine (empty log): void is trusted, no untrusted void, not takeover_pending
        cold_analysis = _analyze_issue_write_log_entries(fresh, OWNER, {})
        self.assertIn(target_cid, cold_analysis.trusted_voided_ids)
        self.assertEqual(cold_analysis.untrusted_void_cids, set())
        self.assertIs(cold_analysis.takeover_pending, False)
        # Write-log mismatches for unvoided comments are still computed (zero relaxation for write gates)
        self.assertTrue(cold_analysis.mismatches)

        # Hot machine (same issue with one non-takeover_void local log entry, void itself unlogged):
        # strictly flags void_cid as untrusted and does NOT void target_cid
        hot_logged = {
            int(intake_c["id"]): {
                "issue": ref,
                "comment_id": int(intake_c["id"]),
                "key": "intake",
                "kind": "intake",
                "digest": content_digest(str(intake_c["body"])),
                "at": TS,
            }
        }
        hot_analysis = _analyze_issue_write_log_entries(fresh, OWNER, hot_logged)
        self.assertEqual(hot_analysis.untrusted_void_cids, {void_cid})
        self.assertNotIn(target_cid, hot_analysis.trusted_voided_ids)
        self.assertIs(hot_analysis.takeover_pending, False)

    def test_issue_143_cold_machine_legitimately_ended_issue_with_historical_void_patrol_and_next(self) -> None:
        """Cold machine must trust historical owner `void` on a genuinely ended `loop:已结束` issue
        so that voided unstopped briefs do not resurrect and deadlock global/explicit patrol."""
        body = "## 需求说明\n历史需求\n"
        iss = self.h.forge.create_issue(REPO, "ColdEndedWithVoid", body, OWNER, ["loop", "loop:已结束"])
        ref = iss["ref"]
        num = int(iss["number"])
        work_dir = self.h.unit_dir(self.h.old_home, num, "3.1", 1)
        branch = default_work_branch(iss, "3.1", 1)

        self.h.seed_comment(ref, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref, _design_rec(body), home=self.h.old_home)
        self.h.seed_comment(ref, _plan_rec(retro=False), home=self.h.old_home)
        self.h.seed_comment(
            ref,
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
            home=self.h.old_home,
        )
        # Voided brief that was NEVER stopped: if this void is ignored, `_is_ended_label_legitimate` returns False.
        voided_brief = self.h.seed_comment(ref, _brief_rec("3.1", 1, str(work_dir), branch=branch), home=self.h.old_home)
        self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "void",
                "key": f"void:{voided_brief['id']}",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "comment": voided_brief["id"],
                "reason": "历史误派简报作废",
            },
            home=self.h.old_home,
        )
        self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "close",
                "key": "close:1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "result": "放弃",
                "reason": "历史完成",
                "at_stage": "",
            },
            home=self.h.old_home,
        )
        self.h.forge.update_issue(ref, state="closed")

        from xxn_lite_loop.ledger_sync import _sync_labels_and_ledger
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.h.old_home)}):
            _sync_labels_and_ledger(self.h.forge, ref, OWNER,
                                    write_log=JsonlWriteLogStore(path=self.h.old_home / "write-log.jsonl"))
        before_store = self.h.store_path.read_bytes()
        before_comment_cnt = len(self.h.forge.get_issue(ref)["comments"])
        patrol_cwd = self.h.role_dir(self.h.cold_home, "巡检")

        # 1) Global patrol on cold machine: 0 findings, patrol_should_stop is True, 0 platform comments added
        rc_gp, out_gp, err_gp, delta_gp = self.h.run_cli(["patrol"], home=self.h.cold_home, cwd=patrol_cwd)
        self.assertEqual(rc_gp, 0, err_gp)
        gp = json.loads(out_gp)
        self.assertEqual(gp["findings"], [], gp)
        self.assertIs(gp["patrol_should_stop"], True, gp)
        self.assertEqual(len(self.h.forge.get_issue(ref)["comments"]), before_comment_cnt)
        self.assertEqual(self.h.store_path.read_bytes(), before_store)
        self.assertEqual(delta_gp, [])
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "patrol"],
            patrol_cwd,
            {"rc": rc_gp, "stdout": out_gp, "log_delta": delta_gp},
            step="issue143-cold-global-patrol",
            config=self.h.config,
        )

        # 2) Explicit `patrol --issue` on cold machine: 0 findings, 0 platform comments added
        rc_ep, out_ep, err_ep, delta_ep = self.h.run_cli(["patrol", "--issue", ref], home=self.h.cold_home, cwd=patrol_cwd)
        self.assertEqual(rc_ep, 0, err_ep)
        ep = json.loads(out_ep)
        self.assertEqual(ep["findings"], [], ep)
        self.assertEqual(len(self.h.forge.get_issue(ref)["comments"]), before_comment_cnt)
        self.assertEqual(self.h.store_path.read_bytes(), before_store)
        self.assertEqual(delta_ep, [])
        indep_checker.check_after_write(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ["loop", "patrol", "--issue", ref],
            patrol_cwd,
            {"rc": rc_ep, "stdout": out_ep, "log_delta": delta_ep},
            step="issue143-cold-explicit-patrol",
            config=self.h.config,
        )

        # 3) `loop next --issue` on cold machine: 0 actions, 0 waiting
        rc_nx, out_nx, err_nx, _ = self.h.run_cli(["next", "--issue", ref], home=self.h.cold_home)
        self.assertEqual(rc_nx, 0, err_nx)
        nx = json.loads(out_nx)
        self.assertEqual(nx["actions"], [], nx)
        self.assertEqual(nx["waiting"], [], nx)
        indep_checker.check_after_next(
            self.h.store_path,
            self.h.cold_home,
            OWNER,
            ref,
            nx,
            step="issue143-cold-ended-next",
        )

    def test_issue_143_cold_machine_forged_ended_label_with_void_still_blocked(self) -> None:
        """Cold negative case: issue with forged `loop:已结束` (closed without `close` record) + platform `void`
        must still fail global patrol reconciliation (`patrol_should_stop is False`) and block `close`/`merge`."""
        body = "## 需求说明\n伪造已结束单\n"
        iss = self.h.forge.create_issue(REPO, "ColdForgedEndedWithVoid", body, OWNER, ["loop", "loop:已结束"])
        ref = iss["ref"]
        num = int(iss["number"])
        work_dir = self.h.unit_dir(self.h.old_home, num, "3.1", 1)
        branch = default_work_branch(iss, "3.1", 1)
        base_br = default_baseline_branch(iss)

        self.h.seed_comment(ref, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref, _design_rec(body), home=self.h.old_home)
        self.h.seed_comment(ref, _plan_rec(retro=False), home=self.h.old_home)
        self.h.seed_comment(
            ref,
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
            home=self.h.old_home,
        )
        self.h.seed_comment(ref, _brief_rec("3.1", 1, str(work_dir), branch=branch), home=self.h.old_home)
        voided_note = self.h.seed_comment(
            ref,
            {"v": 1, "kind": "run", "key": "run:2", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "off"},
            home=self.h.old_home,
        )
        self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "void",
                "key": f"void:{voided_note['id']}",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "comment": voided_note["id"],
                "reason": "作废暂停记录",
            },
            home=self.h.old_home,
        )
        # Intentionally NO `close` record; forge closed state with forged `loop:已结束` label
        self.h.forge.set_pr(ref, "3.1#1", pr_id=f"{REPO}#88", head="a" * 40, repo=REPO, branch=branch, base_branch=base_br)
        self.h.forge.update_issue(ref, state="closed")

        # 1) Global patrol on cold machine reports reconciliation mismatch and patrol_should_stop is False
        patrol_cwd = self.h.role_dir(self.h.cold_home, "巡检")
        rc_gp, out_gp, err_gp, _ = self.h.run_cli(["patrol"], home=self.h.cold_home, cwd=patrol_cwd)
        self.assertEqual(rc_gp, 0, err_gp)
        gp = json.loads(out_gp)
        self.assertTrue(
            any(f.get("issue") == ref and f.get("finding") == "对账不符" for f in gp["findings"]),
            gp,
        )
        self.assertIs(gp["patrol_should_stop"], False, gp)

        # 2) Write-gate reconciliation itself still fails (zero relaxation)
        wl_cold = JsonlWriteLogStore(path=self.h.cold_home / "write-log.jsonl")
        rep = reconcile_issue(self.h.forge.get_issue(ref), OWNER, write_log=wl_cold, check_body=True, check_worktrees=False)
        self.assertFalse(rep.ok)
        self.assertEqual(rep.checks["write_log"], "fail")

        # 3) `loop close` is still blocked by reconciliation mismatch
        rc_cl, _, err_cl, _ = self.h.run_cli(
            ["close", "--issue", ref, "--result", "放弃", "--reason", "试图补记收尾"],
            home=self.h.cold_home,
            cwd=self.h.role_dir(self.h.cold_home, "搭档"),
        )
        self.assertEqual(rc_cl, 1)
        self.assertIn("对账不符", err_cl)

        # 4) `loop merge` never merges on regular path and is explicitly blocked by 对账不符 on pending re-entry
        sched_cwd = self.h.role_dir(self.h.cold_home, "调度")
        rc_mg_reg, out_mg_reg, err_mg_reg, _ = self.h.run_cli(
            ["merge", "--action", f"merge:{ref}:3.1#1"],
            home=self.h.cold_home,
            cwd=sched_cwd,
        )
        self.assertEqual(rc_mg_reg, 0, err_mg_reg)
        mg_reg = json.loads(out_mg_reg)
        self.assertFalse(mg_reg.get("merged", False), mg_reg)
        self.assertEqual(self.h.forge.get_pr(ref, "3.1#1")["state"], "open")

        pending_store = MergePendingStore(fallback_dir=self.h.cold_home)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.h.cold_home)}):
            pending_store.save(
                ref,
                "3.1#1",
                unit="3.1",
                attempt=1,
                repo=REPO,
                pr_id=f"{REPO}#88",
                expected_head="a" * 40,
                expected_base_branch=base_br,
                status="unknown_outcome",
                detail="timeout",
            )
        self.h.forge.set_pr(
            ref,
            "3.1#1",
            pr_id=f"{REPO}#88",
            head="a" * 40,
            state="closed",
            repo=REPO,
            branch=branch,
            base_branch=base_br,
        )
        rc_mg, out_mg, err_mg, _ = self.h.run_cli(
            ["merge", "--action", f"merge:{ref}:3.1#1"],
            home=self.h.cold_home,
            cwd=sched_cwd,
        )
        self.assertEqual(rc_mg, 0, err_mg)
        mg = json.loads(out_mg)
        self.assertEqual(mg["status"], "对账不符", mg)
        self.assertFalse(mg["merged"])
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.h.cold_home)}):
            self.assertIsNotNone(pending_store.load(ref, "3.1#1"))
        self.assertNotIn("merge:3.1#1:失败", fold_issue(self.h.forge.get_issue(ref), OWNER).by_key)

    def test_issue_143_hot_machine_ended_issue_unlogged_void_detected_and_excluded(self) -> None:
        """Hot negative case: on a machine with local logs for a legitimately ended issue, injecting an
        unlogged owner `void` targeting `stopped` must be flagged by explicit `patrol --issue` with that
        void comment_id while excluding the untrusted void so ended legitimacy stays intact."""
        body = "## 需求说明\n热机合法已结束单\n"
        iss = self.h.forge.create_issue(REPO, "HotEndedUnloggedVoid", body, OWNER, ["loop", "loop:已结束"])
        ref = iss["ref"]
        num = int(iss["number"])
        work_dir = self.h.unit_dir(self.h.old_home, num, "3.1", 1)
        branch = default_work_branch(iss, "3.1", 1)

        self.h.seed_comment(ref, _intake_rec(), home=self.h.old_home)
        self.h.seed_comment(ref, _design_rec(body), home=self.h.old_home)
        self.h.seed_comment(ref, _plan_rec(retro=False), home=self.h.old_home)
        self.h.seed_comment(
            ref,
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
            home=self.h.old_home,
        )
        self.h.seed_comment(ref, _brief_rec("3.1", 1, str(work_dir), branch=branch), home=self.h.old_home)
        stopped_c = self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "stopped",
                "key": "stopped:brief:3.1#1",
                "by": "调度",
                "stage": "3.1",
                "attempt": 1,
                "brief": "brief:3.1#1",
                "reason": "收尾停止",
                "refs": ["brief:3.1#1"],
                "at": TS,
            },
            home=self.h.old_home,
        )
        self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "close",
                "key": "close:1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "result": "放弃",
                "reason": "正常完结",
                "at_stage": "",
            },
            home=self.h.old_home,
        )
        self.h.forge.update_issue(ref, state="closed")

        # Tamper on platform: inject an UNLOGGED owner `void` trying to void `stopped:brief:3.1#1`
        forged_void_c = self.h.seed_comment(
            ref,
            {
                "v": 1,
                "kind": "void",
                "key": f"void:{stopped_c['id']}",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "comment": stopped_c["id"],
                "reason": "未登账伪造作废stopped",
            },
            home=None,
        )
        forged_void_cid = int(forged_void_c["id"])

        # Verify excluded untrusted void leaves legitimacy & stopped record intact
        wl_hot = JsonlWriteLogStore(path=self.h.old_home / "write-log.jsonl")
        rep, folded, exclude_cids = reconcile_issue_with_state(
            self.h.forge.get_issue(ref),
            OWNER,
            write_log=wl_hot,
            forge=self.h.forge,
            config=self.h.config,
            host_sessions={},
            check_body=True,
            check_host=True,
        )
        self.assertFalse(rep.ok)
        self.assertIn(forged_void_cid, exclude_cids)
        self.assertNotIn(int(stopped_c["id"]), exclude_cids)
        att = (folded.unit_attempts.get("3.1") or {}).get(1)
        self.assertIsNotNone(att)
        self.assertIsNotNone(att.stopped)
        self.assertTrue(_is_ended_label_legitimate(self.h.forge.get_issue(ref), folded, {}))

        # Explicit `patrol --issue` on hot machine MUST detect and report forged_void_cid
        patrol_cwd = self.h.role_dir(self.h.old_home, "巡检")
        rc_ep, out_ep, err_ep, _ = self.h.run_cli(["patrol", "--issue", ref], home=self.h.old_home, cwd=patrol_cwd)
        self.assertEqual(rc_ep, 0, err_ep)
        ep = json.loads(out_ep)
        reconcile_findings = [f for f in ep["findings"] if f.get("issue") == ref and f.get("finding") == "对账不符"]
        self.assertTrue(reconcile_findings, ep)
        reported_cids = {
            ev.get("comment_id")
            for f in reconcile_findings
            for ev in (f.get("evidence") or [])
            if isinstance(ev, dict)
        }
        self.assertIn(forged_void_cid, reported_cids, reconcile_findings)


if __name__ == "__main__":
    unittest.main()
