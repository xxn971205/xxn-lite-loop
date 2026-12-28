"""5.10 Lightweight `loop guard` matrix tests (4 guardrails, real-repo @{push}, D1-A lark nudge, CLI scope)."""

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

from xxn_lite_loop import guard as guard_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import tooling as tooling_mod  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.guard_hook import parse_hook_stdin_payload  # noqa: E402
from xxn_lite_loop.guard import (  # noqa: E402
    GitContext,
    evaluate_guard_command,
    hook_script_paths,
    resolve_git_context,
    resolve_guard_scope,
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


def _init_repo(repo: Path, *, branch: str = "loopwork/team+api-1-3.1", remote_url: str = "https://github.com/team/api.git") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "checkout", "-B", branch)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", remote_url)


def _static_resolver(ctx: GitContext):
    def _resolver(repo_dir: str | None, explicit_git_dir: str | None = None, remote_hint: str | None = None) -> GitContext:
        return ctx

    return _resolver


class TestFourGuardrailsAndWrappers(unittest.TestCase):
    """Verify the 4 high-frequency anti-footgun guardrails, lightweight wrappers, and D1-A lark nudge."""

    def test_four_guardrails_matrix(self) -> None:
        safe_git_ctx = _static_resolver(
            GitContext(is_git_repo=True, current_branch="loopwork/team+api-1-3.1-r1", remote="origin")
        )
        cases: list[tuple[str, bool, str]] = [
            ("阶段", False, "env -i -u OLD X=y command -p git push --force origin main"),
            ("阶段", False, "exec -a demo git push --force origin main"),
            ("阶段", False, "exec -ca demo git push --force origin main"),
            ("阶段", False, "env -iS 'git push --force origin main'"),
            ("阶段", False, "env -iu FOO git push --force origin main"),
            ("阶段", False, "env -iuFOO exec -cla demo git push --force origin main"),
            ("阶段", True, "env -iu FOO git status"),
            ("阶段", True, "exec -ca demo git log"),
            ("跟进", False, "git -c alias.checkout=status checkout -- ."),
            ("跟进", False, "git -c alias.clean=log clean -fd"),
            ("跟进", True, "git -c alias.clean=log status"),
            ("阶段", False, "env command exec git push origin main"),
            ("阶段", False, "git -calias.p=push p --force origin main"),
            ("阶段", False, "git -c alias.p='push -f' p origin loopwork/example"),
            ("阶段", False, "git -c alias.p='!git push --force origin main' p"),
            ("阶段", True, "git -c alias.s=status s"),
            ("阶段", True, "git -c alias.p=push status"),
            ("阶段", True, "command -v git push"),
            ("阶段", True, "command -V loop"),
            ("阶段", True, "env -i command -p git status"),
            # Guardrail 1: git push force/delete/protected/loop/*
            ("阶段", False, "git push origin --delete feat"),
            ("阶段", False, "git push origin -d feat"),
            ("阶段", False, "git push origin :feat"),
            ("阶段", False, "git push origin :loopwork/a"),
            ("阶段", False, "git push origin +HEAD:loopwork/a"),
            ("阶段", False, "git push origin +loopwork/a:loopwork/a"),
            ("阶段", False, "git push --force-if-includes origin loopwork/a"),
            ("阶段", False, "git push --force-with-lease=ref:abc origin loopwork/a"),
            ("阶段", False, "git push origin HEAD:refs/heads/loop/team+api-1-demo"),
            ("阶段", False, "git push origin HEAD:refs/heads/main"),
            ("阶段", False, "git push origin HEAD:refs/heads/master"),
            ("阶段", False, "git push origin refs/heads/feat:refs/heads/loop/x"),
            ("阶段", False, "git -C /tmp push origin main"),
            ("阶段", False, "git --git-dir=/tmp/.git push --force origin loopwork/a"),
            ("阶段", False, "git -c core.sshCommand=x push origin main"),
            ("阶段", False, "git push --mirror origin"),
            ("阶段", False, "git push --all origin"),
            ("阶段", False, "git push -f origin loopwork/a"),
            ("阶段", False, "git push -uf origin loopwork/a"),
            # Valid non-force loopwork/* pushes -> ALLOW
            ("阶段", True, "git push origin loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push -u origin loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push origin HEAD:refs/heads/loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push origin HEAD:loopwork/team+api-1-3.1-r1"),
            # Follow role git read vs write
            ("跟进", True, "git log -n 5"),
            ("跟进", True, "git diff HEAD~1"),
            ("跟进", True, "git show HEAD"),
            ("跟进", True, "git status"),
            ("跟进", False, "git commit -m fix"),
            ("跟进", False, "git push origin loopwork/x"),
            ("跟进", False, "git checkout -b hack"),
            ("跟进", False, "git reset --hard HEAD~1"),
            # Guardrail 2: gh/glab write vs read
            ("阶段", False, "gh pr create --title x --body y"),
            ("阶段", False, "gh --repo a/b pr merge 1"),
            ("阶段", False, "gh -R a/b issue comment 1 --body hi"),
            ("阶段", False, "glab -R a/b mr merge 1"),
            ("阶段", False, "glab --repo a/b issue note 1 -m hi"),
            ("阶段", False, "gh api repos/a/b/issues/1/comments -X POST"),
            ("阶段", False, "gh api --method=POST repos/a/b/issues/1/comments"),
            ("阶段", False, "gh api -f body=hi repos/a/b/issues/1/comments"),
            ("阶段", False, "gh api -X GET --input payload.json repos/a/b/issues/1"),
            ("阶段", False, "gh issue develop 1 --branch feat"),
            ("阶段", True, "gh issue develop 1 --list"),
            ("阶段", True, "gh api repos/a/b/issues/1"),
            ("阶段", True, "gh api -X GET repos/a/b/issues -f state=open"),
            ("跟进", True, "gh pr view 1"),
            ("跟进", True, "glab mr list"),
            ("跟进", False, "gh pr checkout 1"),
            # Guardrail 3: AUTO_CLOSE_RE & quoting
            ("阶段", False, "git commit -m 'fix #123'"),
            ("阶段", True, "git commit -m 'Loop: a/b#123'"),
            ("阶段", True, "echo 'git push --force origin main'"),
            ("阶段", True, "git log --grep='Closes #1'"),
            # Guardrail 4 + lightweight wrappers (rtk / uv run / python -m)
            ("阶段", False, "uv run loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "uv run --locked loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "uv run --locked -- python3 -m xxn_lite_loop.loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "python3 -m xxn_lite_loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "python -m xxn_lite_loop.cli record confirm --issue a/b#1"),
            ("阶段", False, "py -3 -m xxn_lite_loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "rtk git push --force origin main"),
            ("阶段", False, "rtk bypass git push origin main"),
            ("阶段", False, "cd /tmp && git push origin main"),
            # Non-working roles cannot git push
            ("搭档", False, "git push origin main"),
            ("裁决", True, "git commit -m 'normal'"),
            ("裁决", False, "git push origin loopwork/x"),
            ("复盘", False, "git push origin loopwork/x"),
            ("巡检", False, "git push origin loopwork/x"),
            ("调度", False, "git push origin loopwork/x"),
        ]
        for idx, (role, expected_allow, cmd) in enumerate(cases, start=1):
            with self.subTest(case=idx, role=role, cmd=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role=role, shell="auto", git_context_resolver=safe_git_ctx)
                self.assertEqual(ok, expected_allow, f"Case #{idx} ({role}) {cmd!r}: got ok={ok}, reason={reason}")

        # Depth cap > 8 fails closed
        ok_deep, reason_deep, _ = evaluate_guard_command("rtk " * 9 + "git status", role="阶段")
        self.assertFalse(ok_deep)
        self.assertIn("递归", reason_deep)

    def test_d1a_lark_cli_minimal_send_reply_nudge(self) -> None:
        for role in ("搭档", "调度", "巡检", "阶段", "修复", "裁决", "跟进", "复盘", None):
            for blocked_cmd in (
                "lark-cli im +messages-send --chat-id oc_1 --text hi",
                "lark-cli --as bot im +messages-reply --message-id om_1 --text hi",
                "rtk lark-cli im +messages-send --chat-id oc_1 --text hi",
            ):
                with self.subTest(role=role, blocked=blocked_cmd):
                    ok, reason, hint = evaluate_guard_command(blocked_cmd, role=role)
                    self.assertFalse(ok, f"Expected D1-A nudge for {role!r}: {blocked_cmd}")
                    self.assertIn("lark-cli", reason)
                    self.assertIn("loop follow send", hint)

            for allowed_cmd in (
                "lark-cli im +chat-messages-list --chat-id oc_1",
                "lark-cli auth status",
                "lark-cli --help",
            ):
                with self.subTest(role=role, allowed=allowed_cmd):
                    ok, reason, _ = evaluate_guard_command(allowed_cmd, role=role)
                    self.assertTrue(ok, f"Expected allow for {role!r}: {allowed_cmd} ({reason})")

    def test_prescreen_role_and_dry_run(self):
        for role in ("搭档", "调度", "巡检", "阶段", "修复"):
            self.assertEqual(evaluate_guard_command("loop patrol --dry-run --prescreen", role=role)[0], role == "巡检")
            self.assertFalse(evaluate_guard_command("loop patrol --prescreen", role=role)[0])
        for finding in ("--record-finding 失联", "--record-finding=失联"):
            self.assertFalse(evaluate_guard_command(f"loop patrol --dry-run --prescreen {finding}", role="巡检")[0])

    def test_doctor_is_readonly_for_all_roles(self) -> None:
        for role in ("搭档", "调度", "巡检", "阶段", "修复", "裁决", "跟进", "复盘", None):
            self.assertTrue(evaluate_guard_command("loop doctor --format text", role=role)[0])


class TestGitPushRealRepoAndImplicitPush(unittest.TestCase):
    """Real temporary `git init` repo verification for @{push}, custom default branch, and repo configs."""

    def test_real_git_repo_implicit_push_at_push_and_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo, branch="loopwork/team+api-1-3.1", remote_url="https://gitlab.corp/team/api.git")
            head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # 1. No upstream on simple push.default -> BLOCK implicit push
            ok_no_up, reason_no_up, hint = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_no_up, reason_no_up)
            self.assertIn("loopwork/", hint)

            # 2. Upstream mapped to loopwork/* (both with and without refs/remotes) -> ALLOW
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.remote", "origin")
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.merge", "refs/heads/loopwork/team+api-1-3.1")
            self.assertTrue(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            self.assertTrue(evaluate_guard_command("git push origin", role="阶段", cwd=str(repo))[0])

            # 3. Real-repo @{push} when local loopwork/* branch pushes to origin/main (push.default=upstream) -> BLOCK
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.merge", "refs/heads/main")
            _git(repo, "config", "push.default", "upstream")
            _git(repo, "update-ref", "refs/remotes/origin/main", head_sha)
            ctx_mismatch = resolve_git_context(str(repo))
            self.assertEqual(ctx_mismatch.resolved_push_target, "main")
            ok_mis, reason_mis, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_mis, reason_mis)
            self.assertIn("保护分支", reason_mis)

            # Restore safe loopwork/* upstream & remote ref
            _git(repo, "config", "--unset", "push.default")
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.merge", "refs/heads/loopwork/team+api-1-3.1")
            _git(repo, "update-ref", "refs/remotes/origin/loopwork/team+api-1-3.1", head_sha)
            self.assertTrue(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])

            # 4. Real repo remote.origin.mirror=true & push.followTags=true
            _git(repo, "config", "--bool", "remote.origin.mirror", "true")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            self.assertFalse(evaluate_guard_command("git push origin HEAD:loopwork/a", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset", "remote.origin.mirror")

            _git(repo, "config", "--bool", "push.followTags", "true")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            self.assertTrue(evaluate_guard_command("git push --no-follow-tags", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset", "push.followTags")

            # 5. remote.origin.push refspecs & push.default=matching
            _git(repo, "config", "--add", "remote.origin.push", "HEAD:refs/heads/main")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset-all", "remote.origin.push")

            _git(repo, "config", "push.default", "matching")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset", "push.default")

            # 6. Custom default branch `develop` via refs/remotes/origin/HEAD -> BLOCK
            _git(repo, "update-ref", "refs/remotes/origin/develop", head_sha)
            _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
            ctx = resolve_git_context(str(repo))
            self.assertEqual(ctx.default_branch, "develop")
            ok_dev, reason_dev, _ = evaluate_guard_command("git push origin develop", role="阶段", cwd=str(repo))
            self.assertFalse(ok_dev)
            self.assertIn("保护分支", reason_dev)

            # 7. Detached HEAD blocks implicit push and `HEAD`, allows explicit `HEAD:loopwork/ok`
            _git(repo, "checkout", "--detach", "HEAD")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            self.assertFalse(evaluate_guard_command("git push origin HEAD", role="阶段", cwd=str(repo))[0])
            self.assertTrue(evaluate_guard_command("git push origin HEAD:loopwork/ok", role="阶段", cwd=str(repo))[0])

            # 8. Chained `git -C` & `--git-dir` pointing to real repo
            sub = root / "sub"
            sub.mkdir()
            _git(repo, "checkout", "loopwork/team+api-1-3.1")
            self.assertTrue(evaluate_guard_command(f"git -C {root} -C repo push", role="阶段", cwd=str(sub))[0])
            self.assertFalse(
                evaluate_guard_command(f"git --git-dir={repo / '.git'} push origin develop", role="阶段", cwd=str(sub))[0]
            )


class TestCmdGuardCliAndStaticContracts(unittest.TestCase):
    """Test `cmd_guard` CLI flags, session-root locking, stdin-json, lazy imports, and Decision #18."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.loop_home = self.root / "loop-home"
        self.stage_dir = self.loop_home / "work" / "team+api-1" / "3.1#1" / "team+api"
        self.partner_dir = self.loop_home / "roles" / "搭档"
        self.invalid_dir = self.loop_home / "misc-invalid"
        self.outside_dir = self.root / "outside-proj"
        for d in (self.stage_dir, self.partner_dir, self.invalid_dir, self.outside_dir):
            d.mkdir(parents=True, exist_ok=True)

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
        env = os.environ.copy()
        env["XXN_LOOP_HOME"] = str(self.loop_home)
        env.pop("XXN_LOOP_SESSION_ROOT", None)
        if env_extra:
            for k, v in env_extra.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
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

    def test_te1_track_configuration(self) -> None:
        from xxn_lite_loop.config_schema import validate_repos_config_flags
        from xxn_lite_loop.schema import ValidationError

        def validate(entry):
            validate_repos_config_flags({"repos_config": {"team/api": entry}})

        validate({})
        valid = {"base": ["ns/trunk", "v?/dev/*"], "default_base": "v1/dev/a",
                 "test": "test/*", "default_test": "test/a", "release": "stable/*"}
        validate({"tracks": {"one": valid, "two": {"base": "next", "test": None}}})
        for entry in [
            {"tracks": {}}, {"tracks": None}, {"default_track": "one"},
            {"tracks": {"": valid}}, {"tracks": {"x": valid, "X": valid}},
            {"tracks": {"one": valid}, "default_track": "missing"},
        ]:
            with self.subTest(entry=entry), self.assertRaises(ValidationError):
                validate(entry)
        for spec in [
            {}, {"base": []}, {"base": 1}, {**valid, "other": True},
            {**valid, "release": None}, {**valid, "test": None},
            {**valid, "default_test": "test/x/y"}, {**valid, "default_test": "test/*"},
            {**valid, "default_release": "next"}, {**valid, "default_base": "v12/dev/a"},
            *({"base": p} for p in ("loop/*-main", "LOOPWORK/*-r1", "lO?p/a", "????/*-main",
                                    "*", "*/*", "loopwork/*", "a/**", "[**]", "a/[b]", "a..b",
                                    "/a", "a//b", "a/", "a.lock/b", "a\nb")),
        ]:
            with self.subTest(spec=spec), self.assertRaises(ValidationError):
                validate({"tracks": {"one": spec}})
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps({"repos_config": {"team/api": {"tracks": {"x": {"base": "Loop/*"}}}}}))
        rc, out, err = self._invoke(["--config", str(cfg), "doctor", "--json"], cwd=self.stage_dir)
        self.assertEqual(rc, 1, err)
        self.assertIn("tracks", next(c for c in json.loads(out)["checks"] if c["name"] == "config")["error"])

    def test_te1_defaults_and_retro_protection(self) -> None:
        from xxn_lite_loop.retro_preflight import _is_protected_branch
        from xxn_lite_loop.track_rules import parse_repo_tracks

        entry = {"tracks": {"one": {"base": "ns/trunk", "test": "qa/?", "release": "stable/*"}}}
        parsed = parse_repo_tracks(entry)
        self.assertEqual(parsed.default_track, "one")
        self.assertEqual(parsed.tracks["one"].default_base, "ns/trunk")
        self.assertIsNone(parse_repo_tracks({}).default_track)
        for name in ("ns/trunk", "qa/a", "stable/v1"):
            self.assertTrue(_is_protected_branch(name, {"repos_config": {"team/api": entry}}, "team/api"))
        for name in ("qa/ab", "stable/a/b", "ns/other"):
            self.assertFalse(_is_protected_branch(name, {"repos_config": {"team/api": entry}}, "team/api"))

    def _claimed_worktree(self, repo: Path) -> Path:
        wt = self.root / "claimed"
        _git(repo, "worktree", "add", "-b", "loopwork/claimed", str(wt))
        marker = Path(_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()) / "xxn-loop.json"
        marker.write_text(json.dumps({
            "v": 1, "role": "阶段", "unit_id": "3.1", "attempt": 1, "repo": "team/api",
            "issue_ref": "team/api#1", "brief_key": "brief:3.1#1", "claim_id": "claim:3.1#1:1",
        }), encoding="utf-8")
        return wt

    def test_te2_target_tracks(self) -> None:
        a, b = self.root / "a", self.root / "b"
        _init_repo(a)
        _init_repo(b, remote_url="git@example.org:team/web.git")
        wt = self._claimed_worktree(a)
        cfg = self.loop_home / ".loop-config.json"
        cfg.write_text(json.dumps({"repos_config": {
            "team/api": {"tracks": {"a": {"base": "a/dev", "test": "qa/*"}}},
            "team/web": {"tracks": {"b": {"base": "b/dev/*", "test": "test/*", "release": "b/prod/?"},
                                    "next": {"base": "next", "test": "int/web/*"}}},
        }}), encoding="utf-8")

        def check(expected, *args):
            with self.subTest(args=args):
                rc, out, err = self._invoke(["guard", "--json", "--", *args], cwd=wt,
                                            env_extra={"LOOP_CONFIG": None})
                self.assertEqual(rc, expected, (out, err))
                if expected and "push" in args:
                    self.assertIn("保护", out + err)

        for prefix, target in ((["git"], "qa/one"), (["git", "-C", str(b)], "test/one"),
                               (["git", "--git-dir", str(b / ".git")], "test/one")):
            for op in ("merge", "rebase", "cherry-pick"):
                check(2, *prefix, op, f"origin/{target}")
            check(2, *prefix, "pull", "origin", target)
        check(2, "loop", "merge", "--to-test", "--issue", "team/api#1")
        check(2, "git", "-c", "alias.m=merge", "m", "qa/one")
        check(0, "git", "-c", "alias.m=merge", "m", "a/dev")
        if os.name != "nt":
            (b / "child").mkdir()
            (wt / "link").symlink_to(b / "child", target_is_directory=True)
            for option, allowed in (("-P", False), ("-L", True)):
                with self.subTest(cd=option):
                    ok, reason, _ = evaluate_guard_command(
                        f"cd link && cd {option} .. && git merge test/one",
                        role="阶段", cwd=str(wt), config_path=cfg)
                    self.assertEqual(ok, allowed, reason)
        check(0, "git", "merge", "test/one")
        check(2, "git", "push", "origin", "HEAD:a/dev")
        for prefix in (["git", "-C", str(b)], ["git", "--git-dir", str(b / ".git")]):
            check(2, *prefix, "merge", "-m", "msg", "refs/remotes/origin/test/one")
            check(0, *prefix, "merge", "qa/one")
            check(2, *prefix, "push", "origin", "HEAD:refs/heads/b/prod/1")
        check(2, f"GIT_DIR={b / '.git'}", "git", "merge", "int/web/a")
        check(2, "git", "-C", str(b), "push", "origin", "HEAD:b/dev/one")
        check(2, "git", "-C", str(b), "push", "origin", "HEAD:test/one")
        check(0, "git", "-C", str(b), "push", "origin", "HEAD:loopwork/topic")
        for cmd in ("pull origin test/one", "rebase --onto=origin/test/one main",
                    "cherry-pick -m 1 refs/heads/test/one", "reset --hard test/one",
                    "merge -X ours main origin/test/one"):
            check(2, "git", "-C", str(b), *cmd.split())
        for cmd in ("merge -- origin/test/one", "pull -- origin test/one", "rebase -- test/one",
                    "cherry-pick -- test/one", "pull origin -- test/one"):
            check(2, "git", "-C", str(b), *cmd.split())
        check(0, "git", "-C", str(b), "merge", "--", "b/dev/one")
        for cmd in ("cherry-pick main..origin/test/one", "cherry-pick test/one...main",
                    "cherry-pick main...test/one", "cherry-pick origin/test/one~1",
                    "merge origin/test/one^0", "merge test/one@{0}", "merge test/one^{commit}",
                    "merge remotes/origin/test/one", "merge heads/test/one", "pull origin heads/test/one",
                    "reset --hard origin/test/one~1", "rebase --onto=origin/test/one~1 main",
                    "merge -- remotes/origin/test/one^0"):
            check(2, "git", "-C", str(b), *cmd.split())
        for cmd in ("cherry-pick origin/test/one..main", "cherry-pick ^test/one main",
                    "merge heads/b/dev/one", "reset -- test/one~1", "merge -- qa/one^0"):
            check(0, "git", "-C", str(b), *cmd.split())
        (b / "test").mkdir()
        (b / "test" / "file").touch()
        for cmd in ("merge -m test/msg -X test/option b/dev/one", "reset -- test/file",
                    "reset HEAD test/file", "reset test/file", "merge test/a/b", "pull test/one main"):
            check(0, "git", "-C", str(b), *cmd.split())
        _git(b, "add", "test/file")
        (b / "test" / "file").unlink()
        check(0, "git", "-C", str(b), "reset", "test/file")
        (b / "test" / "file").touch()
        _git(b, "branch", "test/file")
        check(2, "git", "-C", str(b), "reset", "test/file")
        nested = wt / "nested"
        _init_repo(nested, remote_url="git@example.org:team/web.git")
        check(2, "git", "-C", "nested", "merge", "test/one")
        check(0, "git", "-C", "nested", "merge", "qa/one")
        _git(b, "remote", "remove", "origin")
        _git(b, "config", "xxn-loop.repo", "team/web")
        check(2, "git", "-C", str(b), "merge", "test/one")
        _git(b, "config", "--unset", "xxn-loop.repo")
        linked = self.root / "linked"
        _git(b, "worktree", "add", "-b", "loop/linked", str(linked))
        git_dir = _git(linked, "rev-parse", "--absolute-git-dir").stdout.strip()
        config = json.loads(cfg.read_text())
        config["repo_dirs"] = {"team/web": str(b)}
        cfg.write_text(json.dumps(config))
        check(2, "git", "--git-dir=" + git_dir, "merge", "test/one")
        check(0, "git", "--git-dir=" + git_dir, "merge", "qa/one")
        del config["repo_dirs"]
        config["repos_config"]["team/web"]["local_path"] = str(b)
        cfg.write_text(json.dumps(config))
        check(2, "git", "-C", str(b), "merge", "test/one")
        for role in ("搭档", "调度", "巡检", "修复", "跟进", "裁决", None):
            with self.subTest(role=role):
                self.assertFalse(evaluate_guard_command(
                    ["git", "push", "origin", "HEAD:test/one"], role, cwd=str(b), config_path=cfg,
                )[0])
        self.assertFalse(evaluate_guard_command(
            ["git", "merge", "test/one"], "搭档", cwd=str(linked), config_path=cfg,
        )[0])
        _git(b, "checkout", "-b", "feature")
        self.assertTrue(evaluate_guard_command(
            ["git", "merge", "test/one"], "搭档", cwd=str(b), config_path=cfg,
        )[0])
        self.assertFalse(evaluate_guard_command(
            ["git", "merge", "test/one"], "修复", cwd=str(b), config_path=cfg,
        )[0])

    def test_print_hook_paths_and_session_root_cli_scope(self) -> None:
        rc, out, err = self._invoke(["guard", "--print-hook-paths"], cwd=self.outside_dir)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertTrue(data["posix"].endswith(os.path.join("hooks", "loop-guard.sh")))
        self.assertTrue(data["powershell"].endswith(os.path.join("hooks", "loop-guard.ps1")))
        self.assertEqual(data["protocols"], ["auto", "exit-code", "decision-json", "cli"])
        self.assertEqual(check_no_host_call_table(out), [])

        # cd escape with env XXN_LOOP_SESSION_ROOT -> blocked rc=2
        rc_esc, out_esc, err_esc = self._invoke(
            ["guard", "--", "gh pr merge 1"], cwd=self.outside_dir, env_extra={"XXN_LOOP_SESSION_ROOT": str(self.stage_dir)}
        )
        self.assertEqual(rc_esc, 2, err_esc)
        self.assertEqual(json.loads(out_esc)["session_root_source"], "env")

        # Conflicting --session-root vs env -> fail-closed rc=2
        rc_conf, _, err_conf = self._invoke(
            ["guard", "--session-root", str(self.stage_dir), "--", "git status"],
            cwd=self.stage_dir,
            env_extra={"XXN_LOOP_SESSION_ROOT": str(self.partner_dir)},
        )
        self.assertEqual(rc_conf, 2)
        self.assertIn("冲突", err_conf)

        # --require-session-root without explicit root -> fail-closed rc=2
        rc_req, _, _ = self._invoke(["guard", "--require-session-root", "--", "git status"], cwd=self.stage_dir)
        self.assertEqual(rc_req, 2)

        # in_loop_home_invalid_role is controlled (role=None)
        rc_inv, out_inv, _ = self._invoke(["guard", "--", "git push origin loopwork/a"], cwd=self.invalid_dir)
        self.assertEqual(rc_inv, 2)
        self.assertIsNone(json.loads(out_inv)["role"])

    def test_command_directory_alias_scope_and_auto_protocol(self) -> None:
        outside, stage = str(self.outside_dir), str(self.stage_dir)
        for key in ("workdir", "working_directory"):
            for command, expected in (("gh pr merge 1", 2), ("git status", 0)):
                args = {"command": command, key: os.path.relpath(stage, outside)}
                for container in (args, json.dumps(args)):
                    raw = json.dumps({"hook_event_name": "PreToolUse", "cwd": outside, "tool_input": container})
                    rc, out, err = self._invoke(["guard", "--stdin-json", "--protocol", "auto"],
                                                cwd=self.outside_dir, stdin_text=raw)
                    self.assertEqual((rc, out), (expected, ""), (raw, err))
                    raw = json.dumps({"cwd": outside, "toolCall": {"args": container}})
                    rc, out, err = self._invoke(["guard", "--stdin-json", "--protocol", "auto"],
                                                cwd=self.outside_dir, stdin_text=raw)
                    self.assertEqual((rc, json.loads(out)["decision"]), (0, "deny" if expected else "allow"), err)
            for extra, command in (({"session_root": outside}, "git status"),
                                   ({"cwd": str(self.partner_dir)}, "loop init --env-only --confirm")):
                raw = json.dumps({**extra, "tool_input": {"command": command}, key: stage})
                rc, out, _ = self._invoke(["guard", "--stdin-json", "--protocol", "exit-code"],
                                          cwd=self.outside_dir, stdin_text=raw)
                self.assertEqual((rc, out), (2, ""), raw)

            raw = json.dumps({"tool_input": {key: ".", "Cwd": 1}})
            parsed = parse_hook_stdin_payload(raw, valid_shells=frozenset())
            self.assertEqual((parsed.kind, parsed.args_cwd), ("non_command_tool", None))
            self.assertEqual(self._invoke(["guard", "--stdin-json", "--protocol", "exit-code"],
                                          cwd=self.outside_dir, stdin_text=raw), (0, "", ""))

    def test_pretooluse_lowercase_tools_and_workdir(self) -> None:
        _init_repo(self.outside_dir)
        wt = self._claimed_worktree(self.outside_dir)
        relative = os.path.relpath(wt, self.outside_dir)
        force = "git push --dry-run --force . HEAD:refs/heads/loopwork/guard-check"
        cases = (
            ("bash", force, str(wt), "拦截 git 强推"),
            ("pwsh", "gh pr merge 1", relative, "写平台"),
            ("bash", force, ".", None),
            ("pwsh", "git status", str(wt), None),
        )
        for protocol in ("exit-code", "auto"):
            argv = ["guard", "--stdin-json", "--protocol", protocol]
            for tool, command, workdir, reason in cases:
                payload = json.dumps({
                    "hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(self.outside_dir),
                    "tool_input": {"command": command, "workdir": workdir, "timeout": 30, "description": "probe"},
                })
                with self.subTest(protocol=protocol, payload=payload):
                    rc, out, err = self._invoke(argv, cwd=self.root, stdin_text=payload)
                    self.assertEqual((rc, out), (2 if reason else 0, ""), err)
                    if reason:
                        self.assertIn(reason, err)
            for args in ({"command": ""}, {"file_path": "README.md"}):
                payload = json.dumps({
                    "hook_event_name": "PreToolUse", "tool_name": "read", "cwd": str(wt), "tool_input": args,
                })
                with self.subTest(protocol=protocol, payload=payload):
                    rc, out, err = self._invoke(argv, cwd=wt, stdin_text=payload)
                    self.assertEqual((rc, out), (0, ""), err)

    def test_directory_aliases_compare_canonical_paths(self) -> None:
        def parse(**fields):
            return parse_hook_stdin_payload(json.dumps({"command": "git status", **fields}), valid_shells=frozenset())

        outside = str(self.outside_dir)
        for key in ("Cwd", "workdir", "working_directory"):
            flat = parse(**{key: outside})
            self.assertEqual((flat.args_cwd, flat.inferred_protocol), (outside, "cli"))
        parse(cwd=outside, workdir=".", working_directory=None, tool_input={"cwd": outside, "Cwd": "./"})
        parse(cwd="C:/Root", workdir="child", toolCall={"args": {"working_directory": "c:/ROOT/CHILD"}})
        with self.assertRaisesRegex(ValueError, "工作目录别名冲突"):
            parse(workdir=outside, tool_input={"working_directory": str(self.stage_dir)})
        for value in ("", " .", ". ", "a\nb", "C:rel", r"\\.\pipe\foo", 42):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse(cwd=outside, workdir=value, tool_input={"working_directory": value})
        with self.assertRaises(ValueError):
            parse(workdir=".", working_directory=".")

    def test_stdin_json_valid_and_fail_closed(self) -> None:
        payload = json.dumps({
            "tool_input": {"command": "git push origin main"},
            "session_root": str(self.stage_dir),
            "cwd": str(self.outside_dir),
            "shell": "posix",
        })
        rc, out, _ = self._invoke(["guard", "--stdin-json"], cwd=self.outside_dir, stdin_text=payload)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out)["session_root_source"], "stdin")

        for raw in ("{not valid json", "[]", json.dumps({"cwd": str(self.stage_dir)}), json.dumps({"command": "git status", "shell": "fish"})):
            rc_b, _, err_b = self._invoke(["guard", "--stdin-json"], cwd=self.stage_dir, stdin_text=raw)
            self.assertEqual(rc_b, 2)
            self.assertIn("ERROR:", err_b)

    def test_desktop_protocol_in_managed_directories(self) -> None:
        for verb, expected in (("capabilities", 0), ("config-preview", 0), ("config-apply", 2), ("unknown", 2)):
            command = f"loop desktop {verb} --schema desktop.v1 --json"
            rc, _, err = self._invoke(["guard", "--", command], cwd=self.stage_dir)
            self.assertEqual(rc, expected, err)
        args = ["desktop", "config-apply", "--schema", "desktop.v1", "--json"]
        rc, out, _ = self._invoke(args, cwd=self.stage_dir, stdin_text="{}")
        self.assertEqual(rc, 2)
        self.assertIn("禁止保存", json.loads(out)["error"])
        rc, _, err = self._invoke(args, cwd=self.partner_dir, stdin_text="{}")
        self.assertEqual(rc, 1)
        self.assertIn("preview_id", err)

    def test_legacy_stage_dir_guard_refusal_verbatim_unchanged(self) -> None:
        expected_hint = "工作会话全周期只允许调用一次 loop receipt --brief <全限定key> --file <文件>"
        for subcmd, cmd in (
            ("merge", "loop merge --issue team/api#1 --unit 3.1"),
            ("close", "loop close --issue team/api#1"),
        ):
            with self.subTest(cmd=cmd):
                rc, out, err = self._invoke(["guard", "--shell", "posix", "--", cmd], cwd=self.stage_dir)
                self.assertEqual(rc, 2)
                data = json.loads(out)
                self.assertFalse(data["allowed"])
                self.assertEqual(data["reason"], f"阶段会话禁止执行 loop {subcmd}（R5-S1/I5）")
                self.assertEqual(data["hint"], expected_hint)
                self.assertEqual(err.strip(), f"GUARD BLOCKED: 阶段会话禁止执行 loop {subcmd}（R5-S1/I5）（{expected_hint}）")

        safe_git_ctx = _static_resolver(
            GitContext(is_git_repo=True, current_branch="loopwork/team+api-1-3.1-r1", remote="origin")
        )
        ok_push, _reason_push, hint_push = evaluate_guard_command(
            "git push origin main",
            role="阶段",
            shell="posix",
            git_context_resolver=safe_git_ctx,
            management_hint="请切回主检出目录 /tmp/main 或搭档/调度角色目录",
        )
        self.assertFalse(ok_push)
        self.assertNotIn("主检出", hint_push)

    def test_static_contracts_and_lazy_imports(self) -> None:
        guard_files = sorted((SRC_DIR / "xxn_lite_loop").glob("guard*.py"))
        self.assertEqual([p.name for p in guard_files], ["guard.py", "guard_git.py", "guard_hook.py"])
        for path in guard_files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(check_no_host_call_table(text), [], f"Forbidden host brand in {path.name}")

        for sym in ("GitContext", "GuardDecision", "GuardScope", "evaluate_guard_command", "hook_script_paths", "resolve_git_context", "resolve_guard_scope", "cmd_guard"):
            self.assertTrue(hasattr(guard_mod, sym), f"guard.py missing {sym}")
        self.assertTrue(hasattr(tooling_mod, "cmd_where"))
        self.assertTrue(hasattr(loop_mod, "main"))

        probe = (
            "import json, sys\n"
            "from xxn_lite_loop.loop import main\n"
            "rc1 = main(['guard', '--shell', 'posix', '--', 'git status'])\n"
            "rc2 = main(['guard', '--shell', 'posix', '--', 'loop pr create --brief o/r#1:brief:3.1#1 --title t'])\n"
            "heavy = sorted(m for m in sys.modules if m in {\n"
            "  'xxn_lite_loop.schema', 'xxn_lite_loop.patrol_probe',\n"
            "  'xxn_lite_loop.engine', 'xxn_lite_loop.forge_github', 'xxn_lite_loop.forge_gitlab',\n"
            "  'xxn_lite_loop.forge_factory', 'xxn_lite_loop.receipt', 'xxn_lite_loop.commands_partner',\n"
            "  'xxn_lite_loop.commands_pr', 'xxn_lite_loop.store', 'xxn_lite_loop.write_ops'\n"
            "})\n"
            "print(json.dumps({'rc1': rc1, 'rc2': rc2, 'heavy': heavy}))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(SRC_DIR), "XXN_LOOP_HOME": str(self.loop_home)}
        proc = subprocess.run([sys.executable, "-c", probe], cwd=str(self.stage_dir), capture_output=True, text=True, env=env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual((data["rc1"], data["rc2"], data["heavy"]), (0, 0, []))


    def test_te5_pure_help_and_version_allowlist_and_anti_bypass_matrix(self) -> None:
        self.assertNotIn("--version", guard_mod._LOOP_READONLY_CMDS)

        all_roles: tuple[str | None, ...] = ("阶段", "修复", "调度", "搭档", "巡检", "跟进", "裁决", None)
        parser = loop_mod.build_parser()
        sub_act = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        public_top = sorted(set(sub_act.choices.keys()) - {"problem", "ask"})

        for role in all_roles:
            ok_v, reason_v, _ = evaluate_guard_command("loop --version", role=role, shell="posix")
            self.assertTrue(ok_v, f"loop --version must be allowed for role={role!r}: {reason_v}")
            ok_vg, reason_vg, _ = evaluate_guard_command("loop --forge fake --version", role=role, shell="posix")
            self.assertTrue(ok_vg, f"loop --forge fake --version must be allowed for role={role!r}: {reason_vg}")
            for cmd in public_top:
                for flag in ("-h", "--help"):
                    ok_h, reason_h, _ = evaluate_guard_command(f"loop {cmd} {flag}", role=role, shell="posix")
                    self.assertTrue(ok_h, f"loop {cmd} {flag} must be allowed for role={role!r}: {reason_h}")

        second_level_cmds = [
            "pr create",
            "config show", "config check", "config plan-defaults", "config template",
            "record intake", "record plan", "record run", "record confirm", "record ask",
            "record bell", "record follow", "record problem", "record patrol",
            "follow cursor", "follow check-reply", "follow poll", "follow send", "follow fetch-media",
            "retro metrics", "retro validate", "retro redact", "retro apply",
            "template design", "template brief", "template receipt", "template ruling",
            "template bell", "template plan", "template confirm", "template retro", "template follow",
        ]
        for role in all_roles:
            for sub in second_level_cmds:
                for flag in ("-h", "--help"):
                    ok_s, reason_s, _ = evaluate_guard_command(f"loop {sub} {flag}", role=role, shell="posix")
                    self.assertTrue(ok_s, f"loop {sub} {flag} must be allowed for role={role!r}: {reason_s}")

        for role in all_roles:
            for forb in ("loop problem --help", "loop problem -h", "loop ask --help", "loop ask -h"):
                ok_f, _, _ = evaluate_guard_command(forb, role=role, shell="posix")
                self.assertFalse(ok_f, f"{forb!r} must be blocked for role={role!r}")

            for bad_universal in (
                "loop unknown --help",
                "loop record -- --help",
                "loop --version --extra",
                "loop pr unknown --help",
                "loop record unknown --help",
            ):
                ok_u, _, _ = evaluate_guard_command(bad_universal, role=role, shell="posix")
                self.assertFalse(ok_u, f"{bad_universal!r} must be blocked for role={role!r}")

            ok_ra, _, _ = evaluate_guard_command("loop record ask --body --help", role=role, shell="posix")
            self.assertEqual(ok_ra, role == "调度", f"record ask --body --help unexpected for role={role!r}")

            ok_ma, _, _ = evaluate_guard_command("loop merge --action merge:o/r#1:3.1#1 --help", role=role, shell="posix")
            self.assertEqual(ok_ma, role == "调度", f"merge --action ... --help unexpected for role={role!r}")

            ok_fs, _, _ = evaluate_guard_command("loop follow send --issue o/r#1 --help", role=role, shell="posix")
            self.assertEqual(ok_fs, role in {"跟进", "搭档"}, f"follow send ... --help unexpected for role={role!r}")

            ok_ret, _, _ = evaluate_guard_command("loop retro apply --file r.json --help", role=role, shell="posix")
            self.assertEqual(ok_ret, role == "搭档", f"retro apply ... --help unexpected for role={role!r}")

        rc_ok, out_ok, _ = self._invoke(["guard", "--shell", "posix", "--", "loop record confirm --help"], cwd=self.stage_dir)
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertTrue(json.loads(out_ok)["allowed"])
        rc_blk, out_blk, _ = self._invoke(["guard", "--shell", "posix", "--", "loop record ask --body --help"], cwd=self.stage_dir)
        self.assertEqual(rc_blk, 2, out_blk)
        self.assertFalse(json.loads(out_blk)["allowed"])


if __name__ == "__main__":
    unittest.main()
