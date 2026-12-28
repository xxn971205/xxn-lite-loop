"""Unit & fault-injection tests for D4-A revised `loop receipt` resume, write-log-derived
in-flight sub-comments, strict design->body->receipt ordering, and residual intent protection."""

from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    comment_semantic_hash,
    derive_write_log_inflight,
    reconcile_issue_write_log,
)

DESIGN_V1_MD = """# 测试设计 v1

## 需求目标
建立初始设计基线。

## 范围
### 做
- 基础回执写入

### 不做
- 本地四态意图文件

## 验收标准
- AC-1 基础回执收敛

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 基线 | 写入初始设计 | 对账通过 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 基线实现 | 单测通过 | o/r |

## 涉及仓库
- 主仓：o/r
"""

DESIGN_V2_MD = """# 测试设计 v2

## 需求目标
支持基于 write-log 推导的回执原样续写与严格顺序写入。

## 范围
### 做
- 先发设计评论再改正文最后发终结回执

### 不做
- 保留本地 receipt-intents 断点文件

## 验收标准
- AC-1 任意写入点中断后 next/patrol/原样续写收敛

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 续写 | 各写入点故障注入 | 零重复且不误报 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 续写实现 | 单测全绿 | o/r |

## 涉及仓库
- 主仓：o/r
"""


class TestReceiptResumeD4A(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config: dict[str, Any] = {"owner": "alice", "repos": ["o/r"]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)
        self.wl_path = self.home / "write-log.jsonl"
        self.wl = JsonlWriteLogStore(self.wl_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        patch_forge: Callable[[FakeForge, ExitStack], None] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        env_patch = {"XXN_LOOP_HOST_WAKEUP_CMD": "", "XXN_LOOP_HOME": str(self.home), **(extra_env or {})}
        try:
            os.chdir(cwd)
            with ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, env_patch))
                stack.enter_context(redirect_stdout(out_buf))
                stack.enter_context(redirect_stderr(err_buf))
                if patch_forge is not None:
                    def _factory(path: str) -> FakeForge:
                        live = FakeForge(path)
                        patch_forge(live, stack)
                        return live

                    stack.enter_context(mock.patch("xxn_lite_loop.store.FakeForge", side_effect=_factory))
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _work_dir_for(self, raw_wd: str) -> Path:
        if raw_wd.startswith("~/.xxn-loop"):
            wd = self.home / raw_wd[len("~/.xxn-loop") :].lstrip("/")
        else:
            wd = Path(raw_wd)
        wd.mkdir(parents=True, exist_ok=True)
        return wd

    def _setup_session(
        self,
        *,
        title: str,
        stages: list[tuple[str, str]],
        with_initial_design: bool = False,
        retro: bool = False,
    ) -> tuple[str, dict[str, Any], Path]:
        partner = self.home / "roles" / "搭档"
        sched = self.home / "roles" / "调度"
        intake_file = self.root / f"intake_{abs(hash(title))}.md"
        intake_file.write_text(f"# 原始需求\n{title}\n", encoding="utf-8")
        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", "o/r", "--title", title, "--file", str(intake_file)], cwd=partner
        )
        self.assertEqual(rc_new, 0, err_new)
        ref = json.loads(out_new)["issue"]
        if with_initial_design:
            d1 = self.root / f"d1_{ref.replace('/', '_').replace('#', '_')}.md"
            d1.write_text(DESIGN_V1_MD, encoding="utf-8")
            rc_d, _, err_d = self._run_cli(["design", "--issue", ref, "--file", str(d1)], cwd=partner)
            self.assertEqual(rc_d, 0, err_d)

        stage_lines = []
        for sid, sname in stages:
            stage_lines.extend([
                f'  - id: "{sid}"',
                f'    name: "{sname}"',
                f'    task: "完成{sname}"',
                "    done_when:",
                '      - "C1 完成"',
            ])
        plan_file = self.root / f"plan_{ref.replace('/', '_').replace('#', '_')}.md"
        plan_file.write_text(
            "---\n"
            "version: 1\n"
            "tier: 定型\n"
            f"retro: {'true' if retro else 'false'}\n"
            "gates:\n"
            "  进入需求规划: 自动\n"
            "  进入阶段交付: 自动\n"
            "confirm:\n"
            "  承接: 关\n"
            "  需求设计: 关\n"
            "  测试期望: 关\n"
            "  确认开工: 关\n"
            "  合并进基线: 关\n"
            "stages:\n"
            + "\n".join(stage_lines)
            + "\n---\n规划 v1\n",
            encoding="utf-8",
        )
        rc_p, _, err_p = self._run_cli(["record", "plan", "--issue", ref, "--file", str(plan_file)], cwd=partner)
        self.assertEqual(rc_p, 0, err_p)
        run_file = self.root / f"run_{ref.replace('/', '_').replace('#', '_')}.md"
        run_file.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
        rc_r, _, err_r = self._run_cli(["record", "run", "--issue", ref, "--file", str(run_file)], cwd=partner)
        self.assertEqual(rc_r, 0, err_r)

        brief_info: dict[str, Any] | None = None
        for _ in range(6):
            rc_n, out_n, err_n = self._run_cli(["next", "--issue", ref, "--json"], cwd=sched)
            self.assertEqual(rc_n, 0, err_n)
            nx = json.loads(out_n)
            open_act = next((a for a in nx["actions"] if a["type"] == "开会话"), None)
            if open_act is not None:
                rc_b, out_b, err_b = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
                self.assertEqual(rc_b, 0, err_b)
                brief_info = json.loads(out_b)
                break
            confirm_act = next((a for a in nx["actions"] if a["type"] == "记确认（自动通过）"), None)
            self.assertIsNotNone(confirm_act, nx)
            assert confirm_act is not None
            rc_c, _, err_c = self._run_cli(["record", "confirm", "--action", confirm_act["key"]], cwd=sched)
            self.assertEqual(rc_c, 0, err_c)
        assert brief_info is not None
        self.assertNotIn("workdir", brief_info)
        self.forge.reload()
        self.forge.set_session(brief_info["fq_key"], state="running")
        repo_part, num_part = ref.rsplit("#", 1)
        unit_att = brief_info["key"].removeprefix("brief:")
        unit_part, att_part = unit_att.rsplit("#", 1)
        legacy_wd = self.home / "work" / f"{repo_part.replace('/', '+')}-{num_part}" / f"{unit_part.replace(':', '+')}#{att_part}" / repo_part.replace("/", "+")
        return ref, brief_info, self._work_dir_for(str(legacy_wd))

    def _assert_next_waits_cleanly(self, ref: str, fq_brief: str) -> None:
        rc_n, out_n, err_n = self._run_cli(["next", "--issue", ref, "--json"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_n, 0, err_n)
        nx = json.loads(out_n)
        self.assertEqual(nx["actions"], [], f"Expected no stop/corrupt actions while in-flight, got {nx}")
        self.assertTrue(any(w.get("on") == "会话" and w.get("ref") == fq_brief for w in nx["waiting"]), nx)

    def _assert_patrol_and_reconcile_clean(self, ref: str) -> None:
        rc_p, out_p, err_p = self._run_cli(["patrol", "--issue", ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_p, 0, err_p)
        pat = json.loads(out_p)
        self.assertEqual(pat["findings"], [], f"Expected 0 patrol findings while in-flight, got {pat}")
        self.forge.reload()
        rep = reconcile_issue(
            self.forge.get_issue(ref), "alice", write_log=self.wl, forge=self.forge, config=self.config, check_body=True
        )
        self.assertTrue(rep.ok, rep.mismatches)

    def _install_lock_probe(self) -> Path:
        capture = self.root / "hook input"
        script = self.root / "hook script.py"
        script.write_text(
            "import json, pathlib, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from xxn_lite_loop.write_log import issue_lock\n"
            "data = sys.stdin.buffer.read()\n"
            "with issue_lock(json.loads(data)['issue'], timeout_seconds=0.3):\n"
            "    pathlib.Path(sys.argv[2]).write_bytes(data)\n",
            encoding="utf-8",
        )
        cmd = [sys.executable, str(script), str(SRC_DIR), str(capture)]
        self.config_path.write_text(json.dumps({**self.config, "host_wakeup_cmd": cmd}), encoding="utf-8")
        return capture

    def test_handoff_hook_receipt_and_ruling(self) -> None:
        for as_json, late in [(False, False), (True, False), (True, True), (False, True)]:
            with self.subTest(as_json=as_json, late=late):
                ref, brief, wd = self._setup_session(title="Handoff", stages=[("1", "承接")])
                capture = self._install_lock_probe()
                receipt = wd / "receipt.md"
                receipt.write_text(
                    "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - {id: C1, ok: false, evidence: 缺少依据}\n---\n待裁决\n",
                    encoding="utf-8",
                )
                sched = self.home / "roles" / "调度"

                def submit(event: str, fq: str, path: Path, *, delayed: bool) -> None:
                    capture.unlink(missing_ok=True)
                    if delayed:
                        self.forge.reload()
                        self.forge.update_issue(ref, state="closed")
                    args = [event, "--brief", fq, "--file", str(path)]
                    rc, out, err = self._run_cli(
                        args + (["--json"] if as_json else []), cwd=path.parent,
                        extra_env={"XXN_LOOP_HOST_WAKEUP_CMD": "  "},
                    )
                    self.assertEqual(rc, 0, err)
                    self.assertEqual(capture.exists(), not delayed, err)
                    if not delayed:
                        msg = json.loads(capture.read_bytes())
                        self.assertEqual((msg["v"], msg["op"], msg["event"], msg["issue"]), (1, "wakeup", event, ref))
                        self.assertEqual(msg["brief_key"], fq.split(":", 1)[1])
                        self.assertEqual(Path(msg["wakeup"]["scheduler"]["run_dir"]).resolve(), sched.resolve())
                    if not as_json:
                        self.assertRegex(out, r"^\S+\t新记\n$")
                        return
                    payload = json.loads(out)
                    self.assertEqual(check_no_host_or_model_binding(out), [])
                    self.assertIs(payload["late"], delayed)
                    self.assertIs(payload["wakeup"]["scheduler"]["needed"], not delayed)
                    self.assertIs(payload["wakeup"]["patrol"]["needed"], False)
                    if not delayed:
                        self.assertEqual(msg["wakeup"], payload["wakeup"])
                        self.assertEqual((msg["record_key"], msg["url"]), (payload["key"], payload["url"]))

                submit("receipt", brief["fq_key"], receipt, delayed=False)
                for action, command in (("结束会话", "stop"), ("开会话", "brief")):
                    rc, out, err = self._run_cli(["next", "--issue", ref, "--json"], cwd=sched)
                    self.assertEqual(rc, 0, err)
                    key = next(a["key"] for a in json.loads(out)["actions"] if a["type"] == action)
                    rc, out, err = self._run_cli([command, "--action", key], cwd=sched)
                    self.assertEqual(rc, 0, err)
                ruling = json.loads(out)
                path = wd.parents[1] / ruling["key"].removeprefix("brief:").replace(":", "+") / "o+r" / "ruling.md"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("---\noutcome: 返工\ninstructions: 重新整理\n---\n裁决说明\n", encoding="utf-8")
                submit("ruling", ruling["fq_key"], path, delayed=late)

    def test_split_receipt_and_late_output_with_hook_failure(self) -> None:
        for as_json, late in [(False, False), (True, False), (True, True), (False, True)]:
            with self.subTest(as_json=as_json, late=late):
                ref, brief, wd = self._setup_session(title="Split", stages=[("2", "设计")], with_initial_design=True)
                if late:
                    self.forge.update_issue(ref, state="closed")
                design = wd / "design.md"
                design.write_text(DESIGN_V2_MD + "\n## 风险与待定问题\n" + "待验证的风险说明。" * 150, encoding="utf-8")
                rf = wd / "receipt.md"
                rf.write_text("---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: ok}\n---\n设计\n", encoding="utf-8")
                args = ["receipt", "--brief", brief["fq_key"], "--file", str(rf), "--design-file", str(design),
                        "--max-chars", str(len(DESIGN_V2_MD) + 260), "--detail-link", "docs/detail.md",
                        "--companion-out", str(wd / "detail.md")]
                rc, out, err = self._run_cli(args + (["--json"] if as_json else []), cwd=wd,
                                              extra_env={"XXN_LOOP_HOST_WAKEUP_CMD": "absent-private-cmd-282"})
                self.assertEqual(rc, 0, err)
                self.assertNotIn("absent-private-cmd-282", out + err)
                self.assertEqual("WARNING:" in err, not late)
                if as_json:
                    payload = json.loads(out)
                    self.assertEqual("oversized_split" in payload, not late)
                    self.assertEqual("wakeup_warning" in payload, not late)
                    self.assertIs(payload["wakeup"]["scheduler"]["needed"], not late)
                    self.assertFalse(payload["wakeup"]["patrol"]["needed"])
                    self.assertEqual(check_no_host_or_model_binding(out), [])
                elif late:
                    self.assertRegex(out, r"^\S+\t新记\n$")
                else:
                    self.assertEqual(set(json.loads(out)), {"url", "status", "oversized_split"})

    def test_review_time_resume_and_pure_backfill(self) -> None:
        ref, brief, wd = self._setup_session(title="ReviewTime", stages=[("3.1", "交付")], with_initial_design=True)
        rf = wd / "receipt.md"
        args = ["receipt", "--brief", brief["fq_key"], "--file", str(rf), "--json"]
        start = next(rec["at"] for c in self.forge.get_issue(ref)["comments"]
                     if (rec := parse_comment_record(c)) and rec["kind"] == "brief")
        stamp = datetime.fromisoformat(start)
        times = [(stamp + timedelta(seconds=i)).isoformat() for i in range(5)]
        original = (
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: false\n    blocking: 1\n"
            f"    at: '{times[1]}'\n"
            "    blocking_items:\n      - {anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}\n"
            f"  - round: 2\n    pass: true\n    blocking: 0\n    completed_at: '{times[3]}'\n"
            "checks:\n  - {id: C1, ok: true, evidence: ok}\n---\n完成\n"
        )
        rf.write_text(original, encoding="utf-8")
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref, match_key="review:3.1#1-r2")
        with mock.patch("xxn_lite_loop.receipt_bundle.receipt_bundle_now", return_value=times[4]):
            rc, _, err = self._run_cli(args, cwd=wd)
            self.assertEqual(rc, 3, err)
            for old in (times[1], times[3]):
                rf.write_text(original.replace(old, times[2]), encoding="utf-8")
                rc, _, err = self._run_cli(args, cwd=wd)
                self.assertEqual(rc, 1, err)
            rf.write_text(original, encoding="utf-8")
            rc, out, err = self._run_cli(args, cwd=wd)
            self.assertEqual(rc, 0, err)
        self.forge.reload()
        terminal = next(c for c in self.forge.get_issue(ref)["comments"]
                        if (parse_comment_record(c) or {}).get("kind") == "receipt")
        self._remove_write_log_entry(ref, terminal["id"])
        log_before = self.wl_path.read_bytes()
        with mock.patch("xxn_lite_loop.receipt_bundle.receipt_bundle_now", return_value=(stamp + timedelta(days=1)).isoformat()):
            for changed in (original.replace(times[1], times[2]),
                            original.replace(f"    completed_at: '{times[3]}'\n", "")):
                rf.write_text(changed, encoding="utf-8")
                rc, _, err = self._run_cli(args, cwd=wd)
                self.assertEqual(rc, 1, err)
            rf.write_text(original, encoding="utf-8")
            original_body = terminal["body"]
            self.forge.update_comment(ref, terminal["id"], original_body.replace(times[4], times[2]))
            rc, _, err = self._run_cli(args, cwd=wd)
            self.assertEqual(rc, 1, err)
            self.assertEqual(self.wl_path.read_bytes(), log_before)
            self.forge.update_comment(ref, terminal["id"], original_body)
            rc, out, err = self._run_cli(args, cwd=wd)
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["status"], "已恢复")
            self.assertTrue(json.loads(out)["wakeup"]["scheduler"]["needed"])

    def test_mixed_review_time_resume_and_backfill(self) -> None:
        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted):
                ref, brief, wd = self._setup_session(title="Mixed", stages=[("3.1", "交付")], with_initial_design=True)
                start = next(rec["at"] for c in self.forge.get_issue(ref)["comments"]
                             if (rec := parse_comment_record(c)) and rec["kind"] == "brief")
                t1, t2, t3, retry = [(datetime.fromisoformat(start) + timedelta(seconds=i)).isoformat()
                                     for i in range(1, 5)]
                original = (
                    f"---\nstatus: 完成\nat: '{t3}'\nreviews:\n  - round: 1\n    pass: false\n    blocking: 1\n"
                    "    blocking_items:\n      - {anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}\n"
                    f"  - round: 2\n    pass: true\n    blocking: 0\n    completed_at: '{t2}'\n"
                    "checks:\n  - {id: C1, ok: true, evidence: ok}\n---\n完成\n"
                )
                rf = wd / "receipt.md"
                args = ["receipt", "--brief", brief["fq_key"], "--file", str(rf), "--json"]
                rf.write_text(original, encoding="utf-8")
                if interrupted:
                    self.forge.inject_fault("add_comment", error="network", sent=False,
                                            match_issue=ref, match_key="review:3.1#1-r2")
                with mock.patch("xxn_lite_loop.receipt_bundle.receipt_bundle_now", return_value=t1):
                    rc, _, err = self._run_cli(args, cwd=wd)
                    self.assertEqual(rc, 3 if interrupted else 0, err)
                self.forge.reload()
                before = self.forge.get_issue(ref)["comments"]
                if not interrupted:
                    self._remove_write_log_entry(ref, before[-1]["id"])
                log_before = self.wl_path.read_bytes()
                capture = self._install_lock_probe()
                capture.unlink(missing_ok=True)
                with mock.patch("xxn_lite_loop.receipt_bundle.receipt_bundle_now", return_value=retry):
                    for changed in (original.replace(t2, t3), original.replace(t2, retry),
                                    original.replace("round: 1", f"round: 1\n    at: '{t1}'")):
                        rf.write_text(changed, encoding="utf-8")
                        rc, _, err = self._run_cli(args, cwd=wd)
                        self.assertEqual(rc, 1, err)
                    self.assertFalse(capture.exists())
                    self.assertEqual(self.wl_path.read_bytes(), log_before)
                    rf.write_text(original, encoding="utf-8")
                    rc, out, err = self._run_cli(args, cwd=wd)
                    self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["status"], "新记" if interrupted else "已恢复")
                self.assertTrue(capture.exists(), err)
                self.forge.reload()
                after = self.forge.get_issue(ref)["comments"]
                self.assertEqual(len(after), len(before) + (2 if interrupted else 0))
                self.assertEqual([parse_comment_record(c)["at"] for c in after[-3:]], [t1, t2, t3])

    def test_stage2_every_write_point_interruption_next_patrol_and_verbatim_resume(self) -> None:
        """Stage 2 strict order (design -> body -> receipt): interrupt at every write point and verify
        next, patrol, reconcile, verbatim resume, write-log 3 fields, and R5-H1 freeze."""
        cases = (
            ("before_design_post", "design:v2", None),
            ("before_body_update", None, "update_issue"),
            ("before_terminal_receipt", "receipt:2#1", None),
        )
        for label, comment_key, body_fault in cases:
            with self.subTest(point=label):
                ref, binfo, wd = self._setup_session(
                    title=f"Stage2-{label}", stages=[("2", "需求设计"), ("3.1", "交付")], with_initial_design=True
                )
                d2 = wd / "design_v2.md"
                d2.write_text(DESIGN_V2_MD, encoding="utf-8")
                rf = wd / "receipt.md"
                rf.write_text("---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n阶段 2 完成\n", encoding="utf-8")
                argv = ["receipt", "--brief", binfo["fq_key"], "--file", str(rf), "--design-file", str(d2)]

                self.forge.reload()
                if comment_key is not None:
                    self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref, match_key=comment_key)
                if body_fault is not None:
                    self.forge.inject_fault(body_fault, error="network", sent=False, match_issue=ref)

                rc1, _, err1 = self._run_cli(argv, cwd=wd)
                self.assertEqual(rc1, 3, err1)
                self.assertFalse((self.home / "receipt-intents").exists())

                # Verify strict write order at each interruption point
                self.forge.reload()
                iss_mid = self.forge.get_issue(ref)
                mid_keys = [
                    r["key"]
                    for c in iss_mid["comments"]
                    if isinstance(r := parse_comment_record(c), dict)
                ]
                if label == "before_design_post":
                    self.assertNotIn("design:v2", mid_keys)
                    self.assertEqual(iss_mid["body"], DESIGN_V1_MD)
                elif label == "before_body_update":
                    self.assertIn("design:v2", mid_keys)
                    self.assertEqual(iss_mid["body"], DESIGN_V1_MD)
                else:
                    self.assertIn("design:v2", mid_keys)
                    self.assertEqual(iss_mid["body"], DESIGN_V2_MD)

                self._assert_next_waits_cleanly(ref, binfo["fq_key"])
                self._assert_patrol_and_reconcile_clean(ref)

                rc2, out2, err2 = self._run_cli(argv, cwd=wd)
                self.assertEqual(rc2, 0, err2)
                self.assertIn("\t新记", out2)
                self.assertFalse((self.home / "receipt-intents").exists())

                self.forge.reload()
                final_iss = self.forge.get_issue(ref)
                self.assertEqual(final_iss["body"], DESIGN_V2_MD)
                self.assertEqual(reconcile_issue_write_log(final_iss, "alice", write_log=self.wl), [])

                # Verify write-log preserves all 3 required fields for both design:v2 and receipt:2#1
                entries = self.wl.load_issue_entries(ref)
                for expected_key in ("design:v2", "receipt:2#1"):
                    matched = [e for e in entries.values() if e.get("key") == expected_key]
                    self.assertEqual(len(matched), 1, entries)
                    self.assertIsInstance(matched[0].get("pre_write_max_comment_id"), int)
                    self.assertTrue(isinstance(matched[0].get("semantic_hash"), str) and len(matched[0]["semantic_hash"]) == 64)
                    self.assertEqual(matched[0].get("brief_key"), binfo["fq_key"])

                # R5-H1 freeze: second submit after logged receipt rejects rc=1
                rc3, _, _ = self._run_cli(argv, cwd=wd)
                self.assertEqual(rc3, 1)

    def test_immediate_readback_recovers_within_single_call_without_duplicate(self) -> None:
        ref, binfo, wd = self._setup_session(
            title="ImmediateReadback", stages=[("3.1", "交付")], with_initial_design=True
        )
        rf = wd / "receipt.md"
        rf.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: 评审通过\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n交付完成\n",
            encoding="utf-8",
        )
        self.forge.reload()
        self.forge.inject_fault(
            "add_comment", error="network", sent=True, persist_before_raise=True,
            match_issue=ref, match_key="review:3.1#1-r1",
        )
        self.forge.inject_fault(
            "add_comment", error="rate_limit", sent=True, persist_before_raise=True,
            match_issue=ref, match_key="receipt:3.1#1",
        )
        rc, out, err = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc, 0, err)
        self.assertIn("\t新记", out)
        self.forge.reload()
        self.assertEqual(reconcile_issue_write_log(self.forge.get_issue(ref), "alice", write_log=self.wl), [])

    def test_backfill_only_checks_new_ledger_and_sync_is_strict(self):
        for term in ("OnlyReceipt", "OnlyLedger"):
            with self.subTest(term=term):
                ref, brief, wd = self._setup_session(title="OnlyLedger", stages=[("3.1", "交付")], with_initial_design=True)
                path = wd / "receipt.md"
                path.write_text(
                    "---\nstatus: 完成\nreviews: [{round: 1, pass: true, blocking: 0, summary: ok}]\n"
                    "checks: [{id: C1, ok: true, evidence: ok}]\n---\nOnlyReceipt", encoding="utf-8",
                )
                argv = ["receipt", "--brief", brief["fq_key"], "--file", str(path)]
                rc, _, err = self._run_cli(argv, cwd=wd)
                self.assertEqual(rc, 0, err)
                self.forge.reload()
                comments = self.forge.get_issue(ref)["comments"]
                terminal = next(c for c in comments if (parse_comment_record(c) or {}).get("kind") == "receipt")
                self._remove_write_log_entry(ref, terminal["id"])
                dictionary = self.home / "redact.yaml"
                calls = []

                def observe(live, stack):
                    for method in ("add_comment", "update_comment", "update_issue"):
                        def record(*args, fn=getattr(live, method), name=method, **kwargs):
                            calls.append((name, kwargs))
                            return fn(*args, **kwargs)
                        stack.enter_context(mock.patch.object(live, method, record))

                dictionary.write_text("v: 1\nregex: ['a*']", encoding="utf-8")
                rc, _, err = self._run_cli(argv, cwd=wd, patch_forge=observe)
                self.assertEqual(rc, 1, err)
                self.assertNotIn(terminal["id"], self.wl.load_issue_entries(ref))
                self.assertEqual(calls, [])
                dictionary.write_text(f"v: 1\nterms: [{term}]", encoding="utf-8")
                rc, _, err = self._run_cli(argv, cwd=wd, patch_forge=observe)
                self.assertEqual(rc, 0, err)
                self.assertIn(terminal["id"], self.wl.load_issue_entries(ref))
                if term == "OnlyLedger":
                    self.assertIn("WARNING:", err)
                    self.assertEqual(calls, [])
                    rc, _, err = self._run_cli(["sync", "--issue", ref], cwd=self.home / "roles/搭档", patch_forge=observe)
                    self.assertEqual(rc, 1, err)
                    self.assertEqual(calls, [])
                else:
                    self.assertEqual([name for name, _ in calls], ["update_issue", "update_comment"])
                    self.assertNotIn("body", calls[0][1])
                    self.forge.reload()
                    self.assertEqual(reconcile_issue_write_log(self.forge.get_issue(ref), "alice", write_log=self.wl), [])
                dictionary.unlink()

    def test_terminal_landed_unlogged_pure_backfill_vs_subcomment_unlogged_rc4(self) -> None:
        # 1) Terminal receipt landed on platform, write-log OSError -> rc=3 -> verbatim retry pure backfill (0 new comments)
        ref1, b1, wd1 = self._setup_session(title="TerminalUnlogged", stages=[("3.1", "交付")], with_initial_design=True)
        rf1 = wd1 / "receipt.md"
        rf1.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        argv1 = ["receipt", "--brief", b1["fq_key"], "--file", str(rf1)]

        orig_append = JsonlWriteLogStore.append

        def _fail_terminal(store_self: JsonlWriteLogStore, iref: str, c: dict[str, Any], rec: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
            if rec.get("key") == "receipt:3.1#1":
                raise OSError("disk full on terminal receipt")
            return orig_append(store_self, iref, c, rec, extra=extra)

        with mock.patch.object(JsonlWriteLogStore, "append", _fail_terminal):
            rc_fail, _, err_fail = self._run_cli(argv1, cwd=wd1)
        self.assertEqual(rc_fail, 3, err_fail)

        self.forge.reload()
        pre_cids = [c["id"] for c in self.forge.get_issue(ref1)["comments"]]

        # Modified input must NOT backfill
        rf1_mod = wd1 / "receipt_mod.md"
        rf1_mod.write_text("---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: tampered\n---\n篡改\n", encoding="utf-8")
        rc_mod, _, _ = self._run_cli(["receipt", "--brief", b1["fq_key"], "--file", str(rf1_mod)], cwd=wd1)
        self.assertEqual(rc_mod, 1)

        # Verbatim retry pure backfill succeeds with 0 new platform comments
        with mock.patch("xxn_lite_loop.receipt_bundle.receipt_bundle_now", return_value="2099-01-01T00:00:00Z"):
            rc_ok, out_ok, err_ok = self._run_cli(argv1, cwd=wd1)
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertRegex(out_ok, r"^\S+\t已恢复\n$")
        self.forge.reload()
        post_non_ledger = [
            c["id"] for c in self.forge.get_issue(ref1)["comments"]
            if (parse_comment_record(c) or {}).get("kind") != "ledger"
        ]
        pre_non_ledger = [
            c["id"] for c in self.forge.get_issue(ref1)["comments"]
            if c["id"] in pre_cids and (parse_comment_record(c) or {}).get("kind") != "ledger"
        ]
        self.assertEqual(post_non_ledger, pre_non_ledger)
        self.assertEqual(reconcile_issue_write_log(self.forge.get_issue(ref1), "alice", write_log=self.wl), [])

        # Second submit after backfill hits R5-H1 freeze rc=1
        rc_freeze, _, _ = self._run_cli(argv1, cwd=wd1)
        self.assertEqual(rc_freeze, 1)

        # 1b) If stop lands while terminal receipt is still unlogged, I4 forbids pure backfill -> rc=4 + loop void
        ref1b, b1b, wd1b = self._setup_session(title="TerminalUnloggedThenStop", stages=[("3.1", "交付")], with_initial_design=True)
        rf1b = wd1b / "receipt.md"
        rf1b.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        argv1b = ["receipt", "--brief", b1b["fq_key"], "--file", str(rf1b)]
        with mock.patch.object(JsonlWriteLogStore, "append", _fail_terminal):
            rc_f1b, _, err_f1b = self._run_cli(argv1b, cwd=wd1b)
        self.assertEqual(rc_f1b, 3, err_f1b)
        self.forge.reload()
        unlogged_rc_cid = self.forge.get_issue(ref1b)["comments"][-1]["id"]
        rc_nx1b, out_nx1b, err_nx1b = self._run_cli(["next", "--issue", ref1b, "--json"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx1b, 0, err_nx1b)
        stop_act1b = next(a for a in json.loads(out_nx1b)["actions"] if a["type"] == "结束会话")
        self.forge.set_session(b1b["fq_key"], state="exited")
        dictionary = self.home / "redact.yaml"
        dictionary.write_text("v: 1\nterms: [TerminalUnloggedThenStop]", encoding="utf-8")
        before = self.wl_path.read_bytes(), self.store_path.read_bytes()
        rc, _, err = self._run_cli(["stop", "--action", stop_act1b["key"]], cwd=self.home / "roles/调度")
        self.assertEqual(rc, 1, err)
        self.assertIn("外发敏感词", err)
        self.assertEqual(before, (self.wl_path.read_bytes(), self.store_path.read_bytes()))
        dictionary.unlink()
        rc_st1b, _, err_st1b = self._run_cli(["stop", "--action", stop_act1b["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_st1b, 0, err_st1b)
        rc_after_stop, out_as, err_as = self._run_cli(argv1b, cwd=wd1b)
        self.assertEqual(rc_after_stop, 4, err_as)
        self.assertIn(f"--comment {unlogged_rc_cid}", out_as + err_as)
        rc_v1b, _, err_v1b = self._run_cli(
            ["void", "--issue", ref1b, "--comment", str(unlogged_rc_cid), "--reason", "未入账回执已停会话作废"],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc_v1b, 0, err_v1b)
        self.forge.reload()
        self.assertEqual(reconcile_issue_write_log(self.forge.get_issue(ref1b), "alice", write_log=self.wl), [])

        # 2) Sub-comment landed unlogged (write-log OSError) -> rc=4 with loop void recovery
        ref2, b2, wd2 = self._setup_session(title="SubUnlogged", stages=[("3.1", "交付")], with_initial_design=True)
        rf2 = wd2 / "receipt.md"
        rf2.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: r1\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )

        def _fail_review(store_self: JsonlWriteLogStore, iref: str, c: dict[str, Any], rec: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
            if rec.get("key") == "review:3.1#1-r1":
                raise OSError("disk full on sub-comment")
            return orig_append(store_self, iref, c, rec, extra=extra)

        with mock.patch.object(JsonlWriteLogStore, "append", _fail_review):
            rc_sub, out_sub, err_sub = self._run_cli(["receipt", "--brief", b2["fq_key"], "--file", str(rf2)], cwd=wd2)
        self.assertEqual(rc_sub, 4, err_sub)
        self.assertIn("loop void", out_sub + err_sub)

    def test_input_change_foreign_orphan_tamper_and_mid_stop_triggers(self) -> None:
        # 1) Input change after logged partial review -> rc=1
        ref, binfo, wd = self._setup_session(title="InputChange", stages=[("3.1", "交付")], with_initial_design=True)
        rf = wd / "receipt.md"
        rf.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: false\n    blocking: 1\n"
            "    blocking_items:\n      - {anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}\n"
            "    summary: 第一轮\n"
            "  - round: 2\n    pass: true\n    blocking: 0\n    summary: 第二轮\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        self.forge.reload()
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref, match_key="review:3.1#1-r2")
        rc1, _, err1 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc1, 3, err1)
        self._assert_next_waits_cleanly(ref, binfo["fq_key"])
        self._assert_patrol_and_reconcile_clean(ref)

        rf_changed = wd / "receipt_changed.md"
        rf_changed.write_text(rf.read_text(encoding="utf-8").replace("第一轮", "篡改第一轮"), encoding="utf-8")
        rc_chg, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf_changed)], cwd=wd)
        self.assertEqual(rc_chg, 1)

        # 1b) Modifying ONLY unsent terminal receipt content (checks.evidence / body) must also reject rc=1
        rf_term_changed = wd / "receipt_term_changed.md"
        rf_term_changed.write_text(
            rf.read_text(encoding="utf-8").replace("evidence: ok", "evidence: modified").replace("\n完成\n", "\n修改正文\n"),
            encoding="utf-8",
        )
        self.forge.reload()
        cnt_before_term_mod = len(self.forge.get_issue(ref)["comments"])
        rc_term_chg, _, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf_term_changed)], cwd=wd)
        self.assertEqual(rc_term_chg, 1)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref)["comments"]), cnt_before_term_mod)

        # Mid-interruption stop trigger (patrol 上下文过长) -> aborts rc=4, 0 terminal receipt
        self.forge.reload()
        (self.home / "preferences.yaml").write_text("patrol:\n  unit_context_pct: 70\n", encoding="utf-8")
        self.forge.set_session(binfo["fq_key"], state="running", context_pct=90, turns=25)
        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pat, 0, err_pat)
        self.assertTrue(any(f.get("finding") == "上下文过长" for f in json.loads(out_pat)["findings"]))

        # Even with logged in-flight review, next MUST emit 结束会话 when real stop trigger exists
        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", ref, "--json"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        self.assertTrue(any(a.get("type") == "结束会话" for a in json.loads(out_nx)["actions"]))

        self.forge.reload()
        pre_cnt = len(self.forge.get_issue(ref)["comments"])
        rc_abort, out_abort, err_abort = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc_abort, 4, err_abort)
        self.assertIn("loop void", out_abort + err_abort)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref)["comments"]), pre_cnt)

        # After stopped lands, derive_write_log_inflight MUST stop excluding the partial review,
        # and retrying `loop receipt` MUST return rc=4 with loop void guidance (never rc=1)!
        stop_act = next(a for a in json.loads(out_nx)["actions"] if a["type"] == "结束会话")
        self.forge.set_session(binfo["fq_key"], state="exited")
        rc_st, _, err_st = self._run_cli(["stop", "--action", stop_act["key"]], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_st, 0, err_st)
        self.forge.reload()
        inf_after_stop = derive_write_log_inflight(self.forge.get_issue(ref), "alice", self.wl.load_all_entries())
        self.assertEqual(inf_after_stop.partial_cids, set())
        cnt_after_stop = len(self.forge.get_issue(ref)["comments"])
        rc_post_stop, out_ps, err_ps = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc_post_stop, 4, err_ps)
        self.assertIn("loop void", out_ps + err_ps)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref)["comments"]), cnt_after_stop)

        # 1c) Logged sub-comment stripped of loop structure (plain text) or deleted -> rc=4, 0 new POSTs
        ref_t, bt, wdt = self._setup_session(title="DeStructuredTamper", stages=[("3.1", "交付")], with_initial_design=True)
        rft = wdt / "receipt.md"
        rft.write_text(rf.read_text(encoding="utf-8"), encoding="utf-8")
        self.forge.reload()
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref_t, match_key="review:3.1#1-r2")
        rc_t1, _, err_t1 = self._run_cli(["receipt", "--brief", bt["fq_key"], "--file", str(rft)], cwd=wdt)
        self.assertEqual(rc_t1, 3, err_t1)
        self.forge.reload()
        r1_comment = next(
            c for c in self.forge.get_issue(ref_t)["comments"]
            if (parse_comment_record(c) or {}).get("key") == "review:3.1#1-r1"
        )
        r1_cid = int(r1_comment["id"])
        # Overwrite logged r1 comment into plain text (removing loop record block completely)
        raw_iss_t = self.forge.get_issue(ref_t)
        for c in raw_iss_t["comments"]:
            if int(c["id"]) == r1_cid:
                c["body"] = "被外部改成纯文本，已丢失 loop 记录块"
        self.forge.save()
        cnt_before_tamper = len(raw_iss_t["comments"])
        rc_t2, out_t2, err_t2 = self._run_cli(["receipt", "--brief", bt["fq_key"], "--file", str(rft)], cwd=wdt)
        self.assertEqual(rc_t2, 4, err_t2)
        self.assertIn(f"--comment {r1_cid}", out_t2 + err_t2)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref_t)["comments"]), cnt_before_tamper)

        # Also if logged r1 comment is deleted completely -> rc=4, 0 new POSTs
        raw_iss_t2 = self.forge.get_issue(ref_t)
        raw_iss_t2["comments"] = [
            c for c in raw_iss_t2["comments"] if int(c["id"]) != r1_cid
        ]
        self.forge.save()
        cnt_after_del = len(raw_iss_t2["comments"])
        rc_t3, out_t3, err_t3 = self._run_cli(["receipt", "--brief", bt["fq_key"], "--file", str(rft)], cwd=wdt)
        self.assertEqual(rc_t3, 4, err_t3)
        self.assertIn("无法对其执行 loop void", out_t3 + err_t3)
        self.assertNotIn(f"--comment {r1_cid}", out_t3 + err_t3)
        self.assertIn("loop close", out_t3 + err_t3)
        self.forge.reload()
        self.assertEqual(len(self.forge.get_issue(ref_t)["comments"]), cnt_after_del)

        # 2) Unlogged foreign orphan sub-comment -> rejected rc=1 (never laundered)
        ref_o, bo, wdo = self._setup_session(title="ForeignOrphan", stages=[("3.1", "交付")], with_initial_design=True)
        orphan_rec = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0, "at": "2026-04-20T00:00:00Z",
        }
        self.forge.reload()
        self.forge.add_comment(ref_o, "alice", render_record_comment("ForeignOrphan", orphan_rec, "外来孤儿"))
        rfo = wdo / "receipt.md"
        rfo.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: 外来孤儿\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        rc_o, _, _ = self._run_cli(["receipt", "--brief", bo["fq_key"], "--file", str(rfo)], cwd=wdo)
        self.assertEqual(rc_o, 1)

    def _remove_write_log_entry(self, issue_ref: str, comment_id: int) -> None:
        wl_path = self.home / "write-log.jsonl"
        kept: list[str] = []
        removed = 0
        for line in wl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("issue") == issue_ref and int(obj.get("comment_id", -1)) == comment_id:
                removed += 1
                continue
            kept.append(line)
        self.assertEqual(removed, 1, f"expected 1 write-log entry for {issue_ref}#{comment_id}, removed {removed}")
        wl_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")

    def test_deleted_logged_comment_recovery_paths_end_to_end(self) -> None:
        """End-to-end execution of all 3 deleted-comment recovery paths required by Ruling 7598215973:
        1) Deleted review comment: rc=4 -> direct loop close rc=1 -> clean write-log -> loop close rc=0;
        2) Deleted design comment with updated body: clean write-log alone still rc=1 -> fix body
           (both restoring previous valid design body AND partner `loop design`) -> loop close rc=0;
        3) Pre-seal deleted sub-comment: rc=4, recovery must not instruct `loop void` on deleted cid, 0 terminal receipt.
        """
        partner = self.home / "roles" / "搭档"

        # 1) Deleted review comment end-to-end recovery
        ref1, b1, wd1 = self._setup_session(title="DeletedReviewE2E", stages=[("3.1", "交付")], with_initial_design=True)
        rf1 = wd1 / "receipt.md"
        rf1.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: false\n    blocking: 1\n"
            "    blocking_items:\n      - {anchor: AC-1, trigger_surface: public_cli_or_api, scope_origin: r1_initial}\n"
            "    summary: r1\n"
            "  - round: 2\n    pass: true\n    blocking: 0\n    summary: r2\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        self.forge.reload()
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref1, match_key="review:3.1#1-r2")
        rc_int1, _, err_int1 = self._run_cli(["receipt", "--brief", b1["fq_key"], "--file", str(rf1)], cwd=wd1)
        self.assertEqual(rc_int1, 3, err_int1)
        self.forge.reload()
        iss1 = self.forge.get_issue(ref1)
        r1_cid = next(
            int(c["id"]) for c in iss1["comments"] if (parse_comment_record(c) or {}).get("key") == "review:3.1#1-r1"
        )
        iss1["comments"] = [c for c in iss1["comments"] if int(c["id"]) != r1_cid]
        self.forge.save()

        rc_del1, out_del1, err_del1 = self._run_cli(["receipt", "--brief", b1["fq_key"], "--file", str(rf1)], cwd=wd1)
        self.assertEqual(rc_del1, 4, err_del1)
        msg1 = out_del1 + err_del1
        self.assertIn("无法对其执行 loop void", msg1)
        self.assertNotIn(f"--comment {r1_cid}", msg1)
        self.assertIn("write-log.jsonl", msg1)
        self.assertIn("loop close", msg1)

        # Direct loop close BEFORE removing write-log entry fails rc=1
        rc_close_pre, _, err_close_pre = self._run_cli(
            ["close", "--issue", ref1, "--result", "暂停", "--reason", "平台误删评论止损"], cwd=partner
        )
        self.assertEqual(rc_close_pre, 1, err_close_pre)
        self.assertIn("对账不符", err_close_pre)

        # Clean write-log entry -> loop close succeeds rc=0
        self._remove_write_log_entry(ref1, r1_cid)
        rc_close_ok1, _, err_close_ok1 = self._run_cli(
            ["close", "--issue", ref1, "--result", "暂停", "--reason", "平台误删评论止损"], cwd=partner
        )
        self.assertEqual(rc_close_ok1, 0, err_close_ok1)

        # 2) Deleted Stage 2 design comment after body updated -> clean write-log alone still rc=1;
        #    fixing body (a: restore previous design body; b: partner `loop design`) -> loop close rc=0
        for mode in ("restore_body", "partner_design"):
            with self.subTest(design_recovery_mode=mode):
                ref2, b2, wd2 = self._setup_session(
                    title=f"DeletedDesignE2E-{mode}",
                    stages=[("2", "需求设计"), ("3.1", "交付")],
                    with_initial_design=True,
                )
                d2_file = wd2 / "design_v2.md"
                d2_file.write_text(DESIGN_V2_MD, encoding="utf-8")
                rf2 = wd2 / "receipt.md"
                rf2.write_text("---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n", encoding="utf-8")
                self.forge.reload()
                self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref2, match_key="receipt:2#1")
                rc_int2, _, err_int2 = self._run_cli(
                    ["receipt", "--brief", b2["fq_key"], "--file", str(rf2), "--design-file", str(d2_file)], cwd=wd2
                )
                self.assertEqual(rc_int2, 3, err_int2)
                self.forge.reload()
                iss2 = self.forge.get_issue(ref2)
                self.assertIn("测试设计 v2", iss2["body"])
                d2_cid = next(
                    int(c["id"]) for c in iss2["comments"] if (parse_comment_record(c) or {}).get("key") == "design:v2"
                )
                iss2["comments"] = [c for c in iss2["comments"] if int(c["id"]) != d2_cid]
                self.forge.save()

                rc_del2, out_del2, err_del2 = self._run_cli(
                    ["receipt", "--brief", b2["fq_key"], "--file", str(rf2), "--design-file", str(d2_file)], cwd=wd2
                )
                self.assertEqual(rc_del2, 4, err_del2)
                msg2 = out_del2 + err_del2
                self.assertIn("无法对其执行 loop void", msg2)
                self.assertNotIn(f"--comment {d2_cid}", msg2)
                self.assertIn("loop design", msg2)

                # Clean write-log entry ONLY -> loop close MUST STILL fail rc=1 (body_hash mismatch!)
                self._remove_write_log_entry(ref2, d2_cid)
                rc_close_body_fail, _, err_body_fail = self._run_cli(
                    ["close", "--issue", ref2, "--result", "暂停", "--reason", "删设计后止损"], cwd=partner
                )
                self.assertEqual(rc_close_body_fail, 1, err_body_fail)

                # Fix body via restore_body or partner `loop design` -> loop close succeeds rc=0
                if mode == "restore_body":
                    self.forge.reload()
                    self.forge.update_issue(ref2, body=DESIGN_V1_MD)
                else:
                    rc_redesign, _, err_redesign = self._run_cli(
                        ["design", "--issue", ref2, "--file", str(d2_file)], cwd=partner
                    )
                    self.assertEqual(rc_redesign, 0, err_redesign)

                rc_close_ok2, _, err_close_ok2 = self._run_cli(
                    ["close", "--issue", ref2, "--result", "暂停", "--reason", "删设计后止损"], cwd=partner
                )
                self.assertEqual(rc_close_ok2, 0, err_close_ok2)

        # 3) Pre-seal deletion right after review:3.1#1-r1 lands & before receipt:3.1#1 posts ->
        #    rc=4, recovery must NOT instruct `loop void` on deleted cid, 0 terminal receipt posted
        ref3, b3, wd3 = self._setup_session(title="PreSealDeleteE2E", stages=[("3.1", "交付")], with_initial_design=True)
        rf3 = wd3 / "receipt.md"
        rf3.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: r1\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        deleted_preseal_cid: dict[str, int] = {}

        def _delete_review_before_seal(live: FakeForge, _stack: ExitStack) -> None:
            orig_get = live.get_issue

            def _wrapped_get(iref: str) -> dict[str, Any]:
                iss = orig_get(iref)
                if iref == ref3 and "cid" not in deleted_preseal_cid:
                    r1 = next(
                        (c for c in iss["comments"] if (parse_comment_record(c) or {}).get("key") == "review:3.1#1-r1"),
                        None,
                    )
                    if r1 is not None:
                        deleted_preseal_cid["cid"] = int(r1["id"])
                        iss["comments"] = [c for c in iss["comments"] if int(c["id"]) != deleted_preseal_cid["cid"]]
                        live.save()
                return iss

            live.get_issue = _wrapped_get  # type: ignore[method-assign]

        rc_ps, out_ps, err_ps = self._run_cli(
            ["receipt", "--brief", b3["fq_key"], "--file", str(rf3)],
            cwd=wd3,
            patch_forge=_delete_review_before_seal,
        )
        self.assertEqual(rc_ps, 4, err_ps)
        self.assertIn("cid", deleted_preseal_cid)
        ps_cid = deleted_preseal_cid["cid"]
        ps_payload = json.loads(out_ps.strip())
        self.assertIn("无法对其执行 loop void", ps_payload["recovery"])
        self.assertNotIn(f"--comment {ps_cid}", ps_payload["recovery"])
        self.assertIn("write-log.jsonl", ps_payload["recovery"])
        self.assertIn("loop close", ps_payload["recovery"])
        self.forge.reload()
        self.assertFalse(
            any((parse_comment_record(c) or {}).get("key") == "receipt:3.1#1" for c in self.forge.get_issue(ref3)["comments"])
        )

    def test_late_duplicate_delivery_tolerated_by_next_and_logged_by_patrol_and_sync(self) -> None:
        ref, binfo, wd = self._setup_session(title="LateDuplicate", stages=[("3.1", "交付")], with_initial_design=True)
        rf = wd / "receipt.md"
        rf.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc, 0, err)

        self.forge.reload()
        iss = self.forge.get_issue(ref)
        pri = next(c for c in iss["comments"] if (parse_comment_record(c) or {}).get("key") == "review:3.1#1-r1")
        pri_rec = parse_comment_record(pri)
        assert isinstance(pri_rec, dict)
        dup_body = pri["body"].replace(pri_rec["at"], "2026-04-20T00:00:09Z")
        dup_c = self.forge.add_comment(ref, "alice", dup_body)

        rc_n, out_n, err_n = self._run_cli(["next", "--issue", ref, "--json"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_n, 0, err_n)
        self.assertFalse(any("corrupt" in str(a.get("key", "")) for a in json.loads(out_n)["actions"]))

        dictionary = self.home / "redact.yaml"
        dictionary.write_text("v: 1\nterms: [LateDuplicate]", encoding="utf-8")
        before = self.wl_path.read_bytes(), self.store_path.read_bytes()
        rc, _, err = self._run_cli(["sync", "--issue", ref], cwd=self.home / "roles/搭档")
        self.assertEqual(rc, 1, err)
        self.assertIn("外发敏感词", err)
        self.assertEqual(before, (self.wl_path.read_bytes(), self.store_path.read_bytes()))
        dictionary.unlink()

        rc_p, out_p, err_p = self._run_cli(["patrol", "--issue", ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_p, 0, err_p)
        self.assertEqual(json.loads(out_p)["findings"], [])
        entries = self.wl.load_issue_entries(ref)
        self.assertIs(entries[dup_c["id"]].get("duplicate_delivery"), True)
        self.assertEqual(entries[dup_c["id"]].get("primary_comment_id"), pri["id"])
        self.assertEqual(entries[dup_c["id"]].get("semantic_hash"), comment_semantic_hash(pri))

    def test_residual_receipt_intents_upgrade_protection_never_silently_ignored(self) -> None:
        ref, binfo, wd = self._setup_session(title="ResidualGuard", stages=[("3.1", "交付")], with_initial_design=True)
        rf = wd / "receipt.md"
        rf.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )

        intents_dir = self.home / "receipt-intents"
        intents_dir.mkdir(parents=True, exist_ok=True)
        legacy = intents_dir / "legacy-3.1.json"
        legacy.write_text(json.dumps({"issue": ref, "fq_brief": binfo["fq_key"]}), encoding="utf-8")

        # 1) loop receipt rejects rc=1 with explicit upgrade guidance
        rc_r, _, err_r = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc_r, 1)
        self.assertIn("receipt-intents", err_r)
        self.assertIn("旧版", err_r)

        # 2) loop sync rejects rc=1 with explicit upgrade guidance
        rc_s, _, err_s = self._run_cli(["sync", "--issue", ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc_s, 1)
        self.assertIn("receipt-intents", err_s)

        # 3) loop reconcile reports residual_receipt_intent mismatch
        self.forge.reload()
        rep = reconcile_issue(self.forge.get_issue(ref), "alice", write_log=self.wl, forge=self.forge, config=self.config)
        self.assertFalse(rep.ok)
        self.assertTrue(any(m.get("category") == "residual_receipt_intent" for m in rep.mismatches), rep.mismatches)

        # 4) Unparseable/corrupt json in receipt-intents also fails closed
        legacy.write_text("{corrupt", encoding="utf-8")
        rc_c, _, err_c = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc_c, 1)
        self.assertIn("receipt-intents", err_c)

        # After removing legacy file, receipt succeeds cleanly
        legacy.unlink()
        rc_ok, _, err_ok = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf)], cwd=wd)
        self.assertEqual(rc_ok, 0, err_ok)

    def test_shlex_quoted_recovery_and_windows_style_home_and_stage_c_warning(self) -> None:
        ref, binfo, wd = self._setup_session(title="RecoveryQuote", stages=[("3.1", "交付")], with_initial_design=True)
        rf = wd / "receipt with space.md"
        rf.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        self.forge.reload()
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref, match_key="receipt:3.1#1")
        rc3, out3, _ = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf), "--refs", "plan:v1"], cwd=wd)
        self.assertEqual(rc3, 3)
        payload = json.loads(out3)
        self.assertIn(shlex.quote(str(rf)), payload["recovery"])
        self.assertIn("--refs plan:v1", payload["recovery"])

        # Stage C 403 degrades to rc=0 + WARNING
        self.forge.reload()
        self.forge.inject_fault("update_issue", error="auth", match_issue=ref, message="403 label sync")
        rc0, _, err0 = self._run_cli(["receipt", "--brief", binfo["fq_key"], "--file", str(rf), "--refs", "plan:v1"], cwd=wd)
        self.assertEqual(rc0, 0, err0)
        self.assertIn("WARNING:", err0)

        # Verify derive_write_log_inflight rejects cross-issue brief_key & tampered digest
        ref2, b2, wd2 = self._setup_session(title="CrossIssueGuard", stages=[("3.1", "交付")], with_initial_design=True)
        rf2 = wd2 / "r2.md"
        rf2.write_text(
            "---\nstatus: 完成\nreviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: ok\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
            encoding="utf-8",
        )
        self.forge.reload()
        self.forge.inject_fault("add_comment", error="network", sent=False, match_issue=ref2, match_key="receipt:3.1#1")
        rc_p, _, _ = self._run_cli(["receipt", "--brief", b2["fq_key"], "--file", str(rf2)], cwd=wd2)
        self.assertEqual(rc_p, 3)
        self.forge.reload()
        iss2 = self.forge.get_issue(ref2)
        all_entries = self.wl.load_all_entries()
        self.assertEqual(len(derive_write_log_inflight(iss2, "alice", all_entries).partial_cids), 1)
        bad_brief_entries = [
            {**e, "brief_key": f"other/repo#99:brief:3.1#1"} if e.get("key") == "review:3.1#1-r1" else e
            for e in all_entries
        ]
        self.assertEqual(derive_write_log_inflight(iss2, "alice", bad_brief_entries).partial_cids, set())


if __name__ == "__main__":
    unittest.main()
