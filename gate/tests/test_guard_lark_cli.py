"""Full-role fail-closed `lark-cli` guard matrix tests (5.6 / 5.12)."""

from __future__ import annotations

import io
import json
import os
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

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402

ALL_ROLES_PLUS_NONE: tuple[str | None, ...] = (
    "搭档",
    "调度",
    "巡检",
    "跟进",
    "阶段",
    "修复",
    "复盘",
    "裁决",
    None,
)


class TestGuardLarkCliMatrix(unittest.TestCase):
    def test_mutating_lark_cli_blocked_for_all_roles_and_none(self) -> None:
        blocked_cmds: tuple[tuple[str, str], ...] = (
            ("posix", "lark-cli im +messages-send --as bot --chat-id c1 --text hi"),
            ("posix", "lark-cli --profile work --as bot im +messages-send --chat-id c1 --text hi"),
            ("posix", "lark-cli im +messages-reply --message-id m1 --text hi"),
            ("posix", "lark-cli im +messages-update --message-id m1 --text hi"),
            ("posix", "lark-cli im +messages-delete --message-id m1"),
            ("posix", "lark-cli im +chat-create --name demo"),
            ("posix", "lark-cli im +chat-update --chat-id c1 --name demo"),
            ("posix", "lark-cli im +chat-members-add --chat-id c1 --users u1"),
            ("posix", "lark-cli im +chat-members-delete --chat-id c1 --users u1"),
            ("posix", "lark-cli im messages create --chat-id c1 --text hi"),
            ("posix", "lark-cli im messages reply --message-id m1 --text hi"),
            ("posix", "lark-cli im chats create --name demo"),
            ("posix", "lark-cli im chats update --chat-id c1 --name demo"),
            ("posix", "lark-cli auth login"),
            ("posix", "lark-cli auth logout"),
            ("posix", "lark-cli auth revoke"),
            ("posix", "lark-cli api POST /open-apis/im/v1/messages --data '{}'"),
            ("posix", "lark-cli api PUT /open-apis/im/v1/chats/c1"),
            ("posix", "lark-cli api DELETE /open-apis/im/v1/messages/m1"),
            ("posix", "lark-cli api GET /open-apis/im/v1/chats -X POST"),
            ("posix", "lark-cli api GET /open-apis/im/v1/chats -d '{}'"),
            ("posix", "lark-cli api GET /open-apis/im/v1/chats --body '{}'"),
            ("posix", "lark-cli im +messages-list --chat-id c1 -o /tmp/out.json"),
            ("posix", "lark-cli im +messages-list --chat-id c1 --output=/tmp/out.json"),
            ("posix", "lark-cli im +messages-list --chat-id c1 --output-file /tmp/out.json"),
            ("posix", "lark-cli docs +create --title demo"),
            ("posix", "lark-cli skills install demo"),
            ("posix", "env FOO=1 lark-cli im +messages-send --chat-id c1 --text hi"),
            ("posix", "rtk lark-cli im +messages-send --chat-id c1 --text hi"),
            ("posix", "sudo lark-cli im +chat-create --name demo"),
            ("posix", 'bash -c "lark-cli im +messages-send --chat-id c1 --text hi"'),
            ("posix", 'sh -c "lark-cli api POST /open-apis/im/v1/messages"'),
            ("posix", 'echo "$(lark-cli im +messages-send --chat-id c1 --text hi)"'),
            ("posix", "git status && lark-cli im +messages-send --chat-id c1 --text hi"),
            ("powershell", 'pwsh -Command "lark-cli.exe im +messages-send --chat-id c1 --text hi"'),
            ("cmd", 'cmd /c "lark-cli.exe im +chat-create --name demo"'),
        )
        for role in ALL_ROLES_PLUS_NONE:
            for shell, cmd in blocked_cmds:
                with self.subTest(role=role, shell=shell, cmd=cmd):
                    ok, reason, hint = evaluate_guard_command(cmd, role=role, shell=shell)
                    self.assertFalse(ok, f"Expected block for role={role!r} cmd={cmd!r}, got ok=True")
                    self.assertIn("lark-cli", reason)
                    self.assertIn("loop follow send --expected-sha256", hint)

    def test_readonly_lark_cli_allowed_for_all_roles_and_none(self) -> None:
        allowed_cmds: tuple[tuple[str, str], ...] = (
            ("posix", "lark-cli"),
            ("posix", "lark-cli --help"),
            ("posix", "lark-cli -h"),
            ("posix", "lark-cli --version"),
            ("posix", "lark-cli -v"),
            ("posix", "lark-cli help"),
            ("posix", "lark-cli version"),
            ("posix", "lark-cli skills"),
            ("posix", "lark-cli skills list"),
            ("posix", "lark-cli auth status"),
            ("posix", "lark-cli --profile work --format json auth status"),
            ("posix", "lark-cli im +chat-list"),
            ("posix", "lark-cli --as bot im +chat-info --chat-id c1"),
            ("posix", "lark-cli im +chat-members-list --chat-id c1"),
            ("posix", "lark-cli im +chat-search --query demo"),
            ("posix", "lark-cli im --as bot +messages-list --chat-id c1 --format json"),
            ("posix", "lark-cli im +messages-get --message-id m1"),
            ("posix", "lark-cli im +messages-search --query demo"),
            ("posix", "lark-cli im chats list"),
            ("posix", "lark-cli im chats get --chat-id c1"),
            ("posix", "lark-cli im messages list --chat-id c1"),
            ("posix", "lark-cli im messages get --message-id m1"),
            ("posix", "lark-cli contact +user-get --user-id u1"),
            ("posix", "lark-cli contact +user-search --query alice"),
            ("posix", "lark-cli contact users get --user-id u1"),
            ("posix", "lark-cli api GET /open-apis/im/v1/chats"),
            ("posix", 'env FOO=1 lark-cli --as bot im +messages-list --chat-id c1'),
            ("posix", 'bash -c "lark-cli auth status && lark-cli im +chat-list"'),
            ("powershell", 'pwsh -Command "lark-cli.exe im +messages-list --chat-id c1"'),
            ("cmd", 'cmd /c "lark-cli.exe auth status"'),
        )
        for role in ALL_ROLES_PLUS_NONE:
            for shell, cmd in allowed_cmds:
                with self.subTest(role=role, shell=shell, cmd=cmd):
                    ok, reason, hint = evaluate_guard_command(cmd, role=role, shell=shell)
                    self.assertTrue(ok, f"Expected allow for role={role!r} cmd={cmd!r}, blocked: {reason} ({hint})")

    def test_cli_guard_rc2_inside_loop_home_and_e7_outside_loop_home_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            outside = root / "regular-workspace"
            outside.mkdir(parents=True)

            role_dirs = {
                "搭档": home / "roles" / "搭档",
                "调度": home / "roles" / "调度",
                "巡检": home / "roles" / "巡检",
                "跟进": home / "work" / "o+r-1" / "跟进#1" / "o+r",
                "阶段": home / "work" / "o+r-1" / "3.1#1" / "o+r",
                "修复": home / "work" / "o+r-1" / "3.修-B1#1" / "o+r",
                "复盘": home / "work" / "o+r-1" / "6#1" / "o+r",
                "裁决": home / "work" / "o+r-1" / "裁决+3.1#1#1" / "o+r",
                None: home / "unknown-subdir",
            }
            for d in role_dirs.values():
                d.mkdir(parents=True, exist_ok=True)

            def _run_guard(cwd: Path, cmd: str) -> tuple[int, dict[str, object], str]:
                out_buf, err_buf = io.StringIO(), io.StringIO()
                prev = os.getcwd()
                try:
                    os.chdir(cwd)
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                        with redirect_stdout(out_buf), redirect_stderr(err_buf):
                            rc = loop_mod.main(["guard", "--shell", "posix", "--", cmd])
                finally:
                    os.chdir(prev)
                return rc, json.loads(out_buf.getvalue()), err_buf.getvalue()

            # Inside Loop home: ALL 8 roles + None blocked with rc=2 on write, allowed with rc=0 on read-only
            for role, rdir in role_dirs.items():
                with self.subTest(inside_role=role):
                    rc_w, data_w, err_w = _run_guard(rdir, "lark-cli im +messages-send --chat-id c1 --text hi")
                    self.assertEqual(rc_w, 2, f"role={role} expected rc=2, got {rc_w}: {data_w}")
                    self.assertFalse(data_w["allowed"])
                    self.assertEqual(data_w["role"], role)
                    self.assertIn("GUARD BLOCKED", err_w)

                    rc_r, data_r, _ = _run_guard(rdir, "lark-cli im +messages-list --chat-id c1")
                    self.assertEqual(rc_r, 0, f"role={role} expected rc=0 on readonly, got {rc_r}: {data_r}")
                    self.assertTrue(data_r["allowed"])

            # E7: Outside Loop home -> 100% allowed even for `lark-cli im +messages-send`
            rc_out, data_out, err_out = _run_guard(outside, "lark-cli im +messages-send --chat-id c1 --text hi")
            self.assertEqual(rc_out, 0, err_out)
            self.assertTrue(data_out["allowed"])
            self.assertTrue(data_out["outside_loop_home"])


if __name__ == "__main__":
    unittest.main()
