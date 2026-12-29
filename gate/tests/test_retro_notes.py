"""Unit tests for TE-2 tail (`loop patrol --help`), TE-5 (`retro-notes.md` cleanup/dedup/idempotency),
and TE-6 (`retro notes` I5 double-layer permission lock & symlink rejection).
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.fs_fixtures import assert_bytes_unchanged, read_bytes_exact, snapshot_bytes, write_bytes_exact
from xxn_lite_loop import loop  # noqa: E402
from xxn_lite_loop.paths import classify_loop_workdir  # noqa: E402
from xxn_lite_loop.patrol_probe import format_patrol_prescreen_contract_text  # noqa: E402
from xxn_lite_loop.retro_notes import (  # noqa: E402
    default_retro_notes_path,
    parse_retro_notes_text,
    process_retro_notes,
    retro_notes_lock_path,
)
from xxn_lite_loop.role_table import resolve_main_checkout_command_role  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402

_FORBIDDEN_DAEMON_TOKENS_B64: tuple[str, ...] = (
    "bGF1bmNoZA==",
    "c3lzdGVtZA==",
    "Y3JvbnRhYg==",
    "dGFzayBzY2hlZHVsZXI=",
)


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


def _base_env(home: Path, *, session_root: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XXN_LOOP_SESSION_ROOT", "LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE")
    }
    env["XXN_LOOP_HOME"] = str(home)
    if session_root is not None:
        env["XXN_LOOP_SESSION_ROOT"] = str(session_root)
    return env


def _init_git_repo_with_worktree(root: Path, slug: str = "team/api") -> tuple[Path, Path, Path]:
    main_repo = root / "main-repo"
    main_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(main_repo)], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "remote", "add", "origin", f"https://github.com/{slug}.git"], check=True)
    (main_repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)

    wt_dir = root / "linked-wt"
    subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "wt-branch", str(wt_dir)], check=True)
    dot_git = (wt_dir / ".git").read_text(encoding="utf-8").strip()
    assert dot_git.startswith("gitdir:")
    wt_gitdir = Path(dot_git.split(":", 1)[1].strip())
    if not wt_gitdir.is_absolute():
        wt_gitdir = (wt_dir / wt_gitdir).resolve()
    return main_repo, wt_dir, wt_gitdir


class TestTE2TailPatrolHelpContract(unittest.TestCase):
    def test_patrol_help_renders_zero_token_prescreen_contract_without_host_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _base_env(root / "loop-home")
            rc, out, err = _run_loop_inproc(["patrol", "--help"], cwd=root, env=env)
        self.assertEqual(rc, 0, err)
        contract_text = format_patrol_prescreen_contract_text()
        self.assertIn(contract_text, out)
        for required_tok in (
            "XXN_LOOP_PATROL_PRESCREEN_CMD",
            "XXN_LOOP_HOST_SESSIONS",
            "XXN_LOOP_HOME",
            "0 = 需唤醒",
            "10 = 无变化",
            "probe_meta",
            "background_active",
            "transient_grace_seconds",
            "unverified_session_stale",
        ):
            self.assertIn(required_tok, out)
        self.assertEqual(check_no_host_or_model_binding(out, label="loop patrol --help"), [])
        low = out.lower()
        for tok_b64 in _FORBIDDEN_DAEMON_TOKENS_B64:
            tok = base64.b64decode(tok_b64).decode("ascii")
            self.assertNotIn(tok, low, f"loop patrol --help leaked daemon name {tok!r}")


class TestTE5RetroNotesCleanupDedupIdempotency(unittest.TestCase):
    def test_te8_nonstandard_dimensions_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "retro-notes.md"
            original = "- [维度: 自定义] 甲\n- 乙 [维度: 工程] [维度: 流程]\n- 丙 [维度: 工程]\n"
            path.write_text(original, encoding="utf-8")

            def run(*args):
                return _run_loop_inproc(["retro", "notes", "--file", str(path), *args],
                                        cwd=root, env=_base_env(root / "home"))

            rc, out, err = run("--json")
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["open_count"], 3)
            self.assertEqual(len(payload["warnings"]), 2)
            self.assertEqual([n["dimension"] for n in payload["open_notes"]], [None, None, "工程/引擎"])
            rc, out, err = run()
            self.assertEqual(rc, 0, err)
            for warning in payload["warnings"]:
                self.assertIn(warning, out)
            for args in (("--add", "新条目"), ("--add", "[维度: 自定义] 丁"), ("--apply",), ("--dimension", "非法")):
                self.assertEqual(run(*args)[0], 1, args)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_pipe_dimension_with_dispositions_and_free_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.md"
            free = "- 维度：需要确认分类口径是否清晰\n"
            path.write_text(free + "".join(
                f"- [2026-12-19] `org/app#1` | 问题{i} | 维度：工程 {tag}\n"
                for i, tag in enumerate(("[已处理]", "[不处理]", "[已转单: team/api#7]"))
            ), encoding="utf-8")
            result = process_retro_notes(file_path=path, apply=True)
            self.assertEqual([n["dimension"] for n in result["removed_notes"]], ["工程/引擎"] * 3)
            self.assertEqual(path.read_text(encoding="utf-8"), free)

    def test_add_leading_dimension_with_and_without_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _base_env(root / "home")
            for i, issue in enumerate(((), ("--issue", "team/api#1"))):
                path = root / f"notes-{i}.md"
                args = ["retro", "notes", "--json", "--file", str(path), *issue, "--add"]
                for body in ("维度：流程 | 缓存问题", "[维度: 非法] 正文",
                             "正文 | 维度：流程 [维度: 工程]"):
                    self.assertEqual(_run_loop_inproc(
                        [*args, body, "--dimension", "工程"], cwd=root, env=env
                    )[0], 1)
                    self.assertFalse(path.exists())
                for opts in ([], ["--dimension", "engine"]):
                    rc, out, err = _run_loop_inproc(
                        [*args, "维度：工程 | 缓存问题", *opts], cwd=root, env=env
                    )
                    self.assertEqual(rc, 0, err)
                    self.assertEqual(json.loads(out)["added_note"]["dimension"], "工程/引擎")
                    note = parse_retro_notes_text(path.read_text(encoding="utf-8"))[-1]
                    self.assertEqual((note.dimension, note.clean_body), ("工程/引擎", "缓存问题"))

    def test_dimensions_and_legacy_fence_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            env = _base_env(home)
            path = default_retro_notes_path(home)
            path.parent.mkdir(parents=True)
            old = parse_retro_notes_text("- 旧笔记")[0].note_id
            path.write_text("- 旧笔记\n\n  ~~~\n  team/api#999\n  ~~~\n  team/api#42\n", encoding="utf-8")
            self.assertEqual(process_retro_notes(loop_home=home)["open_notes"][0]["issue_refs"], ["team/api#42"])
            process_retro_notes(loop_home=home, resolve_ids=[old], apply=True)
            self.assertEqual(path.read_text(encoding="utf-8"), "")

            def notes(*args):
                return _run_loop_inproc(["retro", "notes", "--json", *args], cwd=root, env=env)

            for args in (("--add", "相同"), ("--add", "相同", "--dimension", "engine"),
                         ("--add", "相同 | 维度：流程"), ("--add", "[维度: personal] 相同")):
                self.assertEqual(notes(*args)[0], 0, args)
            preview = json.loads(notes()[1])
            self.assertEqual(preview["open_count"], 3)
            self.assertEqual(preview["by_dimension"]["工程/引擎"], 1)
            self.assertEqual(len({n["id"] for n in preview["open_notes"]}), 3)
            self.assertEqual(json.loads(notes("--dimension", "配置", "--dimension", "流程")[1])["open_count"], 2)
            before = snapshot_bytes(path)
            for args in (("--add", "[维度: 个人] a", "--dimension", "工程"),
                         ("--dimension", "bad"), ("--dimension", "流程", "--apply")):
                self.assertEqual(notes(*args)[0], 1)
                assert_bytes_unchanged(path, before)
            self.assertEqual(notes("--apply")[0], 0)
            self.assertFalse(json.loads(notes()[1])["changed"])

    def test_missing_state_dir_missing_file_and_empty_file_are_idempotent_without_mkdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            default_file = home / "state" / "retro-notes.md"

            rc_ro, out_ro, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_ro, 0, err_ro)
            d_ro = json.loads(out_ro)
            self.assertFalse(d_ro["exists"])
            self.assertFalse(d_ro["changed"])
            self.assertFalse(d_ro["written"])
            self.assertEqual(d_ro["open_count"], 0)
            self.assertFalse(home.exists())
            self.assertFalse(default_file.parent.exists())

            rc_app, out_app, err_app = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_app, 0, err_app)
            d_app = json.loads(out_app)
            self.assertFalse(d_app["exists"])
            self.assertFalse(d_app["changed"])
            self.assertFalse(d_app["written"])
            self.assertFalse(home.exists())
            self.assertFalse(retro_notes_lock_path(default_file).exists())

            rc_miss, _, err_miss = _run_loop_inproc(
                ["retro", "notes", "--resolve-id", "n-deadbeef00", "--apply"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_miss, 1)
            self.assertIn("未找到", err_miss)
            self.assertFalse(home.exists())

            default_file.parent.mkdir(parents=True)
            default_file.write_text("", encoding="utf-8")
            rc_emp, out_emp, err_emp = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_emp, 0, err_emp)
            d_emp = json.loads(out_emp)
            self.assertTrue(d_emp["exists"])
            self.assertFalse(d_emp["changed"])
            self.assertFalse(d_emp["written"])
            self.assertEqual(d_emp["total_parsed"], 0)
            self.assertFalse(retro_notes_lock_path(default_file).exists())

    def test_bom_crlf_dual_format_inline_and_cli_dispositions_dedup_and_second_run_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)

            sample_lf = (
                "# 复盘随手笔记\n"
                "\n"
                "保留说明段落，用于确认自由块不被误改。\n"
                "\n"
                "```markdown\n"
                "- [2026-12-01] `team/api#999` | 环节：示例 | 现象：代码块里的列表不能误判为笔记\n"
                "\n"
                "\n"
                "代码块内连续两个空行必须原样保留\n"
                "```\n"
                "\n"
                "- [x] [2026-12-08 09:00] `team/api#1` | 环节：交付 | 现象：勾选已处理项应整条移除\n"
                "  缩进续行也应一并移除\n"
                "- [2026-12-08 10:00] `team/api#1` | 环节：巡检 | 现象：行内中文已处理 [已处理]\n"
                "- [2026-12-08 11:00] `team/api#2` | 环节：收尾 | 现象：已转出新单 [已转单: team/api#88]\n"
                "- [2026-12-08 12:00] `team/api#2` | 环节：验收 | 现象：偶发忽略 [不处理]\n"
                "- [2026-12-09 08:30] `team/api#1` | 环节：巡检 | 现象：快照失效提示模糊\n"
                "- [2026-12-10 14:20] `team/api#2` | 环节：巡检 | 现象：快照失效提示模糊\n"
                "- **2026-12-09 · 规划环节**（team/api#3）：需要 CLI resolve 清理\n"
                "- **2026-12-10 · 交付环节**（team/api#3）：需要 CLI track 转单\n"
                "- [2026-12-10] `team/api#4` | 环节：复盘 | 现象：需要 CLI wontfix 清理\n"
                "- [2026-12-11] `team/api#4` | 环节：收尾 | 现象：缺单号裸标记必须保守保留 [已转单]\n"
            )
            raw_bom_crlf = b"\xef\xbb\xbf" + sample_lf.replace("\n", "\r\n").encode("utf-8")
            write_bytes_exact(notes_path, raw_bom_crlf)

            rc_p, out_p, err_p = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_p, 0, err_p)
            prev = json.loads(out_p)
            self.assertTrue(prev["exists"])
            self.assertTrue(prev["changed"])
            self.assertFalse(prev["written"])
            assert_bytes_unchanged(notes_path, raw_bom_crlf)
            self.assertEqual(prev["removed_count"], 4)
            self.assertEqual(prev["deduplicated_count"], 1)
            self.assertEqual(prev["total_open_count"], 5)
            self.assertEqual(len(prev["warnings"]), 1)
            self.assertIn("[已转单]", prev["warnings"][0])
            self.assertFalse(any("team/api#999" in n["issue_refs"] for n in prev["open_notes"]))

            rc_f, out_f, err_f = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#3", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_f, 0, err_f)
            filt = json.loads(out_f)
            self.assertEqual(filt["issue_filter"], ["team/api#3"])
            self.assertEqual(filt["open_count"], 2)
            self.assertEqual(filt["total_open_count"], 5)
            self.assertEqual(filt["removed_notes"], [])
            self.assertEqual(filt["warnings"], [])

            by_text = {n["text"]: n["id"] for n in prev["open_notes"]}
            id_resolve = next(nid for txt, nid in by_text.items() if "CLI resolve" in txt)
            id_track = next(nid for txt, nid in by_text.items() if "CLI track" in txt)
            id_wontfix = next(nid for txt, nid in by_text.items() if "CLI wontfix" in txt)
            id_dedup = next(nid for txt, nid in by_text.items() if "快照失效提示模糊" in txt)

            for bad_argv in (
                ["retro", "notes", "--issue", "team/api#3", "--apply"],
                ["retro", "notes", "--resolve-id", "n-missing123", "--apply"],
                ["retro", "notes", "--track-id", id_track, "--apply"],
                ["retro", "notes", "--track-id", f"{id_track}=", "--apply"],
                ["retro", "notes", "--track-id", f"{id_track}=   ", "--apply"],
                ["retro", "notes", "--resolve-id", id_resolve, "--wontfix-id", id_resolve, "--apply"],
            ):
                with self.subTest(bad_argv=bad_argv):
                    rc_bad, _, _ = _run_loop_inproc(bad_argv, cwd=outside, env=env)
                    self.assertEqual(rc_bad, 1)
                    assert_bytes_unchanged(notes_path, raw_bom_crlf)

            rc_a, out_a, err_a = _run_loop_inproc(
                [
                    "retro",
                    "notes",
                    "--resolve-id",
                    id_resolve,
                    "--track-id",
                    f"{id_track}=team/api#200",
                    "--wontfix-id",
                    id_wontfix,
                    "--apply",
                    "--json",
                ],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_a, 0, err_a)
            res_a = json.loads(out_a)
            self.assertTrue(res_a["written"])
            self.assertTrue(res_a["changed"])
            self.assertEqual(res_a["removed_count"], 7)
            self.assertEqual(res_a["deduplicated_count"], 1)
            self.assertEqual(res_a["open_count"], 2)

            after_bytes = read_bytes_exact(notes_path)
            self.assertFalse(after_bytes.startswith(b"\xef\xbb\xbf"), "BOM must be stripped on write")
            self.assertNotIn(b"\r", after_bytes, "CRLF must be normalized to LF on write")
            after_text = after_bytes.decode("utf-8")

            self.assertIn("# 复盘随手笔记", after_text)
            self.assertIn("保留说明段落，用于确认自由块不被误改。", after_text)
            self.assertIn(
                "- [2026-12-01] `team/api#999` | 环节：示例 | 现象：代码块里的列表不能误判为笔记\n\n\n代码块内连续两个空行必须原样保留\n```",
                after_text,
            )
            self.assertIn("缺单号裸标记必须保守保留 [已转单]", after_text)
            for gone in (
                "勾选已处理项应整条移除",
                "缩进续行也应一并移除",
                "行内中文已处理",
                "已转出新单",
                "偶发忽略",
                "CLI resolve",
                "CLI track",
                "CLI wontfix",
            ):
                self.assertNotIn(gone, after_text)

            open_after = {n["id"]: n for n in res_a["open_notes"]}
            self.assertIn(id_dedup, open_after)
            self.assertEqual(open_after[id_dedup]["issue_refs"], ["team/api#1", "team/api#2"])
            self.assertEqual(open_after[id_dedup]["merged_count"], 2)

            lock_p = retro_notes_lock_path(notes_path)
            if lock_p.exists():
                lock_p.unlink()
            rc_a2, out_a2, err_a2 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a2, 0, err_a2)
            res_a2 = json.loads(out_a2)
            self.assertFalse(res_a2["changed"])
            self.assertFalse(res_a2["written"])
            assert_bytes_unchanged(notes_path, after_bytes)
            self.assertFalse(lock_p.exists(), "No-op --apply must not acquire or recreate lock file")
            self.assertIn(id_dedup, {n["id"] for n in res_a2["open_notes"]})

    def test_r1_review_regressions_inline_code_checkbox_dedup_issue_scope_and_lock_timeout_rc3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)

            notes_path.write_text(
                (
                    "- [2026-12-10] `team/api#1` | 状态始终显示 `[已处理]`，需要修复\n"
                    "- [2026-12-10] `team/api#1` | 冒号后缺单号 [已转单 :]\n"
                    "- [2026-12-10] `team/other#2` | 中文冒号缺单号 [已转单 ：]\n"
                    "- [x] [2026-12-10] `team/other#2` | 其他需求的已闭环正文\n"
                    "- [ ] [x] 状态显示异常\n"
                    "- [ ] [x] 状态显示异常\n"
                ),
                encoding="utf-8",
            )

            rc_f, out_f, err_f = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#1", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_f, 0, err_f)
            filt = json.loads(out_f)
            self.assertEqual(filt["open_count"], 2)
            self.assertEqual(filt["removed_notes"], [])
            self.assertEqual(len(filt["warnings"]), 1)
            self.assertNotIn("team/other#2", json.dumps(filt, ensure_ascii=False))

            with mock.patch("xxn_lite_loop.retro_notes.file_lock", side_effect=TimeoutError("lock busy")):
                rc_to, out_to, err_to = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_to, 3, err_to)
            self.assertEqual(json.loads(out_to)["exit_code"], 3)

            rc_a1, out_a1, err_a1 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a1, 0, err_a1)
            d1 = json.loads(out_a1)
            self.assertTrue(d1["written"])
            self.assertEqual(d1["open_count"], 4)
            text1 = notes_path.read_text(encoding="utf-8")
            self.assertIn("状态始终显示 `[已处理]`，需要修复", text1)
            self.assertIn("[已转单 :]", text1)
            self.assertIn("[已转单 ：]", text1)
            self.assertIn("- [ ] [x] 状态显示异常\n", text1)

            rc_a2, out_a2, err_a2 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a2, 0, err_a2)
            d2 = json.loads(out_a2)
            self.assertFalse(d2["changed"])
            self.assertFalse(d2["written"])
            self.assertEqual(d2["open_count"], 4)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), text1)

    def test_custom_file_override_and_parse_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-notes.md"
            custom.write_text("- [x] 已完成\n- 未完成项\n", encoding="utf-8")
            parsed = parse_retro_notes_text(custom.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed), 2)
            res = process_retro_notes(file_path=custom, apply=True)
            self.assertTrue(res["written"])
            self.assertEqual(res["open_count"], 1)
            self.assertEqual(custom.read_text(encoding="utf-8"), "- 未完成项\n")

    def test_r2_dedup_fidelity_fallback_and_dual_issue_reread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)

            notes_path.write_text(
                (
                    "- [x] `team/api#9` | 触发写盘的已闭环项\n"
                    "- [2026-12-09] `team/api#1` | 日志原文 `a  b` 与 `x||y` 及 `(team/api#1)`\n"
                    "  重复子行\n"
                    "  重复子行\n"
                    "- [2026-12-10] `team/api#2` | 日志原文 `a  b` 与 `x||y` 及 `(team/api#1)`\n"
                    "  重复子行\n"
                    "  重复子行\n"
                    "- **无法安全合并**  保留原位（`team/api#11`）\n"
                    "- **无法安全合并**  保留原位（`team/api#22`）\n"
                ),
                encoding="utf-8",
            )

            rc_p, out_p, err_p = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_p, 0, err_p)
            prev = json.loads(out_p)
            self.assertEqual(prev["removed_count"], 1)
            self.assertEqual(prev["deduplicated_count"], 1)
            self.assertEqual(prev["open_count"], 3)

            rc_a, out_a, err_a = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a, 0, err_a)
            res_a = json.loads(out_a)
            self.assertTrue(res_a["written"])
            self.assertEqual(res_a["deduplicated_count"], 1)
            self.assertEqual(res_a["open_count"], 3)

            disk = notes_path.read_text(encoding="utf-8")
            self.assertIn(
                "- [2026-12-10] `team/api#1`, `team/api#2` | 日志原文 `a  b` 与 `x||y` 及 `(team/api#1)`\n"
                "  重复子行\n"
                "  重复子行\n",
                disk,
            )
            self.assertIn("- **无法安全合并**  保留原位（`team/api#11`）\n", disk)
            self.assertIn("- **无法安全合并**  保留原位（`team/api#22`）\n", disk)

            for ref in ("team/api#1", "team/api#2"):
                rc_r, out_r, err_r = _run_loop_inproc(
                    ["retro", "notes", "--issue", ref, "--json"],
                    cwd=outside,
                    env=env,
                )
                self.assertEqual(rc_r, 0, err_r)
                dr = json.loads(out_r)
                self.assertEqual(dr["open_count"], 1, f"lost merged note on --issue {ref}")
                self.assertEqual(dr["open_notes"][0]["issue_refs"], ["team/api#1", "team/api#2"])

            for ref in ("team/api#11", "team/api#22"):
                rc_r, out_r, err_r = _run_loop_inproc(
                    ["retro", "notes", "--issue", ref, "--json"],
                    cwd=outside,
                    env=env,
                )
                self.assertEqual(rc_r, 0, err_r)
                dr = json.loads(out_r)
                self.assertEqual(dr["open_count"], 1, f"lost fallback note on --issue {ref}")
                self.assertEqual(dr["open_notes"][0]["merged_count"], 1)

            rc_a2, out_a2, err_a2 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a2, 0, err_a2)
            res_a2 = json.loads(out_a2)
            self.assertFalse(res_a2["changed"])
            self.assertFalse(res_a2["written"])
            self.assertEqual(res_a2["deduplicated_count"], 0)
            self.assertEqual(res_a2["open_count"], 3)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), disk)

    def test_r2_tracked_backtick_refs_placeholders_and_inline_code_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)

            notes_path.write_text(
                (
                    "- [2026-12-10] `team/api#1` | 单反引号包裹单号 [已转单: `team/api#88`]\n"
                    "- [2026-12-10] `team/api#1` | 双反引号包裹单号 [已转单: ``team/api#89``]\n"
                    "- [2026-12-10] `team/api#1` | 空格分隔反引号单号 [已转单 `team/api#90`]\n"
                    "- [2026-12-10] `team/api#2` | 代码段内完整转单示例 `[已转单: team/api#91]`\n"
                    "- [2026-12-10] `team/api#2` | 双反引号包转单示例 ``[已转单: `team/api#92`]``\n"
                    "- [2026-12-10] `team/api#2` | 括号落在代码段内 [已转单: `foo] bar`\n"
                    "- [2026-12-10] `team/api#3` | 空反引号占位 [已转单: ``]\n"
                    "- [2026-12-10] `team/api#3` | 反引号空白占位 [已转单: ` `]\n"
                    "- [2026-12-10] `team/api#3` | 反引号冒号占位 [已转单: `:`]\n"
                    "- [2026-12-10] `team/api#3` | 单反引号占位 [已转单: `]\n"
                    "- [2026-12-10] `team/api#4` | 代码外转义反引号 \\`[已处理]\\`\n"
                    "- [2026-12-10] `team/api#4` | 代码外转义反斜杠加代码段 \\\\`[已处理]`\n"
                    "- [2026-12-10] `team/api#4` | 三反斜杠转义反引号 \\\\\\`[已处理]\\`\n"
                    "- [2026-12-10] `team/api#4` | 代码段内尾反斜杠不转义 `[已处理]\\`\n"
                    "- [2026-12-10] `team/api#5` | 跨续行行内代码 `[已处理]\n"
                    "  在非围栏续行闭合`\n"
                    "- [2026-12-10] `team/api#5` | 未闭合反引号不与围栏配对 `示例 [已处理]\n"
                    "  ```\n"
                    "  fence_tick = '`'\n"
                    "  ```\n"
                    "- [2026-12-10] `team/api#5` | 首行无闭环标记\n"
                    "  续行里出现 [已处理] 和 [已转单: team/api#99] 不得闭环\n"
                ),
                encoding="utf-8",
            )

            rc_a, out_a, err_a = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a, 0, err_a)
            res = json.loads(out_a)
            self.assertTrue(res["written"])

            removed_by_text = {r["text"]: r for r in res["removed_notes"]}
            self.assertEqual(len(res["removed_notes"]), 6)
            self.assertEqual(removed_by_text["单反引号包裹单号"]["tracked_ref"], "team/api#88")
            self.assertEqual(removed_by_text["双反引号包裹单号"]["tracked_ref"], "team/api#89")
            self.assertEqual(removed_by_text["空格分隔反引号单号"]["tracked_ref"], "team/api#90")
            self.assertTrue(any("代码外转义反引号" in t for t in removed_by_text))
            self.assertTrue(any("三反斜杠转义反引号" in t for t in removed_by_text))
            self.assertTrue(any("未闭合反引号不与围栏配对" in t for t in removed_by_text))

            self.assertEqual(len(res["warnings"]), 4)
            self.assertEqual(res["open_count"], 11)

            after = notes_path.read_text(encoding="utf-8")
            for kept in (
                "`[已转单: team/api#91]`",
                "``[已转单: `team/api#92`]``",
                "[已转单: `foo] bar`",
                "[已转单: ``]",
                "[已转单: ` `]",
                "[已转单: `:`]",
                "[已转单: `]",
                "\\\\`[已处理]`",
                "`[已处理]\\`",
                "跨续行行内代码 `[已处理]\n  在非围栏续行闭合`",
                "首行无闭环标记\n  续行里出现 [已处理] 和 [已转单: team/api#99] 不得闭环",
            ):
                self.assertIn(kept, after)
            self.assertNotIn("fence_tick", after)

    def test_r2_indented_fence_blank_lines_and_bounded_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)

            notes_path.write_text(
                (
                    "- [x] `team/api#1` | 已闭环含缩进围栏\n"
                    "  ```python\n"
                    "  closed_a = 1\n"
                    "\n"
                    "\n"
                    "  closed_b = 2\n"
                    "  ```\n"
                    "  已闭环围栏后继行\n"
                    "- [2026-12-10] `team/api#2` | 未闭环含缩进围栏\n"
                    "  ```python\n"
                    "  open_a = 1\n"
                    "\n"
                    "\n"
                    "  open_b = 2\n"
                    "  ```\n"
                    "- [x] `team/api#3` | 未闭合缩进围栏不得吞并下一条\n"
                    "  ```\n"
                    "  unclosed_body = 1\n"
                    "- [2026-12-10] `team/api#4` | 紧随其后的合法条目\n"
                    "  ```\n"
                    "  safe_item = 1\n"
                    "\n"
                    "  safe_item = 2\n"
                    "  ```\n"
                ),
                encoding="utf-8",
            )

            rc_a, out_a, err_a = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a, 0, err_a)
            res = json.loads(out_a)
            self.assertTrue(res["written"])
            self.assertEqual(res["removed_count"], 2)
            self.assertEqual(res["open_count"], 2)

            after = notes_path.read_text(encoding="utf-8")
            for gone in ("closed_a", "closed_b", "已闭环围栏后继行", "unclosed_body"):
                self.assertNotIn(gone, after)
            self.assertIn("  ```python\n  open_a = 1\n\n\n  open_b = 2\n  ```\n", after)
            self.assertIn("  ```\n  safe_item = 1\n\n  safe_item = 2\n  ```\n", after)

            rc_a2, out_a2, err_a2 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a2, 0, err_a2)
            res2 = json.loads(out_a2)
            self.assertFalse(res2["changed"])
            self.assertFalse(res2["written"])
            self.assertEqual(notes_path.read_text(encoding="utf-8"), after)

            over_limit_body = "".join(f"    line_{idx}\n" for idx in range(205))
            notes_path.write_text(
                f"- [x] `team/api#5` | 超界围栏\n    ```\n    top\n\n{over_limit_body}    ```\n- [2026-12-10] `team/api#6` | 保留\n",
                encoding="utf-8",
            )
            parsed_over = parse_retro_notes_text(notes_path.read_text(encoding="utf-8"))
            self.assertEqual(sum(1 for b in parsed_over if hasattr(b, "note_id")), 2)
            self.assertEqual(len(parsed_over[0].raw_lines), 3)


class TestTE6RetroNotesI5PermissionsAndSymlinks(unittest.TestCase):
    def test_double_layer_i5_permissions_across_roles_worktrees_and_main_checkout(self) -> None:
        self.assertEqual(resolve_main_checkout_command_role("retro", variant="notes"), "搭档")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)
            seed_content = "- [x] 已闭环项\n- 未闭环项\n"

            role_dirs: dict[str, Path] = {
                "搭档": home / "roles" / "搭档",
                "调度": home / "roles" / "调度",
                "巡检": home / "roles" / "巡检",
                "阶段": home / "work" / "team+api-1" / "3.1#1" / "team+api",
                "修复": home / "work" / "team+api-1" / "3.修-B1#1" / "team+api",
                "复盘": home / "work" / "team+api-1" / "6#1" / "team+api",
                "裁决": home / "work" / "team+api-1" / "裁决+1#1#1" / "team+api",
                "跟进": home / "work" / "team+api-1" / "跟进#1" / "team+api",
            }
            for d in role_dirs.values():
                d.mkdir(parents=True, exist_ok=True)

            for role_name, rdir in role_dirs.items():
                notes_path.write_text(seed_content, encoding="utf-8")
                env = _base_env(home, session_root=rdir)
                with mock.patch.dict(os.environ, env, clear=True):
                    cls = classify_loop_workdir(str(rdir))
                self.assertEqual(cls.state, "valid_role")
                assert cls.context is not None
                self.assertEqual(cls.context.role, role_name, f"role fixture mismatch for {rdir}")

                rc_g_ro, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--json"], cwd=rdir, env=env)
                self.assertEqual(rc_g_ro, 0, f"Guard should allow read-only retro notes for {role_name}")

                for flag in ("--set-watermark", "--pending-issue"):
                    argv = ["retro", "notes", flag, "team/api#244"]
                    guard_rc = _run_loop_inproc(["guard", "--", "loop", *argv], cwd=rdir, env=env)[0]
                    self.assertEqual(guard_rc, 0 if role_name == "搭档" else 2)
                    rc = _run_loop_inproc(argv, cwd=rdir, env=env)[0]
                    self.assertEqual(rc, 0 if role_name == "搭档" and flag == "--set-watermark" else 1)
                rc_g_app, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--apply"], cwd=rdir, env=env)
                self.assertEqual(
                    rc_g_app,
                    0 if role_name == "搭档" else 2,
                    f"Unexpected guard exit code for {role_name} on retro notes --apply",
                )

                rc_ro, _, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=rdir, env=env)
                self.assertEqual(rc_ro, 0, f"Read-only retro notes failed for {role_name}: {err_ro}")
                self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

                rc_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=rdir, env=env)
                if role_name == "搭档":
                    self.assertEqual(rc_app, 0)
                    self.assertEqual(notes_path.read_text(encoding="utf-8"), "- 未闭环项\n")
                else:
                    self.assertEqual(rc_app, 1, f"Command layer must reject retro notes --apply for {role_name}")
                    self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            main_repo, wt_dir, wt_gitdir = _init_git_repo_with_worktree(root, "team/api")
            cfg_path = home / ".loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            marker_path = wt_gitdir / "xxn-loop.json"

            notes_path.write_text(seed_content, encoding="utf-8")
            env_wt = _base_env(home)
            rc_u_ro, _, _ = _run_loop_inproc(["retro", "notes", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_u_ro, 0)
            rc_u_app, _, err_u_app = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_u_app, 1)
            self.assertNotIn("调度角色目录", err_u_app)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            marker_path.write_text(
                json.dumps(
                    {
                        "v": 1,
                        "role": "阶段",
                        "issue_ref": "team/api#1",
                        "unit_id": "3.2",
                        "attempt": 1,
                        "repo": "team/api",
                        "brief_key": "team/api#1:brief:3.2#1",
                        "claim_id": "team/api#1:claim:3.2#1:1",
                        "worktree_root": str(wt_dir.resolve()),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc_cg_app, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--apply"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_cg_app, 2)
            rc_cg_ro, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_cg_ro, 0)
            rc_c_ro, _, _ = _run_loop_inproc(["retro", "notes", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_c_ro, 0)
            rc_c_app, _, err_c_app = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_c_app, 1)
            self.assertNotIn("调度角色目录", err_c_app)
            self.assertIn("搭档角色目录", err_c_app)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            marker_path.write_text("{corrupt-json", encoding="utf-8")
            rc_bg_app, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--apply"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_bg_app, 2)
            rc_b_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_b_app, 1)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            notes_path.write_text(seed_content, encoding="utf-8")
            rc_main, out_main, err_main = _run_loop_inproc(
                ["retro", "notes", "--apply", "--json"],
                cwd=main_repo,
                env=_base_env(home),
            )
            self.assertEqual(rc_main, 0, err_main)
            self.assertTrue(json.loads(out_main)["written"])
            self.assertEqual(notes_path.read_text(encoding="utf-8"), "- 未闭环项\n")

            outside_dir = root / "plain-outside"
            outside_dir.mkdir()
            notes_path.write_text(seed_content, encoding="utf-8")
            rc_out, out_out, err_out = _run_loop_inproc(
                ["retro", "notes", "--apply", "--json"],
                cwd=outside_dir,
                env=_base_env(home),
            )
            self.assertEqual(rc_out, 0, err_out)
            self.assertTrue(json.loads(out_out)["written"])

    def test_out_of_order_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            env = _base_env(home)
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            from xxn_lite_loop.store import FakeForge
            store = root / "store.json"
            store.write_text(json.dumps({"repos": {"team/api": {"next_issue_number": 243, "issues": {}}}}), encoding="utf-8")
            forge = FakeForge(store)
            for _ in range(2):
                forge.create_issue("team/api", "demo", "", "alice", labels=["loop"])
            forge.update_issue("team/api#244", labels=["loop", "loop:已结束"])

            def metrics(*flags):
                return _run_loop_inproc(["--store", str(store), "--config", str(cfg), "retro", "metrics",
                                         "--all-ended", "--json", *flags], cwd=root, env=env)

            def advance():
                return _run_loop_inproc(["retro", "notes", "--set-watermark", "team/api#244",
                                         "--pending-issue", "team/api#243"], cwd=root, env=env)

            rc, out, err = metrics("--since-watermark")
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["suggested_watermark"]["team/api"]["pending_issues"], [243])
            self.assertEqual([i["issue"] for i in json.loads(out)["issues"]], ["team/api#244"])
            self.assertFalse((home / "state").exists())
            self.assertEqual(advance()[0], 0)
            forge.update_issue("team/api#243", labels=["loop", "loop:已结束"])
            out = json.loads(metrics("--since-watermark")[1])
            self.assertEqual([i["issue"] for i in out["issues"]], ["team/api#243"])
            self.assertEqual(out["suggested_watermark"]["team/api"], {"high_water_issue": 244, "pending_issues": []})
            self.assertEqual(len(json.loads(metrics("--since-issue", "team/api#243")[1])["issues"]), 1)
            path = home / "state/retro-watermark.json"
            path.unlink()
            try:
                path.symlink_to(cfg)
            except OSError:
                return
            self.assertEqual(metrics("--since-watermark")[0], 1)
            self.assertEqual(advance()[0], 1)
            path.unlink()
            path.with_name(path.name + ".lock").unlink(missing_ok=True)
            path.with_name(path.name + ".lock").symlink_to(cfg)
            self.assertEqual(advance()[0], 1)
            self.assertFalse(path.exists())

    def test_symlink_target_and_symlink_lock_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            (home / "state").mkdir(parents=True)
            env = _base_env(home)

            secret = root / "secret.md"
            secret.write_text("- [x] 不能被软链改写\n", encoding="utf-8")
            notes_path = default_retro_notes_path(home)
            try:
                os.symlink(secret, notes_path)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation not supported in this environment")

            rc_ro, _, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_ro, 1)
            self.assertIn("符号链接", err_ro)
            rc_app, _, err_app = _run_loop_inproc(["retro", "notes", "--apply"], cwd=outside, env=env)
            self.assertEqual(rc_app, 1)
            self.assertIn("符号链接", err_app)
            self.assertEqual(secret.read_text(encoding="utf-8"), "- [x] 不能被软链改写\n")

            notes_path.unlink()
            os.symlink(root / "does-not-exist.md", notes_path)
            rc_dang, _, err_dang = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_dang, 1)
            self.assertIn("符号链接", err_dang)

            notes_path.unlink()
            notes_path.write_text("- [x] 已闭环\n- 保留\n", encoding="utf-8")
            lock_target = root / "lock-victim.txt"
            lock_target.write_text("untouched\n", encoding="utf-8")
            lock_p = retro_notes_lock_path(notes_path)
            os.symlink(lock_target, lock_p)

            rc_lk, _, err_lk = _run_loop_inproc(["retro", "notes", "--apply"], cwd=outside, env=env)
            self.assertEqual(rc_lk, 1)
            self.assertIn("符号链接", err_lk)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), "- [x] 已闭环\n- 保留\n")
            self.assertEqual(lock_target.read_text(encoding="utf-8"), "untouched\n")


class TestTE5RetroNotesAddAndBareIssueMatching(unittest.TestCase):
    def test_add_single_repo_config_and_git_remote_normalization_and_atomic_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            notes_path = default_retro_notes_path(home)
            env = _base_env(home, session_root=partner_dir)

            # 1) Initial non-existent file: --add with bare #189 + bare #190 in body & inline code `#191`
            rc1, out1, err1 = _run_loop_inproc(
                [
                    "retro", "notes",
                    "--add", "排查 #190 并在示例 `#191` 中保留原样",
                    "--issue", "#189",
                    "--json",
                ],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc1, 0, err1)
            d1 = json.loads(out1)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["action"], "add")
            self.assertTrue(d1["written"])
            self.assertEqual(d1["default_repo"], "team/api")
            self.assertEqual(d1["added_note"]["issue_refs"], ["team/api#189", "team/api#190"])
            disk1 = notes_path.read_text(encoding="utf-8")
            self.assertIn("`team/api#189` | 排查 team/api#190 并在示例 `#191` 中保留原样\n", disk1)

            # 2) Append second note with numeric --issue 42 and lock timeout -> rc=3
            with mock.patch("xxn_lite_loop.retro_notes.file_lock", side_effect=TimeoutError("lock busy")):
                rc_to, out_to, err_to = _run_loop_inproc(
                    ["retro", "notes", "--add", "锁超时测试", "--issue", "42", "--json"],
                    cwd=partner_dir,
                    env=env,
                )
            self.assertEqual(rc_to, 3, err_to)
            self.assertEqual(json.loads(out_to)["exit_code"], 3)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), disk1)

            rc2, out2, err2 = _run_loop_inproc(
                ["retro", "notes", "--add", "第二条记录", "--issue", "42", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc2, 0, err2)
            d2 = json.loads(out2)
            self.assertEqual(d2["added_note"]["issue_refs"], ["team/api#42"])
            self.assertEqual(len(notes_path.read_text(encoding="utf-8").splitlines()), 2)

            # 3) No explicit config: infer single repo uniquely from cwd Git remote
            home2 = root / "loop-home-git"
            main_repo, _, _ = _init_git_repo_with_worktree(root / "gitcase", "org/solo")
            env_git = _base_env(home2)
            rc3, out3, err3 = _run_loop_inproc(
                ["retro", "notes", "--add", "关联 #7 摩擦", "--issue", "#7", "--json"],
                cwd=main_repo,
                env=env_git,
            )
            self.assertEqual(rc3, 0, err3)
            d3 = json.loads(out3)
            self.assertEqual(d3["default_repo"], "org/solo")
            self.assertEqual(d3["added_note"]["issue_refs"], ["org/solo#7"])

    def test_add_stage_a_rejections_multirepo_and_invalid_combos_zero_disk_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api", "team/web"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            env = _base_env(home)
            notes_path = default_retro_notes_path(home)

            bad_cases = (
                ["retro", "notes", "--add", "   "],
                ["retro", "notes", "--add", "互斥apply", "--apply"],
                ["retro", "notes", "--add", "互斥resolve", "--resolve-id", "n-1234567890"],
                ["retro", "notes", "--add", "互斥track", "--track-id", "n-1234567890=team/api#1"],
                ["retro", "notes", "--add", "互斥wontfix", "--wontfix-id", "n-1234567890"],
                ["retro", "notes", "--add", "多issue", "--issue", "team/api#1", "--issue", "team/web#2"],
                ["retro", "notes", "--add", "多仓裸单号参数", "--issue", "#189"],
                ["retro", "notes", "--add", "多仓纯数字参数", "--issue", "189"],
                ["retro", "notes", "--add", "多仓正文裸 #189 拒绝"],
            )
            for argv in bad_cases:
                with self.subTest(argv=argv):
                    rc, _, _ = _run_loop_inproc(argv, cwd=outside, env=env)
                    self.assertEqual(rc, 1)
                    self.assertFalse(notes_path.exists())
                    self.assertFalse((home / "state").exists())

            # Multi-repo with fully qualified issue & bare #189 ONLY inside inline code succeeds
            rc_ok, out_ok, err_ok = _run_loop_inproc(
                ["retro", "notes", "--add", "代码段 `#189` 不算裸单号", "--issue", "team/api#189", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_ok, 0, err_ok)
            self.assertEqual(json.loads(out_ok)["added_note"]["issue_refs"], ["team/api#189"])

    def test_read_filter_matches_bare_issue_in_single_repo_and_excludes_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)
            notes_path.write_text(
                (
                    "```markdown\n"
                    "- [2026-12-10] #189 顶层围栏代码块干扰\n"
                    "```\n"
                    "\n"
                    "- [2026-12-10] `team/api#189` | 全限定命中\n"
                    "- [2026-12-10] 单仓正文裸 #189 命中\n"
                    "- [2026-12-10] 行内代码 `#189` 干扰项\n"
                    "- [2026-12-10] 缩进围栏干扰项\n"
                    "  ```text\n"
                    "  #189\n"
                    "  ```\n"
                    "- [2026-12-10] 他仓 other/repo#189 干扰项\n"
                    "- [2026-12-10] 前缀数字 #1890 干扰项\n"
                ),
                encoding="utf-8",
            )

            # Single-repo context via config: hits full ref + standalone bare #189 (2 notes), excludes all 4 noise items
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            env = _base_env(home)
            rc_s, out_s, err_s = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#189", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_s, 0, err_s)
            ds = json.loads(out_s)
            self.assertEqual(ds["open_count"], 2, ds)
            texts = [n["text"] for n in ds["open_notes"]]
            self.assertTrue(any("全限定命中" in t for t in texts))
            self.assertTrue(any("单仓正文裸 #189 命中" in t for t in texts))

            # Single-repo context querying a DIFFERENT repo does NOT match bare #189
            rc_other, out_other, err_other = _run_loop_inproc(
                ["retro", "notes", "--issue", "other/repo#189", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_other, 0, err_other)
            do = json.loads(out_other)
            self.assertEqual(do["open_count"], 1, do)
            self.assertIn("他仓 other/repo#189 干扰项", do["open_notes"][0]["text"])

            # Multi-repo context: bare #189 does NOT match team/api#189
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api", "team/web"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            rc_m, out_m, err_m = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#189", "--json"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_m, 0, err_m)
            dm = json.loads(out_m)
            self.assertEqual(dm["open_count"], 1, dm)
            self.assertIn("全限定命中", dm["open_notes"][0]["text"])

    def test_add_double_layer_i5_permissions_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            notes_path = default_retro_notes_path(home)
            role_dirs: dict[str, Path] = {
                "搭档": home / "roles" / "搭档",
                "调度": home / "roles" / "调度",
                "巡检": home / "roles" / "巡检",
                "阶段": home / "work" / "team+api-1" / "3.1#1" / "team+api",
                "修复": home / "work" / "team+api-1" / "3.修-B1#1" / "team+api",
                "复盘": home / "work" / "team+api-1" / "6#1" / "team+api",
                "裁决": home / "work" / "team+api-1" / "裁决+1#1#1" / "team+api",
                "跟进": home / "work" / "team+api-1" / "跟进#1" / "team+api",
            }
            for d in role_dirs.values():
                d.mkdir(parents=True, exist_ok=True)

            for role_name, rdir in role_dirs.items():
                env = _base_env(home, session_root=rdir)
                rc_g, _, _ = _run_loop_inproc(
                    ["guard", "--", "loop", "retro", "notes", "--add", "权限检查"],
                    cwd=rdir,
                    env=env,
                )
                self.assertEqual(rc_g, 0 if role_name == "搭档" else 2, f"guard mismatch for {role_name}")

                rc_c, _, _ = _run_loop_inproc(
                    ["retro", "notes", "--add", f"{role_name}尝试写入", "--json"],
                    cwd=rdir,
                    env=env,
                )
                self.assertEqual(rc_c, 0 if role_name == "搭档" else 1, f"cli mismatch for {role_name}")

            # Symlink target rejected on --add
            secret = root / "secret.md"
            secret.write_text("do not touch\n", encoding="utf-8")
            if notes_path.exists():
                notes_path.unlink()
            try:
                os.symlink(secret, notes_path)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation not supported in this environment")
            rc_sym, _, err_sym = _run_loop_inproc(
                ["retro", "notes", "--add", "软链拦截"],
                cwd=role_dirs["搭档"],
                env=_base_env(home, session_root=role_dirs["搭档"]),
            )
            self.assertEqual(rc_sym, 1)
            self.assertIn("符号链接", err_sym)
            self.assertEqual(secret.read_text(encoding="utf-8"), "do not touch\n")

    def test_r1_review_regressions_multiline_closure_marker_fence_and_write_oserror_rc3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            (home / ".loop-config.json").write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            notes_path = default_retro_notes_path(home)
            env = _base_env(home, session_root=partner_dir)

            # B1: multi-paragraph --add keeps exact ID, issue association, and clean resolve with zero residue
            rc_b1, out_b1, err_b1 = _run_loop_inproc(
                ["retro", "notes", "--add", "标题\n\n继续跟进 #189", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_b1, 0, err_b1)
            d_b1 = json.loads(out_b1)
            added_id = d_b1["added_note"]["id"]
            self.assertEqual(d_b1["added_note"]["issue_refs"], ["team/api#189"])

            rc_q1, out_q1, err_q1 = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#189", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_q1, 0, err_q1)
            dq1 = json.loads(out_q1)
            self.assertEqual(dq1["open_count"], 1, dq1)
            self.assertEqual(dq1["open_notes"][0]["id"], added_id)

            rc_res, _, err_res = _run_loop_inproc(
                ["retro", "notes", "--resolve-id", added_id, "--apply", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_res, 0, err_res)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), "")

            # B2: unescaped closure marker rejected in Stage A; backtick-quoted literal succeeds and stays open
            for bad_marker in ("标签 [已处理] 显示错误", "忽略项 [不处理]", "已转出 [已转单: team/api#99]"):
                rc_b2, _, _ = _run_loop_inproc(
                    ["retro", "notes", "--add", bad_marker, "--json"],
                    cwd=partner_dir,
                    env=env,
                )
                self.assertEqual(rc_b2, 1, f"expected Stage A reject for {bad_marker!r}")
            self.assertEqual(notes_path.read_text(encoding="utf-8"), "")

            rc_b2_ok, out_b2_ok, err_b2_ok = _run_loop_inproc(
                ["retro", "notes", "--add", "标签 `[已处理]` 显示错误", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_b2_ok, 0, err_b2_ok)
            self.assertTrue(json.loads(out_b2_ok)["written"])
            rc_b2_prev, out_b2_prev, _ = _run_loop_inproc(
                ["retro", "notes", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_b2_prev, 0)
            self.assertEqual(json.loads(out_b2_prev)["open_count"], 1)
            self.assertEqual(json.loads(out_b2_prev)["removed_count"], 0)

            # B3: first-line fenced block keeps `#189` inside indented fence -> 0 hits on team/api#189; unclosed rejected
            notes_path.write_text("", encoding="utf-8")
            rc_unclosed, _, _ = _run_loop_inproc(
                ["retro", "notes", "--add", "~~~text\n#189", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_unclosed, 1)

            rc_b3, out_b3, err_b3 = _run_loop_inproc(
                ["retro", "notes", "--add", "~~~text\n#189\n~~~", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_b3, 0, err_b3)
            rc_q3, out_q3, err_q3 = _run_loop_inproc(
                ["retro", "notes", "--issue", "team/api#189", "--json"],
                cwd=partner_dir,
                env=env,
            )
            self.assertEqual(rc_q3, 0, err_q3)
            self.assertEqual(json.loads(out_q3)["open_count"], 0, out_q3)

            # B4: Stage B OSError (ENOSPC) during atomic_write_text maps to CommitStageError rc=3 with recovery JSON
            with mock.patch(
                "xxn_lite_loop.retro_notes.atomic_write_text",
                side_effect=OSError(28, "No space left on device"),
            ):
                rc_b4_add, out_b4_add, _ = _run_loop_inproc(
                    ["retro", "notes", "--add", "磁盘满测试", "--json"],
                    cwd=partner_dir,
                    env=env,
                )
            self.assertEqual(rc_b4_add, 3)
            p_b4_add = json.loads(out_b4_add)
            self.assertEqual(p_b4_add["exit_code"], 3)
            self.assertEqual(p_b4_add["stage"], "B")
            self.assertIn("recovery", p_b4_add)

            notes_path.write_text("- [x] 待清理\n- 保留\n", encoding="utf-8")
            with mock.patch(
                "xxn_lite_loop.retro_notes.atomic_write_text",
                side_effect=OSError(28, "No space left on device"),
            ):
                rc_b4_app, out_b4_app, _ = _run_loop_inproc(
                    ["retro", "notes", "--apply", "--json"],
                    cwd=partner_dir,
                    env=env,
                )
            self.assertEqual(rc_b4_app, 3)
            p_b4_app = json.loads(out_b4_app)
            self.assertEqual(p_b4_app["exit_code"], 3)
            self.assertEqual(p_b4_app["stage"], "B")


if __name__ == "__main__":
    unittest.main()
