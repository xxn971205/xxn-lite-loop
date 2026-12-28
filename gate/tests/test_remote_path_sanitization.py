"""PR 2C unit & zero-remote-write counterexample tests for remote local-path sanitization."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from xxn_lite_loop.commands_claim import cmd_claim
from xxn_lite_loop.commands_partner import cmd_design
from xxn_lite_loop.commands_pr import cmd_pr_create
from xxn_lite_loop.commands_session import cmd_brief
from xxn_lite_loop.engine import fold_issue, load_methods_for_unit, render_brief_body
from xxn_lite_loop.forge import now_iso
from xxn_lite_loop.ledger_sync import _sync_labels_and_ledger, _try_nonfatal_sync_detail
from xxn_lite_loop.paths import default_workdir
from xxn_lite_loop.patrol import cmd_patrol
from xxn_lite_loop.receipt import cmd_receipt
from xxn_lite_loop.remote_path_guard import (
    assert_no_remote_local_path_leaks,
    find_local_machine_path_leaks,
    is_valid_legacy_brief_workdir,
    normalize_design_origin,
    prepare_record_for_leak_check,
    sanitize_local_machine_paths,
    sanitize_local_paths_in_value,
)
from xxn_lite_loop.retro_apply import apply_retro_plan, compute_plan_sha256
from xxn_lite_loop.retro_redact import RedactionBlockedError, extract_sensitive_terms, redact_text, verify_redacted_for_outbound
from xxn_lite_loop.retro_report import validate_retro_report
from xxn_lite_loop.schema import ValidationError, parse_comment_record
from xxn_lite_loop.store import FakeForge
from xxn_lite_loop.write_log import JsonlWriteLogStore
from xxn_lite_loop.write_ops import (
    _append_write_log,
    _record_reconcile_mismatch_bell,
    create_demand_issue_with_intake,
    record_entry,
)


VALID_DESIGN_MD = """# 测试设计文档

## 1. 目标与背景
明确目标与边界。

## 2. 方案设计
核心模块实现方案。

## 3. 测试期望（TE）
| 编号 | 场景 | 期望 |
| --- | --- | --- |
| TE-1 | 正常路径 | 返回成功 |

## 4. 阶段拆分
| 阶段 | 名称 | 负责仓 | 交付内容 |
| --- | --- | --- | --- |
| 3.1 | 核心实现 | team/app | 完成核心改动 |
"""


class _WriteSpyForge:
    """Transparent proxy around FakeForge recording all remote write method calls."""

    def __init__(self, inner: FakeForge) -> None:
        self._inner = inner
        self.write_calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create_issue(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("create_issue", args, kwargs))
        return self._inner.create_issue(*args, **kwargs)

    def update_issue(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("update_issue", args, kwargs))
        return self._inner.update_issue(*args, **kwargs)

    def add_comment(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("add_comment", args, kwargs))
        return self._inner.add_comment(*args, **kwargs)

    def update_comment(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("update_comment", args, kwargs))
        return self._inner.update_comment(*args, **kwargs)

    def create_pr(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("create_pr", args, kwargs))
        return self._inner.create_pr(*args, **kwargs)

    def ensure_baseline_branch(self, *args: Any, **kwargs: Any) -> Any:
        self.write_calls.append(("ensure_baseline_branch", args, kwargs))
        return self._inner.ensure_baseline_branch(*args, **kwargs)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path, remote_url: str = "https://github.com/team/app.git") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "init")
    _git(repo_dir, "remote", "add", "origin", remote_url)


def _make_loop_env(tmp_dir: Path) -> tuple[FakeForge, JsonlWriteLogStore, dict[str, Any], dict[str, Path], dict[str, str]]:
    loop_home = tmp_dir / "loop-home"
    roles = {}
    for r in ("搭档", "调度", "巡检"):
        d = loop_home / "roles" / r
        d.mkdir(parents=True, exist_ok=True)
        roles[r] = d
    store_path = tmp_dir / "store.json"
    forge = FakeForge(store_path)
    wl = JsonlWriteLogStore(loop_home / "write-log.jsonl")
    cfg = {
        "owner": "alice",
        "repos": ["team/app"],
        "models": {"stage": "m-stage", "fix": "m-fix", "ruling": "m-ruling", "follow": "m-follow", "retro": "m-retro"},
    }
    env = {"XXN_LOOP_HOME": str(loop_home)}
    return forge, wl, cfg, roles, env


class _EnvGuard:
    def __init__(self, updates: dict[str, str | None]) -> None:
        self._updates = updates
        self._prev: dict[str, str | None] = {}

    def __enter__(self) -> None:
        for k, v in self._updates.items():
            self._prev[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *exc: Any) -> None:
        for k, v in self._prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _chdir(target: str | Path) -> Iterator[None]:
    prev = os.getcwd()
    os.chdir(target)
    try:
        yield
    finally:
        os.chdir(prev)


class TestOfflineReceiptAndRuling(unittest.TestCase):
    def test_mixed_problem_and_body_errors(self):
        from xxn_lite_loop.messages import validate_receipt_markdown

        md = "---\nstatus: 完成\nproblems: [{pid: P1, smoke_repro: /tmp/probe}]\n---\n验证"
        errors = str(validate_receipt_markdown(md, unit_id="4"))
        self.assertIn("checks", errors)
        self.assertIn("远端零写入", errors)

    def test_rendered_payloads_only(self) -> None:
        from xxn_lite_loop.messages import validate_receipt_markdown, validate_ruling_markdown

        done = {"status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "验证成功"}]}
        review = {"round": 1, "pass": True, "blocking": 0, "summary": r"C:\Users\demo\private"}
        problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "repro": "/tmp/trace"}
        for unit, fields, body in [
            ("1", {}, "/Users/demo/body"),
            ("1", {"checks": [{"id": "C1", "ok": True, "evidence": "/home/demo/check"}]}, ""),
            ("2", {"design": {"body": "更新设计", "origin": "/tmp/draft.md"}}, ""),
            ("2", {"design": {"body": "/tmp/body"}}, ""),
            ("3.1", {"reviews": [review]}, ""),
            ("4", {"problems": [problem], "result": "有问题"}, ""),
        ]:
            with self.subTest(unit=unit, fields=fields):
                md = "---\n" + json.dumps({**done, **fields}, ensure_ascii=False) + "\n---\n" + body
                self.assertIn("远端零写入", str(validate_receipt_markdown(md, unit_id=unit)))
        ruling = "---\noutcome: 返工\ninstructions: /tmp/trace\n---\n退回修复"
        self.assertIn("远端零写入", str(validate_ruling_markdown(ruling)))
        self.assertEqual(validate_ruling_markdown(ruling.replace("/tmp/trace", "修复\n# /tmp/trace")), [])

    def test_design_file_relative_to_command_cwd(self) -> None:
        from xxn_lite_loop.messages import validate_receipt_markdown

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub/design.md").write_text("错误位置", encoding="utf-8")
            md = "---\nstatus: 完成\nchecks: [{id: C1, ok: true, evidence: 已核验}]\ndesign_file: design.md\n---\n说明"

            def validate(text: str) -> list[str]:
                return validate_receipt_markdown(text, unit_id="2", cwd=tmp, file_path="sub/receipt.md")

            self.assertIn("design.md", str(validate(md)))
            design = root / "design.md"
            design.write_text("/tmp/private", encoding="utf-8")
            self.assertIn("远端零写入", str(validate(md)))
            design.write_text("洁净的正文", encoding="utf-8")
            self.assertEqual(validate(md), [])
            self.assertEqual(validate(md.replace("design.md", design.as_posix())), [])

    def test_failed_check_requires_stage4_problem_and_real_evidence(self) -> None:
        from xxn_lite_loop.messages import validate_receipt_markdown

        check = {"id": "C1", "ok": False, "evidence": "扫码超时"}
        problem = {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "超时"}
        for status in ({"status": "完成"}, {"status": "待确认", "question": "确认修复？",
                                       "options": ["确认", "再查"], "after_confirm": "完成"}):
            fields = {**status, "checks": [check], "result": "有问题", "problems": [problem]}
            def validate(**changes: Any) -> list[str]:
                md = "---\n" + json.dumps({**fields, **changes}, ensure_ascii=False) + "\n---\n核验"
                return validate_receipt_markdown(md, unit_id="4")

            self.assertEqual(validate(), [])
            self.assertIn("待处理", str(validate(problems=[])))
            self.assertIn("ok=false", str(validate(result="通过", problems=[])))
            for ev in (" ", "TODO"):
                self.assertIn("evidence", str(validate(checks=[{**check, "evidence": ev}])))


class TestPatternDetectionAndSanitization(unittest.TestCase):
    def test_detects_all_10_required_local_path_patterns(self) -> None:
        samples = [
            "路径 /Users/alice/work/app.py",
            "仅用户目录 /Users/alice 结束",
            "小写 /users/alice/private.log",
            "大写 /USERS/ALICE/private.log",
            r'JSON 斜杠转义 {"path":"\/Users\/alice\/private.log"}',
            "URL 参数 https://example.org/?file=/Users/alice/private.txt",
            "URL 参数 ACP https://example.org/page?file=/opt/antigravity-acp/brain/private.txt",
            "URL 锚点 site-packages https://example.org/page#/usr/lib/python3.12/site-packages/xxn_lite_loop/secret.py",
            "URL 参数 userdata https://example.org/page?cfg=/opt/.t3/userdata/providers/a.json",
            "URL 锚点 https://example.org/page#/home/bob/notes.md",
            r'URL 参数转义 https://example.org/?file=\/Users\/alice\/private.txt',
            "URI file:///Users/alice/design.md",
            "Linux /home/bob/repo/main.py",
            "Linux 大写 /HOME/bob/repo/main.py",
            r'Linux JSON 转义 {"p":"\/home\/bob\/secret.txt"}',
            r"Windows C:\Users\Alice\repo\file.py",
            r"Windows 小写 c:\users\alice\file.py",
            "Windows slash D:/Users/Bob/file.py",
            r'JSON {"path":"C:\\Users\\Alice\\repo\\file.py"}',
            "Host /.t3/userdata/providers/p1/config.json",
            "Host 大写 /.T3/USERDATA/providers/p1",
            r'Host JSON 转义 {"p":"\/.t3\/userdata\/providers\/p1"}',
            r"Host win \.t3\userdata\providers\p1",
            "ACP /antigravity-acp/brain/conv-1/notes.md",
            "ACP 绝对路径 /opt/host/antigravity-acp/brain/conv-1",
            r"ACP win \antigravity-acp\brain\conv-1",
            "Pkg site-packages/xxn_lite_loop/methods/common.md",
            "Pkg 绝对路径 /usr/lib/python3.12/site-packages/xxn_lite_loop/loop.py",
            "Pkg 虚拟环境 .venv/lib/python3.12/site-packages/xxn_lite_loop/loop.py",
            r"Pkg win site-packages\xxn_lite_loop\methods\common.md",
            r'Pkg JSON 转义 {"p":"site-packages\/xxn_lite_loop\/loop.py"}',
            "Tmp /tmp/design.md",
            "Tmp 大写 /TMP/design.md",
            r'Tmp JSON 转义 {"p":"\/tmp\/design.md"}',
            "Tmp root /tmp/",
            "Tmp URI file:///tmp/x.md",
            "Private tmp /private/tmp/loop-1/a.md",
            "macOS var /var/folders/ab/cdef/T/pytest-0/d.md",
            "macOS resolved var /private/var/folders/ab/cdef/T/pytest-0/d.md",
            r"Win temp AppData\Local\Temp\loop\d.md",
            "Win temp slash AppData/Local/Temp/loop/d.md",
            r'JSON temp {"p":"AppData\\Local\\Temp\\loop\\d.md"}',
        ]
        for text in samples:
            with self.subTest(text=text):
                leaks = find_local_machine_path_leaks(text)
                self.assertTrue(leaks, f"Expected leak detection for: {text!r}")

    def test_no_false_positives_on_web_urls_and_logical_relative_paths(self) -> None:
        clean_samples = [
            "https://github.com/tmp/demo/issues/1",
            "https://github.com/example/repo/tree/main/site-packages/xxn_lite_loop/example.py",
            "https://github.com/example/repo/blob/main/antigravity-acp/README.md",
            "https://github.com/example/repo/blob/main/.t3/userdata/sample.json",
            "https://gitlab.corp.example/home/app/-/merge_requests/2",
            "https://docs.example.com/Users/guide/start",
            "https://example.com/var/folders/index.html",
            "methods/common.md",
            "<loop_home>/methods/common.md",
            ".xxn-loop/hints.md",
            "~/.xxn-loop/methods/delivery.md",
            "docs/site-packages/xxn_lite_loop/README.md",
            "docs/antigravity-acp/README.md",
            "docs/.t3/userdata/README.md",
            "src/tmp/helper.py",
            "docs/home/overview.md",
            "api/Users/profile.ts",
            "本地文件:design.md",
        ]
        for text in clean_samples:
            with self.subTest(text=text):
                self.assertEqual(find_local_machine_path_leaks(text), [], f"False positive on: {text!r}")

    def test_sanitize_local_machine_paths_and_structured_values(self) -> None:
        raw = "标记路径：/var/folders/ab/cd/T/wt/.git/xxn-loop.json，另见 https://github.com/tmp/demo"
        cleaned = sanitize_local_machine_paths(raw)
        self.assertEqual(find_local_machine_path_leaks(cleaned), [])
        self.assertIn("https://github.com/tmp/demo", cleaned)
        self.assertIn("<redacted-local-path>", cleaned)

        val = [
            {
                "category": "worktree_warning",
                "path": "/opt/custom/wt/.git/xxn-loop.json",
                "reason": "路径：/Users/alice/repo/a.py",
            }
        ]
        sanitized_val = sanitize_local_paths_in_value(val)
        self.assertEqual(sanitized_val[0]["path"], "<redacted-local-path>")
        self.assertEqual(find_local_machine_path_leaks(sanitized_val[0]["reason"]), [])


class TestSourceEliminations(unittest.TestCase):
    def test_normalize_design_origin_repo_relative_and_outside_logical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "my-repo"
            _init_git_repo(repo)
            doc_in_repo = repo / "docs" / "design.md"
            doc_in_repo.parent.mkdir(parents=True, exist_ok=True)
            doc_in_repo.write_text(VALID_DESIGN_MD, encoding="utf-8")

            outside_doc = root / "temp-design.md"
            outside_doc.write_text(VALID_DESIGN_MD, encoding="utf-8")

            self.assertEqual(
                normalize_design_origin(None, file_path=str(doc_in_repo), cwd=str(repo)),
                "docs/design.md",
            )
            self.assertEqual(
                normalize_design_origin(None, file_path=str(outside_doc), cwd=str(root)),
                "本地文件:temp-design.md",
            )
            # Explicit origin is preserved verbatim (so explicit leaks get caught by Stage A preflight)
            self.assertEqual(
                normalize_design_origin("/Users/alice/secret.md", file_path=str(outside_doc), cwd=str(root)),
                "/Users/alice/secret.md",
            )

    def test_render_methods_block_strips_absolute_paths_while_keeping_loader_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            loop_home = root / "loop-home"
            (loop_home / "methods").mkdir(parents=True)
            (loop_home / "methods" / "common.md").write_text("个人通用方法论正文", encoding="utf-8")
            (loop_home / "hints.md").write_text("个人提示词正文", encoding="utf-8")
            repo_dir = root / "repo"
            (repo_dir / ".xxn-loop").mkdir(parents=True)
            (repo_dir / ".xxn-loop" / "hints.md").write_text("仓库提示词正文", encoding="utf-8")

            (repo_dir / ".xxn-loop" / "hints.local.md").write_text("本机分仓提示正文", encoding="utf-8")

            # Loader contract preserved for doctor.py
            loaded = load_methods_for_unit("阶段", "3.1", loop_home=str(loop_home))
            self.assertTrue(Path(loaded["common_path"]).is_file())
            self.assertTrue(Path(loaded["stage_path"]).is_file())

            forge = FakeForge(root / "store.json")
            iss = forge.create_issue("team/app", "测试需求", VALID_DESIGN_MD, "alice", ["loop"])
            folded = fold_issue(iss, "alice")
            _, body, _ = render_brief_body(
                folded,
                "阶段",
                "3.1",
                1,
                [],
                branch="loopwork/team-app-1-3.1-r1",
                loop_home=str(loop_home),
                repo_dir=repo_dir,
            )
            self.assertEqual(find_local_machine_path_leaks(body), [], f"Brief leaked local path:\n{body}")
            self.assertIn("| 档位：定型", body.splitlines()[0])
            self.assertNotIn("三档：直行 / 定型 / 实证", body)
            self.assertIn("`loop help --method common`", body)
            self.assertIn("`loop help --method delivery`", body)
            self.assertNotIn("<loop_home>/methods/", body)
            self.assertIn(".xxn-loop/hints.md", body)
            self.assertIn("<loop_home>/hints.md", body)
            self.assertNotIn("个人通用方法论正文", body)
            self.assertNotIn("个人提示词正文", body)
            self.assertNotIn("仓库提示词正文", body)
            self.assertNotIn("本机分仓提示正文", body)

    def test_cmd_design_and_receipt_omit_origin_writes_logical_origin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="干净需求", raw_markdown="需求正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                design_file = root / "draft-design.md"
                design_file.write_text(VALID_DESIGN_MD, encoding="utf-8")

                args = argparse.Namespace(
                    issue=ref,
                    file=str(design_file),
                    origin=None,
                    stage="",
                    refs="",
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                )
                with _chdir(roles["搭档"]), redirect_stdout(io.StringIO()):
                    rc = cmd_design(args, forge, cfg, write_log=wl)
                self.assertEqual(rc, 0)

                issue = forge.get_issue(ref)
                design_comments = [
                    (c, parse_comment_record(c))
                    for c in issue["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "design"
                ]
                self.assertEqual(len(design_comments), 1)
                c_obj, d_rec = design_comments[0]
                self.assertEqual(d_rec["origin"], "本地文件:draft-design.md")
                self.assertEqual(find_local_machine_path_leaks(c_obj["body"]), [])

                # Also verify receipt_bundle.py (omitted origin via --design-file & inline design.body)
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "1", "name": "需求整理", "task": "补齐需求", "done_when": ["补齐设计"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                wd = default_workdir(issue, "1", 1)
                assert isinstance(wd, str)
                Path(wd).mkdir(parents=True, exist_ok=True)
                record_entry(
                    forge, cfg, ref, "brief",
                    {
                        "key": "brief:1#1",
                        "stage": "1",
                        "attempt": 1,
                        "refs": [],
                        "title": "需求整理",
                        "session": "阶段",
                        "repos": ["team/app"],
                        "done_when": ["补齐设计"],
                        "workdir": wd,
                    },
                    "简报",
                    cwd=str(roles["调度"]),
                    write_log=wl,
                    management_command=("brief", None),
                )
                rec_file = root / "stage1-receipt.md"
                rec_file.write_text(
                    "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: 已更新设计\n---\n回执正文\n",
                    encoding="utf-8",
                )
                design_file2 = root / "stage1-design.md"
                design_file2.write_text(VALID_DESIGN_MD + "\n补充说明。\n", encoding="utf-8")
                args_rec = argparse.Namespace(
                    brief=f"{ref}:brief:1#1",
                    file=str(rec_file),
                    design_file=str(design_file2),
                    claim=None,
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                    json=False,
                )
                with _chdir(wd), redirect_stdout(io.StringIO()):
                    rc_rec = cmd_receipt(args_rec, forge, cfg, write_log=wl)
                self.assertEqual(rc_rec, 0)
                issue_after = forge.get_issue(ref)
                design_comments2 = [
                    (c, parse_comment_record(c))
                    for c in issue_after["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "design"
                ]
                self.assertEqual(len(design_comments2), 2)
                c_obj2, d_rec2 = design_comments2[-1]
                self.assertEqual(d_rec2["origin"], "本地文件:stage1-design.md")
                self.assertEqual(find_local_machine_path_leaks(c_obj2["body"]), [])

    def test_patrol_and_reconcile_bell_sanitize_local_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="巡检脱敏测试", raw_markdown="---\nrepos: [team/app, team/lib]\n---\n需求正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "1", "name": "需求整理", "task": "补齐需求", "done_when": ["完成"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                # Record a brief so patrol record can target it
                record_entry(
                    forge, cfg, ref, "brief",
                    {"key": "brief:1#1", "stage": "1", "attempt": 1, "refs": [], "title": "需求整理", "session": "阶段", "repos": ["team/app"], "done_when": ["完成"]},
                    "简报正文",
                    cwd=str(roles["调度"]),
                    write_log=wl,
                    management_command=("brief", None),
                )
                # 1) cmd_patrol --record-finding sanitizes local paths in evidence
                args_pr = argparse.Namespace(
                    issue=ref,
                    record_finding="偏离",
                    target="brief:1#1",
                    evidence=json.dumps({"log_path": "/Users/alice/.t3/userdata/session.log", "note": "见 /tmp/trace.txt"}),
                    obs_id="obs-1",
                    observed_at=None,
                    dry_run=False,
                    json=True,
                )
                spy = _WriteSpyForge(forge)
                participant = root / "lib"
                (participant / ".xxn-loop").mkdir(parents=True)
                (participant / ".xxn-loop/redact.yaml").write_text("v: 1\nterms: [PART_SECRET]", encoding="utf-8")
                cfg["repo_dirs"] = {"team/lib": str(participant)}
                for preview in (True, False):
                    args = argparse.Namespace(**{**vars(args_pr), "dry_run": preview, "evidence": '{"note":"PART_SECRET"}'})
                    with self.subTest(preview=preview), _chdir(roles["巡检"]), self.assertRaisesRegex(ValidationError, "外发敏感词"):
                        cmd_patrol(args, spy, cfg, write_log=wl)
                    self.assertEqual(spy.write_calls, [])
                with _chdir(roles["巡检"]), _blocked_by_dictionary(self, env, spy):
                    cmd_patrol(argparse.Namespace(**{**vars(args_pr), "evidence": "SENSITIVE_TOKEN"}), spy, cfg, write_log=wl)
                (Path(env["XXN_LOOP_HOME"]) / "redact.yaml").write_text("v: 1\nterms: [SENSITIVE_TOKEN]", encoding="utf-8")
                buf = io.StringIO()
                with _chdir(roles["巡检"]), redirect_stdout(buf):
                    rc = cmd_patrol(args_pr, forge, cfg, write_log=wl)
                self.assertEqual(rc, 0)
                issue = forge.get_issue(ref)
                patrol_comments = [
                    c for c in issue["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "patrol"
                ]
                self.assertEqual(len(patrol_comments), 1)
                self.assertEqual(find_local_machine_path_leaks(patrol_comments[0]["body"]), [])

                # 2) _record_reconcile_mismatch_bell sanitizes local paths in mismatch reason
                bell_res = _record_reconcile_mismatch_bell(
                    forge,
                    cfg,
                    ref,
                    "close-step:mark_ended",
                    [{"category": "worktree_warning", "target": "brief:1#1", "reason": "SENSITIVE_TOKEN 标记残留（路径：/var/folders/ab/cd/T/wt/.git/xxn-loop.json）"}],
                    str(roles["调度"]),
                    write_log=wl,
                )
                self.assertEqual(bell_res["status"], "新记")
                issue2 = forge.get_issue(ref)
                bell_comments = [
                    c for c in issue2["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("kind") == "bell"
                ]
                self.assertEqual(len(bell_comments), 1)
                self.assertNotIn("SENSITIVE_TOKEN", bell_comments[0]["body"])
                self.assertEqual(find_local_machine_path_leaks(bell_comments[0]["body"]), [])

                # 3) cmd_patrol auto-reconcile sanitizes local paths in reconcile_issues
                # Inject an unlogged comment so reconcile reports a mismatch; also inject a local path in comment body?
                # Better: verify cmd_patrol dry_run + write path via synthetic mismatch in reconcile_issue_with_state
                from unittest.mock import patch
                from xxn_lite_loop.reconcile import ReconcileReport

                fake_report = ReconcileReport(
                    issue=ref,
                    ok=False,
                    snapshot_max_comment_id=0,
                    mismatches=[
                        {
                            "category": "worktree_warning",
                            "target": "brief:1#1",
                            "path": "/Users/alice/wt/.git/xxn-loop.json",
                            "reason": "SENSITIVE_TOKEN worktree 标记异常（路径：/Users/alice/wt/.git/xxn-loop.json）",
                        }
                    ],
                    pending_duplicates=[],
                    checks={},
                )
                args_patrol = argparse.Namespace(issue=ref, dry_run=False, json=True, no_cache=True)
                cur_issue = forge.get_issue(ref)
                cur_folded = fold_issue(cur_issue, "alice")
                with patch("xxn_lite_loop.patrol.reconcile_issue_with_state", return_value=(fake_report, cur_folded, set())):
                    with _chdir(roles["巡检"]), redirect_stdout(io.StringIO()):
                        rc_p = cmd_patrol(args_patrol, forge, cfg, write_log=wl)
                self.assertEqual(rc_p, 0)
                issue3 = forge.get_issue(ref)
                rec_patrols = [
                    c for c in issue3["comments"]
                    if isinstance(parse_comment_record(c), dict)
                    and parse_comment_record(c).get("kind") == "patrol"
                    and parse_comment_record(c).get("finding") == "对账不符"
                ]
                self.assertEqual(len(rec_patrols), 1)
                self.assertNotIn("SENSITIVE_TOKEN", rec_patrols[0]["body"])
                self.assertEqual(find_local_machine_path_leaks(rec_patrols[0]["body"]), [])
                self.assertIn("<redacted-local-path>", rec_patrols[0]["body"])

    def test_retro_report_and_redact_cover_all_local_path_patterns(self) -> None:
        base_report = {
            "v": 1,
            "plan_id": "plan-p2c",
            "source_issues": ["team/app#1"],
            "items": [
                {
                    "id": "R-1",
                    "metric_evidence": "count=2",
                    "root_cause_category": "工程规范与基建",
                    "fix_layer": "工程结构/校验/CI",
                    "destination": "工程",
                    "delivery_mode": "issue",
                    "proposal": "加固路径检查",
                    "title": "加固检查",
                    "body": "复现见 /var/folders/ab/cd/T/run.log",
                    "target": {"forge_kind": "fake", "host": "github.com", "repo": "team/app"},
                }
            ],
            "repeated_noncompliance": [
                {
                    "rule_name": "path-leak",
                    "occurrences": 2,
                    "counterexample_summary": "日志位于 /.t3/userdata/providers/a.log 未脱敏",
                    "item_id": "R-1",
                    "can_harden": True,
                    "harden_proposal": "补静态预检",
                }
            ],
        }
        res = validate_retro_report(base_report)
        self.assertFalse(res.ok)
        self.assertTrue(any("body" in e for e in res.errors), res.errors)
        self.assertTrue(any("counterexample_summary" in e for e in res.errors), res.errors)

        vocab = extract_sensitive_terms([])
        raw = r"详见 /.t3/userdata/x, /antigravity-acp/y, site-packages/xxn_lite_loop/z, /tmp/a, AppData\Local\Temp\b"
        chk = verify_redacted_for_outbound(raw, vocab)
        self.assertFalse(chk.ok)
        self.assertIn("local_abs_path", {v["rule"] for v in chk.violations})
        red = redact_text(raw, vocab)
        self.assertEqual(find_local_machine_path_leaks(red.redacted_text), [])
        self.assertTrue(verify_redacted_for_outbound(red.redacted_text, vocab).ok)


class TestLegacyBriefWorkdirBoundary(unittest.TestCase):
    def test_brief_workdir_strict_allow_and_reject_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="旧模式简报测试", raw_markdown="需求正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "1", "name": "需求整理", "task": "补齐需求", "done_when": ["补齐设计"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                issue = forge.get_issue(ref)
                valid_wd = default_workdir(issue, "3.1", 1)
                self.assertIsInstance(valid_wd, str)

                # 1) Valid legacy brief.workdir + clean body -> ALLOWED
                brief_rec = {
                    "kind": "brief",
                    "stage": "3.1",
                    "attempt": 1,
                    "repos": ["team/app"],
                    "workdir": valid_wd,
                }
                self.assertTrue(is_valid_legacy_brief_workdir(ref, brief_rec, allowed_repos=["team/app"]))
                # Missing both brief.repos and allowed_repos MUST fail closed
                self.assertFalse(
                    is_valid_legacy_brief_workdir(
                        ref,
                        {"kind": "brief", "stage": "3.1", "attempt": 1, "workdir": valid_wd},
                    )
                )
                checked_copy = prepare_record_for_leak_check(ref, brief_rec, allowed_repos=["team/app"])
                self.assertNotIn("workdir", checked_copy)

                res = record_entry(
                    forge, cfg, ref, "brief",
                    {
                        "key": "brief:3.1#1",
                        "stage": "3.1",
                        "attempt": 1,
                        "refs": [],
                        "title": "核心实现",
                        "session": "阶段",
                        "repos": ["team/app"],
                        "done_when": ["通过测试"],
                        "workdir": valid_wd,
                    },
                    "干净的简报正文",
                    cwd=str(roles["调度"]),
                    write_log=wl,
                    management_command=("brief", None),
                )
                self.assertEqual(res["status"], "新记")

                # 2) Valid legacy brief.workdir BUT leaking body -> REJECTED with 0 writes
                spy = _WriteSpyForge(forge)
                with self.assertRaises(ValidationError):
                    record_entry(
                        spy, cfg, ref, "brief",
                        {
                            "key": "brief:3.1#2",
                            "stage": "3.1",
                            "attempt": 2,
                            "refs": [],
                            "title": "核心实现",
                            "session": "阶段",
                            "repos": ["team/app"],
                            "done_when": ["通过测试"],
                            "workdir": default_workdir(issue, "3.1", 2),
                        },
                        "正文泄漏了 /Users/alice/secret.py",
                        cwd=str(roles["调度"]),
                        write_log=wl,
                        management_command=("brief", None),
                    )
                self.assertEqual(spy.write_calls, [])

                # 3) Invalid workdirs: wrong issue / wrong unit / wrong attempt / wrong repo / extra subpath / non-legacy
                bad_workdirs = [
                    default_workdir({"repo": "team/app", "number": 999}, "3.1", 2),
                    default_workdir(issue, "3.2", 2),
                    default_workdir(issue, "3.1", 9),
                    f"{valid_wd}extra-subdir/",
                    "/Users/alice/arbitrary/project/",
                    {"team/app": default_workdir({"repo": "team/other", "number": 1}, "3.1", 2)},
                ]
                for bad_wd in bad_workdirs:
                    with self.subTest(bad_wd=bad_wd):
                        self.assertFalse(
                            is_valid_legacy_brief_workdir(
                                ref,
                                {"kind": "brief", "stage": "3.1", "attempt": 2, "repos": ["team/app"], "workdir": bad_wd},
                            )
                        )
                        spy2 = _WriteSpyForge(forge)
                        with self.assertRaises(ValidationError):
                            record_entry(
                                spy2, cfg, ref, "brief",
                                {
                                    "key": "brief:3.1#2",
                                    "stage": "3.1",
                                    "attempt": 2,
                                    "refs": [],
                                    "title": "核心实现",
                                    "session": "阶段",
                                    "repos": ["team/app"],
                                    "done_when": ["通过测试"],
                                    "workdir": bad_wd,
                                },
                                "干净正文",
                                cwd=str(roles["调度"]),
                                write_log=wl,
                                management_command=("brief", None),
                            )
                        self.assertEqual(spy2.write_calls, [])

                # 3b) Omitted brief.repos + matching attempt + wrong part_repo workdir MUST be rejected directly
                # (including under non-temp/non-Users roots like /private/var/tmp/..., in BOTH dry_run and live write)
                valid_wd_att2 = default_workdir(issue, "3.1", 2)
                assert isinstance(valid_wd_att2, str)
                wrong_part_wd_att2 = valid_wd_att2.replace("/team+app/", "/team+other/")
                wrong_part_custom_root = "/private/var/tmp/custom-loop-home/work/team+app-1/3.1#2/team+other/"
                for candidate_bad_wd in (wrong_part_wd_att2, wrong_part_custom_root):
                    self.assertFalse(
                        is_valid_legacy_brief_workdir(
                            ref,
                            {"kind": "brief", "stage": "3.1", "attempt": 2, "workdir": candidate_bad_wd},
                            allowed_repos=["team/app"],
                        )
                    )
                    for is_dry in (True, False):
                        spy_omit = _WriteSpyForge(forge)
                        with self.assertRaises(ValidationError) as ctx_omit:
                            record_entry(
                                spy_omit, cfg, ref, "brief",
                                {
                                    "key": "brief:3.1#2",
                                    "stage": "3.1",
                                    "attempt": 2,
                                    "refs": [],
                                    "title": "核心实现",
                                    "session": "阶段",
                                    "done_when": ["通过测试"],
                                    "workdir": candidate_bad_wd,
                                },
                                "干净正文",
                                cwd=str(roles["调度"]),
                                dry_run=is_dry,
                                write_log=wl,
                                management_command=("brief", None),
                            )
                        self.assertIn("brief.workdir", str(ctx_omit.exception))
                        self.assertEqual(spy_omit.write_calls, [])

                # 4) Non-brief record MUST NEVER exempt legacy workdir paths
                spy3 = _WriteSpyForge(forge)
                with self.assertRaises(ValidationError):
                    record_entry(
                        spy3, cfg, ref, "bell",
                        {"key": "bell:leak-wd", "stage": "", "refs": [], "to": "搭档", "for": "test"},
                        f"工作目录 {valid_wd}",
                        cwd=str(roles["调度"]),
                        write_log=wl,
                        management_command=("record", "bell"),
                    )
                self.assertEqual(spy3.write_calls, [])


@contextmanager
def _blocked_by_dictionary(case, env, spy, word="SENSITIVE_TOKEN"):
    home = Path(env["XXN_LOOP_HOME"])
    dictionary = home / "redact.yaml"
    dictionary.write_text(f"v: 1\nterms: [{word}]", encoding="utf-8")
    log = home / "write-log.jsonl"
    before = log.read_bytes() if log.exists() else None
    spy.write_calls.clear()
    try:
        with case.assertRaisesRegex(ValidationError, "外发敏感词") as error:
            yield
        case.assertNotIn(word, str(error.exception))
        case.assertEqual(spy.write_calls, [])
        case.assertEqual(before, log.read_bytes() if log.exists() else None)
    finally:
        dictionary.unlink()


class TestAllSevenEntrypointsZeroRemoteWrites(unittest.TestCase):
    """Counterexample proofs: every one of the 7 outbound entrypoints performs 0 remote writes on leak."""

    def test_entrypoint_1_new_issue_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            spy = _WriteSpyForge(forge)
            with _EnvGuard(env):
                for title, md in (
                    ("修复 /Users/alice/app.py 问题", "干净正文"),
                    ("干净标题", "详见 /tmp/secret.md"),
                    ("干净标题", "详见 /users/alice/private.log"),
                    ("干净标题", r'详见 {"path":"\/Users\/alice\/private.log"}'),
                    ("干净标题", "详见 https://example.org/?file=/Users/alice/private.txt"),
                    ("干净标题", "详见 https://example.org/page?file=/opt/antigravity-acp/brain/private.txt"),
                    ("干净标题", "详见 https://example.org/page#/usr/lib/python3.12/site-packages/xxn_lite_loop/secret.py"),
                    ("干净标题", "---\nbrought:\n  需求说明: /home/bob/spec.md\n  设计: 无\n  测试期望: 无\n  阶段拆分: 无\n---\n干净正文"),
                ):
                    spy.write_calls.clear()
                    with self.assertRaises(ValidationError) as ctx_err:
                        create_demand_issue_with_intake(
                            spy, cfg, repo="team/app", title=title, raw_markdown=md, cwd=str(roles["搭档"]), write_log=wl
                        )
                    self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                    self.assertEqual(spy.write_calls, [], f"Leaked write for title={title!r}")

                # Normal repo URLs and repo-relative paths MUST be allowed (Finding 5)
                ok_created = create_demand_issue_with_intake(
                    forge,
                    cfg,
                    repo="team/app",
                    title="文档引用正常路径",
                    raw_markdown=(
                        "参考 https://github.com/example/repo/tree/main/site-packages/xxn_lite_loop/example.py "
                        "与 docs/site-packages/xxn_lite_loop/README.md"
                    ),
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                )
                self.assertTrue(ok_created["issue"].startswith("team/app#"))

    def test_entrypoint_2_ledger_sync_zero_label_and_comment_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                # Seed a historical issue whose title contains a local path directly in FakeForge
                iss = forge.create_issue("team/app", "历史标题 /Users/alice/old.py", "正文", "alice", ["loop"])
                ref = iss["ref"]
                spy = _WriteSpyForge(forge)
                with self.assertRaises(ValidationError) as ctx_err:
                    _sync_labels_and_ledger(spy, ref, "alice", write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                self.assertEqual(spy.write_calls, [], "ledger_sync mutated labels or comments before leak preflight!")

                # Stage C non-fatal wrapper degrades to warning while STILL performing 0 remote writes
                warn, _ = _try_nonfatal_sync_detail(spy, ref, "alice", write_log=wl)
                self.assertIsNotNone(warn)
                self.assertEqual(spy.write_calls, [])

    def test_entrypoint_3_pr_create_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="PR 预检测试", raw_markdown=VALID_DESIGN_MD, cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "1", "name": "需求整理", "task": "补齐需求", "done_when": ["补齐设计"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                issue = forge.get_issue(ref)
                wd = default_workdir(issue, "3.1", 1)
                assert isinstance(wd, str)
                Path(wd).mkdir(parents=True, exist_ok=True)
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "3.1", "name": "核心实现", "task": "完成核心改动", "done_when": ["通过测试"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "brief",
                    {
                        "key": "brief:3.1#1",
                        "stage": "3.1",
                        "attempt": 1,
                        "refs": ["plan:v1"],
                        "title": "核心实现",
                        "session": "阶段",
                        "repos": ["team/app"],
                        "done_when": ["通过"],
                        "branch": "loopwork/team-app-1-3.1-r1",
                        "workdir": wd,
                    },
                    "简报",
                    cwd=str(roles["调度"]),
                    write_log=wl,
                    management_command=("brief", None),
                )
                spy = _WriteSpyForge(forge)
                for pr_title, pr_body in (
                    ("修复 /Users/alice/app.py", "干净 PR 说明"),
                    ("干净 PR 标题", "调试日志见 /var/folders/ab/cd/T/out.log"),
                ):
                    spy.write_calls.clear()
                    args = argparse.Namespace(
                        brief=f"{ref}:brief:3.1#1",
                        claim=None,
                        title=pr_title,
                        body=pr_body,
                        body_file=None,
                        json=True,
                    )
                    with _chdir(wd), self.assertRaises(ValidationError) as ctx_err:
                        cmd_pr_create(args, spy, cfg, write_log=wl)
                    self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                    self.assertEqual(spy.write_calls, [])

                for args.title, args.body in (("SENSITIVE_TOKEN", "干净正文"), ("标题", "SENSITIVE_TOKEN")):
                    with _chdir(wd), _blocked_by_dictionary(self, env, spy):
                        cmd_pr_create(args, spy, cfg, write_log=wl)

    def test_entrypoint_4_record_entry_and_dry_run_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="记录预检测试", raw_markdown="正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                spy = _WriteSpyForge(forge)
                for is_dry in (True, False):
                    spy.write_calls.clear()
                    with self.assertRaises(ValidationError) as ctx_err:
                        record_entry(
                            spy, cfg, ref, "bell",
                            {"key": "bell:dry-leak", "stage": "", "refs": [], "to": "搭档", "for": "test"},
                            "日志在 /private/tmp/debug.log",
                            cwd=str(roles["调度"]),
                            dry_run=is_dry,
                            write_log=wl,
                            management_command=("record", "bell"),
                        )
                    self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                    self.assertEqual(spy.write_calls, [])

                loop_home = Path(env["XXN_LOOP_HOME"])
                (loop_home / "hints.md").write_text("个人提示：查看 /Users/alice/private.md", encoding="utf-8")
                (loop_home / "methods").mkdir(parents=True, exist_ok=True)
                (loop_home / "methods" / "delivery.md").write_text("个人方法：/Users/alice/secret-method.md", encoding="utf-8")
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "3.1", "name": "核心实现", "task": "完成核心改动", "done_when": ["通过测试"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                spy.write_calls.clear()
                args_brief_clean = argparse.Namespace(
                    issue=ref,
                    action=None,
                    key=None,
                    stage="3.1",
                    attempt=1,
                    session="阶段",
                    title="核心实现",
                    refs="plan:v1",
                    workdir=None,
                    branch=None,
                    repos=None,
                    json=True,
                )
                legacy = loop_home / "work/team+app-1/3.1#1/team+app"
                args_legacy = argparse.Namespace(**{**vars(args_brief_clean), "workdir": str(legacy)})
                with _chdir(roles["调度"]), _blocked_by_dictionary(self, env, spy, "loop-home"):
                    cmd_brief(args_legacy, spy, cfg, write_log=wl)
                out_clean = io.StringIO()
                with _chdir(roles["调度"]), redirect_stdout(out_clean):
                    rc_clean = cmd_brief(args_brief_clean, spy, cfg, write_log=wl)
                self.assertEqual(rc_clean, 0)
                brief_payload = json.loads(out_clean.getvalue())
                self.assertNotIn("/Users/alice/private.md", brief_payload["brief"])
                self.assertNotIn("/Users/alice/secret-method.md", brief_payload["brief"])
                self.assertEqual(find_local_machine_path_leaks(brief_payload["brief"]), [])

                spy.write_calls.clear()
                args_brief_leak = argparse.Namespace(
                    issue=ref,
                    action=None,
                    key=None,
                    stage="3.1",
                    attempt=2,
                    session="阶段",
                    title="核心实现 /Users/alice/private.md",
                    refs="plan:v1",
                    workdir=None,
                    branch=None,
                    repos=None,
                    json=True,
                )
                with _chdir(roles["调度"]), self.assertRaises(ValidationError) as ctx_err:
                    cmd_brief(args_brief_leak, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                self.assertEqual(spy.write_calls, [])

                args_brief_leak.title = "SENSITIVE_TOKEN"
                with _chdir(roles["调度"]), _blocked_by_dictionary(self, env, spy):
                    cmd_brief(args_brief_leak, spy, cfg, write_log=wl)

    def test_entrypoint_5_receipt_zero_writes_on_body_or_design_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="回执预检测试", raw_markdown="需求正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1",
                        "version": 1,
                        "tier": "直行",
                        "stages": [{"id": "1", "name": "需求整理", "task": "补齐需求", "done_when": ["补齐设计"], "repo": "team/app"}],
                        "gates": {},
                        "confirm": {"合并进基线": "关", "合并主分支": "开"},
                        "refs": [],
                    },
                    "路线",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("plan", None),
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "state": "on", "refs": []},
                    "开工",
                    cwd=str(roles["搭档"]),
                    write_log=wl,
                    management_command=("run", None),
                )
                issue = forge.get_issue(ref)
                wd = default_workdir(issue, "1", 1)
                assert isinstance(wd, str)
                Path(wd).mkdir(parents=True, exist_ok=True)
                record_entry(
                    forge, cfg, ref, "brief",
                    {
                        "key": "brief:1#1",
                        "stage": "1",
                        "attempt": 1,
                        "refs": [],
                        "title": "需求整理",
                        "session": "阶段",
                        "repos": ["team/app"],
                        "done_when": ["补齐设计"],
                        "workdir": wd,
                    },
                    "简报",
                    cwd=str(roles["调度"]),
                    write_log=wl,
                    management_command=("brief", None),
                )
                # Case A: Clean design, leaking terminal receipt body -> 0 comments AND 0 body updates!
                design_clean = root / "clean-design.md"
                design_clean.write_text(VALID_DESIGN_MD, encoding="utf-8")
                receipt_leak = root / "receipt-leak.md"
                receipt_leak.write_text(
                    "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: 已补齐设计\n---\n备注见 C:\\Users\\Alice\\notes.md\n",
                    encoding="utf-8",
                )
                spy = _WriteSpyForge(forge)
                args_a = argparse.Namespace(
                    brief=f"{ref}:brief:1#1",
                    file=str(receipt_leak),
                    design_file=str(design_clean),
                    claim=None,
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                    json=False,
                )
                with _chdir(wd), self.assertRaises(ValidationError) as ctx_err:
                    cmd_receipt(args_a, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                self.assertEqual(spy.write_calls, [])

                # Case B: Leaking design content, clean receipt body -> 0 comments AND 0 body updates!
                design_leak = root / "leak-design.md"
                design_leak.write_text(
                    VALID_DESIGN_MD + "\n参考路径：site-packages/xxn_lite_loop/methods/common.md\n",
                    encoding="utf-8",
                )
                receipt_clean = root / "receipt-clean.md"
                receipt_clean.write_text(
                    "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: 已补齐设计\n---\n干净回执正文\n",
                    encoding="utf-8",
                )
                spy.write_calls.clear()
                args_b = argparse.Namespace(
                    brief=f"{ref}:brief:1#1",
                    file=str(receipt_clean),
                    design_file=str(design_leak),
                    claim=None,
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                    json=False,
                )
                with _chdir(wd), self.assertRaises(ValidationError) as ctx_err2:
                    cmd_receipt(args_b, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err2.exception))
                self.assertEqual(spy.write_calls, [])

                receipt_leak.write_text(receipt_clean.read_text(encoding="utf-8") + "\nSENSITIVE_TOKEN", encoding="utf-8")
                design_leak.write_text(VALID_DESIGN_MD + "\nSENSITIVE_TOKEN", encoding="utf-8")
                for args in (args_a, args_b):
                    with _chdir(wd), _blocked_by_dictionary(self, env, spy):
                        cmd_receipt(args, spy, cfg, write_log=wl)

    def test_entrypoint_6_claim_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                # Seed an issue with a leaking title + intake + brief (modern ADE mode, no workdir)
                iss = forge.create_issue("team/app", "历史泄漏标题 /Users/alice/app.py", "正文", "alice", ["loop"])
                ref = iss["ref"]
                # Insert intake & brief directly into FakeForge so claim reaches Stage A preflight cleanly
                ts = now_iso()
                intake_rec = {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": ts, "owner": "alice", "source": "用户", "repos": ["team/app"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                }
                c1 = forge.add_comment(
                    ref,
                    '**【Loop】收单 · 历史泄漏标题 /Users/alice/app.py**\n\n收单\n\n<!-- loop:v1\n'
                    + json.dumps(intake_rec, ensure_ascii=False)
                    + "\n-->",
                    author="alice",
                )
                _append_write_log(ref, c1, intake_rec, write_log=wl)
                brief_rec = {
                    "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
                    "refs": [], "at": ts, "title": "需求整理", "session": "阶段", "repos": ["team/app"],
                    "done_when": ["完成"],
                }
                c2 = forge.add_comment(
                    ref,
                    '**【Loop】简报 · 历史泄漏标题 /Users/alice/app.py · 1**\n\n简报\n\n<!-- loop:v1\n'
                    + json.dumps(brief_rec, ensure_ascii=False)
                    + "\n-->",
                    author="alice",
                )
                _append_write_log(ref, c2, brief_rec, write_log=wl)

                light_dir = root / "external-agent-dir"
                light_dir.mkdir()
                spy = _WriteSpyForge(forge)
                args_claim = argparse.Namespace(
                    brief=f"{ref}:brief:1#1",
                    join=None,
                    resume_claim=None,
                    release=False,
                    repo="team/app",
                    json=True,
                )
                with _chdir(light_dir), self.assertRaises(ValidationError) as ctx_err:
                    cmd_claim(args_claim, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                self.assertEqual(spy.write_calls, [])

                with _chdir(light_dir), _blocked_by_dictionary(self, env, spy, "认领简报"):
                    cmd_claim(args_claim, spy, cfg, write_log=wl)

    def test_entrypoint_7_design_zero_writes_and_zero_companion_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="设计预检测试", raw_markdown="初始正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                spy = _WriteSpyForge(forge)

                # Case A: Leaking design body -> 0 update_issue, 0 add_comment
                bad_design = root / "bad-design.md"
                bad_design.write_text(VALID_DESIGN_MD + "\n详见 /antigravity-acp/brain/123/notes.md\n", encoding="utf-8")
                args_a = argparse.Namespace(
                    issue=ref,
                    file=str(bad_design),
                    origin=None,
                    stage="",
                    refs="",
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                )
                with _chdir(roles["搭档"]), self.assertRaises(ValidationError) as ctx_err:
                    cmd_design(args_a, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err.exception))
                self.assertEqual(spy.write_calls, [])

                bad_design.write_text(VALID_DESIGN_MD + "\nSENSITIVE_TOKEN", encoding="utf-8")
                with _chdir(roles["搭档"]), _blocked_by_dictionary(self, env, spy):
                    cmd_design(args_a, spy, cfg, write_log=wl)

                # Case B: Clean body, explicit leaking --origin -> 0 update_issue, 0 add_comment
                clean_design = root / "clean-design.md"
                clean_design.write_text(VALID_DESIGN_MD, encoding="utf-8")
                spy.write_calls.clear()
                args_b = argparse.Namespace(
                    issue=ref,
                    file=str(clean_design),
                    origin="/Users/alice/secret/design.md",
                    stage="",
                    refs="",
                    max_chars=None,
                    detail_link=None,
                    companion_out=None,
                )
                with _chdir(roles["搭档"]), self.assertRaises(ValidationError) as ctx_err2:
                    cmd_design(args_b, spy, cfg, write_log=wl)
                self.assertIn("本机绝对/临时路径泄漏", str(ctx_err2.exception))
                self.assertEqual(spy.write_calls, [])

    def test_retro_apply_zero_remote_writes_on_local_path_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge, wl, cfg, roles, env = _make_loop_env(root)
            repo_dir = root / "team-app"
            _init_git_repo(repo_dir)
            with _EnvGuard(env):
                created = create_demand_issue_with_intake(
                    forge, cfg, repo="team/app", title="复盘零写测试", raw_markdown="正文", cwd=str(roles["搭档"]), write_log=wl
                )
                ref = created["issue"]
                store_snap = (root / "store.json").read_bytes()

                # 1) Loop item leaking /.t3/userdata/ -> RedactionBlockedError (rc=2) & 0 remote writes
                loop_plan = {
                    "v": 1,
                    "plan_id": "plan-loop-leak",
                    "source_issues": [ref],
                    "items": [
                        {
                            "id": "L-1",
                            "metric_evidence": "count=1",
                            "root_cause_category": "Loop 本身",
                            "fix_layer": "工程结构/校验/CI",
                            "destination": "Loop",
                            "delivery_mode": "issue",
                            "proposal": "补全路径检查",
                            "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                            "outbound_title": "路径检查增强",
                            "outbound_body": "发现 /.t3/userdata/providers/foo.json 泄漏",
                        }
                    ],
                }
                loop_approval = {
                    "v": 1,
                    "plan_id": "plan-loop-leak",
                    "plan_sha256": compute_plan_sha256(loop_plan),
                    "items": [{"id": "L-1", "approved": True, "user_reviewed_redacted": True}],
                }
                with self.assertRaises(RedactionBlockedError):
                    apply_retro_plan(
                        loop_plan,
                        loop_approval,
                        forge=forge,
                        config=cfg,
                        write_log=wl,
                        cwd=str(roles["搭档"]),
                        env=env,
                        cli_issues=[ref],
                        repo_dirs={"team/app": repo_dir},
                    )
                self.assertEqual((root / "store.json").read_bytes(), store_snap)

                # 2) Engineering issue item leaking /tmp/ -> ValidationError (rc=1) & 0 remote writes
                eng_plan = {
                    "v": 1,
                    "plan_id": "plan-eng-leak",
                    "source_issues": [ref],
                    "items": [
                        {
                            "id": "E-1",
                            "metric_evidence": "count=1",
                            "root_cause_category": "工程规范与基建",
                            "fix_layer": "工程结构/校验/CI",
                            "destination": "工程",
                            "delivery_mode": "issue",
                            "proposal": "加固本地检查",
                            "title": "工程改进",
                            "body": "复现脚本在 /tmp/repro.sh",
                            "target": {"forge_kind": "fake", "host": "github.com", "repo": "team/app"},
                        }
                    ],
                }
                eng_approval = {
                    "v": 1,
                    "plan_id": "plan-eng-leak",
                    "plan_sha256": compute_plan_sha256(eng_plan),
                    "items": [{"id": "E-1", "approved": True}],
                }
                with self.assertRaises(ValidationError):
                    apply_retro_plan(
                        eng_plan,
                        eng_approval,
                        forge=forge,
                        config=cfg,
                        write_log=wl,
                        cwd=str(roles["搭档"]),
                        env=env,
                        cli_issues=[ref],
                        repo_dirs={"team/app": repo_dir},
                    )
                self.assertEqual((root / "store.json").read_bytes(), store_snap)

                # 3) Engineering issue item leaking local path in labels -> ValidationError in BOTH dry_run and apply (Finding 3)
                eng_label_plan = {
                    "v": 1,
                    "plan_id": "plan-eng-label-leak",
                    "source_issues": [ref],
                    "items": [
                        {
                            "id": "E-LBL",
                            "metric_evidence": "count=1",
                            "root_cause_category": "工程规范与基建",
                            "fix_layer": "工程结构/校验/CI",
                            "destination": "工程",
                            "delivery_mode": "issue",
                            "proposal": "加固标签检查",
                            "title": "工程改进",
                            "body": "干净正文",
                            "labels": ["/Users/alice/private"],
                            "target": {"forge_kind": "fake", "host": "github.com", "repo": "team/app"},
                        }
                    ],
                }
                eng_label_approval = {
                    "v": 1,
                    "plan_id": "plan-eng-label-leak",
                    "plan_sha256": compute_plan_sha256(eng_label_plan),
                    "items": [{"id": "E-LBL", "approved": True}],
                }
                self.assertFalse(validate_retro_report(eng_label_plan).ok)
                for is_dry in (True, False):
                    with self.assertRaises(ValidationError):
                        apply_retro_plan(
                            eng_label_plan,
                            eng_label_approval,
                            forge=forge,
                            config=cfg,
                            write_log=wl,
                            cwd=str(roles["搭档"]),
                            env=env,
                            cli_issues=[ref],
                            repo_dirs={"team/app": repo_dir},
                            dry_run=is_dry,
                        )
                    self.assertEqual((root / "store.json").read_bytes(), store_snap)


if __name__ == "__main__":
    unittest.main()
