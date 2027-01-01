"""Exercise the first order in a foreign checkout with only init-generated configuration."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gate.cli_worker import RotatingCliWorker
from gate.scenarios.run_scenarios import FULL_DESIGN_MD, REPO, _receipt_done_md, _receipt_fix_md
from xxn_lite_loop.engine import default_baseline_branch, fold_issue
from xxn_lite_loop.store import FakeForge

PROJECT = "acme/orders-service"
DESIGN = FULL_DESIGN_MD.replace(REPO, PROJECT).replace("盘点", "订单")
PASS = {"round": 1, "pass": True, "blocking": 0, "summary": "独立验证通过"}


class ExternalFirstOrder(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / PROJECT
        self.repo.mkdir(parents=True)
        self.home = self.root / "loop-home"
        self.scheduler = self.home / "roles" / "调度"
        self.store = self.root / "forge.json"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("XXN_LOOP_", "LOOP_"))}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), XXN_LOOP_HOME=str(self.home),
                        PYTHONUTF8="1", GIT_CONFIG_NOSYSTEM="1")
        self.worker = self.enterContext(RotatingCliWorker(env=self.env))
        self.platform = []

    def cli(self, *args, cwd=None, rc=0):
        directory = cwd or self.repo
        directory.mkdir(parents=True, exist_ok=True)
        result = self.worker.run([*self.platform, *args], cwd=directory, env=self.env)
        self.assertEqual(result.returncode, rc, (args, result.stdout, result.stderr))
        return result.stderr if rc else result.stdout

    def write(self, name, body):
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    def record(self, kind, **fields):
        text = "---\n" + json.dumps(fields, ensure_ascii=False) + "\n---\n订单导出"
        self.cli("record", kind, "--issue", self.ref, "--file", self.write("record.md", text))

    def ledger(self):
        return fold_issue(FakeForge(self.store).get_issue(self.ref), "alice").by_key

    def action(self, expected):
        confirmed = set()
        while True:
            out = json.loads(self.cli("next", "--issue", self.ref, "--json", cwd=self.scheduler))
            self.assertEqual(len(out["actions"]), 1, out)
            action = out["actions"][0]
            if action["type"] != "记确认（自动通过）":
                self.assertEqual(action["type"], expected, action)
                return action
            self.assertNotIn(action["key"], confirmed)
            confirmed.add(action["key"])
            self.cli("record", "confirm", "--action", action["key"], cwd=self.scheduler)

    def ask(self, key):
        action = self.action("记待您确认并敲搭档")
        self.assertEqual(action["ask_key"], self.ref + ":" + key)
        self.cli("record", "ask", "--action", action["key"], cwd=self.scheduler)
        return self.ledger()[key]

    def deliver(self, unit, report, *, head=None):
        action = self.action("开会话")
        brief = json.loads(self.cli("brief", "--action", action["key"], cwd=self.scheduler))
        self.assertEqual(brief["key"], "brief:" + unit)
        if head:
            FakeForge(self.store).set_pr(self.ref, unit, pr_id=PROJECT + ("#10" if unit == "3.1#1" else "#11"),
                                         branch=brief["branch"], base_branch=self.branch, head=head,
                                         required_ci={"orders": "pass"})
        work = self.home / "work" / "acme+orders-service-1" / unit / "acme+orders-service"
        self.cli("receipt", "--brief", brief["fq_key"], "--file", self.write("receipt.md", report), cwd=work)
        self.cli("stop", "--action", self.action("结束会话")["key"], cwd=self.scheduler)
        if head:
            outcome = self.cli("merge", "--action", self.action("合进基线")["key"], cwd=self.scheduler)
            self.assertTrue(json.loads(outcome)["merged"], outcome)

    def test_zero_preferences_through_close(self):
        (self.repo / "pom.xml").write_text("<project/>", encoding="utf-8")
        (self.repo / "AGENTS.md").write_text("SEC-1 订单导出必须脱敏。", encoding="utf-8")
        for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", f"https://github.com/{PROJECT}.git")):
            subprocess.run(["git", *args], env=self.env, cwd=self.repo, check=True)
        subprocess.run([sys.executable, "-m", "xxn_lite_loop.installer", "--offline", "--json"],
                       cwd=self.repo, env=self.env, capture_output=True, check=True)
        self.assertTrue((self.root / ".agents/skills/xxn-lite-loop/SKILL.md").is_file())
        self.assertTrue((self.home / "hooks/loop-guard.sh").is_file())
        doctor = json.loads(self.cli("doctor", "--json"))
        self.assertTrue(doctor["ok"], doctor)
        options = ["--forge=github", "--host=github.com", "--owner=alice", "--mode=single",
                   "--allow-no-ci=no", "--allow-mainline-merge=yes", "--verify-cmd=", "--merge-method=squash"]
        argv = json.loads(self.cli("init", *options, "--dry-run", "--json"))["confirm_argv"]
        self.cli(*argv[1:], "--json")
        config = self.home / ".loop-config.json"
        registered = config.read_bytes()
        self.platform = ["--forge=fake", "--store", str(self.store), "--config", str(config)]
        anchor, delivery, main, repair = (c * 40 for c in "abcd")
        forge = FakeForge(self.store)
        forge._ensure_repo(PROJECT).update(default_branch="main", branch_heads={"main": anchor},
                                           mainline_enforced=True, mainline_pr_required_ci={"orders": "pass"},
                                           ancestry={anchor: [], delivery: [anchor]})
        forge.save()
        self.ref = json.loads(self.cli("new", "--repo", PROJECT, "--title", "订单导出",
                                       "--file", self.write("order.md", DESIGN)))["issue"]
        self.branch = default_baseline_branch(FakeForge(self.store).get_issue(self.ref))
        self.record("plan", version=1, tier="定型", stages=[
            dict(id=unit, name=name, task=name, done_when=["C1: 验证通过"])
            for unit, name in (("2", "需求规划"), ("3.1", "订单脱敏"), ("4", "环境验证"), ("5", "上线准备"))
        ])
        plan = self.ledger()["plan:v1"]
        self.assertEqual((plan["review_limit"], plan["retro"]), (2, False))
        self.record("run", state="on")
        self.deliver("2#1", _receipt_done_md(design={"body": DESIGN}))
        design = self.ask("ask:需求设计:2#1")
        self.record("confirm", refs=[design["key"]], decision="同意")
        reviews = [
            {"round": 1, "pass": False, "blocking": 1, "summary": "未脱敏",
             "blocking_items": [{"anchor": "SEC-1", "trigger_surface": "public_cli_or_api",
                                 "scope_origin": "r1_initial"}]},
            {**PASS, "round": 2},
        ]
        self.deliver("3.1#1", _receipt_done_md(reviews=reviews), head=delivery)
        self.assertEqual(self.ledger()["review:3.1#1-r1"]["blocking_items"][0]["anchor"], "SEC-1")
        entry = self.ask("ask:入口:4:p0:r1")
        self.record("confirm", refs=[entry["key"]], decision="同意")
        problem = dict(pid="P1", triage="修", state="待修", baseline=delivery, body="导出超时")
        self.deliver("4#1", _receipt_done_md("有问题", problems=[problem], failed_evidence="导出超时").replace(
            "checks:\n", 'checks:\n  - {id: TE-1, ok: false, evidence: "导出超时"}\n'
                         '  - {id: TE-2, ok: true, evidence: "实跑|%s|脱敏通过"}\n' % delivery))

        forge.reload()
        project = forge.data["repos"][PROJECT]
        self.assertEqual(project["branch_heads"][self.branch], delivery)
        project["branch_heads"]["main"] = main
        project["ancestry"].update({main: [anchor], repair: [delivery, main]})
        forge.save()
        self.deliver("3.修-B1#1", _receipt_fix_md({"P1": "修好"}, reviews=[PASS]).replace(
            "checks:\n", 'checks:\n  - {id: impact, ok: true, evidence: "核心|涉及导出主链路"}\n'), head=repair)
        forge.reload()
        project = forge.data["repos"][PROJECT]
        tip = project["branch_heads"][self.branch]
        self.assertEqual(project["ancestry"][tip], [delivery, repair])
        self.assertEqual(forge.get_pr(self.ref, "3.修-B1#1")["merge_method"], "merge")
        self.deliver("4#2", _receipt_done_md("通过", problems=[dict(problem, state="已复测", baseline=tip)]).replace(
            "checks:\n", 'checks:\n  - {id: TE-1, ok: true, evidence: "实跑|%s|导出通过"}\n'
                         '  - {id: TE-2, ok: true, evidence: "实跑|%s|脱敏通过"}\n' % (tip, tip)))
        self.deliver("5#1", _receipt_done_md())
        ask = self.ask("ask:合并主分支:5#1")
        targets = {PROJECT: {"head": tip, "base_branch": "main"}}
        self.assertEqual(ask["targets"], targets)
        merge = ["merge", "--mainline", "--issue", self.ref, "--repo", PROJECT, "--json"]
        before = self.store.read_bytes()
        self.assertIn("缺少当前有效路线下的最新有效人工确认", self.cli(*merge, rc=1))
        self.assertEqual(self.store.read_bytes(), before)
        self.record("confirm", refs=[ask["key"]], decision="同意", delegate_merge=True, targets=targets)
        merged = json.loads(self.cli(*merge))
        self.assertTrue(merged["merged"] and merged["delegated"], merged)
        self.assertEqual((merged["head"], merged["merge_method"]), (tip, "squash"))
        self.cli("close", "--issue", self.ref, "--result", "完成", "--reason", "订单验收通过", "--all-steps")
        forge.reload()
        self.assertEqual(forge.get_issue(self.ref)["state"], "closed")
        self.assertEqual(forge.data["repos"][PROJECT]["branch_heads"]["main"], merged["landed_sha"])
        self.assertEqual(config.read_bytes(), registered)
        self.assertFalse(list(self.root.rglob("preferences.yaml")))
