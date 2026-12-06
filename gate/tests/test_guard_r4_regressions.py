"""Regression tests for Git probes, push targets, forge CLI flags, and auto-shell paths."""

from __future__ import annotations

import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gate.tests.test_guard_regressions import _git, _init_repo
from xxn_lite_loop.guard import GitContext, _tokenize_segment, evaluate_guard_command


class TestNativeGitGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.origin = self.root / "origin.git"
        self.other = self.root / "other.git"
        for bare in (self.origin, self.other):
            bare.mkdir()
            _git(bare, "init", "--bare")
        _init_repo(self.repo, remote_url=self.origin.as_posix())
        _git(self.repo, "remote", "add", "other", self.other.as_posix())

    def check_guard(self, command: str, allowed: bool, reason_fragment: str = "") -> None:
        result, reason, _ = evaluate_guard_command(command, role="阶段", cwd=str(self.repo))
        self.assertEqual(result, allowed, f"{command}: {reason}")
        self.assertIn(reason_fragment, reason)

    def test_probe_ignores_git_config_but_retains_config_overrides(self) -> None:
        push = "push origin HEAD:refs/heads/loopwork/a"
        self.check_guard(f"GIT_CONFIG={os.devnull} git -c push.followTags=true {push}", False, "followTags")
        self.check_guard(f"GIT_CONFIG={os.devnull} git -c push.followTags=false {push}", True)
        self.check_guard(
            f"GIT_CONFIG={os.devnull} GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.followTags "
            f"GIT_CONFIG_VALUE_0=true git {push}",
            False,
            "followTags",
        )
        with mock.patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": "'push.followTags'='true'"}):
            self.check_guard(f"GIT_CONFIG={os.devnull} git {push}", False, "followTags")

    def test_probe_does_not_create_or_append_to_trace_files(self) -> None:
        names = (
            "GIT_TRACE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF", "GIT_TRACE_PACKET",
            "GIT_TRACE_PERFORMANCE", "GIT_TRACE_SETUP", "GIT_TRACE_CURL", "GIT_TRACE_FSMONITOR",
            "git_trace2_event",
        )
        traces = {name: self.root / f"trace-{i}.log" for i, name in enumerate(names)}
        traces["GIT_TRACE2_EVENT"].write_bytes(b"existing trace\n")
        self.enterContext(mock.patch.dict(os.environ, {"GIT_TRACE": traces["GIT_TRACE"].as_posix()}))
        assignments = " ".join(
            f"{name}={shlex.quote(path.as_posix())}" for name, path in traces.items() if name != "GIT_TRACE"
        )
        self.check_guard(f"{assignments} git push origin HEAD:refs/heads/loopwork/a", True)
        for name, path in traces.items():
            with self.subTest(name=name):
                if name == "GIT_TRACE2_EVENT":
                    self.assertEqual(path.read_bytes(), b"existing trace\n")
                else:
                    self.assertFalse(path.exists())

    def test_git_includes_decide_remote_in_command_line_order(self) -> None:
        _git(self.repo, "remote", "add", "team", self.other.as_posix())
        _git(self.repo, "config", "push.default", "current")
        cfg = self.root / "team remote.gitconfig"
        cfg.write_text('[remote]\n\tpushDefault = team\n[remote "team"]\n\tmirror = true\n', encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ, {"R4_GIT_CONFIG": cfg.as_posix()}))
        for include in (f"-c {shlex.quote(f'include.path={cfg.as_posix()}')}", "--config-env=include.path=R4_GIT_CONFIG"):
            with self.subTest(include=include):
                self.check_guard(f"git -c remote.pushDefault=origin {include} push", False, "remote.team.mirror")
                self.check_guard(f"git {include} -c remote.pushDefault=origin push", True)

    def test_config_env_accepts_equals_in_config_subsection(self) -> None:
        key = "url.https://a=b.insteadOf"
        value = "https://old.example/"
        self.enterContext(mock.patch.dict(os.environ, {"R4_URL": value}))
        option = f"{key}=R4_URL"
        self.assertEqual(_git(self.repo, f"--config-env={option}", "config", "--get", key).stdout.strip(), value)
        self.check_guard(f"git --config-env={option} push origin HEAD:refs/heads/loopwork/a", True)
        self.check_guard(f"env -u R4_URL git --config-env={option} push origin HEAD:refs/heads/loopwork/a", False)

    def assert_native_destination(self, spec: str, expected: str) -> None:
        output = _git(self.repo, "push", "--dry-run", "--porcelain", "origin", spec).stdout
        mapped = [line.split("\t")[1] for line in output.splitlines() if line.startswith("*\t")]
        self.assertEqual([refspec.split(":", 1)[1] for refspec in mapped], [expected])

    def test_short_branch_and_head_destinations_with_upstream_config(self) -> None:
        branch = "loopwork/a"
        remote_key, merge_key = f"branch.{branch}.remote", f"branch.{branch}.merge"
        for mode in ("upstream", "tracking"):
            with self.subTest(mode=mode):
                _git(self.repo, "config", "push.default", mode)
                _git(self.repo, "config", remote_key, "origin")
                _git(self.repo, "config", merge_key, "refs/heads/loop/demo-1")
                for spec in (branch, f"refs/heads/{branch}"):
                    self.assert_native_destination(spec, "refs/heads/loop/demo-1")
                    self.check_guard(f"git push origin {spec}", False, "loop/demo-1")
                self.assert_native_destination("HEAD", f"refs/heads/{branch}")
                self.check_guard("git push origin HEAD", True)
                self.check_guard("git push origin", False)

                # A different configured remote still enables this explicit mapping in Git.
                _git(self.repo, "config", remote_key, "other")
                self.assert_native_destination(branch, "refs/heads/loop/demo-1")
                self.check_guard(f"git push origin {branch}", False, "loop/demo-1")
                _git(self.repo, "config", merge_key, "refs/heads/loopwork/upstream")
                self.assert_native_destination(branch, "refs/heads/loopwork/upstream")
                self.check_guard(f"git push origin {branch}", True)
                _git(self.repo, "config", "--unset", remote_key)
                self.assert_native_destination(branch, f"refs/heads/{branch}")
                self.check_guard(f"git push origin {branch}", True)

                _git(self.repo, "config", "--unset", merge_key)
                self.assert_native_destination(branch, f"refs/heads/{branch}")
                self.check_guard(f"git push origin {branch}", True)
                _git(self.repo, "config", remote_key, "other")
                self.assert_native_destination(branch, f"refs/heads/{branch}")
                self.check_guard(f"git push origin {branch}", True)
                _git(self.repo, "config", remote_key, "origin")
                self.assert_native_destination(branch, f"refs/heads/{branch}")
                self.check_guard(f"git push origin {branch}", False, "按 fail-closed")
                self.check_guard("git push origin", False)

    def test_remote_push_mapping_precedes_branch_merge(self) -> None:
        _git(self.repo, "config", "push.default", "upstream")
        _git(self.repo, "config", "branch.loopwork/a.remote", "origin")
        _git(self.repo, "config", "branch.loopwork/a.merge", "refs/heads/main")
        _git(self.repo, "config", "remote.origin.push", "refs/heads/loopwork/a:refs/heads/loopwork/mapped")
        self.assert_native_destination("loopwork/a", "refs/heads/loopwork/mapped")
        self.check_guard("git push origin loopwork/a", True)
        _git(self.repo, "config", "remote.origin.push", "refs/heads/loopwork/other:refs/heads/loopwork/mapped")
        self.assert_native_destination("loopwork/a", "refs/heads/main")
        self.check_guard("git push origin loopwork/a", False, "main")

    def test_injected_incomplete_upstream_fails_closed(self) -> None:
        for remotes in (None, (("loopwork/a", "origin"),)):
            with self.subTest(remotes=remotes):
                ctx = GitContext(True, current_branch="loopwork/a", push_default="upstream", branch_remotes=remotes)
                result, reason, _ = evaluate_guard_command(
                    "git push origin loopwork/a", role="阶段", git_context_resolver=lambda *_: ctx,
                )
                self.assertFalse(result)
                self.assertIn("branch.loopwork/a.merge", reason)


class TestForgeAndShellGuard(unittest.TestCase):
    def test_glab_delete_aliases_are_writes(self) -> None:
        for role in ("阶段", "跟进"):
            for subject in ("mr", "issue", "label", "release"):
                with self.subTest(role=role, subject=subject):
                    self.assertFalse(evaluate_guard_command(f"glab {subject} del 1", role=role)[0])
                    self.assertTrue(evaluate_guard_command(f"glab {subject} list", role=role)[0])

    def test_issue_develop_requires_read_only_list_flags(self) -> None:
        allowed = (
            "--list", "-l", "--list=true", "-l=true", "-l=1", "--list=t", "--list=True",
            "--list=false -l", "-l=f --list=1", "-Rteam/api --list", "--list -- --checkout",
        )
        blocked = (
            "", "-l=false", "--list=false", "--list=0", "-l=f", "--list=", "-l=yes --list",
            "--list=trUe", "--list -l=false", "-l --list=0", "-xl", "-ll", "-cl",
            "--list --base main", "--list -bmain", "--list -c", "--list --checkout=false",
            "--list -nfoo", "--list --name=foo", "--list --branch-repo=team/api",
            "--list --unknown", "--repo --list", "-- --list",
        )
        for role in ("阶段", "跟进"):
            for expected, cases in ((True, allowed), (False, blocked)):
                for flags in cases:
                    with self.subTest(role=role, flags=flags):
                        result, reason, _ = evaluate_guard_command(f"gh issue develop 1 {flags}", role=role)
                        self.assertEqual(result, expected, reason)

    def test_auto_preserves_windows_paths_and_posix_escapes(self) -> None:
        for path in (r"\\server\share\repo\.git", r"C:\repo\.git", r".\repo\.git", r"..\repo\.git"):
            for prefix in ("", "--git-dir="):
                for quote in ("", '"'):
                    word = f"{prefix}{quote}{path}{quote}"
                    with self.subTest(word=word):
                        self.assertEqual(
                            _tokenize_segment(f"git {word} push origin HEAD", "auto"),
                            ["git", f"{prefix}{path}", "push", "origin", "HEAD"],
                        )
        self.assertEqual(
            _tokenize_segment(r"git -C /tmp/work/team+api-1/3.1\#1/repo push origin HEAD", "auto"),
            ["git", "-C", "/tmp/work/team+api-1/3.1#1/repo", "push", "origin", "HEAD"],
        )


if __name__ == "__main__":
    unittest.main()
