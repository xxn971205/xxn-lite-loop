"""PR-1.2b contract & regression tests: new briefs omit workdir, emit repos/claim_command/baseline_branch,
resolve hints.md from mapped repo_dirs, validate new/legacy brief formats, preserve 0.4 replay orthogonality,
and verify offline GitLab multi-level subgroup + custom-port MR flows across legacy and claimed worktrees."""

from __future__ import annotations

import argparse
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
from urllib.parse import unquote, urlsplit

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker.indep_checker import check_after_next, check_after_write  # noqa: E402
from test_forge_gitlab import _OfflineGitLabServer, _http_bytes, _parse_glab_cmd  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.action_recheck import collect_eval_inputs_with_faults  # noqa: E402
from xxn_lite_loop.commands_claim import cmd_claim  # noqa: E402
from xxn_lite_loop.commands_pr import cmd_pr_create  # noqa: E402
from xxn_lite_loop.receipt import cmd_receipt  # noqa: E402
from xxn_lite_loop.commands_session import cmd_brief, cmd_stop  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.engine import fold_issue, loop_next, render_brief_body  # noqa: E402
from xxn_lite_loop.forge import UnavailableHostSessionStore  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.messages import load_template, validate_brief_text  # noqa: E402
from xxn_lite_loop.paths import default_workdir  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import record_entry  # noqa: E402

OWNER = "alice"
EXPECTED_OPEN_THEN = "用 record 打印的简报全文开一个顶层会话，标题如上；会话先在参与仓执行简报中的认领命令再干活"
EXPECTED_LIGHT_OPEN_THEN = "用 record 打印的简报全文开一个顶层会话，标题如上；非代码单元走轻量认领（workspace_mode=light），直接执行简报中的认领命令，禁止自造多余 worktree 或干活分支"

FULL_DESIGN_MD = """# 测试设计

## 需求目标
验证新简报去 workdir 与输出契约。

## 范围
### 做
- 支持无 workdir 新简报契约

### 不做
- 不删旧目录兼容

## 验收标准
- AC-1 输出 repos 与 claim_command

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 常规开会话 | 运行 loop next 与 loop brief | 输出无 workdir 且含 repos 与 claim_command | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 后端实现 | 单测通过 | org/backend |
| S-2 | 前端联调 | 单测通过 | org/frontend |

## 涉及仓库
- 主仓：org/backend
- 参与仓：org/frontend
"""


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Alice",
        "GIT_AUTHOR_EMAIL": "alice@example.test",
        "GIT_COMMITTER_NAME": "Alice",
        "GIT_COMMITTER_EMAIL": "alice@example.test",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


class _OfflineGitLabWithBranchesServer(_OfflineGitLabServer):
    """Extends _OfflineGitLabServer with project metadata and repository/branches endpoints (100% offline)."""

    def __init__(self, *, host: str, scheme: str = "https", auth_user: str = "alice") -> None:
        super().__init__(host=host, scheme=scheme, auth_user=auth_user)
        self.branches: dict[str, dict[str, str]] = {}

    def seed_branch(self, repo: str, branch: str, sha: str) -> None:
        self.branches.setdefault(repo, {})[branch] = sha

    def runner(self, cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raw_cmd = list(cmd)
        if raw_cmd[:3] != ["glab", "config", "get"]:
            _, method, endpoint, _, payload = _parse_glab_cmd(raw_cmd, kwargs.get("input"))
            parsed = urlsplit(endpoint)
            parts = parsed.path.lstrip("/").split("/")
            if len(parts) == 2 and parts[0] == "projects" and method == "GET":
                repo = unquote(parts[1])
                return subprocess.CompletedProcess(
                    raw_cmd,
                    0,
                    stdout=_http_bytes(
                        "HTTP/1.1 200 OK",
                        {"id": self._project_id(repo), "default_branch": "main", "path_with_namespace": repo},
                    ),
                    stderr=b"",
                )
            if len(parts) >= 4 and parts[0] == "projects" and parts[2] == "repository" and parts[3] == "branches":
                repo = unquote(parts[1])
                repo_branches = self.branches.setdefault(repo, {"main": "1" * 40})
                if len(parts) == 5 and method == "GET":
                    bname = unquote(parts[4])
                    sha = repo_branches.get(bname)
                    if sha is None:
                        return subprocess.CompletedProcess(
                            raw_cmd, 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Branch Not Found"}), stderr=b""
                        )
                    return subprocess.CompletedProcess(
                        raw_cmd, 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"name": bname, "commit": {"id": sha}}), stderr=b""
                    )
                if len(parts) == 4 and method == "POST":
                    body = payload if isinstance(payload, dict) else {}
                    bname = str(body.get("branch") or "")
                    ref = str(body.get("ref") or "main")
                    if bname in repo_branches:
                        return subprocess.CompletedProcess(
                            raw_cmd, 1, stdout=_http_bytes("HTTP/1.1 400 Bad Request", {"message": "Branch already exists"}), stderr=b""
                        )
                    sha = repo_branches.get(ref, "1" * 40)
                    repo_branches[bname] = sha
                    return subprocess.CompletedProcess(
                        raw_cmd, 0, stdout=_http_bytes("HTTP/1.1 201 Created", {"name": bname, "commit": {"id": sha}}), stderr=b""
                    )
        res = super().runner(cmd, **kwargs)
        if b"Date: Sun, 06 Dec 2026 12:00:00 GMT" in res.stdout:
            res = subprocess.CompletedProcess(
                res.args,
                res.returncode,
                stdout=res.stdout.replace(b"Date: Sun, 06 Dec 2026 12:00:00 GMT", b"Date: Sun, 06 Dec 2026 12:02:00 GMT"),
                stderr=res.stderr,
            )
        return res


class TestBriefNoWorkdirContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        self.enterContext(mock.patch.dict(os.environ, XXN_LOOP_HOME=str(self.home)))
        for role in ("搭档", "调度", "巡检", "跟进"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.home / "config.json"
        self.config_data: dict[str, Any] = {
            "owner": OWNER,
            "repos": ["org/backend", "org/frontend"],
        }
        self._write_config()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_config(self) -> None:
        self.config_path.write_text(json.dumps(self.config_data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _run_cli(self, argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        env_patch = {
            "XXN_LOOP_HOME": str(self.home),
            "XXN_LOOP_STORE": str(self.store_path),
            "XXN_LOOP_CONFIG": str(self.config_path),
        }
        try:
            os.chdir(cwd)
            full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
            with mock.patch.dict(os.environ, env_patch), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _create_issue(
        self,
        *,
        repo: str = "org/backend",
        title: str = "新简报契约",
        intake_repos: list[str] | None = None,
        stages: list[tuple[str, str] | tuple[str, str, str]] | None = None,
        design_md: str = FULL_DESIGN_MD,
    ) -> str:
        partner = self.home / "roles" / "搭档"
        req_file = self.root / f"req_{abs(hash((repo, title, tuple(intake_repos or ()))))}.md"
        if intake_repos is not None:
            fm = f"---\nrepos: {json.dumps(intake_repos, ensure_ascii=False)}\n---\n"
        else:
            fm = ""
        req_file.write_text(fm + design_md, encoding="utf-8")
        rc, out, err = self._run_cli(
            ["new", "--repo", repo, "--title", title, "--file", str(req_file)],
            cwd=partner,
        )
        self.assertEqual(rc, 0, err)
        issue_ref = json.loads(out)["issue"]

        design_file = self.root / f"design_{issue_ref.replace('/', '_').replace('#', '_')}.md"
        design_file.write_text(design_md, encoding="utf-8")
        rc, _, err = self._run_cli(["design", "--issue", issue_ref, "--file", str(design_file)], cwd=partner)
        self.assertEqual(rc, 0, err)

        st_list = stages or [("1", "需求承接"), ("3.1", "后端实现"), ("3.2", "前端联调"), ("4", "环境验证")]
        st_blocks: list[str] = []
        for item in st_list:
            sid, sname = item[0], item[1]
            repo_line = f'\n    repo: "{item[2]}"' if len(item) > 2 else ""
            st_blocks.append(
                f'  - id: "{sid}"\n    name: "{sname}"{repo_line}\n    task: "完成{sname}"\n    done_when:\n      - "验收通过"'
            )
        st_yaml = "\n".join(st_blocks)
        plan_file = self.root / f"plan_{issue_ref.replace('/', '_').replace('#', '_')}.md"
        plan_file.write_text(
            "---\n"
            "version: 1\n"
            "tier: 定型\n"
            "retro: false\n"
            "gates:\n"
            "  进入需求规划: 自动\n"
            "  进入阶段交付: 自动\n"
            "  进入环境验证: 自动\n"
            "confirm:\n"
            "  承接: 关\n"
            "  需求设计: 关\n"
            "  测试期望: 关\n"
            "  确认开工: 关\n"
            "  合并进基线: 关\n"
            f"stages:\n{st_yaml}\n"
            "---\n规划 v1\n",
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(["record", "plan", "--issue", issue_ref, "--file", str(plan_file)], cwd=partner)
        self.assertEqual(rc, 0, err)

        run_file = self.root / f"run_{issue_ref.replace('/', '_').replace('#', '_')}.md"
        run_file.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
        rc, _, err = self._run_cli(["record", "run", "--issue", issue_ref, "--file", str(run_file)], cwd=partner)
        self.assertEqual(rc, 0, err)
        return issue_ref

    def _drain_auto_confirms(self, issue_ref: str) -> dict[str, Any]:
        sched = self.home / "roles" / "调度"
        for _ in range(8):
            rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
            self.assertEqual(rc, 0, err)
            nx = json.loads(out)
            if nx["actions"] and nx["actions"][0]["type"] == "记确认（自动通过）":
                rc, _, err = self._run_cli(["record", "confirm", "--action", nx["actions"][0]["key"]], cwd=sched)
                self.assertEqual(rc, 0, err)
                continue
            return nx
        raise AssertionError("auto-confirm loop did not converge")

    def test_next_action_and_brief_contract_non_merge_vs_merge_and_dedup(self) -> None:
        """D1.1-D1.4: loop next & loop brief (新记 + 已存在) omit workdir, emit repos/claim_command/baseline_branch."""
        sched = self.home / "roles" / "调度"
        # Duplicate repos in intake must be deduplicated in order
        issue_ref = self._create_issue(
            title="去重多仓",
            intake_repos=["org/backend", "org/frontend", "org/backend"],
            stages=[("1", "需求承接"), ("3.1", "后端实现")],
        )

        # 1) Non-merge unit (stage 1)
        nx1 = self._drain_auto_confirms(issue_ref)
        act1 = nx1["actions"][0]
        self.assertEqual(act1["type"], "开会话")
        self.assertNotIn("workdir", act1)
        self.assertNotIn("baseline_branch", act1)
        self.assertEqual(act1["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(act1["workspace_mode"], "light")
        self.assertEqual(act1["claim_command"], f"loop claim --brief {issue_ref}:brief:1#1")
        self.assertEqual(act1["then"], EXPECTED_LIGHT_OPEN_THEN)

        forge = FakeForge(self.store_path)
        check_after_next(forge, self.home, OWNER, issue_ref, nx1, "next:stage1", config=self.config_data)

        rc, out_b1, err_b1 = self._run_cli(["brief", "--action", act1["key"]], cwd=sched)
        self.assertEqual(rc, 0, err_b1)
        b1 = json.loads(out_b1)
        self.assertEqual(b1["status"], "新记")
        self.assertNotIn("workdir", b1)
        self.assertNotIn("baseline_branch", b1)
        self.assertEqual(b1["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(b1["claim_command"], f"loop claim --brief {issue_ref}:brief:1#1")
        self.assertIn(f"仓库：org/backend、org/frontend | 认领：`loop claim --brief {issue_ref}:brief:1#1`", b1["brief"].splitlines()[0])
        self.assertNotIn("工作目录：", b1["brief"])
        self.assertIn(f"多仓需求：目标仓认领后，其余参与仓在各自 worktree 执行 `loop claim --brief {issue_ref}:brief:1#1 --join '<根认领ID>'`。", b1["brief"])
        self.assertEqual(validate_brief_text(b1["brief"], session="阶段", unit_id="1"), [])

        # Ledger record omits workdir / baseline_branch / claim_command, stores repos
        forge.reload()
        rec1 = fold_issue(forge.get_issue(issue_ref), OWNER).by_key["brief:1#1"]
        self.assertNotIn("workdir", rec1)
        self.assertNotIn("baseline_branch", rec1)
        self.assertNotIn("claim_command", rec1)
        self.assertEqual(rec1["repos"], ["org/backend", "org/frontend"])
        check_after_write(
            forge,
            self.home,
            OWNER,
            ["loop", "brief", "--action", act1["key"]],
            sched,
            {"rc": 0, "stdout": out_b1, "records": [rec1], "body_changed": False},
            "brief:1#1",
            config=self.config_data,
        )

        # 2) 0.4 replay orthogonality: change personal hints.md, re-run brief -> exact persisted body + same contract
        (self.home / "hints.md").write_text("# 个人新增提示\n- AFTER_PERSIST_MARKER\n", encoding="utf-8")
        rc_ex, out_ex, err_ex = self._run_cli(["brief", "--action", act1["key"]], cwd=sched)
        self.assertEqual(rc_ex, 0, err_ex)
        b1_ex = json.loads(out_ex)
        self.assertEqual(b1_ex["status"], "已存在")
        self.assertNotIn("workdir", b1_ex)
        self.assertNotIn("baseline_branch", b1_ex)
        self.assertEqual(b1_ex["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(b1_ex["claim_command"], f"loop claim --brief {issue_ref}:brief:1#1")
        self.assertEqual(b1_ex["brief"], b1["brief"])
        self.assertNotIn("AFTER_PERSIST_MARKER", b1_ex["brief"])

        # Manual dedup repeat without --action also replays persisted body and omits workdir
        rc_rep, out_rep, err_rep = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "1", "--attempt", "1"],
            cwd=sched,
        )
        self.assertEqual(rc_rep, 0, err_rep)
        b1_rep = json.loads(out_rep)
        self.assertEqual(b1_rep["status"], "已存在")
        self.assertTrue(b1_rep["dedup"])
        self.assertNotIn("workdir", b1_rep)
        self.assertEqual(b1_rep["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(b1_rep["claim_command"], f"loop claim --brief {issue_ref}:brief:1#1")
        self.assertEqual(b1_rep["brief"], b1["brief"])

        # 3) Merge unit (stage 3.1) -> includes baseline_branch + git push refspec + ref_notes baseline without header dup
        single_design = FULL_DESIGN_MD.replace("- 参与仓：org/frontend\n", "").replace(
            "| S-2 | 前端联调 | 单测通过 | org/frontend |\n", ""
        )
        issue_m = self._create_issue(
            title="交付单仓",
            intake_repos=None,
            stages=[("3.1", "后端实现")],
            design_md=single_design,
        )
        nx_m = self._drain_auto_confirms(issue_m)
        act_m = nx_m["actions"][0]
        self.assertEqual(act_m["type"], "开会话", nx_m)
        self.assertEqual(act_m["unit"], "3.1")
        self.assertNotIn("workdir", act_m)
        self.assertEqual(act_m["repos"], ["org/backend"])
        self.assertEqual(act_m["workspace_mode"], "worktree")
        self.assertEqual(act_m["claim_command"], f"loop claim --brief {issue_m}:brief:3.1#1")
        self.assertEqual(act_m["baseline_branch"], f"loop/org+backend-{issue_m.split('#')[1]}-main")
        self.assertEqual(act_m["then"], EXPECTED_OPEN_THEN)

        rc_bm, out_bm, err_bm = self._run_cli(["brief", "--action", act_m["key"]], cwd=sched)
        self.assertEqual(rc_bm, 0, err_bm)
        bm = json.loads(out_bm)
        self.assertEqual(bm["status"], "新记")
        self.assertNotIn("workdir", bm)
        self.assertEqual(bm["repos"], ["org/backend"])
        self.assertEqual(bm["claim_command"], f"loop claim --brief {issue_m}:brief:3.1#1")
        self.assertEqual(bm["baseline_branch"], act_m["baseline_branch"])
        self.assertIn(f"git push origin HEAD:refs/heads/{bm['branch']}", bm["brief"])
        self.assertIn(f"需求基线分支：{act_m['baseline_branch']}", bm["brief"])
        self.assertNotIn("需求基线分支：", bm["brief"].splitlines()[0])
        self.assertNotIn("多仓需求：", bm["brief"])

        # Re-run --action on merge unit -> 已存在 still carries baseline_branch and omits workdir
        rc_bm2, out_bm2, err_bm2 = self._run_cli(["brief", "--action", act_m["key"]], cwd=sched)
        self.assertEqual(rc_bm2, 0, err_bm2)
        bm2 = json.loads(out_bm2)
        self.assertEqual(bm2["status"], "已存在")
        self.assertNotIn("workdir", bm2)
        self.assertEqual(bm2["baseline_branch"], act_m["baseline_branch"])
        self.assertEqual(bm2["repos"], ["org/backend"])
        self.assertEqual(bm2["claim_command"], f"loop claim --brief {issue_m}:brief:3.1#1")

    def test_manual_and_historical_workdir_echoed_and_repos_fallback(self) -> None:
        """D1.1 & D1.3: manual --workdir and historical ledger brief echo workdir; repos falls back rec -> intake -> issue."""
        sched = self.home / "roles" / "调度"
        issue_ref = self._create_issue(
            title="手工与历史兼容",
            intake_repos=["org/backend", "org/frontend"],
            stages=[("3.1", "后端实现")],
        )
        forge = FakeForge(self.store_path)
        raw_issue = forge.get_issue(issue_ref)
        explicit_wd = default_workdir(raw_issue, "3.1", 1, repos=["org/backend"])

        # Manual --workdir writes both workdir & repos, echoes workdir
        rc, out_m, err_m = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "3.1", "--attempt", "1", "--workdir", explicit_wd],
            cwd=sched,
        )
        self.assertEqual(rc, 0, err_m)
        bm = json.loads(out_m)
        self.assertEqual(bm["status"], "新记")
        self.assertEqual(bm["workdir"], explicit_wd)
        self.assertEqual(bm["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(bm["claim_command"], f"loop claim --brief {issue_ref}:brief:3.1#1")
        self.assertTrue(bm["baseline_branch"].startswith("loop/"))

        forge.reload()
        rec = fold_issue(forge.get_issue(issue_ref), OWNER).by_key["brief:3.1#1"]
        self.assertEqual(rec["workdir"], explicit_wd)
        self.assertEqual(rec["repos"], ["org/backend", "org/frontend"])

        # Re-run via --action -> 已存在 echoes workdir verbatim
        rc_ex, out_ex, err_ex = self._run_cli(["brief", "--action", f"open:{issue_ref}:3.1#1"], cwd=sched)
        self.assertEqual(rc_ex, 0, err_ex)
        bm_ex = json.loads(out_ex)
        self.assertEqual(bm_ex["status"], "已存在")
        self.assertEqual(bm_ex["workdir"], explicit_wd)
        self.assertEqual(bm_ex["repos"], ["org/backend", "org/frontend"])

        # Historical brief (has workdir, NO repos key in ledger) -> fallback to intake.repos
        issue_hist = self._create_issue(
            title="历史简报无repos",
            intake_repos=["org/backend", "org/frontend"],
            stages=[("1", "需求承接")],
        )
        forge.reload()
        hist_issue = forge.get_issue(issue_hist)
        hist_wd = default_workdir(hist_issue, "1", 1, repos=["org/backend"])
        hist_rec = {
            "v": 1,
            "kind": "brief",
            "key": "brief:1#1",
            "by": "调度",
            "stage": "1",
            "attempt": 1,
            "refs": [],
            "title": "历史简报·1",
            "session": "阶段",
            "workdir": hist_wd,
            "done_when": ["验收通过"],
            "at": "2026-04-01T00:00:00Z",
        }
        forge.add_comment(issue_hist, OWNER, render_record_comment("历史简报无repos", hist_rec, "历史简报正文"))
        rc_h, out_h, err_h = self._run_cli(["brief", "--action", f"open:{issue_hist}:1#1"], cwd=sched)
        self.assertEqual(rc_h, 0, err_h)
        bh = json.loads(out_h)
        self.assertEqual(bh["status"], "已存在")
        self.assertEqual(bh["workdir"], hist_wd)
        self.assertEqual(bh["repos"], ["org/backend", "org/frontend"])
        self.assertEqual(bh["brief"], "历史简报正文")

    def test_hints_lookup_from_mapped_repo_dirs_without_workdir_fallback(self) -> None:
        from xxn_lite_loop.commands_session import _resolve_brief_hints_repo_dir

        sched = self.home / "roles" / "调度"
        backend_dir = self.root / "repos" / "backend"
        frontend_dir = self.root / "repos" / "frontend"
        (backend_dir / ".xxn-loop").mkdir(parents=True, exist_ok=True)
        (frontend_dir / ".xxn-loop").mkdir(parents=True, exist_ok=True)
        (backend_dir / ".xxn-loop" / "hints.md").write_text("BACKEND_REPO_HINT", encoding="utf-8")
        (frontend_dir / ".xxn-loop" / "hints.md").write_text("FRONTEND_REPO_HINT", encoding="utf-8")
        (self.home / "hints.md").write_text("PERSONAL_LOOP_HINT", encoding="utf-8")

        self.config_data["repo_dirs"] = {
            "org/backend": str(backend_dir),
            "org/frontend": str(frontend_dir),
        }
        self._write_config()
        iss1 = self._create_issue(
            title="Hints目标仓优先",
            intake_repos=["org/backend", "org/frontend"],
            stages=[("3.1", "前端联调", "org/frontend"), ("3.2", "后端实现", "org/backend")],
        )
        forge = FakeForge(self.store_path)
        folded1 = fold_issue(forge.get_issue(iss1), OWNER)
        resolved_1 = _resolve_brief_hints_repo_dir(self.config_data, folded1, "3.1", "org/backend")
        self.assertIsNotNone(resolved_1)
        self.assertEqual(resolved_1.resolve(), frontend_dir.resolve())
        nx1 = self._drain_auto_confirms(iss1)
        self.assertEqual(nx1["actions"][0]["type"], "开会话", nx1)
        rc1, out1, err1 = self._run_cli(["brief", "--action", nx1["actions"][0]["key"]], cwd=sched)
        self.assertEqual(rc1, 0, err1)
        body1 = json.loads(out1)["brief"]
        self.assertNotIn("FRONTEND_REPO_HINT", body1)
        self.assertNotIn("BACKEND_REPO_HINT", body1)
        self.assertNotIn("PERSONAL_LOOP_HINT", body1)
        self.assertIn(".xxn-loop/hints.md", body1)
        self.assertIn("<loop_home>/hints.md", body1)

        self.config_data["repo_dirs"] = {"org/backend": str(backend_dir)}
        self._write_config()
        iss2 = self._create_issue(
            title="Hints主仓回退",
            intake_repos=["org/backend", "org/frontend"],
            stages=[("3.1", "前端联调", "org/frontend"), ("3.2", "后端实现", "org/backend")],
        )
        forge.reload()
        folded2 = fold_issue(forge.get_issue(iss2), OWNER)
        resolved_2 = _resolve_brief_hints_repo_dir(self.config_data, folded2, "3.1", "org/backend")
        self.assertIsNotNone(resolved_2)
        self.assertEqual(resolved_2.resolve(), backend_dir.resolve())
        nx2 = self._drain_auto_confirms(iss2)
        self.assertEqual(nx2["actions"][0]["type"], "开会话", nx2)
        rc2, out2, err2 = self._run_cli(["brief", "--action", nx2["actions"][0]["key"]], cwd=sched)
        self.assertEqual(rc2, 0, err2)
        body2 = json.loads(out2)["brief"]
        self.assertNotIn("BACKEND_REPO_HINT", body2)
        self.assertNotIn("FRONTEND_REPO_HINT", body2)
        self.assertNotIn("PERSONAL_LOOP_HINT", body2)

        self.config_data.pop("repo_dirs", None)
        self._write_config()
        iss3 = self._create_issue(
            title="Hints无映射不回退旧workdir",
            intake_repos=["org/backend"],
            stages=[("1", "需求承接")],
        )
        forge.reload()
        folded3 = fold_issue(forge.get_issue(iss3), OWNER)
        self.assertIsNone(_resolve_brief_hints_repo_dir(self.config_data, folded3, "1", "org/backend"))
        legacy_wd_str = default_workdir(forge.get_issue(iss3), "1", 1, repos=["org/backend"])
        (Path(legacy_wd_str) / ".xxn-loop").mkdir(parents=True, exist_ok=True)
        (Path(legacy_wd_str) / ".xxn-loop" / "hints.md").write_text("LEGACY_WORKDIR_HINT_SHOULD_NOT_LOAD", encoding="utf-8")

        nx3 = self._drain_auto_confirms(iss3)
        rc3, out3, err3 = self._run_cli(["brief", "--action", nx3["actions"][0]["key"]], cwd=sched)
        self.assertEqual(rc3, 0, err3)
        body3 = json.loads(out3)["brief"]
        self.assertNotIn("PERSONAL_LOOP_HINT", body3)
        self.assertNotIn("LEGACY_WORKDIR_HINT_SHOULD_NOT_LOAD", body3)

    def test_validate_brief_text_new_and_legacy_and_templates_docs(self) -> None:
        """D1.6 & D1.7: validate_brief_text new/missing/legacy rules + brief template & delivery/fix methods."""
        issue_ref = self._create_issue(title="校验简报", intake_repos=["org/backend"], stages=[("1", "需求承接")])
        forge = FakeForge(self.store_path)
        folded = fold_issue(forge.get_issue(issue_ref), OWNER)

        # New brief passes for stage, ruling, follow (single-repo omits --join)
        _, stage_body, _ = render_brief_body(folded, "阶段", "1", 1, [])
        self.assertEqual(validate_brief_text(stage_body, session="阶段", unit_id="1"), [])
        self.assertNotIn("工作目录：", stage_body)
        self.assertNotIn("--join", stage_body)

        _, ruling_body, _ = render_brief_body(folded, "裁决", "裁决:receipt:1#1", 1, ["receipt:1#1"])
        self.assertEqual(validate_brief_text(ruling_body, session="裁决", unit_id="裁决:receipt:1#1"), [])
        self.assertIn("仓库：org/backend | 认领：`loop claim --brief ", ruling_body.splitlines()[0])
        self.assertNotIn("工作目录：", ruling_body)
        self.assertNotIn("--join", ruling_body)

        _, follow_body, _ = render_brief_body(folded, "跟进", "跟进", 1, [])
        self.assertEqual(validate_brief_text(follow_body, session="跟进", unit_id="跟进"), [])
        self.assertIn("仓库：org/backend | 认领：`loop claim --brief ", follow_body.splitlines()[0])
        self.assertNotIn("工作目录：", follow_body)
        self.assertNotIn("--join", follow_body)

        # Multi-repo briefs MUST include --join guidance across all 3 templates (stage, ruling, follow)
        multi_ref = self._create_issue(
            title="多仓三模板校验",
            intake_repos=["org/backend", "org/frontend"],
            stages=[("1", "需求承接")],
        )
        sched = self.home / "roles" / "调度"
        start = self.home / "start.json"
        start.write_text(json.dumps({"action": "开始", "group": "chat", "body": "开始跟进"}), encoding="utf-8")
        rc, _, err = self._run_cli(["record", "follow", "--issue", multi_ref, "--file", str(start)],
                                   cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 0, err)
        for unit, session in (("1", "阶段"), ("裁决:receipt:1#1", "裁决"), ("跟进", "跟进")):
            rc_m, out_m, err_m = self._run_cli(
                ["brief", "--issue", multi_ref, "--stage", unit, "--session", session],
                cwd=sched,
            )
            self.assertEqual(rc_m, 0, f"{session} failed: {err_m}")
            b_m = json.loads(out_m)
            self.assertNotIn("workdir", b_m)
            self.assertEqual(b_m["repos"], ["org/backend", "org/frontend"])
            self.assertIn("仓库：org/backend、org/frontend", b_m["brief"].splitlines()[0])
            expected_join = (
                f"多仓需求：目标仓认领后，其余参与仓在各自 worktree 执行 "
                f"`loop claim --brief {b_m['fq_key']} --join '<根认领ID>'`。"
            )
            self.assertIn(expected_join, b_m["brief"], f"{session} missing --join hint")
            self.assertEqual(validate_brief_text(b_m["brief"], session=session, unit_id=unit), [])

        # Missing 仓库：
        no_repo = stage_body.replace("仓库：", "项目：")
        self.assertIn("简报缺少必备要素：参与仓库", validate_brief_text(no_repo, session="阶段", unit_id="1"))

        # Missing loop claim --brief
        no_claim = stage_body.replace("loop claim --brief ", "loop noop ")
        self.assertIn("简报缺少必备要素：认领命令", validate_brief_text(no_claim, session="阶段", unit_id="1"))

        # Legacy brief containing 工作目录： (and neither 仓库： nor loop claim --brief) still passes
        legacy_body = stage_body.replace(
            f"仓库：org/backend | 认领：`loop claim --brief {issue_ref}:brief:1#1`",
            "工作目录：~/.xxn-loop/work/org+backend-1/1#1/org+backend/",
        )
        self.assertNotIn("仓库：", legacy_body)
        self.assertNotIn("loop claim --brief ", legacy_body)
        self.assertEqual(validate_brief_text(legacy_body, session="阶段", unit_id="1"), [])

        tpl = load_template("brief")["content"]
        self.assertIn("仓库：{参与仓列表} | 认领：`loop claim --brief {主仓#号}:brief:{单元}#{次数}`", tpl)
        self.assertNotIn("工作目录：", tpl)
        self.assertEqual(check_no_host_call_table(tpl), [])

        _, delivery_body, _ = render_brief_body(folded, "阶段", "3.1", 1, [], branch="loopwork/org+backend-1-3.1-r1")
        self.assertIn("git push origin HEAD:refs/heads/loopwork/org+backend-1-3.1-r1", delivery_body)
        _, fix_body, _ = render_brief_body(folded, "修复", "3.修-B1", 1, [], branch="loopwork/org+backend-1-fix-b1-r1")
        self.assertIn("git push origin HEAD:refs/heads/loopwork/org+backend-1-fix-b1-r1", fix_body)

        for fname in ("delivery.md", "fix.md"):
            content = (SRC_DIR / "xxn_lite_loop" / "methods" / fname).read_text(encoding="utf-8")
            self.assertEqual(check_no_host_call_table(content), [], fname)

    def test_gitlab_offline_subgroup_custom_port_brief_and_mr_flows(self) -> None:
        """#7623626194 offline GitLab regression: multi-level subgroup + custom port, both legacy & claim MR paths."""
        gl_repo = "group/sub/repo"
        gl_host = "gitlab.internal.test:8443"
        server = _OfflineGitLabWithBranchesServer(host=gl_host, scheme="https", auth_user=OWNER)
        forge = GitLabForge(
            host=gl_host,
            scheme="https",
            owner=OWNER,
            runner=server.runner,
            base_env={},
            retry_sleep=lambda _: None,
        )
        gl_config: dict[str, Any] = {
            "owner": OWNER,
            "repos": [gl_repo],
            "repos_config": {
                gl_repo: {
                    "forge": "gitlab",
                    "url": f"https://{gl_host}/{gl_repo}",
                }
            },
        }
        wl = JsonlWriteLogStore(self.home / "gitlab_write_log.jsonl")

        # Create local bare remote + seed main commit (100% offline local git)
        bare_remote = self.root / "gitlab_bare.git"
        _git(self.root, "init", "--bare", str(bare_remote))
        seed_clone = self.root / "seed_clone"
        _git(self.root, "clone", str(bare_remote), str(seed_clone))
        _git(seed_clone, "checkout", "-b", "main")
        (seed_clone / "README.md").write_text("seed\n", encoding="utf-8")
        _git(seed_clone, "add", "README.md")
        _git(seed_clone, "commit", "-m", "init")
        _git(seed_clone, "push", "origin", "main")
        main_sha = _git(seed_clone, "rev-parse", "HEAD")
        server.seed_branch(gl_repo, "main", main_sha)

        # Create issue with intake + design + plan (3.1, 3.2) + run=on on offline GitLabForge
        created_issue = forge.create_issue(gl_repo, "GitLab子组与端口回归", FULL_DESIGN_MD, OWNER, ["loop"])
        issue_ref = created_issue["ref"]
        partner_dir = self.home / "roles" / "搭档"
        sched_dir = self.home / "roles" / "调度"
        env_patch = {"XXN_LOOP_HOME": str(self.home)}
        with mock.patch.dict(os.environ, env_patch):
            record_entry(
                forge,
                gl_config,
                issue_ref,
                "intake",
                {"repos": [gl_repo], "brought": "GitLab离线回归", "owner": OWNER, "source": "用户"},
                "承接",
                cwd=str(partner_dir),
                write_log=wl,
            )
            record_entry(
                forge,
                gl_config,
                issue_ref,
                "design",
                {"version": 1, "origin": "用户", "hash": "a" * 12, "design_hash": "b" * 12, "te_hash": "c" * 12, "missing": []},
                "设计",
                cwd=str(partner_dir),
                write_log=wl,
            )
            record_entry(
                forge,
                gl_config,
                issue_ref,
                "plan",
                {
                    "version": 1,
                    "tier": "定型",
                    "retro": False,
                    "gates": {"进入阶段交付": "自动"},
                    "confirm": {"确认开工": "关", "合并进基线": "关"},
                    "stages": [
                        {"id": "3.1", "name": "旧目录交付", "task": "旧目录 MR", "done_when": ["MR 可合"]},
                        {"id": "3.2", "name": "认领交付", "task": "认领 MR", "done_when": ["MR 可合"]},
                    ],
                },
                "路线",
                cwd=str(partner_dir),
                write_log=wl,
            )
            record_entry(forge, gl_config, issue_ref, "run", {"state": "on"}, "开工", cwd=str(partner_dir), write_log=wl)

            # Drain auto-confirm for 确认开工
            nx0 = loop_next([forge.get_issue(issue_ref)], gl_config, issue_filter=issue_ref)
            self.assertEqual(nx0["actions"][0]["type"], "记确认（自动通过）")
            record_entry(
                forge,
                gl_config,
                issue_ref,
                "confirm",
                {
                    "key": nx0["actions"][0]["confirm_key"],
                    "stage": "3.1",
                    "refs": nx0["actions"][0]["refs"],
                    "decision": "同意",
                    "answer": "自动通过",
                },
                "自动通过",
                cwd=str(sched_dir),
                allow_auto_pref=True,
                write_log=wl,
            )

            # Verify loop next & loop brief on GitLab subgroup + custom port (3.1: legacy workdir MR path)
            nx31 = loop_next([forge.get_issue(issue_ref)], gl_config, issue_filter=issue_ref)
            act31 = nx31["actions"][0]
            self.assertEqual(act31["type"], "开会话")
            self.assertNotIn("workdir", act31)
            self.assertEqual(act31["repos"], [gl_repo])
            self.assertEqual(act31["claim_command"], f"loop claim --brief {issue_ref}:brief:3.1#1")
            self.assertEqual(act31["baseline_branch"], "loop/group+sub+repo-1-main")
            self.assertEqual(act31["branch"], "loopwork/group+sub+repo-1-3.1-r1")

            prev_cwd = os.getcwd()
            try:
                os.chdir(sched_dir)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cmd_brief(
                        mock.MagicMock(action=act31["key"], issue=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc, 0)
                b31 = json.loads(buf.getvalue())
                self.assertEqual(b31["status"], "新记")
                self.assertNotIn("workdir", b31)
                self.assertEqual(b31["repos"], [gl_repo])
                self.assertEqual(b31["claim_command"], f"loop claim --brief {issue_ref}:brief:3.1#1")
                self.assertEqual(b31["baseline_branch"], "loop/group+sub+repo-1-main")
                self.assertIn(f"git push origin HEAD:refs/heads/{b31['branch']}", b31["brief"])
                self.assertNotIn("工作目录：", b31["brief"])

                # Path A: Legacy workdir MR create + receipt + merge on GitLabForge
                legacy_wt = self.home / "work" / "group+sub+repo-1" / "3.1#1" / "group+sub+repo"
                legacy_wt.parent.mkdir(parents=True, exist_ok=True)
                _git(self.root, "clone", str(bare_remote), str(legacy_wt))
                _git(legacy_wt, "checkout", "-b", b31["branch"])
                (legacy_wt / "f1.txt").write_text("legacy mr\n", encoding="utf-8")
                _git(legacy_wt, "add", "f1.txt")
                _git(legacy_wt, "commit", "-m", "legacy change")
                _git(legacy_wt, "push", "origin", f"HEAD:refs/heads/{b31['branch']}")
                # Point origin URL at custom-port GitLab subgroup URL so remote parsing exercises port+subgroup
                _git(legacy_wt, "remote", "set-url", "origin", f"https://{gl_host}/{gl_repo}.git")
                head31 = _git(legacy_wt, "rev-parse", "HEAD")

                os.chdir(legacy_wt)
                buf_pr1 = io.StringIO()
                with redirect_stdout(buf_pr1):
                    rc_pr1 = cmd_pr_create(
                        mock.MagicMock(brief=b31["fq_key"], title="Legacy MR 3.1", body="说明", body_file=None, claim=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc_pr1, 0)
                pr1 = json.loads(buf_pr1.getvalue())
                self.assertEqual(pr1["pr"], f"{gl_repo}!1")
                self.assertIn(gl_host, pr1["url"])
                server.mrs[gl_repo][1]["sha"] = head31

                rcpt1 = legacy_wt / "r31.md"
                rcpt1.write_text(
                    "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: ok}\n"
                    'reviews:\n  - {round: 1, pass: true, blocking: 0, summary: ok}\n'
                    "---\n旧目录交付完成\n",
                    encoding="utf-8",
                )
                buf_rc1 = io.StringIO()
                with redirect_stdout(buf_rc1):
                    rc_r1 = cmd_receipt(
                        mock.MagicMock(brief=b31["fq_key"], file=str(rcpt1), design_file=None, claim=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc_r1, 0)

                # Stop 3.1 -> auto-confirm merge (from loop next) -> merge MR !1
                os.chdir(sched_dir)
                buf_st1 = io.StringIO()
                with redirect_stdout(buf_st1):
                    rc_st1 = cmd_stop(
                        mock.MagicMock(action=f"stop:{issue_ref}:3.1#1", issue=None),
                        forge,
                        gl_config,
                        write_log=wl,
                        host_store=UnavailableHostSessionStore(),
                    )
                self.assertEqual(rc_st1, 0)
                issues_ac, inflight_ac, host_ac, fault_ac = collect_eval_inputs_with_faults(
                    forge, gl_config, issue_ref=issue_ref, write_log=wl, host_store=UnavailableHostSessionStore()
                )
                nx_ac = loop_next(
                    issues_ac,
                    gl_config,
                    issue_filter=issue_ref,
                    host_sessions=host_ac,
                    inflight_by_issue=inflight_ac,
                    incomplete_repos=fault_ac,
                )
                ac_act = nx_ac["actions"][0]
                self.assertEqual(ac_act["type"], "记确认（自动通过）", nx_ac)
                record_entry(
                    forge,
                    gl_config,
                    issue_ref,
                    "confirm",
                    {
                        "key": ac_act["confirm_key"],
                        "stage": "3.1",
                        "attempt": 1,
                        "refs": ac_act["refs"],
                        "decision": "同意",
                        "answer": "自动通过",
                        "pr": ac_act["pr"],
                        "head": ac_act["head"],
                    },
                    "自动通过合并",
                    cwd=str(sched_dir),
                    allow_auto_pref=True,
                    write_log=wl,
                )
                m1 = forge.merge_pr(
                    issue_ref,
                    "3.1#1",
                    repo=gl_repo,
                    pr_id=f"{gl_repo}!1",
                    expected_head=head31,
                    expected_base_branch="loop/group+sub+repo-1-main",
                )
                self.assertTrue(m1.merged, m1)
                self.assertEqual(server.mrs[gl_repo][1]["state"], "merged")

                # Path B: Claimed external worktree MR create + receipt on stage 3.2
                # Advance merged_at past confirm comment timestamp so hydrated merge witness orders after confirm
                server.mrs[gl_repo][1]["merged_at"] = "2026-12-06T12:03:00Z"
                issues_h, inflight_h, host_h, fault_h = collect_eval_inputs_with_faults(
                    forge, gl_config, issue_ref=issue_ref, write_log=wl, host_store=UnavailableHostSessionStore()
                )
                nx32 = loop_next(
                    issues_h,
                    gl_config,
                    issue_filter=issue_ref,
                    host_sessions=host_h,
                    inflight_by_issue=inflight_h,
                    incomplete_repos=fault_h,
                )
                act32 = nx32["actions"][0]
                self.assertEqual(act32["type"], "开会话", nx32)
                self.assertEqual(act32["unit"], "3.2")
                self.assertNotIn("workdir", act32)
                self.assertEqual(act32["baseline_branch"], "loop/group+sub+repo-1-main")
                buf_b32 = io.StringIO()
                with redirect_stdout(buf_b32):
                    rc_b32 = cmd_brief(
                        mock.MagicMock(action=act32["key"], issue=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc_b32, 0)
                b32 = json.loads(buf_b32.getvalue())
                self.assertNotIn("workdir", b32)
                self.assertEqual(b32["claim_command"], f"loop claim --brief {issue_ref}:brief:3.2#1")

                claimed_wt = self.root / "external_wt_32"
                _git(seed_clone, "push", str(bare_remote), "HEAD:refs/heads/loop/group+sub+repo-1-main")
                _git(seed_clone, "worktree", "add", "-b", b32["branch"], str(claimed_wt), "main")
                (claimed_wt / "f2.txt").write_text("claimed mr\n", encoding="utf-8")
                _git(claimed_wt, "add", "f2.txt")
                _git(claimed_wt, "commit", "-m", "claimed change")
                _git(claimed_wt, "push", str(bare_remote), f"HEAD:refs/heads/{b32['branch']}")
                _git(seed_clone, "remote", "set-url", "origin", f"https://{gl_host}/{gl_repo}.git")
                head32 = _git(claimed_wt, "rev-parse", "HEAD")

                def _offline_git_runner(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
                    cmd = list(argv)
                    if len(cmd) >= 4 and cmd[:2] == ["git", "ls-remote"] and "origin" in cmd:
                        cmd[cmd.index("origin")] = str(bare_remote)
                    return subprocess.run(
                        cmd,
                        cwd=str(cwd),
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        capture_output=True,
                        check=False,
                    )

                os.chdir(claimed_wt)
                buf_cl = io.StringIO()
                with redirect_stdout(buf_cl):
                    rc_cl = cmd_claim(
                        argparse.Namespace(
                            brief=b32["fq_key"],
                            join=None,
                            repo=None,
                            release=False,
                            resume_claim=None,
                            reason=None,
                        ),
                        forge,
                        gl_config,
                        write_log=wl,
                        git_runner=_offline_git_runner,
                    )
                self.assertEqual(rc_cl, 0)
                claim_out = json.loads(buf_cl.getvalue())
                self.assertTrue(claim_out["claim_id"])

                buf_pr2 = io.StringIO()
                with redirect_stdout(buf_pr2):
                    rc_pr2 = cmd_pr_create(
                        mock.MagicMock(brief=b32["fq_key"], title="Claimed MR 3.2", body="说明", body_file=None, claim=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc_pr2, 0)
                pr2 = json.loads(buf_pr2.getvalue())
                self.assertEqual(pr2["pr"], f"{gl_repo}!2")
                self.assertIn(gl_host, pr2["url"])
                server.mrs[gl_repo][2]["sha"] = head32

                rcpt2 = claimed_wt / "r32.md"
                rcpt2.write_text(
                    "---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: ok}\n"
                    'reviews:\n  - {round: 1, pass: true, blocking: 0, summary: ok}\n'
                    "---\n认领路径交付完成\n",
                    encoding="utf-8",
                )
                buf_rc2 = io.StringIO()
                with redirect_stdout(buf_rc2):
                    rc_r2 = cmd_receipt(
                        mock.MagicMock(brief=b32["fq_key"], file=str(rcpt2), design_file=None, claim=None),
                        forge,
                        gl_config,
                        write_log=wl,
                    )
                self.assertEqual(rc_r2, 0)
                m2 = forge.merge_pr(
                    issue_ref,
                    "3.2#1",
                    repo=gl_repo,
                    pr_id=f"{gl_repo}!2",
                    expected_head=head32,
                    expected_base_branch="loop/group+sub+repo-1-main",
                )
                self.assertTrue(m2.merged, m2)
                self.assertEqual(server.mrs[gl_repo][2]["state"], "merged")
            finally:
                os.chdir(prev_cwd)


if __name__ == "__main__":
    unittest.main()
