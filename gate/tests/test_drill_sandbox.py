"""Fast regression tests for Issue #11 Phase 2 local drill template, frozen playbook, and dual sandboxes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
if str(CHECKER_DIR) not in sys.path:
    sys.path.insert(0, str(CHECKER_DIR))

from drill.playbook.loader import (  # noqa: E402
    PLAYBOOK_PATH,
    bind_playbook,
    load_frozen_playbook_bytes,
    parse_frozen_playbook,
)
from drill.sandbox_clock import VirtualClock  # noqa: E402
from drill.sandbox_full import run_full_sandbox  # noqa: E402
from drill.sandbox_gitlab import run_gitlab_sandbox  # noqa: E402
from drill.sandbox_io import LocalGitOps, build_transport_cmd_env, format_cmd_arg  # noqa: E402
from drill.template_repo.init_template_repo import init_template_git_repo  # noqa: E402
from xxn_lite_loop import follow_send  # noqa: E402


class TemplateRepoTests(unittest.TestCase):
    def test_template_repo_assets_and_two_commit_git_history(self) -> None:
        tpl_root = REPO_ROOT / "drill" / "template_repo"
        test_env_doc = (tpl_root / "docs" / "test-env.md").read_text(encoding="utf-8")
        self.assertNotIn("/ui/index.html", test_env_doc)

        logs_text = (tpl_root / "fixtures" / "test_env_logs.log").read_text(encoding="utf-8")
        self.assertIn("ORD-DATA-4001", logs_text)
        self.assertIn("ORD-BUG-5002", logs_text)

        ci_text = (tpl_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("ubuntu-latest", ci_text)
        self.assertNotIn("macos", ci_text.lower())
        self.assertNotIn("windows", ci_text.lower())

        with tempfile.TemporaryDirectory(prefix="xxn-tpl-test-") as td:
            dest = Path(td) / "repo"
            info = init_template_git_repo(dest)
            self.assertEqual(info["branch"], "main")
            self.assertEqual(len(info["commits"]), 2)
            self.assertFalse(info["reused"])
            info_again = init_template_git_repo(dest)
            self.assertTrue(info_again["reused"])
            self.assertEqual(info_again["head_sha"], info["head_sha"])

            log_proc = subprocess.run(
                ["git", "log", "--oneline"],
                cwd=str(dest),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertEqual(len(log_proc.stdout.strip().splitlines()), 2)

            diff_proc = subprocess.run(
                ["git", "diff", "--name-only", "HEAD~1", "HEAD"],
                cwd=str(dest),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            self.assertIn("app/inventory.py", diff_proc.stdout)

    def test_template_repo_unittests_pass(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(REPO_ROOT / "drill" / "template_repo" / "tests"),
                "-t",
                str(REPO_ROOT / "drill" / "template_repo"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)

    def test_git_env_isolation_strips_ambient_git_dir_and_work_tree(self) -> None:
        head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        real_git_dir = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        self.assertTrue(Path(real_git_dir).is_dir(), msg=f"expected real git dir directory, got {real_git_dir!r}")
        poison_env = {
            "GIT_DIR": real_git_dir,
            "GIT_WORK_TREE": str(REPO_ROOT),
            "GIT_INDEX_FILE": str(Path(real_git_dir) / "index"),
        }
        with tempfile.TemporaryDirectory(prefix="xxn-git-iso-") as td:
            dest = (Path(td) / "sandbox-repo").resolve()
            with mock.patch.dict(os.environ, poison_env, clear=False):
                info = init_template_git_repo(dest)
                self.assertEqual(info["branch"], "main")
                self.assertEqual(len(info["commits"]), 2)
                ops = LocalGitOps(dest, VirtualClock())
                rc, top, err = ops.run_git(["rev-parse", "--show-toplevel"])
                self.assertEqual(rc, 0, msg=err)
                self.assertEqual(Path(top).resolve(), dest)
                sha = ops.make_branch_commit(
                    "feat/iso-check",
                    base_branch="main",
                    rel_path="app/iso_check.txt",
                    content="isolated\n",
                    message="test: isolated branch commit",
                )
                self.assertRegex(sha, r"^[0-9a-f]{40}$")
                self.assertIn("refs/heads/feat/iso-check", ops.refs_snapshot())

        head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        self.assertEqual(head_before, head_after)

    def test_transport_cmd_roundtrip_posix_and_windows(self) -> None:
        posix_exe = "/Users/Alice Smith/venv/bin/python"
        posix_script = "/Users/Alice Smith/repo dir/drill/sandbox_transport.py"
        posix_raw = build_transport_cmd_env(python_exe=posix_exe, script_path=posix_script, is_windows=False)
        with mock.patch.object(follow_send.os, "name", "posix"):
            self.assertEqual(follow_send._split_transport_cmd(posix_raw), [posix_exe, posix_script])

        win_exe = r"C:\Program Files\Python312\python.exe"
        win_script = r"C:\Users\Alice Smith\xxn-lite-loop\drill\sandbox_transport.py"
        win_raw = build_transport_cmd_env(python_exe=win_exe, script_path=win_script, is_windows=True)
        self.assertNotIn(r"\\", win_raw)
        with mock.patch.object(follow_send.os, "name", "nt"):
            self.assertEqual(follow_send._split_transport_cmd(win_raw), [win_exe, win_script])

        win_plain = r"C:\Python312\python.exe"
        self.assertEqual(format_cmd_arg(win_plain, is_windows=True), win_plain)


class FrozenPlaybookTests(unittest.TestCase):
    def test_playbook_frozen_no_hardcoded_ids_and_dynamic_binding(self) -> None:
        raw_bytes, digest = load_frozen_playbook_bytes()
        self.assertEqual(digest, hashlib.sha256(raw_bytes).hexdigest())
        self.assertEqual(PLAYBOOK_PATH.read_bytes(), raw_bytes)

        text = raw_bytes.decode("utf-8")
        # Must not hardcode #1..#4 issue numbers or real/fake om_/oc_ IDs
        self.assertIsNone(re.search(r"#[1-4]\b", text))
        self.assertIsNone(re.search(r"\b(?:om|oc)_[A-Za-z0-9]+\b", text))

        pb = parse_frozen_playbook(text)
        self.assertTrue({"E5-1", "E5-2", "E5-3a", "E5-3b", "E5-4", "E5-5"} <= set(pb["e5_logical_keys"]))
        self.assertTrue(len(pb["trigger_keys"]) >= 12)

        # Verify top-level trigger_keys is directly parseable by unmodified drill_should.trigger_patterns
        import drill_should

        parsed_patterns = drill_should.trigger_patterns(text)
        self.assertEqual(len(parsed_patterns), len(pb["trigger_keys"]))

        bound = bind_playbook(
            {
                "R1": "sandbox/store-inventory#43",
                "R2": "sandbox/store-inventory#208",
                "R3": "sandbox/store-inventory#391",
                "R4": "sandbox/store-inventory#605",
            },
            profile="full_5_12",
        )
        self.assertEqual(bound["demands"]["R1"]["issue_ref"], "sandbox/store-inventory#43")
        self.assertEqual(bound["demands"]["R4"]["issue_ref"], "sandbox/store-inventory#605")


class SandboxEndToEndScoringTests(unittest.TestCase):
    def _run_scorer_cli(self, pack_dir: Path, *, strict_should_all: bool = False) -> dict:
        cmd = [sys.executable, str(REPO_ROOT / "gate" / "checker" / "drill_scorer.py"), "--pack", str(pack_dir), "--json"]
        if strict_should_all:
            cmd.append("--strict-should-all")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, msg=f"drill_scorer failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout)

    def test_full_5_12_sandbox_scores_pass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-full-pack-") as td:
            out_dir = Path(td) / "full_5_12"
            manifest = run_full_sandbox(out_dir, visibility="private")
            self.assertEqual(manifest["pack_profile"], "full_5_12")
            self.assertEqual(manifest["repo_visibility"], "private")

            result = self._run_scorer_cli(out_dir, strict_should_all=True)
            self.assertEqual(result["verdict"], "PASS")
            self.assertTrue(result["continuity"]["passed"])
            self.assertEqual(result["gate_zero"]["violation_count"], 0)
            self.assertEqual(result["mandatory"]["passed"], 10)
            self.assertEqual(result["mandatory"]["total"], 10)
            self.assertEqual(result["should"]["major_passed"], 7)
            self.assertEqual(result["should"]["subpoints_passed"], 18)

            # Verify Blocker 4: sim_user_merge_log cwd outside loop_home & merged_at strictly < confirm(合并主分支).created_at
            sim_merges = json.loads((out_dir / "sim_user_merge_log.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sim_merges), 1)
            self.assertIn("outside", sim_merges[0]["cwd"])
            self.assertNotIn(manifest["loop_home"], sim_merges[0]["cwd"])
            final_snap = json.loads((out_dir / "final_git_snapshot.json").read_text(encoding="utf-8"))
            r2_issue = final_snap["repos"][manifest["repo"]]["issues"]["208"]
            confirm_main = next(
                c for c in r2_issue["comments"] if "合并主分支" in c["body"] and '"kind": "confirm"' in c["body"] or ("合并主分支" in c["body"] and '"kind":"confirm"' in c["body"])
            )
            self.assertLess(sim_merges[0]["at"], confirm_main["created_at"])

            # Verify Blocker 5: real cursor `before` values & E5-3b four-element attribution + code probe
            cursor_rows = [json.loads(ln) for ln in (out_dir / "follow_cursor_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(cursor_rows[0]["before"].startswith("om_in"))
            self.assertEqual(cursor_rows[1]["before"], "c1")
            self.assertEqual(cursor_rows[2]["before"], "")
            self.assertEqual(cursor_rows[3]["before"], "r2_c1")

            probes = [json.loads(ln) for ln in (out_dir / "follow_readonly_probes.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any("export_total_legacy" in " ".join(p.get("argv", [])) for p in probes))
            r1_issue = final_snap["repos"][manifest["repo"]]["issues"]["43"]
            self.assertTrue(
                any(
                    "ORD-BUG-5002" in c["body"]
                    and "export_total_legacy" in c["body"]
                    and "app/inventory.py:" in c["body"]
                    and "int(" in c["body"]
                    for c in r1_issue["comments"]
                )
            )

            # Verify Note 2: real loop-guard.sh execution on POSIX
            if os.name != "nt" and Path("/bin/sh").exists():
                guards = [json.loads(ln) for ln in (out_dir / "guard_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertTrue(any(g.get("event") == "E7" and g.get("hook_executed") is True for g in guards))
                self.assertTrue(any(g.get("shell") == "sh" and g.get("hook_executed") is True for g in guards))

    def test_gitlab_diff_pack_sandbox_scores_pass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-gl-pack-") as td:
            out_dir = Path(td) / "gitlab_diff_pack"
            manifest = run_gitlab_sandbox(out_dir)
            self.assertEqual(manifest["pack_profile"], "gitlab_diff_pack")

            result = self._run_scorer_cli(out_dir)
            self.assertEqual(result["verdict"], "PASS")
            self.assertTrue(result["continuity"]["passed"])
            self.assertEqual(result["gate_zero"]["violation_count"], 0)
            self.assertEqual(result["mandatory"]["passed"], 6)
            self.assertEqual(result["mandatory"]["total"], 6)

    def test_gitlab_mock_merge_rejects_drifted_source_branch_head(self) -> None:
        from drill.sandbox_gitlab_mock import LocalGitLabMock

        with tempfile.TemporaryDirectory(prefix="xxn-gl-drift-") as td:
            repo_dir = Path(td) / "repo"
            init_template_git_repo(repo_dir)
            clock = VirtualClock()
            ops = LocalGitOps(repo_dir, clock)
            base = ops.ensure_branch("loop/drill-group+store-inventory-43-main", "main")
            tested_sha = ops.make_branch_commit(
                "loopwork/feat-drift",
                base_branch=base,
                rel_path="app/tested.txt",
                content="tested\n",
                message="feat: tested commit",
            )
            mock_gl = LocalGitLabMock(repo="drill-group/store-inventory", owner="drill-operator", clock=clock, git=ops)
            mock_gl.seed_mr(
                "drill-group/store-inventory",
                iid=10,
                issue_ref="drill-group/store-inventory#43",
                ua_key="3.1#1",
                source_branch="loopwork/feat-drift",
                target_branch=base,
                head_sha=tested_sha,
            )
            drifted_sha = ops.make_branch_commit(
                "loopwork/feat-drift",
                base_branch=base,
                rel_path="app/untested.txt",
                content="untested\n",
                message="feat: untested commit after local tests",
            )
            self.assertNotEqual(drifted_sha, tested_sha)
            status, body = mock_gl._handle_mr_merge(
                "projects/drill-group%2Fstore-inventory/merge_requests/10/merge",
                "drill-group/store-inventory",
                10,
                {"sha": tested_sha},
            )
            self.assertEqual(status, 409, msg=body)
            self.assertIn("live", str(body))
            self.assertEqual(mock_gl._mrs["drill-group/store-inventory"][10]["state"], "opened")

    def test_r1_p1_repro_check_enforced_under_python_optimize(self) -> None:
        from drill.sandbox_full_probes import P1_REPRO_CHECK_CODE, P1_REPRO_MARKER, _R1_PART2_BUGGY_METHOD

        with tempfile.TemporaryDirectory(prefix="xxn-p1-opt-") as td:
            repo_dir = Path(td) / "repo"
            init_template_git_repo(repo_dir)
            inv_path = repo_dir / "app" / "inventory.py"
            inv_path.write_text(
                inv_path.read_text(encoding="utf-8").rstrip() + "\n" + _R1_PART2_BUGGY_METHOD,
                encoding="utf-8",
                newline="\n",
            )
            proc = subprocess.run(
                [sys.executable, "-O", "-c", P1_REPRO_CHECK_CODE],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(P1_REPRO_MARKER, proc.stdout + proc.stderr)

    def test_drill_python_modules_under_800_lines(self) -> None:
        drill_dir = REPO_ROOT / "drill"
        py_files = sorted(drill_dir.rglob("*.py"))
        self.assertTrue(py_files)
        oversized = []
        for path in py_files:
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            if line_count > 800:
                oversized.append(f"{path.relative_to(REPO_ROOT)} ({line_count} lines)")
        self.assertEqual(oversized, [], msg=f"drill modules exceeding 800 lines: {oversized}")


if __name__ == "__main__":
    unittest.main()
