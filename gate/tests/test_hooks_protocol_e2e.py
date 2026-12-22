"""5.10 Host-neutral guard hook protocol, C1, C6 internal deadline, and C8 scope priority E2E tests."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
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
    PowerShellHostMixin,
    base_env,
    create_counting_loop_spy,
    decode_utf8,
    read_spy_count,
    resolve_loop_exe,
    run_posix_hook,
    setup_workspace_dirs,
    setup_worktree_fixtures,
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


def _resolve_distinct_dash_shell(primary_shell: str) -> str | None:
    dash_exe = shutil.which("dash")
    if not dash_exe and Path("/bin/dash").is_file() and os.access("/bin/dash", os.X_OK):
        dash_exe = "/bin/dash"
    if not dash_exe or not os.access(dash_exe, os.X_OK):
        return None
    try:
        if os.path.samefile(dash_exe, primary_shell):
            return None
    except OSError:
        if os.path.realpath(dash_exe) == os.path.realpath(primary_shell):
            return None
    return dash_exe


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
            "toolCall": {"name": "run_command", "args": {"CommandLine": "loop init --env-only --confirm"}},
        })
        rc_wp, out_wp, err_wp = self._invoke(["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=wp_only)
        self.assertEqual(rc_wp, 0)
        self.assertEqual(json.loads(out_wp)["decision"], "deny")
        self.assertIn("未识别", err_wp)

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


class TestWrapperProtocolsAndInternalDeadline(PowerShellHostMixin, unittest.TestCase):
    """End-to-end verification of POSIX & PowerShell thin wrappers across 3 protocols and C6 deadline."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dirs = setup_workspace_dirs(self.root)
        self.loop_exe = resolve_loop_exe()
        self.posix_shells = available_posix_shells()
        self.ps_shells = self._shells

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_directory_alias_fast_path_and_fallback(self) -> None:
        wt = setup_worktree_fixtures(self.root)
        outside = self.dirs["outside"]
        other = str(wt["main_repo"])
        claimed = str(wt["claimed_wt"])
        counter = self.root / "alias.count"
        spy = create_counting_loop_spy(self.root / "alias-spy", counter, delegate_to=self.loop_exe)
        live = base_env(self.dirs["loop_home"], loop_bin=str(spy))
        missing = base_env(self.dirs["loop_home"], loop_bin=str(self.root / "absent"))
        cmd = {"command": "gh pr merge 1"}
        cases = [
            ({"cwd": str(outside), "tool_input": {**cmd, "workdir": other}}, 0, 0),
            ({"tool_input": {**cmd, "working_directory": other}, "cwd": str(outside)}, 0, 0),
            ({"cwd": str(outside), "tool_input": {**cmd, "workdir": claimed}}, 1, 2),
            ({"cwd": str(outside), "tool_input": {"command": "git status", "working_directory": claimed}}, 1, 0),
            ({"toolCall": {"args": json.dumps({**cmd, "workdir": claimed})}}, 1, 2),
            ({"workdir": other, "tool_input": {**cmd, "cwd": str(outside)}}, 1, 2),
            ({"tool_input": {"command": "echo }", "cwd": other, "working_directory": str(outside)}}, 1, 2),
            ({"cwd": other, "tool_input": {**cmd, "workdir": other, "working_directory": str(outside)}}, 1, 2),
            ({"cwd": str(outside), "workdir": ".", **cmd}, 1, 0),
            ({"working_directory": str(self.root / "missing"), **cmd}, 1, 0),
            ({"note": "x" * 70000, "workdir": claimed, **cmd}, 1, 2),
            ({"tool_input": {**cmd, "cwd": other}, "toolCall": {"args": {"workdir": str(outside)}}}, 1, 2),
        ]
        wrappers = [(run_posix_hook, POSIX_HOOK, *shell) for shell in self.posix_shells[:1]]
        wrappers.extend((self.run_ps_hook, PS_HOOK, *shell) for shell in self.ps_shells[:1])
        self.assertTrue(wrappers)
        for run, hook, name, exe in wrappers:
            for i, (obj, calls, code) in enumerate(cases):
                with self.subTest(shell=name, case=i):
                    raw = json.dumps(obj).encode()
                    before = read_spy_count(counter)
                    result = run(exe, hook, ["--protocol", "exit-code"], cwd=outside, env=live, stdin_bytes=raw)
                    self.assertEqual((result.returncode, result.stdout), (code, b""), result.stderr)
                    self.assertEqual(read_spy_count(counter) - before, calls)
                    if calls:
                        fallback = run(exe, hook, ["--protocol", "exit-code"], cwd=outside, env=missing, stdin_bytes=raw)
                        self.assertEqual((fallback.returncode, fallback.stdout), (2, b""), fallback.stderr)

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

        for command, expected in (("gh pr merge 1", 2), ("git status", 0)):
            payload = json.dumps({"cwd": str(self.dirs["outside"]),
                                  "tool_input": {"command": command, "workdir": str(self.dirs["stage"])}}).encode()
            for env, code in ((live_env, expected), (miss_env, 2)):
                result = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"],
                                env=env, stdin_bytes=payload)
                self.assertEqual((result.returncode, result.stdout), (code, b""), (shell_label, result.stderr))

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
            ("bad_escape_q", 'printf \'{"decision":"deny","reason":"bad\\\\q"}\\n\'\nexit 0'),
            ("raw_ctrl_char", 'printf \'{"decision":"deny","reason":"bad\\007bell"}\\n\'\nexit 0'),
        ):
            with self.subTest(malformed_child=label):
                stub = self.root / f"bad-child-{label}"
                stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
                env = base_env(self.dirs["loop_home"], loop_bin=str(stub))
                r = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json", "--", "git status"], cwd=self.dirs["stage"], env=env)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

    @unittest.skipIf(os.name == "nt", "POSIX timeout tree reaping & crash buffering run on macOS/Linux")
    def test_posix_outer_timeout_tree_reaping_crash_buffering_and_unclosed_stdin(self) -> None:
        shell_exe = self.posix_shells[0][1]

        # 1. Partial stdout/stderr then rc=7 crash: outside allows with clean streams; inside denies cleanly
        noisy = self.root / "noisy-crash-loop"
        noisy.write_text('#!/bin/sh\nprintf "partial output\\n"\nprintf "noisy err\\n" >&2\nexit 7\n', encoding="utf-8")
        noisy.chmod(noisy.stat().st_mode | stat.S_IXUSR)
        noisy_env = base_env(self.dirs["loop_home"], loop_bin=str(noisy))

        for proto in ("exit-code", "decision-json", "cli"):
            with self.subTest(crash="outside", proto=proto):
                r_out = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", proto, "--", "git status"], cwd=self.dirs["outside"], env=noisy_env)
                self.assertEqual(r_out.returncode, 0, decode_utf8(r_out.stderr))
                self.assertEqual(r_out.stderr, b"")
                if proto == "exit-code":
                    self.assertEqual(r_out.stdout, b"")
                elif proto == "decision-json":
                    self.assertEqual(decode_utf8(r_out.stdout).strip(), '{"decision":"allow"}')
                else:
                    parsed = json.loads(decode_utf8(r_out.stdout))
                    self.assertTrue(parsed["allowed"])

            with self.subTest(crash="inside", proto=proto):
                r_in = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", proto, "--", "git status"], cwd=self.dirs["stage"], env=noisy_env)
                self.assertNotIn("partial output", decode_utf8(r_in.stdout))
                self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_in.stderr))
                if proto == "exit-code":
                    self.assertEqual((r_in.returncode, r_in.stdout), (2, b""))
                elif proto == "decision-json":
                    self.assertEqual(r_in.returncode, 0)
                    self.assertEqual(json.loads(decode_utf8(r_in.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
                else:
                    self.assertEqual(r_in.returncode, 2)
                    self.assertFalse(json.loads(decode_utf8(r_in.stdout))["allowed"])

        # 2. Verify XXN_LOOP_GUARD_HARD_DEADLINE=1 is exported to child
        env_echo = self.root / "env-echo-loop"
        env_echo.write_text('#!/bin/sh\nprintf \'{"hard":"%s"}\\n\' "$XXN_LOOP_GUARD_HARD_DEADLINE"\nexit 0\n', encoding="utf-8")
        env_echo.chmod(env_echo.stat().st_mode | stat.S_IXUSR)
        r_hd = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "cli", "--", "git status"], cwd=self.dirs["outside"], env=base_env(self.dirs["loop_home"], loop_bin=str(env_echo)))
        self.assertEqual(r_hd.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_hd.stdout))["hard"], "1")

        # 3. Invalid XXN_LOOP_GUARD_TIMEOUT_SECONDS -> inside fails closed, outside allows
        for bad_to in ("abc", "0", "-1", " 2 "):
            bad_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe, extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": bad_to})
            r_bi = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code", "--", "git status"], cwd=self.dirs["stage"], env=bad_env)
            self.assertEqual((r_bi.returncode, r_bi.stdout), (2, b""), bad_to)
            r_bo = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "exit-code", "--", "git status"], cwd=self.dirs["outside"], env=bad_env)
            self.assertEqual((r_bo.returncode, r_bo.stdout, r_bo.stderr), (0, b"", b""), bad_to)

        # 4. Layer-2 outer timeout kills multi-level hanging tree (parent -> child -> grandchild ignoring SIGTERM)
        pid_dir, hang_stub = self._create_hang_tree_stub()
        self._assert_posix_outer_timeout_matrix(shell_exe, self.posix_shells[0][0], hang_stub, pid_dir)

        # 5. Unclosed stdin pipe + stalling child in `auto` mode MUST time out cleanly without blocking on fallback stdin read
        stall_in = self.root / "stall-stdin-loop"
        stall_in.write_text("#!/bin/sh\nexec /bin/cat\n", encoding="utf-8")
        stall_in.chmod(stall_in.stat().st_mode | stat.S_IXUSR)
        unclosed_env = base_env(self.dirs["loop_home"], loop_bin=str(stall_in), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.3"})
        t_u = time.monotonic()
        proc = subprocess.Popen(
            [shell_exe, str(POSIX_HOOK)],
            cwd=str(self.dirs["stage"]),
            env=unclosed_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin is not None
            proc.stdin.write(b'{"hook_event_name":"PreToolUse"')
            proc.stdin.flush()
            # Deliberately keep proc.stdin OPEN (no EOF) while waiting for hook to exit on timeout!
            out_b, err_b = b"", b""
            proc.wait(timeout=5.0)
            elapsed_u = time.monotonic() - t_u
            if proc.stdout:
                out_b = proc.stdout.read()
            if proc.stderr:
                err_b = proc.stderr.read()
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(out_b, b"")
            self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(err_b))
            self.assertLess(elapsed_u, 4.5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def _create_hang_tree_stub(self) -> tuple[Path, Path]:
        pid_dir = self.root / "tree-pids"
        pid_dir.mkdir()
        tree_py = self.root / "hang_tree.py"
        tree_py.write_text(
            "import os, pathlib, signal, subprocess, sys, time\n"
            "n = int(os.environ.get('TREE_LVL', '0'))\n"
            "if n == 2:\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "pathlib.Path(os.environ['TREE_DIR'], str(n)).write_text(str(os.getpid()), encoding='utf-8')\n"
            "if n < 2:\n"
            "    subprocess.Popen([sys.executable, __file__], env=dict(os.environ, TREE_LVL=str(n + 1)))\n"
            "while True:\n"
            "    time.sleep(1)\n",
            encoding="utf-8",
        )
        hang_stub = self.root / "hang-loop-stub"
        hang_stub.write_text(f'#!/bin/sh\nprintf "partial hang\\n"\nexec "{sys.executable}" "{tree_py}"\n', encoding="utf-8")
        hang_stub.chmod(hang_stub.stat().st_mode | stat.S_IXUSR)
        return pid_dir, hang_stub

    def _assert_posix_outer_timeout_matrix(self, shell_exe: str, shell_label: str, hang_stub: Path, pid_dir: Path) -> None:
        for scope_name, work_dir in (("inside", self.dirs["stage"]), ("outside", self.dirs["outside"])):
            for proto in ("exit-code", "decision-json", "cli"):
                for f in pid_dir.iterdir():
                    f.unlink()
                t_env = base_env(
                    self.dirs["loop_home"],
                    loop_bin=str(hang_stub),
                    extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "1.2", "TREE_DIR": str(pid_dir)},
                )
                with self.subTest(shell=shell_label, timeout_scope=scope_name, proto=proto):
                    t0 = time.monotonic()
                    r = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", proto, "--", "git status"], cwd=work_dir, env=t_env)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 6.0, f"outer timeout took too long: {elapsed:.2f}s")
                    self.assertNotIn("partial hang", decode_utf8(r.stdout))
                    if scope_name == "inside":
                        self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r.stderr))
                        if proto == "exit-code":
                            self.assertEqual((r.returncode, r.stdout), (2, b""))
                        elif proto == "decision-json":
                            self.assertEqual(r.returncode, 0)
                            self.assertEqual(json.loads(decode_utf8(r.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
                        else:
                            self.assertEqual(r.returncode, 2)
                            self.assertFalse(json.loads(decode_utf8(r.stdout))["allowed"])
                    else:
                        self.assertEqual(r.returncode, 0)
                        self.assertEqual(r.stderr, b"")
                        if proto == "exit-code":
                            self.assertEqual(r.stdout, b"")
                        elif proto == "decision-json":
                            self.assertEqual(decode_utf8(r.stdout).strip(), '{"decision":"allow"}')
                        else:
                            self.assertTrue(json.loads(decode_utf8(r.stdout))["allowed"])
                    for lvl in ("0", "1", "2"):
                        pf = pid_dir / lvl
                        if pf.is_file():
                            pid = int(pf.read_text(encoding="utf-8").strip())
                            self.assertTrue(_wait_pid_dead(pid), f"level {lvl} pid {pid} leaked after timeout")

    @unittest.skipIf(os.name == "nt", "POSIX dash timeout regression runs on macOS/Linux")
    def test_posix_dash_outer_timeout_stderr_silence_and_tree_reaping(self) -> None:
        dash_exe = _resolve_distinct_dash_shell(self.posix_shells[0][1])
        if not dash_exe:
            self.skipTest("No distinct dash shell separate from primary /bin/sh on this host")

        pid_dir, hang_stub = self._create_hang_tree_stub()
        self._assert_posix_outer_timeout_matrix(dash_exe, "dash", hang_stub, pid_dir)

        deny_stub = self.root / "dash-deny-stderr-stub"
        deny_stub.write_text('#!/bin/sh\nprintf "GUARD BLOCKED: dash stderr replay\\n" >&2\nexit 2\n', encoding="utf-8")
        deny_stub.chmod(deny_stub.stat().st_mode | stat.S_IXUSR)
        r_deny = run_posix_hook(
            dash_exe,
            POSIX_HOOK,
            ["--protocol", "exit-code", "--", "git status"],
            cwd=self.dirs["stage"],
            env=base_env(self.dirs["loop_home"], loop_bin=str(deny_stub)),
        )
        self.assertEqual((r_deny.returncode, r_deny.stdout), (2, b""))
        self.assertIn("GUARD BLOCKED: dash stderr replay", decode_utf8(r_deny.stderr))

    @unittest.skipIf(os.name == "nt", "SIGALRM deadline runs on macOS/Linux")
    def test_c6_deadline_alarm_during_git_cleanup_and_layer1_timeout(self) -> None:
        def slow_git(name: str) -> tuple[Path, Path]:
            bin_dir = self.root / f"{name}-bin"
            bin_dir.mkdir()
            pid = self.root / f"{name}.pid"
            git = bin_dir / "git"
            git.write_text(
                f"#!/bin/sh\nset -e\necho $$ > '{pid}.tmp'\nmv '{pid}.tmp' '{pid}'\nexec /bin/sleep 30\n",
                encoding="utf-8",
            )
            git.chmod(git.stat().st_mode | stat.S_IXUSR)
            return bin_dir, pid

        fake_git_dir, git_pid_file = slow_git("cleanup-git")
        real_kill = subprocess.Popen.kill
        cleanup_pids = []
        alarms = []

        def delayed_kill(proc: subprocess.Popen) -> None:
            try:
                until = time.monotonic() + 3
                while time.monotonic() < until and not (git_pid_file.exists() and alarms):
                    time.sleep(0.01)
                if git_pid_file.exists():
                    cleanup_pids.append((proc.pid, int(git_pid_file.read_text())))
            finally:
                real_kill(proc)

        def early_remaining() -> float | None:
            rem = get_remaining_deadline_seconds()
            return None if rem is None else max(0.25, rem - 0.5)

        t0 = time.monotonic()
        with (
            mock.patch.object(subprocess.Popen, "kill", delayed_kill),
            mock.patch.object(guard_git, "get_remaining_deadline_seconds", early_remaining),
            self.assertRaises(GuardTimeoutError),
            InternalDeadlineGuard(1.5),
        ):
            handler = signal.getsignal(signal.SIGALRM)

            def observe_alarm(signum, frame):
                handler(signum, frame)
                alarms.append(signum)

            signal.signal(signal.SIGALRM, observe_alarm)
            guard_git._run_git_readonly(
                ["rev-parse", "--git-dir"],
                repo_dir=str(self.root),
                explicit_git_dir=None,
                env_override={"PATH": f"{fake_git_dir}:/usr/bin:/bin"},
            )
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(alarms, [signal.SIGALRM])
        self.assertEqual(len(cleanup_pids), 1)
        child, published = cleanup_pids[0]
        self.assertEqual(child, published)
        self.assertTrue(_wait_pid_dead(published))

        # Layer-1 internal deadline terminates slow git child cleanly
        shell_exe = self.posix_shells[0][1]
        layer1_dir, layer1_pid = slow_git("layer1-git")
        layer1_env = base_env(
            self.dirs["loop_home"],
            loop_bin=self.loop_exe,
            extra={
                "PATH": f"{layer1_dir}:/usr/bin:/bin",
                "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "30",
                "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS": "1.2",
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

        self.assertTrue(layer1_pid.exists(), "layer 1 did not publish a git PID")
        self.assertTrue(_wait_pid_dead(int(layer1_pid.read_text())))

    def test_powershell_wrapper_protocol_matrix(self) -> None:
        if not self.ps_shells:
            self.skipTest("No PowerShell runtime available on this host")
        ps_name, ps_exe = self.ps_shells[0]
        self._run_wrapper_matrix(lambda hp, args, **kw: self.run_ps_hook(ps_exe, hp, args, **kw), PS_HOOK, ps_name)

        # 1. Partial stdout/stderr then rc=7 crash x inside/outside x 3 protocols
        noisy_py = self.root / "ps_noisy_crash.py"
        noisy_py.write_text("import sys\nsys.stdout.write('partial output\\n')\nsys.stderr.write('noisy err\\n')\nsys.exit(7)\n", encoding="utf-8")
        if os.name == "nt":
            noisy_stub = self.root / "ps-noisy.cmd"
            noisy_stub.write_text(f'@echo off\r\n"{sys.executable}" "{noisy_py}"\r\n', encoding="utf-8")
        else:
            noisy_stub = self.root / "ps-noisy"
            noisy_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{noisy_py}"\n', encoding="utf-8")
            noisy_stub.chmod(noisy_stub.stat().st_mode | stat.S_IXUSR)
        noisy_env = base_env(self.dirs["loop_home"], loop_bin=str(noisy_stub))
        for proto in ("exit-code", "decision-json", "cli"):
            r_out = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", proto, "--", "git status"], cwd=self.dirs["outside"], env=noisy_env)
            self.assertEqual((r_out.returncode, r_out.stderr), (0, b""), f"ps crash outside {proto}")
            if proto == "exit-code":
                self.assertEqual(r_out.stdout, b"")
            elif proto == "decision-json":
                self.assertEqual(decode_utf8(r_out.stdout).strip(), '{"decision":"allow"}')
            else:
                self.assertTrue(json.loads(decode_utf8(r_out.stdout))["allowed"])

            r_in = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", proto, "--", "git status"], cwd=self.dirs["stage"], env=noisy_env)
            self.assertNotIn("partial output", decode_utf8(r_in.stdout))
            self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_in.stderr))
            if proto == "exit-code":
                self.assertEqual((r_in.returncode, r_in.stdout), (2, b""))
            elif proto == "decision-json":
                self.assertEqual(r_in.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r_in.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
            else:
                self.assertEqual(r_in.returncode, 2)
                self.assertFalse(json.loads(decode_utf8(r_in.stdout))["allowed"])

        # 2. Verify XXN_LOOP_GUARD_HARD_DEADLINE=1 is exported to child & invalid timeout falls back cleanly
        hd_py = self.root / "ps_hd.py"
        hd_py.write_text("import json, os; print(json.dumps({'hard': os.environ.get('XXN_LOOP_GUARD_HARD_DEADLINE')}))\n", encoding="utf-8")
        if os.name == "nt":
            hd_stub = self.root / "ps-hd.cmd"
            hd_stub.write_text(f'@echo off\r\n"{sys.executable}" "{hd_py}"\r\n', encoding="utf-8")
        else:
            hd_stub = self.root / "ps-hd"
            hd_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{hd_py}"\n', encoding="utf-8")
            hd_stub.chmod(hd_stub.stat().st_mode | stat.S_IXUSR)
        r_hd = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "cli", "--", "git status"], cwd=self.dirs["outside"], env=base_env(self.dirs["loop_home"], loop_bin=str(hd_stub)))
        self.assertEqual(r_hd.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_hd.stdout))["hard"], "1")

        bad_to_env = base_env(self.dirs["loop_home"], loop_bin=self.loop_exe, extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "bad"})
        self.assertEqual(self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code", "--", "git status"], cwd=self.dirs["stage"], env=bad_to_env).returncode, 2)
        self.assertEqual(self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", "exit-code", "--", "git status"], cwd=self.dirs["outside"], env=bad_to_env).returncode, 0)

        # 3. Layer-2 outer timeout + grandchild tree reaping x inside (deny) & outside (allow) x 3 protocols
        gc_pid_file = self.root / "ps-grandchild.pid"
        py_hang = self.root / "ps_hang_tree.py"
        py_hang.write_text(
            "import subprocess, sys, time\n"
            "sys.stdout.write('partial hang\\n'); sys.stdout.flush()\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(gc_pid_file)!r}, 'w', encoding='utf-8').write(str(p.pid))\n"
            "p.wait()\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            hang_stub = self.root / "hang-loop.cmd"
            hang_stub.write_text(f'@echo off\r\n"{sys.executable}" "{py_hang}"\r\n', encoding="utf-8")
        else:
            hang_stub = self.root / "hang-loop"
            hang_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_hang}"\n', encoding="utf-8")
            hang_stub.chmod(hang_stub.stat().st_mode | stat.S_IXUSR)

        for scope_name, work_dir in (("inside", self.dirs["stage"]), ("outside", self.dirs["outside"])):
            for proto in ("exit-code", "decision-json", "cli"):
                if gc_pid_file.exists():
                    gc_pid_file.unlink()
                to_env = base_env(self.dirs["loop_home"], loop_bin=str(hang_stub), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "1.2"})
                r_to = self.run_ps_hook(ps_exe, PS_HOOK, ["--protocol", proto, "--", "git status"], cwd=work_dir, env=to_env)
                self.assertNotIn("partial hang", decode_utf8(r_to.stdout))
                if scope_name == "inside":
                    if proto == "exit-code":
                        self.assertEqual((r_to.returncode, r_to.stdout), (2, b""))
                    elif proto == "decision-json":
                        self.assertEqual(r_to.returncode, 0)
                        self.assertEqual(json.loads(decode_utf8(r_to.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
                    else:
                        self.assertEqual(r_to.returncode, 2)
                        self.assertFalse(json.loads(decode_utf8(r_to.stdout))["allowed"])
                else:
                    self.assertEqual((r_to.returncode, r_to.stderr), (0, b""))
                    if proto == "exit-code":
                        self.assertEqual(r_to.stdout, b"")
                    elif proto == "decision-json":
                        self.assertEqual(decode_utf8(r_to.stdout).strip(), '{"decision":"allow"}')
                    else:
                        self.assertTrue(json.loads(decode_utf8(r_to.stdout))["allowed"])
                if gc_pid_file.is_file():
                    gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
                    self.assertTrue(_wait_pid_dead(gc_pid), f"PowerShell grandchild pid {gc_pid} leaked after timeout")

        # 4. Unclosed stdin pipe + stalling child MUST time out cleanly (timer covers stdin forwarding!)
        stall_py = self.root / "ps_stall_stdin.py"
        stall_py.write_text("import sys; sys.stdin.read()\n", encoding="utf-8")
        if os.name == "nt":
            stall_stub = self.root / "ps-stall.cmd"
            stall_stub.write_text(f'@echo off\r\n"{sys.executable}" "{stall_py}"\r\n', encoding="utf-8")
        else:
            stall_stub = self.root / "ps-stall"
            stall_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stall_py}"\n', encoding="utf-8")
            stall_stub.chmod(stall_stub.stat().st_mode | stat.S_IXUSR)
        cmd = [ps_exe, "-NoProfile"]
        if os.name == "nt":
            cmd.extend(["-ExecutionPolicy", "Bypass"])
        cmd.extend(["-File", str(PS_HOOK)])
        p_unclosed = subprocess.Popen(
            cmd,
            cwd=str(self.dirs["stage"]),
            env=base_env(self.dirs["loop_home"], loop_bin=str(stall_stub), extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "0.6"}),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert p_unclosed.stdin is not None
            p_unclosed.stdin.write(b'{"hook_event_name":"PreToolUse"')
            p_unclosed.stdin.flush()
            p_unclosed.wait(timeout=8.0)
            self.assertEqual(p_unclosed.returncode, 2)
            self.assertEqual(p_unclosed.stdout.read() if p_unclosed.stdout else b"", b"")
        finally:
            for stream in (p_unclosed.stdin, p_unclosed.stdout, p_unclosed.stderr):
                if stream:
                    stream.close()
            if p_unclosed.poll() is None:
                p_unclosed.kill()
                p_unclosed.wait()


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
