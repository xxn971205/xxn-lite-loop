"""5.10 Host-neutral guard hook protocol, C1/C6/C7/C8/C9/C12, and timeout-reaping E2E tests."""

from __future__ import annotations

import io
import json
import os
import shutil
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
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import guard_git  # noqa: E402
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
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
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
        self.loop_exe = resolve_loop_exe()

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

        # Category 1: recognized tool calls with NO command alias fields -> allow as non_command_tool
        # Deliberately use arbitrary tool names (even shell-like names) to prove zero tool-name branching.
        cat1_payloads = [
            {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": "/tmp/a.txt"}}},
            {"hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t2", "name": "run_command", "args": {"Path": "/tmp/b.txt"}}},
            {"hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t3", "name": "write_file", "args": json.dumps({"Path": "/tmp/c.txt"})}},
            {"hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t4", "name": "list_resources", "args": {}}},
            {"hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
             "toolCall": {"id": "t5", "name": "ping", "args": None}},
            {"hook_event_name": "PreToolUse", "tool_name": "Read", "cwd": str(self.dirs["stage"]),
             "tool_input": {"file_path": "/tmp/a.txt"}},
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.dirs["stage"]),
             "tool_input": {"file_path": "/tmp/a.txt"}},
        ]
        for idx, obj in enumerate(cat1_payloads):
            raw = json.dumps(obj)
            parsed = parse_hook_stdin_payload(raw, valid_shells=valid_shells)
            self.assertEqual(parsed.kind, "non_command_tool", f"case {idx}: {obj}")

            # Verify both explicit protocols allow non-command tools cleanly even inside follow/stage dir
            rc_dj, out_dj, err_dj = self._invoke(
                ["guard", "--protocol", "decision-json", "--stdin-json"],
                cwd=self.dirs["outside"],
                stdin_text=raw,
            )
            self.assertEqual(rc_dj, 0, err_dj)
            self.assertEqual(out_dj, '{"decision":"allow"}\n')
            self.assertEqual(err_dj, "")

            rc_ec, out_ec, err_ec = self._invoke(
                ["guard", "--protocol", "exit-code", "--stdin-json"],
                cwd=self.dirs["outside"],
                stdin_text=raw,
            )
            self.assertEqual(rc_ec, 0, err_ec)
            self.assertEqual(out_ec, "")
            self.assertEqual(err_ec, "")

        # Category 2: command alias exists but invalid type OR conflicting aliases -> fail-closed
        cat2_payloads = [
            {"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"CommandLine": 123}}},
            {"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"CommandLine": None}}},
            {"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"command": ["git", "status"]}}},
            {"hookEventName": "PreToolUse", "toolCall": {"name": "exec", "args": {"CommandLine": "git status", "command": "gh pr merge 1"}}},
            {"hook_event_name": "PreToolUse", "tool_name": "Shell", "tool_input": {"command": None}},
            {"hook_event_name": "PreToolUse", "tool_name": "Shell", "tool_input": {"command": "git status", "cmd": "gh pr merge 1"}},
            {"command": "git status", "tool_input": {"command": "gh pr merge 1"}},
        ]
        for idx, obj in enumerate(cat2_payloads):
            raw = json.dumps(obj)
            with self.assertRaises(ValueError, msg=f"cat2 case {idx} must reject"):
                parse_hook_stdin_payload(raw, valid_shells=valid_shells)

            rc_ec, out_ec, err_ec = self._invoke(
                ["guard", "--protocol", "exit-code", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw
            )
            self.assertEqual(rc_ec, 2, f"cat2 exit-code case {idx}")
            self.assertEqual(out_ec, "")
            self.assertIn("ERROR:", err_ec)

            rc_dj, out_dj, err_dj = self._invoke(
                ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw
            )
            self.assertEqual(rc_dj, 0, f"cat2 decision-json case {idx}")
            dj = json.loads(out_dj)
            self.assertEqual(set(dj.keys()), {"decision", "reason"})
            self.assertEqual(dj["decision"], "deny")
            self.assertIn("ERROR:", err_dj)

        # Matching duplicate aliases are consistent and evaluated normally
        same_alias = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "exec", "args": {"CommandLine": "git status", "command": "git status"}},
        })
        rc_same, out_same, err_same = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=same_alias
        )
        self.assertEqual(rc_same, 0, err_same)
        self.assertEqual(out_same, '{"decision":"allow"}\n')

        # Category 3: invalid JSON or unrecognized structure -> fail-closed
        cat3_raws = [
            "{broken json",
            "[]",
            '"plain string"',
            "{}",
            json.dumps({"cwd": str(self.dirs["stage"])}),
            json.dumps({"hookEventName": "PreToolUse", "toolCall": {}}),
            json.dumps({"hookEventName": "PreToolUse", "toolCall": "bad"}),
            json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "x", "args": "{not json"}}),
            json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "x", "args": 42}}),
            json.dumps({"hook_event_name": "PreToolUse", "tool_input": "not-json"}),
            json.dumps({"hook_event_name": "PreToolUse", "tool_input": ["a"]}),
        ]
        for raw in cat3_raws:
            rc_ec, out_ec, _ = self._invoke(
                ["guard", "--protocol", "exit-code", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw
            )
            self.assertEqual(rc_ec, 2, f"cat3 exit-code must fail-closed: {raw!r}")
            self.assertEqual(out_ec, "")

            rc_dj, out_dj, _ = self._invoke(
                ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["stage"], stdin_text=raw
            )
            self.assertEqual(rc_dj, 0, f"cat3 decision-json must exit 0: {raw!r}")
            dj = json.loads(out_dj)
            self.assertEqual(dj["decision"], "deny")

    def test_shell_tool_payload_envelopes_locked(self) -> None:
        """Lock all three real shell-tool payload field shapes (host-neutral)."""
        envelopes = [
            # Envelope 1: snake_case PreToolUse with tool_input.command
            ("exit-code", {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "cwd": str(self.dirs["stage"]),
                "tool_input": {"command": "gh pr merge 1"},
            }),
            # Envelope 2: snake_case PreToolUse with tool_input.cmd
            ("exit-code", {
                "hook_event_name": "PreToolUse",
                "tool_name": "shell",
                "cwd": str(self.dirs["stage"]),
                "tool_input": {"cmd": "gh pr merge 1"},
            }),
            # Envelope 3: camelCase decision-json with toolCall.args.CommandLine + args.Cwd
            ("decision-json", {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-1",
                "cwd": str(self.dirs["outside"]),
                "workspacePaths": [str(self.dirs["outside"])],
                "toolCall": {
                    "id": "tc-1",
                    "name": "run_command",
                    "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["stage"])},
                },
            }),
            # Envelope 4: camelCase with JSON-encoded toolCall.args string
            ("decision-json", {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-2",
                "cwd": str(self.dirs["stage"]),
                "toolCall": {
                    "id": "tc-2",
                    "name": "run_command",
                    "args": json.dumps({"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])}),
                },
            }),
        ]
        for expected_auto_proto, obj in envelopes:
            raw = json.dumps(obj)
            rc, out, err = self._invoke(["guard", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=raw)
            self.assertIn("GUARD BLOCKED:", err)
            if expected_auto_proto == "exit-code":
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
            else:
                self.assertEqual(rc, 0)
                dj = json.loads(out)
                self.assertEqual(dj["decision"], "deny")
                self.assertIn("GUARD BLOCKED:", dj["reason"])

    def test_c8_workspace_paths_downgrade_and_cwd_anti_escape_matrix(self) -> None:
        # 1. C8: valid top_cwd & args.Cwd strictly outside Loop MUST NOT be blocked even if workspacePaths has Loop dir
        c8_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["outside"]),
            "workspacePaths": [str(self.dirs["stage"]), str(self.dirs["outside"])],
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])},
            },
        })
        rc_c8, out_c8, err_c8 = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=c8_payload
        )
        self.assertEqual(rc_c8, 0, err_c8)
        self.assertEqual(out_c8, '{"decision":"allow"}\n')

        # 2. C8 fallback: when BOTH top_cwd and args.Cwd are absent, workspacePaths detects Loop scope
        #    and NEVER grants a role (even if workspacePaths points to partner dir -> role=None blocks write!)
        wp_only = json.dumps({
            "hookEventName": "PreToolUse",
            "workspacePaths": [str(self.dirs["partner"])],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "loop doctor --write-host-yaml"}},
        })
        rc_wp, out_wp, err_wp = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=wp_only
        )
        self.assertEqual(rc_wp, 0)
        dj_wp = json.loads(out_wp)
        self.assertEqual(dj_wp["decision"], "deny")
        self.assertIn("未识别角色", err_wp)

        # 3. top_cwd in stage + args.Cwd jumps outside -> keep stage role & BLOCK
        esc_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1", "Cwd": str(self.dirs["outside"])}},
        })
        rc_esc, out_esc, _ = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=esc_payload
        )
        self.assertEqual(rc_esc, 0)
        self.assertEqual(json.loads(out_esc)["decision"], "deny")

        # 4. top_cwd in stage + args.Cwd in partner (conflicting Loop role/unit) -> downgrade to invalid role & BLOCK write
        conflict_dir = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.dirs["stage"]),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "loop doctor --write-host-yaml", "Cwd": str(self.dirs["partner"])},
            },
        })
        rc_cf, out_cf, err_cf = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=conflict_dir
        )
        self.assertEqual(rc_cf, 0)
        self.assertEqual(json.loads(out_cf)["decision"], "deny")
        self.assertIn("未识别角色", err_cf)

        # 5. Explicit session_root in stage + args.Cwd in stage2 -> fail-closed
        sr_conflict = json.dumps({
            "hookEventName": "PreToolUse",
            "session_root": str(self.dirs["stage"]),
            "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status", "Cwd": str(self.stage2)}},
        })
        rc_src, out_src, err_src = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=sr_conflict
        )
        self.assertEqual(rc_src, 0)
        self.assertEqual(json.loads(out_src)["decision"], "deny")
        self.assertIn("冲突", err_src)

        # 6. Explicit session_root outside + args.Cwd inside Loop -> fail-closed
        sr_out_in = json.dumps({
            "hookEventName": "PreToolUse",
            "session_root": str(self.dirs["outside"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status", "Cwd": str(self.dirs["stage"])}},
        })
        rc_oi, out_oi, _ = self._invoke(
            ["guard", "--protocol", "decision-json", "--stdin-json"], cwd=self.dirs["outside"], stdin_text=sr_out_in
        )
        self.assertEqual(rc_oi, 0)
        self.assertEqual(json.loads(out_oi)["decision"], "deny")

        # 7. Relative args.Cwd resolved against top_cwd (safe), but rejected without top_cwd or drive-relative
        rel_sub = self.dirs["stage"] / "subdir"
        rel_sub.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.dirs["loop_home"])}, clear=False):
            scope_rel = resolve_guard_scope(top_cwd=str(self.dirs["stage"]), args_cwd="subdir")
            self.assertEqual(scope_rel.role, "阶段")
            with self.assertRaises(ValueError):
                resolve_guard_scope(top_cwd=None, args_cwd="subdir")
            with self.assertRaises(ValueError):
                resolve_guard_scope(top_cwd=str(self.dirs["stage"]), args_cwd="C:relative")

        # 8. Dangling symlink in args.Cwd rejected
        if os.name != "nt":
            dangling = self.root / "dangling-cwd-link"
            os.symlink(self.root / "missing-target", dangling)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.dirs["loop_home"])}, clear=False):
                with self.assertRaises(ValueError):
                    resolve_guard_scope(top_cwd=str(self.dirs["outside"]), args_cwd=str(dangling))

    def test_loop_cli_guard_argparse_errors_never_return_rc1(self) -> None:
        rc_ec, out_ec, err_ec = self._invoke(["guard", "--protocol", "exit-code", "--shell", "fish"], cwd=self.dirs["outside"])
        self.assertEqual(rc_ec, 2)
        self.assertEqual(out_ec, "")
        self.assertIn("ERROR:", err_ec)

        rc_dj, out_dj, err_dj = self._invoke(["guard", "--protocol", "decision-json", "--shell", "fish"], cwd=self.dirs["outside"])
        self.assertEqual(rc_dj, 0)
        dj = json.loads(out_dj)
        self.assertEqual(dj["decision"], "deny")
        self.assertIn("ERROR:", err_dj)


class TestWrapperProtocolsAndTwoLayerTimeout(unittest.TestCase):
    """End-to-end verification of POSIX & PowerShell wrappers across protocols, C6 timeout reaping, and C7."""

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
        miss_env = base_env(self.dirs["loop_home"], clear_path=True)

        # 1. Explicit exit-code: allow has empty stdout, block has rc=2 + empty stdout + stderr
        allow_in = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                               "cwd": str(self.dirs["outside"]), "tool_input": {"command": "gh pr merge 1"}}).encode()
        r_ec_ok = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=allow_in)
        self.assertEqual(r_ec_ok.returncode, 0, f"{shell_label}: {decode_utf8(r_ec_ok.stderr)}")
        self.assertEqual(r_ec_ok.stdout, b"")
        self.assertEqual(r_ec_ok.stderr, b"")

        deny_in = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                              "cwd": str(self.dirs["stage"]), "tool_input": {"command": "gh pr merge 1"}}).encode()
        r_ec_blk = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=deny_in)
        self.assertEqual(r_ec_blk.returncode, 2)
        self.assertEqual(r_ec_blk.stdout, b"")
        self.assertIn("GUARD BLOCKED:", decode_utf8(r_ec_blk.stderr))

        # 2. Explicit decision-json: allow -> {"decision":"allow"}, deny -> {"decision":"deny","reason":...}
        dj_allow_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["outside"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }).encode()
        r_dj_ok = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=dj_allow_in)
        self.assertEqual(r_dj_ok.returncode, 0, decode_utf8(r_dj_ok.stderr))
        self.assertEqual(decode_utf8(r_dj_ok.stdout).strip(), '{"decision":"allow"}')
        self.assertEqual(r_dj_ok.stderr, b"")

        dj_deny_in = json.dumps({
            "hookEventName": "PreToolUse", "cwd": str(self.dirs["stage"]),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}},
        }).encode()
        r_dj_blk = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=live_env, stdin_bytes=dj_deny_in)
        self.assertEqual(r_dj_blk.returncode, 0)
        blk_obj = json.loads(decode_utf8(r_dj_blk.stdout))
        self.assertEqual(set(blk_obj.keys()), {"decision", "reason"})
        self.assertEqual(blk_obj["decision"], "deny")
        self.assertIn("GUARD BLOCKED:", blk_obj["reason"])

        # 3. Protocol resolved BEFORE other options: bad --shell with --protocol decision-json still fails closed as decision-json
        r_pre = run_fn(hook_path, ["--shell", "fish", "--protocol", "decision-json"], cwd=self.dirs["outside"], env=live_env)
        self.assertEqual(r_pre.returncode, 0)
        pre_obj = json.loads(decode_utf8(r_pre.stdout))
        self.assertEqual(pre_obj["decision"], "deny")
        self.assertEqual(pre_obj["reason"], DECISION_JSON_FALLBACK_REASON)

        # 4. C7: formal protocols (`decision-json` & `exit-code`) with missing `loop` ALWAYS fail closed (stdin AND argv)
        r_c7 = run_fn(hook_path, ["--protocol", "decision-json"], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=dj_allow_in)
        self.assertEqual(r_c7.returncode, 0)
        c7_obj = json.loads(decode_utf8(r_c7.stdout))
        self.assertEqual(c7_obj, {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
        self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_c7.stderr))

        r_c7_argv = run_fn(hook_path, ["--protocol", "decision-json", "--", "git status"], cwd=self.dirs["outside"], env=miss_env)
        self.assertEqual(r_c7_argv.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_c7_argv.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

        r_ec_miss_argv = run_fn(hook_path, ["--protocol", "exit-code", "--", "git status"], cwd=self.dirs["outside"], env=miss_env)
        self.assertEqual(r_ec_miss_argv.returncode, 2)
        self.assertEqual(r_ec_miss_argv.stdout, b"")
        self.assertIn("LOOP GUARD FAIL-CLOSED:", decode_utf8(r_ec_miss_argv.stderr))

        # 5. auto + missing loop + camelCase stdin sniffs decision-json fallback
        r_sniff = run_fn(hook_path, [], cwd=self.dirs["outside"], env=miss_env, stdin_bytes=dj_allow_in)
        self.assertEqual(r_sniff.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_sniff.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

        # 6. Env XXN_LOOP_GUARD_PROTOCOL=decision-json overridden by CLI --protocol exit-code
        env_proto = {**live_env, "XXN_LOOP_GUARD_PROTOCOL": "decision-json"}
        r_ov = run_fn(hook_path, ["--protocol", "exit-code"], cwd=self.dirs["outside"], env=env_proto, stdin_bytes=deny_in)
        self.assertEqual(r_ov.returncode, 2)
        self.assertEqual(r_ov.stdout, b"")

        # 7. Invalid XXN_LOOP_GUARD_PROTOCOL -> rc=2
        r_badp = run_fn(hook_path, ["--", "git status"], cwd=self.dirs["outside"],
                        env={**live_env, "XXN_LOOP_GUARD_PROTOCOL": "unknown-proto"})
        self.assertEqual(r_badp.returncode, 2)
        self.assertEqual(r_badp.stdout, b"")

    @unittest.skipIf(os.name == "nt", "POSIX shell tests run on macOS/Linux")
    def test_posix_wrapper_protocol_matrix_and_malformed_child_output(self) -> None:
        for name, shell_exe in self.posix_shells:
            with self.subTest(shell=name):
                self._run_wrapper_matrix(
                    lambda hp, args, **kw: run_posix_hook(shell_exe, hp, args, **kw),
                    POSIX_HOOK,
                    name,
                )

        # Malformed child outputs in decision-json mode MUST be discarded & replaced by fixed ASCII deny JSON
        shell_exe = self.posix_shells[0][1]
        bad_stubs = [
            ("extra_key", 'printf \'{"decision":"allow","extra":1}\\n\'\nexit 0'),
            ("two_lines", 'printf \'{"decision":"allow"}\\n{"decision":"allow"}\\n\'\nexit 0'),
            ("rc1_with_allow", 'printf \'{"decision":"allow"}\\n\'\nexit 1'),
            ("garbage_out", 'printf \'not json at all\\n\'\nexit 0'),
            ("empty_out", 'exit 0'),
            ("bad_escape_q", 'printf \'{"decision":"deny","reason":"bad\\\\q"}\\n\'\nexit 0'),
            ("bad_unicode", 'printf \'{"decision":"deny","reason":"bad\\\\u12zz"}\\n\'\nexit 0'),
            ("raw_ctrl_char", 'printf \'{"decision":"deny","reason":"bad\\007bell"}\\n\'\nexit 0'),
        ]
        for label, body in bad_stubs:
            with self.subTest(malformed_child=label):
                stub = self.root / f"bad-child-{label}"
                stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
                env = base_env(self.dirs["loop_home"], loop_bin=str(stub))
                r = run_posix_hook(shell_exe, POSIX_HOOK, ["--protocol", "decision-json", "--", "git status"],
                                   cwd=self.dirs["outside"], env=env)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(json.loads(decode_utf8(r.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

        # Formal Hook mode (--protocol exit-code / decision-json) MUST NOT fall back to Step 5 when uv fails
        unsynced = self.root / "unsynced-formal"
        (unsynced / "src" / "xxn_lite_loop" / "hooks").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", unsynced / "pyproject.toml")
        (unsynced / "src" / "xxn_lite_loop" / "cli.py").write_text("", encoding="utf-8")
        unsynced_hook = unsynced / "src" / "xxn_lite_loop" / "hooks" / "loop-guard.sh"
        shutil.copy2(POSIX_HOOK, unsynced_hook)
        unsynced_hook.chmod(unsynced_hook.stat().st_mode | stat.S_IXUSR)
        uv_dir = self.root / "uv-fail-formal"
        uv_dir.mkdir()
        uv_stub = uv_dir / "uv"
        uv_stub.write_text('#!/bin/sh\necho "uv failed" >&2\nexit 1\n', encoding="utf-8")
        uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)
        uv_env = base_env(self.dirs["loop_home"], extra={"PATH": f"{uv_dir}:/usr/bin:/bin"})

        r_uv_ec = run_posix_hook(shell_exe, unsynced_hook, ["--protocol", "exit-code", "--", "git status"],
                                 cwd=self.dirs["outside"], env=uv_env)
        self.assertEqual(r_uv_ec.returncode, 2)
        self.assertEqual(r_uv_ec.stdout, b"")

        r_uv_dj = run_posix_hook(shell_exe, unsynced_hook, ["--protocol", "decision-json", "--", "git status"],
                                 cwd=self.dirs["outside"], env=uv_env)
        self.assertEqual(r_uv_dj.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_uv_dj.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})

    @unittest.skipIf(os.name == "nt", "SIGALRM deadline runs on macOS/Linux")
    def test_c6_deadline_alarm_during_git_cleanup_still_kills_git(self) -> None:
        fake_git_dir = self.root / "cleanup-git-bin"
        fake_git_dir.mkdir()
        git_pid_file = self.root / "cleanup-git.pid"
        fake_git = fake_git_dir / "git"
        fake_git.write_text(f"#!/bin/sh\necho $$ > '{git_pid_file}'\nexec /bin/sleep 8\n", encoding="utf-8")
        fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)

        # git times out 0.5s before the alarm, and the alarm then lands before the delayed kill.
        real_kill = subprocess.Popen.kill

        def delayed_kill(proc: subprocess.Popen) -> None:
            time.sleep(1.0)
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
        self.assertLess(time.monotonic() - t0, 6, "guard waited for git to exit instead of killing it")
        self.assertTrue(_wait_pid_dead(int(git_pid_file.read_text(encoding="utf-8"))))

    @unittest.skipIf(os.name == "nt", "POSIX timeout tree reaping runs on macOS/Linux")
    def test_c6_posix_two_layer_timeout_and_zero_orphan_processes(self) -> None:
        shell_exe = self.posix_shells[0][1]

        # Layer 1: Python internal deadline fires before wrapper budget and terminates slow `git` child
        fake_git_dir = self.root / "slow-git-bin"
        fake_git_dir.mkdir()
        git_pid_file = self.root / "slow-git.pid"
        fake_git = fake_git_dir / "git"
        fake_git.write_text(
            f"#!/bin/sh\necho $$ > '{git_pid_file}'\nexec /bin/sleep 30\n",
            encoding="utf-8",
        )
        fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR)
        layer1_env = base_env(
            self.dirs["loop_home"],
            loop_bin=self.loop_exe,
            extra={
                "PATH": f"{fake_git_dir}:/usr/bin:/bin",
                "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "30",
                "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS": "0.35",
            },
        )
        t0 = time.monotonic()
        r_l1 = run_posix_hook(
            shell_exe,
            POSIX_HOOK,
            ["--protocol", "decision-json"],
            cwd=self.dirs["stage"],
            env=layer1_env,
            stdin_bytes=json.dumps({
                "hookEventName": "PreToolUse",
                "cwd": str(self.dirs["stage"]),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin"}},
            }).encode(),
        )
        elapsed_l1 = time.monotonic() - t0
        self.assertEqual(r_l1.returncode, 0)
        self.assertLess(elapsed_l1, 25, f"Layer-1 internal timeout should fire before the 30s wrapper: {elapsed_l1:.2f}s")
        l1_obj = json.loads(decode_utf8(r_l1.stdout))
        self.assertEqual(l1_obj["decision"], "deny")
        self.assertRegex(l1_obj["reason"], "guard (超过内部超时预算|内部截止时间)")
        if git_pid_file.is_file():
            git_pid = int(git_pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(git_pid), f"slow git child {git_pid} survived Layer-1 timeout")

        # Layer 2: Wrapper kills multi-level hanging tree (parent -> child -> grandchild ignoring SIGTERM)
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
        hang_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tree_py}"\n', encoding="utf-8")
        hang_stub.chmod(hang_stub.stat().st_mode | stat.S_IXUSR)
        layer2_env = base_env(
            self.dirs["loop_home"],
            loop_bin=str(hang_stub),
            extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "4", "TREE_DIR": str(pid_dir)},
        )
        t1 = time.monotonic()
        r_l2 = run_posix_hook(
            shell_exe,
            POSIX_HOOK,
            ["--protocol", "decision-json", "--", "git status"],
            cwd=self.dirs["outside"],
            env=layer2_env,
        )
        elapsed_l2 = time.monotonic() - t1
        self.assertEqual(r_l2.returncode, 0)
        self.assertLess(elapsed_l2, 12, f"Layer-2 wrapper timeout took too long: {elapsed_l2:.2f}s")
        self.assertEqual(json.loads(decode_utf8(r_l2.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
        for lvl in ("0", "1", "2"):
            pf = pid_dir / lvl
            self.assertTrue(pf.is_file(), f"level {lvl} did not start before timeout")
            pid = int(pf.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(pid), f"level {lvl} pid {pid} leaked after wrapper timeout")

        # Also verify exit-code mode timeout returns rc=2 with empty stdout
        r_l2_ec = run_posix_hook(
            shell_exe,
            POSIX_HOOK,
            ["--protocol", "exit-code", "--", "git status"],
            cwd=self.dirs["outside"],
            env={**layer2_env, "XXN_LOOP_GUARD_TIMEOUT_SECONDS": "1.2"},
        )
        self.assertEqual(r_l2_ec.returncode, 2)
        self.assertEqual(r_l2_ec.stdout, b"")

    def test_powershell_wrapper_protocol_matrix_and_timeout_reaping(self) -> None:
        if not self.ps_shells:
            self.skipTest("No PowerShell runtime available on this host")
        ps_name, ps_exe = self.ps_shells[0]
        self._run_wrapper_matrix(
            lambda hp, args, **kw: run_ps_hook(ps_exe, hp, args, **kw),
            PS_HOOK,
            ps_name,
        )

        # Layer-2 PowerShell wrapper timeout + grandchild process-tree reaping
        gc_pid_file = self.root / "ps-grandchild.pid"
        py_hang = self.root / "ps_hang_tree.py"
        py_hang.write_text(
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(gc_pid_file)!r}, 'w', encoding='utf-8').write(str(p.pid))\n"
            "p.wait()\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            stub = self.root / "hang-loop.cmd"
            stub.write_text(f'@echo off\r\n"{sys.executable}" "{py_hang}"\r\n', encoding="utf-8")
        else:
            stub = self.root / "hang-loop"
            stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_hang}"\n', encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

        to_env = base_env(
            self.dirs["loop_home"],
            loop_bin=str(stub),
            extra={"XXN_LOOP_GUARD_TIMEOUT_SECONDS": "1.2"},
        )
        r_to = run_ps_hook(
            ps_exe,
            PS_HOOK,
            ["--protocol", "decision-json", "--", "git status"],
            cwd=self.dirs["outside"],
            env=to_env,
        )
        self.assertEqual(r_to.returncode, 0)
        self.assertEqual(json.loads(decode_utf8(r_to.stdout)), {"decision": "deny", "reason": DECISION_JSON_FALLBACK_REASON})
        if gc_pid_file.is_file():
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_dead(gc_pid), f"PowerShell grandchild pid {gc_pid} leaked after timeout")


class TestDocsC7C9C12Contract(unittest.TestCase):
    """Verify C7 (decision-json missing-loop note), C9 (honest positioning), and C12 (Decision #18)."""

    def test_try_it_and_readme_guard_hook_guidance(self) -> None:
        try_it = (REPO_ROOT / "docs" / "try-it.md").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

        for label, text in (("docs/try-it.md", try_it), ("README.md", readme)):
            self.assertIn("--protocol exit-code", text, f"{label} missing --protocol exit-code")
            self.assertIn("--protocol decision-json", text, f"{label} missing --protocol decision-json")
            self.assertNotIn("封死", text, f"{label} must avoid exaggerated wording (C9)")

        # C7: decision-json missing-loop fail-closed behavior and mounting level guidance
        self.assertIn("fail-closed", try_it)
        self.assertIn("工作区", try_it)
        self.assertIn("-File", try_it)
        # C9: honest guard positioning
        self.assertIn("跑偏", try_it)
        # C12: strong host/model binding check
        self.assertEqual(check_no_host_or_model_binding(try_it, label="docs/try-it.md"), [])


if __name__ == "__main__":
    unittest.main()
