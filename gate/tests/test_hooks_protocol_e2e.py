"""5.10 Host-neutral guard hook protocol, C1, C6 internal deadline, and C8 scope priority E2E tests."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from hooks_e2e_helpers import (  # noqa: E402
    POSIX_HOOK,
    PS_HOOK,
    REPO_ROOT,
    available_posix_shells,
    available_powershell_shells,
    base_env,
    decode_utf8,
    resolve_loop_exe,
    run_posix_hook,
    run_ps_hook,
    setup_workspace_dirs,
)
from xxn_lite_loop import guard_git  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.guard_hook import (  # noqa: E402
    DECISION_JSON_FALLBACK_REASON,
    GuardTimeoutError,
    InternalDeadlineGuard,
    get_remaining_deadline_seconds,
    parse_hook_stdin_payload,
    resolve_guard_scope,
)
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False)
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


class TestC1PayloadClassificationAndC8Scope(unittest.TestCase):
    """C1 structural 3-way payload classification (zero tool-name branching) & C8 workspace/Cwd scope."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.stage2 = self.dirs["loop_home"] / "work" / "team+api-1" / "3.2#1" / "team+api"
        self.stage2.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _invoke(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env_extra: dict[str, str | None] | None = None,
        stdin_text: str | None = None,
    ) -> tuple[int, str, str]:
        env = base_env(self.dirs["loop_home"], extra=env_extra)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
                if stdin_text is not None:
                    with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
                        rc = loop_mod.main(argv)
                else:
                    rc = loop_mod.main(argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_c1_three_way_classification_without_tool_name_branching(self) -> None:
        valid_shells = frozenset({"auto", "posix", "powershell", "cmd"})

        # Category 1: recognized tool calls with NO command alias fields -> non_command_tool allow
        for obj in (
            {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": "/tmp/a.txt"}}},
            {"hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t2", "name": "run_command", "args": {"Path": "/tmp/b.txt"}}},
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.dirs["stage"]),
             "tool_input": {"file_path": "/tmp/a.txt"}},
        ):
            raw = json.dumps(obj)
            self.assertEqual(parse_hook_stdin_payload(raw, valid_shells=valid_shells).kind, "non_command_tool")
            rc_dj, out_dj, err_dj = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=raw)
            self.assertEqual((rc_dj, out_dj, err_dj), (0, '{"decision":"allow"}\n', ""))
            rc_ec, out_ec, err_ec = self._invoke(["guard", "--protocol", "exit-code", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=raw)
            self.assertEqual((rc_ec, out_ec, err_ec), (0, "", ""))

        # Category 2 & 3: conflicting aliases / invalid type / malformed JSON -> fail-closed
        for raw in (
            json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"CommandLine": 123}}}),
            json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"CommandLine": "git status", "command": "gh pr merge 1"}}}),
            "{broken json",
            "{}",
        ):
            rc_ec, out_ec, _ = self._invoke(["guard", "--protocol", "exit-code", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw)
            self.assertEqual((rc_ec, out_ec), (2, ""))
            rc_dj, out_dj, _ = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw)
            self.assertEqual(rc_dj, 0)
            self.assertEqual(json.loads(out_dj)["decision"], "deny")

    def test_shell_tool_payload_envelopes_and_c8_scope_priority(self) -> None:
        # 1. C8: valid top_cwd & args.Cwd strictly outside Loop MUST NOT be blocked even if workspacePaths has Loop dir
        c8_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["outside"]),
            "workspacePaths": [str(self.dirs["stage"]), str(self.dirs["outside"])],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])}},
        })
        rc_c8, out_c8, err_c8 = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=c8_payload)
        self.assertEqual((rc_c8, out_c8, err_c8), (0, '{"decision":"allow"}\n', ""))

        # 2. C8 fallback: when BOTH top_cwd and args.Cwd are absent, workspacePaths marks controlled with role=None
        wp_only = json.dumps({
            "hookEventName": "PreToolUse",
            "workspacePaths": [str(self.dirs["partner"])],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "loop doctor --write-host-yaml"}},
        })
        rc_wp, out_wp, err_wp = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=wp_only)
        self.assertEqual(rc_wp, 0)
        self.assertEqual(json.loads(out_wp)["decision"], "deny")
        self.assertIn("未识别角色", err_wp)

        # 3. top_cwd in stage + args.Cwd jumps outside -> keep stage role & BLOCK
        esc_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])}},
        })
        rc_esc, out_esc, _ = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=esc_payload)
        self.assertEqual(rc_esc, 0)
        self.assertEqual(json.loads(out_esc)["decision"], "deny")

        # 4. Explicit session_root in stage + args.Cwd in stage2 -> fail-closed
        sr_conflict = json.dumps({
            "hookEventName": "PreToolUse",
            "session_root": str(self.dirs["stage"]),
            "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status", "Cwd": str(self.stage2)}},
        })
        rc_src, out_src, err_src = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=sr_conflict)
        self.assertEqual(rc_src, 0)
        self.assertEqual(json.loads(out_src)["decision"], "deny")
        self.assertIn("冲突", err_src)

        # 5. Relative args.Cwd resolved against top_cwd; bare relative / drive-relative rejected
        rel_sub = self.dirs["stage"] / "subdir"
        rel_sub.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.dirs["loop_home"])}, clear=False):
            self.assertEqual(resolve_guard_scope(top_cwd=str(self.dirs["stage"]), args_cwd="subdir").role, "阶段")
            with self.assertRaises(ValueError):
                resolve_guard_scope(top_cwd=None, args_cwd="subdir")
            with self.assertRaises(ValueError):
                resolve_guard_scope(top_cwd=str(self.dirs["stage"]), args_cwd="C:relative")

    def test_loop_cli_guard_argparse_errors_never_return_rc1(self) -> None:
        rc_ec, out_ec, err_ec = self._invoke(["guard", "--protocol", "exit-code", "--shell", "fish"], cwd=self.dirs["outside"])
        self.assertEqual((rc_ec, out_ec), (2, ""))
        self.assertIn("ERROR:", err_ec)

        rc_dj, out_dj, err_dj = self._invoke(["guard", "--protocol", "decision-json", "--shell", "fish"], cwd=self.dirs["outside"])
        self.assertEqual(rc_dj, 0)
        self.assertEqual(json.loads(out_dj)["decision"], "deny")
        self.assertIn("ERROR:", err_dj)


class TestWrapperProtocolsAndInternalDeadline(unittest.TestCase):
    """End-to-end verification of POSIX & PowerShell thin wrappers across 3 protocols and C6 deadline."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.loop_exe = resolve_loop_exe()
        self.posix_shells = available_posix_shells()
        self.ps_shells = available_powershell_shells()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_wrapper_matrix(self, run_fn, hook_path: Path, shell_label: str) -> None:
        live_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe)
        miss_env = base_env(self.dirs["loop_home"], loop_bin="/nonexistent/loop-missing", clear_path=True)

        # 1. Explicit exit-code: allow -> empty + rc=0; deny -> stderr + rc=2
        allow_in = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.dirs["outside"]), "tool_input": {"command": "gh pr merge 1"}}).encode()
        r_ec_ok = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=allow_in)
        self.assertEqual((r_ec_ok.returncode, r_ec_ok.stdout, r_ec_ok.stderr), (0, b"", b""), shell_label)

        deny_in = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.dirs["stage"]), "tool_input": {"command": "gh pr merge 1"}}).encode()
        r_ec_blk = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=deny_in)
        self.assertEqual((r_ec_blk.returncode, r_ec_blk.stdout), (2, b""))
        self.assertIn("GUARD BLOCKED:", decode_utf8(r_ec_blk.stderr))

        # 2. Explicit decision-json: allow & deny & C8 outside-cwd with Loop in workspacePaths
        dj_c8_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["outside"]),
            "workspacePaths": [str(self.dirs["stage"]), str(self.dirs["outside"])],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])}},
        }).encode()
        r_dj_ok = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=dj_c8_in)
        self.assertEqual(r_dj_ok.returncode, 0, decode_utf8(r_dj_ok.stderr))
        self.assertEqual(decode_utf8(r_dj_ok.stdout).strip(), '{"decision":"allow"}')
        self.assertEqual(r_dj_ok.stderr, b"")

        dj_deny_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}},
        }).encode()
        r_dj_blk = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=dj_deny_in)
        self.assertEqual(r_dj_blk.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_dj_blk.stdout))["decision"], "deny")

        # 3. Missing `loop`: outside allows by protocol; inside Loop home fails closed by protocol
        r_miss_out_dj = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=dj_c8_in)
        self.assertEqual(r_miss_out_dj.returncode, 0)
        self.assertEqual(decode_utf8(r_miss_out_dj.stdout).strip(), '{"decision":"allow"}')

        r_miss_in_dj = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=dj_deny_in)
        self.assertEqual(r_miss_in_dj.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_miss_in_dj.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

        r_miss_in_ec = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["stage"], env=miss_env, stdin_bytes=deny_in)
        self.assertEqual((r_miss_in_ec.returncode, r_miss_in_ec.stdout), (2, b""))

        # 4. Env XXN_LOOP_GUARD_PROTOCOL overridden by CLI --protocol; invalid protocol -> rc=2
        r_ov = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env={**live_env, "XXN_LOOP_GUARD_PROTOCOL": "decision-json"}, stdin_bytes=deny_in)
        self.assertEqual((r_ov.returncode, r_ov.stdout), (2, b""))

        r_badp = run_fn(hook_path, ["--", "git status"], cwd=self.dirs["outside"], env={**live_env, "XXN_LOOP_GUARD_PROTOCOL": "unknown-proto"})
        self.assertEqual((r_badp.returncode, r_badp.stdout), (2, b""))

    @unittest.skipIf(os.name == "nt", "POSIX shell tests run on macOS/Linux")
    def test_posix_wrapper_protocol_matrix_and_malformed_child_inside_loop(self) -> None:
        for name, shell_exe in self.posix_shells:
            with self.subTest(shell=name):
                self._run_wrapper_matrix(lambda hp, args, **kw: run_posix_hook(shell_exe, hp, args, **kw), POSIX_HOOK, name)

        # Malformed child output in decision-json mode inside Loop home MUST fail-closed with ASCII deny JSON
        shell_exe = self.posix_shells[0][1]
        for label, body in (
            ("extra_key", 'printf \'{"decision":"allow","extra":1}\\n\'\nexit 0'),
            ("rc1_with_allow", 'printf \'{"decision":"allow"}\\n\'\nexit 1'),
            ("garbage_out", 'printf \'not json at all\\n\'\nexit 0'),
        ):
            with self.subTest(malformed_child=label):
                stub = self.root / f"bad-child-{label}"
                stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
                env = base_env(self.dirs["loop_home"], loop_bin=str(stub))
                r = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json", "--", "git status"], cwd=self.dirs["stage"], env=env)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

    @unittest.skipIf(os.name == "nt", "SIGALRM deadline runs on macOS/Linux")
    def test_c6_deadline_alarm_during_git_cleanup_and_layer1_timeout(self) -> None:
        fake_git_dir = self.root / "cleanup-git-bin"
        fake_git_dir.mkdir()
        git_pid_file = self.root / "cleanup-git.pid"
        fake_git = fake_git_dir / "git"
        fake_git.write_text(f"#!/bin/sh\necho $$ > '{git_pid_file}'\nexec /bin/sleep 8\n", encoding="utf-8")
        fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)

        real_kill = subprocess.Popen.kill

        def delayed_kill(proc: subprocess.Popen) -> None:
            time.sleep(0.5)
            real_kill(proc)

        def early_remaining() -> float | None:
            rem = get_remaining_deadline_seconds()
            return None if rem is None else rem - 0.5

        t0 = time.monotonic()
        with (
            mock.patch.object(subprocess.Popen, "kill", delayed_kill),
            mock.patch.object(guard_git, "get_remaining_deadline_seconds", early_remaining),
            self.assertRaises(GuardTimeoutError),
            InternalDeadlineGuard(1.5),
        ):
            guard_git._run_git_readonly(
                ["rev-parse", "--git-dir"],
                repo_dir=str(self.root),
                explicit_git_dir=None,
                env_override={"PATH": f"{fake_git_dir}:/usr/bin:/bin"},
            )
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(_wait_pid_dead(int(git_pid_file.read_text(encoding="utf-8"))))

        # Layer-1 internal deadline terminates slow git child cleanly
        shell_exe = self.posix_shells[0][1]
        layer1_env = base_env(
            self.dirs["loop_home"],
            loop_bin=self.loop_exe,
            extra={
                "PATH": f"{fake_git_dir}:/usr/bin:/bin",
                "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "30",
                "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS": "0.35",
            },
        )
        r_l1 = run_posix_hook(
            shell_exe, POSIX_HOOK, ["--protocol", "decision-json"], cwd=self.dirs["stage"], env=layer1_env,
            stdin_bytes=json.dumps({
                "hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin"}},
            }).encode(),
        )
        self.assertEqual(r_l1.returncode, 0)
        l1_obj = json.loads(decode_utf8(r_l1.stdout))
        self.assertEqual(l1_obj["decision"], "deny")
        self.assertRegex(l1_obj["reason"], "guard (超过内部超时预算|内部截止时间)")

    def test_powershell_wrapper_protocol_matrix(self) -> None:
        if not self.ps_shells:
            self.skipTest("No PowerShell runtime available on this host")
        ps_name, ps_exe = self.ps_shells[0]
        self._run_wrapper_matrix(lambda hp, args, **kw: run_ps_hook(ps_exe, hp, args, **kw), PS_HOOK, ps_name)


class TestDocsC7C9C12Contract(unittest.TestCase):
    """Verify docs guard guidance preserves protocol flags and Decision #18 zero host/model binding."""

    def test_try_it_and_readme_guard_hook_guidance(self) -> None:
        try_it = (REPO_ROOT / "docs" / "try-it.md").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for label, text in (("docs/try-it.md", try_it), ("README.md", readme)):
            self.assertIn("--protocol exit-code", text, f"{label} missing --protocol exit-code")
            self.assertIn("--protocol decision-json", text, f"{label} missing --protocol decision-json")
            self.assertNotIn("封死", text, f"{label} must avoid exaggerated wording (C9)")
        self.assertEqual(check_no_host_or_model_binding(try_it, label="docs/try-it.md"), [])


if __name__ == "__main__":
    unittest.main()
