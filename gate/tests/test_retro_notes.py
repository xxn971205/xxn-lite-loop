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
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import guard, loop  # noqa: E402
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
    def test_missing_state_dir_missing_file_and_empty_file_are_idempotent_without_mkdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            outside.mkdir()
            env = _base_env(home)
            default_file = home / "state" / "retro-notes.md"

            # 1) Read-only preview on missing state/ dir -> exists=False, no dir created
            rc_ro, out_ro, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_ro, 0, err_ro)
            d_ro = json.loads(out_ro)
            self.assertFalse(d_ro["exists"])
            self.assertFalse(d_ro["changed"])
            self.assertFalse(d_ro["written"])
            self.assertEqual(d_ro["open_count"], 0)
            self.assertFalse(home.exists())
            self.assertFalse(default_file.parent.exists())

            # 2) No-op --apply on missing state/ dir -> exists=False, written=False, zero dir/lock created
            rc_app, out_app, err_app = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_app, 0, err_app)
            d_app = json.loads(out_app)
            self.assertFalse(d_app["exists"])
            self.assertFalse(d_app["changed"])
            self.assertFalse(d_app["written"])
            self.assertFalse(home.exists())
            self.assertFalse(retro_notes_lock_path(default_file).exists())

            # 3) Missing file with explicit unmatched --resolve-id -> Stage A rc=1, zero dir created
            rc_miss, _, err_miss = _run_loop_inproc(
                ["retro", "notes", "--resolve-id", "n-deadbeef00", "--apply"],
                cwd=outside,
                env=env,
            )
            self.assertEqual(rc_miss, 1)
            self.assertIn("未找到", err_miss)
            self.assertFalse(home.exists())

            # 4) Empty file -> exists=True, changed=False, written=False, zero lock created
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
            notes_path.write_bytes(raw_bom_crlf)

            # 1) Read-only preview: zero disk modification, bare [已转单] preserved with warning
            rc_p, out_p, err_p = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_p, 0, err_p)
            prev = json.loads(out_p)
            self.assertTrue(prev["exists"])
            self.assertTrue(prev["changed"])
            self.assertFalse(prev["written"])
            self.assertEqual(notes_path.read_bytes(), raw_bom_crlf)
            self.assertEqual(prev["removed_count"], 4)
            self.assertEqual(prev["deduplicated_count"], 1)
            self.assertEqual(prev["total_open_count"], 5)
            self.assertEqual(len(prev["warnings"]), 1)
            self.assertIn("[已转单]", prev["warnings"][0])
            # Code block fake note must NOT be parsed as a note
            self.assertFalse(any("team/api#999" in n["issue_refs"] for n in prev["open_notes"]))

            # 2) Read-only `--issue` filter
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

            # Locate CLI target note_ids from preview
            by_text = {n["text"]: n["id"] for n in prev["open_notes"]}
            id_resolve = next(nid for txt, nid in by_text.items() if "CLI resolve" in txt)
            id_track = next(nid for txt, nid in by_text.items() if "CLI track" in txt)
            id_wontfix = next(nid for txt, nid in by_text.items() if "CLI wontfix" in txt)
            id_dedup = next(nid for txt, nid in by_text.items() if "快照失效提示模糊" in txt)

            # 3) Stage A errors MUST fail rc=1 and leave file bytes untouched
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
                    self.assertEqual(notes_path.read_bytes(), raw_bom_crlf)

            # 4) Apply inline + CLI dispositions + dedup reorganization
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

            after_bytes = notes_path.read_bytes()
            self.assertFalse(after_bytes.startswith(b"\xef\xbb\xbf"), "BOM must be stripped on write")
            self.assertNotIn(b"\r", after_bytes, "CRLF must be normalized to LF on write")
            after_text = after_bytes.decode("utf-8")

            # Free Markdown blocks & bare [已转单] preserved; closed entries & indented continuations removed
            self.assertIn("# 复盘随手笔记", after_text)
            self.assertIn("保留说明段落，用于确认自由块不被误改。", after_text)
            self.assertIn("代码块里的列表不能误判为笔记", after_text)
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

            # Deduplicated note merges both issue_refs and preserves stable note_id
            open_after = {n["id"]: n for n in res_a["open_notes"]}
            self.assertIn(id_dedup, open_after)
            self.assertEqual(open_after[id_dedup]["issue_refs"], ["team/api#1", "team/api#2"])
            self.assertEqual(open_after[id_dedup]["merged_count"], 2)

            # 5) Second `--apply` run without new dispositions is strictly idempotent (changed=False, written=False)
            lock_p = retro_notes_lock_path(notes_path)
            if lock_p.exists():
                lock_p.unlink()
            rc_a2, out_a2, err_a2 = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_a2, 0, err_a2)
            res_a2 = json.loads(out_a2)
            self.assertFalse(res_a2["changed"])
            self.assertFalse(res_a2["written"])
            self.assertEqual(notes_path.read_bytes(), after_bytes)
            self.assertFalse(lock_p.exists(), "No-op --apply must not acquire or recreate lock file")
            # Stable note_id unchanged across reload
            self.assertIn(id_dedup, {n["id"] for n in res_a2["open_notes"]})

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


class TestTE6RetroNotesI5PermissionsAndSymlinks(unittest.TestCase):
    def test_double_layer_i5_permissions_across_roles_worktrees_and_main_checkout(self) -> None:
        self.assertEqual(resolve_main_checkout_command_role("retro", variant="notes"), "搭档")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            notes_path = default_retro_notes_path(home)
            notes_path.parent.mkdir(parents=True)
            seed_content = "- [x] 已闭环项\n- 未闭环项\n"

            # Create all 8 managed role directories
            role_dirs: dict[str, Path] = {
                "搭档": home / "roles" / "搭档",
                "调度": home / "roles" / "调度",
                "巡检": home / "roles" / "巡检",
                "阶段": home / "work" / "team+api-1" / "3.1#1" / "team+api",
                "修复": home / "work" / "team+api-1" / "3.修-B1#1" / "team+api",
                "复盘": home / "work" / "team+api-1" / "6#1" / "team+api",
                "裁决": home / "work" / "team+api-1" / "裁决-1#1" / "team+api",
                "跟进": home / "work" / "team+api-1" / "跟进-1#1" / "team+api",
            }
            for d in role_dirs.values():
                d.mkdir(parents=True, exist_ok=True)

            # 1) All 8 managed roles: read-only preview allowed; --apply ONLY allowed for 搭档 (Guard rc=2 + Cmd rc=1)
            for role_name, rdir in role_dirs.items():
                notes_path.write_text(seed_content, encoding="utf-8")
                env = _base_env(home, session_root=rdir)

                # Guard layer
                rc_g_ro, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--json"], cwd=rdir, env=env)
                self.assertEqual(rc_g_ro, 0, f"Guard should allow read-only retro notes for {role_name}")

                rc_g_app, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--apply"], cwd=rdir, env=env)
                self.assertEqual(
                    rc_g_app,
                    0 if role_name == "搭档" else 2,
                    f"Unexpected guard exit code for {role_name} on retro notes --apply",
                )

                # Command layer: read-only preview always rc=0
                rc_ro, _, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=rdir, env=env)
                self.assertEqual(rc_ro, 0, f"Read-only retro notes failed for {role_name}: {err_ro}")
                self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

                # Command layer: --apply allowed ONLY for 搭档
                rc_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=rdir, env=env)
                if role_name == "搭档":
                    self.assertEqual(rc_app, 0)
                    self.assertEqual(notes_path.read_text(encoding="utf-8"), "- 未闭环项\n")
                else:
                    self.assertEqual(rc_app, 1, f"Command layer must reject retro notes --apply for {role_name}")
                    self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            # 2) Linked worktrees (unclaimed, claimed, corrupt marker) + registered main checkout + outside terminal
            main_repo, wt_dir, wt_gitdir = _init_git_repo_with_worktree(root, "team/api")
            cfg_path = home / ".loop-config.json"
            cfg_path.write_text(
                json.dumps({"owner": "alice", "repos": ["team/api"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            marker_path = wt_gitdir / "xxn-loop.json"

            # 2a) unclaimed_linked_worktree: command layer rc=1 (read-only still rc=0)
            notes_path.write_text(seed_content, encoding="utf-8")
            env_wt = _base_env(home)
            rc_u_ro, _, _ = _run_loop_inproc(["retro", "notes", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_u_ro, 0)
            rc_u_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_u_app, 1)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            # 2b) claimed_worktree: Guard rc=2 AND command layer rc=1 (read-only still rc=0)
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
            rc_c_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_c_app, 1)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            # 2c) corrupt_claim_marker: Guard rc=2 AND command layer rc=1
            marker_path.write_text("{corrupt-json", encoding="utf-8")
            rc_bg_app, _, _ = _run_loop_inproc(["guard", "--", "loop", "retro", "notes", "--apply"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_bg_app, 2)
            rc_b_app, _, _ = _run_loop_inproc(["retro", "notes", "--apply", "--json"], cwd=wt_dir, env=env_wt)
            self.assertEqual(rc_b_app, 1)
            self.assertEqual(notes_path.read_text(encoding="utf-8"), seed_content)

            # 2d) registered_main_checkout: allowed (rc=0)
            notes_path.write_text(seed_content, encoding="utf-8")
            rc_main, out_main, err_main = _run_loop_inproc(
                ["retro", "notes", "--apply", "--json"],
                cwd=main_repo,
                env=_base_env(home),
            )
            self.assertEqual(rc_main, 0, err_main)
            self.assertTrue(json.loads(out_main)["written"])
            self.assertEqual(notes_path.read_text(encoding="utf-8"), "- 未闭环项\n")

            # 2e) unclaimed_outside: allowed (rc=0)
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

            # 1) Target file symlink rejected in both preview and --apply
            rc_ro, _, err_ro = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_ro, 1)
            self.assertIn("符号链接", err_ro)
            rc_app, _, err_app = _run_loop_inproc(["retro", "notes", "--apply"], cwd=outside, env=env)
            self.assertEqual(rc_app, 1)
            self.assertIn("符号链接", err_app)
            self.assertEqual(secret.read_text(encoding="utf-8"), "- [x] 不能被软链改写\n")

            # 2) Dangling target symlink also rejected
            notes_path.unlink()
            os.symlink(root / "does-not-exist.md", notes_path)
            rc_dang, _, err_dang = _run_loop_inproc(["retro", "notes", "--json"], cwd=outside, env=env)
            self.assertEqual(rc_dang, 1)
            self.assertIn("符号链接", err_dang)

            # 3) Lock file symlink rejected before writing real target file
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


if __name__ == "__main__":
    unittest.main()
