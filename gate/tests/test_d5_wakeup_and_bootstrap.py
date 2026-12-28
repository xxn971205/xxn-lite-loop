"""PR-1.6 (D5) unit and CLI contract tests: wakeup signals, zero model fallback, partner commands, and SOP."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for entry in (REPO_ROOT, SRC_DIR):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from gate.cli_worker import RotatingCliWorker, scrub_hermetic_env  # noqa: E402
from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.loop_help import run_help  # noqa: E402
from xxn_lite_loop.skills_catalog import METHODS_REPO_DIR, check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.wakeup import (  # noqa: E402
    build_wakeup_signals,
    resolve_wakeup_model,
    resolve_wakeup_model_spec,
    resolve_wakeup_run_dir,
)

REPO = "xiet0104/demo"
OWNER = "xiet0104"

MIN_DESIGN_MD = f"""# D5 测试设计

## 需求目标
验证 D5 搭档命令 wakeup 契约。

## 范围
### 做
- 测试 wakeup 输出
### 不做
- 无

## 验收标准
- AC-1 全部搭档命令满足 wakeup 六字段契约

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | D5 契约 | 运行搭档命令 | 输出六字段 wakeup | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实施 | 完成 | {REPO} |

## 涉及仓库
- 主仓：{REPO}
"""


def _git(cwd: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def setUpModule() -> None:
    global _worker
    _worker = unittest.enterModuleContext(RotatingCliWorker())


def _run_cli(
    args: list[str],
    *,
    cwd: Path,
    loop_home: Path,
    config_path: Path,
    store_path: Path,
) -> subprocess.CompletedProcess[str]:
    env = {
        **scrub_hermetic_env(os.environ),
        "XXN_LOOP_HOME": str(loop_home),
        "PYTHONPATH": str(SRC_DIR),
    }
    return _worker.run(
        ["--config", str(config_path), "--store", str(store_path), *args], cwd=cwd, env=env,
    )


class TestWakeupHelpers(unittest.TestCase):
    def test_resolve_wakeup_model_zero_fallback(self) -> None:
        self.assertIsNone(resolve_wakeup_model("scheduler", models={"stage": "only-stage"}))
        self.assertIsNone(resolve_wakeup_model("patrol", models={"stage": "only-stage"}))
        self.assertIsNone(resolve_wakeup_model("scheduler", models={"scheduler": "   "}))
        self.assertIsNone(resolve_wakeup_model("patrol", config={"models": {"stage": "s"}}))
        self.assertEqual(
            resolve_wakeup_model("scheduler", models={"scheduler": "  sched-m  "}),
            "sched-m",
        )
        self.assertEqual(
            resolve_wakeup_model("patrol", config={"preferences": {"models": {"patrol": "pat-m"}}}),
            "pat-m",
        )

    def test_build_wakeup_signals_exact_six_fields_and_zero_host_binding(self) -> None:
        w = build_wakeup_signals(
            models={"stage": "s-only", "scheduler": "sched-x"},
            cwd="/tmp/demo-main",
            scheduler_needed=True,
            scheduler_reason="已落账",
            patrol_needed=False,
            patrol_reason="",
            issue_ref=f"{REPO}#1",
        )
        self.assertEqual(set(w.keys()), {"scheduler", "patrol"})
        expected_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
        self.assertEqual(set(w["scheduler"].keys()), expected_fields)
        self.assertEqual(set(w["patrol"].keys()), expected_fields)
        self.assertTrue(w["scheduler"]["needed"])
        self.assertEqual(w["scheduler"]["model"], "sched-x")
        self.assertEqual(w["scheduler"]["run_dir"], "/tmp/demo-main")
        self.assertFalse(w["patrol"]["needed"])
        self.assertIsNone(w["patrol"]["model"])
        self.assertEqual(w["patrol"]["reason"], "")
        self.assertIsNone(w["patrol"]["title"])
        self.assertIsNone(w["patrol"]["run_dir"])
        self.assertIsNone(w["patrol"]["first_message"])
        self.assertEqual(
            check_no_host_or_model_binding(json.dumps(w, ensure_ascii=False), label="wakeup-payload"),
            [],
        )
        sched_msg = w["scheduler"]["first_message"]
        for clause in (
            "model_candidates",
            "用途说明（use）",
            "列表顺位取首选",
            "按池内剩余顺位降级",
            "严禁越权调用池外模型",
            "全池不可用则停止启动并告知搭档",
        ):
            self.assertIn(clause, sched_msg)

    def test_te3_wakeup_candidate_pool_seven_fields_and_zero_fallback_from_substages(self) -> None:
        stage_only_pools = {
            "stage": [{"model": "s1", "use": "默认"}],
            "intake": [{"model": "in1", "use": "承接"}],
            "delivery": "deliv-1",
        }
        self.assertEqual(resolve_wakeup_model_spec("scheduler", models=stage_only_pools), (None, None))
        self.assertEqual(resolve_wakeup_model_spec("patrol", models=stage_only_pools), (None, None))
        w_none = build_wakeup_signals(
            models=stage_only_pools,
            cwd="/tmp/demo-main",
            scheduler_needed=True,
            patrol_needed=False,
            issue_ref=f"{REPO}#1",
        )
        six_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
        for rk in ("scheduler", "patrol"):
            self.assertEqual(set(w_none[rk].keys()), six_fields)
            self.assertIsNone(w_none[rk]["model"])

        sched_pool = [{"model": "sched-1", "use": "多仓复杂推进"}, {"model": "sched-2"}]
        patrol_pool = [{"model": "pat-1"}, {"model": "pat-2", "use": "异常深查"}]
        w_pool = build_wakeup_signals(
            models={"scheduler": sched_pool, "patrol": patrol_pool},
            cwd="/tmp/demo-main",
            scheduler_needed=True,
            patrol_needed=False,
            issue_ref=f"{REPO}#1",
        )
        seven_fields = six_fields | {"model_candidates"}
        self.assertEqual(set(w_pool["scheduler"].keys()), seven_fields)
        self.assertEqual(w_pool["scheduler"]["model"], "sched-1")
        self.assertEqual(w_pool["scheduler"]["model_candidates"], sched_pool)
        self.assertEqual(set(w_pool["patrol"].keys()), seven_fields)
        self.assertFalse(w_pool["patrol"]["needed"])
        self.assertEqual(w_pool["patrol"]["model"], "pat-1")
        self.assertEqual(w_pool["patrol"]["model_candidates"], patrol_pool)
        self.assertEqual(
            check_no_host_or_model_binding(json.dumps(w_pool, ensure_ascii=False), label="wakeup-pool"),
            [],
        )

    def test_te3_cli_help_new_record_pass_wakeup_candidate_pools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / ".xxn-loop"
            partner_dir = loop_home / "roles" / "搭档"
            sched_dir = loop_home / "roles" / "调度"
            partner_dir.mkdir(parents=True)
            sched_dir.mkdir(parents=True)
            (loop_home / "preferences.yaml").write_text(
                "models:\n"
                "  stage: [s-only-1, s-only-2]\n"
                "  scheduler:\n"
                "    - model: sched-pool-1\n"
                "      use: 调度首选\n"
                "    - sched-pool-2\n"
                "  patrol: [pat-pool-1, pat-pool-2]\n",
                encoding="utf-8",
            )
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")
            store_path = root / "store.json"
            FakeForge(store_path).save()

            p_help = _run_cli(
                ["help", "--skill", "how", "--json"],
                cwd=partner_dir, loop_home=loop_home, config_path=cfg_path, store_path=store_path,
            )
            self.assertEqual(p_help.returncode, 0, p_help.stderr)
            d_help = json.loads(p_help.stdout)
            self.assertFalse(d_help["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_help["wakeup"]["scheduler"]["model"], "sched-pool-1")
            self.assertEqual(
                d_help["wakeup"]["scheduler"]["model_candidates"],
                [{"model": "sched-pool-1", "use": "调度首选"}, {"model": "sched-pool-2"}],
            )
            self.assertEqual(d_help["wakeup"]["patrol"]["model"], "pat-pool-1")
            self.assertEqual(
                d_help["wakeup"]["patrol"]["model_candidates"],
                [{"model": "pat-pool-1"}, {"model": "pat-pool-2"}],
            )

            intake_f = root / "intake.md"
            intake_f.write_text("---\nsource: 用户\n---\n候选池验证\n", encoding="utf-8")
            p_new = _run_cli(
                ["new", "--repo", REPO, "--title", "候选池唤醒", "--file", str(intake_f)],
                cwd=partner_dir, loop_home=loop_home, config_path=cfg_path, store_path=store_path,
            )
            self.assertEqual(p_new.returncode, 0, p_new.stderr)
            d_new = json.loads(p_new.stdout)
            self.assertTrue(d_new["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_new["wakeup"]["scheduler"]["model"], "sched-pool-1")
            self.assertEqual(len(d_new["wakeup"]["scheduler"]["model_candidates"]), 2)

            run_f = root / "run.md"
            run_f.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
            p_run = _run_cli(
                ["record", "run", "--issue", d_new["issue"], "--file", str(run_f), "--json"],
                cwd=partner_dir, loop_home=loop_home, config_path=cfg_path, store_path=store_path,
            )
            self.assertEqual(p_run.returncode, 0, p_run.stderr)
            d_run = json.loads(p_run.stdout)
            self.assertEqual(d_run["wakeup"]["scheduler"]["model"], "sched-pool-1")
            self.assertEqual(d_run["wakeup"]["scheduler"]["model_candidates"][0]["use"], "调度首选")

    def test_hook_priority_timeout_and_redacted_errors(self) -> None:
        from xxn_lite_loop.wakeup import trigger_host_wakeup_hook

        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0))
        kwargs = dict(event="receipt", issue_ref="o/r#1", brief_key="brief:1#1", record_key="receipt:1#1",
                      url="https://example.org", wakeup=build_wakeup_signals(patrol_needed=False),
                      config={"host_wakeup_cmd": ["fallback"]}, runner=runner)
        env = {"XXN_LOOP_HOST_WAKEUP_CMD": 'private-command "two words"'}
        self.assertIsNone(trigger_host_wakeup_hook(**kwargs, env=env))
        args, opts = runner.call_args
        self.assertEqual(args[0], ["private-command", "two words"])
        self.assertFalse(opts["shell"])
        self.assertEqual(opts["timeout"], 5.0)
        self.assertEqual(len(opts["input"].splitlines()), 1)
        for result in (subprocess.TimeoutExpired("private-command", 5), OSError("private-command"),
                       subprocess.CompletedProcess([], 7, stderr="private-command")):
            runner.side_effect = [result]
            warning = trigger_host_wakeup_hook(**kwargs, env=env)
            self.assertTrue(warning)
            self.assertNotIn("private-command", warning)
        runner.reset_mock()
        for cmd in ('"private-command', ["private-command", 1], [], [""]):
            kwargs["config"] = {"host_wakeup_cmd": cmd}
            warning = trigger_host_wakeup_hook(**kwargs, env={})
            self.assertTrue(warning)
            self.assertNotIn("private-command", warning)
        runner.assert_not_called()

    def test_resolve_wakeup_run_dir_handles_legacy_partner_and_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Legacy roles/搭档 maps to sibling roles/调度 & roles/巡检 when present
            legacy_home = root / ".xxn-loop"
            partner_dir = legacy_home / "roles" / "搭档"
            sched_dir = legacy_home / "roles" / "调度"
            patrol_dir = legacy_home / "roles" / "巡检"
            for d in (partner_dir, sched_dir, patrol_dir):
                d.mkdir(parents=True)
            self.assertEqual(
                Path(resolve_wakeup_run_dir("scheduler", cwd=partner_dir)).resolve(),
                sched_dir.resolve(),
            )
            self.assertEqual(
                Path(resolve_wakeup_run_dir("patrol", cwd=partner_dir)).resolve(),
                patrol_dir.resolve(),
            )

            unit = legacy_home / "work" / "o+r-1" / "3.1#1" / "o+r" / "subdir"
            unit.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(legacy_home)}):
                self.assertEqual(Path(resolve_wakeup_run_dir("scheduler", cwd=unit, config={})).resolve(), sched_dir.resolve())
                self.assertEqual(Path(resolve_wakeup_run_dir("patrol", cwd=unit, config={})).resolve(), patrol_dir.resolve())

            main_repo = root / "repo-main"
            main_repo.mkdir()
            _git(main_repo, "init", "-b", "main")
            (main_repo / "README.md").write_text("# demo\n", encoding="utf-8")
            _git(main_repo, "add", "README.md")
            _git(main_repo, "commit", "-m", "init")
            linked_wt = root / "repo-wt"
            _git(main_repo, "worktree", "add", "--detach", str(linked_wt), "HEAD")

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(root / "empty")}):
                for config in (None, {}):
                    chosen = resolve_wakeup_run_dir("scheduler", cwd=linked_wt, config=config)
                    self.assertEqual(Path(chosen).resolve(), main_repo.resolve())

                registered = root / "registered"
                registered.mkdir()
                _git(registered, "init", "-b", "main")
                cfg = {"_repos_source": "explicit", "repos": [REPO], "repo_dirs": {REPO: str(registered)}}
                chosen = resolve_wakeup_run_dir("scheduler", cwd=linked_wt, config=cfg)
                self.assertEqual(Path(chosen).resolve(), registered.resolve())
                _git(registered, "remote", "add", "origin", f"https://github.com/{REPO}.git")
                del cfg["repo_dirs"]
                chosen = resolve_wakeup_run_dir("scheduler", cwd=linked_wt, repo_dir=registered, config=cfg)
                self.assertEqual(Path(chosen).resolve(), registered.resolve())

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(legacy_home)}):
                for role, expected in (("scheduler", sched_dir), ("patrol", patrol_dir)):
                    chosen = resolve_wakeup_run_dir(role, cwd=linked_wt, config={})
                    self.assertEqual(Path(chosen).resolve(), expected.resolve())
            self.assertEqual(
                Path(resolve_wakeup_run_dir("patrol", cwd=main_repo)).resolve(),
                main_repo.resolve(),
            )


class TestPartnerCommandsWakeupAndHelpReuse(unittest.TestCase):
    def _setup_env(self, root: Path, *, models_yaml: str = "") -> tuple[Path, Path, Path, Path, Path]:
        loop_home = root / ".xxn-loop"
        partner_dir = loop_home / "roles" / "搭档"
        sched_dir = loop_home / "roles" / "调度"
        partner_dir.mkdir(parents=True)
        sched_dir.mkdir(parents=True)
        if models_yaml:
            (loop_home / "preferences.yaml").write_text(models_yaml, encoding="utf-8")
        cfg_path = root / "config.json"
        cfg_path.write_text(
            json.dumps({"owner": OWNER, "repos": [REPO]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        store_path = root / "store.json"
        FakeForge(store_path).save()
        return loop_home, partner_dir, sched_dir, cfg_path, store_path

    def test_record_void_tsv_default_and_json_opt_in_plus_reask_and_adopt_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home, partner_dir, sched_dir, cfg_path, store_path = self._setup_env(
                root,
                models_yaml="models:\n  stage: s-only\n  scheduler: sched-d5\n  patrol: patrol-d5\n",
            )
            intake_file = root / "intake.md"
            intake_file.write_text("---\nsource: 用户\n---\n需求内容\n", encoding="utf-8")
            p_new = _run_cli(
                ["new", "--repo", REPO, "--title", "D5 契约", "--file", str(intake_file)],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_new.returncode, 0, p_new.stderr)
            d_new = json.loads(p_new.stdout)
            iss = d_new["issue"]
            self.assertEqual(d_new["wakeup"]["scheduler"]["model"], "sched-d5")
            self.assertEqual(d_new["wakeup"]["patrol"]["model"], "patrol-d5")
            self.assertEqual(Path(d_new["wakeup"]["scheduler"]["run_dir"]).resolve(), sched_dir.resolve())

            design_file = root / "design.md"
            design_file.write_text(MIN_DESIGN_MD, encoding="utf-8")
            p_des = _run_cli(
                ["design", "--issue", iss, "--file", str(design_file)],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_des.returncode, 0, p_des.stderr)
            self.assertTrue(json.loads(p_des.stdout)["wakeup"]["scheduler"]["needed"])

            # record WITHOUT --json stays TSV (zero breaking change!)
            plan_file = root / "plan.md"
            plan_file.write_text(
                "---\n"
                "version: 1\n"
                "tier: 定型\n"
                "stages:\n"
                "  - id: '3.1'\n"
                "    name: 实施\n"
                "    task: 实施\n"
                "    done_when: [完成]\n"
                "gates:\n"
                "  进入阶段交付: 停\n"
                "confirm:\n"
                "  确认开工: 开\n"
                "  合并进基线: 关\n"
                "retro: false\n"
                "---\n计划\n",
                encoding="utf-8",
            )
            p_rec_tsv = _run_cli(
                ["record", "plan", "--issue", iss, "--file", str(plan_file)],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_rec_tsv.returncode, 0, p_rec_tsv.stderr)
            self.assertIn("\t新记", p_rec_tsv.stdout)
            self.assertFalse(p_rec_tsv.stdout.strip().startswith("{"))

            # record WITH --json emits wakeup (even on 已存在 replay!)
            p_rec_json = _run_cli(
                ["record", "plan", "--issue", iss, "--file", str(plan_file), "--json"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_rec_json.returncode, 0, p_rec_json.stderr)
            d_rec_json = json.loads(p_rec_json.stdout)
            self.assertEqual(d_rec_json["status"], "已存在")
            self.assertTrue(d_rec_json["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_rec_json["wakeup"]["scheduler"]["model"], "sched-d5")

            # Turn run on, trigger entry ask, reject it, then test `loop reask` wakeup
            run_file = root / "run.md"
            run_file.write_text("---\nstate: on\n---\n开始\n", encoding="utf-8")
            p_run = _run_cli(
                ["record", "run", "--issue", iss, "--file", str(run_file), "--json"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_run.returncode, 0, p_run.stderr)
            p_next = _run_cli(
                ["next", "--json", "--issue", iss],
                cwd=sched_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_next.returncode, 0, p_next.stderr)
            d_next = json.loads(p_next.stdout)
            self.assertNotIn("role_models", d_next)
            ask_action = d_next["actions"][0]
            self.assertEqual(ask_action["type"], "记待您确认并敲搭档", d_next)
            p_ask = _run_cli(
                ["record", "ask", "--action", ask_action["key"], "--json"],
                cwd=sched_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_ask.returncode, 0, p_ask.stderr)
            d_ask = json.loads(p_ask.stdout)
            self.assertNotIn("wakeup", d_ask, "scheduler --action record must not emit partner wakeup")
            ask_key = d_ask["key"]
            conf_file = root / "confirm.md"
            conf_file.write_text(
                f"---\nkey: confirm:{ask_key}\nrefs: [{ask_key}]\ndecision: 拒绝\n---\n先改下再问\n",
                encoding="utf-8",
            )
            p_conf = _run_cli(
                ["record", "confirm", "--issue", iss, "--file", str(conf_file), "--json"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_conf.returncode, 0, p_conf.stderr)
            self.assertTrue(json.loads(p_conf.stdout)["wakeup"]["scheduler"]["needed"])

            dictionary = loop_home / "redact.yaml"
            dictionary.write_text("v: 1\nterms: [轮入口确认]", encoding="utf-8")
            before = store_path.read_bytes(), (loop_home / "write-log.jsonl").read_bytes()
            blocked = _run_cli(["reask", "--ask", f"{iss}:{ask_key}"], cwd=partner_dir,
                               loop_home=loop_home, config_path=cfg_path, store_path=store_path)
            self.assertEqual(blocked.returncode, 1, blocked.stderr)
            self.assertIn("外发敏感词", blocked.stderr)
            self.assertEqual(before, (store_path.read_bytes(), (loop_home / "write-log.jsonl").read_bytes()))
            dictionary.unlink()

            p_reask = _run_cli(
                ["reask", "--ask", f"{iss}:{ask_key}"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_reask.returncode, 0, p_reask.stderr)
            d_reask = json.loads(p_reask.stdout)
            self.assertTrue(d_reask["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_reask["wakeup"]["patrol"]["model"], "patrol-d5")

            # void WITHOUT --json stays TSV; void WITH --json emits wakeup (including 已存在 replay!)
            reask_cid = str(d_reask["url"]).rsplit("#issuecomment-", 1)[-1]
            p_void_tsv = _run_cli(
                ["void", "--issue", iss, "--comment", reask_cid, "--reason", "测试 TSV 默认"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_void_tsv.returncode, 0, p_void_tsv.stderr)
            self.assertIn("\t新记", p_void_tsv.stdout)
            self.assertFalse(p_void_tsv.stdout.strip().startswith("{"))

            p_void_json = _run_cli(
                ["void", "--issue", iss, "--comment", reask_cid, "--reason", "测试 TSV 默认", "--json"],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_void_json.returncode, 0, p_void_json.stderr)
            d_void_json = json.loads(p_void_json.stdout)
            self.assertEqual(d_void_json["status"], "已存在")
            self.assertTrue(d_void_json["wakeup"]["scheduler"]["needed"])

            # sync --adopt-log on a fresh cold machine (new write-log dir): 新记 + 已存在 both emit wakeup
            cold_home = root / "cold-loop-home"
            cold_partner = cold_home / "roles" / "搭档"
            cold_partner.mkdir(parents=True)
            (cold_home / "preferences.yaml").write_text(
                "models:\n  scheduler: cold-sched\n  patrol: cold-patrol\n",
                encoding="utf-8",
            )
            # Clear local write-log file beside store to simulate cold machine takeover
            wl_path = store_path.parent / "write-log.jsonl"
            if wl_path.exists():
                wl_path.unlink()
            p_adopt_new = _run_cli(
                ["sync", "--adopt-log", "--issue", iss],
                cwd=cold_partner,
                loop_home=cold_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_adopt_new.returncode, 0, p_adopt_new.stderr)
            d_adopt_new = json.loads(p_adopt_new.stdout)
            self.assertEqual(d_adopt_new["status"], "新记")
            self.assertTrue(d_adopt_new["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_adopt_new["wakeup"]["scheduler"]["model"], "cold-sched")
            self.assertEqual(d_adopt_new["wakeup"]["patrol"]["model"], "cold-patrol")

            p_adopt_dup = _run_cli(
                ["sync", "--adopt-log", "--issue", iss],
                cwd=cold_partner,
                loop_home=cold_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_adopt_dup.returncode, 0, p_adopt_dup.stderr)
            d_adopt_dup = json.loads(p_adopt_dup.stdout)
            self.assertEqual(d_adopt_dup["status"], "已存在")
            self.assertTrue(d_adopt_dup["wakeup"]["scheduler"]["needed"])
            self.assertEqual(d_adopt_dup["wakeup"]["scheduler"]["model"], "cold-sched")

    def test_loop_help_reuses_layered_config_without_secondary_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home, partner_dir, _, cfg_path, store_path = self._setup_env(
                root,
                models_yaml="models:\n  stage: s-only\n  scheduler: help-sched\n",
            )
            parser = loop_cli.build_parser()
            args = parser.parse_args(
                ["--config", str(cfg_path), "--store", str(store_path), "help", "--skill", "how", "--json"]
            )
            env = {**os.environ, "XXN_LOOP_HOME": str(loop_home)}
            from xxn_lite_loop import loop_help as lh_mod

            real_resolve = lh_mod.resolve_layered_config
            with mock.patch.object(lh_mod, "resolve_layered_config", wraps=real_resolve) as spy:
                rc, payload = run_help(args, env=env, cwd=partner_dir)
            self.assertEqual(rc, 0)
            self.assertEqual(spy.call_count, 1, "loop help must reuse resolved layered config without extra reads")
            self.assertEqual(payload["wakeup"]["scheduler"]["model"], "help-sched")
            self.assertIsNone(payload["wakeup"]["patrol"]["model"])
            self.assertFalse(payload["wakeup"]["scheduler"]["needed"])
            self.assertFalse(payload["wakeup"]["patrol"]["needed"])

    def test_cross_repo_help_with_unregistered_repo_dir_keeps_registered_main_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            loop_home = root / ".xxn-loop"
            loop_home.mkdir()
            repo_a = root / "repo-A"
            repo_b = root / "repo-B"
            for repo_dir, slug in ((repo_a, "team/A"), (repo_b, "team/B")):
                repo_dir.mkdir()
                _git(repo_dir, "init", "-b", "main")
                _git(repo_dir, "remote", "add", "origin", f"https://github.com/{slug}.git")
            cfg_path = root / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {"owner": OWNER, "repos": ["team/A"], "repo_dirs": {"team/A": str(repo_a)}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            store_path = root / "store.json"
            FakeForge(store_path).save()

            intake_f = root / "intake.md"
            intake_f.write_text("---\nsource: 用户\n---\n跨仓探针\n", encoding="utf-8")
            p_new = _run_cli(
                ["new", "--repo", "team/A", "--title", "跨仓目录回归", "--file", str(intake_f)],
                cwd=repo_a,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_new.returncode, 0, p_new.stderr)
            iss = json.loads(p_new.stdout)["issue"]
            plan_f = root / "plan.md"
            plan_f.write_text(
                "---\nversion: 1\ntier: 定型\nstages:\n  - id: '3.1'\n    name: 实施\n    task: 实施\n    done_when: [完成]\n"
                "gates:\n  进入阶段交付: 停\nconfirm:\n  确认开工: 开\n  合并进基线: 关\nretro: false\n---\n计划\n",
                encoding="utf-8",
            )
            self.assertEqual(
                _run_cli(
                    ["record", "plan", "--issue", iss, "--file", str(plan_f), "--json"],
                    cwd=repo_a,
                    loop_home=loop_home,
                    config_path=cfg_path,
                    store_path=store_path,
                ).returncode,
                0,
            )
            run_f = root / "run.md"
            run_f.write_text("---\nstate: on\n---\n开始\n", encoding="utf-8")
            self.assertEqual(
                _run_cli(
                    ["record", "run", "--issue", iss, "--file", str(run_f), "--json"],
                    cwd=repo_a,
                    loop_home=loop_home,
                    config_path=cfg_path,
                    store_path=store_path,
                ).returncode,
                0,
            )

            # Querying unregistered repo_b from registered repo_a MUST keep run_dir on repo_a!
            p_help_a = _run_cli(
                ["help", "--repo-dir", str(repo_b), "--json"],
                cwd=repo_a,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_help_a.returncode, 0, p_help_a.stderr)
            d_help_a = json.loads(p_help_a.stdout)
            self.assertTrue(d_help_a["wakeup"]["scheduler"]["needed"])
            run_dir = Path(d_help_a["wakeup"]["scheduler"]["run_dir"]).resolve()
            self.assertEqual(run_dir, repo_a.resolve())

            # Querying unregistered repo_b from an unrelated directory ALSO resolves to registered repo_a!
            other_dir = root / "unrelated"
            other_dir.mkdir()
            p_help_u = _run_cli(
                ["help", "--repo-dir", str(repo_b), "--json"],
                cwd=other_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_help_u.returncode, 0, p_help_u.stderr)
            d_help_u = json.loads(p_help_u.stdout)
            self.assertEqual(Path(d_help_u["wakeup"]["scheduler"]["run_dir"]).resolve(), repo_a.resolve())

            # Scheduler action MUST succeed when executed in the returned run_dir
            p_nx = _run_cli(
                ["next", "--issue", iss, "--json"],
                cwd=run_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_nx.returncode, 0, p_nx.stderr)
            act = json.loads(p_nx.stdout)["actions"][0]
            p_act = _run_cli(
                ["record", "bell", "--action", act["key"], "--json"],
                cwd=run_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_act.returncode, 0, p_act.stderr)

    def test_legacy_partner_missing_sibling_never_falls_back_to_partner_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            loop_home = root / ".xxn-loop"
            partner_dir = loop_home / "roles" / "搭档"
            sched_dir = loop_home / "roles" / "调度"
            patrol_dir = loop_home / "roles" / "巡检"
            partner_dir.mkdir(parents=True)

            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}, ensure_ascii=False), encoding="utf-8")
            store_path = root / "store.json"
            FakeForge(store_path).save()

            intake_f = root / "intake.md"
            intake_f.write_text("---\nsource: 用户\n---\n缺同级目录回归\n", encoding="utf-8")
            p_new = _run_cli(
                ["new", "--repo", REPO, "--title", "缺同级目录", "--file", str(intake_f)],
                cwd=partner_dir,
                loop_home=loop_home,
                config_path=cfg_path,
                store_path=store_path,
            )
            self.assertEqual(p_new.returncode, 0, p_new.stderr)
            d_new = json.loads(p_new.stdout)
            self.assertEqual(Path(d_new["wakeup"]["scheduler"]["run_dir"]), sched_dir)
            self.assertEqual(Path(d_new["wakeup"]["patrol"]["run_dir"]), patrol_dir)
            self.assertNotEqual(Path(d_new["wakeup"]["scheduler"]["run_dir"]).resolve(), partner_dir.resolve())
            self.assertFalse(sched_dir.exists(), "wakeup resolution must remain strictly read-only (no mkdir)")
            self.assertFalse(patrol_dir.exists(), "wakeup resolution must remain strictly read-only (no mkdir)")

            # When a registered main checkout exists in config, prefer that existing legal directory
            main_repo = root / "demo-main"
            main_repo.mkdir()
            _git(main_repo, "init", "-b", "main")
            _git(main_repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
            cfg_with_repo = {
                "owner": OWNER,
                "repos": [REPO],
                "repo_dirs": {REPO: str(main_repo)},
                "_repos_source": "explicit",
            }
            self.assertEqual(
                Path(resolve_wakeup_run_dir("scheduler", config=cfg_with_repo, cwd=partner_dir)).resolve(),
                main_repo.resolve(),
            )
            self.assertEqual(
                Path(resolve_wakeup_run_dir("patrol", config=cfg_with_repo, cwd=partner_dir)).resolve(),
                main_repo.resolve(),
            )

    def test_retro_method_and_agents_md_comply_with_d5_and_contract_18(self) -> None:
        retro_text = (METHODS_REPO_DIR / "retro.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(retro_text.splitlines()), 80)
        self.assertIn("retro-notes.md", retro_text)
        self.assertEqual(check_no_host_or_model_binding(retro_text, label="methods/retro.md"), [])

        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("日常 PR 推进节奏", agents_text)
        self.assertEqual(check_no_host_or_model_binding(agents_text, label="AGENTS.md"), [])

    def test_te7_wakeup_first_message_requires_bundle_and_has_zero_path_leaks(self) -> None:
        from xxn_lite_loop.remote_path_guard import assert_no_remote_local_path_leaks

        six_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
        seven_fields = six_fields | {"model_candidates"}
        local_cwd = "/Users/alice/workspace/secret-demo"

        w_single = build_wakeup_signals(
            models={"scheduler": "sched-m", "patrol": "pat-m"},
            cwd=local_cwd,
            scheduler_needed=True,
            patrol_needed=True,
            issue_ref=f"{REPO}#7",
            record_key="plan:v1",
        )
        w_pool = build_wakeup_signals(
            models={
                "scheduler": [{"model": "sched-1", "use": "多仓"}, {"model": "sched-2"}],
                "patrol": [{"model": "pat-1"}, {"model": "pat-2", "use": "深查"}],
            },
            cwd=local_cwd,
            scheduler_needed=True,
            patrol_needed=True,
            issue_ref=f"{REPO}#7",
            record_key="plan:v1",
        )

        for label, payload, expected_keys in (
            ("single", w_single, six_fields),
            ("pool", w_pool, seven_fields),
        ):
            with self.subTest(mode=label):
                for role in ("scheduler", "patrol"):
                    sig = payload[role]
                    self.assertEqual(set(sig.keys()), expected_keys)
                    self.assertEqual(sig["run_dir"], local_cwd)
                    msg = sig["first_message"]
                    if role == "scheduler":
                        for clause in ("全仓", "idle=true", "复查", "0 条状态变更", "待用户确认项无变化", "静默退场", "单次结构化业务汇总"):
                            self.assertIn(clause, msg)
                    self.assertIn(f"`loop help --method {role} --bundle`", msg)
                    self.assertIn(f"`loop help --method {role}`", msg)
                    self.assertIn("规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。", msg)
                    self.assertNotIn("可选读", msg)
                    self.assertNotIn("按需读取", msg)
                    self.assertNotIn(local_cwd, msg)
                    assert_no_remote_local_path_leaks(msg, context=f"wakeup-{label}-{role}")
                    self.assertEqual(check_no_host_or_model_binding(msg, label=f"wakeup-{label}-{role}"), [])


if __name__ == "__main__":
    unittest.main()
