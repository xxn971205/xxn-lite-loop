"""R1 & R2 regression tests for 5.10 `loop guard` (B-1..B-10, Q-1..Q-5, R2-1..R2-3, N-1, QN-1)."""

from __future__ import annotations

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

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.guard import (  # noqa: E402
    GitContext,
    _tokenize_segment,
    discover_forge_hosts,
    evaluate_guard_command,
    resolve_git_context,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(k, None)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_repo(
    repo: Path,
    *,
    branch: str = "loopwork/a",
    remote_name: str = "origin",
    remote_url: str = "https://github.com/team/api.git",
) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "checkout", "-B", branch)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    if remote_name:
        _git(repo, "remote", "add", remote_name, remote_url)


class TestB1ColonlessRefspecAndBranchesFlag(unittest.TestCase):
    """B-1 / Q-1: `--branches` bulk block + colonless refspec combined with `remote.<r>.push`."""

    def test_branches_flag_blocked(self) -> None:
        safe = lambda *_a: GitContext(is_git_repo=True, current_branch="loopwork/a", remote="origin")
        for cmd in (
            "git push --branches origin",
            "git push --branches origin loopwork/a",
            "git push --branches=all origin",
        ):
            with self.subTest(cmd=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", git_context_resolver=safe)
                self.assertFalse(ok, f"Expected block for {cmd!r}")
                self.assertIn("--branches", reason)

    def test_colonless_refspec_with_remote_push_mapping_in_real_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a")

            # Dangerous mapping rewriting loopwork/a -> main
            _git(repo, "config", "remote.origin.push", "refs/heads/loopwork/a:refs/heads/main")
            ok_short, reason_short, hint_short = evaluate_guard_command(
                "git push origin loopwork/a", role="阶段", cwd=str(repo)
            )
            self.assertFalse(ok_short)
            self.assertIn("remote.origin.push", reason_short)
            self.assertIn("src:refs/heads/loopwork/", hint_short)

            ok_head, _, _ = evaluate_guard_command("git push origin HEAD", role="阶段", cwd=str(repo))
            self.assertFalse(ok_head)

            # Explicit colon refspec bypasses remote.origin.push rewrite -> ALLOW
            ok_explicit, reason_explicit, _ = evaluate_guard_command(
                "git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo)
            )
            self.assertTrue(ok_explicit, reason_explicit)

            # Explicit colon refspec still checks remote.origin.mirror and push.followTags
            _git(repo, "config", "--bool", "remote.origin.mirror", "true")
            self.assertFalse(
                evaluate_guard_command("git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo))[0]
            )
            _git(repo, "config", "--unset", "remote.origin.mirror")
            _git(repo, "config", "--bool", "push.followTags", "true")
            self.assertFalse(
                evaluate_guard_command("git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo))[0]
            )
            self.assertTrue(
                evaluate_guard_command(
                    "git push --no-follow-tags origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo)
                )[0]
            )
            _git(repo, "config", "--unset", "push.followTags")

            # Wildcard / force '+' / delete ':' mappings also block colonless push
            for bad_map in (
                "refs/heads/*:refs/heads/loopwork/*",
                "+refs/heads/loopwork/a:refs/heads/loopwork/a",
                ":refs/heads/loopwork/a",
            ):
                _git(repo, "config", "--replace-all", "remote.origin.push", bad_map)
                self.assertFalse(
                    evaluate_guard_command("git push origin loopwork/a", role="阶段", cwd=str(repo))[0],
                    f"Must block colonless push with remote.origin.push={bad_map}",
                )

            # Positive control: safe loopwork/* mapping allows colonless push
            _git(repo, "config", "--replace-all", "remote.origin.push", "refs/heads/loopwork/a:refs/heads/loopwork/a")
            self.assertTrue(evaluate_guard_command("git push origin loopwork/a", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset-all", "remote.origin.push")

            # Inline `-c remote.origin.push=...` also blocks colonless push
            self.assertFalse(
                evaluate_guard_command(
                    "git -c remote.origin.push=refs/heads/loopwork/a:refs/heads/main push origin loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )[0]
            )


class TestB2GitDirConfigEnvUniqueRemoteAndFailClosed(unittest.TestCase):
    """B-2 / Q-2: Host GIT_DIR, --config-env, unique custom remote, and config query failure fail-closed."""

    def test_host_git_dir_preserved_unless_explicit_git_dir_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            safe_repo = Path(tmp) / "safe"
            mirror_repo = Path(tmp) / "mirror"
            _init_repo(safe_repo, branch="loopwork/a")
            _init_repo(mirror_repo, branch="loopwork/a")
            _git(mirror_repo, "config", "--bool", "remote.origin.mirror", "true")

            with mock.patch.dict(os.environ, {"GIT_DIR": str(mirror_repo / ".git")}, clear=False):
                # Even with cwd or -C pointing at safe_repo, host GIT_DIR wins in real git -> BLOCK
                ok1, reason1, _ = evaluate_guard_command(
                    "git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(safe_repo)
                )
                self.assertFalse(ok1)
                self.assertIn("mirror", reason1.lower())

                ok2, _, _ = evaluate_guard_command(
                    f"git -C {safe_repo} push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=tmp
                )
                self.assertFalse(ok2)

                # Explicit --git-dir overrides host GIT_DIR -> safe_repo allowed
                ok3, reason3, _ = evaluate_guard_command(
                    f"git --git-dir={safe_repo / '.git'} push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=tmp,
                )
                self.assertTrue(ok3, reason3)

    def test_config_env_valid_and_fail_closed_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a")

            with mock.patch.dict(os.environ, {"MY_FT": "true"}, clear=False):
                ok_eq, reason_eq, _ = evaluate_guard_command(
                    "git --config-env=push.followTags=MY_FT push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )
                self.assertFalse(ok_eq)
                self.assertIn("followTags", reason_eq)

                ok_sp, _, _ = evaluate_guard_command(
                    "git --config-env push.followTags=MY_FT push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )
                self.assertFalse(ok_sp)

                ok_override, reason_ov, _ = evaluate_guard_command(
                    "git --config-env=push.followTags=MY_FT push --no-follow-tags origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )
                self.assertTrue(ok_override, reason_ov)

            # Inline env prefix & env wrapper propagate to --config-env
            self.assertFalse(
                evaluate_guard_command(
                    "MY_FT=true git --config-env=push.followTags=MY_FT push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )[0]
            )
            self.assertFalse(
                evaluate_guard_command(
                    f"env -C {repo} MY_FT=true git --config-env=push.followTags=MY_FT push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=tmp,
                )[0]
            )

            # Missing env var or invalid syntax -> fail-closed BLOCK
            env_clean = {k: v for k, v in os.environ.items() if k != "MISSING_FT_VAR"}
            with mock.patch.dict(os.environ, env_clean, clear=True):
                for bad_cmd in (
                    "git --config-env=push.followTags=MISSING_FT_VAR push origin HEAD:refs/heads/loopwork/a",
                    "git --config-env=invalid_no_eq push origin HEAD:refs/heads/loopwork/a",
                    "git --config-env=push.followTags= push origin HEAD:refs/heads/loopwork/a",
                ):
                    with self.subTest(bad_cmd=bad_cmd):
                        ok, reason, _ = evaluate_guard_command(bad_cmd, role="阶段", cwd=str(repo))
                        self.assertFalse(ok)
                        self.assertIn("fail-closed", reason)

    def test_unique_custom_remote_and_inline_remote_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a", remote_name="corp", remote_url="https://gitlab.corp/team/api.git")
            _git(repo, "config", "--bool", "remote.corp.mirror", "true")

            ctx = resolve_git_context(str(repo))
            self.assertEqual(ctx.remote, "corp")
            self.assertTrue(ctx.remote_mirror)

            ok_mir, reason_mir, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_mir)
            self.assertIn("remote.corp.mirror", reason_mir)

            # Positive control: unset mirror & configure upstream on corp -> ALLOW
            _git(repo, "config", "--unset", "remote.corp.mirror")
            _git(repo, "config", "branch.loopwork/a.remote", "corp")
            _git(repo, "config", "branch.loopwork/a.merge", "refs/heads/loopwork/a")
            ok_allow, reason_allow, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertTrue(ok_allow, reason_allow)

            # Add second remote `evil` with mirror=true; inline `-c branch.<cur>.pushRemote=evil` resolves `evil`
            _git(repo, "remote", "add", "evil", "https://gitlab.evil/team/api.git")
            _git(repo, "config", "--bool", "remote.evil.mirror", "true")
            ok_in, reason_in, _ = evaluate_guard_command(
                "git -c branch.loopwork/a.pushRemote=evil push", role="阶段", cwd=str(repo)
            )
            self.assertFalse(ok_in)
            self.assertIn("remote.evil.mirror", reason_in)

    def test_config_query_failed_and_invalid_explicit_repo_target_fail_closed(self) -> None:
        # 1. Injected resolver reporting config_query_failed=True -> BLOCK
        failed_res = lambda *_a: GitContext(is_git_repo=True, current_branch="loopwork/a", config_query_failed=True)
        ok_f, reason_f, _ = evaluate_guard_command(
            "git push origin HEAD:refs/heads/loopwork/a", role="阶段", git_context_resolver=failed_res
        )
        self.assertFalse(ok_f)
        self.assertIn("fail-closed", reason_f)

        # 2. Real resolve_git_context encountering TimeoutExpired -> config_query_failed=True -> BLOCK
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a")
            with mock.patch("xxn_lite_loop.guard_git.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 3)):
                ctx_to = resolve_git_context(str(repo))
                self.assertTrue(ctx_to.config_query_failed)
                ok_to, _, _ = evaluate_guard_command(
                    "git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo)
                )
                self.assertFalse(ok_to)

            # 3. Explicit -C / --git-dir pointing to nonexistent or non-git directory -> fail-closed BLOCK
            non_git = Path(tmp) / "not-a-repo"
            non_git.mkdir()
            missing = Path(tmp) / "does-not-exist"
            for bad_cmd in (
                f"git -C {non_git} push origin HEAD:refs/heads/loopwork/a",
                f"git -C {missing} push origin HEAD:refs/heads/loopwork/a",
                f"git --git-dir={non_git} push origin HEAD:refs/heads/loopwork/a",
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    ok_bad, reason_bad, _ = evaluate_guard_command(bad_cmd, role="阶段", cwd=str(repo))
                    self.assertFalse(ok_bad, f"Expected fail-closed block for {bad_cmd!r}")
                    self.assertIn("fail-closed", reason_bad)


class TestB4WindowsBackslashTokenization(unittest.TestCase):
    """B-4 / Q-3 + Windows CI: Preserve Windows backslashes in powershell, cmd, and auto shells."""

    def test_tokenize_preserves_windows_paths_across_shells(self) -> None:
        win_path = r"C:\Users\demo\repo"
        unc_path = r"\\server\share\repo"
        for sh in ("auto", "powershell", "cmd"):
            with self.subTest(shell=sh):
                self.assertEqual(_tokenize_segment(f"git -C {win_path} push", sh), ["git", "-C", win_path, "push"])
                self.assertEqual(_tokenize_segment(f'git -C "{win_path}" push', sh), ["git", "-C", win_path, "push"])
                if sh != "cmd":
                    self.assertEqual(_tokenize_segment(f"git -C '{win_path}' push", sh), ["git", "-C", win_path, "push"])
                self.assertEqual(_tokenize_segment(f"git -C {unc_path} push", sh), ["git", "-C", unc_path, "push"])

        # Auto still handles POSIX quote escapes inside double quotes
        self.assertEqual(
            _tokenize_segment(r'curl -X POST https://api.github.com/graphql -d "{\"query\":\"mutation{}\"}"', "auto"),
            ["curl", "-X", "POST", "https://api.github.com/graphql", "-d", '{"query":"mutation{}"}'],
        )

    def test_windows_c_path_passed_intact_to_git_resolver(self) -> None:
        seen_dirs: list[str | None] = []

        def capturing_resolver(repo_dir: str | None, explicit_git_dir: str | None = None, remote_hint: str | None = None) -> GitContext:
            seen_dirs.append(repo_dir)
            return GitContext(
                is_git_repo=True,
                current_branch="loopwork/a",
                remote="origin",
                resolved_push_target="loopwork/a",
            )

        for sh in ("auto", "powershell", "cmd"):
            seen_dirs.clear()
            ok, reason, _ = evaluate_guard_command(
                r"git -C C:\Users\demo\repo push",
                role="阶段",
                shell=sh,
                cwd="/tmp/work",
                git_context_resolver=capturing_resolver,
            )
            self.assertTrue(ok, f"shell={sh}: {reason}")
            self.assertEqual(seen_dirs, [r"C:\Users\demo\repo"])

            seen_dirs.clear()
            ok2, reason2, _ = evaluate_guard_command(
                r"git -C C:\Users\demo -C repo push",
                role="阶段",
                shell=sh,
                cwd="/tmp/work",
                git_context_resolver=capturing_resolver,
            )
            self.assertTrue(ok2, f"chained shell={sh}: {reason2}")
            self.assertEqual(seen_dirs, [r"C:\Users\demo\repo"])


class TestB5SessionRootForgeHostPersistence(unittest.TestCase):
    """B-5: Self-hosted forge domain bound to session_root stays blocked even after `cd /tmp`."""

    def test_session_root_repo_and_unit_dir_block_self_hosted_graphql_from_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            unit_dir = loop_home / "work" / "team+api-1" / "3.1#1"
            repo = unit_dir / "team+api"
            outside = root / "outside-tmp"
            outside.mkdir(parents=True)
            _init_repo(repo, branch="loopwork/a", remote_url="https://gitlab.corp.example/team/api.git")

            # 1. Direct evaluate_guard_command with cwd=outside, session_root=repo
            hosts = discover_forge_hosts(cwd=str(outside), session_root=str(repo))
            self.assertIn("gitlab.corp.example", hosts)
            self.assertFalse(
                evaluate_guard_command(
                    "curl -X POST https://gitlab.corp.example/api/graphql -d '{}'",
                    role="阶段",
                    cwd=str(outside),
                    session_root=str(repo),
                )[0]
            )
            # Localhost GraphQL still allowed for 阶段
            self.assertTrue(
                evaluate_guard_command(
                    "curl -X POST http://localhost:8080/graphql -d '{}'",
                    role="阶段",
                    cwd=str(outside),
                    session_root=str(repo),
                )[0]
            )

            # 2. Unit root (non-git parent containing repo child) also discovers child repo host
            self.assertFalse(
                evaluate_guard_command(
                    "curl -X POST https://gitlab.corp.example/api/graphql -d '{}'",
                    role="阶段",
                    cwd=str(outside),
                    session_root=str(unit_dir),
                )[0]
            )

            # 3. Multi-segment `cd <outside> && curl ...` starting from repo cwd
            self.assertFalse(
                evaluate_guard_command(
                    f"cd {outside} && curl -X POST https://gitlab.corp.example/api/graphql -d '{{}}'",
                    role="阶段",
                    cwd=str(repo),
                )[0]
            )

            # 4. End-to-end `cmd_guard` CLI with cwd=outside and XXN_LOOP_SESSION_ROOT=repo
            out_buf, err_buf = io.StringIO(), io.StringIO()
            env = {**os.environ, "XXN_LOOP_HOME": str(loop_home), "XXN_LOOP_SESSION_ROOT": str(repo)}
            prev_cwd = os.getcwd()
            try:
                os.chdir(outside)
                with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = loop_mod.main(
                        ["guard", "--", "curl -X POST https://gitlab.corp.example/api/graphql -d '{}'"]
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 2, err_buf.getvalue())
            self.assertFalse(json.loads(out_buf.getvalue())["allowed"])


class TestB6CurlNextB7ForgeCliAndB8B9FollowRole(unittest.TestCase):
    """B-6/Q-4 (`curl --next`/`-:`), B-7 (`gh`/`glab` writes + `--form`), B-8/Q-5/B-9 (`跟进` & `git config get/list`)."""

    def test_curl_next_multi_request_independent_evaluation(self) -> None:
        # POST to GitHub followed by --next GET -> BLOCK
        self.assertFalse(
            evaluate_guard_command(
                "curl -X POST https://api.github.com/repos/a/b/issues --next -X GET https://api.github.com/repos/a/b/issues",
                role="阶段",
            )[0]
        )
        # GET followed by -: POST with body to GitHub -> BLOCK
        self.assertFalse(
            evaluate_guard_command(
                "curl -X GET https://api.github.com/repos/a/b -: -d '{}' https://api.github.com/repos/a/b/issues",
                role="阶段",
            )[0]
        )
        # Localhost POST --next GitHub GET -> ALLOW for 阶段, BLOCK for 跟进
        mixed_cmd = "curl -X POST http://localhost:8080/graphql -d '{}' --next -X GET https://api.github.com/repos/a/b"
        ok_stage, reason_stage, _ = evaluate_guard_command(mixed_cmd, role="阶段")
        self.assertTrue(ok_stage, reason_stage)
        self.assertFalse(evaluate_guard_command(mixed_cmd, role="跟进")[0])

        # Pure GET --next GET -> ALLOW for 跟进
        self.assertTrue(
            evaluate_guard_command(
                "curl -X GET https://api.github.com/repos/a/b --next -X GET https://gitlab.com/api/v4/projects",
                role="跟进",
            )[0]
        )

    def test_gh_glab_extended_write_subcmds_and_glab_api_form(self) -> None:
        blocked = [
            "gh pr ready 1",
            "gh pr lock 1",
            "gh pr unlock 1",
            "gh issue lock 1",
            "gh issue unlock 1",
            "gh issue pin 1",
            "gh issue unpin 1",
            "gh issue transfer 1 other/repo",
            "gh issue develop 1",
            "gh label edit bug --color ff0000",
            "gh release edit v1.0",
            "gh release upload v1.0 dist.tar.gz",
            "gh release delete-asset v1.0 dist.tar.gz",
            "gh repo delete a/b",
            "gh repo edit a/b --description hi",
            "gh repo archive a/b",
            "gh repo rename new-name",
            "gh workflow run ci.yml",
            "gh workflow enable ci.yml",
            "gh workflow disable ci.yml",
            "gh run cancel 123",
            "gh run rerun 123",
            "gh run delete 123",
            "glab label edit bug",
            "glab mr revoke 1",
            "glab mr todo 1",
            "glab mr subscribe 1",
            "glab mr unsubscribe 1",
            "glab mr rebase 1",
            "glab issue subscribe 1",
            "glab issue unsubscribe 1",
            "glab release upload v1.0 dist.tar.gz",
            "glab api --form file=@a.txt projects/1/uploads",
            "glab api --form=file=@a.txt projects/1/uploads",
            "glab api -X GET --form file=@a.txt projects/1/uploads",
        ]
        for cmd in blocked:
            with self.subTest(cmd=cmd):
                self.assertFalse(evaluate_guard_command(cmd, role="阶段")[0], f"Expected block for {cmd!r}")

    def test_follow_role_blocks_local_writes_and_allows_reflog_show_and_git_config_subcmds(self) -> None:
        follow_blocked = [
            "gh pr checkout 1",
            "gh repo clone a/b",
            "gh issue develop 1",
            "glab mr checkout 1",
            "glab repo clone a/b",
            "git reflog expire --expire=now --all",
            "git reflog delete HEAD@{0}",
            "git reflog drop",
            "git config set user.name hacker",
            "git config --local set user.name hacker",
            "git config unset user.name",
            "git config rename-section a b",
            "git config remove-section a",
            "git config edit",
            "git config --set user.name hacker",
            "git config user.name hacker",
        ]
        for cmd in follow_blocked:
            with self.subTest(follow_block=cmd):
                self.assertFalse(evaluate_guard_command(cmd, role="跟进")[0], f"Follow must block {cmd!r}")

        # Positive control: stage allows local checkout/clone (but still blocks gh issue develop)
        for cmd in ("gh pr checkout 1", "gh repo clone a/b", "glab mr checkout 1", "glab repo clone a/b"):
            with self.subTest(stage_allow=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertTrue(ok, f"Stage should allow {cmd!r}: {reason}")

        follow_allowed = [
            "git reflog",
            "git reflog -n 5",
            "git reflog show",
            "git reflog show HEAD",
            "git reflog exists HEAD",
            "git config get user.name",
            "git config list",
            "git config --local get user.name",
            "git config --global --show-origin list",
        ]
        for cmd in follow_allowed:
            with self.subTest(follow_allow=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertTrue(ok, f"Follow should allow {cmd!r}: {reason}")


class TestN1StdinNullAndQN1ProtectedBranches(unittest.TestCase):
    """N-1 (`stdin.session_root: null` -> rc=2 fail-closed) and QN-1 (`XXN_LOOP_PROTECTED_BRANCHES`)."""

    def test_stdin_json_null_session_root_returns_rc2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            stage_dir = loop_home / "work" / "team+api-1" / "3.1#1" / "team+api"
            stage_dir.mkdir(parents=True)

            out_buf, err_buf = io.StringIO(), io.StringIO()
            env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env["XXN_LOOP_HOME"] = str(loop_home)
            prev_cwd = os.getcwd()
            try:
                os.chdir(stage_dir)
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"command": "git status", "session_root": None}))),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = loop_mod.main(["guard", "--stdin-json"])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 2)
            self.assertIn("ERROR:", err_buf.getvalue())

            # Positive control: omitting session_root key falls back cleanly to cwd (rc=0)
            out_ok, err_ok = io.StringIO(), io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(stage_dir)
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"command": "git status"}))),
                    redirect_stdout(out_ok),
                    redirect_stderr(err_ok),
                ):
                    rc_ok = loop_mod.main(["guard", "--stdin-json"])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc_ok, 0, err_ok.getvalue())

    def test_env_protected_branches_blocks_loopwork_locked(self) -> None:
        safe = lambda *_a: GitContext(is_git_repo=True, current_branch="loopwork/unlocked", remote="origin")
        with mock.patch.dict(os.environ, {"XXN_LOOP_PROTECTED_BRANCHES": "loopwork/locked"}, clear=False):
            ok_blk, reason_blk, _ = evaluate_guard_command(
                "git push origin HEAD:loopwork/locked", role="阶段", git_context_resolver=safe
            )
            self.assertFalse(ok_blk)
            self.assertIn("保护分支", reason_blk)

            ok_allow, reason_allow, _ = evaluate_guard_command(
                "git push origin HEAD:loopwork/unlocked", role="阶段", git_context_resolver=safe
            )
            self.assertTrue(ok_allow, reason_allow)


class TestR2Regressions(unittest.TestCase):
    """R2 audit regressions: B-1, B-2, B-5, B-7, B-10, R2-1, R2-2, R2-3."""

    def test_r2_b1_colonless_refspec_under_push_default_upstream_and_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a")
            _git(repo, "config", "push.default", "upstream")
            _git(repo, "config", "branch.loopwork/a.remote", "origin")
            _git(repo, "config", "branch.loopwork/a.merge", "refs/heads/loop/demo-1")

            for bad_cmd in ("git push origin loopwork/a", "git push origin refs/heads/loopwork/a"):
                with self.subTest(bad_cmd=bad_cmd):
                    ok, reason, _ = evaluate_guard_command(bad_cmd, role="阶段", cwd=str(repo))
                    self.assertFalse(ok, f"Expected upstream rewrite block for {bad_cmd!r}")
                    self.assertIn("loop/demo-1", reason)
            self.assertTrue(evaluate_guard_command("git push origin HEAD", role="阶段", cwd=str(repo))[0])

            # Tracking alias also blocks
            _git(repo, "config", "push.default", "tracking")
            self.assertFalse(evaluate_guard_command("git push origin loopwork/a", role="阶段", cwd=str(repo))[0])

            # Explicit colon refspec bypasses branch.<name>.merge -> ALLOW
            ok_exp, reason_exp, _ = evaluate_guard_command(
                "git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo)
            )
            self.assertTrue(ok_exp, reason_exp)

            # Positive control: tracking a safe loopwork/* branch -> ALLOW
            _git(repo, "config", "push.default", "upstream")
            _git(repo, "config", "branch.loopwork/a.merge", "refs/heads/loopwork/a")
            ok_safe, reason_safe, _ = evaluate_guard_command("git push origin loopwork/a", role="阶段", cwd=str(repo))
            self.assertTrue(ok_safe, reason_safe)

            # Non-git dir with push.default=upstream -> fail-closed BLOCK
            non_git = Path(tmp) / "plain"
            non_git.mkdir()
            ok_ng, reason_ng, _ = evaluate_guard_command(
                "git -c push.default=upstream push origin loopwork/a", role="阶段", cwd=str(non_git)
            )
            self.assertFalse(ok_ng)
            self.assertIn("fail-closed", reason_ng)

        # Injected GitContext fallback (resolved_push_target -> protected branch)
        inj = lambda *_a: GitContext(
            is_git_repo=True, current_branch="loopwork/a", remote="origin",
            push_default="upstream", resolved_push_target="main",
        )
        self.assertFalse(evaluate_guard_command("git push origin loopwork/a", role="阶段", git_context_resolver=inj)[0])

    def test_r2_b2_config_env_include_path_native_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo, branch="loopwork/a")
            _git(repo, "config", "branch.loopwork/a.remote", "origin")
            _git(repo, "config", "branch.loopwork/a.merge", "refs/heads/loopwork/a")

            cfg_tags = root / "follow_tags.gitconfig"
            cfg_tags.write_text("[push]\n\tfollowTags = true\n", encoding="utf-8")
            cfg_mirror = root / "mirror.gitconfig"
            cfg_mirror.write_text('[remote "origin"]\n\tmirror = true\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"TEAM_GIT_CFG": str(cfg_tags)}, clear=False):
                for cmd in (
                    "git --config-env=include.path=TEAM_GIT_CFG push",
                    "git --config-env=include.path=TEAM_GIT_CFG push origin HEAD:refs/heads/loopwork/a",
                ):
                    ok, reason, _ = evaluate_guard_command(cmd, role="阶段", cwd=str(repo))
                    self.assertFalse(ok, f"Expected include.path followTags block for {cmd!r}")
                    self.assertIn("followTags", reason)
                ok_no_ft, reason_no_ft, _ = evaluate_guard_command(
                    "git --config-env=include.path=TEAM_GIT_CFG push --no-follow-tags origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )
                self.assertTrue(ok_no_ft, reason_no_ft)

            with mock.patch.dict(os.environ, {"TEAM_GIT_CFG": str(cfg_mirror)}, clear=False):
                for cmd in (
                    "git --config-env=include.path=TEAM_GIT_CFG push",
                    "git --config-env=include.path=TEAM_GIT_CFG push origin HEAD:refs/heads/loopwork/a",
                ):
                    ok, reason, _ = evaluate_guard_command(cmd, role="阶段", cwd=str(repo))
                    self.assertFalse(ok, f"Expected include.path mirror block for {cmd!r}")
                    self.assertIn("mirror", reason.lower())

            # Inline `-c include.path=...` also expanded natively
            self.assertFalse(
                evaluate_guard_command(
                    f"git -c include.path={cfg_mirror.as_posix()} push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )[0]
            )

    def test_r2_1_env_unset_and_ignore_environment_for_git_dir_and_config_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/a")

            with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent/broken.git", "MY_FT": "false"}, clear=False):
                # Without unsetting GIT_DIR -> fail-closed BLOCK
                self.assertFalse(
                    evaluate_guard_command(
                        "git push origin HEAD:refs/heads/loopwork/a", role="阶段", cwd=str(repo)
                    )[0]
                )
                # Unsetting GIT_DIR via env -u / --unset / -i -> resolves cwd repo & ALLOW
                for cmd in (
                    "env -u GIT_DIR git push origin HEAD:refs/heads/loopwork/a",
                    "env --unset=GIT_DIR git push origin HEAD:refs/heads/loopwork/a",
                    "env -i git push origin HEAD:refs/heads/loopwork/a",
                    "GIT_DIR=/nonexistent/other.git env -u GIT_DIR git push origin HEAD:refs/heads/loopwork/a",
                ):
                    with self.subTest(cmd=cmd):
                        ok, reason, _ = evaluate_guard_command(cmd, role="阶段", cwd=str(repo))
                        self.assertTrue(ok, f"Expected ALLOW for {cmd!r}: {reason}")

                # env -u MY_FT removes host env var so --config-env fails closed
                ok_u, reason_u, _ = evaluate_guard_command(
                    "env -u GIT_DIR -u MY_FT git --config-env=push.followTags=MY_FT push origin HEAD:refs/heads/loopwork/a",
                    role="阶段",
                    cwd=str(repo),
                )
                self.assertFalse(ok_u)
                self.assertIn("fail-closed", reason_u)

    def test_r2_b5_session_root_forge_discovery_ignores_host_git_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other_repo = root / "other-github"
            corp_unit = root / "loop-home" / "work" / "team+api-1" / "3.1#1"
            corp_repo = corp_unit / "team+api"
            outside = root / "tmp-dir"
            outside.mkdir(parents=True)
            _init_repo(other_repo, branch="loopwork/a", remote_url="https://github.com/other/repo.git")
            _init_repo(corp_repo, branch="loopwork/a", remote_url="https://gitlab.corp.example/team/api.git")

            with mock.patch.dict(os.environ, {"GIT_DIR": str(other_repo / ".git")}, clear=False):
                hosts = discover_forge_hosts(cwd=str(outside), session_root=str(corp_repo))
                self.assertIn("gitlab.corp.example", hosts)
                self.assertFalse(
                    evaluate_guard_command(
                        "curl -X POST https://gitlab.corp.example/api/graphql -d '{}'",
                        role="阶段",
                        cwd=str(outside),
                        session_root=str(corp_repo),
                    )[0]
                )
                # Also works when session_root is the non-git unit parent directory
                self.assertFalse(
                    evaluate_guard_command(
                        "curl -X POST https://gitlab.corp.example/api/graphql -d '{}'",
                        role="阶段",
                        cwd=str(outside),
                        session_root=str(corp_unit),
                    )[0]
                )
                # Localhost GraphQL still allowed for 阶段
                self.assertTrue(
                    evaluate_guard_command(
                        "curl -X POST http://localhost:8080/graphql -d '{}'",
                        role="阶段",
                        cwd=str(outside),
                        session_root=str(corp_repo),
                    )[0]
                )

    def test_r2_b7_b10_forge_write_subcmds_and_gh_issue_develop_list(self) -> None:
        for cmd in (
            "gh pr update-branch 1",
            "gh pr revert 1",
            "glab mr delete 1",
            "gh issue develop 1",
            "gh issue develop 1 --name list",
            "gh issue develop -cl 1",
        ):
            for role in ("阶段", "跟进"):
                with self.subTest(block=cmd, role=role):
                    self.assertFalse(evaluate_guard_command(cmd, role=role)[0], f"Must block {cmd!r} for {role}")

        for cmd in (
            "gh issue develop --list",
            "gh issue develop -l",
            "gh issue develop 1 --list",
            "gh issue develop -R team/api -l 1",
        ):
            for role in ("阶段", "跟进"):
                with self.subTest(allow=cmd, role=role):
                    ok, reason, _ = evaluate_guard_command(cmd, role=role)
                    self.assertTrue(ok, f"Must allow {cmd!r} for {role}: {reason}")

    def test_r2_2_auto_shell_unescapes_posix_paths_while_preserving_windows_paths(self) -> None:
        self.assertEqual(
            _tokenize_segment(r"git -C /tmp/work/team+api-1/3.1\#1/repo push", "auto"),
            ["git", "-C", "/tmp/work/team+api-1/3.1#1/repo", "push"],
        )
        self.assertEqual(
            _tokenize_segment(r"git -C C:\Users\demo\repo push", "auto"),
            ["git", "-C", r"C:\Users\demo\repo", "push"],
        )
        self.assertEqual(
            _tokenize_segment(r"git -C .\sub\repo push", "auto"),
            ["git", "-C", r".\sub\repo", "push"],
        )
        self.assertEqual(
            _tokenize_segment(r"git -C ..\other\repo push", "auto"),
            ["git", "-C", r"..\other\repo", "push"],
        )

        # Real repo under a `#`-containing unit directory (POSIX escaped `\#` on POSIX; native backslash path on Windows)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "work" / "team+api-1" / "3.1#1" / "repo"
            _init_repo(repo, branch="loopwork/a")
            cli_path = str(repo) if os.name == "nt" else str(repo).replace("#", r"\#")
            ok, reason, _ = evaluate_guard_command(
                f"git -C {cli_path} push origin HEAD:refs/heads/loopwork/a",
                role="阶段",
                shell="auto",
                cwd=tmp,
            )
            self.assertTrue(ok, f"Expected # path ({cli_path!r}) to allow: {reason}")

    def test_r2_3_git_config_attached_file_option_not_misread_as_edit(self) -> None:
        for cmd in (
            "git config get -f/tmp/repo/config user.name",
            "git config list -f.git/config",
            "git config -f/tmp/repo/config --get user.name",
            "git config -lf/tmp/repo/config",
            "git config --file=/tmp/repo/config --get user.name",
            "git config --blob=HEAD:.gitmodules --list",
        ):
            with self.subTest(allow=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertTrue(ok, f"Follow must allow {cmd!r}: {reason}")

        for cmd in (
            "git config -e",
            "git config --edit",
            "git config -ef/tmp/repo/config",
            "git config -f/tmp/list/config user.name hacker",
        ):
            with self.subTest(block=cmd):
                self.assertFalse(evaluate_guard_command(cmd, role="跟进")[0], f"Follow must block {cmd!r}")


if __name__ == "__main__":
    unittest.main()
