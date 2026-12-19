from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.design_validate import check_no_host_call_table
from xxn_lite_loop.schema import render_record_comment
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding
from xxn_lite_loop.store import FakeForge

EXPECTED_V2_RETIREMENT_FILES: tuple[str, ...] = (
    "hooks/guard-command.mjs",
    "hooks/install-hooks.mjs",
    "references/controller.md",
    "references/lifecycle.md",
    "references/patrol-and-notify.md",
    "references/review-and-dispatch.md",
    "references/roles.md",
    "references/templates.md",
    "references/tiers.md",
    "scripts/forge.mjs",
    "scripts/guard.mjs",
    "scripts/lib/action-messages.mjs",
    "scripts/lib/common.mjs",
    "scripts/lib/lark-im.mjs",
    "scripts/lib/outbox.mjs",
    "scripts/lib/review-journal.mjs",
    "scripts/lib/review-state.mjs",
    "scripts/lib/slot-claims.mjs",
    "scripts/lib/status-view.mjs",
    "scripts/lib/tick-dispatch.mjs",
    "scripts/lib/tick.mjs",
    "scripts/loopctl.mjs",
    "scripts/sync-mirrors.mjs",
    "tests/simulate-all-flows.mjs",
    "tests/simulate-v2-guards-and-hooks.mjs",
    "tests/v22-drill.test.mjs",
    "tests/v22-u1.test.mjs",
    "tests/v22-u3.test.mjs",
    "tests/v22-u4.test.mjs",
    "tests/v22-u5.test.mjs",
    "tests/v22-u6.test.mjs",
    "tests/v22-u7.test.mjs",
    "tests/v22-u8.test.mjs",
    "tests/v23-grading.test.mjs",
)


def _resolve_loop_exe() -> str:
    found = shutil.which("loop")
    if found:
        return found
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    raise AssertionError("console script 'loop' not found on PATH or alongside sys.executable")


class TestRepoBootstrapAndRetirement(unittest.TestCase):
    def test_checker_review_is_required_in_high_risk_section(self) -> None:
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        section = agents.split("\n## 4. ", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(re.findall(r"^(\d+)\. ", section, re.MULTILINE), list("12345"))
        for term in (
            "gate/checker/indep_checker.py", "状态机重放", "写入转移", "不变量", "I1..I8",
            "gate/checker/test_counterexamples.py", "可复现正反例", "非作者独立深度复核",
        ):
            self.assertIn(term, section)
        self.assertEqual(check_no_host_or_model_binding(agents), [])

    def test_agents_and_hints_have_zero_host_call_table_and_forbidden_tokens(self) -> None:
        agents_path = REPO_ROOT / "AGENTS.md"
        hints_path = REPO_ROOT / ".xxn-loop" / "hints.md"
        self.assertTrue(agents_path.is_file(), "Missing repo root AGENTS.md")
        self.assertTrue(hints_path.is_file(), "Missing .xxn-loop/hints.md")

        agents_text = agents_path.read_text(encoding="utf-8")
        hints_text = hints_path.read_text(encoding="utf-8")

        self.assertEqual(check_no_host_call_table(agents_text), [], "AGENTS.md failed check_no_host_call_table")
        self.assertEqual(check_no_host_call_table(hints_text), [], ".xxn-loop/hints.md failed check_no_host_call_table")

        forbidden_re = re.compile(
            r"pstack-t3|delegate_task|acp-mcp-call|route\.py|shipping\.md|授权主控|docs/cleanroom|docs/rethink|docs/single-loop|\.audit/",
            re.IGNORECASE,
        )
        for label, text in (("AGENTS.md", agents_text), (".xxn-loop/hints.md", hints_text)):
            m = forbidden_re.search(text)
            self.assertIsNone(m, f"{label} contains forbidden host/private token: {m.group(0) if m else ''!r}")

        dot_loop_entries = sorted(p.name for p in (REPO_ROOT / ".xxn-loop").iterdir())
        self.assertEqual(dot_loop_entries, ["hints.md"])
        self.assertFalse((REPO_ROOT / ".xxn-loop" / "preferences.yaml").exists())
        self.assertFalse((REPO_ROOT / ".xxn-loop" / "redact.yaml").exists())

        nonempty_hint_lines = [line for line in hints_text.splitlines() if line.strip()]
        self.assertLessEqual(len(nonempty_hint_lines), 6)
        self.assertIn("AGENTS.md", hints_text)
        self.assertIn("gate/run.py", hints_text)

    def test_loop_config_check_at_repo_root_passes_with_zero_errors(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            loop_home = Path(tmp) / "fresh-loop-home"
            loop_home.mkdir()
            env = os.environ.copy()
            env["XXN_LOOP_HOME"] = str(loop_home)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env.pop("LOOP_CONFIG", None)
            env.pop("LOOP_STORE", None)

            proc = subprocess.run(
                [loop_exe, "config", "check", "--json"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}")
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["layout_errors"], [])
            self.assertEqual(payload["config_errors"], [])
            self.assertEqual(payload["hints_errors"], [])
            self.assertEqual(Path(payload["repo_dir"]).resolve(), REPO_ROOT.resolve())

    def test_historical_chinese_method_retro_issue_replays_cleanly_in_loop_status(self) -> None:
        loop_exe = _resolve_loop_exe()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            loop_home.mkdir()
            cfg_path = root / "loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            store_path = root / "fake-forge.json"
            forge = FakeForge(store_path)
            issue = forge.create_issue(
                repo="team/api",
                title="历史中文方法名复盘回放验证",
                body="# 需求说明\n历史需求\n# 设计\n历史设计\n# 测试期望\n- TE-1: 验证回放\n",
                assignee="alice",
                labels=["loop"],
            )
            ref = issue["ref"]

            def _post(record: dict[str, object], body: str) -> None:
                forge.add_comment(ref, "alice", render_record_comment(issue["title"], record, body))

            _post(
                {"v": 1, "kind": "intake", "key": "intake:1", "by": "搭档", "stage": "", "refs": [], "source": "用户", "repos": ["team/api"], "at": "2026-12-01T00:00:00Z"},
                "历史需求承接",
            )
            _post(
                {
                    "v": 1,
                    "kind": "plan",
                    "key": "plan:v1",
                    "by": "搭档",
                    "stage": "",
                    "refs": ["intake:1"],
                    "version": 1,
                    "tier": "定型",
                    "gates": {},
                    "review_limit": 3,
                    "retro": True,
                    "confirm": {"需求设计": "开", "测试期望": "开", "合并进基线": "开", "合并主分支": "开"},
                    "stages": [{"id": "1", "name": "交付", "task": "完成交付", "done_when": ["C1: 完成"]}],
                    "at": "2026-12-01T00:01:00Z",
                },
                "历史路线",
            )
            _post(
                {
                    "v": 1,
                    "kind": "brief",
                    "key": "brief:6#1",
                    "by": "调度",
                    "stage": "6",
                    "refs": ["plan:v1"],
                    "session": "复盘",
                    "unit": "6",
                    "attempt": 1,
                    "workdir": "~/.xxn-loop/work/team+api-1/6#1/team+api",
                    "at": "2026-12-01T00:02:00Z",
                },
                "--- 方法论：通用.md（来源：默认） ---\n--- 方法论：采集分析复盘.md（来源：默认） ---\n建议核对 methods/阶段交付.md 与 methods/通用.md。",
            )
            _post(
                {
                    "v": 1,
                    "kind": "receipt",
                    "key": "receipt:6#1",
                    "by": "复盘",
                    "stage": "6",
                    "refs": ["brief:6#1"],
                    "brief": "brief:6#1",
                    "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "已复盘 methods/通用.md 与 methods/阶段交付.md"}],
                    "at": "2026-12-01T00:03:00Z",
                },
                "历史复盘回执：记录 target_method_file=methods/阶段交付.md 与 methods/采集分析复盘.md。",
            )
            _post(
                {
                    "v": 1,
                    "kind": "stopped",
                    "key": "stopped:6#1",
                    "by": "调度",
                    "stage": "6",
                    "attempt": 1,
                    "refs": ["brief:6#1"],
                    "brief": "brief:6#1",
                    "reason": "已交回",
                    "at": "2026-12-01T00:04:00Z",
                },
                "已停复盘会话",
            )

            env = os.environ.copy()
            env["XXN_LOOP_HOME"] = str(loop_home)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONDONTWRITEBYTECODE"] = "1"

            proc = subprocess.run(
                [loop_exe, "--store", str(store_path), "--config", str(cfg_path), "status", "--issue", ref, "--json"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}")
            status_payload = json.loads(proc.stdout)
            self.assertEqual(status_payload["schema_version"], 1)
            self.assertEqual(len(status_payload["issues"]), 1)
            issue_status = status_payload["issues"][0]
            self.assertEqual(issue_status["issue"], ref)
            self.assertEqual(issue_status["blockers"], [])
            self.assertEqual(issue_status["active_sessions"], [])
            self.assertEqual(issue_status["history"]["total_records"], 5)
            self.assertEqual(issue_status["history"]["unit_attempts_total"], 1)

    def test_v2_legacy_files_and_stale_docs_remain_removed(self) -> None:
        self.assertEqual(len(EXPECTED_V2_RETIREMENT_FILES), 34)
        for rel in EXPECTED_V2_RETIREMENT_FILES:
            self.assertFalse((REPO_ROOT / rel).exists(), f"retired v2 legacy file must stay removed: {rel}")
        for legacy_dir in ("hooks", "scripts", "tests", "references"):
            self.assertFalse((REPO_ROOT / legacy_dir).exists(), f"retired v2 legacy directory still exists: {legacy_dir}")
        for stale_doc in (
            "docs/v2-retirement-plan.md",
            "docs/gitlab-hidden-block-probe.md",
            "gate/exhaustive/REPORT.md",
        ):
            self.assertFalse((REPO_ROOT / stale_doc).exists(), f"stale historical doc must stay removed: {stale_doc}")


if __name__ == "__main__":
    unittest.main()
