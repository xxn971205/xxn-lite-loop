"""PR 3B unit tests: ask/confirm snapshot binding, Stage 5 round reask, Forge mainline channel & allow_no_ci=False,
3-state pending recovery, neutral consecutive retries, wakeup contract, and GitHub/GitLab mock HTTP adapters."""

from __future__ import annotations

import base64
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.commands_merge_mainline import (  # noqa: E402
    _resolve_target_host,
    _resolve_target_origin,
    _safe_pr_display,
    normalize_mainline_pr_arg,
)
from xxn_lite_loop.config_schema import CONFIG_LOCATION_HINT
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding
from xxn_lite_loop.engine import evaluate_issue, fold_issue  # noqa: E402
from xxn_lite_loop.forge import ForgeConflictError, ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_test_merge import prepare_git_merge, prepare_remote_merge
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import HttpApiResponse  # noqa: E402
from xxn_lite_loop.forge_merge import compute_mainline_critical_comment_window  # noqa: E402
from xxn_lite_loop.pr_hydration import (  # noqa: E402
    MergePendingStore,
    MergeWitnessStore,
    hydrate_issue_prs,
)
from xxn_lite_loop.schema import (  # noqa: E402
    ValidationError,
    pr_token,
    render_record_comment,
    validate_confirm_against_ask,
    validate_record,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

from gate.tests.claim_git_helpers import init_main_checkout, run_git

OWNER = "owner-u"
REPO = "org/app"
ANCHOR = "1" * 40
SRC_SHA = "2" * 40
STAGE_LANDED = "3" * 40
STAGE_LANDED_2 = "4" * 40
MAINLINE_LANDED = "5" * 40


def _run_cli(
    cwd: Path,
    store_path: Path,
    config_path: Path,
    argv: list[str],
    *,
    env_home: str,
) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    prev_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": env_home}, clear=False),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = loop_mod.main(
                ["--store", str(store_path), "--config", str(config_path), *argv]
            )
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _seed_stage5_ready_issue(
    root: Path,
    *,
    repos_config: dict[str, Any] | None = None,
    with_ask: bool = True,
    with_confirm: bool = True,
    delegate_merge: bool = True,
    ask_targets: dict[str, dict[str, str]] | None = None,
    mainline_pr_required_ci: dict[str, str] | None = None,
    auto_delete_head_branch: bool = False,
    title: str = "PR3B-Mainline",
    test_repos: tuple[str, ...] = (),
    release: str | None = None,
) -> tuple[FakeForge, Path, Path, Path, Path, str, str, int | None]:
    partner_dir = root / "roles" / "搭档"
    sched_dir = root / "roles" / "调度"
    patrol_dir = root / "roles" / "巡检"
    for d in (partner_dir, sched_dir, patrol_dir):
        d.mkdir(parents=True, exist_ok=True)
    store_path = root / "forge.json"
    config_path = root / "config.json"
    cfg: dict[str, Any] = {"owner": OWNER, "repos": [REPO]}
    cfg["repos_config"] = {REPO: {"allow_mainline_merge": True}}
    if repos_config is not None:
        cfg["repos_config"][REPO].update(repos_config.get(REPO, {}))
    if test_repos:
        cfg["repos"] = list(test_repos)
        for repo in test_repos:
            cfg["repos_config"][repo] = {"tracks": {"app": {"base": "main", "test": "qa/*"}}}
    config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    forge = FakeForge(store_path, default_author=OWNER)
    iss = forge.create_issue(REPO, title, "body", OWNER, labels=["loop"])
    ref = iss["ref"]
    baseline = "loop/org+app-1-main"
    r_obj = forge._ensure_repo(REPO)
    r_obj["default_branch"] = "main"
    r_obj["mainline_enforced"] = True
    r_obj["auto_delete_head_branch"] = auto_delete_head_branch
    if mainline_pr_required_ci is not None:
        r_obj["mainline_pr_required_ci"] = dict(mainline_pr_required_ci)
    r_obj["branch_heads"] = {"main": ANCHOR, baseline: STAGE_LANDED}
    if release:
        r_obj["branch_heads"][release] = ANCHOR
    r_obj["ancestry"] = {STAGE_LANDED: [ANCHOR]}
    r_obj["baselines"] = {
        baseline: {
            "tip": STAGE_LANDED,
            "commits": [{"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline}],
            "require_anchor": True,
        }
    }
    forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"] = {REPO: ANCHOR}
    for repo in test_repos:
        project = forge._ensure_repo(repo)
        forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"][repo] = ANCHOR
        project.setdefault("branch_heads", {}).update({baseline: STAGE_LANDED, "qa/v1": ANCHOR})
    forge.save()

    wl = JsonlWriteLogStore(path=root / "write-log.jsonl")

    def _add(rec: dict[str, Any], at: str) -> int:
        full = {"v": 1, "at": at, **rec}
        body = render_record_comment(title, full, rec["kind"])
        c = forge.add_comment(ref, body, author=OWNER, created_at=at)
        wl.append(ref, {"id": c["id"], "body": body, "author": OWNER}, full)
        return int(c["id"])

    pr_id = f"{REPO}#10"
    _add(
        {
            "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": OWNER, "source": "用户", "repos": list(test_repos) or [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        },
        "2026-12-12T10:00:00Z",
    )
    _add(
        {
            "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "定型",
            **({"repo_tracks": {REPO: {"track": "app", "base_branch": "main", "test_branch": None,
                                       "release_branch": release}}} if release else {}),
            **({"repo_tracks": {repo: {"track": "app", "base_branch": "main", "test_branch": "qa/v1",
                                        "release_branch": "main"} for repo in test_repos}} if test_repos else {}),
            "stages": [
                {"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"], "repo": REPO},
                {"id": "5", "name": "上线准备", "task": "t", "done_when": ["C1"]},
            ],
            "gates": {"进入阶段交付": "自动", "进入上线准备": "自动"},
            "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            "review_limit": 3, "retro": False,
        },
        "2026-12-12T10:00:01Z",
    )
    _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-12-12T10:00:02Z")
    _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "3.1", "session": "阶段", "repo": REPO, "done_when": ["C1"]}, "2026-12-12T10:00:03Z")
    forge.set_pr(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=SRC_SHA, base_branch=baseline, state="open", required_ci={"ci": "pass"}, squash=True, squash_commit_sha=STAGE_LANDED, landed_sha=STAGE_LANDED, baseline_tip_sha=STAGE_LANDED)
    _add({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": pr_id, "head": SRC_SHA}}, "2026-12-12T10:00:04Z")
    _add({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done"}, "2026-12-12T10:00:05Z")
    _add({"kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{SRC_SHA[:8]}", "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "decision": "同意", "pr": pr_id, "head": SRC_SHA}, "2026-12-12T10:00:06Z")
    forge.mark_pr_merged(ref, "3.1#1", pr_id=pr_id, repo=REPO, head=SRC_SHA, base_branch=baseline, landed_sha=STAGE_LANDED, baseline_tip_sha=STAGE_LANDED, merged_at="2026-12-12T10:00:07Z")

    _add({"kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": [], "title": "5", "session": "阶段", "done_when": ["C1"]}, "2026-12-12T10:00:08Z")
    _add({"kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]}, "2026-12-12T10:00:09Z")
    _add({"kind": "stopped", "key": "stopped:brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "done"}, "2026-12-12T10:00:10Z")

    targets = ask_targets if ask_targets is not None else {REPO: {"base_branch": "main", "head": STAGE_LANDED}}
    confirm_cid: int | None = None
    if with_ask:
        _add(
            {
                "kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度", "stage": "5", "attempt": 1,
                "refs": ["receipt:5#1"], "topic": "合并主分支", "options": [], "targets": targets,
            },
            "2026-12-12T10:00:11Z",
        )
        if with_confirm:
            conf_rec: dict[str, Any] = {
                "kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户",
                "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "decision": "同意",
                "delegate_merge": delegate_merge,
            }
            if delegate_merge:
                conf_rec["targets"] = targets
            confirm_cid = _add(conf_rec, "2026-12-12T10:00:12Z")

    return forge, store_path, config_path, partner_dir, sched_dir, ref, baseline, confirm_cid


class TestMergeToTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.enterContext(mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}))

    def seed(self, *repos):
        self.forge, self.store, self.cfg, self.partner, self.sched, ref, self.base, _ = _seed_stage5_ready_issue(
            self.home, with_ask=False, test_repos=repos)
        self.args = ["merge", "--to-test", "--issue", ref, "--json"]
        self.log = self.home / "write-log.jsonl"
        self.before = self.log.read_bytes()

    def invoke(self, cwd, expected, *args):
        rc, out, err = _run_cli(cwd, self.store, self.cfg, [*self.args, *args], env_home=str(self.home))
        self.assertEqual(rc, expected, (out, err))
        self.assertEqual(self.log.read_bytes(), self.before)
        self.forge.reload()
        return json.loads(out) if out else {}

    def test_te7_platform_owner_and_remote(self):
        from xxn_lite_loop.forge import ForgeAuthError

        params = dict(source_branch="loop/org+app-1-main", test_branch="qa/v1", expected_source_sha=STAGE_LANDED)
        for adapter in (GitHubForge, GitLabForge):
            with self.subTest(platform=adapter.__name__):
                forge = adapter(owner=OWNER, pinned_token="tok", repos_config={REPO: {"local_path": str(self.root)}})
                with mock.patch("xxn_lite_loop.forge_test_merge.prepare_git_merge") as prepare, mock.patch.object(
                    forge._client, "get_json", return_value={"login": "other", "username": "other"},
                ):
                    with self.assertRaises(ForgeAuthError):
                        forge.merge_branch_to_test(REPO, **params)
                    with self.assertRaises(ForgeAuthError):
                        forge.merge_branch_to_test("org/unknown", **params)
                    prepare.assert_not_called()
                forge = adapter(owner=OWNER, pinned_token="tok", repos_config={REPO: {"local_path": str(self.root)}})
                with mock.patch("xxn_lite_loop.forge_test_merge.prepare_git_merge") as prepare, mock.patch.object(
                    forge._client, "get_json", return_value={"login": OWNER, "username": OWNER},
                ):
                    forge.merge_branch_to_test(REPO, **params)
                    prepare.assert_called_once_with(f"https://{forge.host}/{REPO}.git", **params,
                                                    local_path=str(self.root), auth=mock.ANY, identity=mock.ANY)

    @unittest.skipIf(os.name == "nt", "Windows home simulation on POSIX")
    def test_te7_windows_home_anchor_lookup(self):
        from xxn_lite_loop.baseline_integrity import BaselineAnchorStore, collect_issue_anchors

        self.seed(REPO)
        fallback = self.forge.local_fallback_dir()
        with mock.patch("xxn_lite_loop.write_log.active_loop_home", return_value=r"C:\loop-sim"):
            BaselineAnchorStore(fallback_dir=fallback).record_anchor_immutable(
                self.args[3], "org/extra", self.base, ANCHOR)

            def check(issue, folded, **kwargs):
                anchors = collect_issue_anchors(issue, folded, **kwargs)
                self.assertEqual(anchors.get("org/extra"), ANCHOR)
                return anchors

            with mock.patch("xxn_lite_loop.commands_merge_test.collect_issue_anchors", side_effect=check) as seen:
                self.invoke(self.partner, 0)
                seen.assert_called_once()

    def test_te7_role_and_direction(self):
        self.seed(REPO)
        checkout = init_main_checkout(self.root / "app", "app", f"https://github.com/{REPO}.git")
        wt = self.root / "claimed"
        run_git(checkout, "worktree", "add", "-b", "loopwork/unit", str(wt))
        marker = Path(run_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()) / "xxn-loop.json"
        for unit in ("3.1", "4", "5"):
            marker.write_text(json.dumps({
                "v": 1, "role": "阶段", "unit_id": unit, "attempt": 1, "repo": REPO,
                "issue_ref": f"{REPO}#1", "brief_key": f"brief:{unit}#1", "claim_id": f"claim:{unit}#1:1",
            }), encoding="utf-8")
            self.invoke(wt, 1)
        self.invoke(self.home / "roles" / "巡检", 1)
        for option in (["--action", "abc"], ["--mainline"], ["--update-branch"], ["--pr", "1"],
                       ["--merge-method", "merge"], ["--repo", "org/unknown"]):
            self.invoke(self.partner, 1, *option)
        self.assertEqual(self.forge.get_branch_head(REPO, "qa/v1"), ANCHOR)
        self.invoke(checkout, 0, "--repo", REPO)
        tip = self.forge.get_branch_head(REPO, "qa/v1")
        self.assertEqual(self.forge.data["repos"][REPO]["ancestry"][tip], [ANCHOR, STAGE_LANDED])
        self.assertEqual(self.forge.get_branch_head(REPO, self.base), STAGE_LANDED)
        self.assertEqual(self.invoke(self.partner, 0)["results"][0]["status"], "already_up_to_date")

    def test_te7_auxiliary_and_single_repo_selection(self):
        other = "org/aux"
        self.seed(REPO, other)
        self.invoke(self.partner, 0, "--repo", other)
        self.assertEqual(self.forge.get_branch_head(REPO, "qa/v1"), ANCHOR)
        self.assertNotEqual(self.forge.get_branch_head(other, "qa/v1"), ANCHOR)
        del self.forge.data["repos"][other]["branch_heads"][self.base]
        self.forge.save()
        self.assertEqual(self.invoke(self.sched, 0)["results"][1]["status"], "skipped_no_baseline")
        del self.forge.data["repos"][REPO]["branch_heads"][self.base]
        self.forge.save()
        self.invoke(self.sched, 1)

    def test_te7_reject_missing_track(self):
        self.seed()
        self.invoke(self.sched, 1)
        self.invoke(self.partner, 1, "--repo", REPO)

    def test_te7_unanchored_auxiliary_must_come_from_base(self):
        other = "org/aux"
        self.seed(REPO, other)
        del self.forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"][other]
        heads = self.forge.data["repos"][other]["branch_heads"]
        heads["main"] = ANCHOR
        self.forge.save()
        self.invoke(self.sched, 1)
        self.assertEqual(self.forge.get_branch_head(REPO, "qa/v1"), ANCHOR)
        self.forge.data["repos"][other]["branch_heads"][self.base] = ANCHOR
        self.forge.save()
        self.assertEqual(self.invoke(self.sched, 0)["results"][1]["status"], "already_up_to_date")

    def test_te8_first_failure_and_integrity_gate(self):
        self.seed(REPO)
        self.forge.inject_fault("merge_branch_to_test")
        self.assertEqual(self.invoke(self.sched, 3)["completed_repos"], [])
        commits = self.forge.data["repos"][REPO]["baselines"][self.base]["commits"]
        commits.append({"sha": "6" * 40, "via_pr": False})
        self.forge.save()
        self.invoke(self.partner, 1)
        self.assertEqual(self.forge.get_branch_head(REPO, "qa/v1"), ANCHOR)

    def test_te8_partial_push_recovery(self):
        other = "org/aux"
        self.seed(REPO, other)
        self.forge.inject_fault("merge_branch_to_test", after_calls=1)
        failed = self.invoke(self.sched, 4)
        self.assertEqual(failed["completed_repos"], [REPO])
        self.assertEqual(failed["failed_repo"], other)
        self.assertIn("--to-test", failed["recovery"])
        self.assertEqual(self.forge.get_branch_head(other, "qa/v1"), ANCHOR)
        self.assertEqual([r["status"] for r in self.invoke(self.partner, 0)["results"]],
                         ["already_up_to_date", "merged"])

    def git_pair(self):
        self.enterContext(mock.patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(self.root / "global"), "GIT_CONFIG_NOSYSTEM": "1",
        }))
        local = init_main_checkout(self.root / "local", "app", None)
        run_git(local, "branch", "qa/v1")
        run_git(local, "commit", "--allow-empty", "-m", "source")
        branch = "loop/org+app-1-main"
        run_git(local, "branch", branch)
        remote = self.root / f"{REPO}.git"
        remote.parent.mkdir()
        run_git(local, "clone", "--bare", str(local), str(remote))
        return local, remote, dict(source_branch=branch, test_branch="qa/v1",
                                   expected_source_sha=run_git(local, "rev-parse", "HEAD").stdout.strip())

    def email_hook(self, remote):
        hook = remote / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("""#!/bin/sh
read old new ref
echo attempt >> attempts
if test "$(git show -s --format=%ce "$new")" != allowed@example.test; then
    echo 'Error: policy rejected' >&2
    exit 1
fi
""", encoding="utf-8", newline="\n")
        hook.chmod(0o755)

    def test_te1_config_identity_and_email_hook(self):
        local, remote, params = self.git_pair()
        self.email_hook(remote)
        run_git(local, "config", "--global", "user.name", "Global")
        run_git(local, "config", "--global", "user.email", "global@example.test")
        run_git(local, "config", "user.name", "Local")
        run_git(local, "config", "user.email", "allowed@example.test")
        with prepare_git_merge(str(remote), local_path=str(local), **params) as push:
            sha = push()
        self.assertEqual(run_git(remote, "show", "-s", "--format=%an %ae %cn %ce", sha).stdout.strip(),
                         "Local allowed@example.test Local allowed@example.test")
        run_git(local, "config", "user.name", "Bad\n")
        run_git(local, "config", "user.email", "invalid\x7f@example.test")
        (remote / "hooks/pre-receive").unlink()
        run_git(remote, "update-ref", "refs/heads/qa/v1", "main^")
        with prepare_git_merge(str(remote), local_path=str(local), **params) as push:
            sha = push()
        self.assertEqual(run_git(remote, "show", "-s", "--format=%an %ce", sha).stdout.strip(),
                         "Global global@example.test")

    def test_te1_remote_identity_fallbacks(self):
        local, remote, params = self.git_pair()
        client = mock.Mock(platform="gitlab", scheme="file", host=self.root.as_uri().removeprefix("file://"))
        token = "fixture-" + "opaque"
        auth = base64.b64encode(f"oauth2:{token}".encode()).decode()
        profile = {"name": " Platform ", "email": "user@example.test"}
        for name, email, response, expected, calls in (
            ("Global", "global@example.test", profile, "Global global@example.test", 0),
            ("", "", profile, "Platform user@example.test", 1),
            ("Global", "", profile, "Global user@example.test", 1),
            ("<>", "<>", profile, "Platform user@example.test", 1),
            ("Global", "Alice <a@example.test>", profile, "Global user@example.test", 1),
            ("", "", {"name": "::", "email": "<>"}, "Loop loop@localhost", 1),
            ("", "", {"name": '""', "email": "a b@example.test"}, "Loop loop@localhost", 1),
            ("N" * 257, "a" * 250 + "@test", profile, "Platform user@example.test", 1),
            ("", "", ForgeNetworkError("offline"), "Loop loop@localhost", 1),
            ("Bad\nName", "bad\x01@example.test", {"name": "bad\r", "email": "a\0b", "login": "handle"},
             "handle loop@localhost", 1),
            ("", "", [], "Loop loop@localhost", 1),
        ):
            with self.subTest(expected=expected):
                run_git(local, "config", "--global", "user.name", name)
                run_git(local, "config", "--global", "user.email", email)
                run_git(remote, "update-ref", "refs/heads/qa/v1", "main^")
                client.get_json = mock.Mock(side_effect=[response])
                with mock.patch.object(subprocess, "run", wraps=subprocess.run) as run:
                    with prepare_remote_merge(client, {REPO: {}}, lambda: (OWNER, token), REPO, **params) as push:
                        sha = push()
                actual = run_git(remote, "show", "-s", "--format=%an %ae %cn %ce", sha).stdout.strip()
                self.assertEqual(actual, f"{expected} {expected}")
                self.assertEqual(client.get_json.call_args_list, [mock.call("user")] * calls)
                configs = [c.kwargs["env"] for c in run.call_args_list if "config" in c.args[0]]
                self.assertTrue(configs)
                for env in configs:
                    self.assertNotIn(auth, str(env))
                    self.assertNotIn(token, str(env))

    def test_te1_unusable_checkout_uses_included_global_identity(self):
        local, remote, params = self.git_pair()
        included = self.root / "identity"
        included.write_text("[user]\nname = Global\nemail = allowed@example.test\n", encoding="utf-8")
        run_git(local, "config", "--global", "include.path", included.as_posix())
        broken = self.root / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: missing\n", encoding="utf-8")
        client = mock.Mock(platform="gitlab", scheme="file", host=self.root.as_uri().removeprefix("file://"))
        for path in (42, str(broken)):
            with self.subTest(path=path):
                run_git(remote, "update-ref", "refs/heads/qa/v1", "main^")
                with prepare_remote_merge(client, {REPO: {"local_path": path}},
                                          lambda: (OWNER, "fixture"), REPO, **params) as push:
                    sha = push()
                self.assertEqual(run_git(remote, "show", "-s", "--format=%an %ae %cn %ce", sha).stdout.strip(),
                                 "Global allowed@example.test Global allowed@example.test")
                client.get_json.assert_not_called()

    def test_te2_policy_rejection_and_partial_push(self):
        local, remote, params = self.git_pair()
        other = "org/extra"
        self.seed(REPO, other)
        extra = self.root / f"{other}.git"
        run_git(local, "clone", "--bare", str(local), str(extra))
        self.email_hook(extra)
        with prepare_git_merge(str(extra), **params) as push:
            with self.assertRaisesRegex(ForgeConflictError, "remote: Error: policy rejected"):
                push()

        def prepare(repo, **kwargs):
            return prepare_git_merge(str(self.root / f"{repo}.git"), **params)

        with mock.patch.object(FakeForge, "merge_branch_to_test", side_effect=prepare):
            refused = self.invoke(self.sched, 1, "--repo", other)
            self.assertIn("remote: Error: policy rejected", refused["error"])
            partial = self.invoke(self.sched, 4)
            self.assertIn("remote: Error: policy rejected", str(partial))
            self.assertEqual(partial["completed_repos"], [REPO])
            self.assertEqual(partial["failed_repo"], other)
        self.assertEqual((extra / "attempts").read_text().splitlines(), ["attempt"] * 3)
        self.assertEqual(run_git(remote, "rev-parse", "qa/v1^2").stdout.strip(), params["expected_source_sha"])

    def test_te2_ref_lock_retry(self):
        _, remote, params = self.git_pair()
        original = subprocess.run
        lock = remote / "refs/heads/qa/v1.lock"
        lock.parent.mkdir(exist_ok=True, parents=True)
        lock.touch()
        attempts = []

        def race(cmd, **kwargs):
            result = original(cmd, **kwargs)
            if "push" in cmd:
                attempts.append(result)
                lock.unlink(missing_ok=True)
            return result

        with prepare_git_merge(str(remote), **params) as push, mock.patch.object(subprocess, "run", race):
            self.assertTrue(push())
        self.assertEqual(len(attempts), 2)
        self.assertIn(b"cannot lock ref", attempts[0].stderr)

    def test_te2_ref_lock_retry_with_reference_already_exists(self):
        _, remote, params = self.git_pair()
        original = subprocess.run
        attempts = 0

        def race(cmd, **kwargs):
            nonlocal attempts
            if "push" in cmd:
                attempts += 1
                if attempts == 1:
                    return subprocess.CompletedProcess(
                        cmd, 1, b"!\tHEAD:refs/heads/qa/v1\t[remote rejected] (reference already exists)\n",
                        b"remote: error: cannot lock ref 'refs/heads/qa/v1': File exists.\n",
                    )
            return original(cmd, **kwargs)

        with prepare_git_merge(str(remote), **params) as push, mock.patch.object(subprocess, "run", race):
            sha = push()
        self.assertEqual(attempts, 2)
        self.assertEqual(run_git(remote, "rev-parse", "qa/v1").stdout.strip(), sha)

    def test_te3_push_diagnostics(self):
        _, remote, params = self.git_pair()
        token = "synthetic-" + "opaque"
        auth = base64.b64encode(f"owner:{token}".encode()).decode()
        private = "private-" + "fixture"
        bearer = "bearer-" + "fixture"
        colored = (f"\x1b[31mPrivate-Token:\x1b[0m {private} Bearer\x1b[0m {bearer}"
                   "\x1b]0;hidden-title\x07\x1bM\x07\x08\x00\x7f\u009f")
        noise = (f"{token} {auth} Authorization: Basic {auth} "
                 "https://account:password@example.test/repo https://credential@example.test/repo")
        for status, reason, error in (
            (b"!\tHEAD:refs/heads/qa/v1\t[remote rejected] (hook declined)", "remote: Error: policy", ForgeConflictError),
            (b"[remote rejected] (pre-receive hook declined)", "remote: Error: policy: cannot lock ref", ForgeConflictError),
            (b"[remote rejected] (protected branch)", "error: failed to push", ForgeConflictError),
            (b"", "fatal: connection reset", ForgeNetworkError),
        ):
            stderr = f"{reason} {colored} {noise}\n".encode() + b"\xff"
            if reason.startswith("remote:"):
                stderr = b"remote: banner\n" * 50 + stderr + b"\nremote: more" * 100
            with self.subTest(reason=reason), prepare_git_merge(str(remote), auth=auth, **params) as push:
                with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    "git", 1, status, stderr,
                )) as run, self.assertRaises(error) as caught:
                    push()
                run.assert_called_once()
                message = str(caught.exception)
                self.assertIn(reason, message)
                if b"protected branch" in status:
                    self.assertIn("protected branch", message)
                self.assertLessEqual(len(message), 320)
                self.assertTrue(message.isprintable(), repr(message))
                for secret in (private, bearer, "hidden-title", token, auth, "account", "password", "credential"):
                    self.assertNotIn(secret, message)

    def test_te3_remote_detail_fallback_and_url_credentials(self):
        from xxn_lite_loop.forge_test_merge import _extract_push_error_detail

        status = b"[remote rejected] (pre-receive hook declined)"
        for url in (b"https://user:part@secret@example.test/repo", b"https://user@domain:secret@example.test/repo"):
            for stdout in (status, b""):
                with self.subTest(url=url, stdout=stdout):
                    detail = _extract_push_error_detail(stdout, b"remote: " + url)
                    self.assertIn("example.test/repo", detail)
                    for part in ("user", "part", "domain", "secret"):
                        self.assertNotIn(part, detail)
        self.assertIn("hook declined", _extract_push_error_detail(status, b"remote:   \nremote:\n"))
        self.assertIn("hook declined", _extract_push_error_detail(status, b"remote: \x1b[0m\n"))
        for reset in (b"\x9b0m", "\u009b0m".encode(), b"\x1b]0;title\x1b\\"):
            with self.subTest(reset=reset):
                line = b"remote: Private-Token:" + reset + b" synthetic-" + b"key"
                self.assertEqual(_extract_push_error_detail(status, line), "remote: Private-Token: [REDACTED]")
        banner = b"remote: notice\n" * 50
        detail = _extract_push_error_detail(status, banner + b"remote: please configure corporate email")
        self.assertIn("remote: please configure corporate email", detail)
        self.assertLessEqual(len(detail), 300)

    def test_te8_real_batch(self):
        from xxn_lite_loop.commands_merge_test import merge_test_batch

        branch = "loop/org+app-1-main"
        checkout = init_main_checkout(self.root / "app", "app", None)
        def git(*args):
            return run_git(checkout, *args).stdout.strip()

        before = git("rev-parse", "HEAD")
        git("branch", "qa/v1")
        git("checkout", "-b", branch)
        (checkout / "冲突 文件").write_text("source")
        git("add", ".")
        git("commit", "-m", "source")
        source = git("rev-parse", "HEAD")
        git("checkout", "-b", "qa/v2", before)
        (checkout / "冲突 文件").write_text("target")
        git("add", ".")
        git("commit", "-m", "target")
        target = git("rev-parse", "HEAD")
        remotes = {"org/a": self.root / "a.git", "org/b": self.root / "b.git"}
        for remote in remotes.values():
            git("clone", "--bare", str(checkout), str(remote))

        def prepare(repo, **kwargs):
            return prepare_git_merge(str(remotes[repo]), local_path=str(checkout), **kwargs)

        forge = mock.Mock(merge_branch_to_test=prepare)
        def batch(second):
            return merge_test_batch(forge, "org/a#1", branch, [("org/a", "qa/v1", source),
                                                               ("org/b", second, source)], None)

        def head(repo, ref):
            return run_git(remotes[repo], "rev-parse", ref).stdout.strip()

        with mock.patch.dict(os.environ, {"GIT_DIR": str(checkout / ".git"), "GIT_CONFIG_COUNT": "2"}):
            rc, result = batch("qa/v2")
        self.assertEqual(rc, 1)
        self.assertEqual(result["conflict_files"], ["冲突 文件"])
        self.assertEqual(result["failed_repo"], "org/b")
        self.assertEqual(head("org/a", "qa/v1"), before)
        self.assertEqual(head("org/b", "qa/v2"), target)
        self.assertEqual(batch("qa/missing")[0], 1)
        self.assertEqual(head("org/a", "qa/v1"), before)
        with prepare("org/a", source_branch=branch, test_branch="qa/v1", expected_source_sha=source) as push:
            git("checkout", "qa/v1")
            git("commit", "--allow-empty", "-m", "concurrent")
            concurrent = git("rev-parse", "HEAD")
            git("push", str(remotes["org/a"]), "qa/v1")
            push()
            git("checkout", "qa/v2")
        self.assertEqual(batch("qa/v1")[0], 0)
        for repo in remotes:
            self.assertEqual(head(repo, "qa/v1^1"), concurrent if repo == "org/a" else before)
            self.assertEqual(head(repo, "qa/v1^2"), source)
            self.assertEqual(head(repo, branch), source)
        self.assertEqual(batch("qa/v1")[1]["results"][0]["status"], "already_up_to_date")
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertEqual(git("rev-parse", "HEAD"), target)


class TestSchemaAndStage5Reask(unittest.TestCase):
    def test_ask_targets_and_confirm_delegate_merge_validation(self) -> None:
        valid_targets = {REPO: {"base_branch": "main", "head": STAGE_LANDED}}
        ask_rec = {
            "v": 1, "kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度",
            "stage": "5", "attempt": 1, "refs": ["receipt:5#1"], "at": "2026-12-12T10:00:00Z",
            "topic": "合并主分支", "options": [], "targets": valid_targets,
        }
        validate_record(ask_rec, "请确认")

        # Non-empty options with targets must fail
        with self.assertRaises(ValidationError):
            validate_record({**ask_rec, "options": ["同意", "拒绝"]}, "bad")
        # Non-mainline ask with targets must fail
        with self.assertRaises(ValidationError):
            validate_record({**ask_rec, "key": "ask:需求设计:2#1", "topic": "需求设计"}, "bad")
        # Non-40-hex head must fail
        with self.assertRaises(ValidationError):
            validate_record({**ask_rec, "targets": {REPO: {"base_branch": "main", "head": "short"}}}, "bad")

        conf_ok = {
            "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户",
            "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "at": "2026-12-12T10:00:01Z",
            "decision": "同意", "delegate_merge": True, "targets": valid_targets,
        }
        validate_record(conf_ok, "ok")
        validate_confirm_against_ask(conf_ok, ask_rec)

        # Reject by=偏好, decision=拒绝, missing targets, or mismatched targets
        with self.assertRaises(ValidationError):
            validate_record({**conf_ok, "key": "confirm:自动:合并主分支:5#1", "by": "偏好"}, "bad")
        with self.assertRaises(ValidationError):
            validate_record({**conf_ok, "decision": "拒绝"}, "bad")
        with self.assertRaises(ValidationError):
            validate_record({k: v for k, v in conf_ok.items() if k != "targets"}, "bad")
        with self.assertRaises(ValidationError):
            validate_confirm_against_ask(
                {**conf_ok, "targets": {REPO: {"base_branch": "main", "head": STAGE_LANDED_2}}},
                ask_rec,
            )

    def test_stage5_baseline_drift_emits_versioned_reask_and_blocks_stale_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=True, delegate_merge=True,
            )
            # Drift live baseline tip from STAGE_LANDED -> STAGE_LANDED_2
            forge.data["repos"][REPO]["branch_heads"][baseline] = STAGE_LANDED_2
            forge.data["repos"][REPO]["baselines"][baseline]["tip"] = STAGE_LANDED_2
            forge.data["repos"][REPO]["ancestry"][STAGE_LANDED_2] = [STAGE_LANDED]
            forge.save()

            hyd = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER)
            folded = fold_issue(hyd, OWNER)
            acts, _ = evaluate_issue(folded, {"owner": OWNER, "repos": [REPO]})
            self.assertEqual(len(acts), 1, acts)
            act = acts[0]
            self.assertEqual(act["type"], "记待您确认并敲搭档")
            self.assertEqual(act["local_ask_key"], "ask:合并主分支:5#1:p1:r1")
            self.assertEqual(act["options"], [])
            self.assertEqual(act["targets"], {REPO: {"base_branch": "main", "head": STAGE_LANDED_2}})

            # Partner `loop reask` on drifted mainline ask also works and writes fresh targets
            rc, out, err = _run_cli(
                partner_dir, store_path, config_path,
                ["reask", "--ask", f"{ref}:ask:合并主分支:5#1"],
                env_home=td,
            )
            self.assertEqual(rc, 0, (out, err))
            reask_payload = json.loads(out)
            self.assertEqual(reask_payload["key"], "ask:合并主分支:5#1:p1:r1")

            # After newer round ask is posted and unanswered, old approval MUST NOT be reused!
            forge.reload()
            hyd2 = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER)
            folded2 = fold_issue(hyd2, OWNER)
            acts2, waiting2 = evaluate_issue(folded2, {"owner": OWNER, "repos": [REPO]})
            self.assertEqual(acts2, [], acts2)
            self.assertTrue(
                any(w.get("on") == "用户" and w.get("ask") == "ask:合并主分支:5#1:p1:r1" for w in waiting2),
                waiting2,
            )

            # Attempting `confirm --delegate_merge` against stale `ask:合并主分支:5#1` MUST fail rc=1!
            bad_conf = root / "stale-confirm.md"
            bad_conf.write_text(
                "---\n"
                + json.dumps({
                    "decision": "同意",
                    "delegate_merge": True,
                    "targets": {REPO: {"base_branch": "main", "head": STAGE_LANDED}},
                    "refs": ["ask:合并主分支:5#1"],
                    "key": "confirm:stale-mainline",
                }, ensure_ascii=False)
                + "\n---\nstale",
                encoding="utf-8",
            )
            rc_stale, _, err_stale = _run_cli(
                partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--file", str(bad_conf)],
                env_home=td,
            )
            self.assertEqual(rc_stale, 1, err_stale)


class TestControlledMainlineMergeAndRecovery(unittest.TestCase):
    def test_track_ask_and_stage5_brief_show_release(self) -> None:
        from xxn_lite_loop.engine.render import render_brief_body

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            forge, _, _, _, _, ref, baseline, _ = _seed_stage5_ready_issue(
                Path(td), with_ask=False, release="release/v1")
            issue = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, force_mainline_check=True)
            folded = fold_issue(issue, OWNER)
            actions, _ = evaluate_issue(folded, {"owner": OWNER, "repos": [REPO]})
            ask, = actions
            self.assertEqual(ask["targets"], {REPO: {"base_branch": "release/v1", "head": STAGE_LANDED}})
            route = f"{REPO}：main -> {baseline} -> release/v1"
            self.assertIn(route, ask["summary"])
            _, body, _ = render_brief_body(folded, "阶段", "5", 1, [])
            self.assertIn(route, body)

    def test_track_manual_landing_without_ci(self) -> None:
        for method in ("merge", "squash", "ff", "direct"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"XXN_LOOP_HOME": td}
            ):
                release = "release/v1"
                forge, store, cfg, partner, _, ref, baseline, _ = _seed_stage5_ready_issue(
                    Path(td), release=release, delegate_merge=False,
                    ask_targets={REPO: {"base_branch": release, "head": STAGE_LANDED}})
                project = forge.data["repos"][REPO]
                landed = STAGE_LANDED if method in ("ff", "direct") else MAINLINE_LANDED
                project["branch_heads"][release] = landed
                if method != "direct":
                    project["extra_prs"] = [{
                        "pr": f"{REPO}#99", "head": STAGE_LANDED, "head_branch": baseline,
                        "base_branch": release, "same_repo": True, "state": "merged", "merged": True,
                        "squash": method == "squash", "landed_sha": landed, "merged_at": "2026-12-12T10:01:00Z",
                    }]
                forge.save()
                rc, out, err = _run_cli(partner, store, cfg, ["merge", "--mainline", "--issue", ref, "--json"], env_home=td)
                self.assertEqual(rc, 0, (out, err))
                self.assertEqual(json.loads(out)["attribution"], "platform_only")
                if method != "direct":
                    self.assertEqual(json.loads(out)["pr"], f"{REPO}#99")

    def test_mainline_pr_preflight_uses_destination_policy(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            root = Path(td)
            _, store, cfg, partner, _, ref, _, _ = _seed_stage5_ready_issue(root, title="MAIN_SECRET")
            before = store.read_bytes(), (root / "write-log.jsonl").read_bytes()
            for word in ("MAIN_SECRET", "由授权确认"):
                (root / "redact.yaml").write_text(f"v: 1\nterms: [{word}]", encoding="utf-8")
                rc, out, err = _run_cli(partner, store, cfg, ["merge", "--mainline", "--issue", ref], env_home=td)
                self.assertEqual(rc, 1, (out, err))
                self.assertIn("外发敏感词", err)
                self.assertNotIn(word, err)
                self.assertEqual(before, (store.read_bytes(), (root / "write-log.jsonl").read_bytes()))

    def test_track_mainline_merge_targets_release_only(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            release = "release/v1"
            forge, store, cfg, partner, _, ref, baseline, _ = _seed_stage5_ready_issue(
                Path(td), release=release, ask_targets={REPO: {"base_branch": release, "head": STAGE_LANDED}},
                mainline_pr_required_ci={"build": "pass"})
            args = ["merge", "--mainline", "--issue", ref, "--json"]
            rc, out, err = _run_cli(partner, store, cfg, args, env_home=td)
            self.assertEqual(rc, 0, (out, err))
            forge.reload()
            heads = forge.data["repos"][REPO]["branch_heads"]
            self.assertEqual(heads["main"], ANCHOR)
            self.assertNotEqual(heads[release], ANCHOR)
            self.assertTrue(forge.inspect_mainline_landing(
                REPO, baseline, target_branch=release, required_stage_commits=(STAGE_LANDED,))["verified"])
            self.assertFalse(forge.inspect_mainline_landing(
                REPO, baseline, required_stage_commits=(STAGE_LANDED,))["verified"])

    def test_default_merge_notice_only_on_authorized_default(self) -> None:
        for method, cli in ((None, []), ("squash", []), (None, ["--merge-method", "squash"])):
            with self.subTest(method=method, cli=cli), tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"XXN_LOOP_HOME": td}
            ):
                policy = {"allow_mainline_merge": True}
                if method:
                    policy["merge_method"] = method
                _, store, cfg, partner, _, ref, _, _ = _seed_stage5_ready_issue(
                    Path(td), repos_config={REPO: policy}, mainline_pr_required_ci={"build": "pass"})
                args = ["merge", "--mainline", "--issue", ref, "--json", *cli]
                rc, out, err = _run_cli(partner, store, cfg, args, env_home=td)
                self.assertEqual(rc, 0, (out, err))
                if not method and not cli:
                    notice = json.loads(out)["merge_method_notice"]
                    self.assertIn(notice, err)
                    self.assertIn(CONFIG_LOCATION_HINT, notice)
                    self.assertIn(f"repos_config.{REPO}.merge_method", notice)
                    self.assertEqual(check_no_host_or_model_binding(notice), [])
                    rc, out, err = _run_cli(partner, store, cfg, args, env_home=td)
                    self.assertEqual(rc, 1, (out, err))
                    self.assertIn("无需重复合并", err)
                self.assertNotIn("merge_method_notice", out)
                self.assertNotIn(CONFIG_LOCATION_HINT, err)

    def test_merge_rejection_guidance_is_specific(self) -> None:
        from xxn_lite_loop.forge_merge import classify_merge_rejection

        for msg, guided in (("Merge commits are not allowed", True), ("405 Method Not Allowed", False),
                            ("fast-forward merge is not possible", False), ("linear history required", True)):
            result = classify_merge_rejection("github", http_status=405, err_msg=msg, repo=REPO,
                pr_id=f"{REPO}#55", expected_head=STAGE_LANDED, expected_base_branch="main", reread_pr=None)
            self.assertEqual(result.status, "failed")
            self.assertEqual(CONFIG_LOCATION_HINT in result.detail, guided, msg)
            self.assertEqual(f"repos_config.{REPO}.merge_method" in result.detail, guided)
            self.assertEqual(check_no_host_or_model_binding(result.detail), [])

    def test_merge_rejection_preserves_reread_drift_and_conflict(self) -> None:
        from xxn_lite_loop.forge_merge import classify_merge_rejection

        for expected_base in ("main", "loop/org+app-1-main"):
            for change, status in (({"base_branch": "other"}, "base_mismatch"),
                                   ({"head": ANCHOR}, "head_mismatch"), ({"conflict": True}, "conflict")):
                result = classify_merge_rejection(
                    "github", http_status=405, err_msg="Linear history is required", repo=REPO,
                    pr_id=f"{REPO}#55", expected_head=STAGE_LANDED, expected_base_branch=expected_base,
                    reread_pr={"state": "open", "base_branch": expected_base, "head": STAGE_LANDED, **change},
                )
                self.assertEqual(result.status, status, result)
                self.assertNotIn(CONFIG_LOCATION_HINT, result.detail)

    def test_explicit_config_controls_mainline_even_when_home_disagrees(self) -> None:
        for allow in (False, True):
            with self.subTest(allow=allow), tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
                root = Path(td)
                _, store, cfg, partner, _, ref, _, _ = _seed_stage5_ready_issue(
                    root, repos_config={REPO: {"allow_mainline_merge": allow}}, mainline_pr_required_ci={"build": "pass"})
                other = json.loads(cfg.read_text(encoding="utf-8"))
                other["repos_config"][REPO]["allow_mainline_merge"] = not allow
                (root / ".loop-config.json").write_text(json.dumps(other), encoding="utf-8")
                before = store.read_bytes()
                rc, out, err = _run_cli(partner, store, cfg, [
                    "merge", "--mainline", "--issue", ref, "--repo", REPO,
                ], env_home=td)
                self.assertEqual(rc, 0 if allow else 1, (out, err))
                if allow:
                    self.assertNotEqual(before, store.read_bytes())
                else:
                    self.assertEqual(before, store.read_bytes())
                    for token in ("Loop 主目录", ".loop-config.json", "--config", "LOOP_CONFIG"):
                        self.assertIn(token, err)
                    self.assertNotIn(td, err)

    def test_mainline_authorization_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            root = Path(td)
            _, store, path, partner, _, ref, _, _ = _seed_stage5_ready_issue(
                root, mainline_pr_required_ci={"build": "pass"}
            )
            original = store.read_bytes()
            for flags in ({}, {"allow_mainline_merge": False}, {"allow_mainline_merge": "true"}):
                path.write_text(json.dumps({"owner": OWNER, "repos": [REPO], "repos_config": {REPO: flags}}))
                for extra in ([], ["--update-branch"]):
                    with self.subTest(flags=flags, extra=extra):
                        rc, out, err = _run_cli(partner, store, path, [
                            "merge", "--mainline", "--issue", ref, "--repo", REPO, *extra,
                        ], env_home=td)
                        self.assertEqual(rc, 1, (out, err))
                        self.assertIn("allow_mainline_merge", err)
                        self.assertNotIn(td, err)
                        self.assertEqual(original, store.read_bytes())
                        for cls in (MergePendingStore, MergeWitnessStore):
                            self.assertFalse(cls(fallback_dir=root).path_for(ref, f"mainline:{REPO}").exists())

    def test_protected_no_pipeline_has_no_grace_even_after_create(self):
        from datetime import datetime, timezone

        now = datetime(2026, 12, 12, 11, tzinfo=timezone.utc)
        for allow in (True, False):
            for age in (None, 20, 3600):
                with self.subTest(allow=allow, age=age), tempfile.TemporaryDirectory() as td:
                    forge, store, cfg, partner, _, ref, base, _ = _seed_stage5_ready_issue(
                        Path(td), repos_config={REPO: {"allow_no_ci": allow, "merge_method": "squash"}},
                    )
                    policy = forge.data["repos"][REPO]
                    policy.update(branch_protected=not allow, protected_branches=["ma*"] if allow else [])
                    if age is not None:
                        forge.create_mainline_pr(REPO, head_branch=base, base_branch="main", title="merge")
                        policy["extra_prs"][0].update(
                            created_at="2026-12-12T10:59:40Z" if age == 20 else "2026-12-12T10:00:00Z",
                            updated_at="2026-12-12T10:59:59Z",
                        )
                    forge.save()
                    with (mock.patch("xxn_lite_loop.commands_merge_mainline._now_utc", return_value=now),
                          mock.patch.object(FakeForge, "merge_mainline_pr") as merge):
                        rc, out, err = _run_cli(partner, store, cfg, [
                            "merge", "--mainline", "--issue", ref, "--repo", REPO, "--json",
                        ], env_home=td)
                    merge.assert_not_called()
                    self.assertEqual(rc, 4 if age is None else 1, (out, err))
                    self.assertNotIn("ci_grace_wait", out)
                    self.assertIn("人工合入", out + err)
                    self.assertIn("触发 CI", out + err)
                    if age is None:
                        data = json.loads(out)
                        self.assertEqual(data["completed_steps"], ["create_mainline_pr"])
                        self.assertIn(data["pr"], data["recovery_cmd"])

    def test_first_report_only_with_recent_bound_head_and_no_results(self):
        from datetime import datetime, timezone

        now = datetime(2026, 12, 12, 11, tzinfo=timezone.utc)
        recent = "2026-12-12T10:59:40Z"
        for event, signal, expected in (
            (recent, None, 3), (None, None, 1), ("2026-12-12T10:55:00Z", None, 1),
            ("2026-12-12T11:00:01Z", None, 1), (recent, "skipped", 1), (recent, "fail", 1),
            (recent, "manual", 1), (recent, "queued", 3),
        ):
            with self.subTest(event=event, signal=signal), tempfile.TemporaryDirectory() as td:
                forge, store, cfg, partner, _, ref, base, _ = _seed_stage5_ready_issue(
                    Path(td), repos_config={REPO: {"required_ci": ["build"], "merge_method": "squash"}},
                )
                forge.create_mainline_pr(REPO, head_branch=base, base_branch="main", title="merge")
                policy = forge.data["repos"][REPO]
                policy["branch_protected"] = True
                policy["extra_prs"][0].update(
                    created_at="2026-12-12T09:00:00Z", updated_at=recent, head_event_at=event,
                    head_event_sha=STAGE_LANDED, required_ci={"build": signal},
                )
                forge.save()
                with mock.patch("xxn_lite_loop.commands_merge_mainline._now_utc", return_value=now):
                    rc, out, err = _run_cli(partner, store, cfg, [
                        "merge", "--mainline", "--issue", ref, "--repo", REPO, "--json",
                    ], env_home=td)
                self.assertEqual(rc, expected, (out, err))
                if rc == 3:
                    self.assertEqual(json.loads(out)["status"], "等待CI")
                    self.assertEqual(json.loads(out).get("ci_grace_wait", False), signal is None)

    def test_unprotected_default_mainline_waits_for_first_report_after_creation(self):
        with tempfile.TemporaryDirectory() as td:
            forge, store, cfg, partner, _, ref, _, _ = _seed_stage5_ready_issue(Path(td))
            forge.data["repos"][REPO]["branch_protected"] = False
            forge.save()
            with mock.patch.object(FakeForge, "merge_mainline_pr") as merge:
                rc, out, err = _run_cli(partner, store, cfg, [
                    "merge", "--mainline", "--issue", ref, "--repo", REPO, "--json",
                ], env_home=td)
            self.assertEqual(rc, 3, (out, err))
            self.assertTrue(json.loads(out)["ci_grace_wait"])
            merge.assert_not_called()

    def test_mainline_uses_github_and_gitlab_verdicts_at_both_checks(self):
        from datetime import datetime, timezone

        from xxn_lite_loop.forge_github import _normalize_pr
        from xxn_lite_loop.forge_gitlab import normalize_gitlab_mr

        now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
        for adapter in (GitHubForge, GitLabForge):
            fallback_cases = (("branch_pass", 0), ("branch_running", 3), ("branch_protected", 1))
            for state, expected in (
                ("protected", 1), ("unreadable", 1), ("offline", 3), ("recent", 3), ("new", 3),
                ("queued", 3), ("stale", 1), ("skipped", 1), ("failed", 1), ("pass", 0), ("exempt", 0),
                ("final_drift", 1), ("final_unreadable", 1),
                ("retry", 3), ("edited", 1), ("default", 3), ("default_recent", 3),
                *(fallback_cases if adapter is GitLabForge else ()),
            ):
                with self.subTest(adapter=adapter.__name__, state=state), tempfile.TemporaryDirectory() as td:
                    unprotected = state in {"exempt", "default", "default_recent"}
                    flags = {"merge_method": "squash", "allow_no_ci": state in {"exempt", "branch_protected"}}
                    if not unprotected and state not in {"protected", "branch_protected"}:
                        flags["required_ci"] = ["build"]
                    forge, store, cfg, partner, _, ref, base, _ = _seed_stage5_ready_issue(
                        Path(td), repos_config={REPO: flags}, mainline_pr_required_ci={"build": "pass"},
                    )
                    if state not in {"new", "default"}:
                        forge.create_mainline_pr(REPO, head_branch=base, base_branch="main", title="merge")
                    github = adapter is GitHubForge
                    checks = []
                    sha = SRC_SHA if state == "stale" else STAGE_LANDED
                    status = {
                        "branch_running": "running", "queued": "pending", "failed": "failed", "skipped": "skipped",
                    }.get(state, "success")
                    empty = unprotected or state in {"protected", "branch_protected", "recent", "new", "retry", "edited"}

                    def request(method, path, **kwargs):
                        self.assertEqual(method, "GET")
                        if state == "offline":
                            raise ForgeNetworkError("offline")
                        code = 200
                        if path.endswith("/repository/branches/main"):
                            code = 200 if state.startswith("branch_") else 403
                            data = {"name": "main", "protected": True}
                        elif (path.endswith("/branches/main") and "/rules/" not in path) or "/protected_branches?" in path:
                            checks.append(path)
                            if state.startswith("branch_") or state == "unreadable" or (state == "final_unreadable" and len(checks) == 2):
                                code = 403
                            data = {"protected": False} if github else ([] if unprotected else [{"name": "ma*"}])
                        elif "/rules/branches/" in path:
                            data = [] if unprotected else [{"type": "deletion"}]
                        elif "/check-runs?" in path:
                            data = {"check_runs": [] if empty else [{
                                "name": "build", "head_sha": sha,
                                "status": "queued" if state == "queued" else "completed",
                                "conclusion": "failure" if state == "failed" else status,
                            }]}
                        elif "/statuses?" in path or "/bridges?" in path or "/pipelines?" in path:
                            data = []
                        elif "/commits/" in path:
                            stamp = "2026-12-12T11:59:40Z" if state in {"recent", "default_recent"} else "2026-01-01T00:00:00Z"
                            data = {"sha": sha, "id": sha, "committed_date": stamp, "commit": {"committer": {"date": stamp}}}
                        elif "/jobs?" in path:
                            data = [{"name": "build", "id": 1, "status": status}]
                        else:
                            self.fail(path)
                        return HttpApiResponse(status=code, headers={}, body_text="", body_json=data, returncode=0, stderr="")

                    remote = adapter(owner=OWNER, repos_config={REPO: flags}, pinned_token="mock")
                    snapshot = {"head": STAGE_LANDED, "repo": REPO, "base_branch": "main", "pr": REPO + ("#11" if github else "!11")}
                    raw = {"head_pipeline": None if empty else {"id": 7, "source": "push", "sha": sha, "status": status}}

                    def read_pr(*args, **kwargs):
                        head = SRC_SHA if state == "final_drift" and checks else STAGE_LANDED
                        pr = dict(snapshot, head=head)
                        if state in {"retry", "edited"}:
                            dates = {
                                "created_at": "2026-12-12T11:59:40Z" if state == "retry" else "2026-01-01T00:00:00Z",
                                "updated_at": "2026-12-12T11:59:59Z",
                            }
                            if github:
                                return _normalize_pr(REPO, {
                                    "number": 11, "head": {"sha": head}, "base": {"ref": "main"}, "commits": 3, **dates,
                                })
                            pr = normalize_gitlab_mr(REPO, {"iid": 11, "sha": head, "target_branch": "main", **dates})
                        return pr if github else (REPO, pr, raw)

                    with (
                        mock.patch.object(remote, "get_pr" if github else "_resolve_mr_detail", side_effect=read_pr),
                        mock.patch.object(remote._client, "request", side_effect=request),
                        mock.patch.object(FakeForge, "check_pr_required_ci_verdict", side_effect=remote.check_pr_required_ci_verdict),
                        mock.patch("xxn_lite_loop.commands_merge_mainline._now_utc", return_value=now),
                    ):
                        rc, out, err = _run_cli(partner, store, cfg, [
                            "merge", "--mainline", "--issue", ref, "--repo", REPO, "--json",
                        ], env_home=td)
                    self.assertEqual(rc, expected, (out, err))
                    if state == "branch_protected":
                        self.assertIn("人工合入", out + err)
                    if state.startswith("final_") or expected == 0:
                        self.assertEqual(len(checks), 2)
                    if expected == 3:
                        payload = json.loads(out)
                        self.assertEqual(payload.get("ci_grace_wait", False), state in {"recent", "new", "retry", "default", "default_recent"})
                        self.assertEqual(payload["status"], "待重试" if state == "offline" else "等待CI")
                    if expected == 0:
                        self.assertTrue(json.loads(out)["merged"])

    def test_fake_no_ci_requires_explicit_unprotected_branch_and_no_signals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, store, _, _, _, ref, _, _ = _seed_stage5_ready_issue(Path(td))
            flags = {"allow_no_ci": True}
            forge = FakeForge(store, repos_config={REPO.upper(): flags})
            policy = forge.data["repos"][REPO]
            key = f"mainline:{REPO}"
            pr = {"pr": f"{REPO}#77", "repo": REPO, "base_branch": "main", "head": STAGE_LANDED}
            policy["extra_prs"] = [pr]

            def check(unit=key):
                return forge.check_pr_required_ci(ref, unit, repo=REPO, pr_id=pr["pr"])

            self.assertFalse(check()[0])
            self.assertFalse(check("3.1#1")[0])
            policy["branch_protected"] = False
            self.assertIn("allow_no_ci", check()[2])
            for field, value in (
                ("protection_unverifiable", True), ("protected_branches", ["main"]),
                ("protected_branches", [{"name": "ma*"}]), ("required_ci", ["build"]),
            ):
                with self.subTest(field=field):
                    policy[field] = value
                    self.assertFalse(check()[0])
                    del policy[field]
            for status, reason in (("fail", "CI 不过"), ("skipped", "缺必需的 CI 结果"), ("running", "CI 运行中")):
                pr["required_ci"] = {"build": status}
                self.assertEqual(check()[:2], (False, reason))
            pr.pop("required_ci")
            pr["checks"] = {"optional": "pending"}
            self.assertEqual(check()[:2], (False, "CI 运行中"))
            flags["required_ci"] = ["build"]
            pr["required_ci"] = {"other": "pass"}
            self.assertFalse(check()[0])
            pr["required_ci"]["build"] = "pass"
            self.assertEqual(check(), (True, None, ""))

    def test_final_ci_refusal_clears_prepared_without_witness(self) -> None:
        from xxn_lite_loop.forge_merge import make_merge_result

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
            root = Path(td)
            forge, store, path, partner, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, mainline_pr_required_ci={"build": "pass"},
            )
            pr = forge.create_mainline_pr(REPO, head_branch=baseline, base_branch="main", title="merge", body="")
            for state, expected in (("ci_still_running", 3), ("ci_must_pass", 1)):
                result = make_merge_result("failed", repo=REPO, pr_id=pr["pr"], merge_state=state, detail=state)
                with mock.patch.object(FakeForge, "merge_mainline_pr", return_value=result) as merge:
                    rc, out, err = _run_cli(partner, store, path, [
                        "merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"
                    ], env_home=td)
                merge.assert_called_once()
                self.assertEqual(rc, expected, (out, err))
                if rc == 3:
                    self.assertEqual(json.loads(out)["status"], "等待CI")
                for cls in (MergePendingStore, MergeWitnessStore):
                    self.assertIsNone(cls(fallback_dir=root).load(ref, f"mainline:{REPO}"))

    def test_no_ci_witness_direct_and_after_crash(self) -> None:
        for crash in (False, True):
            with self.subTest(crash=crash), tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}):
                root = Path(td)
                forge, store, path, partner, _, ref, _, _ = _seed_stage5_ready_issue(
                    root, repos_config={REPO: {"allow_no_ci": True, "merge_method": "squash"}},
                )
                forge.data["repos"][REPO]["branch_protected"] = False
                forge.save()
                argv = ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"]
                key = f"mainline:{REPO}"
                evidence = []
                if crash:
                    with mock.patch.object(MergeWitnessStore, "save", side_effect=OSError("disk full")):
                        rc, out, err = _run_cli(partner, store, path, argv, env_home=td)
                    self.assertEqual(rc, 4, (out, err))
                    pending = MergePendingStore(fallback_dir=root).load(ref, key)
                    self.assertEqual(pending["phase"], "executed_verified")
                    evidence.append(pending)
                    path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}))
                    partner = root / "roles" / "调度"
                rc, out, err = _run_cli(partner, store, path, argv, env_home=td)
                self.assertEqual(rc, 0, (out, err))
                evidence.extend([json.loads(out), MergeWitnessStore(fallback_dir=root).load(ref, key)])
                for row in evidence:
                    self.assertIs(row["allow_no_ci"], True)
                    self.assertIn("allow_no_ci", row["ci_detail"])
                    self.assertEqual(row["ci_detail"], evidence[0]["ci_detail"])

    def test_three_state_pending_recovery_deleted_baseline_and_consecutive_neutral_retries(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, sched_dir, ref, baseline, confirm_cid = _seed_stage5_ready_issue(
                root,
                repos_config={REPO: {"merge_method": "squash", "allow_mainline_merge": False}},
                with_ask=True,
                with_confirm=True,
                delegate_merge=True,
                auto_delete_head_branch=True,
            )
            assert confirm_cid is not None

            # Seed an ALREADY-MERGED mainline PR AND delete baseline branch!
            merged_at = "2026-12-12T10:01:00Z"
            pr_id = f"{REPO}#77"
            r_obj = forge.data["repos"][REPO]
            r_obj["branch_heads"].pop(baseline, None)
            r_obj["branch_heads"]["main"] = MAINLINE_LANDED
            r_obj["default_branch_head"] = MAINLINE_LANDED
            r_obj["default_branch_commits"] = [ANCHOR, MAINLINE_LANDED]
            r_obj["ancestry"][MAINLINE_LANDED] = [ANCHOR, STAGE_LANDED]
            r_obj["baselines"][baseline]["deleted"] = True
            r_obj["baselines"][baseline]["deleted_tip"] = STAGE_LANDED
            r_obj["extra_prs"] = [
                {
                    "repo": REPO, "pr": pr_id, "head": STAGE_LANDED, "head_branch": baseline,
                    "base_branch": "main", "same_repo": True, "state": "merged", "merged": True,
                    "squash": True, "landed_sha": MAINLINE_LANDED, "merge_commit_sha": MAINLINE_LANDED,
                    "squash_commit_sha": MAINLINE_LANDED, "merged_at": merged_at,
                    "required_ci": {"build": "pass"},
                }
            ]
            forge.save()

            p_store = MergePendingStore(fallback_dir=root)
            w_store = MergeWitnessStore(fallback_dir=root)

            # Case 1: `prepared` pending + merged on platform (baseline deleted!)
            # -> pending guard MUST block `loop next` and `loop close --result 完成` before recovery!
            p_store.save_mainline(
                ref, repo=REPO, pr_id=pr_id, expected_head=STAGE_LANDED, expected_base_branch="main",
                phase="prepared", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                merge_method="squash",
            )
            rc_cls, _, _ = _run_cli(
                partner_dir, store_path, config_path,
                ["close", "--issue", ref, "--result", "完成", "--reason", "绕过未决"],
                env_home=td,
            )
            self.assertEqual(rc_cls, 1, "unresolved mainline pending must block close:完成")

            # Recover `prepared`: MUST NEVER fabricate bot witness!
            rc_prep, out_prep, err_prep = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_prep, 0, (out_prep, err_prep))
            prep_res = json.loads(out_prep)
            self.assertEqual(prep_res["status"], "已落盘（执行归属未知）")
            self.assertIs(prep_res["already_landed"], True)
            self.assertIsNone(prep_res["delegated"])
            self.assertEqual(prep_res["attribution"], "unknown")
            self.assertNotIn("witness_path", prep_res)
            self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

            # Case 2: TWO consecutive retries with NO pending and NO bot witness
            # -> BOTH MUST idempotently return neutral attribution="platform_only" and write ZERO witness!
            for retry_idx in (1, 2):
                rc_n, out_n, err_n = _run_cli(
                    partner_dir, store_path, config_path,
                    ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"],
                    env_home=td,
                )
                self.assertEqual(rc_n, 0, (retry_idx, out_n, err_n))
                n_res = json.loads(out_n)
                self.assertEqual(n_res["status"], "已落盘（无机器人执行见证）")
                self.assertIs(n_res["already_landed"], True)
                self.assertIsNone(n_res["delegated"])
                self.assertEqual(n_res["attribution"], "platform_only")
                self.assertNotIn("witness_path", n_res)
                self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))

            # Case 3: `executed_verified` pending + deleted baseline -> recovers witness & clears pending!
            p_store.save_mainline(
                ref, repo=REPO, pr_id=pr_id, expected_head=STAGE_LANDED, expected_base_branch="main",
                phase="executed_verified", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                merge_method="squash", landed_sha=MAINLINE_LANDED, merged_at=merged_at,
            )
            rc_rec, out_rec, err_rec = _run_cli(
                sched_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_rec, 0, (out_rec, err_rec))
            rec_res = json.loads(out_rec)
            self.assertEqual(rec_res["status"], "已合并")
            self.assertIs(rec_res["recovered"], True)
            self.assertIs(rec_res["delegated"], True)
            self.assertEqual(rec_res["landed_sha"], MAINLINE_LANDED)
            self.assertIn("witness_path", rec_res)
            self.assertNotIn("wakeup", rec_res)  # scheduler does not emit partner wakeup
            restored = w_store.load(ref, f"mainline:{REPO}")
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored["landed_sha"], MAINLINE_LANDED)
            self.assertEqual(restored["expected_head"], STAGE_LANDED)
            self.assertEqual(restored["expected_base_branch"], "main")
            self.assertEqual(restored["confirm_key"], "confirm:ask:合并主分支:5#1")
            self.assertEqual(restored["confirm_cid"], confirm_cid)
            self.assertEqual(restored["merge_method"], "squash")
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

    def test_stage_a_guards_policy_conflict_local_path_leak_ci_fail_rc4_and_wakeup_six_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, _, _ = _seed_stage5_ready_issue(
                root,
                repos_config={REPO: {"merge_method": "squash"}},
                with_ask=True,
                with_confirm=True,
                delegate_merge=True,
                mainline_pr_required_ci={"build": "fail"},
            )
            patrol_dir = root / "roles" / "巡检"

            # Mutual exclusion (--mainline + --action) -> rc=1
            rc_mx, _, _ = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--action", f"merge:{ref}:3.1#1", "--issue", ref],
                env_home=td,
            )
            self.assertEqual(rc_mx, 1)

            # Patrol role hard-rejected -> rc=1
            rc_pat, _, _ = _run_cli(
                patrol_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref],
                env_home=td,
            )
            self.assertEqual(rc_pat, 1)

            # Conflicting CLI --merge-method vs locked repos_config -> rc=1, zero PRs created
            rc_pol, _, err_pol = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--merge-method", "merge"],
                env_home=td,
            )
            self.assertEqual(rc_pol, 1)
            self.assertIn(CONFIG_LOCATION_HINT, err_pol)
            self.assertIn(f"repos_config.{REPO}.merge_method", err_pol)
            forge.reload()
            self.assertEqual(forge.data["repos"][REPO].get("extra_prs") or [], [])

            # Stage B1 creates PR, CI fails -> rc=4 (NOT rc=1!) with completed_steps=["create_mainline_pr"]
            rc_b4, out_b4, _ = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_b4, 4, out_b4)
            b4_res = json.loads(out_b4)
            self.assertEqual(b4_res["completed_steps"], ["create_mainline_pr"])
            pr_id = b4_res["pr"]

            # Flip CI to pass -> merge succeeds, emits exact 6-key wakeup for 搭档!
            forge.reload()
            for ep in forge.data["repos"][REPO]["extra_prs"]:
                if ep["pr"] == pr_id:
                    ep["required_ci"] = {"build": "pass"}
            forge.save()

            rc_ok, out_ok, err_ok = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_ok, 0, (out_ok, err_ok))
            ok_res = json.loads(out_ok)
            self.assertIs(ok_res["merged"], True)
            self.assertEqual(ok_res["merge_method"], "squash")
            wakeup = ok_res.get("wakeup")
            self.assertIsInstance(wakeup, dict)
            for role_key in ("scheduler", "patrol"):
                self.assertIn(role_key, wakeup)
                self.assertEqual(
                    set(wakeup[role_key].keys()),
                    {"needed", "reason", "model", "title", "run_dir", "first_message"},
                )

        # Local-path leak in issue title before create_mainline_pr -> Stage A rc=1, 0 PRs created!
        with tempfile.TemporaryDirectory() as td2, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td2}, clear=False):
            root2 = Path(td2)
            forge2, store2, cfg2, partner2, _, ref2, _, _ = _seed_stage5_ready_issue(
                root2,
                title="leak /Users/alice/secret/file.py",
                with_ask=True,
                with_confirm=True,
                delegate_merge=True,
            )
            rc_lk, _, err_lk = _run_cli(
                partner2, store2, cfg2,
                ["merge", "--mainline", "--issue", ref2, "--repo", REPO],
                env_home=td2,
            )
            self.assertEqual(rc_lk, 1, err_lk)
            forge2.reload()
            self.assertEqual(forge2.data["repos"][REPO].get("extra_prs") or [], [])

        with tempfile.TemporaryDirectory() as td3, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td3}, clear=False):
            root3 = Path(td3)
            (root3 / "preferences.yaml").write_text(
                "models:\n"
                "  stage: [stage-only-1, stage-only-2]\n"
                "  scheduler:\n"
                "    - model: sched-pool-m1\n"
                "      use: 主干合并后推进\n"
                "    - sched-pool-m2\n",
                encoding="utf-8",
            )
            forge3, store3, cfg3, partner3, _, ref3, _, _ = _seed_stage5_ready_issue(
                root3,
                mainline_pr_required_ci={"build": "pass"},
                with_ask=True,
                with_confirm=True,
                delegate_merge=True,
            )
            rc_pool, out_pool, err_pool = _run_cli(
                partner3, store3, cfg3,
                ["merge", "--mainline", "--issue", ref3, "--repo", REPO, "--json"],
                env_home=td3,
            )
            self.assertEqual(rc_pool, 0, (out_pool, err_pool))
            pool_res = json.loads(out_pool)
            self.assertIs(pool_res["merged"], True)
            wk = pool_res["wakeup"]
            self.assertEqual(
                set(wk["scheduler"].keys()),
                {"needed", "reason", "model", "model_candidates", "title", "run_dir", "first_message"},
            )
            self.assertEqual(wk["scheduler"]["model"], "sched-pool-m1")
            self.assertEqual(
                wk["scheduler"]["model_candidates"],
                [{"model": "sched-pool-m1", "use": "主干合并后推进"}, {"model": "sched-pool-m2"}],
            )
            self.assertEqual(
                set(wk["patrol"].keys()),
                {"needed", "reason", "model", "title", "run_dir", "first_message"},
            )
            self.assertIsNone(wk["patrol"]["model"])


class TestGitHubAndGitLabMainlineAdapters(unittest.TestCase):
    def test_track_platform_release_guard(self) -> None:
        from xxn_lite_loop.forge import ForgeNotFoundError

        for adapter in (GitHubForge, GitLabForge):
            with self.subTest(platform=adapter.__name__):
                forge = adapter(owner=OWNER, pinned_token="tok")
                github = adapter is GitHubForge
                branch = "release/v1"
                head = "loop/app-1-main"
                raw = ({"number": 10, "state": "open", "head": {"ref": head, "sha": STAGE_LANDED,
                        "repo": {"full_name": REPO}}, "base": {"ref": branch, "repo": {"full_name": REPO}}}
                       if github else {"iid": 10, "state": "opened", "source_branch": head,
                        "target_branch": branch, "source_project_id": 1, "target_project_id": 1, "sha": STAGE_LANDED})

                def read(path, **kwargs):
                    if path == "user":
                        return {"login": OWNER, "username": OWNER, "id": 1}
                    if path.endswith("/branches/release%2Fv1"):
                        return {"commit": {"sha" if github else "id": ANCHOR}}
                    if path.endswith("/branches/missing"):
                        raise ForgeNotFoundError("missing")
                    self.assertIn(path, ("repos/org/app", "projects/org%2Fapp"))
                    return {"default_branch": "main"}

                with mock.patch.object(forge._client, "get_json", side_effect=read), mock.patch.object(
                    forge._client, "write_json", return_value=raw
                ) as write:
                    with self.assertRaises(ForgeConflictError):
                        forge.create_mainline_pr(REPO, head_branch=head, base_branch=branch, title="t")
                    with self.assertRaises(ForgeConflictError):
                        forge.create_mainline_pr(REPO, head_branch=head, base_branch="main", title="t",
                                                 allowed_base_branch=branch)
                    with self.assertRaises(ForgeNotFoundError):
                        forge.create_mainline_pr(REPO, head_branch=head, base_branch="missing", title="t",
                                                 allowed_base_branch="missing")
                    write.assert_not_called()
                    result = forge.create_mainline_pr(REPO, head_branch=head, base_branch=branch, title="t",
                                                      allowed_base_branch=branch)
                    self.assertEqual(result["base_branch"], branch)
                    self.assertEqual(write.call_args.kwargs["json_body"]["base" if github else "target_branch"], branch)

    def test_github_allow_no_ci_false_create_and_merge_mainline_pr(self) -> None:
        gh = GitHubForge(
            host="github.com",
            owner=OWNER,
            repos_config={REPO: {"allow_no_ci": True, "merge_method": "squash"}},
            pinned_token="tok",
            resolve_token=False,
            issue_fetcher=lambda _ref: {"ref": f"{REPO}#1", "repo": REPO, "number": 1, "comments": []},
            issue_owner=OWNER,
        )
        # Channel isolation: create_pr still rejects non-loop/* base
        with self.assertRaises(ValueError):
            gh.create_pr(REPO, head_branch="loopwork/x", base_branch="main", title="t", body="")

        # create_mainline_pr rejects loop/* base and auto-close keywords
        with self.assertRaises(ValueError):
            gh.create_mainline_pr(REPO, head_branch="loop/x", base_branch="loop/y", title="t", body="")
        with self.assertRaises(ValueError):
            gh.create_mainline_pr(REPO, head_branch="loop/x", base_branch="main", title="Closes #1", body="")

        pr_raw = {
            "number": 55,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": "[Loop] 合并主分支",
            "body": f"Loop: {REPO}#1",
            "html_url": f"https://github.com/{REPO}/pull/55",
            "head": {"ref": "loop/org+app-1-main", "sha": STAGE_LANDED, "repo": {"full_name": REPO}},
            "base": {"ref": "main", "sha": ANCHOR, "repo": {"full_name": REPO}},
            "mergeable": True,
            "mergeable_state": "clean",
        }
        pr_merged = {**pr_raw, "state": "closed", "merged": True, "merged_at": "2026-12-12T10:05:00Z", "merge_commit_sha": MAINLINE_LANDED}

        runs = []
        repo_meta = {"default_branch": "main", "allow_squash_merge": True}
        reject_put = False

        def _fake_request(method: str, path: str, **kwargs: Any) -> HttpApiResponse:
            if method == "GET" and path == "user":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"login": OWNER}, returncode=0, stderr="")
            if method == "GET" and path == f"repos/{REPO}":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json=repo_meta, returncode=0, stderr="")
            if method == "GET" and path.startswith(f"repos/{REPO}/git/ref/heads/main"):
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"object": {"sha": ANCHOR}}, returncode=0, stderr="")
            if method == "POST" and path == f"repos/{REPO}/pulls":
                return HttpApiResponse(status=201, headers={}, body_text="{}", body_json=pr_raw, returncode=0, stderr="")
            if method == "GET" and path == f"repos/{REPO}/pulls/55":
                return HttpApiResponse(
                    status=200,
                    headers={"date": "Sat, 12 Dec 2026 10:05:00 GMT"},
                    body_text="{}",
                    body_json=pr_merged if merged_flag[0] else pr_raw,
                    returncode=0,
                    stderr="",
                )
            if method == "GET" and path == f"repos/{REPO}/commits/{STAGE_LANDED}":
                commit = {"sha": STAGE_LANDED, "commit": {"committer": {"date": "2026-12-12T11:59:45Z"}}}
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json=commit, returncode=0, stderr="")
            if method == "GET" and f"/commits/{STAGE_LANDED}/check-runs" in path:
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"check_runs": runs}, returncode=0, stderr="")
            if method == "GET" and f"/commits/{STAGE_LANDED}/statuses" in path:
                return HttpApiResponse(status=200, headers={}, body_text="[]", body_json=[], returncode=0, stderr="")
            if method == "GET" and path == f"repos/{REPO}/branches/main":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"name": "main", "protected": False}, returncode=0, stderr="")
            if method == "GET" and "rules/branches/main" in path:
                return HttpApiResponse(status=200, headers={}, body_text="[]", body_json=[], returncode=0, stderr="")
            if method == "GET" and "branches/main/protection" in path:
                return HttpApiResponse(status=404, headers={}, body_text="{}", body_json={"message": "Branch not protected"}, returncode=0, stderr="")
            if method == "POST" and path == "graphql":
                return HttpApiResponse(
                    status=200,
                    headers={},
                    body_text="{}",
                    body_json={"data": {"repository": {"pr_55": {"mergeQueueEntry": None}}}},
                    returncode=0,
                    stderr="",
                )
            if method == "PUT" and path == f"repos/{REPO}/pulls/55/merge":
                if reject_put:
                    return HttpApiResponse(status=405, headers={}, body_text="", returncode=0, stderr="",
                                           body_json={"message": "Merge commits are not allowed"})
                merged_flag[0] = True
                return HttpApiResponse(
                    status=200,
                    headers={"date": "Sat, 12 Dec 2026 10:05:00 GMT"},
                    body_text="{}",
                    body_json={"merged": True, "sha": MAINLINE_LANDED, "message": "Merged"},
                    returncode=0,
                    stderr="",
                )
            raise AssertionError(f"unexpected GitHub request: {method} {path}")

        merged_flag = [False]
        with mock.patch.object(gh._client, "request", side_effect=_fake_request):
            created = gh.create_mainline_pr(REPO, head_branch="loop/org+app-1-main", base_branch="main", title="[Loop] 合并主分支", body=f"Loop: {REPO}#1")
            self.assertEqual(created["pr"], f"{REPO}#55")
            # allow_no_ci=None respects repos_config.allow_no_ci=True on unprotected branch
            ok_stage, _, _ = gh.check_pr_required_ci(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#55", allow_no_ci=None)
            self.assertTrue(ok_stage)
            # allow_no_ci=False hard-forbids no-CI on mainline channel!
            ok_ml, reason_ml, _ = gh.check_pr_required_ci(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#55", allow_no_ci=False)
            self.assertFalse(ok_ml)
            self.assertEqual(reason_ml, "缺必需的 CI 结果")
            gh._repos_config = {REPO.upper(): {"allow_no_ci": True, "required_ci": ["build"]}}

            def check():
                return gh.check_pr_required_ci(
                    f"{REPO}#1", f"mainline:{REPO}", repo=REPO, pr_id=f"{REPO}#55", allow_no_ci=True
                )

            self.assertFalse(check()[0])
            runs.append({"name": "build", "status": "completed", "conclusion": "skipped"})
            runs.append({"name": "optional", "status": "completed", "conclusion": "success"})
            self.assertFalse(check()[0])
            runs[0]["conclusion"] = "success"
            runs[1]["conclusion"] = "failure"
            self.assertEqual(check(), (True, None, ""))
            repo_meta.update(allow_squash_merge=False, allow_merge_commit=True)
            refused = gh.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}#55", expected_head=STAGE_LANDED,
                expected_base_branch="main", merge_method="squash", confirm_cid=12,
            )
            self.assertFalse(merged_flag[0])
            self.assertEqual(refused.status, "failed")
            self.assertIn(CONFIG_LOCATION_HINT, refused.detail)
            self.assertIn("允许", refused.detail)
            self.assertEqual(check_no_host_or_model_binding(refused.detail), [])
            repo_meta.pop("allow_squash_merge")
            reject_put = True
            rejected = gh.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}#55", expected_head=STAGE_LANDED,
                expected_base_branch="main", merge_method="squash", confirm_cid=12,
            )
            self.assertEqual(rejected.status, "failed", rejected)
            self.assertIn(CONFIG_LOCATION_HINT, rejected.detail)
            self.assertIn(f"repos_config.{REPO}.merge_method", rejected.detail)
            reject_put = False
            # merge_mainline_pr returns landed_sha, merge_method, merged_at
            mres = gh.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}#55",
                expected_head=STAGE_LANDED, expected_base_branch="main",
                merge_method="squash", confirm_cid=12,
            )
            self.assertTrue(mres.merged)
            self.assertEqual(mres.landed_sha, MAINLINE_LANDED)
            self.assertEqual(mres.merge_method, "squash")
            self.assertEqual(mres.merged_at, "2026-12-12T10:05:00Z")

    def test_gitlab_allow_no_ci_false_rejects_rebase_and_computes_mainline_comment_window(self) -> None:
        gl = GitLabForge(
            host="gitlab.example.com",
            owner=OWNER,
            repos_config={REPO: {"allow_no_ci": True, "merge_method": "squash"}},
            pinned_token="tok",
            resolve_token=False,
            issue_fetcher=lambda _ref: {"ref": f"{REPO}#1", "repo": REPO, "number": 1, "comments": []},
            issue_owner=OWNER,
        )
        # GitLab rejects rebase on merge_mainline_pr
        with self.assertRaises(ValidationError):
            gl.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}!12",
                expected_head=STAGE_LANDED, expected_base_branch="main",
                merge_method="rebase",
            )

        mr_raw = {
            "iid": 12,
            "state": "opened",
            "title": "[Loop] 合并主分支",
            "description": f"Loop: {REPO}#1",
            "source_branch": "loop/org+app-1-main",
            "target_branch": "main",
            "source_project_id": 100,
            "target_project_id": 100,
            "sha": STAGE_LANDED,
            "web_url": f"https://gitlab.example.com/{REPO}/-/merge_requests/12",
            "merge_status": "can_be_merged",
            "detailed_merge_status": "mergeable",
            "draft": False,
            "has_conflicts": False,
            "head_pipeline": None,
        }

        protected = []
        reject_put = True

        def _fake_gl(method: str, path: str, **kwargs: Any) -> HttpApiResponse:
            if method == "GET" and path == "user":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"username": OWNER, "id": 1}, returncode=0, stderr="")
            if method == "GET" and path == "version":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"version": "16.3.0"}, returncode=0, stderr="")
            if method == "GET" and path == "projects/org%2Fapp":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"default_branch": "main"}, returncode=0, stderr="")
            if method == "GET" and path == "projects/org%2Fapp/repository/branches/main":
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json={"commit": {"id": ANCHOR}, "protected": False}, returncode=0, stderr="")
            if method == "GET" and path == f"projects/org%2Fapp/repository/commits/{STAGE_LANDED}":
                commit = {"id": STAGE_LANDED, "committed_date": "2026-12-12T11:59:45Z"}
                return HttpApiResponse(status=200, headers={}, body_text="{}", body_json=commit, returncode=0, stderr="")
            if method == "GET" and path.startswith("projects/org%2Fapp/protected_branches?"):
                return HttpApiResponse(status=200, headers={}, body_text="[]", body_json=protected, returncode=0, stderr="")
            if method == "GET" and path == "projects/org%2Fapp/protected_branches/main":
                return HttpApiResponse(status=404, headers={}, body_text="{}", body_json={"message": "404 Not found"}, returncode=0, stderr="")
            if method == "GET" and path.split("?", 1)[0] == "projects/org%2Fapp/merge_requests/12":
                return HttpApiResponse(status=200, headers={"date": "Sat, 12 Dec 2026 10:05:00 GMT"}, body_text="{}", body_json=mr_raw, returncode=0, stderr="")
            if method == "GET" and path.startswith("projects/org%2Fapp/merge_requests/12/pipelines"):
                return HttpApiResponse(status=200, headers={}, body_text="[]", body_json=[], returncode=0, stderr="")
            if method == "PUT" and path == "projects/org%2Fapp/merge_requests/12/merge":
                body = kwargs.get("json_body") or {}
                self.assertIs(body.get("squash"), True)
                if reject_put:
                    return HttpApiResponse(status=405, headers={}, body_text="", returncode=0, stderr="",
                                           body_json={"message": "Squash merges are not allowed"})
                return HttpApiResponse(
                    status=200,
                    headers={"date": "Sat, 12 Dec 2026 10:05:00 GMT"},
                    body_text="{}",
                    body_json={
                        **mr_raw, "state": "merged", "squash": True,
                        "squash_commit_sha": MAINLINE_LANDED, "merged_at": "2026-12-12T10:05:00Z",
                    },
                    returncode=0,
                    stderr="",
                )
            raise AssertionError(f"unexpected GitLab request: {method} {path}")

        with mock.patch.object(gl._client, "request", side_effect=_fake_gl):
            ok_ml, reason_ml, _ = gl.check_pr_required_ci(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12", allow_no_ci=False)
            self.assertFalse(ok_ml)
            self.assertEqual(reason_ml, "缺必需的 CI 结果")
            def check():
                return gl.check_pr_required_ci(f"{REPO}#1", f"mainline:{REPO}", repo=REPO, pr_id=f"{REPO}!12", allow_no_ci=True)

            gl._repos_config = {REPO.upper(): {"allow_no_ci": True}}
            self.assertIn("allow_no_ci", check()[2])
            protected.append({"name": "ma*"})
            self.assertFalse(check()[0])
            protected.clear()
            for state, reason in (("ci_still_running", "CI 运行中"), ("ci_must_pass", "缺必需的 CI 结果")):
                mr_raw["detailed_merge_status"] = state
                self.assertEqual(check()[:2], (False, reason))
                gl._client.request.reset_mock()
                refused = gl.merge_mainline_pr(
                    f"{REPO}#1", repo=REPO, pr_id=f"{REPO}!12", expected_head=STAGE_LANDED,
                    expected_base_branch="main", merge_method="squash", confirm_cid=12,
                )
                self.assertFalse(refused.merged)
                self.assertEqual(refused.merge_state, state)
                self.assertFalse(any(call.args[0] == "PUT" for call in gl._client.request.call_args_list))
            mr_raw["detailed_merge_status"] = "mergeable"
            rejected = gl.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}!12", expected_head=STAGE_LANDED,
                expected_base_branch="main", merge_method="squash", confirm_cid=12,
            )
            self.assertEqual(rejected.status, "failed", rejected)
            self.assertIn(CONFIG_LOCATION_HINT, rejected.detail)
            self.assertIn(f"repos_config.{REPO}.merge_method", rejected.detail)
            self.assertNotIn("rebase", rejected.detail)
            reject_put = False
            mres = gl.merge_mainline_pr(
                f"{REPO}#1", repo=REPO, pr_id=f"{REPO}!12",
                expected_head=STAGE_LANDED, expected_base_branch="main",
                merge_method="squash", confirm_cid=12,
            )
            self.assertTrue(mres.merged)
            self.assertEqual(mres.landed_sha, MAINLINE_LANDED)
            self.assertEqual(mres.merge_method, "squash")
            self.assertEqual(mres.merged_at, "2026-12-12T10:05:00Z")

        # Verify compute_mainline_critical_comment_window operates without `_parse_ua_key`
        c_body = render_record_comment(
            "t",
            {
                "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:5#1",
                "by": "用户", "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"],
                "at": "2026-12-12T10:00:12Z", "decision": "同意",
            },
            "同意",
        )
        win = compute_mainline_critical_comment_window(
            {"ref": f"{REPO}#1", "repo": REPO, "number": 1, "comments": [{"id": 12, "author": OWNER, "body": c_body, "created_at": "2026-12-12T10:00:12Z"}]},
            OWNER,
            confirm_cid=12,
        )
        self.assertIsNone(win.unparseable_cid)
        self.assertIsNotNone(win.max_sec)

    def test_verifier_r1_regressions_github_skipped_plan_upgrade_pending_upgrade_rc4_and_create_timeout_dedup(self) -> None:
        # 1. GitHub required check with sole conclusion=skipped MUST fail when allow_no_ci=False
        from xxn_lite_loop.forge_github import RequiredCheckSpec, evaluate_github_ci

        skipped_runs = [{"id": 1, "name": "build", "status": "completed", "conclusion": "skipped", "head_sha": STAGE_LANDED, "app": {"id": 15368}}]
        ok_stage, _, _ = evaluate_github_ci(
            f"{REPO}#55", skipped_runs, [], required_checks=[RequiredCheckSpec("build", None)],
            allow_no_ci=False, head_sha=STAGE_LANDED, require_non_skipped=False,
        )
        self.assertTrue(ok_stage)
        ok_ml, reason_ml, _ = evaluate_github_ci(
            f"{REPO}#55", skipped_runs, [], required_checks=[RequiredCheckSpec("build", None)],
            allow_no_ci=False, head_sha=STAGE_LANDED, require_non_skipped=True,
        )
        self.assertFalse(ok_ml)
        self.assertEqual(reason_ml, "缺必需的 CI 结果")

        # 2. Plan v1 -> v2 upgrade: next emits ask:合并主分支:5#1:p2:r1 (not p1:r1) and confirm succeeds
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, sched_dir, ref, _, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=True, delegate_merge=True,
            )
            folded0 = fold_issue(hydrate_issue_prs(forge, forge.get_issue(ref), OWNER), OWNER)
            plan_v2 = {k: v for k, v in folded0.plan.items() if k not in {"v", "at", "kind", "by"}}
            plan_v2.update(key="plan:v2", version=2, refs=["plan:v1"])
            p2_file = root / "plan-v2.md"
            p2_file.write_text("---\n" + json.dumps(plan_v2, ensure_ascii=False) + "\n---\n升级计划 v2\n", encoding="utf-8")
            rc_p2, out_p2, err_p2 = _run_cli(partner_dir, store_path, config_path, ["record", "plan", "--issue", ref, "--file", str(p2_file)], env_home=td)
            self.assertEqual(rc_p2, 0, (out_p2, err_p2))

            rc_n1, out_n1, err_n1 = _run_cli(sched_dir, store_path, config_path, ["next", "--issue", ref], env_home=td)
            self.assertEqual(rc_n1, 0, (out_n1, err_n1))
            nxt1 = json.loads(out_n1)
            self.assertEqual(len(nxt1["actions"]), 1, nxt1)
            ask_act = nxt1["actions"][0]
            self.assertEqual(ask_act["local_ask_key"], "ask:合并主分支:5#1:p2:r1")
            rc_a, out_a, err_a = _run_cli(sched_dir, store_path, config_path, ["record", "ask", "--action", ask_act["key"], "--issue", ref, "--json"], env_home=td)
            self.assertEqual(rc_a, 0, (out_a, err_a))

            conf_f = root / "confirm-p2.md"
            conf_f.write_text(
                "---\n" + json.dumps({"decision": "同意", "delegate_merge": True, "targets": ask_act["targets"], "refs": ["ask:合并主分支:5#1:p2:r1"]}, ensure_ascii=False) + "\n---\n同意 v2 代合\n",
                encoding="utf-8",
            )
            rc_c, out_c, err_c = _run_cli(partner_dir, store_path, config_path, ["record", "confirm", "--issue", ref, "--file", str(conf_f)], env_home=td)
            self.assertEqual(rc_c, 0, (out_c, err_c))
            rc_n2, out_n2, _ = _run_cli(sched_dir, store_path, config_path, ["next", "--issue", ref], env_home=td)
            self.assertEqual(rc_n2, 0)
            self.assertEqual(json.loads(out_n2)["actions"], [])

        # 3. `executed_verified` pending upgrade OSError after remote merge -> rc=4 with structured JSON & recovery cmd
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, _, _ = _seed_stage5_ready_issue(
                root, repos_config={REPO: {"merge_method": "squash"}},
                mainline_pr_required_ci={"build": "pass"}, auto_delete_head_branch=True,
            )
            orig_save = MergePendingStore.save_mainline

            def _fail_verified(self_store: MergePendingStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
                if kwargs.get("phase") == "executed_verified":
                    raise OSError("disk full on executed_verified")
                return orig_save(self_store, *args, **kwargs)

            with mock.patch.object(MergePendingStore, "save_mainline", _fail_verified):
                rc_u, out_u, err_u = _run_cli(
                    partner_dir, store_path, config_path,
                    ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"],
                    env_home=td,
                )
            self.assertEqual(rc_u, 4, (out_u, err_u))
            u_payload = json.loads(out_u)
            self.assertEqual(u_payload["exit_code"], 4)
            self.assertIn("merge_mainline_pr", u_payload["completed_steps"])
            self.assertTrue(u_payload.get("pr"))
            self.assertEqual(len(u_payload.get("landed_sha") or ""), 40)
            self.assertIn("loop merge --mainline", u_payload.get("recovery") or "")

        # 4. `create_mainline_pr` response timeout (persist_before_raise=True) -> same-call dedup returns PR + recovery_cmd
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, repos_config={REPO: {"merge_method": "squash"}},
                mainline_pr_required_ci={"build": "pending"},
            )
            forge.inject_fault(
                "create_mainline_pr",
                match_key=f"{REPO}:{baseline}->main",
                error="network",
                message="response timeout after create",
                sent=True,
                persist_before_raise=True,
            )
            rc_t, out_t, err_t = _run_cli(
                partner_dir, store_path, config_path,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_t, 3, (out_t, err_t))
            t_payload = json.loads(out_t)
            self.assertEqual(t_payload["status"], "等待CI")
            self.assertEqual(t_payload["completed_steps"], ["create_mainline_pr"])
            self.assertTrue(t_payload.get("pr"))
            self.assertIn(t_payload["pr"], t_payload.get("recovery_cmd") or "")
            forge.reload()
            self.assertEqual(len(forge.data["repos"][REPO].get("extra_prs") or []), 1)


class _ColdPlatformForge:
    self_hydrated_prs = False

    def __init__(
        self,
        inner: FakeForge,
        *,
        on_refresh: Any | None = None,
        inspect_override: Any | None = None,
    ) -> None:
        self._inner = inner
        self._on_refresh = on_refresh
        self._inspect_override = inspect_override
        self.in_write_session = False
        self.refresh_calls = 0
        self.get_pr_calls = 0
        self.mainline_inspect_calls = 0

    def refresh(self) -> None:
        self.refresh_calls += 1
        self._inner.refresh()
        if self._on_refresh is not None:
            self._on_refresh(self)

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        iss = copy.deepcopy(self._inner.get_issue(issue_ref))
        iss["prs"] = {}
        iss["merged_prs"] = {}
        iss.pop("mainline_status", None)
        iss.pop("mainline_targets", None)
        iss.pop("mainline_evidence", None)
        return iss

    def get_pr(self, *args: Any, **kwargs: Any) -> Any:
        self.get_pr_calls += 1
        return self._inner.get_pr(*args, **kwargs)

    def inspect_mainline_landing(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.mainline_inspect_calls += 1
        if self._inspect_override is not None:
            return self._inspect_override(self._inner, *args, **kwargs)
        return self._inner.inspect_mainline_landing(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TestColdHydrationAndControlledReplay(unittest.TestCase):
    @staticmethod
    def _run_cold_cli(
        cold_forge: _ColdPlatformForge,
        cwd: Path,
        store_path: Path,
        config_path: Path,
        argv: list[str],
        *,
        env_home: str,
    ) -> tuple[int, str, str]:
        orig_write_session = JsonlWriteLogStore.write_session

        @contextlib.contextmanager
        def _tracked_write_session(store_self: JsonlWriteLogStore, *args: Any, **kwargs: Any) -> Any:
            with orig_write_session(store_self, *args, **kwargs) as session:
                cold_forge.in_write_session = True
                try:
                    yield session
                finally:
                    cold_forge.in_write_session = False

        from xxn_lite_loop.forge_factory import build_cli_runtime

        def _cold_runtime(*args: Any, **kwargs: Any) -> Any:
            kwargs["fake_forge_cls"] = lambda *a, **kw: cold_forge
            return build_cli_runtime(*args, **kwargs)

        with (
            mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", _cold_runtime),
            mock.patch.object(JsonlWriteLogStore, "write_session", _tracked_write_session),
        ):
            return _run_cli(cwd, store_path, config_path, argv, env_home=env_home)

    @staticmethod
    def _write_confirm_file(
        root: Path,
        name: str,
        *,
        decision: str = "同意",
        delegate_merge: bool | None = True,
        targets: dict[str, dict[str, str]] | None = None,
        problems: Any = ...,
        refs: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        fm: dict[str, Any] = {"decision": decision}
        if delegate_merge is not None:
            fm["delegate_merge"] = delegate_merge
        if targets is not None:
            fm["targets"] = targets
        if problems is not ...:
            fm["problems"] = problems
        if refs is not None:
            fm["refs"] = refs
        if extra:
            fm.update(extra)
        p = root / name
        lines = ["---"]
        for k, v in fm.items():
            lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        lines.extend(["---", "同意主干合并"])
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_te9_cold_hydration_commit_post_drift_replay_and_all_entry_conflict_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False,
            )
            cold = _ColdPlatformForge(forge)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            targets_t1 = {REPO: {"base_branch": "main", "head": STAGE_LANDED}}
            targets_t2 = {REPO: {"base_branch": "main", "head": STAGE_LANDED_2}}

            empty_choice_file = self._write_confirm_file(
                root, "confirm_empty_choice.md", decision="同意", delegate_merge=True, targets=targets_t1, extra={"choice": ""},
            )
            rc_ec, _, err_ec = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(empty_choice_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_ec, 1, err_ec)

            null_probs_new_file = self._write_confirm_file(
                root, "confirm_null_probs_new.md", decision="同意", delegate_merge=True, targets=targets_t1, problems=None,
            )
            rc_np_new, _, err_np_new = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(null_probs_new_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_np_new, 1, err_np_new)

            ok_file = self._write_confirm_file(
                root, "confirm_ok.md", decision="同意", delegate_merge=True, targets=targets_t1,
            )
            rc1, out1, err1 = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(ok_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc1, 0, (out1, err1))
            res1 = json.loads(out1)
            self.assertEqual(res1["status"], "新记")
            self.assertGreaterEqual(cold.mainline_inspect_calls, 2, "must hydrate pre-lock and in-lock")

            forge.reload()
            comments_after_commit = len(forge.get_issue(ref)["comments"])
            log_entries_after_commit = len(wl.load_all_entries())

            forge.data["repos"][REPO]["branch_heads"][baseline] = STAGE_LANDED_2
            forge.data["repos"][REPO]["baselines"][baseline]["tip"] = STAGE_LANDED_2
            forge.save()
            r2_ask = {
                "v": 1, "kind": "ask", "key": "ask:合并主分支:5#1:p1:r2", "by": "调度",
                "stage": "5", "attempt": 1, "refs": ["receipt:5#1"], "at": "2026-12-12T10:05:00Z",
                "topic": "合并主分支", "options": [], "targets": targets_t2,
            }
            c_r2 = forge.add_comment(ref, render_record_comment("PR3B-Mainline", r2_ask, "r2"), author=OWNER)
            wl.append(ref, {"id": c_r2["id"], "body": c_r2["body"], "author": OWNER}, r2_ask)
            comments_before_replays = len(forge.get_issue(ref)["comments"])
            log_before_replays = len(wl.load_all_entries())

            inspect_before_replay = cold.mainline_inspect_calls
            get_pr_before_replay = cold.get_pr_calls
            rc_rep, out_rep, err_rep = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(ok_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_rep, 0, (out_rep, err_rep))
            self.assertEqual(json.loads(out_rep)["status"], "已存在")
            self.assertEqual(cold.mainline_inspect_calls, inspect_before_replay)
            self.assertEqual(cold.get_pr_calls, get_pr_before_replay)

            action_key = f"auto-confirm:{ref}:confirm:ask:合并主分支:5#1"
            rc_act_rep, out_act_rep, err_act_rep = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--action", action_key, "--file", str(ok_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_act_rep, 0, (out_act_rep, err_act_rep))
            self.assertEqual(json.loads(out_act_rep)["status"], "已存在")
            self.assertEqual(cold.mainline_inspect_calls, inspect_before_replay)
            self.assertEqual(cold.get_pr_calls, get_pr_before_replay)

            unknown_field_file = self._write_confirm_file(
                root, "confirm_unknown.md", decision="同意", delegate_merge=True, targets=targets_t1, extra={"unknown": True},
            )
            rc_unk, _, err_unk = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--action", action_key, "--file", str(unknown_field_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_unk, 1, err_unk)

            rc_wrong_kind, _, err_wk = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "follow", "--action", action_key, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_wrong_kind, 1, err_wk)

            rc_no_refs, _, err_nr = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--key", "confirm:ask:合并主分支:5#1", "--file", str(ok_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_no_refs, 1, err_nr)

            diff_targets_file = self._write_confirm_file(
                root, "confirm_diff_targets.md", decision="同意", delegate_merge=True, targets=targets_t2,
            )
            rc_dt, _, err_dt = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(diff_targets_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_dt, 1, err_dt)

            with_probs_file = self._write_confirm_file(
                root, "confirm_with_probs.md", decision="同意", delegate_merge=True, targets=targets_t1, problems=[],
            )
            rc_pr, _, err_pr = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(with_probs_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_pr, 1, err_pr)

            dm_false_file = self._write_confirm_file(
                root, "confirm_dm_false.md", decision="同意", delegate_merge=False, targets=None,
            )
            rc_f1, _, err_f1 = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(dm_false_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_f1, 1, err_f1)

            rc_f2, _, err_f2 = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--action", action_key, "--file", str(dm_false_file), "--json"],
                env_home=td,
            )
            self.assertEqual(rc_f2, 1, err_f2)

            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), comments_before_replays)
            self.assertEqual(len(wl.load_all_entries()), log_before_replays)
            self.assertGreater(comments_before_replays, comments_after_commit)
            self.assertGreater(log_before_replays, log_entries_after_commit)

        with tempfile.TemporaryDirectory() as td2, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td2}, clear=False):
            root2 = Path(td2)
            forge2, store_path2, config_path2, partner_dir2, _, ref2, _, _ = _seed_stage5_ready_issue(
                root2, with_ask=True, with_confirm=True, delegate_merge=False,
            )
            cold2 = _ColdPlatformForge(forge2)
            targets_t1 = {REPO: {"base_branch": "main", "head": STAGE_LANDED}}
            dm_true_file = self._write_confirm_file(
                root2, "confirm_dm_true.md", decision="同意", delegate_merge=True, targets=targets_t1,
            )
            comments_before = len(forge2.get_issue(ref2)["comments"])

            rc_rev1, _, err_rev1 = self._run_cold_cli(
                cold2, partner_dir2, store_path2, config_path2,
                ["record", "confirm", "--issue", ref2, "--refs", "ask:合并主分支:5#1", "--file", str(dm_true_file), "--json"],
                env_home=td2,
            )
            self.assertEqual(rc_rev1, 1, err_rev1)

            rc_rev2, _, err_rev2 = self._run_cold_cli(
                cold2, partner_dir2, store_path2, config_path2,
                ["record", "confirm", "--action", f"auto-confirm:{ref2}:confirm:ask:合并主分支:5#1", "--file", str(dm_true_file), "--json"],
                env_home=td2,
            )
            self.assertEqual(rc_rev2, 1, err_rev2)

            forge2.reload()
            self.assertEqual(len(forge2.get_issue(ref2)["comments"]), comments_before)

        with tempfile.TemporaryDirectory() as td3, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td3}, clear=False):
            root3 = Path(td3)
            forge3, store_path3, config_path3, partner_dir3, _, ref3, _, _ = _seed_stage5_ready_issue(
                root3, with_ask=True, with_confirm=False,
            )
            wl3 = JsonlWriteLogStore(path=root3 / "write-log.jsonl")
            targets_t1 = {REPO: {"base_branch": "main", "head": STAGE_LANDED}}
            concurrent_written = {"done": False}

            def _land_delegated_confirm_in_lock(cf: _ColdPlatformForge) -> None:
                if cf.in_write_session and not concurrent_written["done"]:
                    concurrent_written["done"] = True
                    rec_c = {
                        "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户",
                        "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"],
                        "decision": "同意", "delegate_merge": True, "targets": targets_t1,
                        "at": "2026-12-12T10:01:00Z",
                    }
                    c_c = cf._inner.add_comment(ref3, render_record_comment("PR3B-Mainline", rec_c, "ok"), author=OWNER)
                    wl3.append(ref3, {"id": c_c["id"], "body": c_c["body"], "author": OWNER}, rec_c)

            cold3 = _ColdPlatformForge(forge3, on_refresh=_land_delegated_confirm_in_lock)
            null_probs_plain = self._write_confirm_file(
                root3, "confirm_null_probs_race.md", decision="同意", delegate_merge=None, targets=None, problems=None,
            )
            rc_race, _, err_race = self._run_cold_cli(
                cold3, partner_dir3, store_path3, config_path3,
                ["record", "confirm", "--issue", ref3, "--refs", "ask:合并主分支:5#1", "--file", str(null_probs_plain), "--json"],
                env_home=td3,
            )
            self.assertEqual(rc_race, 1, err_race)
            self.assertTrue(concurrent_written["done"])

    def test_te10_cold_hydration_fail_closed_on_drift_toctou_deleted_missing_and_verified_drift(self) -> None:
        targets_t1 = {REPO: {"base_branch": "main", "head": STAGE_LANDED}}

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False,
            )
            forge.data["repos"][REPO]["branch_heads"][baseline] = STAGE_LANDED_2
            forge.data["repos"][REPO]["baselines"][baseline]["tip"] = STAGE_LANDED_2
            forge.save()
            cold = _ColdPlatformForge(forge)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            c_before, l_before = len(forge.get_issue(ref)["comments"]), len(wl.load_all_entries())
            f_md = self._write_confirm_file(root, "c1.md", delegate_merge=True, targets=targets_t1)
            rc, _, err = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(f_md), "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, err)
            self.assertIn("漂移", err)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), c_before)
            self.assertEqual(len(wl.load_all_entries()), l_before)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False,
            )
            drifted_in_lock = {"done": False}

            def _drift_on_inlock_refresh(cf: _ColdPlatformForge) -> None:
                if cf.in_write_session and not drifted_in_lock["done"]:
                    drifted_in_lock["done"] = True
                    cf._inner.data["repos"][REPO]["branch_heads"][baseline] = STAGE_LANDED_2
                    cf._inner.data["repos"][REPO]["baselines"][baseline]["tip"] = STAGE_LANDED_2
                    cf._inner.save()

            cold = _ColdPlatformForge(forge, on_refresh=_drift_on_inlock_refresh)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            c_before, l_before = len(forge.get_issue(ref)["comments"]), len(wl.load_all_entries())
            f_md = self._write_confirm_file(root, "c2.md", delegate_merge=True, targets=targets_t1)
            rc, _, err = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(f_md), "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, err)
            self.assertIn("漂移", err)
            self.assertTrue(drifted_in_lock["done"])
            self.assertGreaterEqual(cold.mainline_inspect_calls, 2)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), c_before)
            self.assertEqual(len(wl.load_all_entries()), l_before)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False,
            )
            forge.data["repos"][REPO]["branch_heads"].pop(baseline, None)
            forge.data["repos"][REPO]["baselines"].pop(baseline, None)
            forge.save()
            cold = _ColdPlatformForge(forge)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            c_before, l_before = len(forge.get_issue(ref)["comments"]), len(wl.load_all_entries())
            f_md = self._write_confirm_file(root, "c3.md", delegate_merge=True, targets=targets_t1)
            rc, _, err = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(f_md), "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, err)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), c_before)
            self.assertEqual(len(wl.load_all_entries()), l_before)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            unprobed_repo = "org/worker"
            targets_multi = {
                REPO: {"base_branch": "main", "head": STAGE_LANDED},
                unprobed_repo: {"base_branch": "main", "head": STAGE_LANDED_2},
            }
            forge, store_path, config_path, partner_dir, _, ref, _, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False, ask_targets=targets_multi,
            )
            cold = _ColdPlatformForge(forge)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            c_before, l_before = len(forge.get_issue(ref)["comments"]), len(wl.load_all_entries())
            f_md = self._write_confirm_file(root, "c4.md", delegate_merge=True, targets=targets_multi)
            rc, _, err = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(f_md), "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, err)
            self.assertIn(unprobed_repo, err)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), c_before)
            self.assertEqual(len(wl.load_all_entries()), l_before)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                root, with_ask=True, with_confirm=False,
            )
            r_obj = forge.data["repos"][REPO]
            r_obj["branch_heads"]["main"] = MAINLINE_LANDED
            r_obj["branch_heads"][baseline] = STAGE_LANDED_2
            r_obj["baselines"][baseline]["tip"] = STAGE_LANDED_2
            r_obj["ancestry"][MAINLINE_LANDED] = [STAGE_LANDED, ANCHOR]
            r_obj["ancestry"][STAGE_LANDED_2] = [STAGE_LANDED, ANCHOR]
            forge.save()

            def _verified_with_drifted_tip(inner: FakeForge, repo: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
                ev = inner.inspect_mainline_landing(repo, *args, **kwargs)
                ev["verified"] = True
                ev["baseline_tip"] = STAGE_LANDED_2
                ev["default_branch"] = "main"
                ev["baseline_deleted"] = False
                return ev

            cold = _ColdPlatformForge(forge, inspect_override=_verified_with_drifted_tip)
            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            c_before, l_before = len(forge.get_issue(ref)["comments"]), len(wl.load_all_entries())
            f_md = self._write_confirm_file(root, "c5.md", delegate_merge=True, targets=targets_t1)
            rc, _, err = self._run_cold_cli(
                cold, partner_dir, store_path, config_path,
                ["record", "confirm", "--issue", ref, "--refs", "ask:合并主分支:5#1", "--file", str(f_md), "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, err)
            self.assertIn("漂移", err)
            forge.reload()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), c_before)
            self.assertEqual(len(wl.load_all_entries()), l_before)


class TestMainlinePrArgNormalization(unittest.TestCase):
    """TE-1 & TE-2: Stage A `--pr` normalization across GitHub, GitLab, FakeForge, and multi-platform configs."""

    def _seed_gitlab_subgroup_issue(
        self,
        root: Path,
        *,
        gl_repo: str = "group/sub/proj",
        config_data: dict[str, Any],
        mr_id: str = "group/sub/proj!7",
    ) -> tuple[FakeForge, Path, Path, Path, str, str]:
        partner_dir = root / "roles" / "搭档"
        partner_dir.mkdir(parents=True, exist_ok=True)
        store_path = root / "forge.json"
        config_path = root / "config.json"
        config_path.write_text(json.dumps(config_data, ensure_ascii=False), encoding="utf-8")

        forge = FakeForge(store_path, default_author=OWNER)
        iss = forge.create_issue(gl_repo, "GitLab-Subgroup-Mainline", "body", OWNER, labels=["loop"])
        ref = iss["ref"]
        baseline = "loop/group+sub+proj-1-main"
        r_obj = forge._ensure_repo(gl_repo)
        r_obj["default_branch"] = "main"
        r_obj["mainline_enforced"] = True
        r_obj["branch_heads"] = {"main": ANCHOR, baseline: STAGE_LANDED}
        r_obj["ancestry"] = {STAGE_LANDED: [ANCHOR]}
        r_obj["baselines"] = {
            baseline: {
                "tip": STAGE_LANDED,
                "commits": [{"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline}],
                "require_anchor": True,
            }
        }
        r_obj["extra_prs"] = [
            {
                "repo": gl_repo,
                "pr": mr_id,
                "head": STAGE_LANDED,
                "head_branch": baseline,
                "base_branch": "main",
                "same_repo": True,
                "state": "open",
                "merged": False,
                "required_ci": {"ci": "pass"},
            }
        ]
        forge.data["repos"][gl_repo]["issues"]["1"]["baseline_anchors"] = {gl_repo: ANCHOR}
        forge.save()

        wl = JsonlWriteLogStore(path=root / "write-log.jsonl")

        def _add(rec: dict[str, Any], at: str) -> int:
            full = {"v": 1, "at": at, **rec}
            body = render_record_comment("GitLab-Subgroup-Mainline", full, rec["kind"])
            c = forge.add_comment(ref, body, author=OWNER, created_at=at)
            wl.append(ref, {"id": c["id"], "body": body, "author": OWNER}, full)
            return int(c["id"])

        stage_mr = f"{gl_repo}!1"
        _add(
            {
                "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                "owner": OWNER, "source": "用户", "repos": [gl_repo],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            },
            "2026-12-12T10:00:00Z",
        )
        _add(
            {
                "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "version": 1, "tier": "定型",
                "stages": [
                    {"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"], "repo": gl_repo},
                    {"id": "5", "name": "上线准备", "task": "t", "done_when": ["C1"]},
                ],
                "gates": {"进入阶段交付": "自动", "进入上线准备": "自动"},
                "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
                "review_limit": 2, "retro": False,
            },
            "2026-12-12T10:00:01Z",
        )
        _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-12-12T10:00:02Z")
        _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "3.1", "session": "阶段", "repo": gl_repo, "done_when": ["C1"]}, "2026-12-12T10:00:03Z")
        forge.set_pr(ref, "3.1#1", pr_id=stage_mr, repo=gl_repo, head=SRC_SHA, base_branch=baseline, state="open", required_ci={"ci": "pass"}, squash=True, squash_commit_sha=STAGE_LANDED, landed_sha=STAGE_LANDED, baseline_tip_sha=STAGE_LANDED)
        _add({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}], "delivery_pr": {"pr": stage_mr, "head": SRC_SHA}}, "2026-12-12T10:00:04Z")
        _add({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "done"}, "2026-12-12T10:00:05Z")
        _add({"kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(stage_mr)}:{SRC_SHA[:8]}", "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "decision": "同意", "pr": stage_mr, "head": SRC_SHA}, "2026-12-12T10:00:06Z")
        forge.mark_pr_merged(ref, "3.1#1", pr_id=stage_mr, repo=gl_repo, head=SRC_SHA, base_branch=baseline, landed_sha=STAGE_LANDED, baseline_tip_sha=STAGE_LANDED, merged_at="2026-12-12T10:00:07Z")
        _add({"kind": "brief", "key": "brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": [], "title": "5", "session": "阶段", "done_when": ["C1"]}, "2026-12-12T10:00:08Z")
        _add({"kind": "receipt", "key": "receipt:5#1", "by": "阶段", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]}, "2026-12-12T10:00:09Z")
        _add({"kind": "stopped", "key": "stopped:brief:5#1", "by": "调度", "stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "done"}, "2026-12-12T10:00:10Z")
        targets = {gl_repo: {"base_branch": "main", "head": STAGE_LANDED}}
        _add(
            {
                "kind": "ask", "key": "ask:合并主分支:5#1", "by": "调度", "stage": "5", "attempt": 1,
                "refs": ["receipt:5#1"], "topic": "合并主分支", "options": [], "targets": targets,
            },
            "2026-12-12T10:00:11Z",
        )
        _add(
            {
                "kind": "confirm", "key": "confirm:ask:合并主分支:5#1", "by": "用户",
                "stage": "5", "attempt": 1, "refs": ["ask:合并主分支:5#1"], "decision": "同意",
                "delegate_merge": True, "targets": targets,
            },
            "2026-12-12T10:00:12Z",
        )
        return forge, store_path, config_path, partner_dir, ref, baseline

    def test_te1_github_and_fakeforge_pr_formats_across_reuse_pending_and_already_landed(self) -> None:
        pr_id = f"{REPO}#1"
        raw_variants = (
            "1",
            "#1",
            pr_id,
            "ORG/APP#1",
            f"https://github.com/{REPO}/pull/1",
            f"https://github.com/{REPO}/pull/1/",
            f"https://github.com:443/ORG/APP/pull/1/",
            f"https://fake.git/{REPO}/pull/1",
        )

        # 1) Open PR exact reuse (both FakeForge default & explicit github config)
        for raw_pr in raw_variants:
            with self.subTest(path="open_reuse", raw_pr=raw_pr), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, store_path, config_path, partner_dir, _, ref, baseline, _ = _seed_stage5_ready_issue(
                    root, mainline_pr_required_ci={"build": "pass"},
                )
                forge.data["repos"][REPO]["extra_prs"] = [
                    {
                        "repo": REPO, "pr": pr_id, "head": STAGE_LANDED, "head_branch": baseline,
                        "base_branch": "main", "same_repo": True, "state": "open", "merged": False,
                        "required_ci": {"build": "pass"},
                    }
                ]
                forge.save()
                rc, out, err = _run_cli(
                    partner_dir, store_path, config_path,
                    ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", raw_pr, "--json"],
                    env_home=td,
                )
                self.assertEqual(rc, 0, (raw_pr, out, err))
                payload = json.loads(out)
                self.assertIs(payload["merged"], True)
                self.assertEqual(payload["pr"], pr_id)
                self.assertNotIn("create_mainline_pr", payload["completed_steps"])

        # 2) Pending `executed_verified`, `prepared`, and `already_landed` paths
        merged_at = "2026-12-12T10:05:00Z"
        for mode, pr_arg in (
            ("executed_verified", "1"),
            ("executed_verified", f"https://github.com/{REPO}/pull/1/"),
            ("prepared", "#1"),
            ("prepared", f"https://github.com/{REPO}/pull/1"),
            ("already_landed", "1"),
            ("already_landed", f"https://github.com/{REPO}/pull/1/"),
        ):
            with self.subTest(path=mode, raw_pr=pr_arg), tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"XXN_LOOP_HOME": td}, clear=False
            ):
                root = Path(td)
                forge, store_path, config_path, partner_dir, sched_dir, ref, baseline, confirm_cid = _seed_stage5_ready_issue(root)
                r_obj = forge.data["repos"][REPO]
                r_obj["branch_heads"].pop(baseline, None)
                r_obj["branch_heads"]["main"] = MAINLINE_LANDED
                r_obj["default_branch_head"] = MAINLINE_LANDED
                r_obj["default_branch_commits"] = [ANCHOR, MAINLINE_LANDED]
                r_obj["ancestry"][MAINLINE_LANDED] = [ANCHOR, STAGE_LANDED]
                r_obj["baselines"][baseline]["deleted"] = True
                r_obj["baselines"][baseline]["deleted_tip"] = STAGE_LANDED
                r_obj["extra_prs"] = [
                    {
                        "repo": REPO, "pr": pr_id, "head": STAGE_LANDED, "head_branch": baseline,
                        "base_branch": "main", "same_repo": True, "state": "merged", "merged": True,
                        "squash": True, "landed_sha": MAINLINE_LANDED, "merge_commit_sha": MAINLINE_LANDED,
                        "squash_commit_sha": MAINLINE_LANDED, "merged_at": merged_at,
                        "required_ci": {"build": "pass"},
                    }
                ]
                forge.save()

                p_store = MergePendingStore(fallback_dir=root)
                w_store = MergeWitnessStore(fallback_dir=root)
                if mode == "executed_verified":
                    p_store.save_mainline(
                        ref, repo=REPO, pr_id=pr_id, expected_head=STAGE_LANDED, expected_base_branch="main",
                        phase="executed_verified", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                        merge_method="squash", landed_sha=MAINLINE_LANDED, merged_at=merged_at,
                    )
                    rc, out, err = _run_cli(
                        sched_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_arg, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 0, (out, err))
                    res = json.loads(out)
                    self.assertIs(res["recovered"], True)
                    self.assertEqual(res["pr"], pr_id)
                    self.assertIsNotNone(w_store.load(ref, f"mainline:{REPO}"))
                elif mode == "prepared":
                    p_store.save_mainline(
                        ref, repo=REPO, pr_id=pr_id, expected_head=STAGE_LANDED, expected_base_branch="main",
                        phase="prepared", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                        merge_method="squash",
                    )
                    rc, out, err = _run_cli(
                        partner_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_arg, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 0, (out, err))
                    res = json.loads(out)
                    self.assertIs(res["already_landed"], True)
                    self.assertEqual(res["attribution"], "unknown")
                    self.assertEqual(res["pr"], pr_id)
                else:
                    rc, out, err = _run_cli(
                        partner_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_arg, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 0, (out, err))
                    res = json.loads(out)
                    self.assertIs(res["already_landed"], True)
                    self.assertEqual(res["attribution"], "platform_only")
                    self.assertEqual(res["pr"], pr_id)

    def test_te2_gitlab_subgroup_custom_host_multi_platform_and_stage_a_rejections(self) -> None:
        gl_repo = "group/sub/proj"
        mr_id = f"{gl_repo}!7"

        # 1) GitLab multi-level subgroup with custom host:port
        custom_cfg = {
            "owner": OWNER,
            "forge": "gitlab",
            "host": "gitlab.example.com:8443",
            "repos": [gl_repo],
            "repos_config": {gl_repo: {"allow_mainline_merge": True}},
        }
        for raw_pr in (
            "7",
            "!7",
            mr_id,
            "GROUP/SUB/PROJ!7",
            f"https://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7",
            f"https://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7/",
            f"https://gitlab.example.com:8443/{gl_repo}/merge_requests/7",
        ):
            with self.subTest(gitlab_valid=raw_pr), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                _, store_path, config_path, partner_dir, ref, _ = self._seed_gitlab_subgroup_issue(
                    root, gl_repo=gl_repo, config_data=custom_cfg, mr_id=mr_id,
                )
                rc, out, err = _run_cli(
                    partner_dir, store_path, config_path,
                    ["merge", "--mainline", "--issue", ref, "--repo", gl_repo, "--pr", raw_pr, "--json"],
                    env_home=td,
                )
                self.assertEqual(rc, 0, (raw_pr, out, err))
                res = json.loads(out)
                self.assertIs(res["merged"], True)
                self.assertEqual(res["pr"], mr_id)

        # 2) Multi-platform mixed config: top-level github + custom host, sub-repo forge=gitlab without sub-repo host -> gitlab.com
        mixed_cfg = {
            "owner": OWNER,
            "forge": "github",
            "host": "ghe.corp.local",
            "repos": [REPO, gl_repo],
            "repos_config": {
                REPO: {"allow_mainline_merge": True},
                gl_repo: {"forge": "gitlab", "owner": OWNER, "allow_mainline_merge": True},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forge_m, store_path, config_path, partner_dir, ref, _ = self._seed_gitlab_subgroup_issue(
                root, gl_repo=gl_repo, config_data=mixed_cfg, mr_id=mr_id,
            )
            self.assertEqual(_resolve_target_host(forge_m, mixed_cfg, gl_repo, "gitlab"), "gitlab.com")
            # Cross-host URL pointing to top-level github host MUST fail Stage A rc=1
            rc_bad, _, err_bad = _run_cli(
                partner_dir, store_path, config_path,
                [
                    "merge", "--mainline", "--issue", ref, "--repo", gl_repo,
                    "--pr", f"https://ghe.corp.local/{gl_repo}/-/merge_requests/7", "--json",
                ],
                env_home=td,
            )
            self.assertEqual(rc_bad, 1, err_bad)
            self.assertIn("主机", err_bad)
            # Valid default gitlab.com URL MUST succeed
            rc_ok, out_ok, err_ok = _run_cli(
                partner_dir, store_path, config_path,
                [
                    "merge", "--mainline", "--issue", ref, "--repo", gl_repo,
                    "--pr", f"https://gitlab.com/{gl_repo}/-/merge_requests/7", "--json",
                ],
                env_home=td,
            )
            self.assertEqual(rc_ok, 0, (out_ok, err_ok))
            self.assertEqual(json.loads(out_ok)["pr"], mr_id)

        # 3) Stage A rejections on GitLab target MUST fail rc=1 and NEVER clear existing pending_store
        gitlab_bad_inputs = (
            "",
            "   ",
            "0",
            "-1",
            "#7",
            f"{gl_repo}#7",
            "other/repo!7",
            f"https://gitlab.example.com:8443/{gl_repo}/pull/7",
            f"https://gitlab.example.com/{gl_repo}/-/merge_requests/7",
            f"https://evil.example/{gl_repo}/-/merge_requests/7",
            f"https://u:super_secret_pw@gitlab.example.com:8443/{gl_repo}/-/merge_requests/7",
            f"ftp://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7",
            f"https://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7/diffs",
            f"https://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7?tab=1",
            f"https://gitlab.example.com:8443/{gl_repo}/-/merge_requests/7#note_1",
            f"https://gitlab.example.com:8443/other/sub/proj/-/merge_requests/7",
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge_gl, store_path, config_path, partner_dir, ref, _ = self._seed_gitlab_subgroup_issue(
                root, gl_repo=gl_repo, config_data=custom_cfg, mr_id=mr_id,
            )
            p_store = MergePendingStore(fallback_dir=root)
            p_store.save_mainline(
                ref, repo=gl_repo, pr_id=mr_id, expected_head=STAGE_LANDED, expected_base_branch="main",
                phase="executed_verified", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=10,
                merge_method="squash", landed_sha=MAINLINE_LANDED, merged_at="2026-12-12T10:05:00Z",
            )
            comments_before = len(forge_gl.get_issue(ref)["comments"])
            for bad_pr in gitlab_bad_inputs:
                with self.subTest(gitlab_bad=bad_pr):
                    rc, _, err = _run_cli(
                        partner_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", gl_repo, "--pr", bad_pr, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 1, f"expected rc=1 for {bad_pr!r}")
                    self.assertTrue(err.strip(), f"expected stderr reason for {bad_pr!r}")
                    self.assertNotIn("super_secret_pw", err)
                    # Existing pending record MUST NOT be cleared!
                    pending_after = p_store.load(ref, f"mainline:{gl_repo}")
                    self.assertIsNotNone(pending_after, f"pending_store cleared on invalid --pr={bad_pr!r}")
                    assert pending_after is not None
                    self.assertEqual(pending_after["pr_id"], mr_id)
            forge_gl.reload()
            self.assertEqual(len(forge_gl.get_issue(ref)["comments"]), comments_before)

        # 4) Stage A rejections on GitHub target (including default-port & scheme mismatch, credentials, suffixes)
        github_bad_inputs = (
            "",
            "   ",
            "0",
            "-1",
            "01",
            "!7",
            f"{REPO}!7",
            "other/repo#7",
            f"https://github.com/{REPO}/-/merge_requests/7",
            f"https://github.com/{REPO}/merge_requests/7",
            f"https://evil.example/{REPO}/pull/7",
            f"https://github.com:80/{REPO}/pull/7",
            f"https://github.com:/{REPO}/pull/7",
            f"https://u:p_secret@github.com/{REPO}/pull/7",
            f"ssh://git@github.com/{REPO}/pull/7",
            f"https://github.com/{REPO}/pull/7/files",
            f"https://github.com/{REPO}/pull/7?tab=1",
            f"https://github.com/{REPO}/pull/7?",
            f"https://github.com/{REPO}/pull/7#discussion_r1",
            f"https://github.com/other/repo/pull/7",
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            forge_gh, store_path, config_path, partner_dir, _, ref, _, confirm_cid = _seed_stage5_ready_issue(
                root, repos_config={REPO: {"forge": "github", "host": "github.com"}},
            )
            p_store = MergePendingStore(fallback_dir=root)
            p_store.save_mainline(
                ref, repo=REPO, pr_id=f"{REPO}#7", expected_head=STAGE_LANDED, expected_base_branch="main",
                phase="prepared", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                merge_method="squash",
            )
            for bad_pr in github_bad_inputs:
                with self.subTest(github_bad=bad_pr):
                    rc, _, err = _run_cli(
                        partner_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", bad_pr, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 1, f"expected rc=1 for {bad_pr!r}")
                    self.assertTrue(err.strip())
                    self.assertNotIn("p_secret", err)
                    self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))

        # 5) Direct boundary checks: http:80 default port stripping, offline FakeForge host whitelist, and real adapter host priority
        self.assertEqual(
            normalize_mainline_pr_arg(
                f"http://gitlab.local:80/{gl_repo}/-/merge_requests/9",
                target_repo=gl_repo,
                target_platform="gitlab",
                target_host="http://gitlab.local",
            ),
            f"{gl_repo}!9",
        )
        self.assertEqual(
            normalize_mainline_pr_arg(
                f"https://gitlab.com/{gl_repo}/-/merge_requests/9",
                target_repo=gl_repo,
                target_platform=None,
                target_host=None,
            ),
            f"{gl_repo}!9",
        )
        with self.assertRaises(ValidationError):
            normalize_mainline_pr_arg(
                f"https://evil.example/{REPO}/pull/9",
                target_repo=REPO,
                target_platform=None,
                target_host=None,
            )
        gl_adapter = GitLabForge(owner=OWNER, host="gitlab.corp.test:8443", pinned_token="tok")
        self.assertEqual(_resolve_target_host(gl_adapter, {}, gl_repo, "gitlab"), "gitlab.corp.test:8443")

    def test_r1_deep_review_b1_b2_b3_regressions(self) -> None:
        from types import SimpleNamespace

        gl_repo = "group/sub/proj"

        # B1: Zero untrusted `--pr` raw/slice echo across all Stage A rejection branches
        # Build synthetic token samples at runtime so Git blobs contain zero platform token literals.
        gh_tok = ("gh" + "p_") + "SuperSecret1234"
        gl_tok = ("gl" + "pat-") + "SuperSecret1234"
        gh_bare_tok = ("gh" + "p_") + "BarePatSecret9876"
        gl_bare_tok = ("gl" + "pat-") + "BareGitLabSecret9876"
        gh_fine_tok = ("github_" + "pat_") + "FineGrainedSecret9876"
        custom_opaque = "OpaqueUnrecognizedSecret42"

        secret_cases = (
            (f"https://github.com/{REPO}/pull/7?access_token={gh_tok}", gh_tok, "github", "github.com", "https", REPO),
            (f"https://github.com/{REPO}/pull/7?private_token={gl_tok}", gl_tok, "github", "github.com", "https", REPO),
            (f"https://github.com/{REPO}/pull/7?token=my_query_secret", "my_query_secret", "github", "github.com", "https", REPO),
            (f"https:u:super_secret_pw@github.com/{REPO}/pull/7", "super_secret_pw", "github", "github.com", "https", REPO),
            (f"https:\\\\u:super_secret_pw@github.com\\{REPO}\\pull\\7", "super_secret_pw", "github", "github.com", "https", REPO),
            (f"ci_bot:super_secret_pw@github.com/{REPO}/pull/7", "super_secret_pw", "github", "github.com", "https", REPO),
            (gh_bare_tok, gh_bare_tok, "github", "github.com", "https", REPO),
            (gl_bare_tok, gl_bare_tok, "github", "github.com", "https", REPO),
            (f"pre_{gh_tok.upper()}_tail", "SUPERSECRET1234", "github", "github.com", "https", REPO),
            (f"x{gl_tok.upper()}y", "SUPERSECRET1234", "github", "github.com", "https", REPO),
            (f"{custom_opaque}:foo/bar", custom_opaque.lower(), "github", "github.com", "https", REPO),
            (f"https://{custom_opaque}.evil.example/{REPO}/pull/7", custom_opaque.lower(), "github", "github.com", "https", REPO),
            (f"https://{custom_opaque}.evil.example/{REPO}/pull/7", custom_opaque.lower(), None, None, None, REPO),
            (f"https://github.com/evil/{custom_opaque}/pull/7", custom_opaque, "github", "github.com", "https", REPO),
            (f"https://gitlab.example.com:8443/evil/{custom_opaque}/-/merge_requests/7", custom_opaque, "gitlab", "gitlab.example.com:8443", "https", gl_repo),
            (f"evil/{custom_opaque}#7", custom_opaque, "github", "github.com", "https", REPO),
            (f"evil/{custom_opaque}!7", custom_opaque, "gitlab", "gitlab.example.com:8443", "https", gl_repo),
            (f"https://github.com/{REPO}/pull/7/{custom_opaque}", custom_opaque, "github", "github.com", "https", REPO),
            (f"https://{gh_tok}\uff03github.com/{REPO}/pull/1", "SuperSecret1234", "github", "github.com", "https", REPO),
            (f"https://ci_bot:{custom_opaque}\uff20github.com/{REPO}/pull/1", custom_opaque, "github", "github.com", "https", REPO),
            (f"https://[{custom_opaque}/{REPO}/pull/1", custom_opaque, "github", "github.com", "https", REPO),
        )
        for bad_pr, leaked_token, plat, host, scheme, tgt_repo in secret_cases:
            with self.subTest(b1_secret=bad_pr):
                with self.assertRaises(ValidationError) as cm:
                    normalize_mainline_pr_arg(
                        bad_pr,
                        target_repo=tgt_repo,
                        target_platform=plat,
                        target_host=host,
                        target_scheme=scheme,
                    )
                msg = str(cm.exception)
                self.assertIsNone(cm.exception.__cause__)
                self.assertNotIn(leaked_token, msg)
                self.assertNotIn(leaked_token.lower(), msg.lower())

        # B1.2: `_safe_pr_display` redacts platform tokens case-insensitively, without `\b`, and routed GitLab tokens
        gl_routed_tok = ("gl" + "pat-") + "RoutedSecret5678.01.crc99"
        for sample, needle in (
            (gh_tok.upper(), "SUPERSECRET1234"),
            (f"pre_{gh_tok}_post", "SuperSecret1234"),
            (f"pre_{gh_tok.upper()}_post", "SUPERSECRET1234"),
            (f"abc{gl_tok}xyz", "SuperSecret1234"),
            (f"abc{gl_tok.upper()}xyz", "SUPERSECRET1234"),
            (f"x{gh_fine_tok.upper()}y", "FINEGRAINEDSECRET9876"),
            (gl_routed_tok, "RoutedSecret5678"),
            (gl_routed_tok, "crc99"),
        ):
            with self.subTest(safe_display=sample):
                masked = _safe_pr_display(sample)
                self.assertIn("[REDACTED]", masked)
                self.assertNotIn(needle, masked)
                self.assertNotIn(needle.lower(), masked.lower())
        for bad_cfg_host, secret_frag in (
            (f"github.com/pre_{gh_tok.upper()}_tail", "supersecret1234"),
            (f"https://{gh_tok}\uff03github.com", "supersecret1234"),
            (f"https://[{custom_opaque}", custom_opaque.lower()),
        ):
            with self.subTest(bad_cfg_host=bad_cfg_host):
                with self.assertRaises(ValidationError) as cfg_cm:
                    _resolve_target_origin(object(), {"forge": "github", "host": bad_cfg_host}, REPO, "github")
                self.assertNotIn(secret_frag, str(cfg_cm.exception).lower())

        # B1.3: Bare internal hostname `git:<port>` succeeds while malformed `git:repo` stays rejected
        self.assertEqual(
            _resolve_target_origin(object(), {"forge": "gitlab", "host": "git:8080"}, gl_repo, "gitlab"),
            ("https", "git:8080"),
        )
        with self.assertRaises(ValidationError):
            _resolve_target_origin(object(), {"forge": "gitlab", "host": "git:repo"}, gl_repo, "gitlab")

        # B1.4: Public CLI NFKC `--pr` injection fails Stage A rc=1 with zero secret echo & untouched pending_store
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            _, store_path, config_path, partner_dir, _, ref, _, confirm_cid = _seed_stage5_ready_issue(
                root, repos_config={REPO: {"forge": "github", "host": "github.com"}},
            )
            p_store = MergePendingStore(fallback_dir=root)
            p_store.save_mainline(
                ref, repo=REPO, pr_id=f"{REPO}#1", expected_head=STAGE_LANDED, expected_base_branch="main",
                phase="prepared", confirm_key="confirm:ask:合并主分支:5#1", confirm_cid=confirm_cid,
                merge_method="squash",
            )
            for nfkc_pr, secret_frag in (
                (f"https://{gh_tok}\uff03github.com/{REPO}/pull/1", "supersecret1234"),
                (f"https://ci_bot:{custom_opaque}\uff20github.com/{REPO}/pull/1", custom_opaque.lower()),
                (f"https://[{custom_opaque}/{REPO}/pull/1", custom_opaque.lower()),
            ):
                with self.subTest(cli_nfkc_pr=nfkc_pr):
                    rc, _, err = _run_cli(
                        partner_dir, store_path, config_path,
                        ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", nfkc_pr, "--json"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 1, err)
                    self.assertNotIn(secret_frag, err.lower())
                    self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))

        # B2: Full (scheme, host_port) origin matching prevents scheme downgrade & preserves http:443
        for bad_scheme_url in (
            f"http://github.com/{REPO}/pull/1",
            f"http://github.com:80/{REPO}/pull/1",
        ):
            with self.subTest(b2_downgrade=bad_scheme_url):
                with self.assertRaises(ValidationError):
                    normalize_mainline_pr_arg(
                        bad_scheme_url,
                        target_repo=REPO,
                        target_platform="github",
                        target_host="github.com",
                        target_scheme="https",
                    )
        with self.assertRaises(ValidationError):
            normalize_mainline_pr_arg(
                f"https://gitlab.local:443/{gl_repo}/-/merge_requests/9",
                target_repo=gl_repo,
                target_platform="gitlab",
                target_host="http://gitlab.local",
            )
        # Valid http + non-default port 443 MUST survive origin resolution and match http://gitlab.local:443
        http_443_cfg = {
            "owner": OWNER,
            "forge": "gitlab",
            "host": "gitlab.local:443",
            "scheme": "http",
            "repos": [gl_repo],
            "repos_config": {gl_repo: {"allow_mainline_merge": True}},
        }
        origin_443 = _resolve_target_origin(object(), http_443_cfg, gl_repo, "gitlab")
        self.assertEqual(origin_443, ("http", "gitlab.local:443"))
        self.assertEqual(
            normalize_mainline_pr_arg(
                f"http://gitlab.local:443/{gl_repo}/-/merge_requests/7",
                target_repo=gl_repo,
                target_platform="gitlab",
                target_host=origin_443[1],
                target_scheme=origin_443[0],
            ),
            f"{gl_repo}!7",
        )
        with self.assertRaises(ValidationError):
            normalize_mainline_pr_arg(
                f"http://gitlab.local:80/{gl_repo}/-/merge_requests/7",
                target_repo=gl_repo,
                target_platform="gitlab",
                target_host=origin_443[1],
                target_scheme=origin_443[0],
            )
        # Offline FakeForge (expected_origin=None) also rejects http downgrade
        with self.assertRaises(ValidationError):
            normalize_mainline_pr_arg(
                f"http://github.com/{REPO}/pull/1",
                target_repo=REPO,
                target_platform=None,
                target_host=None,
            )

        # B3.1: Fail-closed on invalid forge / scheme / host config
        for bad_cfg in (
            {"forge": "bitbucket", "repos": [REPO]},
            {"forge": "github", "repos_config": {REPO: {"forge": "bitbucket"}}},
            {"forge": "gitlab", "scheme": "ftp", "host": "gitlab.local"},
            {"forge": "gitlab", "host": "gitlab.corp.local:99999"},
            {"forge": "gitlab", "host": "https://gitlab.corp.local/subpath"},
            {"forge": "gitlab", "host": "https://u:p@gitlab.corp.local"},
        ):
            with self.subTest(b3_bad_cfg=bad_cfg):
                with self.assertRaises(ValidationError):
                    _resolve_target_origin(object(), bad_cfg, REPO, "gitlab")

        # B3.2: Custom GHE host without top-level forge -> cross-platform GitLab sub-repo MUST resolve gitlab.com
        custom_ghe_mixed = {
            "owner": OWNER,
            "host": "git.corp.internal",
            "repos": [REPO, gl_repo],
            "repos_config": {
                REPO: {"allow_mainline_merge": True},
                gl_repo: {"forge": "gitlab", "owner": OWNER, "allow_mainline_merge": True},
            },
        }
        self.assertEqual(
            _resolve_target_origin(object(), custom_ghe_mixed, gl_repo, "gitlab"),
            ("https", "gitlab.com"),
        )

        # B3.3: MultiRepoForge _repo_targets with api.github.com / api.<tenant>.ghe.com matches browser PR URL
        for api_host, web_host in (("api.github.com", "github.com"), ("api.acme.ghe.com", "acme.ghe.com")):
            with self.subTest(b3_api_host=api_host):
                fake_multi = SimpleNamespace(
                    _repo_targets={REPO: SimpleNamespace(host=api_host, scheme="https", forge="github")}
                )
                resolved_origin = _resolve_target_origin(fake_multi, {}, REPO, "github")
                self.assertEqual(resolved_origin, ("https", web_host))
                self.assertEqual(
                    normalize_mainline_pr_arg(
                        f"https://{web_host}/{REPO}/pull/12",
                        target_repo=REPO,
                        target_platform="github",
                        target_host=resolved_origin[1],
                        target_scheme=resolved_origin[0],
                    ),
                    f"{REPO}#12",
                )

        # Non-blocking symmetry: offline target_platform=None rejects 3-segment repo with `#` prefix
        with self.assertRaises(ValidationError):
            normalize_mainline_pr_arg(
                "#7",
                target_repo=gl_repo,
                target_platform=None,
                target_host=None,
            )


if __name__ == "__main__":
    unittest.main()
