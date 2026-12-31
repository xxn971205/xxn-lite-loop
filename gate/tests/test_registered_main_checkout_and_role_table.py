"""Unit tests for PR-1.1c: `registered_main_checkout` (D2.2), static command+args -> role table (D2.3),
`user_authorized=False` guards (`retro apply`, `confirm`, `XXN_LOOP_DRILL_SCOPE`), residual-risk docs (D2.5),
and GitLab multi-subgroup/port offline regressions (Ruling #7623626194)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.tests.claim_git_helpers import init_main_checkout  # noqa: E402
from xxn_lite_loop import loop  # noqa: E402
from xxn_lite_loop.engine.fold import fold_issue  # noqa: E402
from xxn_lite_loop.retro_apply import apply_retro_plan, build_approval_template, compute_plan_sha256  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.session_context import (  # noqa: E402
    classify_path_context,
    detect_registered_main_checkout,
    resolve_session_context,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_main_checkout(path: Path, *, origin_url: str | None = None) -> Path:
    return init_main_checkout(path, "repo", origin_url)


def _add_worktree(main_repo: Path, wt_dir: Path, branch: str) -> Path:
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(main_repo, "worktree", "add", "-b", branch, str(wt_dir), "HEAD")
    return wt_dir


class TestRegisteredMainCheckoutAndRoleTable(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.repo_a = "team/api"
        self.repo_b = "team/web"
        self.config = {"owner": OWNER, "repos": [self.repo_a, self.repo_b]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(str(self.store_path))
        self.forge.save()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        config_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        cfg = config_path or self.config_path
        full_argv = ["--forge", "fake", "--store", str(self.store_path), "--config", str(cfg), *argv]
        env = {
            **os.environ,
            "XXN_LOOP_HOME": str(self.home),
            "LOOP_STORE": str(self.store_path),
            "LOOP_CONFIG": str(cfg),
        }
        env.pop("XXN_LOOP_SESSION_ROOT", None)
        env.pop("XXN_LOOP_DRILL_SCOPE", None)
        if extra_env:
            env.update(extra_env)
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(str(cwd))
            with mock.patch.dict(os.environ, env, clear=True):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = loop.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_d22_explicit_repos_source_local_path_and_unclaimed_outside_refusal(self) -> None:
        """D2.2: Require `_repos_source == 'explicit'` + matching `repos` or `local_path`; keep `unclaimed_outside` refused."""
        main_a = _init_main_checkout(self.root / "api-main", origin_url="https://github.com/team/api.git")
        main_a_sub = main_a / "src" / "pkg"
        main_a_sub.mkdir(parents=True)
        local_only = _init_main_checkout(self.root / "web-local-only")  # no origin remote, matched via local_path
        unreg_ext = _init_main_checkout(self.root / "external-other", origin_url="https://github.com/other/ext.git")
        non_git = self.root / "plain-dir"
        non_git.mkdir()
        wt_a = _add_worktree(main_a, self.root / "api-wt", "feat/wt")

        explicit_cfg = {
            "owner": OWNER,
            "repos": [self.repo_a, self.repo_b],
            "_repos_source": "explicit",
            "repos_config": {
                self.repo_b: {"local_path": str(local_only)},
            },
        }
        inferred_cfg = {
            "owner": OWNER,
            "repos": [self.repo_a],
            "_repos_source": "inferred_cwd",
        }
        no_source_cfg = {"owner": OWNER, "repos": [self.repo_a]}

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            # 1) Explicit `repos` via origin (root & nested subdir) -> registered_main_checkout, user_authorized=False
            ctx_root = classify_path_context(str(main_a), config=explicit_cfg)
            self.assertEqual(ctx_root.kind, "registered_main_checkout")
            self.assertEqual(ctx_root.part_repo, self.repo_a)
            self.assertFalse(ctx_root.user_authorized)

            ctx_sub = classify_path_context(str(main_a_sub), config=explicit_cfg)
            self.assertEqual(ctx_sub.kind, "registered_main_checkout")
            self.assertEqual(ctx_sub.part_repo, self.repo_a)
            self.assertFalse(ctx_sub.user_authorized)

            # 2) Explicit `local_path` without origin remote -> registered_main_checkout
            ctx_lp = classify_path_context(str(local_only), config=explicit_cfg)
            self.assertEqual(ctx_lp.kind, "registered_main_checkout")
            self.assertEqual(ctx_lp.part_repo, self.repo_b)
            self.assertFalse(ctx_lp.user_authorized)

            # 3) Origin-inferred or missing `_repos_source` MUST NEVER be registered!
            self.assertIsNone(detect_registered_main_checkout(main_a, inferred_cfg))
            self.assertEqual(classify_path_context(str(main_a), config=inferred_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(main_a), config=no_source_cfg).kind, "unclaimed_outside")

            # 4) Unregistered external repo & non-Git dir -> unclaimed_outside
            self.assertEqual(classify_path_context(str(unreg_ext), config=explicit_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(non_git), config=explicit_cfg).kind, "unclaimed_outside")

            # 5) Linked worktree of registered repo -> STILL unclaimed_linked_worktree (never main checkout!)
            self.assertEqual(classify_path_context(str(wt_a), config=explicit_cfg).kind, "unclaimed_linked_worktree")

            # 6) XXN_LOOP_SESSION_ROOT pointing to worktree or unclaimed_outside cannot escalate into registered_main_checkout
            env_wt_sr = {**os.environ, "XXN_LOOP_HOME": str(self.home), "XXN_LOOP_SESSION_ROOT": str(wt_a)}
            self.assertEqual(
                resolve_session_context(cwd=str(main_a), env=env_wt_sr, config=explicit_cfg).kind,
                "unclaimed_linked_worktree",
            )
            env_out_sr = {**os.environ, "XXN_LOOP_HOME": str(self.home), "XXN_LOOP_SESSION_ROOT": str(non_git)}
            with self.assertRaises(ValueError):
                resolve_session_context(cwd=str(main_a), env=env_out_sr, config=explicit_cfg)

        # CLI refusal in unregistered external repo & non-Git dir
        intake_md = self.root / "intake-ext.md"
        intake_md.write_text(f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n---\n正文\n", encoding="utf-8")
        for bad_dir in (unreg_ext, non_git, wt_a):
            rc, _, err = self._run_cli(
                ["new", "--repo", self.repo_a, "--title", "Should Fail", "--file", str(intake_md)],
                cwd=bad_dir,
            )
            self.assertEqual(rc, 1, f"expected refusal in {bad_dir}, got rc=0")
            self.assertTrue(err.strip())

    def test_d23_registered_main_checkout_static_role_table_end_to_end(self) -> None:
        """D2.3: Management commands infer exact role (搭档/调度/巡检) from static table; unlisted combos rejected."""
        main_a = _init_main_checkout(self.root / "api-e2e", origin_url="https://github.com/team/api.git")
        intake_md = self.root / "intake-e2e.md"
        intake_md.write_text(f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n---\n## 需求\n主检出端到端\n", encoding="utf-8")

        # 搭档: loop new
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Main Checkout E2E", "--file", str(intake_md)],
            cwd=main_a,
        )
        self.assertEqual(rc_new, 0, f"loop new failed in registered_main_checkout: {err_new}")
        issue_ref = json.loads(out_new)["issue"]

        # 搭档: loop record plan & loop record run
        plan_md = self.root / "plan.md"
        plan_md.write_text(
            "---\nversion: 1\ntier: 定型\ngates: {}\nstages:\n"
            "  - id: '1'\n    name: 理解\n    task: 理解需求\n    repo: team/api\n    done_when:\n      - 理解完成\n"
            "  - id: '2'\n    name: 规划\n    task: 规划方案\n    repo: team/api\n    done_when:\n      - 方案完成\n"
            "  - id: '3.1'\n    name: 实现\n    task: 实现功能\n    repo: team/api\n    done_when:\n      - 单测通过\n"
            "  - id: '4'\n    name: 验证\n    task: 环境验证\n    repo: team/api\n    done_when:\n      - 验证通过\n"
            "  - id: '5'\n    name: 上线\n    task: 上线准备\n    repo: team/api\n    done_when:\n      - 准备完成\n---\n计划 v1\n",
            encoding="utf-8",
        )
        rc_pl, _, err_pl = self._run_cli(["record", "plan", "--issue", issue_ref, "--file", str(plan_md)], cwd=main_a)
        self.assertEqual(rc_pl, 0, f"record plan failed: {err_pl}")

        # 调度: loop brief
        rc_br, out_br, err_br = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "2", "--attempt", "1"],
            cwd=main_a,
        )
        self.assertEqual(rc_br, 0, f"loop brief failed: {err_br}")
        fq_brief = json.loads(out_br)["fq_key"]

        # 调度: loop record bell
        bell_md = self.root / "bell.md"
        bell_md.write_text("---\nto: 搭档\nfor: demo-bell\n---\n提醒\n", encoding="utf-8")
        rc_bl, _, err_bl = self._run_cli(["record", "bell", "--issue", issue_ref, "--file", str(bell_md)], cwd=main_a)
        self.assertEqual(rc_bl, 0, f"record bell failed: {err_bl}")

        # 巡检: loop patrol --dry-run & loop record patrol
        rc_pt, _, err_pt = self._run_cli(["patrol", "--issue", issue_ref, "--dry-run"], cwd=main_a)
        self.assertEqual(rc_pt, 0, f"loop patrol --dry-run failed: {err_pt}")
        patrol_md = self.root / "patrol.md"
        patrol_md.write_text(
            "---\nfinding: 失联\ntarget: brief:2#1\nstage: '2'\nattempt: 1\nevidence:\n  host_state: exited\n---\n失联\n",
            encoding="utf-8",
        )
        rc_rp, _, err_rp = self._run_cli(["record", "patrol", "--issue", issue_ref, "--file", str(patrol_md)], cwd=main_a)
        self.assertEqual(rc_rp, 0, f"record patrol failed: {err_rp}")

        # 搭档: plain `loop sync` AND `loop sync --adopt-log`
        rc_sy, _, err_sy = self._run_cli(["sync", "--issue", issue_ref], cwd=main_a)
        self.assertEqual(rc_sy, 0, f"plain sync failed: {err_sy}")
        rc_ad, _, err_ad = self._run_cli(["sync", "--adopt-log", "--issue", issue_ref], cwd=main_a)
        self.assertEqual(rc_ad, 0, f"sync --adopt-log failed: {err_ad}")

        # 调度: `loop sync --cleanup-obsolete-prs`
        rc_cln, _, err_cln = self._run_cli(["sync", "--cleanup-obsolete-prs", "--issue", issue_ref], cwd=main_a)
        self.assertEqual(rc_cln, 0, f"sync --cleanup-obsolete-prs failed: {err_cln}")

        # 搭档: `loop close --result 暂停`
        rc_cls, _, err_cls = self._run_cli(
            ["close", "--issue", issue_ref, "--result", "暂停", "--reason", "测试收尾"],
            cwd=main_a,
        )
        self.assertEqual(rc_cls, 0, f"close --result failed: {err_cls}")

        # Verify exact recorded `by` roles on folded ledger
        self.forge.reload()
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        folded = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded.corrupted, [])
        self.assertEqual(folded.by_key["intake"]["by"], "搭档")
        self.assertEqual(folded.by_key["plan:v1"]["by"], "搭档")
        self.assertEqual(folded.by_key["brief:2#1"]["by"], "调度")
        self.assertEqual(folded.by_key["bell:demo-bell"]["by"], "调度")
        self.assertEqual(folded.patrols[-1]["by"], "巡检")
        self.assertEqual(folded.close["by"], "搭档")

        # Table-outside / conflicting / unit-only commands MUST be rejected in registered_main_checkout!
        bad_invocations = [
            ["close", "--issue", issue_ref],
            ["close", "--issue", issue_ref, "--action", "close:x", "--result", "暂停", "--reason", "r"],
            ["sync", "--cleanup-obsolete-prs", "--adopt-log", "--issue", issue_ref],
            ["record", "plan", "--action", "act:x", "--issue", issue_ref, "--file", str(plan_md)],
            ["record", "receipt", "--issue", issue_ref, "--body", "illegal"],
            ["receipt", "--brief", fq_brief, "--file", str(bell_md)],
        ]
        for bad_argv in bad_invocations:
            rc_bad, _, _ = self._run_cli(bad_argv, cwd=main_a)
            self.assertEqual(rc_bad, 1, f"expected rc=1 for unlisted/conflicting argv={bad_argv!r}")

    def test_d22_user_authorized_false_confirm_light_claim_and_drill_scope(self) -> None:
        """D2.2: Under registered_main_checkout, `confirm` is blocked during undelivered non-follow light claim
        in same issue & dir, allowed for follow light claim / after delivery, and XXN_LOOP_DRILL_SCOPE never
        produces `by='模拟用户'` outside exact `roles/搭档`."""
        main_a = _init_main_checkout(self.root / "api-confirm", origin_url="https://github.com/team/api.git")
        intake_md = self.root / "intake-c.md"
        intake_md.write_text(f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n---\n正文\n", encoding="utf-8")
        rc_n, out_n, err_n = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Confirm Guard", "--file", str(intake_md)],
            cwd=main_a,
        )
        self.assertEqual(rc_n, 0, err_n)
        issue_ref = json.loads(out_n)["issue"]

        # Seed ask:入口:2:p1:r1 + brief:2#1 + brief:跟进#1
        rc_b2, out_b2, err_b2 = self._run_cli(["brief", "--issue", issue_ref, "--stage", "2", "--attempt", "1"], cwd=main_a)
        self.assertEqual(rc_b2, 0, err_b2)
        fq_b2 = json.loads(out_b2)["fq_key"]

        start = self.home / "start.json"
        start.write_text(json.dumps({"action": "开始", "group": "chat", "body": "开始跟进"}), encoding="utf-8")
        rc, _, err = self._run_cli(["record", "follow", "--issue", issue_ref, "--file", str(start)],
                                   cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)
        rc_bf, out_bf, err_bf = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "跟进", "--attempt", "1", "--session", "跟进"],
            cwd=main_a,
        )
        self.assertEqual(rc_bf, 0, err_bf)
        fq_bf = json.loads(out_bf)["fq_key"]

        ask_md = self.root / "ask1.md"
        ask_md.write_text("---\nkey: ask:入口:2:p1:r1\ntopic: 需求设计\nstage: '2'\n---\n请确认\n", encoding="utf-8")
        rc_ask, _, err_ask = self._run_cli(["record", "ask", "--issue", issue_ref, "--file", str(ask_md)], cwd=main_a)
        self.assertEqual(rc_ask, 0, err_ask)

        # Claim `brief:2#1` in `mode="light"` from `main_a`
        rc_cl2, out_cl2, err_cl2 = self._run_cli(["claim", "--brief", fq_b2, "--json"], cwd=main_a)
        self.assertEqual(rc_cl2, 0, err_cl2)
        fq_cl2 = json.loads(out_cl2)["fq_claim_id"]

        # `confirm` in same issue & same dir while non-follow light claim `2#1` is undelivered MUST be blocked!
        conf_md = self.root / "conf1.md"
        conf_md.write_text("---\ndecision: 同意\nrefs:\n  - ask:入口:2:p1:r1\n---\n同意\n", encoding="utf-8")
        rc_blk, _, err_blk = self._run_cli(["record", "confirm", "--issue", issue_ref, "--file", str(conf_md)], cwd=main_a)
        self.assertEqual(rc_blk, 1)
        self.assertIn("未交回的非跟进轻缓存认领", err_blk)

        # Deliver receipt for `brief:2#1` via its light claim -> now non-follow light claim is delivered
        rec_md = self.root / "rc2.md"
        rec_md.write_text("---\nstatus: 卡住\nreason: 卡住\n---\n卡点\n", encoding="utf-8")
        rc_r2, _, err_r2 = self._run_cli(["receipt", "--brief", fq_b2, "--claim", fq_cl2, "--file", str(rec_md)], cwd=main_a)
        self.assertEqual(rc_r2, 0, err_r2)

        # Claim `brief:跟进#1` (follow light claim) in `main_a` -> follow light claim MUST NOT block `confirm`!
        rc_clf, _, err_clf = self._run_cli(["claim", "--brief", fq_bf, "--json"], cwd=main_a)
        self.assertEqual(rc_clf, 0, err_clf)

        # Also set `XXN_LOOP_DRILL_SCOPE` pointing at `self.home|team/api`:
        # under `registered_main_checkout`, `confirm` MUST succeed AND record `by="用户"`, NEVER `"模拟用户"`!
        drill_env = {"XXN_LOOP_DRILL_SCOPE": f"{self.home.resolve()}|{self.repo_a}"}
        rc_ok, _, err_ok = self._run_cli(
            ["record", "confirm", "--issue", issue_ref, "--file", str(conf_md)],
            cwd=main_a,
            extra_env=drill_env,
        )
        self.assertEqual(rc_ok, 0, f"confirm after delivery + with follow light claim failed: {err_ok}")

        self.forge.reload()
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        folded = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded.confirms[-1]["by"], "用户", "registered_main_checkout must NEVER record by='模拟用户'")

        # Contrast: exact `<loop_home>/roles/搭档` with same `XXN_LOOP_DRILL_SCOPE` records `by="模拟用户"`
        ask2_md = self.root / "ask2.md"
        ask2_md.write_text("---\nkey: ask:入口:3.1:p1:r1\ntopic: 确认开工\nstage: '3.1'\n---\n开工？\n", encoding="utf-8")
        self.assertEqual(self._run_cli(["record", "ask", "--issue", issue_ref, "--file", str(ask2_md)], cwd=main_a)[0], 0)
        conf2_md = self.root / "conf2.md"
        conf2_md.write_text("---\ndecision: 同意\nrefs:\n  - ask:入口:3.1:p1:r1\n---\n模拟同意\n", encoding="utf-8")
        rc_sim, _, err_sim = self._run_cli(
            ["record", "confirm", "--issue", issue_ref, "--file", str(conf2_md)],
            cwd=self.home / "roles" / "搭档",
            extra_env=drill_env,
        )
        self.assertEqual(rc_sim, 0, err_sim)
        self.forge.reload()
        folded2 = fold_issue(self.forge.get_issue(issue_ref), OWNER, write_log_entries=wl.load_all_entries())
        self.assertEqual(folded2.confirms[-1]["by"], "模拟用户")

    def test_d22_retro_apply_requires_plan_sha256_and_forbids_active_retro_claim(self) -> None:
        """D2.2: Under registered_main_checkout, `retro apply` requires valid `plan_sha256` approval AND
        is forbidden while any source issue has an active `复盘` (`stage=6`) claim."""
        main_a = _init_main_checkout(self.root / "api-retro", origin_url="https://github.com/team/api.git")
        intake_md = self.root / "intake-retro.md"
        intake_md.write_text(f"---\nsource: 用户\nrepos:\n  - {self.repo_a}\n---\n复盘测试\n", encoding="utf-8")
        rc_n, out_n, err_n = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Retro Guard", "--file", str(intake_md)],
            cwd=main_a,
        )
        self.assertEqual(rc_n, 0, err_n)
        issue_ref = json.loads(out_n)["issue"]

        # Create brief:6#1 and active `复盘` light claim on `issue_ref`
        rc_b6, out_b6, err_b6 = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "6", "--attempt", "1", "--session", "复盘"],
            cwd=main_a,
        )
        self.assertEqual(rc_b6, 0, err_b6)
        fq_b6 = json.loads(out_b6)["fq_key"]
        rc_c6, out_c6, err_c6 = self._run_cli(["claim", "--brief", fq_b6, "--json"], cwd=main_a)
        self.assertEqual(rc_c6, 0, err_c6)
        fq_c6 = json.loads(out_c6)["fq_claim_id"]

        plan = {
            "v": 1,
            "plan_id": "retro-plan-1",
            "source_issues": [issue_ref],
            "items": [
                {
                    "id": "R-1",
                    "metric_evidence": "reopen=1",
                    "root_cause_category": "本次需求偶发因素",
                    "fix_layer": "工程结构/校验/CI",
                    "destination": "无需改动",
                    "delivery_mode": "none",
                    "target": {},
                    "proposal": "记录偶发经验，无需改动",
                }
            ],
        }
        sha = compute_plan_sha256(plan)
        approval = build_approval_template(plan, sha)
        approval["items"][0]["approved"] = True

        self.forge.reload()
        wl = JsonlWriteLogStore(self.home / "write-log.jsonl")
        cfg_explicit = {**self.config, "_repos_source": "explicit"}
        env = {**os.environ, "XXN_LOOP_HOME": str(self.home)}
        env.pop("XXN_LOOP_SESSION_ROOT", None)

        # 1) Active `复盘` claim on `source_issues` -> MUST reject `retro apply` even with valid `plan_sha256`!
        with self.assertRaises(ValidationError) as ctx_active:
            apply_retro_plan(
                plan,
                approval,
                forge=self.forge,
                config=cfg_explicit,
                write_log=wl,
                cwd=str(main_a),
                env=env,
                dry_run=False,
            )
        self.assertIn("活跃的复盘", str(ctx_active.exception))

        # 2) Deliver `brief:6#1` receipt -> active `复盘` claim ends
        rc6_md = self.root / "rc6.md"
        rc6_md.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: 复盘完成\n---\n复盘结束\n",
            encoding="utf-8",
        )
        rc6_code, _, rc6_err = self._run_cli(["receipt", "--brief", fq_b6, "--claim", fq_c6, "--file", str(rc6_md)], cwd=main_a)
        self.assertEqual(rc6_code, 0, f"stage 6 receipt failed: {rc6_err}")
        self.forge.reload()

        # 3) Missing or tampered `plan_sha256` approval MUST still reject under registered_main_checkout
        with self.assertRaises(ValidationError):
            apply_retro_plan(
                plan, None, forge=self.forge, config=cfg_explicit, write_log=wl, cwd=str(main_a), env=env, dry_run=False
            )
        bad_approval = {**approval, "plan_sha256": "0" * 64}
        with self.assertRaises(ValidationError) as ctx_sha:
            apply_retro_plan(
                plan, bad_approval, forge=self.forge, config=cfg_explicit, write_log=wl, cwd=str(main_a), env=env, dry_run=False
            )
        self.assertIn("plan_sha256", str(ctx_sha.exception))

        # 4) External `XXN_LOOP_SESSION_ROOT` MUST be rejected even when cwd is `registered_main_checkout` or `roles/搭档`
        #    and even for a personal-item approval with valid `plan_sha256` and no active `复盘` claim!
        personal_plan = {
            **plan,
            "plan_id": "retro-20261212-personal",
            "items": [
                {
                    "id": "R-P1",
                    "destination": "个人",
                    "delivery_mode": "file",
                    "target": {"file": "hints.md"},
                    "proposal": "记录个人提示",
                    "metric_evidence": ["人工等待 1 次"],
                    "root_cause_category": "流程摩擦",
                    "fix_layer": "个人",
                    "content": "# 个人提示\n- 保持简洁\n",
                }
            ],
        }
        p_sha = compute_plan_sha256(personal_plan)
        p_approval = {
            "v": 1,
            "plan_id": personal_plan["plan_id"],
            "plan_sha256": p_sha,
            "items": [{"id": "R-P1", "approved": True}],
        }
        ext_outside = self.root / "ext-unregistered"
        ext_outside.mkdir(exist_ok=True)
        partner_dir = self.home / "roles" / "搭档"
        env_ext_sr = {**env, "XXN_LOOP_SESSION_ROOT": str(ext_outside)}
        for bad_cwd in (main_a, partner_dir):
            with self.assertRaises(ValidationError):
                apply_retro_plan(
                    personal_plan,
                    p_approval,
                    forge=self.forge,
                    config=cfg_explicit,
                    write_log=wl,
                    cwd=str(bad_cwd),
                    env=env_ext_sr,
                    dry_run=False,
                )
        self.assertFalse((self.home / "hints.md").exists())

        # 5) Valid `plan_sha256` approval after `复盘` claim delivered -> SUCCEEDS!
        res = apply_retro_plan(
            plan, approval, forge=self.forge, config=cfg_explicit, write_log=wl, cwd=str(main_a), env=env, dry_run=False
        )
        self.assertEqual(res["plan_sha256"], sha)
        self.assertEqual(len(res["results"]), 1)

    def test_follow_cursor_save_boundary_for_external_session_and_unregistered_repo(self) -> None:
        """PR-1.1c regression: `loop follow cursor --save-poll-cursor` blocks external session root & unregistered repos."""
        main_a = _init_main_checkout(self.root / "follow-main-a", origin_url="https://github.com/team/api.git")
        unreg_repo = _init_main_checkout(self.root / "follow-unreg", origin_url="https://github.com/other/unreg.git")
        ext_outside = self.root / "follow-ext-outside"
        ext_outside.mkdir(exist_ok=True)
        partner_dir = self.home / "roles" / "搭档"

        intake_md = self.root / "follow-intake.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - team/api\n---\n跟进测试\n", encoding="utf-8")
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", self.repo_a, "--title", "Follow Cursor Boundary", "--file", str(intake_md)],
            cwd=main_a,
        )
        self.assertEqual(rc_new, 0, err_new)
        ref = json.loads(out_new)["issue"]
        poll_cache = self.home / "state" / "follow-poll-cache.json"

        cmd = [
            "follow",
            "cursor",
            "--issue",
            ref,
            "--group",
            "G",
            "--expected-cursor",
            "",
            "--save-poll-cursor",
            "test-msg-1",
            "--json",
        ]

        # 1) External XXN_LOOP_SESSION_ROOT + cwd in registered_main_checkout or roles/搭档 -> REJECTED (0 writes)
        for bad_cwd in (main_a, partner_dir):
            rc_sr, _, err_sr = self._run_cli(cmd, cwd=bad_cwd, extra_env={"XXN_LOOP_SESSION_ROOT": str(ext_outside)})
            self.assertEqual(rc_sr, 1, f"external session root cd into {bad_cwd} must be blocked: {err_sr}")
        self.assertFalse(poll_cache.exists())

        # 2) Directly in unregistered external repo (explicit config) -> REJECTED (0 writes)
        rc_unreg, _, err_unreg = self._run_cli(cmd, cwd=unreg_repo)
        self.assertEqual(rc_unreg, 1, f"unregistered external repo must be blocked: {err_unreg}")
        self.assertFalse(poll_cache.exists())

        # 3) Directly in registered_main_checkout (no external session root) -> SUCCEEDS
        rc_ok, out_ok, err_ok = self._run_cli(cmd, cwd=main_a)
        self.assertEqual(rc_ok, 0, f"registered_main_checkout follow cursor save must succeed: {err_ok}")
        self.assertIn("test-msg-1", out_ok)
        self.assertTrue(poll_cache.exists())

    def test_retro_redact_out_without_issue_blocks_external_session_root_into_main_checkout(self) -> None:
        """PR-1.1c FF2 regression: `loop retro redact --out` WITHOUT `--issue` still loads explicit config and blocks external session root."""
        main_a = _init_main_checkout(self.root / "redact-main-a", origin_url="https://github.com/team/api.git")
        ext_outside = self.root / "redact-ext-outside"
        ext_outside.mkdir(exist_ok=True)
        partner_dir = self.home / "roles" / "搭档"
        handoff_dir = self.home / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        draft_md = self.root / "draft.md"
        draft_md.write_text("# 复盘草案\n这是一份普通脱敏草案。\n", encoding="utf-8")
        out_md = handoff_dir / "out.md"

        cmd_no_issue = ["retro", "redact", "--file", str(draft_md), "--out", str(out_md), "--json"]

        # 1) External XXN_LOOP_SESSION_ROOT + cwd in registered_main_checkout or roles/搭档 -> REJECTED (0 writes)
        for bad_cwd in (main_a, partner_dir):
            rc_sr, _, err_sr = self._run_cli(
                cmd_no_issue, cwd=bad_cwd, extra_env={"XXN_LOOP_SESSION_ROOT": str(ext_outside)}
            )
            self.assertEqual(rc_sr, 1, f"external session root cd into {bad_cwd} must be blocked: {err_sr}")
        self.assertFalse(out_md.exists())

        # 2) Directly in registered_main_checkout (no external session root) -> SUCCEEDS
        rc_ok, _, err_ok = self._run_cli(cmd_no_issue, cwd=main_a)
        self.assertEqual(rc_ok, 0, f"registered_main_checkout retro redact --out must succeed: {err_ok}")
        self.assertTrue(out_md.exists())

    def test_retro_redact_out_loop_home_default_config_blocks_external_session_root(self) -> None:
        """PR-1.1c FF3 regression (Ruling #7635905324): `$XXN_LOOP_HOME/.loop-config.json` without `--config`/`LOOP_CONFIG`."""
        import argparse
        from xxn_lite_loop.commands_retro import _load_optional_explicit_config

        main_a = _init_main_checkout(self.root / "redact-home-cfg-main", origin_url="https://github.com/team/api.git")
        ext_outside = self.root / "redact-home-cfg-ext"
        ext_outside.mkdir(exist_ok=True)
        handoff_dir = self.home / "handoff"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        (self.home / ".loop-config.json").write_text(
            json.dumps({"owner": OWNER, "repos": [self.repo_a]}, ensure_ascii=False),
            encoding="utf-8",
        )
        draft_md = self.root / "draft-home-cfg.md"
        draft_md.write_text("# 复盘草案\n仅依赖 Loop 根目录默认配置。\n", encoding="utf-8")
        out_md = handoff_dir / "home-cfg-out.md"

        base_env = {
            **os.environ,
            "XXN_LOOP_HOME": str(self.home),
            "LOOP_STORE": str(self.store_path),
        }
        base_env.pop("LOOP_CONFIG", None)
        base_env.pop("XXN_LOOP_SESSION_ROOT", None)
        base_env.pop("XXN_LOOP_DRILL_SCOPE", None)

        # Positive control: `_load_optional_explicit_config` reads `$XXN_LOOP_HOME/.loop-config.json` with `_repos_source == 'explicit'`
        with mock.patch.dict(os.environ, base_env, clear=True):
            loaded_cfg = _load_optional_explicit_config(argparse.Namespace(_config_explicit=False))
        self.assertIsInstance(loaded_cfg, dict)
        assert loaded_cfg is not None
        self.assertEqual(loaded_cfg.get("repos"), [self.repo_a])
        self.assertEqual(loaded_cfg.get("_repos_source"), "explicit")

        # Negative CLI case: no `--config`, no `LOOP_CONFIG`, no `--issue`; external session root cd into registered main checkout -> rc=1, 0 writes
        argv = [
            "--forge",
            "fake",
            "--store",
            str(self.store_path),
            "retro",
            "redact",
            "--file",
            str(draft_md),
            "--out",
            str(out_md),
            "--json",
        ]
        prev_cwd = os.getcwd()
        try:
            os.chdir(str(main_a))
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {**base_env, "XXN_LOOP_SESSION_ROOT": str(ext_outside)}, clear=True):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc_blocked = loop.main(argv)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc_blocked, 1, f"expected rc=1 for external session root via $XXN_LOOP_HOME/.loop-config.json, stderr={err_buf.getvalue()!r}")
        self.assertFalse(out_md.exists())

        # Positive CLI control: same `$XXN_LOOP_HOME/.loop-config.json` without external session root -> rc=0, file created
        prev_cwd = os.getcwd()
        try:
            os.chdir(str(main_a))
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, base_env, clear=True):
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc_ok = loop.main(argv)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc_ok, 0, f"expected rc=0 in registered main checkout without external session root, stderr={err_buf.getvalue()!r}")
        self.assertTrue(out_md.exists())

    def test_gitlab_multi_subgroup_and_port_offline_registered_vs_unregistered(self) -> None:
        """Ruling #7623626194: Offline GitLab multi-subgroup/port matching (HTTPS & SSH ports) & external refusal."""
        gl_slug = "corp/sub/group/api"
        gl_https_repo = _init_main_checkout(
            self.root / "gl-https",
            origin_url="https://gitlab.internal.example:8443/corp/sub/group/api.git",
        )
        gl_ssh_scp_repo = _init_main_checkout(
            self.root / "gl-ssh-scp",
            origin_url="git@gitlab.internal.example:corp/sub/group/api.git",
        )
        gl_ssh_2222_repo = _init_main_checkout(
            self.root / "gl-ssh-2222",
            origin_url="ssh://git@gitlab.internal.example:2222/corp/sub/group/api.git",
        )
        gl_ssh_2223_repo = _init_main_checkout(
            self.root / "gl-ssh-2223",
            origin_url="ssh://git@gitlab.internal.example:2223/corp/sub/group/api.git",
        )
        gl_wrong_port = _init_main_checkout(
            self.root / "gl-wrong-port",
            origin_url="https://gitlab.internal.example:9443/corp/sub/group/api.git",
        )
        gl_wrong_host = _init_main_checkout(
            self.root / "gl-wrong-host",
            origin_url="https://evil.example/corp/sub/group/api.git",
        )
        gl_unreg_slug = _init_main_checkout(
            self.root / "gl-unreg-slug",
            origin_url="https://gitlab.internal.example:8443/other/team/service.git",
        )

        gl_cfg = {
            "owner": OWNER,
            "repos": [gl_slug],
            "_repos_source": "explicit",
            "repos_config": {
                gl_slug: {
                    "forge": "gitlab",
                    "host": "gitlab.internal.example:8443",
                    "scheme": "https",
                }
            },
        }
        gl_cfg_ssh_2222 = {
            "owner": OWNER,
            "repos": [gl_slug],
            "_repos_source": "explicit",
            "repos_config": {
                gl_slug: {
                    "forge": "gitlab",
                    "host": "gitlab.internal.example:8443",
                    "ssh_port": 2222,
                    "scheme": "https",
                }
            },
        }
        gl_cfg_inferred = {**gl_cfg, "_repos_source": "inferred_cwd"}

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            c_https = classify_path_context(str(gl_https_repo), config=gl_cfg)
            self.assertEqual(c_https.kind, "registered_main_checkout")
            self.assertEqual(c_https.part_repo, gl_slug)
            self.assertFalse(c_https.user_authorized)

            # Standard SCP SSH (port 22) matches when no custom ssh_port is configured.
            c_scp = classify_path_context(str(gl_ssh_scp_repo), config=gl_cfg)
            self.assertEqual(c_scp.kind, "registered_main_checkout")
            self.assertEqual(c_scp.part_repo, gl_slug)

            # Unconfigured custom SSH ports (:2222 / :2223) fail closed when only HTTPS :8443 is configured.
            self.assertEqual(classify_path_context(str(gl_ssh_2222_repo), config=gl_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(gl_ssh_2223_repo), config=gl_cfg).kind, "unclaimed_outside")

            # Explicit ssh_port=2222 matches ONLY :2222 and rejects :2223 and default port 22!
            c_ssh_ok = classify_path_context(str(gl_ssh_2222_repo), config=gl_cfg_ssh_2222)
            self.assertEqual(c_ssh_ok.kind, "registered_main_checkout")
            self.assertEqual(c_ssh_ok.part_repo, gl_slug)
            self.assertEqual(classify_path_context(str(gl_ssh_2223_repo), config=gl_cfg_ssh_2222).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(gl_ssh_scp_repo), config=gl_cfg_ssh_2222).kind, "unclaimed_outside")

            # Wrong HTTP port, wrong host, unregistered slug, and inferred config MUST all stay unclaimed_outside!
            self.assertEqual(classify_path_context(str(gl_wrong_port), config=gl_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(gl_wrong_host), config=gl_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(gl_unreg_slug), config=gl_cfg).kind, "unclaimed_outside")
            self.assertEqual(classify_path_context(str(gl_https_repo), config=gl_cfg_inferred).kind, "unclaimed_outside")

        # Real CLI check (offline FakeForge): registered GitLab main checkout succeeds; unregistered external GitLab fails!
        gl_cfg_path = self.root / "gl_config.json"
        gl_cfg_path.write_text(
            json.dumps(
                {
                    "owner": OWNER,
                    "repos": [gl_slug],
                    "repos_config": {gl_slug: {"forge": "gitlab", "host": "gitlab.internal.example:8443", "ssh_port": 2222}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        gl_intake = self.root / "gl_intake.md"
        gl_intake.write_text(f"---\nsource: 用户\nrepos:\n  - {gl_slug}\n---\nGitLab 离线主检出\n", encoding="utf-8")

        for ok_gl_dir in (gl_https_repo, gl_ssh_2222_repo):
            rc_ok, out_ok, err_ok = self._run_cli(
                ["new", "--repo", gl_slug, "--title", "GitLab Registered", "--file", str(gl_intake)],
                cwd=ok_gl_dir,
                config_path=gl_cfg_path,
            )
            self.assertEqual(rc_ok, 0, f"GitLab registered_main_checkout {ok_gl_dir} `loop new` failed: {err_ok}")
            self.assertTrue(json.loads(out_ok)["issue"].startswith(f"{gl_slug}#"))

        for bad_gl_dir in (gl_wrong_port, gl_wrong_host, gl_unreg_slug, gl_ssh_2223_repo):
            rc_no, _, _ = self._run_cli(
                ["new", "--repo", gl_slug, "--title", "GitLab Unregistered", "--file", str(gl_intake)],
                cwd=bad_gl_dir,
                config_path=gl_cfg_path,
            )
            self.assertEqual(rc_no, 1, f"unregistered/mismatched GitLab dir {bad_gl_dir} must be refused")

    def test_d25_residual_risk_documented_without_overclaiming(self) -> None:
        """D2.5: Residual risk documentation explicitly rejects '彻底封死' and cites branch protection, exact SHA, confirm."""
        doc = (REPO_ROOT / "docs" / "try-it.md").read_text(encoding="utf-8")
        self.assertIn("残余风险", doc)
        self.assertIn("不宣称可彻底阻断所有目录切换", doc)
        self.assertNotIn("封死", doc)
        self.assertIn("远端分支保护", doc)
        self.assertIn("精确 head SHA", doc)
        self.assertIn("plan_sha256", doc)


if __name__ == "__main__":
    unittest.main()
