"""TE-2, TE-3, and TE-4 unit tests for 0-token patrol probe and 4 anti-false-positive/denoising guardrails."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from help_record_helpers import seed_record as _seed_record  # noqa: E402
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop import commands_session  # noqa: E402
from xxn_lite_loop.claim_store import (  # noqa: E402
    build_claim_index_payload,
    claim_index_path,
    load_claim_index,
    write_claim_index,
)
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore  # noqa: E402
from xxn_lite_loop.patrol import cmd_patrol  # noqa: E402
from xxn_lite_loop.patrol_probe import (  # noqa: E402
    ENV_PATROL_PRESCREEN_CMD,
    ZERO_TOKEN_PRESCREEN_CONTRACT,
    format_patrol_prescreen_contract_text,
    format_zero_token_patrol_lines,
    probe_zero_token_patrol_capability,
    summarize_patrol_capability,
)
from xxn_lite_loop.patrol_runtime import _collect_time_based_reminders_and_handoff  # noqa: E402
from xxn_lite_loop.schema import pr_token  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO = "org/app"

# Encoded daemon/scheduler names guarded under Decision #18 without embedding literals.
_FORBIDDEN_DAEMON_TOKENS_B64: tuple[str, ...] = (
    "bGF1bmNoZA==",
    "c3lzdGVtZA==",
    "Y3JvbnRhYg==",
    "dGFzayBzY2hlZHVsZXI=",
)


def _write_snapshot(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_executable_script(path: Path) -> Path:
    if os.name == "nt":
        script = path.with_suffix(".cmd")
        script.write_text("@echo off\r\nexit /b 99\r\n", encoding="utf-8")
        return script
    path.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _patrol_args(
    *,
    issue: str | None = None,
    dry_run: bool = False,
    ignore_grace: bool = False,
    host_sessions: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        issue=issue,
        dry_run=dry_run,
        ignore_grace=ignore_grace,
        record_finding=None,
        target=None,
        evidence=None,
        obs_id=None,
        observed_at=None,
        host_sessions=host_sessions,
    )


class TestTE2ZeroTokenPatrolProbe(unittest.TestCase):
    def test_three_modes_four_level_precedence_readonly_and_zero_host_binding(self) -> None:
        now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        fresh_ts = now.isoformat()
        stale_ts = (now - timedelta(seconds=600)).isoformat()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_home = root / "loop-home"
            cli_snap = root / "cli.json"
            env_snap = root / "env.json"
            cfg_snap = root / "cfg.json"
            default_snap = missing_home / "host-sessions.json"

            # Unconfigured -> standard_fallback, zero disk writes, zero subprocess calls.
            clean_env = {"PATH": os.environ.get("PATH", ""), "XXN_LOOP_HOME": str(missing_home)}
            with mock.patch("subprocess.run", side_effect=AssertionError("must never execute subprocess")), mock.patch(
                "subprocess.Popen", side_effect=AssertionError("must never spawn subprocess")
            ):
                p0 = probe_zero_token_patrol_capability(loop_home=missing_home, env=clean_env, now_fn=lambda: now)
                self.assertEqual(p0["mode"], "standard_fallback")
                self.assertTrue(p0["readonly"])
                self.assertFalse(p0["prescreen"]["configured"])
                self.assertFalse(p0["snapshot"]["exists"])
                self.assertFalse(p0["snapshot"]["trusted"])
                self.assertEqual(p0["snapshot"]["source"], "default")
                self.assertEqual(p0["contract"], ZERO_TOKEN_PRESCREEN_CONTRACT)
                self.assertFalse(missing_home.exists(), "probe must never create loop_home")

                # Expired snapshot -> standard_fallback even with executable prescreen command.
                script = _make_executable_script(root / "prescreen.sh")
                _write_snapshot(
                    cli_snap,
                    {"v": 1, "trusted": True, "updated_at": stale_ts, "max_age_seconds": 60, "sessions": {}},
                )
                env_with_cmd = {**clean_env, ENV_PATROL_PRESCREEN_CMD: f'"{script}" --check'}
                p_stale = probe_zero_token_patrol_capability(
                    host_sessions=str(cli_snap), loop_home=missing_home, env=env_with_cmd, now_fn=lambda: now
                )
                self.assertEqual(p_stale["mode"], "standard_fallback")
                self.assertTrue(p_stale["prescreen"]["executable"])
                self.assertTrue(p_stale["snapshot"]["exists"])
                self.assertFalse(p_stale["snapshot"]["trusted"])
                self.assertIn("已过期", str(p_stale["snapshot"]["error"]))

                # Valid snapshot without prescreen -> snapshot_only.
                _write_snapshot(
                    default_snap,
                    {"v": 1, "trusted": True, "updated_at": fresh_ts, "max_age_seconds": 300, "sessions": {}},
                )
                p_default = probe_zero_token_patrol_capability(
                    loop_home=missing_home, env=clean_env, now_fn=lambda: now
                )
                self.assertEqual(p_default["mode"], "snapshot_only")
                self.assertEqual(p_default["snapshot"]["source"], "default")

                # Config overrides default; env overrides config; CLI overrides env (4-level precedence).
                _write_snapshot(
                    cfg_snap,
                    {"v": 1, "trusted": True, "updated_at": fresh_ts, "max_age_seconds": 300, "sessions": {}},
                )
                p_cfg = probe_zero_token_patrol_capability(
                    config={"host_sessions_path": str(cfg_snap)},
                    loop_home=missing_home,
                    env=clean_env,
                    now_fn=lambda: now,
                )
                self.assertEqual(p_cfg["snapshot"]["source"], "config")
                self.assertEqual(Path(p_cfg["snapshot"]["path"]), cfg_snap)

                _write_snapshot(
                    env_snap,
                    {"v": 1, "trusted": True, "updated_at": fresh_ts, "max_age_seconds": 300, "sessions": {}},
                )
                p_env = probe_zero_token_patrol_capability(
                    config={"host_sessions_path": str(cfg_snap)},
                    loop_home=missing_home,
                    env={**clean_env, "XXN_LOOP_HOST_SESSIONS": str(env_snap)},
                    now_fn=lambda: now,
                )
                self.assertEqual(p_env["snapshot"]["source"], "env")
                self.assertEqual(Path(p_env["snapshot"]["path"]), env_snap)

                _write_snapshot(
                    cli_snap,
                    {"v": 1, "trusted": True, "updated_at": fresh_ts, "max_age_seconds": 300, "sessions": {}},
                )
                p_cli = probe_zero_token_patrol_capability(
                    host_sessions=str(cli_snap),
                    config={"host_sessions_path": str(cfg_snap)},
                    loop_home=missing_home,
                    env={**env_with_cmd, "XXN_LOOP_HOST_SESSIONS": str(env_snap)},
                    now_fn=lambda: now,
                )
                self.assertEqual(p_cli["mode"], "zero_token_ready")
                self.assertEqual(p_cli["snapshot"]["source"], "cli")
                self.assertTrue(p_cli["prescreen"]["executable"])
                self.assertTrue(p_cli["snapshot"]["trusted"])

                summary = summarize_patrol_capability(p_cli)
                self.assertEqual(summary["mode"], "zero_token_ready")
                self.assertNotIn("H6", summary["summary"])

            # Decision #18 hygiene scan across patrol_probe source, outputs, and patrol.md.
            patrol_probe_src = (SRC_DIR / "xxn_lite_loop" / "patrol_probe.py").read_text(encoding="utf-8")
            patrol_md = (SRC_DIR / "xxn_lite_loop" / "methods" / "patrol.md").read_text(encoding="utf-8")
            contract_text = format_patrol_prescreen_contract_text()
            doc_lines = "\n".join(format_zero_token_patrol_lines(p0) + format_zero_token_patrol_lines(p_cli))
            for label, content in (
                ("patrol_probe.py", patrol_probe_src),
                ("methods/patrol.md", patrol_md),
                ("contract_text", contract_text),
                ("doctor_lines", doc_lines),
            ):
                self.assertEqual(check_no_host_or_model_binding(content, label=label), [])
                low = content.lower()
                for tok_b64 in _FORBIDDEN_DAEMON_TOKENS_B64:
                    tok = base64.b64decode(tok_b64).decode("ascii")
                    self.assertNotIn(tok, low, f"{label} leaked daemon name {tok!r}")

            # Windows PATHEXT guard: plain .txt file must never be treated as executable prescreen command.
            plain_txt = root / "readme.txt"
            plain_txt.write_text("not executable\n", encoding="utf-8")
            cmd_bat = root / "prescreen.cmd"
            cmd_bat.write_text("@echo off\r\nexit /b 10\r\n", encoding="utf-8")
            with mock.patch("xxn_lite_loop.patrol_probe._is_windows_platform", return_value=True):
                p_txt = probe_zero_token_patrol_capability(
                    host_sessions=str(cli_snap),
                    loop_home=missing_home,
                    env={**clean_env, "PATHEXT": ".EXE;.CMD", ENV_PATROL_PRESCREEN_CMD: str(plain_txt)},
                    now_fn=lambda: now,
                )
                self.assertFalse(p_txt["prescreen"]["executable"])
                self.assertEqual(p_txt["mode"], "snapshot_only")

                p_cmd = probe_zero_token_patrol_capability(
                    host_sessions=str(cli_snap),
                    loop_home=missing_home,
                    env={**clean_env, "PATHEXT": ".EXE;.CMD", ENV_PATROL_PRESCREEN_CMD: str(cmd_bat)},
                    now_fn=lambda: now,
                )
                self.assertTrue(p_cmd["prescreen"]["executable"])
                self.assertEqual(p_cmd["mode"], "zero_token_ready")

            # On POSIX, a filename containing a literal backslash in PATH is still resolved via PATH lookup.
            if os.name != "nt":
                bin_dir = root / "posix-bin"
                bin_dir.mkdir()
                bs_cmd = _make_executable_script(bin_dir / r"pre\screen")
                p_bs = probe_zero_token_patrol_capability(
                    host_sessions=str(cli_snap),
                    loop_home=missing_home,
                    env={
                        "PATH": str(bin_dir),
                        "XXN_LOOP_HOME": str(missing_home),
                        ENV_PATROL_PRESCREEN_CMD: r"'pre\screen' --check",
                    },
                    now_fn=lambda: now,
                )
                self.assertTrue(bs_cmd.is_file())
                self.assertTrue(p_bs["prescreen"]["executable"])
                self.assertEqual(p_bs["mode"], "zero_token_ready")


class TestTE3PatrolGuardrails1To3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        self.patrol_dir = self.home / "roles" / "巡检"
        self.sched_dir = self.home / "roles" / "调度"
        self.patrol_dir.mkdir(parents=True)
        self.sched_dir.mkdir(parents=True)
        self.store_path = self.root / "store.json"
        self.forge = FakeForge(self.store_path)
        self.wl = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {
            "owner": OWNER,
            "repos": [REPO],
            "_repos_source": "explicit",
        }
        self.now = datetime.now(timezone.utc)
        self.issue_ref = self._seed_running_issue()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_running_issue(self, *, with_brief: bool = True) -> str:
        iss = self.forge.create_issue(REPO, "TE3-巡检护栏测试", "正文", OWNER, labels=["loop", "loop:阶段交付"])
        ref = iss["ref"]
        t0 = (self.now - timedelta(minutes=10)).isoformat()
        t1 = (self.now - timedelta(minutes=9)).isoformat()
        t2 = (self.now - timedelta(minutes=8)).isoformat()
        t3 = (self.now - timedelta(minutes=5)).isoformat()
        _seed_record(
            self.forge,
            ref,
            OWNER,
            {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "at": t0, "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            },
            write_log_home=self.home,
        )
        if not with_brief:
            _seed_record(self.forge, ref, OWNER, {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
                "at": t0, "version": 1, "origin": "用户", "hash": hashlib.sha256("正文".encode()).hexdigest()[:12],
            }, write_log_home=self.home)
        _seed_record(
            self.forge,
            ref,
            OWNER,
            {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": t1, "version": 1, "tier": "直行",
                "stages": [{"id": "3.1", "name": "交付", "task": "实现", "done_when": ["通过"]}],
                "gates": {"进入阶段交付": "自动"} if not with_brief else {},
                "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "retro": False,
            },
            write_log_home=self.home,
        )
        _seed_record(
            self.forge,
            ref,
            OWNER,
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": t2, "state": "on"},
            write_log_home=self.home,
        )
        if not with_brief:
            _seed_record(self.forge, ref, OWNER, {
                "v": 1, "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好",
                "stage": "3.1", "attempt": 1, "refs": ["plan:v1"], "decision": "同意", "at": t3,
            }, write_log_home=self.home)
            return ref
        _seed_record(
            self.forge,
            ref,
            OWNER,
            {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": [], "at": t3, "title": "交付", "session": "阶段", "done_when": ["通过"],
            },
            write_log_home=self.home,
        )
        return ref

    def _run_patrol_with_store(
        self, hstore: FileHostSessionStore, *, dry_run: bool = False, issue: str | None = None,
        ignore_grace: bool = False, group: str | None = None,
    ) -> dict[str, Any]:
        out_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.patrol_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(out_buf):
                args = _patrol_args(issue=issue, dry_run=dry_run, host_sessions=str(hstore.snapshot_path),
                                    ignore_grace=ignore_grace)
                args.group = group
                rc = cmd_patrol(
                    args,
                    self.forge,
                    self.config,
                    write_log=self.wl,
                    host_store=hstore,
                )
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        return json.loads(out_buf.getvalue())

    def test_stop_first_bell_grace_and_repeat_cooldown(self) -> None:
        ref = self.issue_ref
        _seed_record(self.forge, ref, OWNER, {
            "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "at": self.now.isoformat(), "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "delivery_pr": {"pr": f"{REPO}#10", "head": "a" * 40},
        }, write_log_home=self.home)
        path = self.root / "sessions.json"
        _write_snapshot(path, {
            "v": 1, "trusted": True, "updated_at": self.now.isoformat(), "max_age_seconds": 300,
            "sessions": {f"{ref}:brief:3.1#1": {"state": "running"}},
        })

        def bells(seconds, *, ignore=False, dry=True):
            with mock.patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
                clock.now.return_value = self.now + timedelta(seconds=seconds)
                report = self._run_patrol_with_store(FileHostSessionStore(path), dry_run=dry, ignore_grace=ignore)
            return [r["action_key"] for r in report["reminders"] if r["type"] == "bell_reminder" and r["to"] == "调度"]

        self.assertEqual(bells(119), [])
        self.assertEqual(bells(0, ignore=True), [f"stop:{ref}:3.1#1"])
        self.config["patrol"] = {"grace_seconds": 180}
        self.assertEqual(bells(120), [])
        self.config.pop("patrol")
        self.assertEqual(bells(120, dry=False), [f"stop:{ref}:3.1#1"])
        self.assertEqual(bells(1019), [])
        self.assertEqual(bells(1020), [f"stop:{ref}:3.1#1"])

    def test_open_bell_respects_snapshot_trust_scheduler_scope_and_background(self) -> None:
        ref = self._seed_running_issue(with_brief=False)
        self.config.update(repos=[REPO, "org/other"], groups={"here": [REPO], "away": ["org/other"]})
        path = self.root / "sessions.json"
        payload = {"v": 1, "trusted": True, "updated_at": self.now.isoformat(), "max_age_seconds": 300,
                   "sessions": {f"{self.issue_ref}:brief:3.1#1": {"state": "running"}}}

        def bells():
            report = self._run_patrol_with_store(FileHostSessionStore(path), dry_run=True, group="here")
            return [r["action_key"] for r in report["reminders"] if r.get("issue") == ref and r.get("to") == "调度"]

        self.assertEqual(bells(), [])
        with mock.patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now + timedelta(minutes=15)
            self.assertEqual(bells(), [f"open:{ref}:3.1#1"])
        _write_snapshot(path, dict(payload, updated_at=(self.now - timedelta(hours=1)).isoformat()))
        self.assertEqual(bells(), [])
        for entry, early in (
            ({"state": "running", "group": "away"}, True),
            ({"state": "running", "group": "unknown"}, True),
            ({"state": "invalid", "group": "away"}, True),
            ({"state": "running", "group": "away", "group_scope": "here"}, False),
            ({"state": "running", "repos": ["org/other"], "repo_scope": [REPO]}, False),
            ({"state": "running", "group": "away", "repos": 42}, False),
            ({"state": "running", "group": "away", "issue_scope": 42}, False),
            ({"state": "running", "repos": ["org/other"], "issue_scope": ref}, True),
            ({"state": "running", "group": "here", "issue_scope": [self.issue_ref]}, True),
            ({"state": "exited"}, True),
            ({"state": "running", "group": "HERE", "issue_scope": [ref.upper()]}, False),
            ({"state": "running", "repos": [REPO.upper()]}, False),
            ({"state": "exited", "background_active": True}, False),
            ({"state": "exited", "active_background_tasks": 1}, False),
            ({"state": "invalid"}, False),
            ({"state": "running", "issue_scope": 42}, False),
            ({"state": "exited", "group": 42}, False),
            ({}, False),
        ):
            with self.subTest(entry=entry):
                _write_snapshot(path, dict(payload, management_sessions={"调度:a": entry}))
                self.assertEqual(bells(), [f"open:{ref}:3.1#1"] if early else [])
        live = {**payload["sessions"], "scheduler:a": {"state": "running"}}
        _write_snapshot(path, dict(payload, sessions=live))
        self.assertEqual(bells(), [])
        _write_snapshot(path, dict(payload, sessions=live, management_sessions={"scheduler:a": {"group": "away"}}))
        self.assertEqual(bells(), [f"open:{ref}:3.1#1"])
        for live_group, telemetry_group in ((42, "away"), ("away", 42)):
            with self.subTest(live_group=live_group, telemetry_group=telemetry_group):
                live["scheduler:a"]["group"] = live_group
                _write_snapshot(path, dict(payload, sessions=live,
                                           management_sessions={"scheduler:a": {"group": telemetry_group}}))
                self.assertEqual(bells(), [])

    def test_guardrail1_untrusted_probe_meta_and_invalid_extensions_fail_closed_without_fallback_to_forge(self) -> None:
        fq_brief = f"{self.issue_ref}:brief:3.1#1"
        # Poison forge's own session store with exited to prove patrol passes host_store=hstore and never falls back!
        self.forge.set_session(fq_brief, state="exited", exit_reason="poison_forge")

        snap_path = self.root / "h6.json"
        hstore = FileHostSessionStore(snap_path)
        fresh = datetime.now(timezone.utc).isoformat()

        # First cache a valid snapshot on hstore so same-run refresh switching to untrusted is proven.
        _write_snapshot(
            snap_path,
            {"v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300, "sessions": {fq_brief: {"state": "running"}}},
        )
        self.assertTrue(hstore.query_sessions().trusted)

        bad_payloads: list[tuple[str, dict[str, Any]]] = [
            (
                "incomplete_true",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "probe_meta": {"incomplete": True, "scan_scope": "full", "verified": True},
                    "sessions": {fq_brief: {"state": "exited"}},
                },
            ),
            (
                "first_line_only",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "probe_meta": {"scan_scope": "first_line_only", "verified": True},
                    "sessions": {fq_brief: {"state": "exited"}},
                },
            ),
            (
                "partial_scope",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "probe_meta": {"scan_scope": "partial", "verified": True},
                    "sessions": {fq_brief: {"state": "exited"}},
                },
            ),
            (
                "verified_false",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "probe_meta": {"verified": False},
                    "sessions": {fq_brief: {"state": "exited"}},
                },
            ),
            (
                "bad_background_active_type",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "background_active": "yes"}},
                },
            ),
            (
                "bad_active_background_tasks",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "active_background_tasks": -1}},
                },
            ),
            (
                "bad_transient_grace_seconds",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "transient_grace_seconds": True}},
                },
            ),
            (
                "bad_state_changed_at",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "state_changed_at": "2026-12-15 10:00:00"}},
                },
            ),
            (
                "overflow_transient_grace_seconds",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "transient_grace_seconds": 10**310}},
                },
            ),
            (
                "overflow_state_changed_at_utc",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                    "sessions": {fq_brief: {"state": "exited", "state_changed_at": "9999-12-31T23:59:59-01:00"}},
                },
            ),
            (
                "overflow_max_age_seconds",
                {
                    "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 10**310,
                    "sessions": {fq_brief: {"state": "exited"}},
                },
            ),
        ]

        for label, payload in bad_payloads:
            with self.subTest(case=label):
                # Re-seed trusted cache, then overwrite disk with untrusted snapshot before patrol refreshes it.
                _write_snapshot(
                    snap_path,
                    {"v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300, "sessions": {fq_brief: {"state": "running"}}},
                )
                hstore.refresh()
                self.assertTrue(hstore.query_sessions().trusted)

                _write_snapshot(snap_path, payload)
                res = self._run_patrol_with_store(hstore, dry_run=False)
                self.assertEqual(res["findings"], [], f"{label} must not emit 失联 or reconcile mismatch")
                self.assertTrue(
                    any(d.get("host_snapshot_untrusted") is True for d in res.get("session_diagnostics") or []),
                    f"{label} must record host_snapshot_untrusted diagnostic: {res}",
                )

    def test_guardrail2_background_active_normalizes_at_boundary_and_protects_cmd_stop(self) -> None:
        fq_brief = f"{self.issue_ref}:brief:3.1#1"
        snap_path = self.root / "bg.json"
        fresh = datetime.now(timezone.utc).isoformat()

        for label, extra in (
            ("background_active_true", {"background_active": True}),
            ("active_background_tasks_1", {"active_background_tasks": 1}),
        ):
            with self.subTest(case=label):
                _write_snapshot(
                    snap_path,
                    {
                        "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                        "sessions": {fq_brief: {"state": "exited", "last_activity_at": fresh, **extra}},
                    },
                )
                hstore = FileHostSessionStore(snap_path)
                snap = hstore.query_sessions()
                self.assertTrue(snap.trusted)
                self.assertEqual(snap.sessions[fq_brief]["state"], "running")
                self.assertTrue(hstore.is_session_running_on_host(fq_brief))

                # Patrol must NOT report 失联 when background work is active.
                res = self._run_patrol_with_store(hstore, dry_run=True)
                self.assertEqual(res["would_record"], [])
                self.assertEqual(res["patrol_capability"]["mode"], "snapshot_only")

                # cmd_stop must see session as running and refuse to release the claim.
                issue_stop = self.forge.create_issue(
                    REPO, f"TE3-cmd-stop-{label}", "正文", OWNER, labels=["loop", "loop:阶段交付"]
                )
                stop_ref = issue_stop["ref"]
                fq_stop = f"{stop_ref}:brief:1#1"
                t0 = (self.now - timedelta(minutes=10)).isoformat()
                _seed_record(
                    self.forge, stop_ref, OWNER,
                    {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                        "at": t0, "owner": OWNER, "source": "用户", "repos": [REPO],
                        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    write_log_home=self.home,
                )
                _seed_record(
                    self.forge, stop_ref, OWNER,
                    {
                        "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                        "at": t0, "version": 1, "tier": "直行",
                        "stages": [{"id": "1", "name": "承接", "task": "澄清", "done_when": ["通过"]}],
                        "gates": {}, "confirm": {"承接": "关", "合并主分支": "开"}, "retro": False,
                    },
                    write_log_home=self.home,
                )
                _seed_record(
                    self.forge, stop_ref, OWNER,
                    {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": t0, "state": "on"},
                    write_log_home=self.home,
                )
                _seed_record(
                    self.forge, stop_ref, OWNER,
                    {
                        "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                        "refs": [], "at": t0, "title": "承接", "session": "阶段", "done_when": ["通过"],
                    },
                    write_log_home=self.home,
                )
                _seed_record(
                    self.forge, stop_ref, OWNER,
                    {
                        "v": 1, "kind": "receipt", "key": "receipt:1#1", "by": "阶段", "stage": "1", "attempt": 1,
                        "refs": ["brief:1#1"], "at": t0, "status": "完成",
                        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                    },
                    write_log_home=self.home,
                )
                idx_path = claim_index_path(
                    stop_ref, "claim:1#1:1", fallback_dir=self.home, write_log=self.wl, forge=self.forge
                )
                write_claim_index(
                    idx_path,
                    build_claim_index_payload(
                        issue_ref=stop_ref,
                        local_claim_id="claim:1#1:1",
                        local_brief_key="brief:1#1",
                        unit_id="1",
                        attempt=1,
                        seq=1,
                        role="阶段",
                        repo=REPO,
                        mode="light",
                        cwd=str(self.root / f"wt_{label}"),
                    ),
                )
                _write_snapshot(
                    snap_path,
                    {
                        "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                        "sessions": {
                            fq_brief: {"state": "exited", "last_activity_at": fresh, **extra},
                            fq_stop: {"state": "exited", "last_activity_at": fresh, **extra},
                        },
                    },
                )
                hstore_stop = FileHostSessionStore(snap_path, terminate_callback=lambda _k: True)
                stop_args = argparse.Namespace(
                    action=f"stop:{stop_ref}:1#1",
                    issue=stop_ref,
                    json=True,
                )
                prev_cwd = os.getcwd()
                out_s = io.StringIO()
                err_s = io.StringIO()
                try:
                    os.chdir(self.sched_dir)
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(
                        out_s
                    ), redirect_stderr(err_s):
                        rc_stop = commands_session.cmd_stop(
                            stop_args, self.forge, self.config, write_log=self.wl, host_store=hstore_stop
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(rc_stop, 0, err_s.getvalue())
                stop_payload = json.loads(out_s.getvalue())
                self.assertFalse(stop_payload["stopped"], f"cmd_stop must refuse stop while normalized running: {stop_payload}")
                loaded_claim = load_claim_index(
                    stop_ref, "claim:1#1:1", fallback_dir=self.home, write_log=self.wl, forge=self.forge
                )
                self.assertIsNotNone(loaded_claim)
                self.assertIsNone(loaded_claim.get("released_at"), "claim must remain unreleased while running")

    def test_guardrail3_transient_grace_defers_and_expires_while_plain_exited_still_reports_d1a(self) -> None:
        fq_brief = f"{self.issue_ref}:brief:3.1#1"
        snap_path = self.root / "grace.json"
        now_utc = datetime.now(timezone.utc)
        fresh = now_utc.isoformat()

        # 1) Unexpired transient_grace_seconds -> defers 失联, records diagnostic, keeps patrol alive.
        _write_snapshot(
            snap_path,
            {
                "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                "sessions": {
                    fq_brief: {
                        "state": "exited",
                        "transient_grace_seconds": 120,
                        "state_changed_at": (now_utc - timedelta(seconds=20)).isoformat(),
                    }
                },
            },
        )
        hstore = FileHostSessionStore(snap_path)
        # Transient grace MUST NOT rewrite state to running at host_sessions boundary (avoids cmd_stop stop-fail deadlock).
        self.assertEqual(hstore.query_sessions().sessions[fq_brief]["state"], "exited")
        self.assertFalse(hstore.is_session_running_on_host(fq_brief))
        res_active = self._run_patrol_with_store(hstore, dry_run=True)
        self.assertEqual(res_active["would_record"], [])
        self.assertFalse(res_active["patrol_should_stop"])
        self.assertTrue(
            any(d.get("transient_grace_active") is True and d.get("target") == "brief:3.1#1" for d in res_active.get("session_diagnostics") or []),
            res_active,
        )

        # 2) Expired transient_grace_seconds -> emits 失联 immediately.
        _write_snapshot(
            snap_path,
            {
                "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                "sessions": {
                    fq_brief: {
                        "state": "exited",
                        "transient_grace_seconds": 30,
                        "state_changed_at": (now_utc - timedelta(seconds=90)).isoformat(),
                    }
                },
            },
        )
        res_expired = self._run_patrol_with_store(hstore, dry_run=True)
        self.assertEqual(len(res_expired["would_record"]), 1)
        self.assertEqual(res_expired["would_record"][0]["finding"], "失联")

        # 3) Plain exited without extension fields -> D1=A immediately reports 失联.
        _write_snapshot(
            snap_path,
            {
                "v": 1, "trusted": True, "updated_at": fresh, "max_age_seconds": 300,
                "sessions": {fq_brief: {"state": "exited", "exit_reason": "crashed"}},
            },
        )
        res_plain = self._run_patrol_with_store(hstore, dry_run=False)
        self.assertEqual(len(res_plain["findings"]), 1)
        self.assertEqual(res_plain["findings"][0]["finding"], "失联")

    def test_single_snapshot_per_dry_run_no_reconcile_recheck_and_slow_query_grace(self) -> None:
        from xxn_lite_loop.forge import HostSessionSnapshot

        # Add a second issue to verify multi-issue dry-run queries host store strictly once.
        issue2 = self._seed_running_issue()
        fq1 = f"{self.issue_ref}:brief:3.1#1"
        fq2 = f"{issue2}:brief:3.1#1"

        class _FlippingStore:
            def __init__(self) -> None:
                self.calls = 0

            def refresh(self) -> None:
                return None

            def query_sessions(self) -> HostSessionSnapshot:
                self.calls += 1
                if self.calls == 1:
                    return HostSessionSnapshot(trusted=False, sessions={}, error="first_untrusted")
                return HostSessionSnapshot(
                    trusted=True,
                    sessions={
                        fq1: {"state": "running"},
                        f"{self.issue_ref}:brief:2#1": {"state": "running"},
                        fq2: {"state": "running"},
                    },
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )

        flip = _FlippingStore()
        out_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.patrol_dir)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(out_buf):
                rc = cmd_patrol(
                    _patrol_args(dry_run=True),
                    self.forge,
                    self.config,
                    write_log=self.wl,
                    host_store=flip,
                )
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0)
        res = json.loads(out_buf.getvalue())
        self.assertEqual(flip.calls, 1, "dry-run must capture host snapshot strictly once")
        self.assertEqual(res["would_record"], [], "must not mix untrusted diagnostic with reconcile mismatch")
        self.assertTrue(any(d.get("host_snapshot_untrusted") for d in res.get("session_diagnostics") or []))

        # Slow query (75s after patrol start): session exited 1s before snapshot sample with 30s grace.
        t_start = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        t_sample = t_start + timedelta(seconds=75)
        t_exit = t_sample - timedelta(seconds=1)
        snap_path = self.root / "slow_grace.json"
        _write_snapshot(
            snap_path,
            {
                "v": 1,
                "trusted": True,
                "updated_at": t_sample.isoformat(),
                "max_age_seconds": 300,
                "sessions": {
                    fq1: {
                        "state": "exited",
                        "transient_grace_seconds": 30,
                        "state_changed_at": t_exit.isoformat(),
                    }
                },
            },
        )
        hstore_slow = FileHostSessionStore(snap_path, now_fn=lambda: t_sample)
        with mock.patch("xxn_lite_loop.patrol.datetime") as mock_dt:
            mock_dt.now.return_value = t_start
            res_slow = self._run_patrol_with_store(hstore_slow, dry_run=True, issue=self.issue_ref)
        self.assertEqual(res_slow["would_record"], [], f"Slow query must evaluate grace against snapshot sample time: {res_slow}")
        self.assertTrue(any(d.get("transient_grace_active") is True for d in res_slow.get("session_diagnostics") or []))

    def test_dry_run_patrol_capability_reuses_captured_snapshot_without_reread(self) -> None:
        fq_brief = f"{self.issue_ref}:brief:3.1#1"
        snap_path = self.root / "flip-real.json"
        fresh = datetime.now(timezone.utc).isoformat()

        # Case 1: disk is untrusted on first read, then overwritten with trusted snapshot before summary builds.
        _write_snapshot(
            snap_path,
            {"v": 1, "trusted": False, "error": "collector_busy", "sessions": {}},
        )
        orig_read = FileHostSessionStore._read_snapshot_from_disk
        read_calls = 0

        def _read_and_flip_to_trusted(store_self: FileHostSessionStore) -> Any:
            nonlocal read_calls
            read_calls += 1
            snap = orig_read(store_self)
            if read_calls == 1:
                _write_snapshot(
                    snap_path,
                    {
                        "v": 1,
                        "trusted": True,
                        "updated_at": fresh,
                        "max_age_seconds": 300,
                        "sessions": {fq_brief: {"state": "running"}},
                    },
                )
            return snap

        hstore1 = FileHostSessionStore(snap_path)
        with mock.patch.object(FileHostSessionStore, "_read_snapshot_from_disk", autospec=True, side_effect=_read_and_flip_to_trusted):
            res1 = self._run_patrol_with_store(hstore1, dry_run=True)

        self.assertEqual(read_calls, 1, "dry-run must read snapshot from disk strictly once")
        self.assertEqual(res1["would_record"], [])
        self.assertTrue(any(d.get("host_snapshot_untrusted") is True for d in res1.get("session_diagnostics") or []))
        self.assertFalse(res1["patrol_capability"]["snapshot_trusted"])
        self.assertEqual(res1["patrol_capability"]["mode"], "standard_fallback")

        # Case 2: disk is trusted on first read, then overwritten with untrusted snapshot before summary builds.
        _write_snapshot(
            snap_path,
            {
                "v": 1,
                "trusted": True,
                "updated_at": fresh,
                "max_age_seconds": 300,
                "sessions": {fq_brief: {"state": "running", "last_activity_at": fresh}},
            },
        )
        read_calls = 0

        def _read_and_flip_to_untrusted(store_self: FileHostSessionStore) -> Any:
            nonlocal read_calls
            read_calls += 1
            snap = orig_read(store_self)
            if read_calls == 1:
                _write_snapshot(
                    snap_path,
                    {"v": 1, "trusted": False, "error": "expired_after_read", "sessions": {}},
                )
            return snap

        hstore2 = FileHostSessionStore(snap_path)
        with mock.patch.object(FileHostSessionStore, "_read_snapshot_from_disk", autospec=True, side_effect=_read_and_flip_to_untrusted):
            res2 = self._run_patrol_with_store(hstore2, dry_run=True)

        self.assertEqual(read_calls, 1, "dry-run must read snapshot from disk strictly once")
        self.assertEqual(res2["would_record"], [])
        self.assertTrue(res2["patrol_capability"]["snapshot_trusted"])
        self.assertEqual(res2["patrol_capability"]["mode"], "snapshot_only")

        # Existing file with collector error text containing "不存在" must keep exists=True.
        from xxn_lite_loop.forge import HostSessionSnapshot

        probe_collector_err = probe_zero_token_patrol_capability(
            host_sessions=str(snap_path),
            config=self.config,
            captured_snapshot=HostSessionSnapshot(
                trusted=False,
                sessions={},
                error="H6 宿主会话快照未标记为可信：会话不存在",
            ),
        )
        self.assertTrue(probe_collector_err["snapshot"]["exists"])
        self.assertFalse(probe_collector_err["snapshot"]["trusted"])

    def test_guardrail3_overflow_fallback_timestamps_degrade_untrusted_while_plain_exited_reports_d1a(self) -> None:
        issue_plain = self._seed_running_issue()
        fq_grace = f"{self.issue_ref}:brief:3.1#1"
        fq_plain = f"{issue_plain}:brief:3.1#1"
        snap_path = self.root / "overflow-fallback.json"
        fresh = datetime.now(timezone.utc).isoformat()

        for field_name, bad_ts in (
            ("exited_at", "9999-12-31T23:59:59-01:00"),
            ("last_activity_at", "9999-12-31T23:59:59-01:00"),
            ("exited_at", "0001-01-01T00:00:00+01:00"),
        ):
            with self.subTest(field=field_name, ts=bad_ts):
                _write_snapshot(
                    snap_path,
                    {
                        "v": 1,
                        "trusted": True,
                        "updated_at": fresh,
                        "max_age_seconds": 300,
                        "sessions": {
                            fq_grace: {
                                "state": "exited",
                                "transient_grace_seconds": 30,
                                field_name: bad_ts,
                            },
                            fq_plain: {
                                "state": "exited",
                                "exit_reason": "crashed",
                            },
                        },
                    },
                )
                hstore = FileHostSessionStore(snap_path)
                res = self._run_patrol_with_store(hstore, dry_run=True)
                self.assertEqual(
                    [(w["issue"], w["finding"]) for w in res["would_record"]],
                    [(issue_plain, "失联")],
                    f"{field_name}={bad_ts} must not emit 失联 while plain exited still emits D1=A: {res}",
                )
                self.assertTrue(
                    any(
                        d.get("issue") == self.issue_ref
                        and d.get("host_snapshot_untrusted") is True
                        for d in (res.get("session_diagnostics") or [])
                    ),
                    f"overflow {field_name} must record untrusted diagnostic: {res}",
                )
                self.assertFalse(res["patrol_should_stop"])

        # Non-dry-run path must also skip 失联 for overflow fallback timestamp while recording plain exited.
        _write_snapshot(
            snap_path,
            {
                "v": 1,
                "trusted": True,
                "updated_at": fresh,
                "max_age_seconds": 300,
                "sessions": {
                    fq_grace: {
                        "state": "exited",
                        "transient_grace_seconds": 30,
                        "exited_at": "9999-12-31T23:59:59-01:00",
                    },
                    fq_plain: {
                        "state": "exited",
                        "exit_reason": "crashed",
                    },
                },
            },
        )
        res_live = self._run_patrol_with_store(FileHostSessionStore(snap_path), dry_run=False)
        self.assertEqual([(f["issue"], f["finding"]) for f in res_live["findings"]], [(issue_plain, "失联")])
        self.assertTrue(
            any(
                d.get("issue") == self.issue_ref and d.get("host_snapshot_untrusted") is True
                for d in (res_live.get("session_diagnostics") or [])
            ),
            res_live,
        )

    def test_running_session_overflow_last_activity_at_skips_silent_timeout_and_emits_strict_json(self) -> None:
        issue_plain = self._seed_running_issue()
        fq_running = f"{self.issue_ref}:brief:3.1#1"
        fq_plain = f"{issue_plain}:brief:3.1#1"
        snap_path = self.root / "running-overflow.json"
        fresh = datetime.now(timezone.utc).isoformat()

        def _reject_nonstandard_json_constant(token: str) -> Any:
            raise ValueError(f"non-standard JSON constant: {token}")

        for dry_run_flag in (True, False):
            with self.subTest(dry_run=dry_run_flag):
                _write_snapshot(
                    snap_path,
                    {
                        "v": 1,
                        "trusted": True,
                        "updated_at": fresh,
                        "max_age_seconds": 300,
                        "sessions": {
                            fq_running: {
                                "state": "running",
                                "turns": 3,
                                "last_activity_at": "9999-12-31T23:59:59-01:00",
                            },
                            fq_plain: {
                                "state": "exited",
                                "exit_reason": "crashed",
                            },
                        },
                    },
                )
                hstore = FileHostSessionStore(snap_path)
                out_buf = io.StringIO()
                prev_cwd = os.getcwd()
                try:
                    os.chdir(self.patrol_dir)
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(out_buf):
                        rc = cmd_patrol(
                            _patrol_args(dry_run=dry_run_flag, host_sessions=str(snap_path)),
                            self.forge,
                            self.config,
                            write_log=self.wl,
                            host_store=hstore,
                        )
                finally:
                    os.chdir(prev_cwd)
                self.assertEqual(rc, 0)
                res = json.loads(out_buf.getvalue(), parse_constant=_reject_nonstandard_json_constant)
                self.assertEqual(res["suspects"], [], f"overflow last_activity_at must not emit silent_too_long: {res}")
                self.assertTrue(
                    any(
                        d.get("issue") == self.issue_ref
                        and d.get("target") == "brief:3.1#1"
                        and d.get("activity_unavailable") is True
                        for d in (res.get("session_diagnostics") or [])
                    ),
                    res,
                )
                expected_key = "would_record" if dry_run_flag else "findings"
                self.assertEqual([(item["issue"], item["finding"]) for item in res[expected_key]], [(issue_plain, "失联")])


class TestTE4MainlineWaitDenoising(unittest.TestCase):
    def _build_mainline_issue(
        self,
        *,
        mode: str,
        age_minutes: int,
        include_targets: bool = True,
        include_evidence: bool = True,
        corrupt_evidence: bool = False,
        extra_running_brief: bool = False,
    ) -> tuple[dict[str, Any], Any, datetime]:
        now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        t_ask = (now - timedelta(minutes=age_minutes)).isoformat()
        t_base = (now - timedelta(minutes=age_minutes + 30)).isoformat()
        head_sha = "a" * 40
        baseline = "loop/org+app-1-main"
        targets = {REPO: {"base_branch": "main", "head": head_sha}}

        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "store.json")
            iss = forge.create_issue(REPO, f"TE4-{mode}", "正文", OWNER, labels=["loop"])
            ref = iss["ref"]
            _seed_record(
                forge,
                ref,
                OWNER,
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": t_base, "owner": OWNER, "source": "用户", "repos": [REPO],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
            )
            _seed_record(
                forge,
                ref,
                OWNER,
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "at": t_base, "version": 1, "tier": "直行", "mainline_merge": True,
                    "stages": [{"id": "3.1", "name": "交付", "task": "实现", "done_when": ["通过"]}],
                    "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                    "retro": False,
                },
            )
            _seed_record(
                forge,
                ref,
                OWNER,
                {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": t_base, "state": "on"},
            )
            _seed_record(
                forge,
                ref,
                OWNER,
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "at": t_base, "title": "交付", "session": "阶段", "done_when": ["通过"],
                },
            )
            if not extra_running_brief:
                forge.set_pr(
                    ref,
                    "3.1#1",
                    pr_id=f"{REPO}#10",
                    repo=REPO,
                    head=head_sha,
                    base_branch=baseline,
                    state="open",
                    landed_sha=head_sha,
                    baseline_tip_sha=head_sha,
                )
                _seed_record(
                    forge,
                    ref,
                    OWNER,
                    {
                        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                        "refs": ["brief:3.1#1"], "at": t_base, "status": "完成",
                        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                        "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
                        "delivery_pr": {"pr": f"{REPO}#10", "head": head_sha},
                    },
                )
                _seed_record(
                    forge,
                    ref,
                    OWNER,
                    {
                        "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1",
                        "attempt": 1, "refs": ["brief:3.1#1"], "at": t_base, "brief": "brief:3.1#1", "reason": "done",
                    },
                )
                _seed_record(
                    forge,
                    ref,
                    OWNER,
                    {
                        "v": 1, "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(f'{REPO}#10')}:{head_sha[:8]}",
                        "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "at": t_base,
                        "decision": "同意", "pr": f"{REPO}#10", "head": head_sha,
                    },
                )
                forge.mark_pr_merged(
                    ref,
                    "3.1#1",
                    pr_id=f"{REPO}#10",
                    repo=REPO,
                    head=head_sha,
                    base_branch=baseline,
                    landed_sha=head_sha,
                    baseline_tip_sha=head_sha,
                    merged_at=t_base,
                )

            if mode == "ordinary_ask":
                _seed_record(
                    forge,
                    ref,
                    OWNER,
                    {
                        "v": 1, "kind": "ask", "key": "ask:入口:3.1:p1:r1", "by": "调度", "stage": "3.1",
                        "refs": [], "at": t_ask, "topic": "确认开工", "options": [],
                    },
                )
            else:
                _seed_record(
                    forge,
                    ref,
                    OWNER,
                    {
                        "v": 1, "kind": "ask", "key": "ask:合并主分支:mainline:p1:r1", "by": "调度", "stage": "",
                        "refs": ["plan:v1"], "at": t_ask, "topic": "合并主分支", "options": [], "targets": targets,
                    },
                )
                if mode == "confirmed_wait":
                    _seed_record(
                        forge,
                        ref,
                        OWNER,
                        {
                            "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户",
                            "stage": "", "refs": ["ask:合并主分支:mainline:p1:r1"], "at": t_ask,
                            "decision": "同意", "targets": targets,
                        },
                    )
                elif mode == "rejected_wait":
                    _seed_record(
                        forge,
                        ref,
                        OWNER,
                        {
                            "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户",
                            "stage": "", "refs": ["ask:合并主分支:mainline:p1:r1"], "at": t_ask,
                            "decision": "拒绝", "answer": "暂不合入",
                        },
                    )

            raw_iss = forge.get_issue(ref)
            if include_targets:
                raw_iss["mainline_targets"] = targets
            if include_evidence:
                raw_iss["mainline_evidence"] = {
                    REPO: {
                        "default_branch": "main",
                        "baseline_branch": baseline,
                        "baseline_deleted": corrupt_evidence,
                        "baseline_tip": head_sha,
                        "baseline_covers_required": not corrupt_evidence,
                    }
                }
            raw_iss["mainline_status"] = {"verified": False, "repos": {REPO: {"verified": False}}, "errors": []}
            folded = fold_issue(raw_iss, OWNER)
            return raw_iss, folded, now

    def _run_reminders(
        self, raw_iss: dict[str, Any], folded: Any, now: datetime
    ) -> tuple[list[dict[str, Any]], bool | None, list[dict[str, Any]]]:
        thresholds = {
            "context_pct": 70,
            "max_turns": 60,
            "stale_minutes": 60,
            "bell_reminder_minutes": 15,
            "user_wait_reminder_hours": 24,
            "interval_minutes": 15,
        }
        reminders, _, _, should_stop, handoff = _collect_time_based_reminders_and_handoff(
            hydrated_issues=[raw_iss],
            folded_by_ref={folded.ref: folded},
            config={"owner": OWNER, "repos": [REPO]},
            host_sessions={},
            thresholds=thresholds,
            rt_all={"reminded_bells": {}, "reminded_user_waits": {}},
            now_dt=now,
            scope="global",
            has_active_findings_or_suspects=False,
        )
        return reminders, should_stop, handoff

    def test_guardrail4_healthy_mainline_wait_quiet_vs_fault_rejected_active_and_24h(self) -> None:
        # 1) Healthy confirmed mainline wait (>15m) skips 15m bell_reminder.
        iss1, f1, now1 = self._build_mainline_issue(mode="confirmed_wait", age_minutes=45)
        rems1, stop1, _ = self._run_reminders(iss1, f1, now1)
        self.assertEqual(rems1, [], f"Healthy confirmed mainline wait must not emit 15m bell: {rems1}")
        self.assertTrue(stop1)

        # 2) Faulty mainline wait (missing targets / missing evidence / deleted baseline) MUST remind!
        for label, kw in (
            ("missing_targets", {"include_targets": False, "include_evidence": True}),
            ("missing_evidence", {"include_targets": True, "include_evidence": False}),
            ("corrupt_evidence", {"include_targets": True, "include_evidence": True, "corrupt_evidence": True}),
        ):
            with self.subTest(fault=label):
                iss_f, f_f, now_f = self._build_mainline_issue(mode="confirmed_wait", age_minutes=45, **kw)
                rems_f, _, _ = self._run_reminders(iss_f, f_f, now_f)
                self.assertTrue(
                    any(r["type"] == "bell_reminder" and r["to"] == "搭档" for r in rems_f),
                    f"{label} must NOT be silenced: {rems_f}",
                )

        # 3a) Healthy unanswered ask:合并主分支 at 1h (15m-24h window) skips 15m bell_reminder.
        iss_1h, f_1h, now_1h = self._build_mainline_issue(mode="ask_wait", age_minutes=60)
        rems_1h, stop_1h, handoff_1h = self._run_reminders(iss_1h, f_1h, now_1h)
        self.assertEqual(rems_1h, [], f"Healthy ask:合并主分支 at 1h must skip 15m bell: {rems_1h}")
        self.assertTrue(stop_1h)
        self.assertEqual(len(handoff_1h), 1)
        self.assertEqual(handoff_1h[0]["ask"], "ask:合并主分支:mainline:p1:r1")

        # 3b) Healthy unanswered ask:合并主分支 at 26h emits 24h reminder and hands off user_waits.
        iss_26h, f_26h, now_26h = self._build_mainline_issue(mode="ask_wait", age_minutes=26 * 60)
        rems_26h, stop_26h, handoff_26h = self._run_reminders(iss_26h, f_26h, now_26h)
        self.assertTrue(
            any(r["type"] == "user_wait_24h_reminder" and r["ask"] == "ask:合并主分支:mainline:p1:r1" for r in rems_26h),
            rems_26h,
        )
        self.assertTrue(stop_26h)
        self.assertEqual(len(handoff_26h), 1)

        # 4a) Rejected mainline confirm MUST remind partner.
        iss_rej, f_rej, now_rej = self._build_mainline_issue(mode="rejected_wait", age_minutes=45)
        rems_rej, _, _ = self._run_reminders(iss_rej, f_rej, now_rej)
        self.assertTrue(any(r["type"] == "bell_reminder" and r["to"] == "搭档" for r in rems_rej), rems_rej)

        # 4b) Active running brief globally prevents silencing mainline ask.
        iss_act, f_act, now_act = self._build_mainline_issue(
            mode="ask_wait", age_minutes=60, extra_running_brief=True
        )
        rems_act, _, _ = self._run_reminders(iss_act, f_act, now_act)
        self.assertTrue(
            any(r.get("type") == "bell_reminder" and r.get("ask") == "ask:合并主分支:mainline:p1:r1" for r in rems_act),
            rems_act,
        )

        # 4c) Ordinary ask:入口:... (>15m) MUST still emit 15m bell_reminder.
        iss_ord, f_ord, now_ord = self._build_mainline_issue(mode="ordinary_ask", age_minutes=45)
        rems_ord, _, _ = self._run_reminders(iss_ord, f_ord, now_ord)
        self.assertTrue(
            any(r.get("type") == "bell_reminder" and r.get("ask") == "ask:入口:3.1:p1:r1" for r in rems_ord),
            rems_ord,
        )

        # 4d) Remote mainline PR lookup error in mainline_status MUST NOT be silenced even when targets/evidence match.
        iss_pr_err, f_pr_err, now_pr_err = self._build_mainline_issue(mode="confirmed_wait", age_minutes=45)
        iss_pr_err["mainline_status"] = {
            "verified": False,
            "repos": {REPO: {"verified": False, "error": f"GitHub 查询主干 PR 失败（{REPO} loop/org+app-1-main->main）：timeout"}},
            "errors": [f"GitHub 查询主干 PR 失败（{REPO} loop/org+app-1-main->main）：timeout"],
        }
        rems_pr_err, _, _ = self._run_reminders(iss_pr_err, fold_issue(iss_pr_err, OWNER), now_pr_err)
        self.assertTrue(
            any(r.get("type") == "bell_reminder" and r.get("to") == "搭档" for r in rems_pr_err),
            f"PR lookup failure must not be silenced: {rems_pr_err}",
        )

        # 4e) Paused unanswered ask:合并主分支 whose targets drifted from live mainline_targets MUST NOT be silenced.
        iss_drift, _, now_drift = self._build_mainline_issue(mode="ask_wait", age_minutes=60)
        new_head = "b" * 40
        iss_drift["mainline_targets"] = {REPO: {"base_branch": "main", "head": new_head}}
        iss_drift["mainline_evidence"][REPO]["baseline_tip"] = new_head
        rems_drift, _, _ = self._run_reminders(iss_drift, fold_issue(iss_drift, OWNER), now_drift)
        self.assertTrue(
            any(r.get("type") == "bell_reminder" and r.get("ask") == "ask:合并主分支:mainline:p1:r1" for r in rems_drift),
            f"Drifted mainline ask must not be silenced: {rems_drift}",
        )


if __name__ == "__main__":
    unittest.main()
