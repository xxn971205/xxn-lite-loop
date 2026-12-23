"""Unit tests for PR 2C / v4.0.1: `guard.py` global flag + `retro` 5-subaction matrix and `commands_retro.py` CLI wiring."""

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
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop import guard, loop  # noqa: E402
from xxn_lite_loop.retro_apply import compute_plan_sha256  # noqa: E402
from xxn_lite_loop.retro_notes import RETRO_NOTE_DIMENSIONS  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402


def _init_git_repo(path: Path, slug: str, host: str = "fake.local") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://{host}/{slug}.git"], check=True)
    return path


def _run_loop_inproc(argv: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    prev_cwd = os.getcwd()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True):
        os.chdir(cwd)
        try:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                try:
                    rc = loop.main(argv)
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else 2
        finally:
            os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestRetroGuardHighRiskScope1(unittest.TestCase):
    def test_wrapper_and_global_flags_cannot_bypass_retro_guard(self) -> None:
        # Global flags (`--forge`, `--host-sessions`, `--host-terminate-cmd`) & wrappers (`python -m`, `uv run`, `rtk`)
        blocked_for_retro_role = [
            "loop --forge fake retro apply --plan p.json --approval a.json",
            "loop --forge=fake retro apply --plan p.json --approval a.json",
            "loop --host-sessions /tmp/h.json retro apply --plan p.json --approval a.json",
            "loop --host-terminate-cmd 'echo ok' retro apply --plan p.json --approval a.json",
            "python -m xxn_lite_loop.loop --forge fake retro apply --plan p.json --approval a.json",
            "uv run loop --forge=fake retro apply --plan p.json --approval a.json",
            "rtk loop --forge fake retro apply --plan p.json --approval a.json",
            "loop retro app --plan p.json --approval a.json",
            "loop --forge fake retro notes --apply",
            "python -m xxn_lite_loop.loop --forge fake retro notes --apply",
            "uv run loop retro notes --resolve-id n-1234567890 --apply",
            "rtk loop retro notes --apply",
        ]
        for cmd in blocked_for_retro_role:
            with self.subTest(cmd=cmd):
                ok, reason, _ = guard.evaluate_guard_command(cmd, "复盘", "6#1")
                self.assertFalse(ok, f"expected blocked for 复盘: {cmd} ({reason})")

        # 复盘 IS allowed to run read-only retro commands & `retro redact --out` (further locked by path whitelist in cmd)
        for cmd in (
            "loop --forge fake retro metrics --issue team/api#1 --json",
            "loop retro validate --file r.json --json",
            "loop retro redact --file d.md --check --json",
            "loop --forge fake retro redact --file d.md --out draft.md",
            "loop --forge fake retro notes --issue team/api#1 --json",
        ):
            ok, reason, _ = guard.evaluate_guard_command(cmd, "复盘", "6#1")
            self.assertTrue(ok, f"expected allowed for 复盘: {cmd} ({reason})")

        # 跟进 / 阶段 / 修复 / 裁决 / 巡检 / 调度 / None MUST be blocked on `redact --out` even via global flags
        for role in ("跟进", "阶段", "修复", "裁决", "巡检", "调度", None):
            for cmd in (
                "loop --forge fake retro redact --file d.md --out draft.md",
                "loop --host-sessions hs.json retro redact --file d.md --out=draft.md",
                "loop --forge fake retro apply --plan p.json --approval a.json",
                "loop --forge fake retro notes --apply",
            ):
                ok, _, _ = guard.evaluate_guard_command(cmd, role)
                self.assertFalse(ok, f"expected blocked for role={role!r}: {cmd}")

        ok_p1, _, _ = guard.evaluate_guard_command("loop --forge fake retro apply --plan p.json --approval a.json", "搭档")
        ok_p2, _, _ = guard.evaluate_guard_command("loop --forge fake retro redact --file d.md --out draft.md", "搭档")
        ok_p3, _, _ = guard.evaluate_guard_command("loop --forge fake retro notes --apply", "搭档")
        self.assertTrue(ok_p1)
        self.assertTrue(ok_p2)
        self.assertTrue(ok_p3)

    def test_abbreviated_cli_flags_rejected_by_parser(self) -> None:
        parser = loop.build_parser()
        for bad_argv in (
            ["--fo", "fake", "retro", "metrics", "--issue", "o/r#1"],
            ["retro", "redact", "--file", "a.md", "--ou", "evil.md"],
            ["retro", "apply", "--plan", "p.json", "--approval", "a.json", "--dry"],
            ["retro", "notes", "--ap"],
            ["retro", "notes", "--resolve", "n-1234567890"],
        ):
            with self.subTest(argv=bad_argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    parser.parse_args(bad_argv)
                self.assertEqual(cm.exception.code, 2)


class TestRetroCliCommands(unittest.TestCase):
    def test_validate_and_redact_work_offline_and_enforce_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            retro_root = home / "work" / "team+api-1" / "6#1" / "team+api"
            outside = root / "outside"
            for d in (retro_root, outside):
                d.mkdir(parents=True)
            env_out = {k: v for k, v in os.environ.items() if k not in ("XXN_LOOP_SESSION_ROOT", "LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE")}
            env_out["XXN_LOOP_HOME"] = str(home)
            env_retro = {**env_out, "XXN_LOOP_SESSION_ROOT": str(retro_root)}

            # 1) Offline `loop retro validate` works with NO .loop-config.json / .fake-forge.json
            good_report = {
                "v": 1,
                "plan_id": "retro-2026-12-07-cli",
                "source_issues": ["team/api#1"],
                "summary": "复盘总结",
                "problem_framing": {
                    "essential_problem": "合并前确认卡点导致等待耗时偏长",
                    "hypotheses": ["关闭合并进基线确认可压缩等待窗口"],
                    "excluded_confounders": ["剔除偶发 CI 排队波动"],
                },
                "baseline_comparison": {
                    "comparison_type": "同档位前后对照",
                    "baseline_anchor": "team/api#1",
                    "breakdown_comparison": "人工等待占比高，有效施工正常",
                },
                "review_containment_balance": {
                    "under_containment_signals": "R2+/返工阻塞 0 轮，裁决率 0.0",
                    "over_containment_signals": "阶段 4 与合入后漏网 0 项，normal_entry_contract_miss 0 项",
                    "calibration": "保持",
                },
                "next_experiment": {
                    "metric": "外部等待耗时占比",
                    "baseline_anchor": "team/api#1",
                    "success_criteria": "下 2 单外部等待耗时下降 >= 30%",
                    "rollback_criteria": "若误合基线发生 >= 1 次则恢复确认开关",
                },
                "repeated_noncompliance": [],
                "items": [
                    {
                        "id": "R-1",
                        "metric_evidence": "reopen=1",
                        "root_cause_category": "个人规范与偏好",
                        "fix_layer": "硬配置",
                        "destination": "个人",
                        "delivery_mode": "update_personal_config",
                        "proposal": "关闭合并基线确认",
                        "target": {"file": "preferences.yaml"},
                        "content": "confirm:\n  合并进基线: 关\n",
                    }
                ],
            }
            rep_path = outside / "report.json"
            rep_path.write_text(json.dumps(good_report, ensure_ascii=False), encoding="utf-8")
            rc, out, _ = _run_loop_inproc(["retro", "validate", "--file", str(rep_path), "--json"], cwd=outside, env=env_out)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])

            bad_report = dict(good_report, items=[{**good_report["items"][0], "fix_layer": "文档/提示词"}])
            bad_path = outside / "bad.json"
            bad_path.write_text(json.dumps(bad_report, ensure_ascii=False), encoding="utf-8")
            rc_bad, out_bad, _ = _run_loop_inproc(["retro", "validate", "--file", str(bad_path), "--json"], cwd=outside, env=env_out)
            self.assertEqual(rc_bad, 1)
            self.assertFalse(json.loads(out_bad)["ok"])

            # 2) Offline `loop retro redact --check` returns rc=2 on unredacted SQL / custom redact.yaml term
            r_cfg = outside / "custom-redact.yaml"
            r_cfg.write_text("v: 1\nterms:\n  - 内部代号Alpha\n", encoding="utf-8")
            draft = outside / "draft.md"
            draft.write_text("讨论 内部代号Alpha 和 SELECT id FROM orders", encoding="utf-8")
            rc_chk, out_chk, _ = _run_loop_inproc(
                ["retro", "redact", "--file", str(draft), "--redact-config", str(r_cfg), "--check", "--json"],
                cwd=outside, env=env_out,
            )
            self.assertEqual(rc_chk, 2)
            self.assertFalse(json.loads(out_chk)["ok"])

            # 3) `--check` + `--out` mutually exclusive -> rc=1 and 0 file created
            rc_mut, _, _ = _run_loop_inproc(
                ["retro", "redact", "--file", str(draft), "--check", "--out", str(outside / "nope.md")],
                cwd=outside, env=env_out,
            )
            self.assertEqual(rc_mut, 1)
            self.assertFalse((outside / "nope.md").exists())

            # 4) `复盘` session writing `--out` inside its own session dir succeeds, writing to `<loop_home>/preferences.yaml` fails
            safe_draft = retro_root / "clean.md"
            safe_draft.write_text("通用建议，涉及 内部代号Alpha 的流程改进", encoding="utf-8")
            out_draft = retro_root / "redacted.md"
            rc_ok, out_ok, _ = _run_loop_inproc(
                ["retro", "redact", "--file", str(safe_draft), "--redact-config", str(r_cfg), "--out", str(out_draft), "--json"],
                cwd=retro_root, env=env_retro,
            )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(out_draft.is_file())
            self.assertNotIn("内部代号Alpha", out_draft.read_text(encoding="utf-8"))
            self.assertEqual(Path(json.loads(out_ok)["out_path"]).resolve(), out_draft.resolve())

            rc_esc, _, _ = _run_loop_inproc(
                ["retro", "redact", "--file", str(safe_draft), "--out", str(home / "preferences.yaml")],
                cwd=retro_root, env=env_retro,
            )
            self.assertEqual(rc_esc, 1)
            self.assertFalse((home / "preferences.yaml").exists())

    def test_metrics_and_apply_cli_end_to_end_with_bare_repo_dir_and_rc2_redaction_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            partner_root.mkdir(parents=True)
            repo_dir = _init_git_repo(root / "api-repo", "team/api")
            (repo_dir / ".xxn-loop").mkdir()
            (repo_dir / ".xxn-loop" / "redact.yaml").write_text("v: 1\nterms:\n  - 门店绝密算法\n", encoding="utf-8")

            store_path = root / ".fake-forge.json"
            cfg_path = root / ".loop-config.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False), encoding="utf-8")
            forge = FakeForge(store_path)
            iss = forge.create_issue(repo="team/api", title="结账优化", body="init", assignee="alice", labels=["loop"])
            ref = iss["ref"]
            forge.add_comment(
                ref,
                render_record_comment(
                    "结账优化",
                    {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "",
                        "refs": [], "at": "2026-12-07T00:00:00Z", "owner": "alice",
                        "source": "用户", "repos": ["team/api"],
                        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                    },
                    "入口",
                ),
                author="alice",
                created_at="2026-12-07T00:00:00Z",
            )

            env_partner = {
                **os.environ,
                "XXN_LOOP_HOME": str(home),
                "XXN_LOOP_SESSION_ROOT": str(partner_root),
            }
            for k in ("LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE"):
                env_partner.pop(k, None)

            # 1) `loop retro metrics --issue team/api#1 --json`
            rc_m, out_m, _ = _run_loop_inproc(
                ["--forge", "fake", "--store", str(store_path), "--config", str(cfg_path), "retro", "metrics", "--issue", ref, "--json"],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_m, 0)
            m_data = json.loads(out_m)
            self.assertEqual(m_data["issue"], ref)
            self.assertEqual(m_data["cost_efficiency"]["turns"]["total"], "未提供")

            # 2) `loop retro apply` with bare `--repo-dir <git_path>` triggers repo redact.yaml and returns rc=2 on leak
            leak_item = {
                "id": "R-L1",
                "metric_evidence": "noncompliance=2",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "提示词",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "补充方法论",
                "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                "outbound_title": "通用标题",
                "outbound_body": "这里泄露了 门店绝密算法",
            }
            plan = {"v": 1, "plan_id": "p-cli-1", "source_issues": [ref], "summary": "总结", "repeated_noncompliance": [], "items": [leak_item]}
            approval = {
                "v": 1,
                "plan_id": "p-cli-1",
                "plan_sha256": compute_plan_sha256(plan),
                "items": [{
                    "id": "R-L1",
                    "approved": True,
                    "user_reviewed_redacted": True,
                }],
            }
            plan_f = root / "plan.json"
            app_f = root / "approval.json"
            plan_f.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            app_f.write_text(json.dumps(approval, ensure_ascii=False), encoding="utf-8")

            # Omitting --approval without --dry-run -> rc=1
            rc_no_app, _, err_no_app = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_no_app, 1)
            self.assertIn("--approval", err_no_app)

            # Leaking payload hits rc=2 both with approval AND with `--dry-run` omitting --approval
            rc_leak, out_leak, _ = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f), "--approval", str(app_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_leak, 2)
            self.assertEqual(json.loads(out_leak)["exit_code"], 2)

            rc_leak_dry, out_leak_dry, _ = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--dry-run", "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_leak_dry, 2)
            self.assertEqual(json.loads(out_leak_dry)["exit_code"], 2)

            # 3) Clean outbound payload: `--dry-run` omitting --approval generates fail-closed approval template,
            #    then modifying plan.json rejects stale approval, and confirming template succeeds cleanly
            clean_item = dict(leak_item, outbound_body="已脱敏的通用流程改进建议")
            plan_ok = dict(plan, items=[clean_item])
            plan_f.write_text(json.dumps(plan_ok, ensure_ascii=False), encoding="utf-8")

            rc_tmpl, out_tmpl, err_tmpl = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--dry-run", "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_tmpl, 0, err_tmpl)
            tmpl_res = json.loads(out_tmpl)
            app_ok = tmpl_res["approval_template"]
            self.assertEqual(app_ok["plan_sha256"], compute_plan_sha256(plan_ok))
            self.assertFalse(app_ok["items"][0]["approved"])
            self.assertFalse(app_ok["items"][0]["user_reviewed_redacted"])
            app_ok["items"][0]["approved"] = True
            app_ok["items"][0]["user_reviewed_redacted"] = True
            app_f.write_text(json.dumps(app_ok, ensure_ascii=False), encoding="utf-8")

            # Tampering plan.json rejects old approval with rc=1
            plan_tampered = dict(plan_ok, items=[dict(clean_item, outbound_body="改后的正文")])
            tampered_f = root / "plan_tampered.json"
            tampered_f.write_text(json.dumps(plan_tampered, ensure_ascii=False), encoding="utf-8")
            rc_tamp, _, err_tamp = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(tampered_f), "--approval", str(app_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_tamp, 1)
            self.assertIn("plan_sha256", err_tamp)

            rc_ok, out_ok, _ = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f), "--approval", str(app_f),
                    "--issue", ref, "--repo-dir", str(repo_dir), "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(json.loads(out_ok)["results"][0]["execution_status"], "applied")

            # 4) R1 regressions: (a) relative `--repo-dir checkouts/team=work` with `=` NOT misread as mapping;
            # (b) bare `--repo-dir` with uppercase git remote `Team/API` matches lowercase source issue `team/api`
            eq_rel_dir = _init_git_repo(partner_root / "checkouts" / "team=work", "Team/API")
            (eq_rel_dir / ".xxn-loop").mkdir()
            (eq_rel_dir / ".xxn-loop" / "redact.yaml").write_text("v: 1\nterms:\n  - 路径含等号密词\n", encoding="utf-8")
            eq_draft = partner_root / "eq_draft.md"
            eq_draft.write_text("包含 路径含等号密词 的正文", encoding="utf-8")
            rc_eq_chk, out_eq_chk, _ = _run_loop_inproc(
                ["retro", "redact", "--file", str(eq_draft), "--repo-dir", "checkouts/team=work", "--check", "--json"],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_eq_chk, 2)
            self.assertFalse(json.loads(out_eq_chk)["ok"])

            rc_case_app, out_case_app, _ = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(plan_f), "--approval", str(app_f),
                    "--issue", ref, "--repo-dir", "checkouts/team=work", "--dry-run", "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_case_app, 0)
            self.assertTrue(json.loads(out_case_app)["preflight_ok"])

            # 5) R2 regression: malformed non-list `source_issues: 1` fails cleanly with rc=1 ValidationError (no TypeError)
            bad_src_plan_f = root / "bad_src_plan.json"
            bad_src_plan_f.write_text(
                json.dumps({"v": 1, "plan_id": "p-bad-src", "source_issues": 1, "summary": "s", "repeated_noncompliance": [], "items": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            rc_bad_src, _, err_bad_src = _run_loop_inproc(
                [
                    "--forge", "fake", "--store", str(store_path), "--config", str(cfg_path),
                    "retro", "apply", "--plan", str(bad_src_plan_f), "--approval", str(app_f),
                    "--dry-run", "--json",
                ],
                cwd=partner_root, env=env_partner,
            )
            self.assertEqual(rc_bad_src, 1)
            self.assertIn("source_issues", err_bad_src)

    def test_apply_dry_run_rejects_non_list_config_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = "team/api"
            source_issues = [f"{repo}#1"]
            item = {
                "id": "R-ENG",
                "metric_evidence": "ci=0",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "补契约测试",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": repo},
                "title": "补齐契约测试",
                "body": "为接口增加契约测试",
            }
            plan = {
                "v": 1, "plan_id": "p-bad-repos", "source_issues": source_issues,
                "summary": "总结", "repeated_noncompliance": [], "items": [item],
            }
            approval = {
                "v": 1, "plan_id": plan["plan_id"],
                "plan_sha256": compute_plan_sha256(plan),
                "items": [{
                    "id": item["id"],
                    "approved": True,
                }],
            }
            plan_path = root / "plan.json"
            approval_path = root / "approval.json"
            config_path = root / ".loop-config.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            approval_path.write_text(json.dumps(approval), encoding="utf-8")
            env = {**os.environ, "XXN_LOOP_HOME": str(root / "loop-home")}
            env.pop("XXN_LOOP_SESSION_ROOT", None)
            args = [
                "--forge", "fake", "--store", str(root / ".fake-forge.json"), "--config", str(config_path),
                "retro", "apply", "--plan", str(plan_path), "--approval", str(approval_path), "--dry-run", "--json",
            ]

            config_path.write_text(json.dumps({"owner": "alice", "repos": [repo]}), encoding="utf-8")
            rc, _, err = _run_loop_inproc(args, cwd=root, env=env)
            self.assertEqual(rc, 0, err)

            config_path.write_text(json.dumps({"owner": "alice", "repos": 1}), encoding="utf-8")
            rc, _, err = _run_loop_inproc(args, cwd=root, env=env)
            self.assertEqual(rc, 1, err)
            self.assertIn("配置字段 repos 必须为列表", err)

    def test_retro_notes_help_lists_canonical_dimensions_and_shortcuts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {**os.environ, "XXN_LOOP_HOME": str(root / "loop-home")}
            rc, out, err = _run_loop_inproc(["retro", "notes", "--help"], cwd=root, env=env)
            self.assertEqual(rc, 0, err)
            for dim in RETRO_NOTE_DIMENSIONS:
                self.assertIn(dim, out)
            self.assertIn("简称", out)


if __name__ == "__main__":
    unittest.main()
