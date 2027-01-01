from __future__ import annotations

import inspect
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate.checker.indep_checker import _check_command_keys  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.engine import _render_methods_block, fold_issue, render_brief_body  # noqa: E402
from xxn_lite_loop.engine.render import METHOD_NAMES, METHODS_REPO_DIR  # noqa: E402
from xxn_lite_loop.messages import validate_brief_text  # noqa: E402
from xxn_lite_loop.remote_path_guard import assert_no_remote_local_path_leaks  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record  # noqa: E402
from xxn_lite_loop.skills_catalog import (  # noqa: E402
    ALL_BUNDLED_SKILLS,
    EXPECTED_METHOD_FILES,
    check_no_host_or_model_binding,
    extract_method_skill_refs,
    validate_bundled_skills_and_methods,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402

OWNER = "alice"
_LOOP_CMD_RE = re.compile(r"(?<![\w-])loop\s+[^\n`]+")
_BACKTICK_LOOP_CMD_RE = re.compile(r"`(loop [^`\r\n]+)`")

FULL_DESIGN_MD = """# 方案 B 契约验证设计

## 需求目标
验证共享简报指针化、引擎固定硬协议与不等远端 PR CI 交接。

## 范围
### 做
- 共享简报不内联方法论与 hints.md 正文
- 引擎按角色固定渲染硬协议与 review_limit 规则

### 不做
- 不修改包版本号

## 验收标准
- AC-1 简报零方法论与 hints 正文内联且含固定硬协议

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 简报指针化 | 渲染各单元简报 | 零正文内联且通过全部校验 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 交付实现 | 本地快检与独立实证通过 | org/app |

## 涉及仓库
- 主仓：org/app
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


def _assert_brief_commands_shell_and_checker_safe(tc: unittest.TestCase, brief_body: str) -> None:
    human = brief_body.split("<!--", 1)[0]
    for line in human.splitlines():
        if line.startswith(("5. 交回：", "7. 交回：")) and "--validate" in line:
            for term in ("Stage A", "rc=1", "零写入", "重交", "rc=3", "rc=4"):
                tc.assertIn(term, line)
    for cmd in _LOOP_CMD_RE.findall(human):
        tokens = shlex.split(cmd)
        _check_command_keys(tokens, "test_brief_cmd")
    sh_bin = shutil.which("sh")
    if os.name != "nt" and sh_bin:
        for cmd in _BACKTICK_LOOP_CMD_RE.findall(human):
            proc = subprocess.run([sh_bin, "-n", "-c", cmd], capture_output=True, text=True, check=False)
            tc.assertEqual(proc.returncode, 0, f"/bin/sh -n failed on {cmd!r}: {proc.stderr}")


class TestSchemeBBriefProtocolDecoupling(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检", "跟进"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.home / "config.json"
        self.repo_dir = self.root / "repos" / "app"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / ".xxn-loop").mkdir(parents=True, exist_ok=True)
        (self.repo_dir / ".xxn-loop" / "hints.md").write_text(
            "# 仓库提示\n- REPO_CLEAN_HINT_MARKER_32\n", encoding="utf-8"
        )
        self.config_data: dict[str, Any] = {
            "owner": OWNER,
            "repos": ["org/app"],
            "repo_dirs": {"org/app": str(self.repo_dir)},
        }
        self._write_config()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_config(self) -> None:
        self.config_path.write_text(json.dumps(self.config_data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _run_cli(self, argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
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

    def _seed_issue(
        self,
        *,
        title: str = "方案B需求",
        repos: list[str] | None = None,
        review_limit: int | None = 2,
        stages: list[tuple[str, str]] | None = None,
    ) -> str:
        partner = self.home / "roles" / "搭档"
        use_repos = repos or ["org/app"]
        if len(use_repos) > 1:
            self.config_data["repos"] = list(dict.fromkeys([*self.config_data["repos"], *use_repos]))
            self._write_config()
        req_file = self.root / f"req_{abs(hash((title, tuple(use_repos), review_limit)))}.md"
        req_file.write_text(
            f"---\nrepos: {json.dumps(use_repos, ensure_ascii=False)}\n---\n{FULL_DESIGN_MD}",
            encoding="utf-8",
        )
        rc, out, err = self._run_cli(
            ["new", "--repo", use_repos[0], "--title", title, "--file", str(req_file)], cwd=partner
        )
        self.assertEqual(rc, 0, err)
        ref = json.loads(out)["issue"]

        design_file = self.root / f"design_{ref.replace('/', '_').replace('#', '_')}.md"
        design_file.write_text(FULL_DESIGN_MD, encoding="utf-8")
        rc, _, err = self._run_cli(["design", "--issue", ref, "--file", str(design_file)], cwd=partner)
        self.assertEqual(rc, 0, err)

        st_list = stages or [("2", "需求规划"), ("3.1", "核心交付"), ("4", "环境验证"), ("5", "上线准备")]
        st_yaml = "\n".join(
            f'  - id: "{sid}"\n    name: "{sname}"\n    task: "完成{sname}"\n    done_when:\n      - "验证通过"'
            for sid, sname in st_list
        )
        rl_line = f"review_limit: {review_limit}\n" if review_limit is not None else "review_limit: null\n"
        plan_file = self.root / f"plan_{ref.replace('/', '_').replace('#', '_')}.md"
        plan_file.write_text(
            "---\n"
            "version: 1\n"
            "tier: 定型\n"
            f"{rl_line}"
            "retro: true\n"
            "gates:\n"
            "  进入需求规划: 自动\n"
            "  进入阶段交付: 自动\n"
            "  进入环境验证: 自动\n"
            "  进入上线准备: 自动\n"
            "confirm:\n"
            "  承接: 关\n"
            "  需求设计: 关\n"
            "  测试期望: 关\n"
            "  确认开工: 关\n"
            "  合并进基线: 关\n"
            f"stages:\n{st_yaml}\n"
            "---\n规划\n",
            encoding="utf-8",
        )
        rc, _, err = self._run_cli(["record", "plan", "--issue", ref, "--file", str(plan_file)], cwd=partner)
        self.assertEqual(rc, 0, err)

        run_file = self.root / f"run_{ref.replace('/', '_').replace('#', '_')}.md"
        run_file.write_text("---\nstate: on\n---\n开工\n", encoding="utf-8")
        rc, _, err = self._run_cli(["record", "run", "--issue", ref, "--file", str(run_file)], cwd=partner)
        self.assertEqual(rc, 0, err)
        return ref

    def test_te1_pointer_only_briefs_across_4_override_classes_and_live_claim_receipt_ruling(self) -> None:
        override_classes: list[tuple[str, str, str, list[str]]] = [
            (
                "minimal_clean",
                "极简个人方法论 MINIMAL_METHOD_MARKER_32",
                "极简个人提示 MINIMAL_HINT_MARKER_32",
                ["MINIMAL_METHOD_MARKER_32", "MINIMAL_HINT_MARKER_32", "REPO_CLEAN_HINT_MARKER_32"],
            ),
            (
                "local_sensitive_paths",
                "读取 /Users/alice/secrets/method.md 和 /home/bob/.ssh/id_rsa",
                "读取 /Users/alice/secrets/hint.md 与 /var/folders/ab/cd/T/cache.txt",
                ["/Users/alice/secrets/", "/home/bob/.ssh/", "/var/folders/", "REPO_CLEAN_HINT_MARKER_32"],
            ),
            (
                "mount_and_windows_paths",
                r"参考 /mnt/data/work/rules.md 与 C:\Users\Alice\proj\rules.md",
                r"参考 D:/work/team/hints.md 与 \\filesrv\share\hints.md",
                ["/mnt/data/work/rules.md", r"C:\Users\Alice", "D:/work/team/hints.md", "REPO_CLEAN_HINT_MARKER_32"],
            ),
            (
                "host_and_model_bindings",
                "在 Claude Code 使用 gpt-5 与 | H1 | t3_thread_launch |",
                "在 Cursor IDE 使用 opus 与 delegate_task",
                ["Claude Code", "gpt-5", "t3_thread_launch", "Cursor IDE", "delegate_task", "REPO_CLEAN_HINT_MARKER_32"],
            ),
        ]

        unit_matrix = [
            ("阶段", "1", "intake"),
            ("阶段", "2", "planning"),
            ("阶段", "3.1", "delivery"),
            ("修复", "3.修-B1", "fix"),
            ("阶段", "4", "verification"),
            ("阶段", "5", "release"),
            ("复盘", "6", "retro"),
            ("裁决", "裁决:receipt:3.1#1", "ruling"),
            ("跟进", "跟进", "follow"),
        ]

        sched = self.home / "roles" / "调度"
        methods_dir = self.home / "methods"
        methods_dir.mkdir(parents=True, exist_ok=True)

        for idx, (label, method_content, hint_content, forbidden_tokens) in enumerate(override_classes, start=1):
            with self.subTest(override_class=label):
                for mname in METHOD_NAMES:
                    (methods_dir / f"{mname}.md").write_text(f"# {label}\n{method_content}\n", encoding="utf-8")
                (self.home / "hints.md").write_text(f"# {label}\n{hint_content}\n", encoding="utf-8")

                ref = self._seed_issue(title=f"TE1-{idx}-{label}")
                forge = FakeForge(self.store_path)
                folded = fold_issue(forge.get_issue(ref), OWNER)

                for session, unit_id, method_stem in unit_matrix:
                    branch = f"loopwork/org+app-{idx}-{unit_id.replace('3.修-', 'fix-')}-r1" if unit_id in {"3.1", "3.修-B1"} else None
                    _, body, _ = render_brief_body(
                        folded,
                        session,
                        unit_id,
                        1,
                        [],
                        problems=["P1"] if unit_id == "3.修-B1" else None,
                        branch=branch,
                        loop_home=str(self.home),
                        repo_dir=self.repo_dir,
                    )
                    self.assertEqual(list(inspect.signature(_render_methods_block).parameters.keys()), ["session", "unit_id"])
                    self.assertEqual(len(_render_methods_block(session, unit_id).splitlines()), 5)
                    self.assertIn("| 档位：定型", body.splitlines()[0])
                    self.assertNotIn("三档：直行 / 定型 / 实证", body)
                    self.assertEqual(validate_brief_text(body, session=session, unit_id=unit_id), [], body)
                    self.assertEqual(check_no_host_or_model_binding(body, label=f"{label}:{unit_id}"), [])
                    assert_no_remote_local_path_leaks(body, context=f"{label}:{unit_id}")
                    _assert_brief_commands_shell_and_checker_safe(self, body)
                    for tok in forbidden_tokens:
                        self.assertNotIn(tok, body, f"Leaked {tok!r} into brief for {label}:{unit_id}")
                    self.assertIn(f"`loop help --method {method_stem} --bundle`", body)
                    self.assertIn("`loop help --method common`", body)
                    self.assertIn(f"`loop help --method {method_stem}`", body)
                    self.assertIn("hints.md", body)
                    self.assertNotIn("可选读", body)
                    self.assertNotIn("按需读取", body)
                    self.assertNotIn("按需在本机读取", body)
                    if session == "跟进":
                        self.assertIn("| 当前游标：", body.splitlines()[0])
                        self.assertIn("| 拉取间隔：", body.splitlines()[0])
                        self.assertIn("五不红线", body)
                        self.assertIn(f"loop follow send --issue {ref} --group '<群名>' --file 回复稿.md --scenario '<场景>'", body)
                        self.assertNotIn("--scenario normal", body)
                        for scen in ("normal", "need-confirm", "defect-triage", "tech-sync"):
                            self.assertIn(f"`{scen}`", body)
                        self.assertIn(f"loop follow fetch-media --issue {ref}", body)
                        self.assertIn(f"loop record follow --issue {ref} --claim '<认领ID>'", body)
                    elif session == "裁决":
                        self.assertIn(f"loop ruling --brief {ref}:brief:{unit_id}#1 --claim '<认领ID>' --file 裁决.md", body)
                    elif unit_id in {"3.1", "3.修-B1"}:
                        self.assertIn(f"`loop receipt --brief {ref}:brief:{unit_id}#1 --file 回执.md`", body)
                        self.assertNotIn(f"`loop receipt --brief {ref}:brief:{unit_id}#1 --claim '<认领ID>'", body)
                        self.assertIn("worktree 单元认领后自动绑定", body)
                        self.assertIn("`--claim '<认领ID>'`", body)
                    else:
                        self.assertIn(f"loop receipt --brief {ref}:brief:{unit_id}#1 --claim '<认领ID>' --file 回执.md", body)

                rc_b, out_b, err_b = self._run_cli(
                    ["brief", "--issue", ref, "--stage", "2", "--attempt", "1", "--session", "阶段"], cwd=sched
                )
                self.assertEqual(rc_b, 0, err_b)
                b_payload = json.loads(out_b)
                for tok in forbidden_tokens:
                    self.assertNotIn(tok, b_payload["brief"])
                forge.reload()
                brief_comments = [
                    c for c in forge.get_issue(ref)["comments"]
                    if isinstance(parse_comment_record(c), dict) and parse_comment_record(c).get("key") == "brief:2#1"
                ]
                self.assertEqual(len(brief_comments), 1)
                for tok in forbidden_tokens:
                    self.assertNotIn(tok, brief_comments[0]["body"])
                assert_no_remote_local_path_leaks(brief_comments[0]["body"], context=f"comment:{label}")

        ref_live = self._seed_issue(title="TE1-实跑交回模板")
        rc_b2, out_b2, err_b2 = self._run_cli(
            ["brief", "--issue", ref_live, "--stage", "2", "--attempt", "1", "--session", "阶段"], cwd=sched
        )
        self.assertEqual(rc_b2, 0, err_b2)
        b2 = json.loads(out_b2)
        _assert_brief_commands_shell_and_checker_safe(self, b2["brief"])

        light_dir = self.root / "light-stage2"
        light_dir.mkdir()
        rc_c2, out_c2, err_c2 = self._run_cli(
            ["claim", "--brief", b2["fq_key"], "--mode", "light", "--json"], cwd=light_dir
        )
        self.assertEqual(rc_c2, 0, err_c2)
        claim_id_2 = json.loads(out_c2)["claim_id"]

        rcpt_cmd_match = re.search(r"`(loop receipt --brief [^`]+--claim '<认领ID>'[^`]+)`", b2["brief"])
        self.assertIsNotNone(rcpt_cmd_match, b2["brief"])
        rcpt_file = light_dir / "回执.md"
        rcpt_file.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: 设计定稿完成\n---\n阶段 2 完成\n",
            encoding="utf-8",
        )
        resolved_rcpt_cmd = rcpt_cmd_match.group(1).replace("'<认领ID>'", claim_id_2)
        clean = rcpt_file.read_text(encoding="utf-8")
        (light_dir / "sub").mkdir()
        sub_file = light_dir / "sub/回执.md"
        sub_file.write_text(clean.replace("checks:", "design_file: design.md\nchecks:"), encoding="utf-8")
        (light_dir / "sub/design.md").write_text("子目录文件不应被使用", encoding="utf-8")
        before = FakeForge(self.store_path).get_issue(ref_live)
        for content in (None, "/tmp/trace"):
            if content:
                (light_dir / "design.md").write_text(content, encoding="utf-8")
            for command in (["template", "receipt", "--validate"], ["receipt", "--claim", claim_id_2]):
                rc, out, err = self._run_cli(
                    [*command, "--brief", b2["fq_key"], "--file", "sub/回执.md"], cwd=light_dir,
                )
                self.assertEqual(rc, 1, (out, err))
                self.assertIn("远端零写入" if content else "design.md", out + err)
                self.assertEqual(FakeForge(self.store_path).get_issue(ref_live), before)
        rc_r2, out_r2, err_r2 = self._run_cli([*shlex.split(resolved_rcpt_cmd)[1:], "--json"], cwd=light_dir)
        self.assertEqual(rc_r2, 0, f"{out_r2}\n{err_r2}")
        self.assertEqual(json.loads(out_r2)["status"], "新记")

        rc_br, out_br, err_br = self._run_cli(
            ["brief", "--issue", ref_live, "--stage", "裁决:receipt:2#1", "--attempt", "1", "--session", "裁决"],
            cwd=sched,
        )
        self.assertEqual(rc_br, 0, err_br)
        br = json.loads(out_br)
        _assert_brief_commands_shell_and_checker_safe(self, br["brief"])

        ruling_dir = self.root / "light-ruling"
        ruling_dir.mkdir()
        rc_cr, out_cr, err_cr = self._run_cli(
            ["claim", "--brief", br["fq_key"], "--mode", "light", "--json"], cwd=ruling_dir
        )
        self.assertEqual(rc_cr, 0, err_cr)
        claim_id_r = json.loads(out_cr)["claim_id"]

        rul_cmd_match = re.search(r"`(loop ruling --brief [^`]+--claim '<认领ID>'[^`]+)`", br["brief"])
        self.assertIsNotNone(rul_cmd_match, br["brief"])
        rul_file = ruling_dir / "裁决.md"
        rul_file.write_text(
            "---\noutcome: 超出授权\ninstructions: 请用户拍板\nrecommendation: 返工\n---\n裁决依据\n",
            encoding="utf-8",
        )
        resolved_rul_cmd = rul_cmd_match.group(1).replace("'<认领ID>'", claim_id_r)
        clean = rul_file.read_text(encoding="utf-8")
        rul_file.write_text(clean.replace("请用户拍板", "/home/demo/trace"), encoding="utf-8")
        before = FakeForge(self.store_path).get_issue(ref_live)
        for command in (["template", "ruling", "--validate"], ["ruling", "--claim", claim_id_r]):
            rc, out, err = self._run_cli(
                [*command, "--brief", br["fq_key"], "--file", "裁决.md"], cwd=ruling_dir,
            )
            self.assertEqual(rc, 1, (out, err))
            self.assertIn("远端零写入", out + err)
            self.assertEqual(FakeForge(self.store_path).get_issue(ref_live), before)
        rul_file.write_text(clean, encoding="utf-8")
        rc_rul, out_rul, err_rul = self._run_cli([*shlex.split(resolved_rul_cmd)[1:], "--json"], cwd=ruling_dir)
        self.assertEqual(rc_rul, 0, f"{out_rul}\n{err_rul}")
        self.assertEqual(json.loads(out_rul)["status"], "新记")

        ref_wt = self._seed_issue(title="TE1-worktree直接照简报交回", stages=[("3.1", "核心交付")])
        rc_b31, out_b31, err_b31 = self._run_cli(
            ["brief", "--issue", ref_wt, "--stage", "3.1", "--attempt", "1", "--session", "阶段"], cwd=sched
        )
        self.assertEqual(rc_b31, 0, err_b31)
        b31 = json.loads(out_b31)
        _assert_brief_commands_shell_and_checker_safe(self, b31["brief"])
        wt_cmd_match = re.search(r"`(loop receipt [^`]+)`", b31["brief"])
        self.assertIsNotNone(wt_cmd_match, b31["brief"])
        self.assertEqual(wt_cmd_match.group(1), f"loop receipt --brief {b31['fq_key']} --file 回执.md")

        bare_wt = self.root / "te1_wt_bare.git"
        _git(self.root, "init", "--bare", str(bare_wt))
        clone_wt = self.root / "te1_wt_clone"
        _git(self.root, "clone", str(bare_wt), str(clone_wt))
        _git(clone_wt, "checkout", "-b", "main")
        (clone_wt / "f.py").write_text("v = 1\n", encoding="utf-8")
        _git(clone_wt, "add", "f.py")
        _git(clone_wt, "commit", "-m", "init")
        _git(clone_wt, "push", "origin", "main")
        _git(clone_wt, "push", "origin", f"HEAD:refs/heads/{b31['baseline_branch']}")
        wt31 = self.root / "te1_wt_31"
        _git(clone_wt, "worktree", "add", str(wt31), "-b", b31["branch"])
        (wt31 / "f.py").write_text("v = 2\n", encoding="utf-8")
        _git(wt31, "add", "f.py")
        _git(wt31, "commit", "-m", "impl")
        wt31_head = _git(wt31, "rev-parse", "HEAD")

        rc_c31, out_c31, err_c31 = self._run_cli(["claim", "--brief", b31["fq_key"], "--repo", "org/app", "--json"], cwd=wt31)
        self.assertEqual(rc_c31, 0, err_c31)
        forge = FakeForge(self.store_path)
        forge.set_pr(
            ref_wt,
            "3.1#1",
            pr_id="PR #101",
            head=wt31_head,
            repo="org/app",
            branch=b31["branch"],
            head_branch=b31["branch"],
            base_branch=b31["baseline_branch"],
            state="open",
            ci="pass",
        )
        wt_rcpt_file = wt31 / "回执.md"
        wt_rcpt_file.write_text(
            "---\nstatus: 完成\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: worktree 自动绑定直接按简报命令交回通过\n"
            "reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: 非作者独立实证验收通过\n"
            "---\n阶段 3.1 完成\n",
            encoding="utf-8",
        )
        wt_tokens = shlex.split(wt_cmd_match.group(1))[1:]
        wt_tokens[wt_tokens.index("回执.md")] = str(wt_rcpt_file)
        rc_r31, out_r31, err_r31 = self._run_cli([*wt_tokens, "--json"], cwd=wt31)
        self.assertEqual(rc_r31, 0, f"{out_r31}\n{err_r31}")
        self.assertEqual(json.loads(out_r31)["status"], "新记")

    def test_stage_briefs_explain_handoff_and_validate_offline(self) -> None:
        ref = self._seed_issue(title="阶段交回")
        folded = fold_issue(FakeForge(self.store_path).get_issue(ref), OWNER)
        brief = self.root / "brief.md"
        for unit, clauses in {
            "1": ("可行性", "风险"),
            "2": ("loop design-check --tier 定型 --file", "--design-file"),
            "3.1": ("loop pr create",),
            "5": ("只读", "解冲突", "目标分支", "候选版本", "改动范围", "检查结果", "合并方式"),
            "6": ("loop retro validate", "loop retro redact --check", "严禁执行 `loop retro apply`"),
        }.items():
            with self.subTest(unit=unit):
                session = "复盘" if unit == "6" else "阶段"
                _, body, _ = render_brief_body(folded, session, unit, 1, [], branch="loopwork/demo" if unit == "3.1" else None)
                self.assertIn("必读仓根 `AGENTS.md`", body)
                for clause in clauses:
                    self.assertIn(clause, body)
                if unit == "1":
                    self.assertNotIn("--design-file", body)
                    self.assertNotIn("设计正文须", body)
                brief.write_text(body, encoding="utf-8")
                rc, out, err = self._run_cli(
                    ["template", "brief", "--validate", "--session", session, "--unit", unit, "--file", str(brief)],
                    cwd=self.repo_dir,
                )
                self.assertEqual(rc, 0, out + err)

    def test_brief_priority_cli_and_explorer(self) -> None:
        from gate.exhaustive.explore import World

        ref = self._seed_issue(title="四层优先级")
        folded = fold_issue(FakeForge(self.store_path).get_issue(ref), OWNER)
        _, body, _ = render_brief_body(folded, "阶段", "3.1", 1, [], branch="loopwork/demo")
        priority = "规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。"
        self.assertIn(priority, body)
        self.assertIn("本地完整工程方法论", body)
        self.assertIn("无需重复", body)
        brief = self.root / "brief.md"
        brief.write_text(body, encoding="utf-8")
        rc, out, err = self._run_cli(["template", "brief", "--validate", "--file", str(brief)], cwd=self.repo_dir)
        self.assertEqual(rc, 0, out + err)
        world = World(self.root / "explore", deadline=None)
        record = {"kind": "brief", "stage": "3.1", "key": "brief:3.1#1"}
        for candidate in (body, body.replace(priority, ""), body.replace("Loop 硬协议不可覆盖", "")):
            comment = {"body": candidate + "\n<!-- loop:v1\n" + json.dumps(record) + "\n-->"}
            world.check_written_briefs("交付", [comment], [record])
        self.assertEqual(world.stats["证实/P-7 简报规则优先级"], 1)
        self.assertEqual(world.stats["补充检查告警/P-7"], 2)

    def test_te2_bundled_methods_static_gates_line_limits_and_27_skill_closure(self) -> None:
        report = validate_bundled_skills_and_methods(require_native=True)
        self.assertTrue(report.ok, f"Unexpected errors: {report.errors}")
        self.assertEqual(report.errors, ())
        self.assertEqual(report.checked_methods, EXPECTED_METHOD_FILES)
        self.assertEqual(report.checked_skills, ALL_BUNDLED_SKILLS)
        self.assertEqual(len(ALL_BUNDLED_SKILLS), 27)

        referenced: set[str] = set()
        for fname in EXPECTED_METHOD_FILES:
            text = (METHODS_REPO_DIR / fname).read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), 80, fname)
            self.assertEqual(check_no_host_or_model_binding(text, label=fname), [])
            referenced.update(extract_method_skill_refs(text))
        self.assertEqual(referenced, set(ALL_BUNDLED_SKILLS))

        for doc_path in (
            REPO_ROOT / "SKILL.md",
            SRC_DIR / "xxn_lite_loop" / "templates" / "brief.md",
            SRC_DIR / "xxn_lite_loop" / "templates" / "receipt.md",
        ):
            self.assertEqual(check_no_host_or_model_binding(doc_path.read_text(encoding="utf-8"), label=str(doc_path)), [])

    def test_te3_role_pruning_review_limit_rules_and_fix_batch_no_wait_ci(self) -> None:
        ref_unset = self._seed_issue(title="TE3-无上限单仓", repos=["org/app"], review_limit=None)
        ref_lim2 = self._seed_issue(title="TE3-上限2多仓", repos=["org/app", "org/web"], review_limit=2)
        forge = FakeForge(self.store_path)
        folded_unset = fold_issue(forge.get_issue(ref_unset), OWNER)
        folded_lim2 = fold_issue(forge.get_issue(ref_lim2), OWNER)

        for session, unit_id in (("阶段", "2"), ("阶段", "4"), ("阶段", "5"), ("复盘", "6"), ("裁决", "裁决:receipt:2#1"), ("跟进", "跟进")):
            _, body_nc, _ = render_brief_body(folded_unset, session, unit_id, 1, [])
            for noise in ("干活分支", "loopwork/", "git push origin HEAD:refs/heads/", "loop pr create", "delivery_pr", "--join"):
                self.assertNotIn(noise, body_nc, f"Non-code unit {unit_id} leaked noise {noise!r}")
            self.assertIn("hints.md", body_nc)

        _, body_31_unset, _ = render_brief_body(
            folded_unset, "阶段", "3.1", 1, [], branch="loopwork/org+app-1-3.1-r1"
        )
        self.assertIn("当前生效路线未设上限", body_31_unset)
        self.assertIn("勿在交付/修复会话内同步等待远端 PR CI", body_31_unset)
        self.assertNotIn("--join", body_31_unset)

        _, body_31_lim2, _ = render_brief_body(
            folded_lim2, "阶段", "3.1", 1, [], branch="loopwork/org+app-2-3.1-r1"
        )
        self.assertIn("当前生效路线为 2 轮", body_31_lim2)
        self.assertIn("第 2 轮通过且 blocking=0 仍可交 `status: 完成`", body_31_lim2)
        self.assertIn("第 2 轮未通过或出现第 3 轮即永久锁定本 attempt", body_31_lim2)
        self.assertIn("--join '<根认领ID>'", body_31_lim2)

        _, body_fix_lim2, fix_dw = render_brief_body(
            folded_lim2, "修复", "3.修-B1", 1, [], problems=["P1"], branch="loopwork/org+app-2-fix-b1-r1"
        )
        self.assertEqual(fix_dw, ["PR 已建且完成本地快检与非作者独立实证", "相关测试期望通过", {"id": "impact", "impact_ids": ["TE-1"]}])
        self.assertIn("当前生效路线为 2 轮", body_fix_lim2)
        self.assertIn("勿在交付/修复会话内同步等待远端 PR CI", body_fix_lim2)

        ref_fix = self._seed_issue(
            title="TE3-修复不等远端CI",
            repos=["org/app"],
            review_limit=2,
            stages=[("4", "环境验证")],
        )
        sched = self.home / "roles" / "调度"
        rc_nx4, out_nx4, err_nx4 = self._run_cli(["next", "--issue", ref_fix, "--json"], cwd=sched)
        self.assertEqual(rc_nx4, 0, err_nx4)
        act4 = json.loads(out_nx4)["actions"][0]
        rc_b4, out_b4, err_b4 = self._run_cli(["brief", "--action", act4["key"]], cwd=sched)
        self.assertEqual(rc_b4, 0, err_b4)
        b4 = json.loads(out_b4)

        dir4 = self.root / "s4"
        dir4.mkdir()
        rc_c4, out_c4, err_c4 = self._run_cli(["claim", "--brief", b4["fq_key"], "--mode", "light", "--json"], cwd=dir4)
        self.assertEqual(rc_c4, 0, err_c4)
        cid4 = json.loads(out_c4)["claim_id"]
        f_r4 = dir4 / "r4.md"
        f_r4.write_text(
            "---\nstatus: 完成\nresult: 有问题\n"
            "checks:\n  - id: C1\n    ok: true\n    evidence: 发现 P1\n"
            "  - {id: TE-1, ok: false, evidence: 触发空指针}\n"
            "problems:\n  - pid: P1\n    triage: 修\n    state: 待修\n    baseline: rel-1\n    repro: 触发空指针\n"
            "---\n发现问题 P1\n",
            encoding="utf-8",
        )
        rc_s4, _, err_s4 = self._run_cli(
            ["receipt", "--brief", b4["fq_key"], "--claim", cid4, "--file", str(f_r4)], cwd=dir4
        )
        self.assertEqual(rc_s4, 0, err_s4)

        rc_nxs, out_nxs, err_nxs = self._run_cli(["next", "--issue", ref_fix, "--json"], cwd=sched)
        self.assertEqual(rc_nxs, 0, err_nxs)
        act_stop4 = json.loads(out_nxs)["actions"][0]
        self.assertEqual(act_stop4["type"], "结束会话")
        rc_st4, _, err_st4 = self._run_cli(["stop", "--action", act_stop4["key"]], cwd=sched)
        self.assertEqual(rc_st4, 0, err_st4)

        rc_nxf, out_nxf, err_nxf = self._run_cli(["next", "--issue", ref_fix, "--json"], cwd=sched)
        self.assertEqual(rc_nxf, 0, err_nxf)
        act_fix = json.loads(out_nxf)["actions"][0]
        self.assertEqual(act_fix["unit"], "3.修-B1")
        self.assertEqual(act_fix["done_when"], ["PR 已建且完成本地快检与非作者独立实证", "相关测试期望通过", {"id": "impact", "impact_ids": ["TE-1"]}])
        rc_bf, out_bf, err_bf = self._run_cli(["brief", "--action", act_fix["key"]], cwd=sched)
        self.assertEqual(rc_bf, 0, err_bf)
        bf = json.loads(out_bf)

        bare = self.root / "org_app_bare.git"
        _git(self.root, "init", "--bare", str(bare))
        clone = self.root / "org_app_clone"
        _git(self.root, "clone", str(bare), str(clone))
        _git(clone, "checkout", "-b", "main")
        (clone / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", "app.py")
        _git(clone, "commit", "-m", "init")
        _git(clone, "push", "origin", "main")
        _git(clone, "push", "origin", f"HEAD:refs/heads/{bf['baseline_branch']}")

        wt = self.root / "wt_fix_b1"
        _git(clone, "worktree", "add", str(wt), "-b", bf["branch"])
        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "fix P1")
        head_sha = _git(wt, "rev-parse", "HEAD")

        rc_cf, out_cf, err_cf = self._run_cli(["claim", "--brief", bf["fq_key"], "--repo", "org/app", "--json"], cwd=wt)
        self.assertEqual(rc_cf, 0, err_cf)
        cid_fix = json.loads(out_cf)["claim_id"]

        forge.reload()
        forge.set_pr(
            ref_fix,
            "3.修-B1#1",
            pr_id="PR #99",
            head=head_sha,
            repo="org/app",
            branch=bf["branch"],
            head_branch=bf["branch"],
            base_branch=bf["baseline_branch"],
            state="open",
            ci="pending",
            required_ci={"ci-result": "pending"},
        )

        f_rf = wt / "rfix.md"
        f_rf.write_text(
            "---\nstatus: 完成\n"
            "checks:\n"
            "  - id: C1\n    ok: true\n    evidence: PR #99 已建，本地快检与非作者实证全绿\n"
            "  - id: C2\n    ok: true\n    evidence: TE-1 实跑通过\n"
            "  - {id: impact, ok: true, evidence: TE-1|修复空指针}\n"
            "fixes:\n  P1: 修好\n"
            "reviews:\n  - round: 1\n    pass: true\n    blocking: 0\n    summary: 非作者独立实证零阻塞通过\n"
            "---\n修复完成，不等远端 CI 即交回。\n",
            encoding="utf-8",
        )
        rc_rf, out_rf, err_rf = self._run_cli(
            ["receipt", "--brief", bf["fq_key"], "--claim", cid_fix, "--file", str(f_rf)], cwd=wt
        )
        self.assertEqual(rc_rf, 0, f"Fix receipt should succeed while remote CI is pending: {out_rf}\n{err_rf}")

        merge_action_key = None
        for _ in range(4):
            rc_n, out_n, err_n = self._run_cli(["next", "--issue", ref_fix, "--json"], cwd=sched)
            self.assertEqual(rc_n, 0, err_n)
            acts = json.loads(out_n)["actions"]
            if not acts:
                break
            a0 = acts[0]
            if a0["type"] == "结束会话":
                self.assertEqual(self._run_cli(["stop", "--action", a0["key"]], cwd=sched)[0], 0)
            elif a0["type"] == "记确认（自动通过）":
                self.assertEqual(self._run_cli(["record", "confirm", "--action", a0["key"]], cwd=sched)[0], 0)
            elif a0["type"] == "合进基线":
                merge_action_key = a0["key"]
                rc_m1, out_m1, _ = self._run_cli(["merge", "--action", merge_action_key], cwd=sched)
                self.assertEqual(rc_m1, 3, f"Scheduler must return retryable rc=3 while CI is pending: {out_m1}")
                m1 = json.loads(out_m1)
                self.assertEqual(m1["status"], "等待CI")
                forge.reload()
                forge.set_pr(
                    ref_fix,
                    "3.修-B1#1",
                    pr_id="PR #99",
                    head=head_sha,
                    repo="org/app",
                    branch=bf["branch"],
                    head_branch=bf["branch"],
                    base_branch=bf["baseline_branch"],
                    state="open",
                    ci="pass",
                    required_ci={"ci-result": "pass"},
                )
                rc_m2, out_m2, err_m2 = self._run_cli(["merge", "--action", merge_action_key], cwd=sched)
                self.assertEqual(rc_m2, 0, f"Scheduler merge should pass once CI is green: {out_m2}\n{err_m2}")
                self.assertTrue(json.loads(out_m2)["merged"])
                break
        self.assertIsNotNone(merge_action_key, "Expected scheduler to emit merge action")

    def test_te1_stage2_review_limit_outer_ruling_boundary_template_bundle_and_planning_method(self) -> None:
        ref_unset = self._seed_issue(title="TE1-阶段2无上限", repos=["org/app"], review_limit=None)
        ref_lim2 = self._seed_issue(title="TE1-阶段2上限2", repos=["org/app"], review_limit=2)
        forge = FakeForge(self.store_path)
        folded_unset = fold_issue(forge.get_issue(ref_unset), OWNER)
        folded_lim2 = fold_issue(forge.get_issue(ref_lim2), OWNER)

        _, body_2_lim2, _ = render_brief_body(folded_lim2, "阶段", "2", 1, [])
        _, body_2_unset, _ = render_brief_body(folded_unset, "阶段", "2", 1, [])
        _, body_31_lim2, _ = render_brief_body(
            folded_lim2, "阶段", "3.1", 1, [], branch="loopwork/org+app-2-3.1-r1"
        )
        _, body_fix_lim2, _ = render_brief_body(
            folded_lim2, "修复", "3.修-B1", 1, [], problems=["P1"], branch="loopwork/org+app-2-fix-b1-r1"
        )

        self.assertIn("评审轮次上限：当前生效路线为 2 轮", body_2_lim2)
        self.assertIn("评审轮次上限：当前生效路线未设上限", body_2_unset)
        for label, body in (
            ("stage2_lim2", body_2_lim2),
            ("stage2_unset", body_2_unset),
            ("stage31_lim2", body_31_lim2),
            ("fix_lim2", body_fix_lim2),
        ):
            self.assertIn("严禁继续私开下一轮复审或用内部子代理代替正式裁决", body, label)
            self.assertIn("`status: 卡住`", body, label)
            self.assertIn("由调度拉起独立裁决会话", body, label)
            self.assertEqual(check_no_host_or_model_binding(body, label=label), [])
            _assert_brief_commands_shell_and_checker_safe(self, body)

        brief_tpl = (SRC_DIR / "xxn_lite_loop" / "templates" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("固定 5 行路径中立指引", brief_tpl)
        self.assertIn("`loop help --method <阶段名> --bundle`", brief_tpl)
        self.assertIn("`loop help --method common`", brief_tpl)
        self.assertEqual(check_no_host_or_model_binding(brief_tpl, label="templates/brief.md"), [])

        planning_md = (METHODS_REPO_DIR / "planning.md").read_text(encoding="utf-8")
        hard = planning_md.partition("## 默认内环实践")[0]
        self.assertRegex(hard, r"多仓需求.*单个交付子阶段须绑定单一目标仓与单 PR.*逐仓核对.*repo_tracks"
                               r".*base_branch.*test_branch.*release_branch.*按跨仓依赖串行编排")
        self.assertRegex(hard, r"首轮目录检索.*精读第 4 个源码文件前.*并行扇出只读取证")
        self.assertRegex(hard, r"阶段 2 回执首段.*调查域拆分清单.*单域免扇出依据")
        self.assertLessEqual(len(planning_md.splitlines()), 80)
        self.assertIn("review_limit", planning_md)
        self.assertIn("按需单次", planning_md)
        self.assertIn("0 轮对抗", planning_md)
        self.assertIn("严禁第 2 轮及以上文字复审循环", planning_md)
        self.assertIn("status: 卡住", planning_md)
        self.assertEqual(set(extract_method_skill_refs(planning_md)), {"architect", "interrogate", "arena"})
        self.assertEqual(check_no_host_or_model_binding(planning_md, label="methods/planning.md"), [])
        self.assertIsNone(re.search(r"\bloop\s+(?:help|retro)\b", planning_md, re.IGNORECASE))


if __name__ == "__main__":
    unittest.main()
