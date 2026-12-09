"""PR 2D regression tests for all 4 real defect classes from Issue #7 acceptance testing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.hooks_e2e_helpers import (  # noqa: E402
    POSIX_HOOK,
    available_posix_shells,
    base_env,
    resolve_loop_exe,
    run_posix_hook,
    setup_workspace_dirs,
)
from xxn_lite_loop.doctor import _default_tool_probe, check_write_host_yaml_permission  # noqa: E402
from xxn_lite_loop.guard import GitContext, evaluate_guard_command, resolve_guard_scope  # noqa: E402
from xxn_lite_loop.guard_follow import find_write_redirection  # noqa: E402
from xxn_lite_loop.guard_shell import _split_shell_segments, extract_command_substitutions  # noqa: E402
from xxn_lite_loop.paths import active_loop_home  # noqa: E402
from xxn_lite_loop.schema import ValidationError  # noqa: E402
from xxn_lite_loop.write_ops import _require_workdir_ctx  # noqa: E402


def _static_resolver(ctx: GitContext):
    def _resolver(repo_dir: str | None, explicit_git_dir: str | None = None, remote_hint: str | None = None) -> GitContext:
        return ctx

    return _resolver


def _run_loop_cli(args: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "xxn_lite_loop", *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class TestDefect1EmptyLoopHomeWithExplicitSessionRoot(unittest.TestCase):
    """Defect 1: XXN_LOOP_HOME='' + explicit session root must fail-closed across guard, doctor, and write_ops."""

    def test_guard_doctor_write_ops_fail_closed_on_empty_loop_home_with_session_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            loop_home = root / "loop-home"
            stage_dir = loop_home / "work" / "o+r-1" / "1#1" / "o+r"
            outside_dir = root / "outside"
            fake_home.mkdir()
            stage_dir.mkdir(parents=True)
            outside_dir.mkdir()

            base_env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "PYTHONPATH": str(SRC_DIR),
                "XXN_LOOP_HOME": "",
                "XXN_LOOP_SESSION_ROOT": str(stage_dir),
            }

            # 1. resolve_guard_scope raises ValueError for env / arg / stdin explicit session root
            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(cwd=str(outside_dir), env={"XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)})
            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(cwd=str(outside_dir), arg_session_root=str(stage_dir), env={"XXN_LOOP_HOME": ""})
            with self.assertRaisesRegex(ValueError, "XXN_LOOP_HOME"):
                resolve_guard_scope(
                    cwd=str(outside_dir),
                    stdin_session_root=str(stage_dir),
                    stdin_has_session_root=True,
                    env={"XXN_LOOP_HOME": ""},
                )

            # 2. Real CLI repro: loop guard returns rc=2 fail-closed (NOT outside_loop_home=true / rc=0)
            res_guard = _run_loop_cli(["guard", "--", "git push origin main"], cwd=outside_dir, env=base_env)
            self.assertEqual(res_guard.returncode, 2, f"stdout={res_guard.stdout!r}\nstderr={res_guard.stderr!r}")
            self.assertIn("ERROR:", res_guard.stderr)
            self.assertIn("XXN_LOOP_HOME", res_guard.stderr)

            # Also via --session-root and --stdin-json without env XXN_LOOP_SESSION_ROOT
            env_no_sr = {k: v for k, v in base_env.items() if k != "XXN_LOOP_SESSION_ROOT"}
            res_arg = _run_loop_cli(
                ["guard", "--session-root", str(stage_dir), "--", "git push origin main"],
                cwd=outside_dir,
                env=env_no_sr,
            )
            self.assertEqual(res_arg.returncode, 2, f"stdout={res_arg.stdout!r}\nstderr={res_arg.stderr!r}")
            res_stdin = _run_loop_cli(
                ["guard", "--stdin-json"],
                cwd=outside_dir,
                env=env_no_sr,
                stdin_text=json.dumps({"command": "git push origin main", "session_root": str(stage_dir)}),
            )
            self.assertEqual(res_stdin.returncode, 2, f"stdout={res_stdin.stdout!r}\nstderr={res_stdin.stderr!r}")

            # 3. doctor --write-host-yaml fails closed and does NOT write ~/.xxn-loop/host.yaml
            with self.assertRaisesRegex(ValidationError, "XXN_LOOP_HOME"):
                check_write_host_yaml_permission(
                    cwd=str(outside_dir),
                    env={"XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                )
            res_doc = _run_loop_cli(["doctor", "--write-host-yaml"], cwd=outside_dir, env=base_env)
            self.assertEqual(res_doc.returncode, 1, f"stdout={res_doc.stdout!r}\nstderr={res_doc.stderr!r}")
            self.assertIn("XXN_LOOP_HOME", res_doc.stderr)
            self.assertFalse((fake_home / ".xxn-loop" / "host.yaml").exists())

            # 4. write_ops._require_workdir_ctx fails closed even if cwd is inside default ~/.xxn-loop/roles/搭档
            default_partner = fake_home / ".xxn-loop" / "roles" / "搭档"
            default_partner.mkdir(parents=True)
            with mock.patch.dict(
                os.environ,
                {"HOME": str(fake_home), "XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                clear=False,
            ):
                with self.assertRaisesRegex(ValidationError, "XXN_LOOP_HOME"):
                    _require_workdir_ctx(str(default_partner))

            # 5. Preserved contracts:
            # (a) XXN_LOOP_HOME="" without explicit session root still falls back to ~/.xxn-loop
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XXN_LOOP_HOME": ""}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                self.assertTrue(active_loop_home().endswith(".xxn-loop"))
                scope_fallback = resolve_guard_scope(cwd=str(outside_dir))
                self.assertTrue(scope_fallback.outside_loop_home)
            # (b) Normal XXN_LOOP_HOME with stdin.session_root=outside_dir still allows outside_loop_home
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                scope_out = resolve_guard_scope(
                    cwd=str(stage_dir),
                    stdin_session_root=str(outside_dir),
                    stdin_has_session_root=True,
                )
                self.assertTrue(scope_out.outside_loop_home)


class TestDefect2GuardWrappersAliasesAndGitConfig(unittest.TestCase):
    """Defect 2: command substitutions, xargs unwrapping, git aliases, and working-session git config writes."""

    def setUp(self) -> None:
        self.safe_ctx = _static_resolver(
            GitContext(is_git_repo=True, current_branch="loopwork/team+api-1-1", remote="origin")
        )

    def test_2a_extract_command_substitutions_and_guard_blocking(self) -> None:
        self.assertEqual(extract_command_substitutions("echo '$(git push origin main)'", "posix"), [])
        self.assertEqual(extract_command_substitutions("echo '$(git push origin main)'", "powershell"), [])
        self.assertEqual(extract_command_substitutions("echo '`git push origin main`'", "posix"), [])
        self.assertEqual(extract_command_substitutions('echo "\\$(git push origin main)"', "posix"), [])
        self.assertEqual(extract_command_substitutions("echo $((1 + 2))", "posix"), [])
        self.assertEqual(extract_command_substitutions("echo $(( $(git push origin main) + 1 ))", "posix"), ["git push origin main"])
        self.assertEqual(extract_command_substitutions('printf "%s" "$(git push origin main)"', "posix"), ["git push origin main"])
        self.assertEqual(extract_command_substitutions("echo `git push origin main`", "posix"), ["git push origin main"])
        self.assertEqual(extract_command_substitutions("echo `git push origin main`", "powershell"), [])

        blocked_cmds = [
            ('printf "%s" "$(git push origin main)"', "auto"),
            ("echo `git push origin main`", "auto"),
            ("echo $(echo hi; git push origin main)", "auto"),
            ("echo `echo hi; git push origin main`", "auto"),
            ('echo "$(echo "$(git push origin main)")"', "auto"),
            ("echo $(( $(git push origin main) + 1 ))", "auto"),
            ("echo $((git push origin main); echo ok)", "auto"),
            ('Write-Output "$(git push origin main)"', "powershell"),
        ]
        for cmd, sh in blocked_cmds:
            with self.subTest(blocked=cmd, shell=sh):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", shell=sh, git_context_resolver=self.safe_ctx)
                self.assertFalse(ok, f"Must block {cmd!r}, got ok={ok}, reason={reason}")

        allowed_cmds = [
            ("echo '$(git push origin main)'", "auto"),
            ("echo '`git push origin main`'", "auto"),
            ('echo "\\$(git push origin main)"', "auto"),
            ("echo $((1 + 2))", "auto"),
            ('printf "%s" "$(git status)"', "auto"),
            ("echo '$(git push origin main)'", "powershell"),
        ]
        for cmd, sh in allowed_cmds:
            with self.subTest(allowed=cmd, shell=sh):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", shell=sh, git_context_resolver=self.safe_ctx)
                self.assertTrue(ok, f"Must allow {cmd!r}, got reason={reason}")

    def test_2b_xargs_unwrapping(self) -> None:
        blocked = [
            "printf x | xargs -I{} git push origin main",
            "printf x | xargs -I {} git push origin main",
            "printf x | xargs -0 -n 1 sh -c 'git push origin main'",
            "printf x | xargs -0n1 -P4 --no-run-if-empty git push --force origin loopwork/a",
            "printf x | xargs --replace={} --max-args=1 --max-procs 2 -- git push origin main",
            "printf x | xargs -a list.txt -d '\\n' -E EOF -L 1 -s 1024 -J {} -R 1 -S 255 gh pr merge 1",
            "printf x | xargs --arg-file=list.txt --delimiter=x --eof=EOF --max-lines=1 --max-chars=1024 --process-slot-var=SLOT git push origin main",
        ]
        for cmd in blocked:
            with self.subTest(blocked=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", git_context_resolver=self.safe_ctx)
                self.assertFalse(ok, f"Must block {cmd!r}, got reason={reason}")

        allowed = [
            "printf a | xargs echo",
            "printf a | xargs -0 -r -t -p -x -o echo",
            "printf a | xargs --null --no-run-if-empty --verbose --interactive --exit --open-tty echo",
            "printf a | xargs",
            "printf a | xargs -I{} git status",
        ]
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", git_context_resolver=self.safe_ctx)
                self.assertTrue(ok, f"Must allow {cmd!r}, got reason={reason}")

    def test_2c_git_aliases_inline_and_env(self) -> None:
        blocked_cases = [
            ("阶段", "git -c alias.ship='!git push origin main' ship"),
            ("阶段", "git -c alias.ship='   !git push origin main' ship"),
            ("阶段", "git -c alias.ship='!echo hi' status"),
            ("跟进", "git -c alias.ship='!touch /tmp/x' ship"),
            ("阶段", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.ship GIT_CONFIG_VALUE_0='!git push origin main' git ship"),
            ("阶段", "GIT_CONFIG_KEY_0=alias.ship GIT_CONFIG_VALUE_0='!git push origin main' git ship"),
            ("阶段", "GIT_CONFIG_PARAMETERS=\"'alias.ship=!git push origin main'\" git ship"),
            ("阶段", "git -c alias.ship='push origin main' ship"),
            ("阶段", "git -c alias.p='push origin' p main"),
            ("阶段", "git -c alias.p='push --force' p origin loopwork/a"),
            ("阶段", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p GIT_CONFIG_VALUE_0='push origin main' git p"),
            ("阶段", "GIT_CONFIG_PARAMETERS=\"'alias.p=push origin main'\" git p"),
            ("阶段", "git -c alias.a='b main' -c alias.b='push origin' a"),
            ("阶段", "git -c alias.loop='loop' loop"),
            ("阶段", "git -c alias.push='status' push origin main"),
            ("跟进", "git -c alias.cm='commit -m hi' cm"),
        ]
        for role, cmd in blocked_cases:
            with self.subTest(role=role, blocked=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role=role, git_context_resolver=self.safe_ctx)
                self.assertFalse(ok, f"Must block ({role}) {cmd!r}, got reason={reason}")

        allowed_cases = [
            ("阶段", "git -c alias.st='status' st"),
            ("跟进", "git -c alias.st='status' st"),
            ("阶段", "git -c alias.ship='push origin HEAD:loopwork/ok' ship"),
        ]
        for role, cmd in allowed_cases:
            with self.subTest(role=role, allowed=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role=role, git_context_resolver=self.safe_ctx)
                self.assertTrue(ok, f"Must allow ({role}) {cmd!r}, got reason={reason}")

    def test_2d_working_session_git_config_write_protection(self) -> None:
        blocked_cmds = [
            "git config --global user.name evil",
            "git config --system user.name evil",
            "git config -f /tmp/x user.name evil",
            "git config -f/tmp/x user.name evil",
            "git config --file /tmp/x user.name evil",
            "git config --file=/tmp/x user.name evil",
            "git config core.hooksPath /tmp/nohooks",
            "git config CORE.HOOKSPATH /tmp/nohooks",
            "git config core.sshCommand 'ssh -o ProxyCommand=evil'",
            "git config core.fsmonitor /tmp/evil",
            "git config alias.ship '!git push origin main'",
            "git config include.path /tmp/evil",
            "git config includeIf.gitdir:/tmp/.path /tmp/evil",
            "git config remote.origin.push HEAD:main",
            "git config remote.origin.mirror true",
            "git config push.default matching",
            "git config push.followTags true",
            "git config set core.hooksPath /tmp/nohooks",
            "git config --add remote.origin.push HEAD:main",
            "git config --unset push.followTags",
            "git config --type bool push.followTags true",
        ]
        for role in ("阶段", "修复", "复盘", "裁决"):
            for cmd in blocked_cmds:
                with self.subTest(role=role, blocked=cmd):
                    ok, reason, _ = evaluate_guard_command(cmd, role=role, git_context_resolver=self.safe_ctx)
                    self.assertFalse(ok, f"Must block ({role}) {cmd!r}, got reason={reason}")

        allowed_cmds = [
            "git config --get user.name",
            "git config --get core.hooksPath",
            "git config --global --get user.name",
            "git config -f /tmp/x --list",
            "git config --list",
            "git config user.name 'Alice'",
            "git config --local user.email 'alice@example.com'",
        ]
        for role in ("阶段", "修复", "复盘", "裁决"):
            for cmd in allowed_cmds:
                with self.subTest(role=role, allowed=cmd):
                    ok, reason, _ = evaluate_guard_command(cmd, role=role, git_context_resolver=self.safe_ctx)
                    self.assertTrue(ok, f"Must allow ({role}) {cmd!r}, got reason={reason}")


class TestDefect3FollowSessionReadonlyFilesystemAndRedirects(unittest.TestCase):
    """Defect 3: 跟进 session must block shell output redirections and filesystem write commands while allowing read-only inspection."""

    def test_follow_redirections_blocked_and_safe_sinks_allowed(self) -> None:
        blocked = [
            ("echo hi > out.txt", "auto"),
            ("echo hi >> out.txt", "auto"),
            ("echo hi >| out.txt", "auto"),
            ("echo hi <> out.txt", "auto"),
            ("echo hi &> out.txt", "auto"),
            ("echo hi &>> out.txt", "auto"),
            ("echo hi 1> out.txt", "auto"),
            ("echo hi 2> err.txt", "auto"),
            ("echo hi >& out.txt", "auto"),
            ("echo hi &> 1", "auto"),
            ("echo $(echo hi > out.txt)", "auto"),
            ("sh -c 'echo hi > out.txt'", "auto"),
            ("git status > /dev/null > leak.txt", "auto"),
        ]
        for cmd, sh in blocked:
            with self.subTest(blocked=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=sh)
                self.assertFalse(ok, f"Follow must block {cmd!r}, got reason={reason}")

        allowed = [
            ("git status > /dev/null", "auto"),
            ("git status 2>/dev/null", "auto"),
            ("git status 1> /dev/null 2>&1", "auto"),
            ("printf ok >| /dev/null", "posix"),
            ("git status >| /dev/null", "posix"),
            ("git status # a > b", "posix"),
            ("cat <<'EOF'\na > b\nEOF", "posix"),
            ("cat <<EOF\na > b\nEOF", "posix"),
            ('cat <<""\ntext > note\n\n', "posix"),
            ("cat <<''\ntext > note\n\n", "posix"),
            ("cat <<'EOF' \\\n| tr a-z A-Z\nhello > world\nEOF", "posix"),
            ("git log 2>&1 | head -n 5", "auto"),
            ("echo hi >&2", "auto"),
            ("echo hi 2>&-", "auto"),
            ("git status > NUL", "cmd"),
            ("git status 2>NUL", "powershell"),
            ("git status > $null", "powershell"),
            ("echo 'a > b'", "auto"),
            ('echo "a > b"', "auto"),
            ("grep 'foo > bar' README.md", "auto"),
            ('loop record follow --issue a/b#1 --summary "a > b"', "auto"),
            ("cat < README.md", "auto"),
        ]
        for cmd, sh in allowed:
            with self.subTest(allowed=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=sh)
                self.assertTrue(ok, f"Follow must allow {cmd!r}, got reason={reason}")

        # POSIX treats `NUL` as a regular filename (must block); unquoted heredoc with `$(...)` must block
        for cmd, sh in [
            ("git status > NUL", "posix"),
            ("git status 2>NUL", "posix"),
            ("cat <<EOF\n$(git push origin main)\nEOF", "posix"),
            ("cat <<EOF\n'$(git push origin main)'\nEOF", "posix"),
            ("cat <<'EOF' \\\n| tee out.txt\nhello\nEOF", "posix"),
            ("echo \\ # ; git push origin main", "posix"),
        ]:
            with self.subTest(posix_blocked=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=sh)
                self.assertFalse(ok, f"Follow must block {cmd!r} under {sh}, got reason={reason}")

    def test_follow_filesystem_write_commands_blocked_and_readonly_allowed(self) -> None:
        blocked_fs_cmds = [
            "touch acceptance-follow-marker",
            "rm -f a.txt",
            "rmdir empty_dir",
            "mv a b",
            "cp a b",
            "mkdir newdir",
            "chmod +x run.sh",
            "chown root a",
            "chgrp staff a",
            "ln -s a b",
            "dd if=/dev/zero of=out bs=1 count=1",
            "truncate -s 0 a.txt",
            "echo hi | tee out.txt",
            "install -m 755 a b",
            "patch -p1 < fix.diff",
            "mktemp",
            "Set-Content -Path a.txt -Value hi",
            "Add-Content a.txt hi",
            "echo hi | Out-File a.txt",
            "New-Item -ItemType File a.txt",
            "Remove-Item a.txt",
            "Move-Item a.txt b.txt",
            "Copy-Item a.txt b.txt",
            "Clear-Content a.txt",
            "Rename-Item a.txt b.txt",
            "sed -i 's/a/b/' file.txt",
            "sed -i.bak 's/a/b/' file.txt",
            "sed -ni 's/a/b/p' file.txt",
            "sed --in-place 's/a/b/' file.txt",
            "sed --in-place=.bak 's/a/b/' file.txt",
            "perl -i -pe 's/a/b/' file.txt",
            "perl -pi -e 's/a/b/' file.txt",
            "perl -i.bak -pe 's/a/b/' file.txt",
            "perl --in-place -pe 's/a/b/' file.txt",
            "perl -0 -i -pe 's/a/b/' file.txt",
            "perl -0777i -pe 's/a/b/' file.txt",
            "patch --dry-run -o out.txt -p0 < fix.diff",
            "patch --dry-run -r rej.txt -p0 < fix.diff",
            "env touch wrapped.txt",
            "printf x | xargs rm",
            "printf x | xargs --replace git push origin main",
            "printf x | xargs --eof git push origin main",
            "printf x | xargs -e git push origin main",
            "echo $(touch sub.txt)",
        ]
        for cmd in blocked_fs_cmds:
            with self.subTest(blocked=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertFalse(ok, f"Follow must block {cmd!r}, got reason={reason}")

        allowed_ro_cmds = [
            "ls -la",
            "cat README.md",
            "head -n 20 README.md",
            "tail -n 20 README.md",
            "rg pattern src/",
            "grep -rn pattern src/",
            "wc -l README.md",
            "diff a.txt b.txt",
            "echo hello",
            "printf '%s\\n' hello",
            "patch --dry-run -p0 < fix.diff",
            "patch --check -p1 < fix.diff",
            "patch -C -p1 < fix.diff",
            "patch --dry-run -r /dev/null -p1 < fix.diff",
            "sed -n '1,10p' file.txt",
            "sed -e 's/foo/bar/i' file.txt",
            "perl -e 'print 1'",
            "perl -0777 -pe 's/a/b/i' file.txt",
            "perl -I/tmp/dir -e 'print 1'",
            "perl -pe 's/a/b/i' file.txt",
            "git log -n 5",
            "git diff HEAD~1",
            "git show HEAD",
            "git status",
            "gh pr view 1",
            "glab mr list",
            "curl -s https://example.com",
            "loop status",
            "loop where",
            "loop doctor",
            "loop record follow --issue a/b#1 --summary ok",
        ]
        for cmd in allowed_ro_cmds:
            with self.subTest(allowed=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertTrue(ok, f"Follow must allow {cmd!r}, got reason={reason}")

        # Working session (阶段) must still allow normal filesystem writes & redirects
        for cmd in ("touch marker.txt", "echo hi > out.txt", "sed -i 's/a/b/' file.txt"):
            with self.subTest(stage_allowed=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertTrue(ok, f"Stage must still allow {cmd!r}, got reason={reason}")

    def test_r1_regressions_git_config_reads_edits_env_alias_precedence_and_xargs_optional_opts(self) -> None:
        # 1. Implicit single-key git config reads allowed in both 阶段 and 跟进
        for role in ("阶段", "跟进"):
            for cmd in (
                "git config --global user.name",
                "git config --file /tmp/ext.gitconfig user.name",
                "git config -f /tmp/ext.gitconfig user.email",
                "git config --system core.editor",
            ):
                with self.subTest(ro_cfg=cmd, role=role):
                    ok, reason, _ = evaluate_guard_command(cmd, role=role)
                    self.assertTrue(ok, f"{role} must allow read-only {cmd!r}, got reason={reason}")

        # 2. Interactive git config edit, abbreviated write flags, & GIT_CONFIG env external write blocked
        for cmd in (
            "git config -e",
            "git config --edit",
            "git config --local --edit",
            "git config edit",
            "git config --global --unset-al user.name",
            "git config --unset-al core.hooksPath",
            "git config --remove-sec alias",
            "env GIT_CONFIG=/tmp/ext.gitconfig git config user.name evil",
            "env 'GIT_CONFIG= ' git config user.name evil",
        ):
            with self.subTest(blocked_cfg=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertFalse(ok, f"Stage must block {cmd!r}, got reason={reason}")

        for cmd in ("git config --unset-al user.name", "git config --remove-sec user"):
            with self.subTest(follow_blocked_abbrev=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertFalse(ok, f"Follow must block abbreviated write {cmd!r}, got reason={reason}")

        # Guard allows `--local` benign key when GIT_CONFIG is absent or guarded separately
        ok_loc, reason_loc, _ = evaluate_guard_command(
            "git config --local user.name dev",
            role="阶段",
        )
        self.assertTrue(ok_loc, f"Explicit --local benign write should be allowed: {reason_loc}")

        # 3. Git alias precedence: GIT_CONFIG_PARAMETERS overrides GIT_CONFIG_KEY_* (matching native Git)
        ok_ro_wins, reason_ro, _ = evaluate_guard_command(
            "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.st GIT_CONFIG_VALUE_0='commit -m bad' "
            "GIT_CONFIG_PARAMETERS=\"'alias.st=status --short'\" git st",
            role="跟进",
        )
        self.assertTrue(ok_ro_wins, f"GIT_CONFIG_PARAMETERS read-only alias must win: {reason_ro}")

        ok_wr_wins, reason_wr, _ = evaluate_guard_command(
            "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.st GIT_CONFIG_VALUE_0='status --short' "
            "GIT_CONFIG_PARAMETERS=\"'alias.st=push origin main'\" git st",
            role="阶段",
        )
        self.assertFalse(ok_wr_wins, f"GIT_CONFIG_PARAMETERS dangerous push alias must win: {reason_wr}")

        # 4. GNU xargs optional-value flags (--replace / --eof / -e) must NOT swallow the executable name
        for cmd in (
            "printf x | xargs --replace git push origin main",
            "printf x | xargs --eof git push origin main",
            "printf x | xargs -e git push origin main",
        ):
            with self.subTest(xargs_opt=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertFalse(ok, f"Stage must block {cmd!r}, got reason={reason}")


class TestR4GuardRegressions(unittest.TestCase):
    def test_line_continuations_follow_shell_and_backslash_parity(self) -> None:
        windows = "Write-Output C:\\"
        for shell in ("powershell", "cmd", "auto"):
            with self.subTest(shell=shell):
                self.assertEqual(_split_shell_segments(windows + "\nGet-Location", shell), [windows, "Get-Location"])

        even = "printf 'a'" + "\\" * 2
        self.assertEqual(_split_shell_segments(even + "\nprintf 'b'", "posix"), [even, "printf 'b'"])
        self.assertEqual(_split_shell_segments(even + "\\\nb", "posix"), [even + "b"])
        quoted = 'printf "a'
        self.assertEqual(_split_shell_segments(quoted + '\\\nb"', "posix"), [quoted + 'b"'])
        double_backslash = quoted + "\\" * 2 + '\nb"'
        self.assertEqual(_split_shell_segments(double_backslash, "posix"), [double_backslash])

        pipeline = "cat <<'EOF' \\\n| tr a-z A-Z\nhello > world\nEOF"
        self.assertEqual(_split_shell_segments(pipeline, "posix"), ["cat <<'EOF'", "tr a-z A-Z"])
        self.assertTrue(evaluate_guard_command(pipeline, "跟进", shell="posix")[0])

    def test_comment_boundaries_respect_escaped_and_quoted_characters(self) -> None:
        for command in (
            "git status # | tee out",
            "git status # `printf x; tee out`\ngit status",
            "echo \\\n# | tee out",
            r"echo \\ # a > b",
        ):
            with self.subTest(allowed=command):
                self.assertTrue(evaluate_guard_command(command, "跟进", shell="posix")[0])
        for command in (
            r"echo \ # a > b",
            "echo ' #' > b",
            "echo a\\\n# b > c",
            "echo `printf x; tee out`",
        ):
            with self.subTest(blocked=command):
                self.assertFalse(evaluate_guard_command(command, "跟进", shell="posix")[0])
        self.assertFalse(evaluate_guard_command("git status # | tee out", "跟进", shell="cmd")[0])
        self.assertIsNone(find_write_redirection(r"echo \\ # a > b", "posix"))
        self.assertEqual(find_write_redirection(r"echo \ # a > b", "posix"), "> b")

    def test_cli_shell_text_and_argv_are_evaluated_by_input_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"])
            for shell, role, parts, rc in (
                ("powershell", "stage", ["Write-Output C:\\\nGet-Location"], 0),
                ("powershell", "stage", ["Write-Output C:\\\ngit push origin main"], 2),
                ("cmd", "stage", ["echo C:\\\ngit push origin main"], 2),
                ("auto", "stage", ["echo C:\\\ngit push origin main"], 2),
                ("posix", "stage", ["git status # don't\ngit push origin main"], 2),
                ("posix", "stage", [r"echo \ # ; git push origin main"], 2),
                ("posix", "follow", ["cat <<'EOF' \\\n| tee out.txt\nhello\nEOF"], 2),
                ("posix", "stage", ["git commit -m Fixes #9"], 0),
                ("auto", "stage", ["git", "commit", "-m", "Fixes #9"], 2),
                ("powershell", "stage", ["git", "commit", "-m", "Fixes #9"], 2),
                ("posix", "follow", ["echo", "a > b # don't split"], 0),
            ):
                with self.subTest(shell=shell, role=role, command=parts):
                    result = _run_loop_cli(["guard", "--shell", shell, "--", *parts], cwd=dirs[role], env=env)
                    self.assertEqual(result.returncode, rc, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["allowed"], rc == 0)

    def test_cmd_direct_backticks_do_not_swallow_segments_or_redirections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"])
            res_push = _run_loop_cli(
                ["guard", "--shell", "cmd", "--", 'echo "`a" && git push origin main && echo "b`"'],
                cwd=dirs["stage"],
                env=env,
            )
            self.assertEqual(res_push.returncode, 2, res_push.stderr)
            self.assertFalse(json.loads(res_push.stdout)["allowed"])

            res_redir = _run_loop_cli(
                ["guard", "--shell", "cmd", "--", "echo `a > out.txt `"],
                cwd=dirs["follow"],
                env=env,
            )
            self.assertEqual(res_redir.returncode, 2, res_redir.stderr)
            self.assertFalse(json.loads(res_redir.stdout)["allowed"])

            self.assertEqual(
                extract_command_substitutions('echo "`git push origin main`"', "cmd"),
                [],
            )

    def test_shell_dialect_table_and_unclosed_syntax_fail_closed(self) -> None:
        from xxn_lite_loop.guard_shell import SHELL_DIALECTS, get_shell_dialect

        self.assertEqual(set(SHELL_DIALECTS), {"posix", "powershell", "cmd", "auto"})
        self.assertFalse(get_shell_dialect("cmd").backslash_escape)
        self.assertFalse(get_shell_dialect("cmd").backtick_subst)
        self.assertTrue(get_shell_dialect("cmd").caret_escape)
        self.assertTrue(get_shell_dialect("powershell").backtick_escape)
        self.assertTrue(get_shell_dialect("powershell").doubled_single_quote)
        self.assertTrue(get_shell_dialect("posix").backslash_escape)
        self.assertTrue(get_shell_dialect("posix").backtick_subst)

        # Unclosed quotes, substitutions, heredocs, and env -S overflow MUST fail closed (rc=2)
        ambiguous_cases = [
            ("posix", 'echo "unclosed'),
            ("posix", "echo 'unclosed"),
            ("posix", "echo $(git status"),
            ("posix", "echo `git status"),
            ("posix", "cat <<EOF\nhello"),
            ("posix", "printf ok <<EOF"),
            ("auto", 'echo "unclosed'),
            ("auto", "echo $(git status"),
            ("auto", "echo `git status"),
            ("powershell", 'Write-Output "unclosed'),
            ("powershell", "Write-Output 'unclosed"),
            ("cmd", 'echo "unclosed'),
            ("posix", "env -S \"-S '-S \\\"-S \\\\\\\"-S git status\\\\\\\"\\\"'\" "),
        ]
        for sh, cmd in ambiguous_cases:
            with self.subTest(shell=sh, cmd=cmd):
                ok, reason, hint = evaluate_guard_command(cmd, "阶段", shell=sh)
                self.assertFalse(ok, f"Expected fail-closed for {sh}: {cmd!r}")
                self.assertIn("静态参数", hint)

        # Legitimate commands that MUST remain allowed across dialects (PR #50 R1 & R2 regressions)
        for sh, role, cmd in (
            ("posix", "阶段", 'printf \'%s\\n\' "$(printf \'%s\' "it\'s ready")"'),
            ("posix", "跟进", 'printf \'%s\\n\' "$(printf \'%s\' \'"\')"'),
            ("auto", "阶段", "echo `pwd`"),
            ("auto", "跟进", "echo `pwd`"),
            ("auto", "阶段", 'echo "`pwd`"'),
            ("auto", "跟进", 'echo "`pwd`"'),
            ("cmd", "阶段", "echo it's ready"),
            ("cmd", "阶段", "echo Don't panic"),
            ("auto", "阶段", r'dir "C:\Work Files\"'),
            ("auto", "跟进", r'dir "C:\Work Files\"'),
            ("cmd", "阶段", "echo `literal"),
        ):
            with self.subTest(allowed_shell=sh, role=role, cmd=cmd):
                ok_legit, reason_legit, _ = evaluate_guard_command(cmd, role, shell=sh)
                self.assertTrue(ok_legit, f"{sh}/{role} unexpectedly blocked {cmd!r}: {reason_legit}")

        # Default CLI (`--shell auto`) must allow benign backtick command substitutions in stage & follow dirs
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"])
            for role_key, cmd in (("stage", 'echo "`pwd`"'), ("follow", "echo `pwd`")):
                res = _run_loop_cli(["guard", "--", cmd], cwd=dirs[role_key], env=env)
                self.assertEqual(res.returncode, 0, f"default auto CLI blocked {role_key} {cmd!r}: {res.stderr}")
                self.assertTrue(json.loads(res.stdout)["allowed"])

        # Backslash in cmd is NOT an escape char, so `echo \" && git push` does not swallow `"`
        ok_cmd_bs, _, _ = evaluate_guard_command(r'echo "\" && git push origin main', "阶段", shell="cmd")
        self.assertFalse(ok_cmd_bs)

    def test_posix_bash_wrapping_cmd_c_backticks_blocks_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"])
            res = _run_loop_cli(
                ["guard", "--shell", "posix", "--", "cmd /c 'echo \"`a\" && git push origin main && echo \"b`\"'"],
                cwd=dirs["stage"],
                env=env,
            )
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertFalse(json.loads(res.stdout)["allowed"])

    @unittest.skipIf(os.name == "nt", "POSIX hook requires a POSIX shell")
    def test_posix_hook_preserves_multi_arg_commit_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = setup_workspace_dirs(Path(tmp))
            env = base_env(dirs["loop_home"], loop_bin=resolve_loop_exe())
            for name, shell in available_posix_shells():
                with self.subTest(shell=name):
                    result = run_posix_hook(
                        shell, POSIX_HOOK, ["--", "git", "commit", "-m", "Fixes #9"], cwd=dirs["stage"], env=env,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(json.loads(result.stdout)["allowed"])

    def test_git_config_read_flags_keep_write_abbreviations_closed(self) -> None:
        for role in ("阶段", "跟进"):
            for flag in (
                "--bool-or-str", "--no-show-origin", "--no-show-scope", "--no-name-only", "--no-fixed-value",
                "--no-null", "--no-includes", "--color", "--no-color",
            ):
                with self.subTest(role=role, flag=flag):
                    ok, reason, _ = evaluate_guard_command(f"git config {flag} user.name", role)
                    self.assertTrue(ok, reason)
        for args in ("--unset-al user.name", "--remove-sec user", "--ed", "--glo user.name",
                     "--sys user.name", "--fi sample.cfg user.name"):
            with self.subTest(blocked=args):
                self.assertFalse(evaluate_guard_command(f"git config {args}", "跟进")[0])


class TestDefect4DoctorToolProbeEnv(unittest.TestCase):
    """Defect 4: _default_tool_probe disables gh/glab update notifiers & prompts to prevent Windows CI hangs."""

    def test_default_tool_probe_sets_non_interactive_no_update_env(self) -> None:
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("xxn_lite_loop.doctor.shutil.which", return_value="/usr/bin/gh"):
            with mock.patch("xxn_lite_loop.doctor.subprocess.run", side_effect=_fake_run):
                self.assertTrue(_default_tool_probe("gh"))

        self.assertEqual(captured["cmd"], ["/usr/bin/gh", "--version"])
        kwargs = captured["kwargs"]
        assert isinstance(kwargs, dict)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 10)
        self.assertFalse(kwargs["check"])
        probe_env = kwargs["env"]
        assert isinstance(probe_env, dict)
        self.assertEqual(probe_env["GH_NO_UPDATE_NOTIFIER"], "1")
        self.assertEqual(probe_env["GH_NO_EXTENSION_UPDATE_NOTIFIER"], "1")
        self.assertEqual(probe_env["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(probe_env["GLAB_CHECK_UPDATE"], "false")
        self.assertEqual(probe_env["GIT_TERMINAL_PROMPT"], "0")


if __name__ == "__main__":
    unittest.main()
