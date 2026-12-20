"""Unit tests for PR-1.5 (D4): ledger-authoritative revocation, `cmd_stop` host-gated marker release,
index retention until `loop:已结束`, dual-track ADE Check #5 (`worktree_warnings`), legacy `~/.xxn-loop/work`
and `takeover_pending` invariance, and offline GitLab subgroup/port compatibility."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from claim_git_helpers import init_offline_repo, run_git as _git  # noqa: E402
from xxn_lite_loop import commands_session, forge_factory, loop as loop_cli  # noqa: E402
from xxn_lite_loop.claim_store import find_claim_indices_for_issue  # noqa: E402
from xxn_lite_loop.host_sessions import resolve_host_session_store
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.reconcile import evaluate_issue_worktrees, evaluate_issue_worktrees_with_warnings, reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO = "org/app"

VALID_DESIGN_MD = """# D4 收尾适配测试

## 需求目标
验证 D4 收尾释放与 ADE Check #5。

## 范围
### 做
- D4 认领释放与提醒
### 不做
- 无

## 验收标准
- AC-1 D4 全条款通过

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | D4 闭环 | 认领、停机、收尾 | 通过 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 交付项 | 判定1 | org/app |

## 涉及仓库
- 主仓：org/app
"""


class SessionFixture:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检", "跟进"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / ".fake-forge.json"
        self.config_path = self.root / ".loop-config.json"
        self.config = {"owner": OWNER, "repos": [REPO]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        (self.home / "preferences.yaml").write_text("patrol:\n  grace_seconds: 0\n", encoding="utf-8")
        FakeForge(self.store_path)

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        config_path: Path | None = None,
    ) -> tuple[int, str, str]:
        env_patch = {"XXN_LOOP_HOME": str(self.home), **(extra_env or {})}
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        cfg = config_path or self.config_path
        with mock.patch.dict(os.environ, env_patch, clear=False):
            os.chdir(cwd)
            try:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = loop_cli.main(["--store", str(self.store_path), "--config", str(cfg), *argv])
            finally:
                os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _seed_stage31_issue(
        self,
        title: str = "D4Demo",
        *,
        repo: str = REPO,
        config_path: Path | None = None,
    ) -> tuple[str, dict[str, Any]]:
        design_text = VALID_DESIGN_MD.replace(REPO, repo)
        dfile = self.root / f"design-{title}.md"
        dfile.write_text(design_text, encoding="utf-8")
        rc, out, err = self._run_cli(
            ["new", "--repo", repo, "--title", title, "--file", str(dfile)],
            cwd=self.home / "roles" / "搭档",
            config_path=config_path,
        )
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]
        rc, _, err = self._run_cli(
            ["design", "--issue", issue_ref, "--file", str(dfile)],
            cwd=self.home / "roles" / "搭档",
            config_path=config_path,
        )
        self.assertEqual(rc, 0, err)

        plan_file = self.root / f"plan-{title}.md"
        plan_file.write_text(
            '---\nversion: 1\nstages:\n  - id: "3.1"\n    name: "交付"\n    task: "实现交付"\n    done_when:\n      - "判定1"\ngates:\n  进入阶段交付: 自动\nconfirm:\n  确认开工: 关\n  合并进基线: 关\nretro: false\n---\n路线',
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(
            ["record", "plan", "--issue", issue_ref, "--file", str(plan_file)],
            cwd=self.home / "roles" / "搭档",
            config_path=config_path,
        )
        self.assertEqual(rc, 0, err)
        run_file = self.root / f"run-{title}.md"
        run_file.write_text("---\nstate: on\n---\n开工", encoding="utf-8")
        rc, _, err = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--file", str(run_file)],
            cwd=self.home / "roles" / "搭档",
            config_path=config_path,
        )
        self.assertEqual(rc, 0, err)

        for _ in range(4):
            rc, out_n, err_n = self._run_cli(
                ["next", "--issue", issue_ref, "--json"],
                cwd=self.home / "roles" / "调度",
                config_path=config_path,
            )
            self.assertEqual(rc, 0, err_n)
            act = json.loads(out_n)["actions"][0]
            if act["type"] == "记确认（自动通过）":
                rc, _, err_c = self._run_cli(
                    ["record", "confirm", "--action", act["key"]],
                    cwd=self.home / "roles" / "调度",
                    config_path=config_path,
                )
                self.assertEqual(rc, 0, err_c)
                continue
            self.assertEqual(act["type"], "开会话", act)
            rc, out_b, err_b = self._run_cli(
                ["brief", "--action", act["key"]],
                cwd=self.home / "roles" / "调度",
                config_path=config_path,
            )
            self.assertEqual(rc, 0, err_b)
            return issue_ref, json.loads(out_b)
        raise AssertionError("failed to open brief:3.1#1")

    def _stop_fixture(self, state):
        ref, brief = self._seed_stage31_issue("Stop-" + state)
        fq = brief["fq_key"]
        base = brief["baseline_branch"]
        root = self.root / state
        repo, _ = init_offline_repo(root, "app", remote_url=f"https://github.com/{REPO}.git", baseline_branch=base)
        wt = root / "wt"
        _git(repo, "worktree", "add", "--detach", str(wt), base)
        rc, result, err = self._run_cli(["claim", "--brief", fq, "--json"], cwd=wt)
        self.assertEqual(rc, 0, err)
        marker = Path(json.loads(result)["marker_path"])
        rc, _, err = self._run_cli(["close", "--issue", ref, "--result", "放弃", "--reason", "停止"], cwd=self.home / "roles/搭档")
        self.assertEqual(rc, 0, err)
        sched = self.home / "roles/调度"
        _, out, _ = self._run_cli(["next", "--issue", ref, "--json"], cwd=sched)
        key = json.loads(out)["actions"][0]["key"]
        path = root / "sessions.json"
        return fq, key, marker, path


class TestD4AdeReconcileAndStopRelease(SessionFixture, unittest.TestCase):
    def test_stop_uses_latest_trigger_not_brief(self):
        records = {
            "brief": {"at": "2026-12-18T12:00:00Z"},
            "receipt": {"at": "2026-12-18T11:50:00Z"},
            "close": {"at": "2026-12-18T19:45:00+08:00"},
            "invalid": {"at": "invalid"},
        }
        self.assertEqual(commands_session._stop_trigger_at(list(records), "brief", records),
                         "2026-12-18T11:50:00+00:00")
        self.assertIsNone(commands_session._stop_trigger_at(["brief", "invalid"], "brief", records))

    def test_stop_stale_retry_refresh_and_replay(self):
        from gate.checker.indep_checker import check_after_write

        build = forge_factory.build_cli_runtime
        scheduler = self.home / "roles/调度"
        log = self.home / "write-log.jsonl"
        script = self.root / "refresh snapshot.py"
        script.write_text(
            "import sys, pathlib, json, datetime\n"
            "path, counter = map(pathlib.Path, sys.argv[1:])\n"
            "with counter.open('a') as f: f.write('x')\n"
            "now = datetime.datetime.now(datetime.timezone.utc).isoformat()\n"
            "path.write_text(json.dumps(dict(v=1, trusted=True, updated_at=now, sessions={})))\n",
            encoding="utf-8",
        )
        join = subprocess.list2cmdline if os.name == "nt" else shlex.join
        for case in ("stale", "expired", "missing", "replay"):
            with self.subTest(case=case):
                fq, key, marker, path = self._stop_fixture(case)
                counter = path.with_suffix(".calls")
                sentinel = path.with_suffix(".patrol")
                env = {"XXN_LOOP_HOST_REFRESH_CMD": "", "XXN_LOOP_HOST_SESSIONS": str(path),
                       "XXN_LOOP_HOST_TERMINATE_CMD": "",
                       "XXN_LOOP_PATROL_PRESCREEN_CMD": join([sys.executable, str(script), str(path), str(sentinel)])}

                def runtime(args, **kwargs):
                    rt = build(args, **kwargs)
                    return replace(rt, host_store=resolve_host_session_store(args, rt.config, env=env, home_dir=self.home))

                def running(age):
                    at = datetime.now(timezone.utc) - timedelta(seconds=age)
                    path.write_text(json.dumps({"v": 1, "trusted": True, "updated_at": at.isoformat(),
                                                "sessions": {fq: {"state": "running"}}}), encoding="utf-8")

                argv = ["stop", "--action", key]
                with mock.patch.object(forge_factory, "build_cli_runtime", runtime), mock.patch.object(
                    commands_session, "_STOP_RECHECK_SECONDS", 0
                ):
                    if case == "stale":
                        running(240)
                        before = self.store_path.read_bytes(), log.read_bytes()
                        rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                        self.assertEqual(rc, 3, (out, err))
                        data = json.loads(out)
                        self.assertTrue(data["snapshot_stale"] and data["retryable"])
                        self.assertFalse(data["stopped"] or data["authority_revoked"])
                        self.assertGreater(data["retry_after_seconds"], 0)
                        self.assertIn(key, data["recovery_cmd"])
                        self.assertIn("XXN_LOOP_HOST_REFRESH_CMD", err)
                        self.assertEqual(check_no_host_or_model_binding(err + out), [])
                        self.assertEqual((self.store_path.read_bytes(), log.read_bytes()), before)
                        check_after_write(FakeForge(self.store_path), self.home, OWNER, argv, scheduler,
                                          {"rc": rc, "stdout": out, "stderr": err}, config=self.config)
                    if case == "expired":
                        running(305)
                    if case == "replay":
                        env["XXN_LOOP_HOST_SESSIONS"] = ""
                        rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                        self.assertEqual(rc, 0, err)
                        self.assertFalse(json.loads(out)["host_verified"])
                        env["XXN_LOOP_HOST_SESSIONS"] = str(path)
                        running(240)
                        rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                        self.assertEqual(rc, 0, err)
                        self.assertTrue(json.loads(out)["claim_marker_retained"])
                        self.assertFalse(json.loads(out)["host_verified"])
                    if case in ("stale", "replay"):
                        for state in ("exited", None, "running"):
                            for meta in ({}, {"incomplete": True}, {"verified": False},
                                         {"scan_scope": "partial"}, {"scan_scope": "first_line_only"}):
                                at = datetime.now(timezone.utc) - timedelta(seconds=0 if meta else 120)
                                path.write_text(json.dumps(dict(v=1, trusted=True, updated_at=at.isoformat(),
                                    sessions={fq: {"state": state}} if state else {}, probe_meta=meta)), encoding="utf-8")
                                rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                                self.assertEqual(rc, 0 if case == "replay" else 3, (state, meta, out, err))
                                self.assertFalse(json.loads(out)["host_verified"])
                                self.assertTrue(marker.exists())
                        for code in ("pass", "raise SystemExit(1)"):
                            env["XXN_LOOP_HOST_REFRESH_CMD"] = join([sys.executable, "-c", code])
                            running(120)
                            rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                            self.assertEqual(rc, 0 if case == "replay" else 3, err)
                            self.assertFalse(json.loads(out)["host_verified"])
                            self.assertTrue(marker.exists())
                    self.assertTrue(marker.exists())
                    env["XXN_LOOP_HOST_REFRESH_CMD"] = join([sys.executable, str(script), str(path), str(counter)])
                    if case == "missing":
                        for query, role in ((["status", "--json"], "调度"), (["patrol", "--dry-run", "--json"], "巡检")):
                            rc, out, err = self._run_cli(query, cwd=self.home / "roles" / role, extra_env=env)
                            self.assertEqual(rc, 0, (out, err))
                            self.assertFalse(path.exists() or counter.exists())
                    rc, out, err = self._run_cli(argv, cwd=scheduler, extra_env=env)
                    self.assertEqual(rc, 0, (out, err))
                    self.assertTrue(json.loads(out)["stopped"] and json.loads(out)["host_verified"], out)
                    self.assertFalse(marker.exists() or sentinel.exists())
                    self.assertEqual(counter.read_text(encoding="utf-8"), "x")

    def test_stop_rechecks_running_session_once(self) -> None:
        from xxn_lite_loop.forge import now_iso
        from xxn_lite_loop.host_sessions import FileHostSessionStore

        for state in ("exited", "running", "untrusted", "background", "absent"):
            with self.subTest(state=state):
                fq, key, marker, path = self._stop_fixture(state)
                sched = self.home / "roles/调度"
                snap = {"v": 1, "trusted": True, "updated_at": now_iso(), "sessions": {fq: {"state": "running"}}}
                path.write_text(json.dumps(snap), encoding="utf-8")
                calls = []

                def terminate(brief_key: str) -> bool:
                    calls.append(brief_key)
                    if len(calls) == 2:
                        if state == "untrusted":
                            snap["updated_at"] = "2000-01-01T00:00:00Z"
                        elif state == "absent":
                            snap["sessions"] = {}
                        elif state == "background":
                            snap["sessions"][fq] = {"state": "exited", "background_active": True}
                        else:
                            snap["sessions"][fq]["state"] = state
                        path.write_text(json.dumps(snap), encoding="utf-8")
                    return True

                store = FileHostSessionStore(path, terminate_callback=terminate)
                original = commands_session.cmd_stop
                def stop(*args: Any, **kwargs: Any) -> int:
                    kwargs["host_store"] = store
                    return original(*args, **kwargs)

                with (
                    mock.patch.object(commands_session, "cmd_stop", stop),
                    mock.patch.object(commands_session, "_STOP_RECHECK_SECONDS", 0.0),
                    mock.patch("subprocess.run", wraps=subprocess.run) as external,
                ):
                    rc, out, err = self._run_cli(["stop", "--action", key], cwd=sched,
                                                extra_env={"XXN_LOOP_PATROL_PRESCREEN_CMD": "unused-prescreen"})
                self.assertTrue(all(call.args[0][0] == "git" for call in external.call_args_list))
                self.assertEqual(rc, 3 if state == "untrusted" else 0, err)
                self.assertEqual(calls, [fq, fq])
                result = json.loads(out)
                self.assertEqual(result["host_verified"], state != "untrusted")
                if state == "untrusted":
                    self.assertTrue(result["retryable"] and marker.exists())
                    self.assertFalse(result["stopped"] or result["authority_revoked"])
                    continue
                self.assertFalse(result["claim_release_required"])
                self.assertEqual(marker.exists(), state not in {"exited", "absent"})
                if state in {"running", "background"}:
                    self.assertTrue(result["bell_key"].startswith("bell:stop-fail"))
                else:
                    self.assertTrue(result["stopped"])

    def test_d4_1_and_d4_2_untrusted_host_stop_retains_marker_and_guard_and_does_not_block_close(self) -> None:
        issue_ref, b31 = self._seed_stage31_issue("UntrustedStop")
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        main_repo, _ = init_offline_repo(
            self.root / "git1", "app", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
        )
        wt = self.root / "git1" / "wt-1"
        _git(main_repo, "worktree", "add", "--detach", str(wt), baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)
        claim_data = json.loads(out_c)
        marker_path = Path(claim_data["marker_path"])
        index_path = Path(claim_data["index_path"])
        self.assertTrue(marker_path.is_file())
        self.assertTrue(index_path.is_file())

        # Create dirty file + unpushed commit in wt
        (wt / "local.txt").write_text("unpushed\n", encoding="utf-8")
        _git(wt, "add", "local.txt")
        _git(wt, "commit", "-m", "local unpushed")
        (wt / "dirty.txt").write_text("dirty\n", encoding="utf-8")

        # Close issue as 放弃 so scheduler emits stop -> close_issue -> label_done
        rc_cl, out_cl, err_cl = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试不可信快照收尾"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_cl, 0, err_cl)
        cl_payload = json.loads(out_cl)
        self.assertTrue(
            {"dirty_worktree", "unpushed_commits"}.issubset(
                {w["code"] for w in cl_payload.get("worktree_warnings", [])}
            ),
            cl_payload,
        )

        # Scheduler runs stop with UNTRUSTED host snapshot (`host_unavailable=True`)
        forge = FakeForge(self.store_path)
        forge.data["host_unavailable"] = True
        forge.save()
        rc_n, out_n, _ = self._run_cli(
            ["next", "--issue", issue_ref, "--json"],
            cwd=self.home / "roles" / "调度",
        )
        stop_act = json.loads(out_n)["actions"][0]
        self.assertEqual(stop_act["type"], "结束会话")

        rc_st, out_st, err_st = self._run_cli(
            ["stop", "--action", stop_act["key"]],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_st, 0, err_st)
        st_payload = json.loads(out_st)
        self.assertTrue(st_payload["stopped"])
        self.assertIs(st_payload.get("authority_revoked"), True)
        self.assertIs(st_payload.get("host_verified"), False)
        self.assertIs(st_payload.get("claim_release_required"), True)
        self.assertTrue(st_payload.get("claim_marker_retained"), st_payload)
        self.assertEqual(st_payload.get("claim_release_hint"), f"loop claim --release --brief {fq_brief}")
        self.assertIn(f"loop claim --release --brief {fq_brief}", err_st)

        # Marker & Guard MUST stay active when host snapshot was untrusted!
        self.assertTrue(marker_path.is_file(), "untrusted stop must preserve xxn-loop.json marker")
        idx_after_stop = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertIsNone(idx_after_stop.get("released_at"))
        rc_g, _, err_g = self._run_cli(["guard", "--", "gh", "pr", "merge", "1"], cwd=wt)
        self.assertEqual(rc_g, 2, f"Guard must remain active while marker retained, got rc={rc_g}, err={err_g}")

        # `close_issue` and `label_done` MUST NOT be blocked by retained marker or dirty ADE worktree!
        step_results: list[dict[str, Any]] = []
        for _ in range(4):
            rc_n2, out_n2, _ = self._run_cli(
                ["next", "--issue", issue_ref, "--json"],
                cwd=self.home / "roles" / "调度",
            )
            self.assertEqual(rc_n2, 0)
            acts = json.loads(out_n2)["actions"]
            if not acts:
                break
            rc_s, out_s, err_s = self._run_cli(
                ["close", "--action", acts[0]["key"]],
                cwd=self.home / "roles" / "调度",
            )
            self.assertEqual(rc_s, 0, err_s)
            step_results.append(json.loads(out_s))

        done_step = next((r for r in step_results if r.get("step") == "label_done"), None)
        self.assertIsNotNone(done_step, step_results)
        assert done_step is not None
        self.assertEqual(done_step["status"], "新记", done_step)
        done_codes = {w["code"] for w in done_step.get("worktree_warnings", [])}
        self.assertTrue(
            {"marker_retained", "dirty_worktree", "unpushed_commits"}.issubset(done_codes),
            done_step,
        )

        # Index kept because marker is still on disk -> partner can STILL run `loop claim --release --brief`!
        self.assertTrue(index_path.is_file())
        rc_rel, out_rel, err_rel = self._run_cli(
            ["claim", "--release", "--brief", fq_brief, "--json"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_rel, 0, err_rel)
        self.assertFalse(marker_path.exists())
        self.assertTrue(json.loads(index_path.read_text(encoding="utf-8")).get("released_at"))
        # After release, Guard allows ordinary commands in wt
        rc_g2, _, err_g2 = self._run_cli(["guard", "--", "gh", "pr", "merge", "1"], cwd=wt)
        self.assertEqual(rc_g2, 0, err_g2)

    def test_d4_2_and_d4_3_stop_replay_trusted_release_and_unlink_failure_nonfatal(self) -> None:
        issue_ref, b31 = self._seed_stage31_issue("TrustedReplay")
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        main_repo, _ = init_offline_repo(
            self.root / "git2", "app", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
        )
        wt = self.root / "git2" / "wt-2"
        _git(main_repo, "worktree", "add", "--detach", str(wt), baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)
        claim_data = json.loads(out_c)
        marker_path = Path(claim_data["marker_path"])
        index_path = Path(claim_data["index_path"])

        self.assertEqual(
            self._run_cli(
                ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试重放释放"],
                cwd=self.home / "roles" / "搭档",
            )[0],
            0,
        )
        rc_n, out_n, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        stop_key = json.loads(out_n)["actions"][0]["key"]

        # Step 1: First stop with untrusted snapshot -> marker retained
        forge = FakeForge(self.store_path)
        forge.data["host_unavailable"] = True
        forge.save()
        rc_s1, out_s1, _ = self._run_cli(
            ["stop", "--action", stop_key],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_s1, 0)
        self.assertTrue(json.loads(out_s1)["claim_marker_retained"])
        self.assertTrue(marker_path.is_file())

        # Step 2: Replay `stop --action` with trusted snapshot confirming exited -> removes marker & keeps index!
        forge.reload()
        forge.data["host_unavailable"] = False
        forge.set_session(fq_brief, state="exited")
        forge.save()
        rc_s2, out_s2, err_s2 = self._run_cli(
            ["stop", "--action", stop_key],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_s2, 0, err_s2)
        p2 = json.loads(out_s2)
        self.assertEqual(p2["status"], "已存在")
        self.assertTrue(p2["stopped"])
        self.assertIs(p2.get("authority_revoked"), True)
        self.assertIs(p2.get("host_verified"), True)
        self.assertIs(p2.get("claim_release_required"), False)
        self.assertIsNone(p2.get("claim_release_hint"))
        self.assertEqual(len(p2.get("released_claims", [])), 1, p2)
        self.assertTrue(p2["released_claims"][0]["marker_removed"])
        self.assertFalse(marker_path.exists())
        self.assertTrue(index_path.is_file())
        self.assertTrue(json.loads(index_path.read_text(encoding="utf-8")).get("released_at"))

        # Step 3: Even if marker unlink hits EPERM on a new issue, `cmd_stop` still returns rc=0 & stopped=True!
        issue2, b2 = self._seed_stage31_issue("UnlinkWarn")
        wt2 = self.root / "git2" / "wt-2b"
        _git(main_repo, "branch", b2["baseline_branch"], "main")
        _git(main_repo, "push", "origin", b2["baseline_branch"])
        _git(main_repo, "worktree", "add", "--detach", str(wt2), b2["baseline_branch"])
        rc_c2, out_c2, err_c2 = self._run_cli(["claim", "--brief", b2["fq_key"], "--json"], cwd=wt2)
        self.assertEqual(rc_c2, 0, err_c2)
        self.assertEqual(
            self._run_cli(
                ["close", "--issue", issue2, "--result", "放弃", "--reason", "测试删标记权限异常"],
                cwd=self.home / "roles" / "搭档",
            )[0],
            0,
        )
        rc_n2, out_n2, _ = self._run_cli(["next", "--issue", issue2, "--json"], cwd=self.home / "roles" / "调度")
        stop_key2 = json.loads(out_n2)["actions"][0]["key"]
        with mock.patch("xxn_lite_loop.commands_session.release_claim_local", side_effect=PermissionError("EPERM")):
            rc_perm, out_perm, err_perm = self._run_cli(
                ["stop", "--action", stop_key2],
                cwd=self.home / "roles" / "调度",
            )
        self.assertEqual(rc_perm, 0, err_perm)
        perm_payload = json.loads(out_perm)
        self.assertTrue(perm_payload["stopped"])
        self.assertIs(perm_payload.get("authority_revoked"), True)
        self.assertIs(perm_payload.get("host_verified"), True)
        self.assertIs(perm_payload.get("claim_release_required"), True)
        self.assertEqual(perm_payload.get("claim_release_hint"), f"loop claim --release --brief {b2['fq_key']}")
        self.assertTrue(perm_payload.get("claim_release_warnings"), perm_payload)
        self.assertIn("WARNING:", err_perm)

    def test_d4_4_ade_check5_blocks_only_unstopped_claim_at_label_done_and_warns_drift_and_cross_machine(self) -> None:
        issue_ref, b31 = self._seed_stage31_issue("AdeCheck5")
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        main_repo, _ = init_offline_repo(
            self.root / "git3", "app", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
        )
        wt = self.root / "git3" / "wt-3"
        _git(main_repo, "worktree", "add", "--detach", str(wt), baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)
        claim_data = json.loads(out_c)
        marker_path = Path(claim_data["marker_path"])
        index_path = Path(claim_data["index_path"])

        forge = FakeForge(self.store_path)
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        iss = forge.get_issue(issue_ref)
        folded = fold_issue(iss, OWNER)

        # 1) Progression (`require_all_cleaned=False`): unstopped active claim MUST PASS (no mismatch!)
        st_prog, mm_prog, w_prog = evaluate_issue_worktrees_with_warnings(
            iss, folded, loop_home=self.home, write_log=wl, require_all_cleaned=False
        )
        self.assertEqual(st_prog, "pass", mm_prog)
        self.assertEqual(mm_prog, [])

        # Patrol also MUST NOT emit reconcile mismatch for active ADE claim!
        rc_pat, out_pat, err_pat = self._run_cli(
            ["patrol", "--issue", issue_ref, "--dry-run"],
            cwd=self.home / "roles" / "巡检",
        )
        self.assertEqual(rc_pat, 0, err_pat)
        self.assertEqual(json.loads(out_pat)["findings"], [])

        # 2) Marker drift while active (manually delete marker) -> ONLY warning, NEVER mismatch!
        marker_path.unlink()
        st_dr, mm_dr, w_dr = evaluate_issue_worktrees_with_warnings(
            iss, folded, loop_home=self.home, write_log=wl, require_all_cleaned=False
        )
        self.assertEqual(st_dr, "pass", mm_dr)
        self.assertTrue(any(w["code"] == "marker_drift" for w in w_dr), w_dr)

        # 3) At `label_done` (`require_all_cleaned=True`) with unstopped active claim -> FAIL mismatch!
        st_end, mm_end = evaluate_issue_worktrees(iss, folded, loop_home=self.home, require_all_cleaned=True)
        self.assertEqual(st_end, "fail")
        self.assertTrue(
            any(m["category"] == "worktrees" and m["target"] == f"claim:{claim_data['claim_id']}" for m in mm_end),
            mm_end,
        )

        # 4) Cross-machine unverified (delete local index, record stopped on platform) -> PASS + cross_machine_unverified warning!
        index_path.unlink()
        stopped_rec = {
            "v": 1,
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "跨机收尾",
            "at": "2026-01-01T00:00:00Z",
        }
        c_st = forge.add_comment(issue_ref, render_record_comment("AdeCheck5", stopped_rec, "已停"), author=OWNER)
        wl.append(issue_ref, c_st, stopped_rec)
        iss_stopped = forge.get_issue(issue_ref)
        folded_stopped = fold_issue(iss_stopped, OWNER)

        st_xm, mm_xm, w_xm = evaluate_issue_worktrees_with_warnings(
            iss_stopped, folded_stopped, loop_home=self.home, write_log=wl, require_all_cleaned=True
        )
        self.assertEqual(st_xm, "pass", mm_xm)
        self.assertEqual(mm_xm, [])
        self.assertTrue(any(w["code"] == "cross_machine_unverified" for w in w_xm), w_xm)

    def test_d4_5_legacy_work_dir_and_takeover_pending_priority_unchanged(self) -> None:
        issue_ref, _ = self._seed_stage31_issue("LegacyAndTakeover")

        # 1) Legacy `~/.xxn-loop/work/org+app-1/3.1#1` with real `.git` STILL fails `require_all_cleaned=True`!
        legacy_wt = self.home / "work" / "org+app-1" / "3.1#1"
        legacy_wt.mkdir(parents=True, exist_ok=True)
        (legacy_wt / ".git").write_text("gitdir: /tmp/legacy-wt\n", encoding="utf-8")

        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        folded = fold_issue(iss, OWNER)
        st_leg, mm_leg = evaluate_issue_worktrees(iss, folded, loop_home=self.home, require_all_cleaned=True)
        self.assertEqual(st_leg, "fail")
        self.assertTrue(any(m["target"] == "worktree:3.1#1" for m in mm_leg), mm_leg)

        # 2) `takeover_pending` priority stays unchanged (cold empty write-log -> takeover_pending blocks stop/close!)
        cold_home = self.root / ".cold-loop"
        for role in ("搭档", "调度", "巡检", "跟进"):
            (cold_home / "roles" / role).mkdir(parents=True, exist_ok=True)
        cold_wl = JsonlWriteLogStore(cold_home / "write-log.jsonl")
        rep_cold = reconcile_issue(iss, OWNER, write_log=cold_wl, forge=forge, config=self.config, loop_home=cold_home)
        self.assertTrue(rep_cold.ok)
        self.assertTrue(rep_cold.takeover_pending)
        self.assertEqual(rep_cold.checks["write_log"], "takeover_pending")

        rc_cl_cold, _, err_cl_cold = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "冷机未接管"],
            cwd=cold_home / "roles" / "搭档",
            extra_env={"XXN_LOOP_HOME": str(cold_home)},
        )
        self.assertEqual(rc_cl_cold, 1)
        self.assertIn("--adopt-log", err_cl_cold)

    def test_d4_gitlab_subgroup_port_offline_claim_stop_reconcile_close(self) -> None:
        gl_repo = "group/subgroup/service"
        gl_cfg_path = self.root / "gl-config.json"
        gl_cfg_path.write_text(json.dumps({"owner": OWNER, "repos": [gl_repo]}, ensure_ascii=False), encoding="utf-8")

        issue_ref, b31 = self._seed_stage31_issue("GitLabSubgroupD4", repo=gl_repo, config_path=gl_cfg_path)
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        main_gl, _ = init_offline_repo(
            self.root / "git-gl",
            "gl-svc",
            remote_url=f"https://gitlab.example.invalid:8443/{gl_repo}.git",
            baseline_branch=baseline,
        )
        wt_gl = self.root / "git-gl" / "wt-gl"
        _git(main_gl, "worktree", "add", "--detach", str(wt_gl), baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt_gl, config_path=gl_cfg_path)
        self.assertEqual(rc_c, 0, err_c)
        c_data = json.loads(out_c)
        self.assertEqual(c_data["repo"], gl_repo)

        (wt_gl / "gl_dirty.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(
            self._run_cli(
                ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "GitLab 离线收尾"],
                cwd=self.home / "roles" / "搭档",
                config_path=gl_cfg_path,
            )[0],
            0,
        )
        rc_n, out_n, _ = self._run_cli(
            ["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度", config_path=gl_cfg_path
        )
        stop_act = json.loads(out_n)["actions"][0]
        rc_st, out_st, err_st = self._run_cli(
            ["stop", "--action", stop_act["key"]], cwd=self.home / "roles" / "调度", config_path=gl_cfg_path
        )
        self.assertEqual(rc_st, 0, err_st)
        self.assertFalse(Path(c_data["marker_path"]).exists())

        # Drain close_issue + label_done
        done_out: dict[str, Any] | None = None
        for _ in range(4):
            rc_n2, out_n2, _ = self._run_cli(
                ["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度", config_path=gl_cfg_path
            )
            acts = json.loads(out_n2)["actions"]
            if not acts:
                break
            rc_s, out_s, err_s = self._run_cli(
                ["close", "--action", acts[0]["key"]], cwd=self.home / "roles" / "调度", config_path=gl_cfg_path
            )
            self.assertEqual(rc_s, 0, err_s)
            parsed = json.loads(out_s)
            if parsed.get("step") == "label_done":
                done_out = parsed
        self.assertIsNotNone(done_out)
        assert done_out is not None
        self.assertTrue(
            any(w["code"] == "dirty_worktree" and w["repo"] == gl_repo for w in done_out.get("worktree_warnings", [])),
            done_out,
        )
        self.assertEqual(find_claim_indices_for_issue(issue_ref, loop_home=self.home), [])

    def test_d4_corrupt_retained_marker_preserves_index_after_label_done_for_release(self) -> None:
        """Verifier finding #1: If a retained marker becomes corrupt before `label_done`, index must stay so `--release --brief` can clean it."""
        issue_ref, b31 = self._seed_stage31_issue("CorruptRetainedMarker")
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        main_repo, _ = init_offline_repo(
            self.root / "git-corrupt", "app", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
        )
        wt = self.root / "git-corrupt" / "wt-corrupt"
        _git(main_repo, "worktree", "add", "--detach", str(wt), baseline)

        rc_c, out_c, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)
        c_data = json.loads(out_c)
        marker_path = Path(c_data["marker_path"])
        index_path = Path(c_data["index_path"])

        self.assertEqual(
            self._run_cli(
                ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试损坏标记保留索引"],
                cwd=self.home / "roles" / "搭档",
            )[0],
            0,
        )
        forge = FakeForge(self.store_path)
        forge.data["host_unavailable"] = True
        forge.save()

        rc_n, out_n, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        stop_key = json.loads(out_n)["actions"][0]["key"]
        rc_st, _, err_st = self._run_cli(["stop", "--action", stop_key], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_st, 0, err_st)
        self.assertTrue(marker_path.is_file())

        # Corrupt the retained marker JSON before `label_done`
        marker_path.write_text("{corrupt-json", encoding="utf-8")

        done_out: dict[str, Any] | None = None
        for _ in range(4):
            rc_n2, out_n2, _ = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
            acts = json.loads(out_n2)["actions"]
            if not acts:
                break
            rc_s, out_s, err_s = self._run_cli(
                ["close", "--action", acts[0]["key"]], cwd=self.home / "roles" / "调度"
            )
            self.assertEqual(rc_s, 0, err_s)
            parsed = json.loads(out_s)
            if parsed.get("step") == "label_done":
                done_out = parsed
        self.assertIsNotNone(done_out)
        assert done_out is not None
        self.assertTrue(any(w["code"] == "marker_drift" for w in done_out.get("worktree_warnings", [])), done_out)

        # Index MUST still exist because corrupt marker is still on disk blocking Guard!
        self.assertTrue(index_path.is_file(), "index must be preserved when corrupt marker remains on disk")
        rc_g_blocked, _, _ = self._run_cli(["guard", "--", "gh", "pr", "merge", "1"], cwd=wt)
        self.assertEqual(rc_g_blocked, 2)

        # Partner can now run `loop claim --release --brief` to clean up the corrupt marker and restore Guard!
        rc_rel, _, err_rel = self._run_cli(
            ["claim", "--release", "--brief", fq_brief, "--json"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_rel, 0, err_rel)
        self.assertFalse(marker_path.exists())
        rc_g_ok, _, err_g_ok = self._run_cli(["guard", "--", "gh", "pr", "merge", "1"], cwd=wt)
        self.assertEqual(rc_g_ok, 0, err_g_ok)

    def test_d4_unpushed_commits_detected_without_remote_tracking_refs_on_detached_head(self) -> None:
        """Verifier finding #2: Detached HEAD worktree fetched without `refs/remotes/origin/*` MUST still warn unpushed commits."""
        issue_ref, b31 = self._seed_stage31_issue("NoRemoteTrackingRefs")
        fq_brief = b31["fq_key"]
        baseline = b31["baseline_branch"]

        # Create bare remote with baseline branch
        _, bare = init_offline_repo(
            self.root / "git-seed", "seed", remote_url=f"https://github.com/{REPO}.git", baseline_branch=baseline
        )
        # Create a fresh local repo with ZERO `refs/remotes/origin/*` by fetching directly into local branch
        local_repo = self.root / "git-notrack" / "app-main"
        local_repo.mkdir(parents=True, exist_ok=True)
        _git(local_repo, "init", "-b", "main")
        remote_url = f"https://github.com/{REPO}.git"
        _git(local_repo, "remote", "add", "origin", remote_url)
        _git(local_repo, "config", f"url.{bare.as_uri()}.insteadOf", remote_url)
        _git(local_repo, "fetch", "origin", f"{baseline}:{baseline}")
        # Explicitly delete remote-tracking ref to reproduce zero `refs/remotes/origin/*`
        for line in _git(local_repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").stdout.splitlines():
            if line.strip():
                _git(local_repo, "update-ref", "-d", line.strip())
        # Confirm ZERO refs/remotes/origin/* exist!
        self.assertEqual(_git(local_repo, "for-each-ref", "refs/remotes/origin").stdout.strip(), "")

        wt = self.root / "git-notrack" / "wt-detached"
        _git(local_repo, "worktree", "add", "--detach", str(wt), baseline)
        (wt / "new_work.py").write_text("X = 42\n", encoding="utf-8")
        _git(wt, "add", "new_work.py")
        _git(wt, "commit", "-m", "local unpushed commit without tracking refs")

        rc_c, _, err_c = self._run_cli(["claim", "--brief", fq_brief, "--json"], cwd=wt)
        self.assertEqual(rc_c, 0, err_c)

        rc_cl, out_cl, err_cl = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "放弃", "--reason", "测试无远端跟踪引用未推提醒"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_cl, 0, err_cl)
        cl_payload = json.loads(out_cl)
        self.assertTrue(
            any(w["code"] == "unpushed_commits" for w in cl_payload.get("worktree_warnings", [])),
            cl_payload,
        )

        # Even if FETCH_HEAD and local baseline branch are both absent -> emit `unpushed_unverified` (never silent!)
        _git(local_repo, "branch", "-D", baseline)
        for fh in (local_repo / ".git" / "FETCH_HEAD", Path(_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()) / "FETCH_HEAD"):
            if fh.exists():
                fh.unlink()
        rc_rec, out_rec, err_rec = self._run_cli(
            ["reconcile", "--issue", issue_ref],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_rec, 0, err_rec)
        rec_rep = json.loads(out_rec)["issues"][0]
        self.assertTrue(
            any(w["code"] == "unpushed_unverified" for w in rec_rep.get("warnings", [])),
            rec_rep,
        )


if __name__ == "__main__":
    unittest.main()
