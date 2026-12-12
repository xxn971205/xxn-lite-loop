"""Security & boundary tests for legacy workdir authorization without `brief.workdir` (Issue #112 PR-1.2a)."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker.indep_checker import check_after_write  # noqa: E402
from xxn_lite_loop import engine as engine_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import paths as paths_mod  # noqa: E402
from xxn_lite_loop.body_hash import issue_body_sha256  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.follow_state import _check_follow_writer_permission  # noqa: E402
from xxn_lite_loop.paths import (  # noqa: E402
    brief_legacy_workdir,
    encode_repo_path,
    encode_unit_dir_segment,
    is_cwd_within_brief_workdir,
)
from xxn_lite_loop.schema import (  # noqa: E402
    ValidationError,
    parse_comment_record,
    render_record_comment,
    validate_record,
    validate_record_core_schema,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import record_entry  # noqa: E402

OWNER = "alice"
MAIN_REPO = "o/main"
SUB_REPO = "o/sub"
EXTRA_REPO = "o/extra"
OTHER_REPO = "o/other"
TS = "2026-06-01T00:00:00Z"

DESIGN_MD = """# 门店盘点导出

## 需求目标
支持门店盘点单导出 xlsx。

## 范围
### 做
- 支持按门店导出

### 不做
- 暂不支持跨月打包

## 验收标准
- AC-1 正常导出

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 正常导出 | 点击导出 | 下载 xlsx | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 导出实现 | 单测通过 | o/main |

## 涉及仓库
- 主仓：o/main
"""


def _snapshot_comments(store_path: Path) -> dict[str, dict[int, str]]:
    data = json.loads(store_path.read_text(encoding="utf-8"))
    snap: dict[str, dict[int, str]] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            snap[ref] = {int(c["id"]): str(c.get("body", "")) for c in iss.get("comments", [])}
    return snap


def _snapshot_bodies(store_path: Path) -> dict[str, str]:
    data = json.loads(store_path.read_text(encoding="utf-8"))
    snap: dict[str, str] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            snap[ref] = str(iss.get("body", ""))
    return snap


def _snapshot_prs(store_path: Path) -> dict[str, Any]:
    data = json.loads(store_path.read_text(encoding="utf-8"))
    snap: dict[str, Any] = {}
    repo_prs: dict[str, list[dict[str, Any]]] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        if not isinstance(r_obj, dict):
            continue
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            prs = iss.get("prs")
            snap[ref] = copy.deepcopy(prs) if isinstance(prs, dict) else {}
        extra = r_obj.get("extra_prs")
        if isinstance(extra, list) and extra:
            repo_prs[repo] = copy.deepcopy([p for p in extra if isinstance(p, dict)])
    if repo_prs:
        snap["__repo_prs__"] = repo_prs
    return snap


def _diff_written_records(pre_snap: dict[str, dict[int, str]], forge: FakeForge) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []
    for repo, r_obj in (forge.data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            pre_map = pre_snap.get(ref, {})
            for c in iss.get("comments", []):
                cid = int(c["id"])
                body = str(c.get("body", ""))
                if cid not in pre_map or pre_map[cid] != body:
                    parsed = parse_comment_record(c)
                    if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
                        continue
                    written.append(
                        {
                            "issue": ref,
                            "comment_id": cid,
                            "author": c.get("author"),
                            "record": parsed if isinstance(parsed, dict) else None,
                        }
                    )
    return written


def _read_write_log_entries(wl_path: Path) -> list[dict[str, Any]]:
    if not wl_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in wl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


class TestBriefLegacyWorkdirAndSchema(unittest.TestCase):
    def test_default_workdir_moved_to_paths_and_reexported_by_engine(self) -> None:
        self.assertIs(paths_mod.default_workdir, engine_mod.default_workdir)
        self.assertIs(paths_mod.brief_legacy_workdir, brief_legacy_workdir)

    def test_brief_repos_schema_validation(self) -> None:
        base_brief: dict[str, Any] = {
            "v": 1,
            "kind": "brief",
            "key": "brief:1#1",
            "by": "调度",
            "stage": "1",
            "attempt": 1,
            "refs": [],
            "at": TS,
            "title": "Demo·需求承接",
            "session": "阶段",
            "done_when": ["C1"],
        }

        for valid_repos in (None, [MAIN_REPO], [MAIN_REPO, SUB_REPO]):
            rec = copy.deepcopy(base_brief)
            if valid_repos is not None:
                rec["repos"] = valid_repos
            validate_record(rec)
            self.assertIsNone(validate_record_core_schema(rec, strict=False))
            self.assertIsNone(validate_record_core_schema(rec, strict=True))

        validate_record(copy.deepcopy(base_brief))
        self.assertIsNone(validate_record_core_schema(base_brief, strict=True))

        invalid_values: tuple[Any, ...] = (
            None,
            [],
            MAIN_REPO,
            123,
            True,
            {},
            [""],
            ["   "],
            [MAIN_REPO, ""],
            [MAIN_REPO, "  "],
            [123],
            [None],
            [MAIN_REPO, 42],
        )
        for bad in invalid_values:
            rec = copy.deepcopy(base_brief)
            rec["repos"] = bad
            with self.subTest(bad_repos=bad):
                with self.assertRaises(ValidationError):
                    validate_record(rec)
                self.assertIsNotNone(validate_record_core_schema(rec, strict=False))
                self.assertIsNotNone(validate_record_core_schema(rec, strict=True))

    def test_brief_legacy_workdir_singleton_sub_repo_only_authorizes_participating_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "loop-home"
            home.mkdir(parents=True)
            issue = {"repo": MAIN_REPO, "number": 1}
            brief = {"kind": "brief", "key": "brief:1#1", "stage": "1", "attempt": 1, "repos": [SUB_REPO]}
            sub_dir = home / "work" / f"{encode_repo_path(MAIN_REPO)}-1" / "1#1" / encode_repo_path(SUB_REPO)
            main_dir = home / "work" / f"{encode_repo_path(MAIN_REPO)}-1" / "1#1" / encode_repo_path(MAIN_REPO)
            sub_dir.mkdir(parents=True)
            main_dir.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                expected = brief_legacy_workdir(issue, brief)
                self.assertTrue(is_cwd_within_brief_workdir(str(sub_dir), expected))
                self.assertFalse(is_cwd_within_brief_workdir(str(main_dir), expected))

    def test_brief_legacy_workdir_is_cwd_within_matrix_single_and_cross_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "loop-home"
            home.mkdir(parents=True)

            def mk(repo: str, num: int, unit: str, att: int, part_repo: str, sub: str = "") -> str:
                p = (
                    home
                    / "work"
                    / f"{encode_repo_path(repo)}-{num}"
                    / f"{encode_unit_dir_segment(unit)}#{att}"
                    / encode_repo_path(part_repo)
                )
                if sub:
                    p = p / sub
                p.mkdir(parents=True, exist_ok=True)
                return str(p)

            issue = {"repo": MAIN_REPO, "number": 1}

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                for mode, repos in (("single", [MAIN_REPO]), ("cross", [MAIN_REPO, SUB_REPO])):
                    brief_no_wd = {
                        "kind": "brief",
                        "key": "brief:3.1#1",
                        "stage": "3.1",
                        "attempt": 1,
                        "repos": repos,
                    }
                    expected = brief_legacy_workdir(issue, brief_no_wd)
                    with self.subTest(mode=mode, case="1_participating_repo"):
                        for r in repos:
                            self.assertTrue(is_cwd_within_brief_workdir(mk(MAIN_REPO, 1, "3.1", 1, r), expected))
                            self.assertTrue(
                                is_cwd_within_brief_workdir(mk(MAIN_REPO, 1, "3.1", 1, r, "src"), expected)
                            )
                    for case, bad_cwd in (
                        ("2_other_unit", mk(MAIN_REPO, 1, "3.2", 1, MAIN_REPO)),
                        ("3_other_attempt", mk(MAIN_REPO, 1, "3.1", 2, MAIN_REPO)),
                        ("4_non_participating_repo", mk(MAIN_REPO, 1, "3.1", 1, EXTRA_REPO)),
                        ("5_other_issue_same_repo", mk(MAIN_REPO, 2, "3.1", 1, MAIN_REPO)),
                        ("5_other_issue_other_repo", mk(OTHER_REPO, 1, "3.1", 1, OTHER_REPO)),
                    ):
                        with self.subTest(mode=mode, case=case):
                            self.assertFalse(is_cwd_within_brief_workdir(bad_cwd, expected))

                explicit_wd = mk(MAIN_REPO, 1, "3.1", 1, MAIN_REPO)
                hist_brief = {
                    "kind": "brief",
                    "key": "brief:3.1#1",
                    "stage": "3.1",
                    "attempt": 1,
                    "repos": [MAIN_REPO, SUB_REPO],
                    "workdir": explicit_wd,
                }
                hist_expected = brief_legacy_workdir(issue, hist_brief)
                self.assertEqual(hist_expected, explicit_wd)
                self.assertTrue(is_cwd_within_brief_workdir(explicit_wd, hist_expected))
                self.assertFalse(is_cwd_within_brief_workdir(mk(MAIN_REPO, 1, "3.1", 1, SUB_REPO), hist_expected))


class TestBriefLegacyWorkdirWritePaths(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        self.home.mkdir(parents=True)
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "forge.json"
        self.config_path = self.root / "config.json"
        self.wl_path = self.home / "write-log.jsonl"
        self.wl = JsonlWriteLogStore(self.wl_path)
        self.config = {
            "owner": OWNER,
            "repos": [MAIN_REPO, SUB_REPO, EXTRA_REPO, OTHER_REPO],
        }
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _legacy_dir(self, issue_ref: str, unit_id: str, attempt: int, part_repo: str, sub: str = "") -> Path:
        main_repo, num = issue_ref.rsplit("#", 1)
        p = (
            self.home
            / "work"
            / f"{encode_repo_path(main_repo)}-{num}"
            / f"{encode_unit_dir_segment(unit_id)}#{attempt}"
            / encode_repo_path(part_repo)
        )
        if sub:
            p = p / sub
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _append_record(self, issue_ref: str, record: dict[str, Any], body: str = "") -> dict[str, Any]:
        self.forge.reload()
        iss = self.forge.get_issue(issue_ref)
        comment_body = render_record_comment(iss["title"], record, body or record["kind"])
        c = self.forge.add_comment(issue_ref, comment_body, author=OWNER)
        self.wl.append(issue_ref, c, record)
        return c

    def _seed_issue(
        self,
        *,
        repo: str = MAIN_REPO,
        title: str = "Demo",
        repos: list[str] | None = None,
        with_follow_start: bool = False,
        stages: list[dict[str, Any]] | None = None,
    ) -> str:
        eff_repos = list(repos) if repos is not None else [repo]
        self.forge.reload()
        iss = self.forge.create_issue(repo, title, DESIGN_MD, assignee=OWNER, labels=["loop"])
        issue_ref = iss["ref"]
        dh = issue_body_sha256(DESIGN_MD)[:12]
        self._append_record(
            issue_ref,
            {
                "v": 1,
                "kind": "intake",
                "key": "intake",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "owner": OWNER,
                "source": "用户",
                "repos": eff_repos,
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            },
        )
        self._append_record(
            issue_ref,
            {
                "v": 1,
                "kind": "design",
                "key": "design:v1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "version": 1,
                "hash": dh,
                "design_hash": dh,
                "te_hash": dh,
                "origin": "issue",
                "missing": [],
            },
        )
        self._append_record(
            issue_ref,
            {
                "v": 1,
                "kind": "plan",
                "key": "plan:v1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "version": 1,
                "tier": "定型",
                "gates": {
                    "进入需求规划": "自动",
                    "进入阶段交付": "自动",
                    "进入环境验证": "自动",
                    "进入上线准备": "自动",
                },
                "confirm": {
                    "承接": "关",
                    "需求设计": "关",
                    "测试期望": "关",
                    "确认开工": "关",
                    "合并进基线": "关",
                    "合并主分支": "开",
                },
                "follow_group": "G1" if with_follow_start else None,
                "stages": stages
                if stages is not None
                else [
                    {"id": "1", "name": "需求承接", "task": "承接", "done_when": ["C1"]},
                    {"id": "2", "name": "需求规划", "task": "规划", "done_when": ["C1"]},
                    {"id": "3.1", "name": "交付1", "task": "实现1", "done_when": ["C1"]},
                    {"id": "4", "name": "环境验证", "task": "验证", "done_when": ["C1"]},
                ],
            },
        )
        self._append_record(
            issue_ref,
            {
                "v": 1,
                "kind": "run",
                "key": "run:1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": TS,
                "state": "on",
            },
        )
        if with_follow_start:
            self._append_record(
                issue_ref,
                {
                    "v": 1,
                    "kind": "follow",
                    "key": "follow:1",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "at": TS,
                    "action": "开始",
                    "group": "G1",
                },
            )
        return issue_ref

    def _seed_brief(
        self,
        issue_ref: str,
        unit_id: str,
        attempt: int,
        session: str,
        *,
        repos: list[str],
        workdir: str | dict[str, str] | None = None,
        branch: str | None = None,
        done_when: list[str] | None = None,
        refs: list[str] | None = None,
    ) -> dict[str, Any]:
        bkey = f"brief:{unit_id}#{attempt}"
        rec: dict[str, Any] = {
            "v": 1,
            "kind": "brief",
            "key": bkey,
            "by": "调度",
            "stage": unit_id,
            "attempt": attempt,
            "refs": list(refs) if refs is not None else ["plan:v1"],
            "at": TS,
            "title": f"Demo·{unit_id}",
            "session": session,
            "done_when": list(done_when or ["C1"]),
            "repos": list(repos),
        }
        if workdir is not None:
            rec["workdir"] = workdir
        if branch is not None:
            rec["branch"] = branch
        self._append_record(issue_ref, rec, body=f"简报 {bkey}")
        self.forge.register_session(f"{issue_ref}:{bkey}")
        return rec

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env_extra: dict[str, str] | None = None,
        audit_no_workdir: bool = False,
        step: str = "test",
    ) -> tuple[int, str, str]:
        pre_comments = _snapshot_comments(self.store_path)
        pre_bodies = _snapshot_bodies(self.store_path)
        pre_prs = _snapshot_prs(self.store_path)
        pre_log = _read_write_log_entries(self.wl_path)

        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        clean_env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        clean_env["XXN_LOOP_HOME"] = str(self.home)
        if env_extra:
            clean_env.update(env_extra)
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)

        stdout = out_buf.getvalue()
        stderr = err_buf.getvalue()
        if audit_no_workdir:
            self.forge.reload()
            post_bodies = _snapshot_bodies(self.store_path)
            body_changed_issues = sorted(
                k for k in (set(post_bodies) | set(pre_bodies)) if post_bodies.get(k) != pre_bodies.get(k)
            )
            post_log = _read_write_log_entries(self.wl_path)
            log_delta = post_log[len(pre_log) :]
            check_after_write(
                self.forge,
                os.path.realpath(str(self.home)),
                OWNER,
                ["loop", *argv],
                str(cwd),
                {
                    "rc": rc,
                    "stdout": stdout,
                    "stderr": stderr,
                    "written_records": _diff_written_records(pre_comments, self.forge),
                    "body_changed": bool(body_changed_issues),
                    "body_changed_issues": body_changed_issues,
                    "pre_prs": pre_prs,
                    "post_prs": _snapshot_prs(self.store_path),
                    "pre_intents": {},
                    "log_delta": log_delta,
                },
                step,
                config=self.config,
                features=("claim", "no_workdir", "wakeup"),
            )
        return rc, stdout, stderr

    def _write_file(self, directory: Path, name: str, content: str) -> Path:
        path = directory / name
        path.write_text(content.strip() + "\n", encoding="utf-8")
        return path

    def test_receipt_matrix_single_cross_and_historical(self) -> None:
        other_issue = self._seed_issue(title="Other", repos=[MAIN_REPO])
        for mode, repos, allow_repo in (
            ("single", [MAIN_REPO], MAIN_REPO),
            ("cross", [MAIN_REPO, SUB_REPO], SUB_REPO),
        ):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"Receipt-{mode}", repos=repos)
                self._seed_brief(issue_ref, "1", 1, "阶段", repos=repos)
                fq_brief = f"{issue_ref}:brief:1#1"
                rcpt_file = self._write_file(
                    self.root,
                    f"rcpt-{mode}.md",
                    "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
                )

                for label, bad_cwd in (
                    ("2_other_unit", self._legacy_dir(issue_ref, "2", 1, MAIN_REPO)),
                    ("3_other_attempt", self._legacy_dir(issue_ref, "1", 2, MAIN_REPO)),
                    ("4_non_participating_repo", self._legacy_dir(issue_ref, "1", 1, EXTRA_REPO)),
                    ("5_other_issue", self._legacy_dir(other_issue, "1", 1, MAIN_REPO)),
                ):
                    with self.subTest(mode=mode, case=label):
                        rc, _, err = self._run_cli(
                            ["receipt", "--brief", fq_brief, "--file", str(rcpt_file)], cwd=bad_cwd
                        )
                        self.assertEqual(rc, 1, f"{mode}/{label} unexpectedly succeeded: {err}")

                good_cwd = self._legacy_dir(issue_ref, "1", 1, allow_repo, "sub")
                rc, out, err = self._run_cli(
                    ["receipt", "--brief", fq_brief, "--file", str(rcpt_file)],
                    cwd=good_cwd,
                    audit_no_workdir=True,
                    step=f"receipt-{mode}-allow",
                )
                self.assertEqual(rc, 0, f"{mode} allow failed: {err}")
                self.assertIn("\t新记", out)

        hist_issue = self._seed_issue(title="Receipt-hist", repos=[MAIN_REPO, SUB_REPO])
        explicit_wd = str(self._legacy_dir(hist_issue, "1", 1, MAIN_REPO))
        self._seed_brief(hist_issue, "1", 1, "阶段", repos=[MAIN_REPO, SUB_REPO], workdir=explicit_wd)
        fq_hist = f"{hist_issue}:brief:1#1"
        rcpt_hist = self._write_file(
            self.root,
            "rcpt-hist.md",
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
        )
        rc_sub, _, _ = self._run_cli(
            ["receipt", "--brief", fq_hist, "--file", str(rcpt_hist)],
            cwd=self._legacy_dir(hist_issue, "1", 1, SUB_REPO),
        )
        self.assertEqual(rc_sub, 1)
        rc_main, out_main, err_main = self._run_cli(
            ["receipt", "--brief", fq_hist, "--file", str(rcpt_hist)],
            cwd=Path(explicit_wd),
            audit_no_workdir=True,
            step="receipt-hist-allow",
        )
        self.assertEqual(rc_main, 0, err_main)
        self.assertIn("\t新记", out_main)

    def test_ruling_matrix_single_cross_and_historical(self) -> None:
        other_issue = self._seed_issue(title="OtherRul", repos=[MAIN_REPO])
        for mode, repos, allow_repo in (
            ("single", [MAIN_REPO], MAIN_REPO),
            ("cross", [MAIN_REPO, SUB_REPO], SUB_REPO),
        ):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"Ruling-{mode}", repos=repos)
                self._seed_brief(issue_ref, "1", 1, "阶段", repos=repos)
                self._append_record(
                    issue_ref,
                    {
                        "v": 1,
                        "kind": "receipt",
                        "key": "receipt:1#1",
                        "by": "阶段",
                        "stage": "1",
                        "attempt": 1,
                        "refs": ["brief:1#1"],
                        "at": TS,
                        "status": "卡住",
                        "reason": "卡住",
                        "checks": [{"id": "C1", "ok": False, "evidence": "阻塞未完成"}],
                    },
                    body="尝试后卡住",
                )
                self._append_record(
                    issue_ref,
                    {
                        "v": 1,
                        "kind": "stopped",
                        "key": "stopped:brief:1#1",
                        "by": "调度",
                        "stage": "1",
                        "attempt": 1,
                        "refs": ["brief:1#1"],
                        "at": TS,
                        "brief": "brief:1#1",
                        "reason": "已交回",
                    },
                )
                self.forge.terminate_session(f"{issue_ref}:brief:1#1")
                ruling_unit = "裁决:receipt:1#1"
                self._seed_brief(
                    issue_ref,
                    ruling_unit,
                    1,
                    "裁决",
                    repos=repos,
                    done_when=["交回裁决记录"],
                    refs=["receipt:1#1"],
                )
                fq_ruling = f"{issue_ref}:brief:{ruling_unit}#1"
                rul_file = self._write_file(
                    self.root,
                    f"rul-{mode}.md",
                    "---\noutcome: 返工\ninstructions: 重新整理需求\n---\n裁决说明\n",
                )

                for label, bad_cwd in (
                    ("2_other_unit", self._legacy_dir(issue_ref, "裁决:receipt:2#1", 1, MAIN_REPO)),
                    ("3_other_attempt", self._legacy_dir(issue_ref, ruling_unit, 2, MAIN_REPO)),
                    ("4_non_participating_repo", self._legacy_dir(issue_ref, ruling_unit, 1, EXTRA_REPO)),
                    ("5_other_issue", self._legacy_dir(other_issue, ruling_unit, 1, MAIN_REPO)),
                ):
                    with self.subTest(mode=mode, case=label):
                        rc, _, err = self._run_cli(
                            ["ruling", "--brief", fq_ruling, "--file", str(rul_file)], cwd=bad_cwd
                        )
                        self.assertEqual(rc, 1, f"{mode}/{label} unexpectedly succeeded: {err}")

                good_cwd = self._legacy_dir(issue_ref, ruling_unit, 1, allow_repo)
                rc, out, err = self._run_cli(
                    ["ruling", "--brief", fq_ruling, "--file", str(rul_file)],
                    cwd=good_cwd,
                    audit_no_workdir=True,
                    step=f"ruling-{mode}-allow",
                )
                self.assertEqual(rc, 0, f"{mode} allow failed: {err}")
                self.assertIn("\t新记", out)

        hist_issue = self._seed_issue(title="Ruling-hist", repos=[MAIN_REPO, SUB_REPO])
        ruling_unit = "裁决:receipt:1#1"
        explicit_wd = str(self._legacy_dir(hist_issue, ruling_unit, 1, MAIN_REPO))
        self._seed_brief(
            hist_issue, ruling_unit, 1, "裁决", repos=[MAIN_REPO, SUB_REPO], workdir=explicit_wd, done_when=["交回裁决记录"]
        )
        fq_hist = f"{hist_issue}:brief:{ruling_unit}#1"
        rul_hist = self._write_file(
            self.root,
            "rul-hist.md",
            "---\noutcome: 返工\ninstructions: 返工\n---\n裁决说明\n",
        )
        rc_sub, _, _ = self._run_cli(
            ["ruling", "--brief", fq_hist, "--file", str(rul_hist)],
            cwd=self._legacy_dir(hist_issue, ruling_unit, 1, SUB_REPO),
        )
        self.assertEqual(rc_sub, 1)
        rc_main, out_main, err_main = self._run_cli(
            ["ruling", "--brief", fq_hist, "--file", str(rul_hist)],
            cwd=Path(explicit_wd),
        )
        self.assertEqual(rc_main, 0, err_main)
        self.assertIn("\t新记", out_main)

    def test_pr_create_and_body_file_matrix_single_cross_and_historical(self) -> None:
        other_issue = self._seed_issue(title="OtherPR", repos=[MAIN_REPO])
        for mode, repos in (("single", [MAIN_REPO]), ("cross", [MAIN_REPO, SUB_REPO])):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"PR-{mode}", repos=repos)
                num = issue_ref.rsplit("#", 1)[1]
                branch = f"loopwork/{encode_repo_path(MAIN_REPO)}-{num}-3.1-r1"
                self._seed_brief(issue_ref, "3.1", 1, "阶段", repos=repos, branch=branch)
                fq_brief = f"{issue_ref}:brief:3.1#1"

                for label, bad_cwd in (
                    ("2_other_unit", self._legacy_dir(issue_ref, "3.2", 1, MAIN_REPO)),
                    ("3_other_attempt", self._legacy_dir(issue_ref, "3.1", 2, MAIN_REPO)),
                    ("4_non_participating_repo", self._legacy_dir(issue_ref, "3.1", 1, EXTRA_REPO)),
                    ("5_other_issue", self._legacy_dir(other_issue, "3.1", 1, MAIN_REPO)),
                ):
                    with self.subTest(mode=mode, case=label):
                        rc, _, err = self._run_cli(
                            ["pr", "create", "--brief", fq_brief, "--title", "PR title", "--body", "ok"],
                            cwd=bad_cwd,
                        )
                        self.assertEqual(rc, 1, f"{mode}/{label} unexpectedly succeeded: {err}")

                good_cwd = self._legacy_dir(issue_ref, "3.1", 1, MAIN_REPO)
                escaped_body = self._write_file(self.root, f"outside-{mode}.md", "outside body")
                rc_esc, _, _ = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", "PR title", "--body-file", str(escaped_body)],
                    cwd=good_cwd,
                )
                self.assertEqual(rc_esc, 1)

                inside_body = self._write_file(good_cwd, "pr-body.md", "PR 变更说明")
                rc_ok, out_ok, err_ok = self._run_cli(
                    ["pr", "create", "--brief", fq_brief, "--title", "PR title", "--body-file", "pr-body.md", "--json"],
                    cwd=good_cwd,
                    audit_no_workdir=True,
                    step=f"pr-create-{mode}-allow",
                )
                self.assertEqual(rc_ok, 0, f"{mode} pr create failed: {err_ok}")
                self.assertTrue(json.loads(out_ok).get("pr"))

        hist_issue = self._seed_issue(title="PR-hist", repos=[MAIN_REPO, SUB_REPO])
        num_h = hist_issue.rsplit("#", 1)[1]
        branch_h = f"loopwork/{encode_repo_path(MAIN_REPO)}-{num_h}-3.1-r1"
        explicit_wd = self._legacy_dir(hist_issue, "3.1", 1, MAIN_REPO)
        self._seed_brief(
            hist_issue, "3.1", 1, "阶段", repos=[MAIN_REPO, SUB_REPO], workdir=str(explicit_wd), branch=branch_h
        )
        fq_hist = f"{hist_issue}:brief:3.1#1"
        rc_sub, _, _ = self._run_cli(
            ["pr", "create", "--brief", fq_hist, "--title", "Hist PR", "--body", "ok"],
            cwd=self._legacy_dir(hist_issue, "3.1", 1, SUB_REPO),
        )
        self.assertEqual(rc_sub, 1)
        hist_body = self._write_file(explicit_wd, "hist-pr-body.md", "Hist PR body")
        rc_main, out_main, err_main = self._run_cli(
            ["pr", "create", "--brief", fq_hist, "--title", "Hist PR", "--body-file", str(hist_body), "--json"],
            cwd=explicit_wd,
            audit_no_workdir=True,
            step="pr-create-hist-allow",
        )
        self.assertEqual(rc_main, 0, err_main)
        self.assertTrue(json.loads(out_main).get("pr"))

    def test_follow_record_and_send_matrix_single_cross_and_historical(self) -> None:
        send_stub = self.root / "follow_send_stub.py"
        send_stub.write_text(
            'import json, sys; sys.stdin.read(); print(json.dumps({"ok": True, "message_id": "om_stub_1"}))\n',
            encoding="utf-8",
        )
        send_env = {"XXN_LOOP_FOLLOW_TRANSPORT_CMD": f'"{sys.executable}" "{send_stub}"'}
        other_issue = self._seed_issue(title="OtherFol", repos=[MAIN_REPO], with_follow_start=True)
        for mode, repos, allow_repo in (
            ("single", [MAIN_REPO], MAIN_REPO),
            ("cross", [MAIN_REPO, SUB_REPO], SUB_REPO),
        ):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"Follow-{mode}", repos=repos, with_follow_start=True)
                self._seed_brief(issue_ref, "跟进", 1, "跟进", repos=repos, done_when=["跟进"])
                fol_file = self._write_file(
                    self.root,
                    f"fol-{mode}.md",
                    "---\naction: 摘要\ngroup: G1\n---\n跟进摘要\n",
                )
                reply_file = self._write_file(
                    self.root,
                    f"reply-{mode}.md",
                    f"【Follow-{mode}】当前进展正常，预计 12月12日下午 完成验收。",
                )
                reply_sha = hashlib.sha256(reply_file.read_bytes()).hexdigest()

                bad_cwds = (
                    ("2_other_unit", self._legacy_dir(issue_ref, "1", 1, MAIN_REPO)),
                    ("3_other_attempt", self._legacy_dir(issue_ref, "跟进", 2, MAIN_REPO)),
                    ("4_non_participating_repo", self._legacy_dir(issue_ref, "跟进", 1, EXTRA_REPO)),
                    ("5_other_issue", self._legacy_dir(other_issue, "跟进", 1, MAIN_REPO)),
                )
                for label, bad_cwd in bad_cwds:
                    with self.subTest(mode=mode, cmd="record_follow", case=label):
                        rc_rec, _, err_rec = self._run_cli(
                            ["record", "follow", "--issue", issue_ref, "--key", "follow:2", "--file", str(fol_file)],
                            cwd=bad_cwd,
                        )
                        self.assertEqual(rc_rec, 1, f"record follow {mode}/{label} unexpectedly succeeded: {err_rec}")

                    with self.subTest(mode=mode, cmd="follow_send", case=label):
                        rc_send, _, err_send = self._run_cli(
                            [
                                "follow",
                                "send",
                                "--issue",
                                issue_ref,
                                "--group",
                                "G1",
                                "--file",
                                str(reply_file),
                                "--scenario",
                                "normal",
                                "--expected-sha256",
                                reply_sha,
                            ],
                            cwd=bad_cwd,
                            env_extra=send_env,
                        )
                        self.assertEqual(rc_send, 1, f"follow send {mode}/{label} unexpectedly succeeded: {err_send}")

                good_cwd = self._legacy_dir(issue_ref, "跟进", 1, allow_repo)
                rc_rec_ok, out_rec_ok, err_rec_ok = self._run_cli(
                    ["record", "follow", "--issue", issue_ref, "--key", "follow:2", "--file", str(fol_file)],
                    cwd=good_cwd,
                    audit_no_workdir=True,
                    step=f"record-follow-{mode}-allow",
                )
                self.assertEqual(rc_rec_ok, 0, err_rec_ok)
                self.assertIn("\t新记", out_rec_ok)

                rc_send_ok, _, err_send_ok = self._run_cli(
                    [
                        "follow",
                        "send",
                        "--issue",
                        issue_ref,
                        "--group",
                        "G1",
                        "--file",
                        str(reply_file),
                        "--scenario",
                        "normal",
                        "--expected-sha256",
                        reply_sha,
                    ],
                    cwd=good_cwd,
                    env_extra=send_env,
                    audit_no_workdir=True,
                    step=f"follow-send-{mode}-allow",
                )
                self.assertEqual(rc_send_ok, 0, err_send_ok)

        hist_issue = self._seed_issue(title="Follow-hist", repos=[MAIN_REPO, SUB_REPO], with_follow_start=True)
        explicit_wd = self._legacy_dir(hist_issue, "跟进", 1, MAIN_REPO)
        self._seed_brief(
            hist_issue, "跟进", 1, "跟进", repos=[MAIN_REPO, SUB_REPO], workdir=str(explicit_wd), done_when=["跟进"]
        )
        self.forge.reload()
        folded_hist = fold_issue(self.forge.get_issue(hist_issue), OWNER)
        clean_env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        clean_env["XXN_LOOP_HOME"] = str(self.home)
        with mock.patch.dict(os.environ, clean_env, clear=True):
            ok_sub, _ = _check_follow_writer_permission(
                canonical_ref=hist_issue,
                folded=folded_hist,
                cwd=str(self._legacy_dir(hist_issue, "跟进", 1, SUB_REPO)),
                config=self.config,
                action_label="loop follow send",
            )
            self.assertFalse(ok_sub)
            ok_main, err_main = _check_follow_writer_permission(
                canonical_ref=hist_issue,
                folded=folded_hist,
                cwd=str(explicit_wd),
                config=self.config,
                action_label="loop follow send",
            )
            self.assertTrue(ok_main, err_main)

    def test_stage_design_write_matrix_single_cross_and_historical(self) -> None:
        other_issue = self._seed_issue(title="OtherDes", repos=[MAIN_REPO])
        dh2 = issue_body_sha256(DESIGN_MD + "\n# 补充\n")[:12]
        clean_env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        clean_env["XXN_LOOP_HOME"] = str(self.home)

        for mode, repos, allow_repo in (
            ("single", [MAIN_REPO], MAIN_REPO),
            ("cross", [MAIN_REPO, SUB_REPO], SUB_REPO),
        ):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"Design-{mode}", repos=repos)
                brief_rec = self._seed_brief(issue_ref, "1", 1, "阶段", repos=repos)
                design_fields = {
                    "key": "design:v2",
                    "version": 2,
                    "hash": dh2,
                    "design_hash": dh2,
                    "te_hash": dh2,
                    "origin": "issue",
                    "missing": [],
                    "refs": ["brief:1#1"],
                }

                with mock.patch.dict(os.environ, clean_env, clear=True):
                    for label, bad_cwd in (
                        ("2_other_unit", self._legacy_dir(issue_ref, "2", 1, MAIN_REPO)),
                        ("3_other_attempt", self._legacy_dir(issue_ref, "1", 2, MAIN_REPO)),
                        ("4_non_participating_repo", self._legacy_dir(issue_ref, "1", 1, EXTRA_REPO)),
                        ("5_other_issue", self._legacy_dir(other_issue, "1", 1, MAIN_REPO)),
                    ):
                        with self.subTest(mode=mode, case=label):
                            with self.assertRaises(ValidationError, msg=f"design {mode}/{label} must fail"):
                                record_entry(
                                    self.forge,
                                    self.config,
                                    issue_ref,
                                    "design",
                                    dict(design_fields),
                                    "阶段1更新设计",
                                    cwd=str(bad_cwd),
                                    verified_brief_rec=brief_rec,
                                    write_log=self.wl,
                                )

                    good_cwd = self._legacy_dir(issue_ref, "1", 1, allow_repo)
                    res = record_entry(
                        self.forge,
                        self.config,
                        issue_ref,
                        "design",
                        dict(design_fields),
                        "阶段1更新设计",
                        cwd=str(good_cwd),
                        verified_brief_rec=brief_rec,
                        write_log=self.wl,
                    )
                    self.assertEqual(res["status"], "新记")

                cli_issue = self._seed_issue(title=f"DesignCLI-{mode}", repos=repos)
                self._seed_brief(cli_issue, "1", 1, "阶段", repos=repos)
                cli_cwd = self._legacy_dir(cli_issue, "1", 1, allow_repo)
                d_file = self._write_file(cli_cwd, "design.md", DESIGN_MD + "\n补充细节\n")
                r_file = self._write_file(
                    cli_cwd,
                    "receipt.md",
                    "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n完成\n",
                )
                rc, _, err = self._run_cli(
                    ["receipt", "--brief", f"{cli_issue}:brief:1#1", "--file", str(r_file), "--design-file", str(d_file)],
                    cwd=cli_cwd,
                    audit_no_workdir=True,
                    step=f"design-cli-{mode}-allow",
                )
                self.assertEqual(rc, 0, err)

        hist_issue = self._seed_issue(title="Design-hist", repos=[MAIN_REPO, SUB_REPO])
        explicit_wd = self._legacy_dir(hist_issue, "1", 1, MAIN_REPO)
        hist_brief = self._seed_brief(
            hist_issue, "1", 1, "阶段", repos=[MAIN_REPO, SUB_REPO], workdir=str(explicit_wd)
        )
        design_fields_h = {
            "key": "design:v2",
            "version": 2,
            "hash": dh2,
            "design_hash": dh2,
            "te_hash": dh2,
            "origin": "issue",
            "missing": [],
            "refs": ["brief:1#1"],
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(ValidationError):
                record_entry(
                    self.forge,
                    self.config,
                    hist_issue,
                    "design",
                    dict(design_fields_h),
                    "设计",
                    cwd=str(self._legacy_dir(hist_issue, "1", 1, SUB_REPO)),
                    verified_brief_rec=hist_brief,
                    write_log=self.wl,
                )
            res_h = record_entry(
                self.forge,
                self.config,
                hist_issue,
                "design",
                dict(design_fields_h),
                "设计",
                cwd=str(explicit_wd),
                verified_brief_rec=hist_brief,
                write_log=self.wl,
            )
            self.assertEqual(res_h["status"], "新记")

    def test_stage_problem_write_matrix_single_cross_and_historical(self) -> None:
        other_issue = self._seed_issue(title="OtherProb", repos=[MAIN_REPO])
        clean_env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        clean_env["XXN_LOOP_HOME"] = str(self.home)

        for mode, repos, allow_repo in (
            ("single", [MAIN_REPO], MAIN_REPO),
            ("cross", [MAIN_REPO, SUB_REPO], SUB_REPO),
        ):
            with self.subTest(mode=mode):
                issue_ref = self._seed_issue(title=f"Problem-{mode}", repos=repos)
                brief_rec = self._seed_brief(issue_ref, "4", 1, "阶段", repos=repos)
                prob_fields = {
                    "key": "problem:P1",
                    "pid": "P1",
                    "triage": "修",
                    "state": "待修",
                    "baseline": f"loop/{encode_repo_path(MAIN_REPO)}-1-main",
                    "refs": ["brief:4#1"],
                }

                with mock.patch.dict(os.environ, clean_env, clear=True):
                    for label, bad_cwd in (
                        ("2_other_unit", self._legacy_dir(issue_ref, "2", 1, MAIN_REPO)),
                        ("3_other_attempt", self._legacy_dir(issue_ref, "4", 2, MAIN_REPO)),
                        ("4_non_participating_repo", self._legacy_dir(issue_ref, "4", 1, EXTRA_REPO)),
                        ("5_other_issue", self._legacy_dir(other_issue, "4", 1, MAIN_REPO)),
                    ):
                        with self.subTest(mode=mode, case=label):
                            with self.assertRaises(ValidationError, msg=f"problem {mode}/{label} must fail"):
                                record_entry(
                                    self.forge,
                                    self.config,
                                    issue_ref,
                                    "problem",
                                    dict(prob_fields),
                                    "阶段4发现问题",
                                    cwd=str(bad_cwd),
                                    verified_brief_rec=brief_rec,
                                    write_log=self.wl,
                                )

                    good_cwd = self._legacy_dir(issue_ref, "4", 1, allow_repo)
                    res = record_entry(
                        self.forge,
                        self.config,
                        issue_ref,
                        "problem",
                        dict(prob_fields),
                        "阶段4发现问题",
                        cwd=str(good_cwd),
                        verified_brief_rec=brief_rec,
                        write_log=self.wl,
                    )
                    self.assertEqual(res["status"], "新记")

                cli_issue = self._seed_issue(
                    title=f"ProblemCLI-{mode}",
                    repos=repos,
                    stages=[{"id": "4", "name": "环境验证", "task": "验证", "done_when": ["C1"]}],
                )
                self._seed_brief(cli_issue, "4", 1, "阶段", repos=repos)
                cli_cwd = self._legacy_dir(cli_issue, "4", 1, allow_repo)
                r4_file = self._write_file(
                    cli_cwd,
                    "receipt-4.md",
                    f"""---
status: 完成
result: 有问题
checks:
  - id: C1
    ok: true
    evidence: 已复现问题
problems:
  - pid: P1
    triage: 修
    state: 待修
    baseline: loop/{encode_repo_path(MAIN_REPO)}-1-main
    repro: 点击导出报错
---
环境验证发现问题 P1
""",
                )
                rc, _, err = self._run_cli(
                    ["receipt", "--brief", f"{cli_issue}:brief:4#1", "--file", str(r4_file)],
                    cwd=cli_cwd,
                    audit_no_workdir=True,
                    step=f"problem-cli-{mode}-allow",
                )
                self.assertEqual(rc, 0, err)

        hist_issue = self._seed_issue(title="Problem-hist", repos=[MAIN_REPO, SUB_REPO])
        explicit_wd = self._legacy_dir(hist_issue, "4", 1, MAIN_REPO)
        hist_brief = self._seed_brief(
            hist_issue, "4", 1, "阶段", repos=[MAIN_REPO, SUB_REPO], workdir=str(explicit_wd)
        )
        prob_fields_h = {
            "key": "problem:P1",
            "pid": "P1",
            "triage": "修",
            "state": "待修",
            "baseline": f"loop/{encode_repo_path(MAIN_REPO)}-1-main",
            "refs": ["brief:4#1"],
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(ValidationError):
                record_entry(
                    self.forge,
                    self.config,
                    hist_issue,
                    "problem",
                    dict(prob_fields_h),
                    "问题",
                    cwd=str(self._legacy_dir(hist_issue, "4", 1, SUB_REPO)),
                    verified_brief_rec=hist_brief,
                    write_log=self.wl,
                )
            res_h = record_entry(
                self.forge,
                self.config,
                hist_issue,
                "problem",
                dict(prob_fields_h),
                "问题",
                cwd=str(explicit_wd),
                verified_brief_rec=hist_brief,
                write_log=self.wl,
            )
            self.assertEqual(res_h["status"], "新记")


if __name__ == "__main__":
    unittest.main()
