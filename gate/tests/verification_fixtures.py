"""Isolated ledger, CLI and read-only checks for the verification scenarios."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gate.scenarios.r5_scenarios import _open_stage31
from gate.scenarios.run_scenarios import (
    REPO, ROLE_PARTNER, Harness, InProcessCliRunner, _plan_md, _receipt_done_md,
)
from gate.tests.fs_fixtures import snapshot_bytes

STAGES = [("3.1", "扫码"), ("4", "验证"), ("5", "上线")]
EXTRA = [STAGES[0], ("3.2", "返工"), *STAGES[1:]]
FIXTURE = "无业务影响|测试|只改夹具路径，入口、断言和产物不变|执行夹具单测核对输出"


def plan(stages=EXTRA, redo=(), version=2):
    return _plan_md(version, stages, redo=list(redo), retro=False, confirm={"确认开工": "关"},
                    gates={"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"})


def workdir(brief):
    wd = brief["workdir"]
    if isinstance(wd, dict):
        return wd.get(REPO) or next(iter(wd.values()))
    return wd


def report(md, rows):
    return md.replace("checks:\n", "checks:\n" + "".join(
        f'  - {{id: {cid}, ok: true, evidence: "{proof}"}}\n' for cid, proof in rows.items()))


class VerificationFixture(unittest.TestCase):
    def start(self):
        self.h = Harness(Path(self.enterContext(tempfile.TemporaryDirectory())), "history",
                         cli_worker=InProcessCliRunner())
        self.issue, first = _open_stage31(self.h, "返工复验", stages=STAGES, retro=False)
        self.a = self.land(first)
        self.verify = self.open()
        self.submit(self.verify, _receipt_done_md("通过"))

    def open(self):
        return self.h.drain_auto_open(self.issue)

    def submit(self, brief, md, **kwargs):
        return self.h.submit_receipt(brief["fq_key"], md, workdir=workdir(brief), **kwargs)

    def land(self, brief, impact=None):
        ua = brief["key"].removeprefix("brief:")
        unit, n = ua.split("#")
        md = _receipt_done_md()
        if impact:
            self.assertIn("impact", [c["id"] for c in self.h.scope_checks[brief["fq_key"]]])
            md = report(md, {"impact": impact})
        self.submit(brief, md)
        self.h.drain_merge_auto_confirm(self.issue, unit, attempt=int(n))
        return self.data()["merged_prs"][ua]["baseline_tip_sha"]

    def data(self):
        return self.h.issue_data(self.issue)

    def replan(self, *args, **kwargs):
        self.h.record("plan", self.issue, plan(*args, **kwargs), cwd_role=ROLE_PARTNER)

    def preview(self, draft=None, *options):
        args = [sys.executable, "-m", "xxn_lite_loop", "--config", str(self.h.config),
                "--store", str(self.h.store), "desktop", "verification-preview",
                "--schema", "desktop.v1", "--json", "--issue", self.issue, *options]
        if draft is not None:
            args.append("--plan-stdin")

        def snapshot():
            return {p: snapshot_bytes(p) for p in (self.h.config, self.h.store, *self.h.loop_home.rglob("*"))
                    if p.is_file()}
        before = snapshot()
        proc = subprocess.run(args, input=draft or "", capture_output=True, text=True, encoding="utf-8",
                              env=dict(os.environ, XXN_LOOP_HOME=str(self.h.loop_home), PYTHONUTF8="1"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(snapshot(), before)
        return json.loads(proc.stdout)

    def reject(self, brief, md):
        before = self.data()["comments"]
        offline = self.h.cli("template", "receipt", "--validate", "--brief", brief["fq_key"], "--file",
                             str(self.h.write_md("receipt", md)), cwd_role=workdir(brief), expect_ok=False)
        self.assertEqual(offline.returncode, 1, offline)
        rejected = self.submit(brief, md, expect_ok=False)
        self.assertEqual(rejected.returncode, 1, rejected)
        self.assertEqual(self.data()["comments"], before)
