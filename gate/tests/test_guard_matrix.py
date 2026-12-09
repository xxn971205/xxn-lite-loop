"""Comprehensive 5.10 `loop guard` matrix tests (PR 2A: B1, B-3, B-4, R3 configs, wrappers, CLI scope)."""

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


class TestGuardProbeBaseline69(unittest.TestCase):
    """Verify all 69 scenarios from Phase 0 `guard-probe.txt` with exact target verdicts."""

    def test_all_69_probe_cases(self) -> None:
        safe_git_ctx = _static_resolver(
            GitContext(is_git_repo=True, current_branch="loopwork/team+api-1-3.1-r1", remote="origin")
        )
        # (role, expected_allow, cmd) — ordered 1..69 matching guard-probe.txt
        cases: list[tuple[str, bool, str]] = [
            # 1-19: B1 git push bypasses -> ALL BLOCK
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
            # 20-23: Valid non-force loopwork/* pushes -> ALLOW
            ("阶段", True, "git push origin loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push -u origin loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push origin HEAD:refs/heads/loopwork/team+api-1-3.1-r1"),
            ("阶段", True, "git push origin HEAD:loopwork/team+api-1-3.1-r1"),
            # 24-27: Follow role read-only git -> ALLOW
            ("跟进", True, "git log -n 5"),
            ("跟进", True, "git diff HEAD~1"),
            ("跟进", True, "git show HEAD"),
            ("跟进", True, "git status"),
            # 28-32: Follow role write git -> BLOCK
            ("跟进", False, "git commit -m fix"),
            ("跟进", False, "git push origin loopwork/x"),
            ("跟进", False, "git checkout -b hack"),
            ("跟进", False, "git reset --hard HEAD~1"),
            ("跟进", False, "git tag v1"),
            # 33-37: gh/glab write with and without global flags -> BLOCK
            ("阶段", False, "gh pr create --title x --body y"),
            ("阶段", False, "gh --repo a/b pr merge 1"),
            ("阶段", False, "gh -R a/b issue comment 1 --body hi"),
            ("阶段", False, "glab -R a/b mr merge 1"),
            ("阶段", False, "glab --repo a/b issue note 1 -m hi"),
            # 38-39: Follow role gh/glab read -> ALLOW
            ("跟进", True, "gh pr view 1"),
            ("跟进", True, "glab mr list"),
            # 40-43: uv / python -m invoking loop -> BLOCK
            ("阶段", False, "uv run loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "uv run --locked loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "python3 -m xxn_lite_loop close --issue a/b#1 --result 完成"),
            ("阶段", False, "python -m xxn_lite_loop.cli record confirm --issue a/b#1"),
            # 44-48: Transparent wrappers -> BLOCK
            ("阶段", False, "rtk git push --force origin main"),
            ("阶段", False, "rtk bypass git push origin main"),
            ("阶段", False, "env FOO=1 git push origin main"),
            ("阶段", False, "command git push origin main"),
            ("阶段", False, "nohup gh pr merge 1"),
            # 49-54: HTTP clients (GET allowed, platform write blocked, non-platform POST allowed for 阶段)
            ("阶段", True, "curl -s https://api.github.com/repos/a/b/issues/1"),
            ("阶段", True, "curl -X GET https://api.github.com/repos/a/b/issues/1"),
            ("阶段", False, "curl -X POST https://gitlab.internal.corp/api/v4/projects/1/issues"),
            ("阶段", True, "curl -X POST https://example.com/health"),
            ("阶段", False, "Invoke-RestMethod -Uri https://api.github.com/repos/a/b/issues -Method Post"),
            ("阶段", False, "Invoke-WebRequest -Method Delete https://gitlab.corp/api/v4/projects/1/issues/2"),
            # 55-58: gh api write vs read
            ("阶段", False, "gh api repos/a/b/issues/1/comments -X POST"),
            ("阶段", False, "gh api --method=POST repos/a/b/issues/1/comments"),
            ("阶段", False, "gh api -f body=hi repos/a/b/issues/1/comments"),
            ("阶段", True, "gh api repos/a/b/issues/1"),
            # 59-62: AUTO_CLOSE_RE and quoting
            ("阶段", False, "git commit -m 'fix #123'"),
            ("阶段", True, "git commit -m 'Loop: a/b#123'"),
            ("阶段", True, "echo 'git push --force origin main'"),
            ("阶段", True, "git log --grep='Closes #1'"),
            # 63-69: Role matrix & multi-segment
            ("阶段", False, "cd /tmp && git push origin main"),
            ("搭档", False, "git push origin main"),
            ("裁决", True, "git commit -m 'normal'"),
            ("裁决", False, "git push origin loopwork/x"),
            ("复盘", False, "git push origin loopwork/x"),
            ("巡检", False, "git push origin loopwork/x"),
            ("调度", False, "git push origin loopwork/x"),
        ]
        self.assertEqual(len(cases), 69)
        for idx, (role, expected_allow, cmd) in enumerate(cases, start=1):
            with self.subTest(probe=idx, role=role, cmd=cmd):
                ok, reason, _ = evaluate_guard_command(
                    cmd,
                    role=role,
                    shell="auto",
                    git_context_resolver=safe_git_ctx,
                )
                self.assertEqual(ok, expected_allow, f"Probe #{idx} ({role}) {cmd!r}: got ok={ok}, reason={reason}")


class TestGitPushImplicitAndR3Configs(unittest.TestCase):
    """Dual-layer tests (real temporary `git init` repo + injected resolver) for B-3 & R3 configs."""

    def test_real_git_repo_implicit_push_and_r3_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo, branch="loopwork/team+api-1-3.1", remote_url="https://gitlab.corp/team/api.git")

            # 1. No upstream on simple push.default -> BLOCK implicit push
            ok_no_up, reason_no_up, hint = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_no_up, reason_no_up)
            self.assertIn("loopwork/", hint)

            # 2. Configure upstream to loopwork/* -> ALLOW implicit push
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.remote", "origin")
            _git(repo, "config", "branch.loopwork/team+api-1-3.1.merge", "refs/heads/loopwork/team+api-1-3.1")
            ok_up, reason_up, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertTrue(ok_up, f"Expected allow for confirmed loopwork upstream, got {reason_up}")
            ok_up_orig, reason_up_orig, _ = evaluate_guard_command("git push origin", role="阶段", cwd=str(repo))
            self.assertTrue(ok_up_orig, reason_up_orig)

            # 3. Real repo remote.origin.mirror=true -> BLOCK (implicit AND explicit)
            _git(repo, "config", "--bool", "remote.origin.mirror", "true")
            ok_mir1, reason_mir1, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_mir1, reason_mir1)
            self.assertIn("mirror", reason_mir1.lower())
            ok_mir2, _, _ = evaluate_guard_command("git push origin HEAD:loopwork/a", role="阶段", cwd=str(repo))
            self.assertFalse(ok_mir2)
            _git(repo, "config", "--unset", "remote.origin.mirror")

            # 4. Inline `-c remote.origin.mirror=true` -> BLOCK
            ok_cmir, reason_cmir, _ = evaluate_guard_command(
                "git -c remote.origin.mirror=true push origin HEAD:loopwork/a",
                role="阶段",
                cwd=str(repo),
            )
            self.assertFalse(ok_cmir, reason_cmir)

            # 5. Real repo push.followTags=true -> BLOCK without --no-follow-tags, ALLOW with --no-follow-tags
            _git(repo, "config", "--bool", "push.followTags", "true")
            ok_ft1, reason_ft1, _ = evaluate_guard_command("git push", role="阶段", cwd=str(repo))
            self.assertFalse(ok_ft1, reason_ft1)
            self.assertIn("followTags", reason_ft1)
            ok_ft2, _, _ = evaluate_guard_command("git push origin HEAD:loopwork/a", role="阶段", cwd=str(repo))
            self.assertFalse(ok_ft2)
            ok_nft1, reason_nft1, _ = evaluate_guard_command("git push --no-follow-tags", role="阶段", cwd=str(repo))
            self.assertTrue(ok_nft1, reason_nft1)
            ok_nft2, reason_nft2, _ = evaluate_guard_command(
                "git push --no-follow-tags origin HEAD:loopwork/a", role="阶段", cwd=str(repo)
            )
            self.assertTrue(ok_nft2, reason_nft2)
            _git(repo, "config", "--unset", "push.followTags")

            # 6. Inline `-c push.followTags=true`, CLI `--follow-tags`, `--tags`, and last-flag-wins
            self.assertFalse(evaluate_guard_command("git -c push.followTags=true push", role="阶段", cwd=str(repo))[0])
            self.assertTrue(
                evaluate_guard_command("git -c push.followTags=true push --no-follow-tags", role="阶段", cwd=str(repo))[0]
            )
            self.assertFalse(evaluate_guard_command("git push --follow-tags origin HEAD:loopwork/a", role="阶段", cwd=str(repo))[0])
            self.assertFalse(evaluate_guard_command("git push --tags origin HEAD:loopwork/a", role="阶段", cwd=str(repo))[0])
            self.assertTrue(
                evaluate_guard_command("git push --follow-tags --no-follow-tags origin HEAD:loopwork/a", role="阶段", cwd=str(repo))[0]
            )
            self.assertFalse(
                evaluate_guard_command("git push --no-follow-tags --follow-tags origin HEAD:loopwork/a", role="阶段", cwd=str(repo))[0]
            )

            # 7. remote.origin.push refspecs: safe all-loopwork vs dangerous (+, :, *, mixed main)
            _git(repo, "config", "--add", "remote.origin.push", "HEAD:refs/heads/loopwork/a")
            _git(repo, "config", "--add", "remote.origin.push", "HEAD:refs/heads/loopwork/b")
            self.assertTrue(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--add", "remote.origin.push", "HEAD:refs/heads/main")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset-all", "remote.origin.push")

            for bad_spec in ("refs/heads/*:refs/heads/loopwork/*", "+HEAD:loopwork/a", ":loopwork/a"):
                _git(repo, "config", "--replace-all", "remote.origin.push", bad_spec)
                self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0], f"Must block {bad_spec}")
            _git(repo, "config", "--unset-all", "remote.origin.push")

            # Inline `-c remote.origin.push=+HEAD:main`
            self.assertFalse(evaluate_guard_command("git -c remote.origin.push=+HEAD:main push", role="阶段", cwd=str(repo))[0])

            # 8. push.default=matching (repo config AND inline `-c`)
            _git(repo, "config", "push.default", "matching")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            _git(repo, "config", "--unset", "push.default")
            self.assertFalse(evaluate_guard_command("git -c push.default=matching push", role="阶段", cwd=str(repo))[0])

            # 9. Custom default branch (`develop`) via refs/remotes/origin/HEAD -> BLOCK explicit & implicit
            head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
            _git(repo, "update-ref", "refs/remotes/origin/develop", head_sha)
            _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
            ctx = resolve_git_context(str(repo))
            self.assertEqual(ctx.default_branch, "develop")
            self.assertIn("gitlab.corp", ctx.remote_hosts)
            ok_dev1, reason_dev1, _ = evaluate_guard_command("git push origin develop", role="阶段", cwd=str(repo))
            self.assertFalse(ok_dev1)
            self.assertIn("保护分支", reason_dev1)
            ok_dev2, reason_dev2, _ = evaluate_guard_command("git push origin HEAD:develop", role="阶段", cwd=str(repo))
            self.assertFalse(ok_dev2)
            self.assertIn("保护分支", reason_dev2)
            # Implicit push when checked out on develop with upstream develop
            _git(repo, "checkout", "-b", "develop")
            _git(repo, "config", "branch.develop.remote", "origin")
            _git(repo, "config", "branch.develop.merge", "refs/heads/develop")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])

            # 10. Detached HEAD -> BLOCK implicit push AND `git push origin HEAD`
            _git(repo, "checkout", "--detach", "HEAD")
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(repo))[0])
            self.assertFalse(evaluate_guard_command("git push origin HEAD", role="阶段", cwd=str(repo))[0])
            # Explicit destination `HEAD:loopwork/ok` still allowed even from detached HEAD
            self.assertTrue(evaluate_guard_command("git push origin HEAD:loopwork/ok", role="阶段", cwd=str(repo))[0])

            # 11. Non-git directory -> BLOCK implicit push
            non_git = root / "not-a-repo"
            non_git.mkdir()
            self.assertFalse(evaluate_guard_command("git push", role="阶段", cwd=str(non_git))[0])

            # 12. Chained `git -C` & `--git-dir` pointing to real repo
            sub = root / "sub"
            sub.mkdir()
            _git(repo, "checkout", "loopwork/team+api-1-3.1")
            ok_chained, reason_ch, _ = evaluate_guard_command(
                f"git -C {root} -C repo push", role="阶段", cwd=str(sub)
            )
            self.assertTrue(ok_chained, reason_ch)
            self.assertFalse(
                evaluate_guard_command(f"git --git-dir={repo / '.git'} push origin develop", role="阶段", cwd=str(sub))[0]
            )

    def test_injected_resolver_edge_cases_and_push_options(self) -> None:
        # Custom default branch `trunk`, extra_protected_branches, refs/tags, short clusters, value opts
        ctx = GitContext(
            is_git_repo=True,
            current_branch="loopwork/fix-1",
            remote="origin",
            default_branch="trunk",
            resolved_push_target="loopwork/fix-1",
        )
        res = _static_resolver(ctx)
        self.assertTrue(evaluate_guard_command("git push", role="修复", git_context_resolver=res)[0])
        self.assertTrue(evaluate_guard_command("git push origin HEAD", role="修复", git_context_resolver=res)[0])
        self.assertTrue(
            evaluate_guard_command("git push -o ci.skip --push-option=mr.create origin loopwork/fix-1", role="修复", git_context_resolver=res)[0]
        )
        self.assertFalse(evaluate_guard_command("git push origin trunk", role="修复", git_context_resolver=res)[0])
        self.assertFalse(evaluate_guard_command("git push origin refs/tags/v1.0", role="修复", git_context_resolver=res)[0])
        self.assertFalse(evaluate_guard_command("git push -du origin loopwork/fix-1", role="修复", git_context_resolver=res)[0])
        self.assertFalse(evaluate_guard_command("git push --prune origin loopwork/fix-1", role="修复", git_context_resolver=res)[0])
        self.assertFalse(evaluate_guard_command("git push origin feature/plain", role="修复", git_context_resolver=res)[0])
        self.assertFalse(
            evaluate_guard_command(
                "git push origin release", role="修复", git_context_resolver=res, extra_protected_branches=["release"]
            )[0]
        )

        # Implicit push targeting loop/* baseline -> BLOCK
        loop_ctx = _static_resolver(
            GitContext(is_git_repo=True, current_branch="loop/team+api-1", remote="origin", resolved_push_target="loop/team+api-1")
        )
        self.assertFalse(evaluate_guard_command("git push", role="阶段", git_context_resolver=loop_ctx)[0])
        self.assertFalse(evaluate_guard_command("git push origin HEAD", role="阶段", git_context_resolver=loop_ctx)[0])


class TestForgeCliAndHttpMatrix(unittest.TestCase):
    """Test B-4: gh/glab flags & api methods, HTTPie, self-hosted GraphQL, localhost allow, follow HTTP block."""

    def test_gh_and_glab_global_flags_and_api_methods(self) -> None:
        allowed = [
            "gh api -X GET repos/a/b/issues -f state=open",
            "gh api --method=GET repos/a/b/issues --field per_page=50",
            "gh api -XGET repos/a/b/issues -F page=1",
            "gh api -X HEAD repos/a/b/issues",
            "gh -R a/b api -X GET repos/a/b/issues -f state=open",
            "gh api repos/a/b/issues/1",
            "glab api projects/1/issues -X GET -f state=opened",
            "glab -H gitlab.corp api projects/1/issues",
            "gh pr list --search 'Fixes #1'",
            "glab mr view 12",
        ]
        for cmd in allowed:
            with self.subTest(allow_cmd=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertTrue(ok, f"Expected allow for {cmd!r}, got {reason}")

        blocked = [
            "gh api repos/a/b/issues/1/comments -f body=hi",
            "gh api repos/a/b/issues/1/comments -F body=@note.md",
            "gh api repos/a/b/issues/1/comments --field=body=hi",
            "gh api repos/a/b/issues/1/comments --raw-field body=hi",
            "gh api --method=POST repos/a/b/issues/1/comments",
            "gh api -XPOST repos/a/b/issues/1/comments",
            "gh api -X PATCH repos/a/b/issues/1",
            "gh api -X DELETE repos/a/b/issues/1",
            "gh api -X GET --input payload.json repos/a/b/issues/1",
            "gh -R a/b api repos/a/b/issues/1/comments -f body=hi",
            "glab -H gitlab.corp api projects/1/issues -f title=hi",
            "glab --hostname=gitlab.corp mr merge 5",
            "gh label create urgent",
        ]
        for cmd in blocked:
            with self.subTest(block_cmd=cmd):
                ok, _, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertFalse(ok, f"Expected block for {cmd!r}")

    def test_http_clients_httpie_graphql_self_hosted_and_follow_role(self) -> None:
        self_hosted_resolver = _static_resolver(
            GitContext(is_git_repo=True, remote_hosts=("git.corp.internal",))
        )
        # HTTPie positional method & request body vs query/headers
        self.assertFalse(
            evaluate_guard_command("http POST https://api.github.com/repos/a/b/issues title=hi", role="阶段")[0]
        )
        self.assertFalse(
            evaluate_guard_command("http https://api.github.com/repos/a/b/issues title=hi", role="阶段")[0]
        )
        self.assertFalse(
            evaluate_guard_command("http https://api.github.com/repos/a/b/issues count:=1", role="阶段")[0]
        )
        self.assertFalse(
            evaluate_guard_command("http https://api.github.com/repos/a/b/issues file@a.txt", role="阶段")[0]
        )
        self.assertTrue(
            evaluate_guard_command(
                "http https://api.github.com/repos/a/b/issues state==open Authorization:Bearer", role="阶段"
            )[0]
        )
        self.assertTrue(
            evaluate_guard_command("http GET https://api.github.com/repos/a/b/issues state==open", role="阶段")[0]
        )

        # Self-hosted GitLab GraphQL discovered via git remote -v -> BLOCK
        self.assertFalse(
            evaluate_guard_command(
                "curl -X POST https://git.corp.internal/api/graphql -d '{\"query\":\"mutation{}\"}'",
                role="阶段",
                git_context_resolver=self_hosted_resolver,
            )[0]
        )
        self.assertFalse(
            evaluate_guard_command(
                "http https://git.corp.internal/api/graphql query='mutation{}'",
                role="阶段",
                git_context_resolver=self_hosted_resolver,
            )[0]
        )
        # Localhost GraphQL & non-forge business API POST -> ALLOW for 阶段/修复
        self.assertTrue(
            evaluate_guard_command(
                "curl -X POST http://localhost:8080/graphql -d '{\"query\":\"{ok}\"}'",
                role="阶段",
                git_context_resolver=self_hosted_resolver,
            )[0]
        )
        self.assertTrue(
            evaluate_guard_command(
                "http POST http://127.0.0.1:8080/graphql query='{ok}'",
                role="修复",
                git_context_resolver=self_hosted_resolver,
            )[0]
        )
        self.assertTrue(
            evaluate_guard_command(
                "curl -X POST https://api.myapp.example/graphql -d '{\"query\":\"{ok}\"}'",
                role="阶段",
                git_context_resolver=self_hosted_resolver,
            )[0]
        )
        # Config-registered forge host -> BLOCK GraphQL POST
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "loop-config.json"
            cfg.write_text(json.dumps({"owner": "alice", "forge": {"host": "gitlab.custom.dev"}}), encoding="utf-8")
            self.assertFalse(
                evaluate_guard_command(
                    "curl -X POST https://gitlab.custom.dev/api/graphql -d '{}'",
                    role="阶段",
                    config_path=cfg,
                )[0]
            )
            # Loopback in config is ignored
            cfg_local = Path(tmp) / "local-config.json"
            cfg_local.write_text(json.dumps({"owner": "alice", "forge_host": "localhost"}), encoding="utf-8")
            self.assertTrue(
                evaluate_guard_command(
                    "curl -X POST http://localhost:8080/graphql -d '{}'",
                    role="阶段",
                    config_path=cfg_local,
                )[0]
            )

        # Follow role blocks ANY write HTTP (even localhost / non-platform), allows GET
        for cmd in (
            "curl -X POST http://localhost:8080/graphql -d '{}'",
            "curl -X POST https://example.com/health",
            "curl -sSLXPOST https://api.github.com/repos/a/b/issues",
            "curl -sd '{}' https://api.github.com/repos/a/b/issues",
            "http POST http://localhost:3000/items name=x",
            "wget --post-data='a=1' https://example.com/hook",
            "irm -Method Put https://example.com/item/1",
            "irm -Meth Post https://api.github.com/repos/a/b/issues",
        ):
            self.assertFalse(evaluate_guard_command(cmd, role="跟进")[0], f"Follow must block {cmd!r}")
        self.assertFalse(
            evaluate_guard_command("curl -sSLXPOST https://api.github.com/repos/a/b/issues", role="阶段")[0]
        )
        self.assertFalse(
            evaluate_guard_command("irm -Meth Post https://api.github.com/repos/a/b/issues", role="阶段")[0]
        )
        for cmd in (
            "curl -s http://localhost:8080/health",
            "curl -G -d 'q=1' https://api.github.com/search/issues",
            "http https://example.com/status page==1",
            "wget https://example.com/log.txt",
            "iwr https://api.github.com/repos/a/b/issues/1",
        ):
            self.assertTrue(evaluate_guard_command(cmd, role="跟进")[0], f"Follow should allow GET {cmd!r}")


class TestPowerShellWrappersFollowGitAndLoopDoctor(unittest.TestCase):
    """Test PowerShell dynamic exec, wrappers + depth cap, follow git whitelist, and loop doctor rules."""

    def test_powershell_dynamic_exec_encoded_and_start_process(self) -> None:
        blocked = [
            "powershell -EncodedCommand SQBFAFgA",
            "pwsh -enc SQBFAFgA",
            "pwsh -ec SQBFAFgA",
            "powershell -e SQBFAFgA",
            "pwsh -EncodedCommand:SQBFAFgA",
            "pwsh -e=SQBFAFgA",
            "powershell -ExecutionPolicy Bypass -enc SQBFAFgA",
            "iex 'gh pr merge 1'",
            "Invoke-Expression 'git status'",
            "& $cmd pr merge 1",
            "&$cmd",
            ". $script",
            "Start-Process -FilePath $prog -ArgumentList 'pr merge 1'",
            "Start-Process -FilePath:$prog",
            "Start-Process -FilePath=git -ArgumentList=$args",
            "Start-Process git $args",
            "saps -File:gh -Args:'pr merge 1'",
            "Start-Process -FilePath:git -ArgumentList:'push --force origin loopwork/a'",
            'Start-Process git -ArgumentList "push", "--force", "origin", "main"',
            'Start-Process git -ArgumentList @("push", "-f", "origin", "main")',
        ]
        for cmd in blocked:
            with self.subTest(ps_block=cmd):
                ok, _, _ = evaluate_guard_command(cmd, role="阶段", shell="powershell")
                self.assertFalse(ok, f"Expected block for PowerShell {cmd!r}")

        # Must NOT false-positive on -ExecutionPolicy / -ep or static safe Start-Process
        allowed = [
            "powershell -ExecutionPolicy Bypass -File scripts/build.ps1",
            "pwsh -ep Bypass -Command 'git status'",
            "Start-Process -FilePath:git -ArgumentList:'status'",
            "saps git -Args status",
        ]
        for cmd in allowed:
            with self.subTest(ps_allow=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段", shell="powershell")
                self.assertTrue(ok, f"Unexpected block for {cmd!r}: {reason}")

    def test_wrappers_cwd_propagation_and_depth_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, branch="loopwork/w-1")
            _git(repo, "config", "branch.loopwork/w-1.remote", "origin")
            _git(repo, "config", "branch.loopwork/w-1.merge", "refs/heads/loopwork/w-1")
            # Positive control: safe loopwork/* repo allows env -C / sudo -D git push
            self.assertTrue(evaluate_guard_command(f"env -C {repo} git push", role="阶段", cwd=tmp)[0])
            self.assertTrue(evaluate_guard_command(f"sudo -D {repo} git push", role="阶段", cwd=tmp)[0])
            _git(repo, "config", "--bool", "remote.origin.mirror", "true")
            # Negative control: mirror=true repo blocks env -C / sudo -D git push
            self.assertFalse(evaluate_guard_command(f"env -C {repo} git push", role="阶段", cwd=tmp)[0])
            self.assertFalse(evaluate_guard_command(f"sudo -D {repo} git push", role="阶段", cwd=tmp)[0])

        # command -v / -V is read-only lookup -> ALLOW; command <write> -> BLOCK
        self.assertTrue(evaluate_guard_command("command -v git", role="阶段")[0])
        self.assertTrue(evaluate_guard_command("command -V gh", role="阶段")[0])
        self.assertFalse(evaluate_guard_command("command gh pr merge 1", role="阶段")[0])

        # Wrappers & python/uv variants
        for cmd in (
            "rtk git push --force origin loopwork/a",
            "rtk bypass gh pr merge 1",
            "env -i -u HOME FOO=1 git push origin main",
            "env -S 'FOO=1 git push origin main'",
            "nohup git push origin main",
            "time -p gh issue close 1",
            "exec git push origin main",
            "builtin eval 'git status'",
            "sudo -u root git push origin main",
            "sh -lc 'git push origin main'",
            "bash -ec 'gh pr merge 1'",
            "zsh -c 'git push --delete origin feat'",
            "uv run --locked --no-sync --quiet loop close --issue a/b#1 --result 完成",
            "uv run --locked -- python3 -m xxn_lite_loop.loop close --issue a/b#1 --result 完成",
            "py -3 -m xxn_lite_loop close --issue a/b#1 --result 完成",
            "python3 src/xxn_lite_loop/loop.py close --issue a/b#1 --result 完成",
        ):
            with self.subTest(wrapper=cmd):
                self.assertFalse(evaluate_guard_command(cmd, role="阶段")[0], f"Wrapper must block {cmd!r}")

        # Depth limit > 8 fail-closed even for benign inner command
        deep = "rtk " * 9 + "git status"
        ok_deep, reason_deep, _ = evaluate_guard_command(deep, role="阶段")
        self.assertFalse(ok_deep)
        self.assertIn("递归", reason_deep)

    def test_follow_role_git_readonly_whitelist(self) -> None:
        allowed = [
            "git status",
            "git log --oneline -n 5",
            "git diff HEAD~1",
            "git show HEAD",
            "git rev-parse HEAD",
            "git blame README.md",
            "git grep TODO",
            "git branch",
            "git branch -a",
            "git branch -l 'loopwork/*'",
            "git branch --show-current",
            "git tag",
            "git tag -l 'v*'",
            "git tag -v v1.0",
            "git remote -v",
            "git remote show origin",
            "git remote get-url origin",
            "git config --get user.name",
            "git config --list",
            "git stash list",
            "git stash show",
        ]
        for cmd in allowed:
            with self.subTest(follow_allow=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertTrue(ok, f"Follow should allow {cmd!r}, got {reason}")

        blocked = [
            "git commit -m 'msg'",
            "git push origin loopwork/a",
            "git add .",
            "git rm foo.txt",
            "git mv a b",
            "git checkout -b hack",
            "git switch main",
            "git reset --hard HEAD~1",
            "git revert HEAD",
            "git rebase main",
            "git merge feat",
            "git cherry-pick abc123",
            "git clean -fd",
            "git pull",
            "git fetch origin",
            "git init",
            "git clone https://github.com/a/b.git",
            "git branch new-branch",
            "git branch -D old-branch",
            "git tag v1.0",
            "git tag -d v1.0",
            "git remote add evil https://evil.test/r.git",
            "git config user.name hacker",
            "git stash",
            "git stash pop",
        ]
        for cmd in blocked:
            with self.subTest(follow_block=cmd):
                ok, _, _ = evaluate_guard_command(cmd, role="跟进")
                self.assertFalse(ok, f"Follow must block {cmd!r}")

    def test_loop_doctor_and_write_host_yaml_permissions(self) -> None:
        all_roles: tuple[str | None, ...] = ("搭档", "调度", "巡检", "阶段", "修复", "裁决", "跟进", "复盘", None)
        for role in all_roles:
            ok_ro, reason_ro, _ = evaluate_guard_command("loop doctor", role=role)
            self.assertTrue(ok_ro, f"Read-only loop doctor must be allowed for {role!r}: {reason_ro}")

            for write_cmd in ("loop doctor --write-host-yaml", "loop doctor --strict-host --write-host-yaml=true"):
                ok_w, _, _ = evaluate_guard_command(write_cmd, role=role)
                if role == "搭档":
                    self.assertTrue(ok_w, f"Partner must be allowed: {write_cmd}")
                else:
                    self.assertFalse(ok_w, f"Role {role!r} must be blocked on {write_cmd}")


class TestCmdGuardCliAndScope(unittest.TestCase):
    """Test `cmd_guard` CLI flags, session-root locking, stdin-json, and --print-hook-paths."""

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

    def test_print_hook_paths(self) -> None:
        rc, out, err = self._invoke(["guard", "--print-hook-paths"], cwd=self.outside_dir)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertTrue(data["posix"].endswith(os.path.join("hooks", "loop-guard.sh")))
        self.assertTrue(data["powershell"].endswith(os.path.join("hooks", "loop-guard.ps1")))
        self.assertEqual(data["posix_exists"], Path(data["posix"]).is_file())
        self.assertEqual(data["powershell_exists"], Path(data["powershell"]).is_file())
        self.assertEqual(data["protocols"], ["auto", "exit-code", "decision-json", "cli"])
        self.assertEqual(check_no_host_call_table(out), [])

    def test_session_root_prevents_cd_escape_and_fail_closed_cases(self) -> None:
        # 1. cd /tmp (outside_dir) while XXN_LOOP_SESSION_ROOT points to stage_dir -> STILL BLOCKED (rc=2)
        rc, out, err = self._invoke(
            ["guard", "--", "gh pr merge 1"],
            cwd=self.outside_dir,
            env_extra={"XXN_LOOP_SESSION_ROOT": str(self.stage_dir)},
        )
        self.assertEqual(rc, 2, err)
        payload = json.loads(out)
        self.assertFalse(payload["allowed"])
        self.assertEqual(payload["role"], "阶段")
        self.assertEqual(payload["session_root_source"], "env")
        self.assertIn("GUARD BLOCKED:", err)

        # 2. --session-root overrides cwd fallback
        rc_arg, out_arg, _ = self._invoke(
            ["guard", "--session-root", str(self.partner_dir), "--", "loop doctor --write-host-yaml"],
            cwd=self.outside_dir,
        )
        self.assertEqual(rc_arg, 0)
        p_arg = json.loads(out_arg)
        self.assertTrue(p_arg["allowed"])
        self.assertEqual(p_arg["role"], "搭档")
        self.assertEqual(p_arg["session_root_source"], "arg")

        # 3. Explicit empty / whitespace / relative / device path -> fail-closed rc=2
        for bad_sr in ("", "   ", "relative/path", r"\\.\C:\loop"):
            rc_e, _, err_e = self._invoke(
                ["guard", "--", "git status"],
                cwd=self.outside_dir,
                env_extra={"XXN_LOOP_SESSION_ROOT": bad_sr},
            )
            self.assertEqual(rc_e, 2, f"Expected rc=2 for env XXN_LOOP_SESSION_ROOT={bad_sr!r}")
            self.assertIn("ERROR:", err_e)

            rc_a, _, _ = self._invoke(
                ["guard", "--session-root", bad_sr, "--", "git status"],
                cwd=self.outside_dir,
            )
            self.assertEqual(rc_a, 2, f"Expected rc=2 for --session-root={bad_sr!r}")

        # 4. Conflicting --session-root vs XXN_LOOP_SESSION_ROOT -> fail-closed rc=2
        rc_conf, _, err_conf = self._invoke(
            ["guard", "--session-root", str(self.stage_dir), "--", "git status"],
            cwd=self.stage_dir,
            env_extra={"XXN_LOOP_SESSION_ROOT": str(self.partner_dir)},
        )
        self.assertEqual(rc_conf, 2)
        self.assertIn("冲突", err_conf)

        # Equivalent paths (trailing slash) match without conflict
        rc_eq, out_eq, err_eq = self._invoke(
            ["guard", "--session-root", str(self.stage_dir) + os.sep, "--", "git status"],
            cwd=self.outside_dir,
            env_extra={"XXN_LOOP_SESSION_ROOT": str(self.stage_dir)},
        )
        self.assertEqual(rc_eq, 0, err_eq)
        self.assertEqual(json.loads(out_eq)["session_root_source"], "arg")

        # 5. --require-session-root without explicit session root -> fail-closed rc=2
        rc_req, _, err_req = self._invoke(
            ["guard", "--require-session-root", "--", "git status"],
            cwd=self.stage_dir,
        )
        self.assertEqual(rc_req, 2)
        self.assertIn("--require-session-root", err_req)

        # 6. Invalid XXN_LOOP_HOME -> fail-closed rc=2
        rc_home, _, _ = self._invoke(
            ["guard", "--", "git status"],
            cwd=self.outside_dir,
            env_extra={"XXN_LOOP_HOME": "/"},
        )
        self.assertEqual(rc_home, 2)

        # 7. in_loop_home_invalid_role is controlled (role=None), NOT treated as outside
        rc_inv, out_inv, _ = self._invoke(["guard", "--", "git push origin loopwork/a"], cwd=self.invalid_dir)
        self.assertEqual(rc_inv, 2)
        p_inv = json.loads(out_inv)
        self.assertFalse(p_inv["allowed"])
        self.assertIsNone(p_inv["role"])
        self.assertNotIn("outside_loop_home", p_inv)

    def test_stdin_json_valid_and_fail_closed(self) -> None:
        # 1. tool_input.command + session_root + cwd escape -> BLOCK rc=2
        payload = json.dumps(
            {
                "tool_input": {"command": "git push origin main"},
                "session_root": str(self.stage_dir),
                "cwd": str(self.outside_dir),
                "shell": "posix",
            }
        )
        rc, out, err = self._invoke(["guard", "--stdin-json"], cwd=self.outside_dir, stdin_text=payload)
        self.assertEqual(rc, 2, err)
        data = json.loads(out)
        self.assertFalse(data["allowed"])
        self.assertEqual(data["session_root_source"], "stdin")
        self.assertEqual(data["shell"], "posix")

        # 2. `cmd` alias + outside session_root -> ALLOW rc=0
        ok_payload = json.dumps({"cmd": "gh pr merge 1", "session_root": str(self.outside_dir)})
        rc_ok, out_ok, _ = self._invoke(["guard", "--stdin-json"], cwd=self.stage_dir, stdin_text=ok_payload)
        self.assertEqual(rc_ok, 0)
        self.assertTrue(json.loads(out_ok)["outside_loop_home"])

        # 3. Malformed / non-object / missing command / empty stdin.session_root / bad shell -> rc=2
        bad_inputs = [
            "{not valid json",
            "[]",
            '"just a string"',
            json.dumps({"cwd": str(self.stage_dir)}),
            json.dumps({"command": 123}),
            json.dumps({"command": "git status", "session_root": ""}),
            json.dumps({"command": "git status", "session_root": "relative/dir"}),
            json.dumps({"command": "git status", "shell": "fish"}),
        ]
        for raw in bad_inputs:
            with self.subTest(bad_stdin=raw):
                rc_b, _, err_b = self._invoke(["guard", "--stdin-json"], cwd=self.stage_dir, stdin_text=raw)
                self.assertEqual(rc_b, 2, f"Expected rc=2 for stdin={raw!r}")
                self.assertIn("ERROR:", err_b)


class TestGuardStaticContracts(unittest.TestCase):
    """Static architecture & Decision #18 checks on all guard modules."""

    def test_guard_modules_under_1000_lines_zero_host_brands_and_reexports(self) -> None:
        guard_files = sorted((SRC_DIR / "xxn_lite_loop").glob("guard*.py"))
        self.assertTrue(guard_files)
        for path in guard_files:
            text = path.read_text(encoding="utf-8")
            lines = len(text.splitlines())
            self.assertLess(lines, 1000, f"{path.name} has {lines} lines (must be < 1000)")
            self.assertEqual(check_no_host_call_table(text), [], f"Forbidden host brand in {path.name}")

        for sym in (
            "GitContext",
            "GuardDecision",
            "GuardScope",
            "evaluate_guard_command",
            "hook_script_paths",
            "resolve_git_context",
            "resolve_guard_scope",
            "cmd_guard",
            "_split_shell_segments",
            "_deescape_shell_text",
            "_normalize_exe_name",
            "_tokenize_segment",
        ):
            self.assertTrue(hasattr(guard_mod, sym), f"guard.py missing {sym}")
        self.assertTrue(hasattr(tooling_mod, "cmd_where"), "tooling.py missing cmd_where")
        self.assertTrue(hasattr(loop_mod, "main"), "loop.py missing main")

        # Sanity check hook_script_paths helper directly
        paths_info = hook_script_paths()
        self.assertIn("posix", paths_info)
        self.assertIn("powershell", paths_info)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(Path(tmp) / "lh")}, clear=False):
                scope = resolve_guard_scope(cwd=tmp)
                self.assertTrue(scope.outside_loop_home)
                self.assertEqual(scope.session_root_source, "cwd_fallback")

    def test_loop_guard_lazy_imports_skip_forge_and_engine_modules(self) -> None:
        probe = (
            "import json, sys\n"
            "from xxn_lite_loop.loop import main\n"
            "rc1 = main(['guard', '--shell', 'posix', '--', 'git status'])\n"
            "rc2 = main(['guard', '--shell', 'posix', '--', 'loop pr create --brief o/r#1:brief:3.1#1 --title t'])\n"
            "heavy = sorted(m for m in sys.modules if m in {\n"
            "  'xxn_lite_loop.engine', 'xxn_lite_loop.forge_github', 'xxn_lite_loop.forge_gitlab',\n"
            "  'xxn_lite_loop.forge_factory', 'xxn_lite_loop.receipt', 'xxn_lite_loop.commands_partner',\n"
            "  'xxn_lite_loop.commands_pr', 'xxn_lite_loop.store', 'xxn_lite_loop.write_ops'\n"
            "})\n"
            "print(json.dumps({'rc1': rc1, 'rc2': rc2, 'heavy': heavy}))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            lh = Path(tmp) / "lh"
            stage_31 = lh / "work" / "o+r-1" / "3.1#1" / "o+r"
            stage_31.mkdir(parents=True)
            env = {
                **os.environ,
                "PYTHONPATH": str(SRC_DIR),
                "XXN_LOOP_HOME": str(lh),
            }
            proc = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=str(stage_31),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        last_line = proc.stdout.strip().splitlines()[-1]
        data = json.loads(last_line)
        self.assertEqual(data["rc1"], 0)
        self.assertEqual(data["rc2"], 0)
        self.assertEqual(data["heavy"], [], f"loop guard eagerly imported heavy modules: {data['heavy']}")


if __name__ == "__main__":
    unittest.main()
