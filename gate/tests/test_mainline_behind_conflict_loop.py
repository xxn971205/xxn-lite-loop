"""Tests for mainline behind/conflict controlled loop, --update-branch, and 3.修 ancestry exemption (TE-8, TE-9)."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (str(SRC_DIR), str(CHECKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import indep_checker  # noqa: E402
from gate.scenarios.run_scenarios import (
    OWNER as HARNESS_OWNER, ROLE_PARTNER, ROLE_SCHED, Harness, InProcessCliRunner, _confirm_md,
    _receipt_done_md, _receipt_fix_md, _receipt_stuck_md, _plan_md, _run_md,
)
from gate.tests.claim_git_helpers import init_offline_repo as _init_offline_repo, run_git as _git
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.engine import evaluate_issue, fold_issue
from xxn_lite_loop.baseline_probe import (  # noqa: E402
    inspect_github_baseline_integrity,
    inspect_gitlab_baseline_integrity,
)
from xxn_lite_loop.forge import ForgeConflictError, ForgeError  # noqa: E402
from xxn_lite_loop.forge_merge import classify_mainline_pr_merge_state
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import CliHttpClient  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore, MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402


OWNER = "alice"
REPO = "org/app"


def _sha(tag: str) -> str:
    return hashlib.sha1(tag.encode("utf-8")).hexdigest()


def _http_resp(status_line: str, body: Any = None, *, headers: dict[str, str] | None = None) -> bytes:
    lines = [status_line]
    hdrs = dict(headers or {})
    if body is None:
        payload = b""
    else:
        hdrs.setdefault("Content-Type", "application/json")
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    for k, v in hdrs.items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload


def _parse_api_cmd(cmd: Sequence[str], raw_input: bytes | None = None) -> tuple[str, str, Any]:
    method = "GET"
    i = 2
    while i < len(cmd) - 1:
        if cmd[i] == "-X" and i + 1 < len(cmd):
            method = cmd[i + 1].upper()
            i += 2
            continue
        if cmd[i] in {"-H", "--hostname", "--input"}:
            i += 2
            continue
        i += 1
    body = json.loads(raw_input.decode("utf-8")) if raw_input else None
    return method, cmd[-1], body


def _seed_mainline_ready_issue(
    forge: FakeForge,
    wl: JsonlWriteLogStore,
    home: Path,
    *,
    anchor: str,
    stage_landed: str,
    default_head: str,
    pr_behind: bool = False,
    pr_conflict: bool = False,
    conflict_files: list[str] | None = None,
    list_omits_merge_state: bool = False,
    route: str | None = None,
    owner: str = OWNER,
    participants: list[str] | None = None,
    plan_only: bool = False,
) -> tuple[str, str, str, str]:
    """Seed an issue ready for controlled mainline merge; returns `(issue_ref, baseline_branch, ask_key, ml_pr_id)`."""
    repos = participants or [REPO]
    iss = forge.create_issue(REPO, "Mainline Loop Demo", "需求正文", owner, labels=["loop"])
    ref = iss["ref"]
    baseline = f"loop/org+app-{iss['number']}-main"

    def _rec(kind: str, key: str, by: str, extra: dict[str, Any], ts: str, body: str = "ok") -> int:
        rec = {"v": 1, "kind": kind, "key": key, "by": by, "stage": extra.get("stage", ""), "attempt": extra.get("attempt", 0), "refs": extra.get("refs", []), "at": ts, **extra}
        c = forge.add_comment(ref, render_record_comment("Mainline Loop Demo", rec, body), author=owner, created_at=ts)
        wl.append(ref, c, rec)
        return int(c["id"])

    intake_repos = [REPO] if plan_only else repos
    _rec("intake", "intake:1", "搭档", {"owner": owner, "source": "用户", "repos": intake_repos, "brought": {}, "baseline_anchors": {r: anchor for r in intake_repos}}, "2026-01-01T00:00:00Z")
    _rec(
        "plan",
        "plan:v1",
        "搭档",
        {
            "version": 1,
            "tier": "直行",
            "stages": [
                {"id": "3.1", "name": "交付", "task": "交付任务", "done_when": ["通过"]},
                *[{"id": "3.2", "name": "协作仓", "repo": r, "task": "交付", "done_when": ["通过"]} for r in repos[1:]],
                *[{"id": uid, "name": "验证" if uid == "4" else "上线准备", "task": "核验", "done_when": ["通过"]}
                  for uid in ("5" if route is None else route)],
            ],
            "gates": {"进入环境验证": "自动", "进入上线准备": "自动"},
            "mainline_merge": True,
            "confirm": {"合并主分支": "开", "合并进基线": "关"},
            "retro": False,
        },
        "2026-01-01T00:01:00Z",
    )
    _rec("run", "run:1", "搭档", {"state": "on"}, "2026-01-01T00:02:00Z")
    stage_cids = {}
    for pos, repo in enumerate(repos, 1):
        uid = f"3.{pos}"
        _rec(
            "brief",
            f"brief:{uid}#1",
            "调度",
            {"stage": uid, "attempt": 1, "title": uid, "session": "阶段", "repos": [repo], "branch": f"loopwork/org+app-1-{uid}-r1", "done_when": [{"id": "C1", "check": "通过"}]},
            "2026-01-01T00:03:00Z",
        )
        _rec(
            "receipt",
            f"receipt:{uid}#1",
            "阶段",
            {
                "stage": uid,
                "attempt": 1,
                "refs": [f"brief:{uid}#1"],
                "status": "完成",
                "delivery_pr": {"repo": repo, "pr": f"{repo}#10", "head": stage_landed},
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "reviews": [{"round": 1, "pass": True, "blocking": 0, "summary": "ok"}],
            },
            "2026-01-01T00:04:00Z",
        )
        _rec("stopped", f"stopped:brief:{uid}#1", "调度", {"stage": uid, "attempt": 1, "refs": [f"brief:{uid}#1"], "brief": f"brief:{uid}#1", "reason": "完成"}, "2026-01-01T00:05:00Z")
        stage_cids[repo] = _rec(
            "confirm",
            f"confirm:自动:合并进基线:{uid}#1:1",
            "偏好",
            {"stage": uid, "attempt": 1, "refs": [f"brief:{uid}#1"], "decision": "同意", "pr": f"{repo}#10", "head": stage_landed},
            "2026-01-01T00:06:00Z",
        )
    c_mconf = stage_cids[REPO]
    ask_key = ""
    if route is None:
        _rec(
            "brief",
            "brief:5#1",
            "调度",
            {"stage": "5", "attempt": 1, "title": "上线准备", "session": "阶段", "repos": [REPO], "done_when": [{"id": "C1", "check": "核验通过"}]},
            "2026-01-01T00:08:00Z",
        )
        _rec(
            "receipt",
            "receipt:5#1",
            "阶段",
            {"stage": "5", "attempt": 1, "refs": ["brief:5#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}]},
            "2026-01-01T00:09:00Z",
        )
        _rec("stopped", "stopped:brief:5#1", "调度", {"stage": "5", "attempt": 1, "refs": ["brief:5#1"], "brief": "brief:5#1", "reason": "完成"}, "2026-01-01T00:10:00Z")

        ask_key = "ask:合并主分支:5#1"
        targets = {REPO: {"base_branch": "main", "head": stage_landed}}
        _rec("ask", ask_key, "调度", {"stage": "5", "attempt": 1, "topic": "合并主分支", "targets": targets}, "2026-01-01T00:11:00Z")
        _rec(
            "confirm",
            f"confirm:{ask_key}",
            "用户",
            {"stage": "5", "attempt": 1, "refs": [ask_key], "decision": "同意", "delegate_merge": True, "targets": targets},
            "2026-01-01T00:12:00Z",
        )

    # Seed git graph & stage PR on FakeForge
    repo_obj = forge.data["repos"][REPO]
    repo_obj["default_branch"] = "main"
    repo_obj["default_branch_head"] = default_head
    repo_obj["branch_heads"] = {"main": default_head, baseline: stage_landed}
    repo_obj["ancestry"] = {
        stage_landed: [anchor],
        default_head: [anchor],
    }
    repo_obj["trees"] = {
        anchor: {"base.txt": "v0\n", "app.py": "x = 1\n"},
        stage_landed: {"base.txt": "v0\n", "app.py": "x = 2\n"},
        default_head: {"base.txt": "v0\n", "app.py": "x = 1\n", "other.txt": "from main\n"},
    }
    repo_obj["baselines"] = {
        baseline: {
            "anchor_sha": anchor,
            "tip": stage_landed,
            "head": stage_landed,
            "commits": [
                {"sha": stage_landed, "merged_pr": f"{REPO}#10", "base_branch": baseline, "via_pr": True, "parents": [anchor]},
            ],
        }
    }
    iss_raw = repo_obj["issues"][str(iss["number"])]
    iss_raw["baseline_anchors"] = {REPO: anchor}
    stage_pr_entry = {
        "repo": REPO,
        "pr": f"{REPO}#10",
        "head": stage_landed,
        "head_branch": "loopwork/org+app-1-3.1-r1",
        "base_branch": baseline,
        "state": "merged",
        "merged": True,
        "merged_at": "2026-01-01T00:07:00Z",
        "landed_sha": stage_landed,
        "baseline_tip_sha": stage_landed,
        "same_repo": True,
        "after_comment_id": c_mconf,
        "body": f"Loop: {ref}\n<!-- loop-pr: {ref}:3.1#1 -->",
    }
    iss_raw["prs"]["3.1#1"] = dict(stage_pr_entry)
    iss_raw["merged_prs"]["3.1#1"] = {
        "pr": f"{REPO}#10",
        "repo": REPO,
        "head": stage_landed,
        "base_branch": baseline,
        "merged_at": "2026-01-01T00:07:00Z",
        "landed_sha": stage_landed,
        "baseline_tip_sha": stage_landed,
        "after_comment_id": c_mconf,
    }

    ml_pr_id = f"{REPO}#20"
    ml_pr_entry: dict[str, Any] = {
        "repo": REPO,
        "pr": ml_pr_id,
        "head": stage_landed,
        "head_branch": baseline,
        "base_branch": "main",
        "state": "open",
        "merged": False,
        "same_repo": True,
        "behind": pr_behind,
        "conflict": pr_conflict,
        "merge_state": "conflict" if pr_conflict else ("behind" if pr_behind else "clean"),
        "list_omits_merge_state": list_omits_merge_state,
        "required_ci": {"ci": "pass"},
        "created_at": "2026-01-01T00:12:30Z",
        "title": f"[Loop] 合并主分支 ({ref})",
        "body": f"Loop: {ref}",
    }
    if conflict_files is not None:
        ml_pr_entry["conflict_files"] = list(conflict_files)
    repo_obj.setdefault("extra_prs", []).append(ml_pr_entry)
    for repo in repos[1:]:
        other = copy.deepcopy(repo_obj)
        other["issues"] = {}
        other["baselines"][baseline]["commits"][0]["merged_pr"] = f"{repo}#10"
        other["extra_prs"][0].update(repo=repo, pr=f"{repo}#20")
        forge.data["repos"][repo] = other
        iss_raw["baseline_anchors"][repo] = anchor
        for bucket in ("prs", "merged_prs"):
            entry = dict(iss_raw[bucket]["3.1#1"], repo=repo, pr=f"{repo}#10", after_comment_id=stage_cids[repo])
            if bucket == "prs":
                entry.update(head_branch="loopwork/org+app-1-3.2-r1", body=f"Loop: {ref}\n<!-- loop-pr: {ref}:3.2#1 -->")
            iss_raw[bucket]["3.2#1"] = entry
    forge.save()

    # Record stage merge witness for clean hydration
    MergeWitnessStore(fallback_dir=home).save(
        ref,
        "3.1#1",
        repo=REPO,
        pr_id=f"{REPO}#10",
        head=stage_landed,
        base_branch=baseline,
        confirm_cid=c_mconf,
        merged_at="2026-01-01T00:07:00Z",
        landed_sha=stage_landed,
        baseline_tip_sha=stage_landed,
    )
    return ref, baseline, ask_key, ml_pr_id


class TestConflictRepair(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"LOOP_SKIP_INDEP_CHECKER": "0"}))

    def prepare(self, route="45", *, multi=False, plan_only=False, cross_process=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        h = Harness(root, cli_worker=None if cross_process else InProcessCliRunner())
        repos = [REPO, "o/lib"] if multi else [REPO]
        h.update_config(repos=repos, repos_config={r: {"allow_mainline_merge": True} for r in repos})
        h.require_mainline_evidence = True
        wl = JsonlWriteLogStore(h.loop_home / "write-log.jsonl")
        with h._with_loop_home(h.real_home):
            self.ref, self.base, _, _ = _seed_mainline_ready_issue(
                h.forge, wl, h.loop_home, anchor=_sha("anchor"), stage_landed=_sha("delivery"),
                default_head=_sha("main"), route=route, owner=HARNESS_OWNER, participants=repos, plan_only=plan_only,
            )
        from gate.scenarios.run_scenarios import FULL_DESIGN_MD, REPO as FIXTURE_REPO
        h.record_design(self.ref, FULL_DESIGN_MD.replace(FIXTURE_REPO, REPO) +
                        "".join(f"\n- 协作仓：{repo}" for repo in repos[1:]))
        self.h = h
        self.repos = repos
        return h

    def test_checker_snapshot_tracks_pending_add_replace_and_clear(self):
        h = self.prepare()
        key = "3.1#1"

        def merged(snapshot):
            return snapshot["repos"][REPO]["issues"]["1"]["merged_prs"]

        with h._with_loop_home(h.real_home):
            pending = MergePendingStore(fallback_dir=h.loop_home)

            def save(head):
                pending.save(self.ref, key, unit="3.1", attempt=1, repo=REPO, pr_id=f"{REPO}#10",
                             expected_head=head, expected_base_branch=self.base, status="pending")

            initial = h._checker_store_snapshot(h.real_home)
            self.assertIn(key, merged(initial))
            self.assertIs(h._checker_store_snapshot(h.real_home), initial)
            save(_sha("drift"))
            self.assertNotIn(key, merged(h._checker_store_snapshot(h.real_home)))
            save(_sha("delivery"))
            self.assertIn(key, merged(h._checker_store_snapshot(h.real_home)))
            save(_sha("drift"))
            self.assertNotIn(key, merged(h._checker_store_snapshot(h.real_home)))
            self.assertTrue(pending.clear(self.ref, key))
            self.assertIn(key, merged(h._checker_store_snapshot(h.real_home)))
            self.assertIn(key, merged(initial))

    def test_offline_repos_have_private_worktrees_and_remotes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("first", "second"):
            folder = root / name
            main, bare = _init_offline_repo(folder, "local", remote_url=f"https://github.com/{REPO}.git",
                                            baseline_branch="loop/test-main")
            wt = folder / "fix"
            self.assertFalse((main / ".git/worktrees").exists())
            _git(main, "worktree", "add", "-b", "fix", str(wt), "HEAD")
            common = _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
            self.assertEqual(Path(common).resolve(), (main / ".git").resolve())
            self.assertEqual(_git(wt, "remote", "get-url", "origin").stdout.strip(), bare.as_uri())
            self.assertFalse((bare / "refs/heads/fix").exists())
            _git(wt, "push", "origin", "fix")
            self.assertTrue((bare / "refs/heads/fix").exists())

    def one(self, kind):
        out = self.h.next(self.ref)
        self.assertEqual([a["type"] for a in out["actions"]], [kind], out)
        return out["actions"][0]

    def stage(self, uid, attempt=1, *, stuck=False, stop=True):
        act = self.one("开会话")
        self.assertEqual((act["unit"], act["attempt"]), (uid, attempt))
        brief = self.h.execute_action(act)
        md = _receipt_done_md("通过" if uid == "4" else None)
        if stuck:
            md = _receipt_stuck_md("卡住").replace("checks:", "mainline_conflict: true\nchecks:")
        workdir = brief["workdir"]
        self.h.submit_receipt(brief["fq_key"], md, auto_stop=stop,
                              workdir=workdir[REPO] if isinstance(workdir, dict) else workdir)
        return brief

    def conflict(self, repo=REPO, **changes):
        self.h.forge.reload()
        pr = self.h.forge.data["repos"][repo]["extra_prs"][0]
        pr.update(merge_state="conflict", conflict_files=["app.py"], list_omits_merge_state=True)
        pr.update(changes)
        self.h.forge.save()

    def test_te1_probe(self):
        h = self.prepare()
        self.stage("4")
        for state in ("unknown", "behind", "clean", "conflict"):
            with self.subTest(state=state):
                self.conflict(merge_state=state)
                with h._with_loop_home(h.real_home):
                    snapshot = hydrate_issue_prs(h.forge, h.forge.get_issue(self.ref), HARNESS_OWNER,
                                                 write_log=JsonlWriteLogStore(h.loop_home / "write-log.jsonl"))
                probe = snapshot["mainline_merge_probe"][REPO]
                detail = h.forge.get_pr(self.ref, f"mainline:{REPO}", repo=REPO, pr_id=f"{REPO}#20")
                self.assertEqual((probe["merge_state"], probe["conflict_files"]), classify_mainline_pr_merge_state(detail))
                self.assertEqual(probe["merge_state"], state)
                if state == "conflict":
                    self.assertEqual(probe["conflict_files"], ["app.py"])
                    self.assertEqual(self.one("记待您确认并敲搭档")["topic"], "主干合并冲突")
                else:
                    self.assertEqual(self.one("开会话")["unit"], "5")

    def repair_action(self, repo, source, target, attempt=1):
        h = self.h
        action = self.one("记待您确认并敲搭档")
        self.assertEqual(action["topic"], "主干合并冲突")
        self.assertEqual(action["repo"], repo)
        ask_key = h.execute_action(action)["ask_key"]
        ask = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).asks[ask_key]
        self.assertEqual((ask["stage"], ask["attempt"], ask["repo"]), (source, attempt, repo))
        self.assertFalse(h.next(self.ref)["actions"])
        before = h.issue_data(self.ref)["comments"]
        bad = [{"pid": "bad", "repo": r, "baseline": "old"} for r in (repo, "other/lib")]
        result = h.record("confirm", self.ref, _confirm_md(choice="转入3.修解冲突", problems=bad),
                          refs=[ask_key], cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(before, h.issue_data(self.ref)["comments"])
        h.record("confirm", self.ref, _confirm_md(choice="转入3.修解冲突"), refs=[ask_key], cwd_role=ROLE_PARTNER)
        folded = fold_issue(h.issue_data(self.ref), HARNESS_OWNER)
        confirm = folded.confirms_by_ask[ask_key]
        self.assertEqual((confirm["stage"], confirm["attempt"], confirm["decision"]), (target, attempt, "拒绝"))
        problem, = folded.pending_problems()
        self.assertEqual((problem.repo, problem.triage, problem.state), (repo, "修", "待修"))
        self.assertEqual(problem.baseline, f"{self.base}@{_sha('delivery')[:8]}")
        self.assertTrue(problem.pid.startswith("CONFLICT-"))
        count = len(h.issue_data(self.ref)["comments"])
        h.record("confirm", self.ref, _confirm_md(choice="转入3.修解冲突"), refs=[ask_key], cwd_role=ROLE_PARTNER)
        self.assertEqual(len(h.issue_data(self.ref)["comments"]), count)
        fix = self.one("开会话")
        self.assertEqual(fix["repos"], [repo])
        self.assertEqual(fix["session"], "修复")
        if source == target == "5":
            self.assert_conflict_progress("pending_open")
        return fix

    def confirm_repair(self, repo, source, target, attempt=1):
        h = self.h
        brief = h.execute_action(self.repair_action(repo, source, target, attempt))
        record = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).by_key[brief["key"]]
        self.assertEqual((record["repo"], record["repos"]), (repo, [repo]))
        self.assertEqual(brief["repos"], [repo])
        return brief

    def land_fix(self, repo, brief, *, before_merge=None):
        h = self.h
        fq = brief["fq_key"]
        ua = brief["key"].removeprefix("brief:")
        root = h.dir / repo
        _init_offline_repo(root, "local", remote_url=f"https://github.com/{repo}.git",
                           baseline_branch=self.base, repair=True)
        wt = root / "fix"
        claim = json.loads(h.cli("claim", "--brief", fq, "--json", real_cwd=wt).stdout)
        self.assertEqual(claim["repo"], repo)
        _git(wt, "commit", "--allow-empty", "-m", "delivery")
        _git(wt, "merge", "--no-ff", "-m", "resolve", "main")
        self.assertEqual(len(_git(wt, "show", "-s", "--format=%P").stdout.split()), 2)
        _git(wt, "push", "origin", f"HEAD:refs/heads/{brief['branch']}")
        pr = json.loads(h.cli("pr", "create", "--brief", fq, "--title", "resolve", "--json", real_cwd=wt).stdout)
        self.assertEqual(pr["repo"], repo)
        h.forge.reload()
        h.forge.set_pr(self.ref, ua, pr_id=pr["pr"], head=pr["head"], repo=repo, head_branch=brief["branch"],
                       base_branch=self.base, required_ci={"build": "pass"})
        project = h.forge.data["repos"][repo]
        old_tip = project["branch_heads"][self.base]
        project["ancestry"][pr["head"]] = [old_tip, project["default_branch_head"]]
        h.forge.save()
        h.submit_receipt(fq, _receipt_fix_md({pid: "修好" for pid in brief["problems"]}), real_cwd=wt, prepare_pr=False)
        if before_merge:
            before_merge()
        confirm = self.one("记确认（自动通过）")
        h.execute_action(confirm)
        merge = self.one("合进基线")
        self.assert_conflict_progress("ready_to_merge")
        h.cli("merge", "--action", merge["key"], "--merge-method", "merge", cwd_role=ROLE_SCHED)
        h.forge.reload()
        project = h.forge.data["repos"][repo]
        tip = project["branch_heads"][self.base]
        self.assertEqual(project["ancestry"][tip], [old_tip, pr["head"]])
        project["extra_prs"][0].update(head=tip, merge_state="clean", conflict=False)
        project["baselines"][self.base].update(tip=tip, head=tip)
        project["baselines"][self.base]["commits"].append(
            {"sha": tip, "parents": [old_tip, pr["head"]], "via_pr": True, "merged_pr": pr["pr"], "base_branch": self.base}
        )
        h.forge.save()
        return confirm["confirm_key"]

    def finish(self):
        h = self.h
        action = self.one("记待您确认并敲搭档")
        self.assertEqual(action["topic"], "合并主分支")
        ask = h.execute_action(action)["ask_key"]
        targets = json.dumps(action["targets"])
        h.record("confirm", self.ref, f"---\ndecision: 同意\ndelegate_merge: true\ntargets: {targets}\n---\n同意",
                 refs=[ask], cwd_role=ROLE_PARTNER)
        for repo in self.repos:
            h.cli("merge", "--mainline", "--issue", self.ref, "--repo", repo, "--pr", f"{repo}#20", cwd_role=ROLE_PARTNER)
        self.one("记收尾")
        h.cli("close", "--issue", self.ref, "--result", "完成", "--reason", "已合入主干", "--all-steps", cwd_role=ROLE_PARTNER)
        h.check_final()

    def test_te1_reject_untrusted_prs_and_straight_route(self):
        for changes in ({"same_repo": False}, {"is_fork": True}, {"head": _sha("stale")},
                        {"base_branch": "test"}, {"head_branch": "fork"}, {"state": "closed"},
                        {"merge_state": "checking"}, {"merge_state": None}, {"duplicate": True}):
            with self.subTest(changes=changes):
                h = self.prepare()
                self.stage("4")
                self.conflict(**changes)
                if "duplicate" in changes:
                    prs = h.forge.data["repos"][REPO]["extra_prs"]
                    prs.append(dict(prs[0], pr=f"{REPO}#21"))
                    h.forge.save()
                self.assertEqual(self.one("开会话")["unit"], "5")
                h.check_final()
        h = self.prepare("")
        self.conflict()
        self.assertEqual(self.one("记待您确认并敲搭档")["topic"], "合并主分支")
        h.check_final()

    def test_te1_stuck_without_pure_conflict(self):
        for reason in ("争议", "失败", "卡住"):
            with self.subTest(reason=reason):
                h = self.prepare("5")
                brief = h.execute_action(self.one("开会话"))
                if reason != "卡住":
                    self.conflict()
                h.submit_receipt(brief["fq_key"], _receipt_stuck_md(reason) + "主干合并冲突", workdir=brief["workdir"])
                self.assertEqual(self.one("开会话")["unit"], "裁决:receipt:5#1")
                h.check_final()

    def test_te1_review_limit_precedes_conflict(self):
        h = self.prepare("5")
        brief = h.execute_action(self.one("开会话"))
        self.conflict()
        h.submit_receipt(brief["fq_key"], _receipt_stuck_md("卡住"), workdir=brief["workdir"])
        with h._with_loop_home(h.real_home):
            issue = hydrate_issue_prs(h.forge, h.forge.get_issue(self.ref), HARNESS_OWNER,
                                      write_log=JsonlWriteLogStore(h.loop_home / "write-log.jsonl"))
        folded = fold_issue(issue, HARNESS_OWNER)
        att = folded.effective_latest_attempt("5")
        self.assertEqual(evaluate_issue(folded, {})[0][0]["topic"], "主干合并冲突")
        att.review_limit_locked = True
        self.assertEqual(evaluate_issue(folded, {})[0][0]["unit"], "裁决:receipt:5#1")
        att.review_limit_locked = False
        att.late_delivery = True
        self.assertFalse(any(a.get("topic") == "主干合并冲突" for a in evaluate_issue(folded, {})[0]))
        h.check_final()

    def test_te1_stuck_four_requires_ruling(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                h = self.prepare()
                brief = h.execute_action(self.one("开会话"))
                self.conflict()
                md = _receipt_stuck_md("卡住")
                if explicit:
                    md = type(md)(md.replace("checks:", "mainline_conflict: true\nchecks:"))
                h.submit_receipt(brief["fq_key"], md, workdir=brief["workdir"])
                self.assertEqual(self.one("开会话")["unit"], "裁决:receipt:4#1")
                status = json.loads(h.cli("status", "--issue", self.ref, "--json").stdout)["issues"][0]
                self.assertTrue(status["blocked"], status)
                self.assertIn("loop:卡住", h.issue_data(self.ref)["labels"])
                h.check_final()

    def test_te2_plan_only_participant(self):
        h = self.prepare(multi=True, plan_only=True)
        self.stage("4")
        self.conflict("o/lib")
        action = self.repair_action("o/lib", "4", "4")
        before = h.issue_data(self.ref)["comments"]
        for slug in ("org+app", "o+lib"):
            path = h.loop_home / "work" / "org+app-1" / "3.修-B1#1" / slug
            result = h.cli("brief", "--issue", self.ref, "--stage", "3.修-B1", "--attempt", "1",
                           "--workdir", str(path), cwd_role=ROLE_SCHED, expect_ok=False)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(before, h.issue_data(self.ref)["comments"])
            if slug == "o+lib":
                self.assertIn("--action", result.stderr)
        brief = h.execute_action(action)
        record = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).by_key[brief["key"]]
        self.assertEqual((record["repo"], record["repos"]), ("o/lib", ["o/lib"]))
        self.assertEqual(brief["repos"], ["o/lib"])
        self.land_fix("o/lib", brief)
        self.stage("4", 2)
        self.stage("5")
        self.finish()

    def change_route(self, version=2, stages=("4", "5"), *, refs=None, redo=None):
        plan = _plan_md(version, [("3.1", "交付"), *((uid, "阶段" + uid) for uid in stages)],
                        gates={"进入环境验证": "自动", "进入上线准备": "自动", "进入阶段交付": "自动"},
                        confirm={"确认开工": "关"}, retro=False, redo=redo)
        if "5" not in stages:
            plan = plan.replace("retro: false", "retro: false\nmainline_merge: true")
        self.h.record("plan", self.ref, plan, refs=refs, cwd_role=ROLE_PARTNER)

    def replan_conflict(self, *, unrelated_first=False):
        h = self.h
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
        self.assertEqual(h.next(self.ref)["waiting"][0]["on"], "搭档")

        if unrelated_first:
            self.change_route()
            out = h.next(self.ref)
            self.assertFalse(out["actions"])
            self.assertEqual(out["waiting"][0]["on"], "搭档")
        self.change_route(3 if unrelated_first else 2, refs=[ask])
        self.assertIn(ask, fold_issue(h.issue_data(self.ref), HARNESS_OWNER).plan["refs"])

    def test_te2_replan_wait_survives_unrelated_route(self):
        for source, stages in (("5", ("4",)), ("5", ("3.2", "4", "5")), ("4", ("5",)), ("5", ())):
            with self.subTest(source=source, stages=stages):
                h = self.prepare(source)
                self.stage(source, stuck=source == "5")
                self.conflict()
                ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
                self.change_route(stages=stages)
                out = h.next(self.ref)
                self.assertFalse(out["actions"], out)
                self.assertEqual(out["waiting"][0]["on"], "搭档")
                h.check_final()

    def test_te2_replan_new_wait_precedes_earlier_restart(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        self.replan_conflict()
        self.stage("4")
        self.conflict()
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
        self.conflict(merge_state="clean", conflict=False)
        self.change_route(3, ("5",))
        out = h.next(self.ref)
        self.assertFalse(out["actions"], out)
        self.assertEqual(out["waiting"][0]["on"], "搭档")
        self.change_route(4, ("5",), refs=[ask])
        self.stage("5", 2)
        self.finish()

    def test_dropping_unfinished_four_blocks_release(self):
        for stuck in (False, True):
            with self.subTest(stuck=stuck):
                h = self.prepare()
                brief = h.execute_action(self.one("开会话"))
                if stuck:
                    h.submit_receipt(brief["fq_key"], _receipt_stuck_md("卡住"), workdir=brief["workdir"])
                self.change_route(stages=("5",))
                if not stuck:
                    h.stop_delivered(brief["fq_key"])
                out = h.next(self.ref)
                self.assertFalse(out["actions"], out)
                self.assertIn("恢复阶段 4", out["waiting"][0]["why"])

    def drop_verified_four(self):
        h = self.prepare()
        self.stage("4")
        self.change_route(stages=("5",))
        return h

    def test_te2_wait_before_restored_four(self):
        for redo in ([], ["4"], ["5"]):
            with self.subTest(redo=redo):
                h = self.drop_verified_four()
                self.stage("5", stuck=True)
                ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
                self.change_route(3, ("4", "5") if redo else ("4",), redo=redo)
                for scope in (self.ref, None):
                    out = h.next(scope)
                    self.assertFalse(out["actions"], out)
                    self.assertEqual([w["on"] for w in out["waiting"]], ["搭档"], out)
                self.change_route(4, refs=[ask], redo=[] if "4" in redo else ["4"])
                self.stage("4", 2)
                self.stage("5", 2)
                self.finish()

    def test_te2_replan_add_four_during_repair(self):
        for restored, redo in ((False, []), (False, ["5"]), (True, []), (True, ["5"])):
            for delivered in (False, True):
                with self.subTest(restored=restored, redo=redo, delivered=delivered):
                    h = self.drop_verified_four() if restored else self.prepare("5")
                    self.stage("5", stuck=True)

                    def add_four():
                        self.change_route(3 if restored else 2, redo=redo)

                    if delivered:
                        brief = self.confirm_repair(REPO, "5", "5")
                    else:
                        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                        h.record("confirm", self.ref, _confirm_md(choice="转入3.修解冲突"),
                                 refs=[ask], cwd_role=ROLE_PARTNER)
                        add_four()
                        action = self.one("开会话")
                        self.assertEqual(action["unit"], "3.修-B1")
                        brief = h.execute_action(action)
                    self.land_fix(REPO, brief, before_merge=add_four if delivered else None)
                    self.stage("4", 2 if restored else 1)
                    self.stage("5", 2)
                    self.finish()

    def test_te2_repair_survives_updated_problem(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        md = _confirm_md(choice="转入3.修解冲突", problems=[{"pid": "P1"}])
        h.record("confirm", self.ref, md, refs=[ask], cwd_role=ROLE_PARTNER)
        problem, = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).pending_problems()
        h.record("problem", self.ref,
                 f"---\npid: P1\ntriage: 修\nstate: 待修\nbaseline: {problem.baseline}\nrepro: 补充复现步骤\n---\n补充",
                 cwd_role=ROLE_PARTNER)
        self.change_route(redo=["5"])
        action = self.one("开会话")
        self.assertEqual(action["unit"], "3.修-B1")
        self.assertEqual(action["problems"], ["P1"])
        self.land_fix(REPO, h.execute_action(action))
        self.stage("4")
        self.stage("5", 2)
        self.finish()

    def test_te2_partial_conflict_fix_keeps_unresolved_problem_first(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        md = _confirm_md(choice="转入3.修解冲突", problems=[{"pid": "P1"}, {"pid": "P2"}])
        h.record("confirm", self.ref, md, refs=[ask], cwd_role=ROLE_PARTNER)
        self.change_route()
        fix = h.execute_action(self.one("开会话"))
        md = _receipt_fix_md({"P1": "没修好", "P2": "修好"})
        h.submit_receipt(fix["fq_key"], md, workdir=fix["workdir"])
        h.drain_merge_auto_confirm(self.ref, "3.修-B1")
        action = self.one("开会话")
        self.assertEqual(action["unit"], "3.修-B2")
        self.assertEqual(action["problems"], ["P1"])
        h.check_final()

    def test_te2_partner_reuses_fixed_pid_before_retest(self):
        h = self.prepare()
        self.stage("4")
        self.stage("5", stuck=True)
        fix = self.confirm_repair(REPO, "5", "4")
        pid, = fix["problems"]
        self.land_fix(REPO, fix)
        h.record("problem", self.ref,
                 f"---\npid: {pid}\ntriage: 修\nstate: 待修\nbaseline: s2\nrepro: 新验收问题\n---\n补充",
                 cwd_role=ROLE_PARTNER)
        action = self.one("开会话")
        self.assertEqual((action["unit"], action["attempt"]), ("4", 2))
        h.check_final()

    def test_te2_retest_reopens_conflict_pid(self):
        for waiting in (True, False):
            with self.subTest(waiting=waiting):
                h = self.prepare()
                self.stage("4")
                self.stage("5", stuck=True)
                fix = self.confirm_repair(REPO, "5", "4")
                pid, = fix["problems"]
                self.land_fix(REPO, fix)
                retest = h.execute_action(self.one("开会话"))
                self.assertEqual(retest["key"], "brief:4#2")
                problems = [dict(pid=p, triage="修", state="待修", baseline="s2") for p in (pid, "P2")]
                md = _receipt_done_md("有问题", problems=problems)
                if waiting:
                    md = type(md)(md.replace("status: 完成", "status: 待确认\nafter_confirm: 完成\nquestion: 范围？\noptions: [确认, 再看]"))
                h.submit_receipt(retest["fq_key"], md, workdir=retest["workdir"])
                if waiting:
                    ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                    self.assertEqual(ask, "ask:回执提问:4#2")
                else:
                    second = h.execute_action(self.one("开会话"))
                    self.assertEqual(second["key"], "brief:3.修-B2#1")
                    md = _receipt_fix_md({pid: "没修好", "P2": "修好"})
                    h.submit_receipt(second["fq_key"], md, workdir=second["workdir"])
                    h.drain_merge_auto_confirm(self.ref, "3.修-B2")
                    action = self.one("开会话")
                    self.assertEqual((action["unit"], action["attempt"]), ("4", 3))
                h.check_final()

    def test_te3_partner_mainline_rejection_preserves_problem_fields(self):
        h = self.prepare()
        self.stage("4")
        self.stage("5")
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        item = dict(pid="P1", baseline="s1", repo=REPO, repro="bench --all", smoke_repro="bench --one")
        dictionary = h.loop_home / "redact.yaml"
        dictionary.write_text("v: 1\nterms: [PRIVATE_REPRO]", encoding="utf-8")
        log = h.loop_home / "write-log.jsonl"
        before = log.read_bytes(), h.issue_data(self.ref)["comments"]
        rejected = _confirm_md(decision="拒绝", problems=[item, dict(item, pid="P2", repro="PRIVATE_REPRO")])
        result = h.record("confirm", self.ref, rejected, refs=[ask], cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("外发敏感词", result.stderr)
        self.assertNotIn("PRIVATE_REPRO", result.stderr)
        self.assertEqual(before, (log.read_bytes(), h.issue_data(self.ref)["comments"]))
        h.record("confirm", self.ref, _confirm_md(decision="拒绝", problems=[item]), refs=[ask], cwd_role=ROLE_PARTNER)
        problem, = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).pending_problems()
        self.assertEqual((problem.repo, problem.smoke_repro), (REPO, "bench --one"))
        h.check_final()

    def test_te3_partner_confirm_smoke_repro(self):
        h = self.prepare()
        self.stage("4")
        self.conflict()
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        problems = [
            {"pid": "P1", "repro": "bench --all", "smoke_repro": "bench --one"},
            {"pid": "P2", "repro": "check legacy"},
            {"pid": "P3", "repro": "old full", "smoke_repro": "old quick"},
        ]
        md = _confirm_md(choice="转入3.修解冲突", problems=problems)
        h.record("confirm", self.ref, md, refs=[ask], cwd_role=ROLE_PARTNER)
        problem = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).problems["P3"]
        self.assertEqual(problem.smoke_repro, "old quick")
        h.record("problem", self.ref,
                 f"---\npid: P3\ntriage: 修\nstate: 待修\nbaseline: {problem.baseline}\nrepro: new full\n---\n更新",
                 cwd_role=ROLE_PARTNER)
        brief = h.execute_action(self.one("开会话"))["brief"]
        task, rest = brief.split("3. 完成判定：")
        checks, basis = rest.split("4. 依据：")
        for section in (task, checks):
            self.assertIn("bench --one", section)
            self.assertNotIn("bench --all", section)
            self.assertIn("check legacy", section)
            self.assertIn("new full", section)
            self.assertNotIn("old quick", section)
        self.assertIn("阶段 4#2", basis)
        self.assertIn("bench --all", basis)
        h.check_final()

    def test_conflict_refs_must_be_a_list(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        h.execute_action(self.one("记待您确认并敲搭档"))
        before = h.issue_data(self.ref)["comments"]
        md = _confirm_md(choice="转入3.修解冲突").replace("choice:", "refs: 7\nchoice:")
        result = h.record("confirm", self.ref, md, cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(h.issue_data(self.ref)["comments"], before)

    def test_te3_partner_rejects_non_string_smoke_before_writing(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        before = h.issue_data(self.ref)["comments"]
        md = _confirm_md(choice="转入3.修解冲突", problems=[{"pid": "P1"}, {"pid": "P2", "smoke_repro": 1}])
        result = h.record("confirm", self.ref, md, refs=[ask], cwd_role=ROLE_PARTNER, expect_ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(h.issue_data(self.ref)["comments"], before)

    def test_te2_replan_close_survives_clean_probe(self):
        for source in ("4", "5"):
            with self.subTest(source=source):
                h = self.prepare(source)
                if source == "4":
                    self.stage("4")
                    self.conflict()
                    self.replan_conflict()
                else:
                    brief = h.execute_action(self.one("开会话"))
                    self.conflict()
                    h.submit_receipt(brief["fq_key"], _receipt_stuck_md("卡住"), workdir=brief["workdir"])
                ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                h.record("confirm", self.ref, _confirm_md(choice="收尾（暂停）"), refs=[ask], cwd_role=ROLE_PARTNER)
                self.conflict(merge_state="clean", conflict=False)
                action = self.one("记收尾")
                self.assert_conflict_progress()
                self.assertEqual(action["result"], "暂停")
                h.execute_action(action)
                h.check_final()

    def test_te2_replan_consumes_report_without_live_conflict(self):
        for source, state in (("5", None), ("5", "behind"), ("5", "unknown"), ("4", None)):
            with self.subTest(source=source, state=state):
                h = self.prepare(source)
                if state:
                    self.conflict(merge_state=state, conflict=False)
                else:
                    h.forge.reload()
                    h.forge.data["repos"][REPO]["extra_prs"].clear()
                    h.forge.save()
                brief = h.execute_action(self.one("开会话"))
                md = _receipt_stuck_md("卡住") if source == "5" else _receipt_done_md("通过")
                h.submit_receipt(brief["fq_key"], type(md)(md.replace("checks:", "mainline_conflict: true\nchecks:")),
                                 workdir=brief["workdir"])
                ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
                self.change_route(stages=("5",) if source == "5" else ("4", "5"), refs=[ask])
                self.assert_conflict_progress("pending_open")
                self.stage("5", 2 if source == "5" else 1)
                self.assertEqual(self.one("记待您确认并敲搭档")["topic"], "合并主分支")
                h.check_final()

    def land_added_delivery(self):
        h = self.h
        h.ensure_pr(self.ref, "3.2#1", pr=f"{REPO}#22", head=_sha("followup"))
        self.stage("3.2")
        h.drain_merge_auto_confirm(self.ref, "3.2", ensure_pr=False)
        h.forge.reload()
        project = h.forge.data["repos"][REPO]
        tip = project["branch_heads"][self.base]
        base = project["baselines"][self.base]
        base["commits"].append({"sha": tip, "parents": [base["tip"]], "via_pr": True,
                                "merged_pr": f"{REPO}#22", "base_branch": self.base})
        base.update(head=tip, tip=tip)
        h.forge.save()
        return tip

    def test_te2_replan_advances_tip(self):
        h = self.prepare("5")
        self.stage("5", stuck=True)
        ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
        h.record("confirm", self.ref, _confirm_md(choice="改计划"), refs=[ask], cwd_role=ROLE_PARTNER)
        self.change_route(stages=("3.2", "5"), refs=[ask])
        tip = self.land_added_delivery()
        self.assertNotEqual(tip, _sha("delivery"))
        self.stage("5", 2)
        self.assertEqual(self.one("记待您确认并敲搭档")["targets"][REPO]["head"], tip)
        h.check_final()

    def test_te2_repair_with_added_delivery(self):
        for running in (False, True):
            with self.subTest(running=running):
                h = self.prepare("5")
                self.stage("5", stuck=True)
                action = self.repair_action(REPO, "5", "5")
                if running:
                    h.execute_action(action)
                self.change_route(stages=("3.2", "4", "5"))
                if running:
                    h.execute_action(self.one("结束会话"))
                action = self.one("开会话")
                self.assertEqual((action["unit"], action["attempt"]), ("3.修-B1", 2 if running else 1))
                fix = h.execute_action(action)
                self.assertFalse(h.next(self.ref)["actions"])
                self.land_fix(REPO, fix)
                tip = self.land_added_delivery()
                h.forge.data["repos"][REPO]["extra_prs"][0].update(head=tip)
                h.forge.save()
                self.stage("4")
                self.stage("5", 2)
                self.finish()

    def test_te2_running_repair_route_change(self):
        for multi, tail, added, stop in (
            (False, ("4", "5"), (), False),
            (False, ("5",), (), False),
            (False, ("4", "5"), ("3.3",), True),
            (True, ("4", "5"), (), True),
        ):
            with self.subTest(multi=multi, tail=tail, added=added):
                h = self.prepare("5", multi=multi)
                self.stage("5", stuck=True)
                self.repair_action(REPO, "5", "5")
                self.change_route(2, ("3.2", *tail), redo=["3.1"] if multi else [])
                brief = h.execute_action(self.one("开会话"))
                self.assertEqual(brief["key"], "brief:3.修-B1#1")
                self.change_route(3, ("3.2", *added, *tail), redo=[] if added else ["3.2"])

                with self.subTest(entry="next"):
                    actions = h.next(self.ref)["actions"]
                    self.assertEqual([a["type"] for a in actions], ["结束会话"] if stop else [])
                with self.subTest(entry="receipt"):
                    md = _receipt_fix_md({pid: "修好" for pid in brief["problems"]})
                    workdir = brief["workdir"][REPO] if multi else brief["workdir"]
                    h.submit_receipt(brief["fq_key"], md, workdir=workdir, auto_stop=False)
                    receipt = fold_issue(h.issue_data(self.ref), HARNESS_OWNER).by_key["receipt:3.修-B1#1"]
                    self.assertEqual(receipt.get("late", False), stop)
                    h.check_final()

    def test_te2_replan_adds_four(self):
        for conflict, unrelated_first in ((False, False), (True, False), (False, True)):
            with self.subTest(conflict=conflict, unrelated_first=unrelated_first):
                self.prepare("5")
                self.stage("5", stuck=True)
                if conflict:
                    self.conflict()
                self.replan_conflict(unrelated_first=unrelated_first)
                self.stage("4")
                if conflict:
                    self.land_fix(REPO, self.confirm_repair(REPO, "4", "4"))
                    self.stage("4", 2)
                self.stage("5", 2)
                self.finish()

    def test_te2_replan_adds_five(self):
        self.prepare("4")
        self.stage("4")
        self.conflict()
        self.replan_conflict()
        self.land_fix(REPO, self.confirm_repair(REPO, "4", "4"))
        self.stage("4", 2)
        self.stage("5")
        self.finish()

    def test_te2_serial_repos(self):
        self.prepare(multi=True, cross_process=True)
        self.stage("4")
        self.conflict(REPO)
        self.conflict("o/lib")
        for n, repo in enumerate(("o/lib", REPO), 1):
            self.land_fix(repo, self.confirm_repair(repo, "4", "4", n))
            self.stage("4", n + 1)
        self.stage("5")
        self.finish()

    def assert_conflict_progress(self, expected=None):
        status = json.loads(self.h.cli("status", "--issue", self.ref, "--json").stdout)["issues"][0]
        self.assertNotIn("unit_stuck", {b["kind"] for b in status["blockers"]})
        self.assertNotIn("loop:卡住", status["derived_labels"])
        if expected is not None:
            self.assertEqual(status["current_unit"]["status"], expected)

    def test_te2_without_four(self):
        self.prepare("5", multi=True, cross_process=True)
        self.stage("5", stuck=True)
        self.conflict("o/lib")
        brief = self.confirm_repair("o/lib", "5", "5")
        self.assert_conflict_progress("running")
        self.land_fix("o/lib", brief)
        self.assert_conflict_progress("pending_open")
        self.stage("5", 2)
        self.finish()

    def test_te2_choices(self):
        for choice in ("收尾（暂停）", "收尾（放弃）", "改计划"):
            with self.subTest(choice=choice):
                h = self.prepare("4")
                self.stage("4")
                self.conflict()
                ask = h.execute_action(self.one("记待您确认并敲搭档"))["ask_key"]
                h.record("confirm", self.ref, _confirm_md(choice=choice), refs=[ask], cwd_role=ROLE_PARTNER)
                self.assertFalse(fold_issue(h.issue_data(self.ref), HARNESS_OWNER).problems)
                if choice == "改计划":
                    self.assertEqual(h.next(self.ref)["waiting"][0]["on"], "搭档")
                    self.conflict(merge_state="clean", conflict=False)
                    out = h.next(self.ref)
                    self.assertFalse(out["actions"])
                    self.assertEqual(out["waiting"][0]["on"], "搭档")
                else:
                    act = self.one("记收尾")
                    self.assertIn(act["result"], choice)
                    h.execute_action(act)
                h.check_final()

    def test_te2_capacity(self):
        for route, during in (("4", False), ("4", True), ("45", False), ("45", True)):
            with self.subTest(route=route, during=during):
                h = self.prepare(route)
                h.set_preferences(concurrency={"max_mainline_sessions": 1})
                self.stage("4")
                if "5" in route:
                    self.stage("5", stuck=True)
                else:
                    self.conflict()
                brief = self.confirm_repair(REPO, route[-1], "4")
                other = h.new_issue("第二单", repo=REPO)
                h.record("plan", other, _plan_md(1, [("2", "规划")], gates={"进入需求规划": "自动"}), cwd_role=ROLE_PARTNER)
                if during:
                    h.record("run", other, _run_md("on"), cwd_role=ROLE_PARTNER)
                self.land_fix(REPO, brief)
                if not during:
                    h.record("run", other, _run_md("on"), cwd_role=ROLE_PARTNER)
                first, second = (other, self.ref) if during else (self.ref, other)
                for scope in (None, first, second):
                    out = h.next(scope)
                    self.assertEqual([a["issue"] for a in out["actions"]], [] if scope == second else [first], out)
                    if scope != first:
                        self.assertEqual([w["issue"] for w in out["waiting"] if w.get("why") == "等名额"], [second])
                if during:
                    h.record("run", other, _run_md("off"), cwd_role=ROLE_PARTNER)
                self.stage("4", 2)
                if "5" in route:
                    if not during:
                        h.record("run", other, _run_md("off"), cwd_role=ROLE_PARTNER)
                    self.stage("5", 2)
                self.finish()

    def test_te2_stopped(self):
        h = self.prepare()
        self.stage("4")
        brief = self.stage("5", stuck=True, stop=False)
        self.one("结束会话")
        self.assert_conflict_progress("delivered_unstopped")
        self.assertNotIn("loop:卡住", h.issue_data(self.ref)["labels"])
        h.stop_delivered(brief["fq_key"])
        status = json.loads(h.cli("status", "--issue", self.ref, "--json").stdout)["issues"][0]
        self.assertFalse(status["blocked"], status)
        self.assertNotEqual(status["current_unit"]["status"], "blocked")
        self.assertNotIn("loop:卡住", h.issue_data(self.ref)["labels"])
        ask = self.one("记待您确认并敲搭档")
        self.assertEqual(ask["topic"], "主干合并冲突")
        confirm = self.land_fix(REPO, self.confirm_repair(REPO, "5", "4"))
        self.assertIn(confirm, self.one("开会话")["refs"])
        self.stage("4", 2)
        self.stage("5", 2)
        self.finish()


class TestMainlineBehindAndConflictLoop(unittest.TestCase):
    def _run_cli(self, store_path: Path, cfg_path: Path, home: Path, cwd: Path, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        os.chdir(cwd)
        try:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}), redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = loop_mod.main(["--store", str(store_path), "--config", str(cfg_path), *argv])
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_te8_behind_single_detail_update_branch_reask_squash_and_indep_checker_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            cfg_path = root / "config.json"
            cfg = {"owner": OWNER, "repos": [REPO], "repos_config": {REPO: {"allow_mainline_merge": True}}}
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            forge = FakeForge(store_path)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            anchor = _sha("te8-anchor")
            s1 = _sha("te8-s1")
            m1 = _sha("te8-m1")
            ref, baseline, ask_key, ml_pr_id = _seed_mainline_ready_issue(
                forge,
                wl,
                home,
                anchor=anchor,
                stage_landed=s1,
                default_head=m1,
                pr_behind=True,
                pr_conflict=False,
                list_omits_merge_state=True,
            )
            partner_dir = home / "roles" / "搭档"
            sched_dir = home / "roles" / "调度"

            # Verify list endpoint genuinely omits merge state while single detail exposes behind=True
            listed = forge.find_prs(REPO, head_branch=baseline, base_branch="main", state="open")
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["merge_state"], "unknown")
            self.assertFalse(listed[0]["behind"])

            # 0) Mutually exclusive --action + --update-branch MUST fail at Stage A (rc=1)
            rc_mut, _, err_mut = self._run_cli(
                store_path, cfg_path, home, sched_dir,
                ["merge", "--action", f"merge:{ref}:3.1#1", "--update-branch", "--issue", ref],
            )
            self.assertEqual(rc_mut, 1)
            self.assertIn("--update-branch", err_mut)

            # 1) Without --update-branch, single-PR detail detects `behind` and refuses blind merge (rc=1)
            rc_b, out_b, err_b = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO],
            )
            self.assertEqual(rc_b, 1, err_b)
            payload_b = json.loads(out_b)
            self.assertEqual(payload_b["merge_state"], "behind")
            self.assertIn("--update-branch", payload_b["update_branch_cmd"])
            self.assertIn("--update-branch", err_b)
            self.assertIn("通知搭档", err_b)

            # 2) With --update-branch, performs controlled forward-sync creating H_sync, triggers CI, returns rc=3 (NO merge!)
            rc_u, out_u, err_u = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--update-branch", "--issue", ref, "--repo", REPO],
            )
            self.assertEqual(rc_u, 3, err_u)
            payload_u = json.loads(out_u)
            self.assertNotIn("merge_method_notice", payload_u)
            self.assertEqual(payload_u["status"], "已更新分支待CI与重确认")
            self.assertFalse(payload_u["merged"])
            self.assertIn("通知搭档", payload_u["detail"])
            self.assertIn("loop reask", payload_u["detail"])
            self.assertTrue(payload_u["ci_pending"])
            self.assertEqual(payload_u["previous_head"], s1)
            h_sync = payload_u["new_head"]
            self.assertEqual(len(h_sync), 40)
            self.assertNotEqual(h_sync, s1)

            # Reconcile & baseline_integrity MUST recognize H_sync with 0 unlinked_commits!
            forge.refresh()
            iss_after_sync = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            rec_report = reconcile_issue(iss_after_sync, OWNER, write_log=wl, forge=forge, config=cfg)
            self.assertTrue(rec_report.ok, f"reconcile failed after --update-branch: {rec_report.mismatches}")

            # 3a) Before re-confirming H_sync, merge MUST be blocked (rc=1)
            rc_preconf, _, err_preconf = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_preconf, 1)
            self.assertIn("loop reask", err_preconf)
            self.assertIn("仅搭档", err_preconf)

            # 3b) Reask & confirm H_sync, while CI is still pending -> MUST return rc=3 (等待CI), NEVER merge!
            rc_reask, out_reask, err_reask = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["reask", "--ask", f"{ref}:{ask_key}"],
            )
            self.assertEqual(rc_reask, 0, err_reask)
            new_ask_key = json.loads(out_reask)["key"]
            conf_md = root / "confirm_hsync.md"
            conf_md.write_text(
                f"---\ndecision: 同意\ndelegate_merge: true\nrefs:\n  - {new_ask_key}\ntargets:\n  {REPO}:\n    base_branch: main\n    head: {h_sync}\n---\n同意合并同步后的新 head\n",
                encoding="utf-8",
            )
            rc_conf, _, err_conf = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["record", "confirm", "--issue", ref, "--key", f"confirm:{new_ask_key}", "--file", str(conf_md)],
            )
            self.assertEqual(rc_conf, 0, err_conf)

            rc_ci_pend, out_ci_pend, err_ci_pend = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_ci_pend, 3, err_ci_pend)
            self.assertEqual(json.loads(out_ci_pend)["status"], "等待CI")

            # 4) Turn CI green on H_sync -> execute controlled mainline Squash merge!
            forge.refresh()
            for p in forge.data["repos"][REPO]["extra_prs"]:
                if p.get("pr") == ml_pr_id:
                    p["required_ci"] = {"ci": "pass"}
            forge.save()

            rc_m, out_m, err_m = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_m, 0, err_m)
            payload_m = json.loads(out_m)
            self.assertTrue(payload_m["merged"])
            self.assertEqual(payload_m["head"], h_sync)

            # Verify non-deleted baseline keeps expected_baseline_tip == stage_baseline_tip (S1) for unmodified indep_checker!
            forge.refresh()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                hyd_post = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            ev = hyd_post["mainline_evidence"][REPO]
            self.assertFalse(ev["baseline_deleted"])
            self.assertEqual(ev["stage_baseline_tip"], s1)
            self.assertEqual(ev["expected_baseline_tip"], s1)
            self.assertEqual(ev["baseline_tip"], h_sync)
            self.assertTrue(hyd_post["mainline_status"]["verified"], hyd_post["mainline_status"])

            # 5) Close issue & audit with UNMODIFIED gate/checker/indep_checker.py!
            rc_cls, _, err_cls = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["close", "--issue", ref, "--result", "完成", "--reason", "已合入主干", "--all-steps"],
            )
            self.assertEqual(rc_cls, 0, err_cls)

            forge.refresh()
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                hyd_closed = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=True)
            audit_store = json.loads(store_path.read_text(encoding="utf-8"))
            audit_store["repos"][REPO]["issues"][str(hyd_closed["number"])] = hyd_closed
            indep_checker.check_final_state(
                audit_store,
                home,
                OWNER,
                issue_filter=ref,
                step="te8-behind-close",
                require_mainline_evidence=True,
            )

    def test_te8_github_and_gitlab_adapter_merge_state_and_update_branch(self) -> None:
        head_sha = _sha("gh-pr-head")
        new_head = _sha("gh-pr-hsync")
        main_tip = _sha("gh-main-tip")

        # 1) GitHub: dirty -> conflict, behind -> behind, blocked+behind_by>0 -> behind,
        #    mergeable=None+blocked -> unknown, pre-write guards, 202 pending vs confirmed 2-parent new_head
        gh_calls: list[tuple[str, str, Any]] = []
        pr_state: dict[str, Any] = {
            "mergeable": True,
            "mergeable_state": "blocked",
            "head": head_sha,
            "draft": False,
            "auto_merge": None,
            "queued_gql": None,
            "default_branch": "main",
            "update_behavior": "advance_two_parent",
        }
        commit_parents: dict[str, list[str]] = {
            new_head: [head_sha, main_tip],
        }

        def _gh_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            method, ep, body = _parse_api_cmd(cmd, kwargs.get("input"))
            gh_calls.append((method, ep, body))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"login": OWNER}), stderr=b"")
            if method == "GET" and ep == f"repos/{REPO}":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"default_branch": pr_state["default_branch"]}), stderr=b""
                )
            if method == "POST" and ep == "graphql":
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp("HTTP/2.0 200 OK", {"data": {"repository": {"pr_30": {"mergeQueueEntry": pr_state["queued_gql"]}}}}),
                    stderr=b"",
                )
            if method == "GET" and ep == f"repos/{REPO}/pulls/30":
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp(
                        "HTTP/2.0 200 OK",
                        {
                            "number": 30,
                            "state": "open",
                            "merged": False,
                            "draft": pr_state["draft"],
                            "auto_merge": pr_state["auto_merge"],
                            "mergeable": pr_state["mergeable"],
                            "mergeable_state": pr_state["mergeable_state"],
                            "head": {"sha": pr_state["head"], "ref": "loop/org+app-1", "repo": {"full_name": REPO}},
                            "base": {"sha": _sha("base"), "ref": "main", "repo": {"full_name": REPO}},
                            "title": "Mainline",
                            "body": f"Loop: {REPO}#1",
                        },
                    ),
                    stderr=b"",
                )
            if method == "GET" and ep.startswith(f"repos/{REPO}/compare/main..."):
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "diverged", "ahead_by": 1, "behind_by": 2}), stderr=b""
                )
            if method == "GET" and ep.startswith(f"repos/{REPO}/commits/"):
                csha = ep.rsplit("/", 1)[1]
                ps = commit_parents.get(csha)
                if ps is None:
                    return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_resp("HTTP/2.0 404 Not Found", {"message": "Not Found"}), stderr=b"")
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp("HTTP/2.0 200 OK", {"sha": csha, "parents": [{"sha": p} for p in ps]}),
                    stderr=b"",
                )
            if method == "PUT" and ep == f"repos/{REPO}/pulls/30/update-branch":
                self.assertEqual(body, {"expected_head_sha": head_sha})
                beh = pr_state["update_behavior"]
                if beh == "advance_two_parent":
                    pr_state["head"] = new_head
                    pr_state["mergeable_state"] = "clean"
                elif beh == "advance_foreign_single_parent":
                    foreign_sha = _sha("gh-foreign-push")
                    commit_parents[foreign_sha] = [head_sha]
                    pr_state["head"] = foreign_sha
                # "pending_202" leaves head unchanged across all polls
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_resp("HTTP/2.0 202 Accepted", {"message": "Updating pull request branch."}), stderr=b""
                )
            raise AssertionError(f"unexpected gh call: {method} {ep}")

        gh = GitHubForge(host="github.com", owner=OWNER, pinned_token="ghp_test", runner=_gh_runner, base_env={}, retry_sleep=lambda _: None)
        # blocked + mergeable=True + behind_by=2 -> behind
        pr_blk = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_blk is not None
        self.assertTrue(pr_blk["behind"])
        self.assertFalse(pr_blk["conflict"])
        self.assertEqual(pr_blk["merge_state"], "behind")

        # blocked + mergeable=None + behind_by=2 -> MUST stay unknown (never misclassified as behind!)
        pr_state["mergeable"], pr_state["mergeable_state"] = None, "blocked"
        pr_blk_unk = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_blk_unk is not None
        self.assertFalse(pr_blk_unk["behind"])
        self.assertEqual(pr_blk_unk["merge_state"], "unknown")

        # dirty -> conflict
        pr_state["mergeable"], pr_state["mergeable_state"] = False, "dirty"
        pr_cf = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_cf is not None
        self.assertTrue(pr_cf["conflict"])
        self.assertFalse(pr_cf["behind"])
        self.assertEqual(pr_cf["merge_state"], "conflict")

        # mergeable=None -> unknown, and update_mainline_pr_branch MUST NOT send PUT
        pr_state["mergeable"], pr_state["mergeable_state"] = None, "unknown"
        pr_unk = gh.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}#30")
        assert pr_unk is not None
        self.assertEqual(pr_unk["merge_state"], "unknown")
        gh_calls.clear()
        upd_unk = gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")
        self.assertFalse(upd_unk["updated"])
        self.assertFalse(upd_unk["accepted"])
        self.assertEqual(upd_unk["merge_state"], "unknown")
        self.assertEqual([c for c in gh_calls if c[0] == "PUT"], [])

        # Pre-write guards: draft, auto_merge, queued (via GraphQL), default_branch drift MUST all refuse with 0 PUTs
        for label, patch in (
            ("draft", {"mergeable": True, "mergeable_state": "behind", "draft": True}),
            ("auto_merge", {"mergeable": True, "mergeable_state": "behind", "auto_merge": {"merge_method": "squash"}}),
            ("queued", {"mergeable": True, "mergeable_state": "behind", "queued_gql": {"state": "QUEUED"}}),
            ("default_branch_drift", {"mergeable": True, "mergeable_state": "behind", "default_branch": "trunk"}),
        ):
            with self.subTest(guard=label):
                pr_state.update({"draft": False, "auto_merge": None, "queued_gql": None, "default_branch": "main", **patch})
                gh_calls.clear()
                with self.assertRaises(ForgeConflictError):
                    gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")
                self.assertEqual([c for c in gh_calls if c[0] == "PUT"], [])
        pr_state.update({"draft": False, "auto_merge": None, "queued_gql": None, "default_branch": "main"})

        # 202 Accepted where polls still show old head -> accepted=True, updated=False, new_head=""
        pr_state.update({"mergeable": True, "mergeable_state": "behind", "head": head_sha, "update_behavior": "pending_202"})
        upd_202 = gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")
        self.assertFalse(upd_202["updated"])
        self.assertTrue(upd_202["accepted"])
        self.assertEqual(upd_202["new_head"], "")

        # 202 Accepted where an unrelated single-parent commit appears -> ForgeConflictError!
        pr_state.update({"mergeable": True, "mergeable_state": "behind", "head": head_sha, "update_behavior": "advance_foreign_single_parent"})
        with self.assertRaises(ForgeConflictError):
            gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")

        # behind -> confirmed 2-parent sync commit [head_sha, main_tip] -> updated=True, new_head=new_head
        pr_state.update({"mergeable": True, "mergeable_state": "behind", "head": head_sha, "update_behavior": "advance_two_parent"})
        upd = gh.update_mainline_pr_branch(REPO, f"{REPO}#30", expected_head=head_sha, expected_base_branch="main")
        self.assertTrue(upd["updated"])
        self.assertTrue(upd["accepted"])
        self.assertEqual(upd["previous_head"], head_sha)
        self.assertEqual(upd["new_head"], new_head)
        self.assertEqual(upd["sync_parents"], [head_sha, main_tip])

        # 2) GitLab: single MR detail sends include_diverged_commits_count=true; checking -> unknown; update_mainline_pr_branch refuses /rebase!
        gl_calls: list[tuple[str, str]] = []
        gl_mr_state = {"has_conflicts": False, "detailed_merge_status": "mergeable", "merge_status": "can_be_merged", "diverged_commits_count": 3}

        def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            method, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
            gl_calls.append((method, ep))
            if method == "GET" and ep.startswith("projects/org%2Fapp/merge_requests/12"):
                self.assertIn("include_diverged_commits_count=true", ep)
                return subprocess.CompletedProcess(
                    list(cmd),
                    0,
                    stdout=_http_resp(
                        "HTTP/1.1 200 OK",
                        {
                            "iid": 12,
                            "state": "opened",
                            "sha": head_sha,
                            "source_branch": "loop/org+app-1",
                            "target_branch": "main",
                            "source_project_id": 7,
                            "target_project_id": 7,
                            "has_conflicts": gl_mr_state["has_conflicts"],
                            "detailed_merge_status": gl_mr_state["detailed_merge_status"],
                            "diverged_commits_count": gl_mr_state["diverged_commits_count"],
                            "merge_status": gl_mr_state["merge_status"],
                            "web_url": "https://gitlab.example.com/org/app/-/merge_requests/12",
                            "title": "Mainline MR",
                            "description": f"Loop: {REPO}#1",
                        },
                    ),
                    stderr=b"",
                )
            raise AssertionError(f"unexpected glab call: {method} {ep}")

        gl = GitLabForge(host="gitlab.example.com", owner=OWNER, pinned_token="glpat-test", runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
        gl_behind = gl.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12")
        assert gl_behind is not None
        self.assertTrue(gl_behind["behind"])
        self.assertFalse(gl_behind["conflict"])
        self.assertEqual(gl_behind["merge_state"], "behind")

        gl_mr_state.update({"merge_status": "checking", "detailed_merge_status": "checking", "diverged_commits_count": 3})
        gl_chk = gl.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12")
        assert gl_chk is not None
        self.assertFalse(gl_chk["behind"])
        self.assertEqual(gl_chk["merge_state"], "unknown")

        gl_mr_state.update({"has_conflicts": True, "detailed_merge_status": "conflict", "merge_status": "cannot_be_merged", "diverged_commits_count": 3})
        gl_cf = gl.get_pr(f"{REPO}#1", "mainline:org/app", repo=REPO, pr_id=f"{REPO}!12")
        assert gl_cf is not None
        self.assertTrue(gl_cf["conflict"])
        self.assertFalse(gl_cf["behind"])
        self.assertEqual(gl_cf["merge_state"], "conflict")

        gl_calls.clear()
        with self.assertRaises(ForgeError) as ctx_gl:
            gl.update_mainline_pr_branch(REPO, f"{REPO}!12", expected_head=head_sha, expected_base_branch="main")
        self.assertEqual(ctx_gl.exception.code, "unsupported_update_branch")
        self.assertEqual(gl_calls, [], "GitLab update_mainline_pr_branch must NEVER call /rebase or any remote API")

    def test_te9_conflict_refuses_blind_merge_and_fix_pr_upstream_ancestry_exemption_across_all_forges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            cfg_path = root / "config.json"
            cfg = {"owner": OWNER, "repos": [REPO], "repos_config": {REPO: {"allow_mainline_merge": True}}}
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            forge = FakeForge(store_path)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            anchor = _sha("te9-anchor")
            s1 = _sha("te9-s1")
            m1 = _sha("te9-m1-conflict")
            ref, baseline, ask_key, ml_pr_id = _seed_mainline_ready_issue(
                forge,
                wl,
                home,
                anchor=anchor,
                stage_landed=s1,
                default_head=m1,
                pr_behind=False,
                pr_conflict=True,
                conflict_files=["src/app.py"],
            )
            partner_dir = home / "roles" / "搭档"

            # 1) Both without and with --update-branch MUST fail-closed (rc=1) with merge_state="conflict", conflict_files & 3.修 guidance
            for extra in ([], ["--update-branch"]):
                rc_c, out_c, err_c = self._run_cli(
                    store_path, cfg_path, home, partner_dir,
                    ["merge", "--mainline", *extra, "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
                )
                self.assertEqual(rc_c, 1)
                payload_c = json.loads(out_c)
                self.assertEqual(payload_c["merge_state"], "conflict")
                self.assertEqual(payload_c["conflict_files"], ["src/app.py"])
                self.assertIn("3.修", payload_c["guidance"])
                self.assertIn("merge_state=conflict", err_c)

            # 1b) When platform omits conflict_files, output MUST expose empty list [] (never fabricate paths)
            forge.refresh()
            for p in forge.data["repos"][REPO]["extra_prs"]:
                if p.get("pr") == ml_pr_id:
                    p.pop("conflict_files", None)
            forge.save()
            rc_c2, out_c2, _ = self._run_cli(
                store_path, cfg_path, home, partner_dir,
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr_id],
            )
            self.assertEqual(rc_c2, 1)
            self.assertEqual(json.loads(out_c2)["conflict_files"], [])

            # 2) Simulate controlled 3.修-B1 conflict-resolution PR merged back into loop/* via `--merge-method merge`:
            #    graph: anchor -> S1 (PR #10), anchor -> M1 (on main), F1 (parents=[S1, M1]) -> V_fix (parents=[S1, F1], PR #15)
            f1 = _sha("te9-f1-resolve")
            v_fix = _sha("te9-v-fix-merge")
            forge.refresh()
            repo_obj = forge.data["repos"][REPO]
            repo_obj["ancestry"][f1] = [s1, m1]
            repo_obj["ancestry"][v_fix] = [s1, f1]
            repo_obj["branch_heads"][baseline] = v_fix
            repo_obj["baselines"][baseline]["tip"] = v_fix
            repo_obj["baselines"][baseline]["head"] = v_fix
            repo_obj["baselines"][baseline]["commits"] = [
                {"sha": s1, "merged_pr": f"{REPO}#10", "base_branch": baseline, "via_pr": True, "parents": [anchor]},
                {"sha": m1, "parents": [anchor]},
                {"sha": f1, "merged_pr": f"{REPO}#15", "base_branch": baseline, "via_pr": True, "parents": [s1, m1]},
                {"sha": v_fix, "merged_pr": f"{REPO}#15", "base_branch": baseline, "via_pr": True, "parents": [s1, f1]},
            ]
            forge.save()

            # FakeForge baseline integrity + full reconcile_issue MUST pass (M1 exempted via verified fix PR V_fix + default_branch ancestry)
            bl_ok = forge.inspect_baseline_integrity(
                REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            self.assertEqual(bl_ok["status"], "ok", bl_ok)
            self.assertEqual(bl_ok["unlinked_commits"], [])
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                iss_fix = hydrate_issue_prs(forge, forge.get_issue(ref), OWNER, write_log=wl, force_mainline_check=False)
                rec_fix = reconcile_issue(iss_fix, OWNER, write_log=wl, forge=forge, config=cfg)
            self.assertTrue(rec_fix.ok, f"reconcile_issue failed after 3.修 dual-parent merge: {rec_fix.mismatches}")

            # Injecting an unlinked private push X (NOT on main) as an ancestor of V_fix MUST still be rejected!
            x_priv = _sha("te9-private-push")
            repo_obj["ancestry"][x_priv] = [s1]
            repo_obj["ancestry"][f1] = [x_priv, m1]
            repo_obj["baselines"][baseline]["commits"].insert(1, {"sha": x_priv, "parents": [s1]})
            forge.save()
            bl_bad = forge.inspect_baseline_integrity(
                REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            self.assertEqual(bl_bad["status"], "mismatch", bl_bad)
            self.assertTrue(any(u["sha"] == x_priv for u in bl_bad["unlinked_commits"]), bl_bad)

        # 3) Symmetric GitHub & GitLab probe verification for 3.修 upstream ancestor exemption + private-push rejection
        self._assert_github_fix_pr_exemption_and_private_push_rejection()
        self._assert_gitlab_fix_mr_exemption_and_private_push_rejection()

    def _assert_github_fix_pr_exemption_and_private_push_rejection(self) -> None:
        anchor = _sha("gh-fix-anchor")
        s1 = _sha("gh-fix-s1")
        m1 = _sha("gh-fix-m1")
        v_fix = _sha("gh-fix-v")
        x_priv = _sha("gh-fix-x-priv")
        baseline = "loop/org+app-9"

        for inject_priv in (False, True):
            commits = [
                {"sha": s1, "parents": [{"sha": anchor}]},
                {"sha": m1, "parents": [{"sha": anchor}]},
                {"sha": v_fix, "parents": [{"sha": x_priv if inject_priv else s1}, {"sha": m1}]},
            ]
            if inject_priv:
                commits.insert(1, {"sha": x_priv, "parents": [{"sha": s1}]})

            enc_bl = quote(baseline, safe="")

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                if ep == f"repos/{REPO}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"default_branch": "main"}), stderr=b"")
                if ep == f"repos/{REPO}/branches/{enc_bl}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"commit": {"sha": v_fix}}), stderr=b"")
                if ep == f"repos/{REPO}/compare/{anchor}...{enc_bl}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "ahead", "total_commits": len(commits), "commits": commits}), stderr=b""
                    )
                if ep.startswith(f"repos/{REPO}/commits/") and "/pulls" in ep:
                    sha = ep.split("/commits/", 1)[1].split("/pulls", 1)[0]
                    if sha in {s1, v_fix}:
                        pr_list = [
                            {
                                "number": 10 if sha == s1 else 15,
                                "merged_at": "2026-01-01T00:10:00Z",
                                "base": {"ref": baseline, "repo": {"full_name": REPO}},
                                "head": {"ref": "loopwork/org+app-9-3.1-r1", "repo": {"full_name": REPO}},
                            }
                        ]
                    else:
                        pr_list = []
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", pr_list), stderr=b"")
                if ep.startswith(f"repos/{REPO}/compare/main..."):
                    target_sha = ep.split("...", 1)[1]
                    if target_sha in {anchor, m1}:
                        payload = {"status": "identical" if target_sha == m1 else "behind", "ahead_by": 0, "total_commits": 0, "commits": []}
                    else:
                        payload = {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": target_sha}]}
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", payload), stderr=b"")
                raise AssertionError(f"unexpected gh baseline call: {ep}")

            client = CliHttpClient("github", "github.com", pinned_token="ghp_x", runner=_runner, base_env={}, retry_sleep=lambda _: None)
            res = inspect_github_baseline_integrity(
                client, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            if not inject_priv:
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["unlinked_commits"], [])
            else:
                self.assertEqual(res["status"], "mismatch", res)
                self.assertTrue(any(u["sha"] == x_priv for u in res["unlinked_commits"]), res)

    def _assert_gitlab_fix_mr_exemption_and_private_push_rejection(self) -> None:
        anchor = _sha("gl-fix-anchor")
        s1 = _sha("gl-fix-s1")
        m1 = _sha("gl-fix-m1")
        v_fix = _sha("gl-fix-v")
        x_priv = _sha("gl-fix-x-priv")
        baseline = "loop/org+app-9"
        enc = "org%2Fapp"
        enc_bl = quote(baseline, safe="")

        for inject_priv in (False, True):
            commits = [
                {"id": s1, "parent_ids": [anchor]},
                {"id": m1, "parent_ids": [anchor]},
                {"id": v_fix, "parent_ids": [x_priv if inject_priv else s1, m1]},
            ]
            if inject_priv:
                commits.insert(1, {"id": x_priv, "parent_ids": [s1]})

            def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                if ep == f"projects/{enc}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"id": 7, "default_branch": "main"}), stderr=b"")
                if ep == f"projects/{enc}/repository/branches/{enc_bl}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commit": {"id": v_fix}}), stderr=b"")
                if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_bl}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commit": {"id": v_fix}, "commits": commits}), stderr=b""
                    )
                if ep == f"projects/{enc}/repository/compare?from={enc_bl}&to={anchor}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"commits": []}), stderr=b""
                    )
                if ep.startswith(f"projects/{enc}/repository/commits/") and "/merge_requests" in ep:
                    sha = ep.split("/commits/", 1)[1].split("/merge_requests", 1)[0]
                    if sha in {s1, v_fix}:
                        mr_list = [
                            {
                                "iid": 10 if sha == s1 else 15,
                                "state": "merged",
                                "target_branch": baseline,
                                "source_project_id": 7,
                                "target_project_id": 7,
                            }
                        ]
                    else:
                        mr_list = []
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", mr_list), stderr=b"")
                if ep.startswith(f"projects/{enc}/merge_requests?state=merged&target_branch="):
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", []), stderr=b"")
                if ep.startswith(f"projects/{enc}/repository/compare?from=main&to="):
                    target_sha = ep.split("&to=", 1)[1]
                    if target_sha in {anchor, m1}:
                        payload = {"commits": []}
                    else:
                        payload = {"commits": [{"id": target_sha}]}
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", payload), stderr=b"")
                if ep.startswith(f"projects/{enc}/repository/commits/"):
                    sha = ep.rsplit("/", 1)[1]
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"id": sha}), stderr=b"")
                raise AssertionError(f"unexpected gl baseline call: {ep}")

            client = CliHttpClient("gitlab", "gitlab.example.com", pinned_token="glpat-x", runner=_runner, base_env={}, retry_sleep=lambda _: None)
            res = inspect_gitlab_baseline_integrity(
                client, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_fix), require_anchor=True
            )
            if not inject_priv:
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["unlinked_commits"], [])
            else:
                self.assertEqual(res["status"], "mismatch", res)
                self.assertTrue(any(u["sha"] == x_priv for u in res["unlinked_commits"]), res)

    def test_r1_adapter_final_get_race_blocks_behind_and_unknown_before_put(self) -> None:
        """If default branch advances between command re-read and adapter final GET, both GitHub & GitLab MUST NOT send PUT merge."""
        head_sha = _sha("race-head")

        # 1) GitHub final GET returns behind / blocked+behind / unknown -> 0 PUTs
        for label, gh_m, gh_ms, exp_state in (
            ("gh_behind", True, "behind", "behind"),
            ("gh_blocked_behind", True, "blocked", "behind"),
            ("gh_unknown", None, "unknown", "unknown"),
        ):
            with self.subTest(case=label):
                gh_puts: list[str] = []

                def _gh_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    method, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                    if method == "PUT":
                        gh_puts.append(ep)
                    if method == "GET" and ep == "user":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"login": OWNER}), stderr=b"")
                    if method == "GET" and ep == f"repos/{REPO}":
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"default_branch": "main", "allow_squash_merge": True}), stderr=b""
                        )
                    if method == "GET" and ep == f"repos/{REPO}/issues/1":
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"number": 1, "title": "T", "body": "", "state": "open", "assignees": [{"login": OWNER}], "labels": [{"name": "loop"}]}), stderr=b""
                        )
                    if method == "GET" and ep.startswith(f"repos/{REPO}/issues/1/comments"):
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", []), stderr=b"")
                    if method == "GET" and ep == f"repos/{REPO}/pulls/30":
                        return subprocess.CompletedProcess(
                            list(cmd),
                            0,
                            stdout=_http_resp(
                                "HTTP/2.0 200 OK",
                                {
                                    "number": 30,
                                    "state": "open",
                                    "merged": False,
                                    "draft": False,
                                    "mergeable": gh_m,
                                    "mergeable_state": gh_ms,
                                    "head": {"sha": head_sha, "ref": "loop/org+app-1", "repo": {"full_name": REPO}},
                                    "base": {"sha": _sha("b"), "ref": "main", "repo": {"full_name": REPO}},
                                    "title": "Mainline",
                                    "body": f"Loop: {REPO}#1",
                                },
                                headers={"Date": "Fri, 01 Jan 2027 00:00:10 GMT"},
                            ),
                            stderr=b"",
                        )
                    if method == "GET" and ep.startswith(f"repos/{REPO}/compare/main..."):
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "diverged", "ahead_by": 1, "behind_by": 1}), stderr=b""
                        )
                    raise AssertionError(f"unexpected gh call: {method} {ep}")

                gh = GitHubForge(host="github.com", owner=OWNER, pinned_token="ghp_race", runner=_gh_runner, base_env={}, retry_sleep=lambda _: None)
                mres = gh.merge_mainline_pr(f"{REPO}#1", repo=REPO, pr_id=f"{REPO}#30", expected_head=head_sha, expected_base_branch="main", merge_method="squash")
                self.assertFalse(mres.merged)
                self.assertEqual(mres.merge_state, exp_state)
                self.assertEqual(gh_puts, [], f"{label} must send ZERO PUT merge requests")

        # 2) GitLab final GET returns diverged_commits_count=1 / need_rebase / checking -> 0 PUTs
        for label, gl_div, gl_dms, gl_ms, exp_state in (
            ("gl_diverged", 1, "mergeable", "can_be_merged", "behind"),
            ("gl_need_rebase", 0, "need_rebase", "can_be_merged", "behind"),
            ("gl_checking", 1, "checking", "checking", "unknown"),
        ):
            with self.subTest(case=label):
                gl_puts: list[str] = []

                def _gl_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    method, ep, _ = _parse_api_cmd(cmd, kwargs.get("input"))
                    if method == "PUT":
                        gl_puts.append(ep)
                    if method == "GET" and ep == "user":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"username": OWNER}), stderr=b"")
                    if method == "GET" and ep == "version":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"version": "16.3.0"}), stderr=b"")
                    if method == "GET" and ep == "projects/org%2Fapp":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"id": 7, "default_branch": "main"}), stderr=b"")
                    if method == "GET" and ep == "projects/org%2Fapp/issues/1":
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", {"iid": 1, "title": "T", "description": "", "state": "opened", "assignees": [{"username": OWNER}], "labels": ["loop"]}), stderr=b""
                        )
                    if method == "GET" and ep.startswith("projects/org%2Fapp/issues/1/notes"):
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/1.1 200 OK", []), stderr=b"")
                    if method == "GET" and ep.split("?", 1)[0] == "projects/org%2Fapp/merge_requests/12":
                        return subprocess.CompletedProcess(
                            list(cmd),
                            0,
                            stdout=_http_resp(
                                "HTTP/1.1 200 OK",
                                {
                                    "iid": 12,
                                    "state": "opened",
                                    "sha": head_sha,
                                    "source_branch": "loop/org+app-1",
                                    "target_branch": "main",
                                    "source_project_id": 7,
                                    "target_project_id": 7,
                                    "has_conflicts": False,
                                    "detailed_merge_status": gl_dms,
                                    "merge_status": gl_ms,
                                    "diverged_commits_count": gl_div,
                                    "web_url": "https://gitlab.example.com/org/app/-/merge_requests/12",
                                    "title": "Mainline MR",
                                    "description": f"Loop: {REPO}#1",
                                },
                                headers={"Date": "Fri, 01 Jan 2027 00:00:10 GMT"},
                            ),
                            stderr=b"",
                        )
                    raise AssertionError(f"unexpected gl call: {method} {ep}")

                gl = GitLabForge(host="gitlab.example.com", owner=OWNER, pinned_token="glpat-race", runner=_gl_runner, base_env={}, retry_sleep=lambda _: None)
                mres = gl.merge_mainline_pr(f"{REPO}#1", repo=REPO, pr_id=f"{REPO}!12", expected_head=head_sha, expected_base_branch="main", merge_method="squash")
                self.assertFalse(mres.merged)
                self.assertEqual(mres.merge_state, exp_state)
                self.assertEqual(gl_puts, [], f"{label} must send ZERO PUT merge requests")

        # 3) Command layer: 202 Accepted without observed new_head emits `同步已受理待回读` (updated_branch=False, rc=3),
        #    and adapter final-GET behind race clears pending and emits structured guidance preserving `--merge-method`.
        from xxn_lite_loop.commands_merge import cmd_merge
        from xxn_lite_loop.forge_merge import make_merge_result
        from xxn_lite_loop.loop import build_parser
        from xxn_lite_loop.pr_hydration import MergePendingStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            (home / "roles" / "搭档").mkdir(parents=True, exist_ok=True)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            ff = FakeForge(root / "ff.json")
            ref, _, _, ml_pr = _seed_mainline_ready_issue(
                ff, wl, home, anchor=_sha("cmd-a"), stage_landed=_sha("cmd-s1"), default_head=_sha("cmd-m1"), pr_behind=True,
            )
            cfg = {"owner": OWNER, "repos": [REPO], "repos_config": {REPO: {"allow_mainline_merge": True}}}
            parser = build_parser()
            prev_cwd = os.getcwd()
            os.chdir(home / "roles" / "搭档")
            try:
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                    with mock.patch.object(
                        ff,
                        "update_mainline_pr_branch",
                        return_value={"updated": False, "accepted": True, "merge_state": "behind", "new_head": "", "message": "HTTP 202 pending"},
                    ):
                        buf_202 = io.StringIO()
                        with redirect_stdout(buf_202):
                            rc_202 = cmd_merge(
                                parser.parse_args(["merge", "--mainline", "--update-branch", "--issue", ref, "--repo", REPO, "--pr", ml_pr, "--merge-method", "squash"]),
                                ff, cfg, write_log=wl,
                            )
                    self.assertEqual(rc_202, 3)
                    p202 = json.loads(buf_202.getvalue())
                    self.assertEqual(p202["status"], "同步已受理待回读")
                    self.assertFalse(p202["updated_branch"])
                    self.assertTrue(p202["accepted"])
                    self.assertEqual(p202["new_head"], "")
                    self.assertIn("--merge-method squash", p202["recovery_cmd"])

                    # Flip PR clean for command re-read, simulate adapter final GET returning behind -> pending cleared & guidance emitted
                    ff.refresh()
                    for entry in ff.data["repos"][REPO]["extra_prs"]:
                        if entry.get("pr") == ml_pr:
                            entry["behind"] = False
                            entry["merge_state"] = "clean"
                    ff.save()
                    with mock.patch.object(
                        ff,
                        "merge_mainline_pr",
                        return_value=make_merge_result("failed", pr_id=ml_pr, repo=REPO, head=_sha("cmd-s1"), base_branch="main", detail="race behind", merge_state="behind"),
                    ):
                        buf_race = io.StringIO()
                        with redirect_stdout(buf_race), self.assertRaises(ValidationError):
                            cmd_merge(
                                parser.parse_args(["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", ml_pr, "--merge-method", "squash"]),
                                ff, cfg, write_log=wl,
                            )
                    prace = json.loads(buf_race.getvalue())
                    self.assertEqual(prace["status"], "主干落后需同步")
                    self.assertIn("--merge-method squash", prace["update_branch_cmd"])
                    self.assertIsNone(MergePendingStore().load(ref, f"mainline:{REPO}"))
            finally:
                os.chdir(prev_cwd)

    def test_r1_behind_guidance_and_update_branch_preserve_merge_method_squash_on_github(self) -> None:
        """Generated update_branch_cmd and recovery_cmd MUST preserve `--merge-method squash` so real GitHub PUT uses squash."""
        import argparse
        import shlex
        from xxn_lite_loop.commands_merge import cmd_merge
        from xxn_lite_loop.loop import build_parser

        anchor = _sha("mm-anchor")
        s1 = _sha("mm-s1")
        m1 = _sha("mm-m1-main")
        h_sync = _sha("mm-h-sync")
        landed = _sha("mm-landed")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            for role in ("搭档", "调度"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            # Seed comments via FakeForge into a clean list we serve from our mock GitHub server
            seed_forge = FakeForge(root / "seed.json")
            ref, baseline, ask_key, _ = _seed_mainline_ready_issue(
                seed_forge, wl, home, anchor=anchor, stage_landed=s1, default_head=m1, pr_behind=True,
            )
            enc_bl = quote(baseline, safe="")
            seed_issue = seed_forge.get_issue(ref)
            gh_comments = [
                {"id": c["id"], "body": c["body"], "user": {"login": c["author"]}, "created_at": c["created_at"]}
                for c in seed_issue["comments"]
            ]

            state: dict[str, Any] = {
                "pr_head": s1,
                "pr_mergeable": True,
                "pr_mergeable_state": "behind",
                "pr_merged": False,
                "pr_merged_at": None,
                "pr_merge_commit_sha": None,
                "merge_put_bodies": [],
                "next_cid": 900,
            }

            def _gh_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                method, ep, body = _parse_api_cmd(cmd, kwargs.get("input"))
                if method == "GET" and ep == "user":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"login": OWNER}), stderr=b"")
                if method == "GET" and ep == f"repos/{REPO}":
                    # Repo allows BOTH merge and squash (and repos_config does NOT lock merge_method)
                    return subprocess.CompletedProcess(
                        list(cmd),
                        0,
                        stdout=_http_resp("HTTP/2.0 200 OK", {"default_branch": "main", "allow_merge_commit": True, "allow_squash_merge": True}),
                        stderr=b"",
                    )
                if method == "GET" and ep == f"repos/{REPO}/issues/1":
                    return subprocess.CompletedProcess(
                        list(cmd),
                        0,
                        stdout=_http_resp(
                            "HTTP/2.0 200 OK",
                            {
                                "number": 1,
                                "title": seed_issue["title"],
                                "body": seed_issue["body"],
                                "state": "open",
                                "assignees": [{"login": OWNER}],
                                "labels": [{"name": lb} for lb in seed_issue["labels"]],
                            },
                        ),
                        stderr=b"",
                    )
                if method == "GET" and ep.startswith(f"repos/{REPO}/issues/1/comments"):
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", gh_comments), stderr=b"")
                if method == "POST" and ep == f"repos/{REPO}/issues/1/comments":
                    state["next_cid"] += 1
                    cid = state["next_cid"]
                    rec = {"id": cid, "body": body["body"], "user": {"login": OWNER}, "created_at": "2026-01-01T01:00:00Z"}
                    gh_comments.append(rec)
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 201 Created", rec), stderr=b"")
                if method == "POST" and ep == "graphql":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"data": {"repository": {"pr_30": {"mergeQueueEntry": None}}}}), stderr=b""
                    )
                if method == "GET" and ep == f"repos/{REPO}/pulls/10":
                    return subprocess.CompletedProcess(
                        list(cmd),
                        0,
                        stdout=_http_resp(
                            "HTTP/2.0 200 OK",
                            {
                                "number": 10,
                                "state": "closed",
                                "merged": True,
                                "merged_at": "2026-01-01T00:08:00Z",
                                "merge_commit_sha": s1,
                                "head": {"sha": s1, "ref": "loopwork/org+app-1-3.1-r1", "repo": {"full_name": REPO}},
                                "base": {"sha": anchor, "ref": baseline, "repo": {"full_name": REPO}},
                            },
                        ),
                        stderr=b"",
                    )
                if method == "GET" and ep == f"repos/{REPO}/pulls/30":
                    return subprocess.CompletedProcess(
                        list(cmd),
                        0,
                        stdout=_http_resp(
                            "HTTP/2.0 200 OK",
                            {
                                "number": 30,
                                "state": "closed" if state["pr_merged"] else "open",
                                "merged": state["pr_merged"],
                                "merged_at": state["pr_merged_at"],
                                "merge_commit_sha": state["pr_merge_commit_sha"],
                                "draft": False,
                                "mergeable": state["pr_mergeable"],
                                "mergeable_state": state["pr_mergeable_state"],
                                "head": {"sha": state["pr_head"], "ref": baseline, "repo": {"full_name": REPO}},
                                "base": {"sha": m1, "ref": "main", "repo": {"full_name": REPO}},
                                "title": f"[Loop] 合并主分支：{seed_issue['title']} ({ref})",
                                "body": f"Loop: {ref}",
                            },
                            headers={"Date": "Fri, 01 Jan 2027 00:00:10 GMT"},
                        ),
                        stderr=b"",
                    )
                if method == "GET" and ep.startswith(f"repos/{REPO}/pulls?"):
                    if "state=open" in ep and not state["pr_merged"]:
                        items = [
                            {
                                "number": 30,
                                "state": "open",
                                "merged": False,
                                "draft": False,
                                "mergeable": state["pr_mergeable"],
                                "mergeable_state": state["pr_mergeable_state"],
                                "head": {"sha": state["pr_head"], "ref": baseline, "repo": {"full_name": REPO}},
                                "base": {"sha": m1, "ref": "main", "repo": {"full_name": REPO}},
                                "title": f"[Loop] 合并主分支：{seed_issue['title']} ({ref})",
                                "body": f"Loop: {ref}",
                            }
                        ]
                    elif "state=closed" in ep or "state=all" in ep:
                        items = [
                            {
                                "number": 10,
                                "state": "closed",
                                "merged": True,
                                "merged_at": "2026-01-01T00:08:00Z",
                                "merge_commit_sha": s1,
                                "head": {"sha": s1, "ref": "loopwork/org+app-1-3.1-r1", "repo": {"full_name": REPO}},
                                "base": {"sha": anchor, "ref": baseline, "repo": {"full_name": REPO}},
                            }
                        ]
                    else:
                        items = []
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", items), stderr=b"")
                if method == "GET" and ep == f"repos/{REPO}/branches/{enc_bl}":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"commit": {"sha": state["pr_head"]}, "protected": False}), stderr=b"")
                if method == "GET" and ep == f"repos/{REPO}/branches/main":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"commit": {"sha": m1}, "protected": False}), stderr=b"")
                if method == "GET" and ep == f"repos/{REPO}/rules/branches/main":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", []), stderr=b"")
                if method == "GET" and ep.startswith(f"repos/{REPO}/commits/{h_sync}/check-runs"):
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"check_runs": [{"name": "CI", "status": "completed", "conclusion": "success", "head_sha": h_sync}]}), stderr=b""
                    )
                if method == "GET" and ep.startswith(f"repos/{REPO}/commits/{h_sync}/statuses"):
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", []), stderr=b"")
                if method == "GET" and ep == f"repos/{REPO}/commits/{h_sync}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"sha": h_sync, "parents": [{"sha": s1}, {"sha": m1}]}), stderr=b""
                    )
                if method == "PUT" and ep == f"repos/{REPO}/pulls/30/update-branch":
                    state["pr_head"] = h_sync
                    state["pr_mergeable_state"] = "clean"
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 202 Accepted", {"message": "Updating pull request branch."}), stderr=b""
                    )
                if method == "PUT" and ep == f"repos/{REPO}/pulls/30/merge":
                    state["merge_put_bodies"].append(body)
                    state["pr_merged"] = True
                    state["pr_merged_at"] = "2027-01-01T00:00:12Z"
                    state["pr_merge_commit_sha"] = landed
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"merged": True, "sha": landed, "message": "Pull Request successfully merged"}), stderr=b""
                    )
                if method == "GET" and ep == f"repos/{REPO}/compare/{anchor}...{enc_bl}":
                    commits = [{"sha": s1, "parents": [{"sha": anchor}]}]
                    if state["pr_head"] == h_sync:
                        commits.extend([{"sha": m1, "parents": [{"sha": anchor}]}, {"sha": h_sync, "parents": [{"sha": s1}, {"sha": m1}]}])
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"status": "ahead", "total_commits": len(commits), "commits": commits}), stderr=b""
                    )
                if method == "GET" and ep.startswith(f"repos/{REPO}/commits/") and "/pulls" in ep:
                    csha = ep.split("/commits/", 1)[1].split("/pulls", 1)[0]
                    pr_list = (
                        [{"number": 10, "merged_at": "2026-01-01T00:08:00Z", "base": {"ref": baseline, "repo": {"full_name": REPO}}, "head": {"ref": "loopwork/org+app-1-3.1-r1", "repo": {"full_name": REPO}}}]
                        if csha == s1
                        else []
                    )
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", pr_list), stderr=b"")
                if method == "GET" and ep.startswith(f"repos/{REPO}/compare/main..."):
                    tsha = ep.split("...", 1)[1]
                    if tsha == m1:
                        payload = {"status": "identical", "ahead_by": 0, "total_commits": 0, "commits": []}
                    elif tsha == anchor:
                        payload = {"status": "behind", "ahead_by": 0, "total_commits": 0, "commits": []}
                    else:
                        payload = {"status": "diverged", "ahead_by": 1, "total_commits": 1, "commits": [{"sha": tsha}]}
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", payload), stderr=b"")
                if method == "GET" and ep.startswith(f"repos/{REPO}/compare/"):
                    spec = ep.split("/compare/", 1)[1].split("?", 1)[0]
                    if spec == f"{s1}...{m1}":
                        payload = {"status": "diverged", "total_commits": 1, "commits": [{"sha": m1}], "merge_base_commit": {"sha": anchor}, "files": []}
                    elif spec == f"{m1}...{s1}":
                        payload = {"status": "diverged", "total_commits": 1, "commits": [{"sha": s1}], "merge_base_commit": {"sha": anchor}, "files": []}
                    elif spec == f"{s1}...{h_sync}":
                        payload = {"status": "ahead", "total_commits": 1, "commits": [{"sha": h_sync}], "merge_base_commit": {"sha": s1}, "files": []}
                    elif spec == f"{m1}...{h_sync}":
                        payload = {"status": "ahead", "total_commits": 1, "commits": [{"sha": h_sync}], "merge_base_commit": {"sha": m1}, "files": []}
                    else:
                        payload = {"status": "ahead", "total_commits": 1, "commits": [{"sha": h_sync}], "merge_base_commit": {"sha": anchor}, "files": []}
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", payload), stderr=b""
                    )
                if method == "PATCH" and ep == f"repos/{REPO}/issues/1":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"number": 1, "title": seed_issue["title"], "body": body.get("body", ""), "state": "open", "assignees": [{"login": OWNER}], "labels": []}), stderr=b""
                    )
                if method == "POST" and ep == f"repos/{REPO}/issues/1/labels":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", [{"name": lb} for lb in (body or {}).get("labels", [])]), stderr=b""
                    )
                if method == "DELETE" and ep.startswith(f"repos/{REPO}/issues/1/labels/"):
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 204 No Content", None), stderr=b""
                    )
                if method == "PATCH" and ep.startswith(f"repos/{REPO}/issues/comments/"):
                    cid = int(ep.rsplit("/", 1)[1])
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_resp("HTTP/2.0 200 OK", {"id": cid, "body": (body or {}).get("body", ""), "user": {"login": OWNER}, "created_at": "2026-01-01T01:00:00Z"}), stderr=b""
                    )
                raise AssertionError(f"unexpected gh call: {method} {ep}")

            gh = GitHubForge(host="github.com", owner=OWNER, pinned_token="ghp_sq", runner=_gh_runner, base_env={}, retry_sleep=lambda _: None)
            cfg = {"owner": OWNER, "repos": [REPO], "repos_config": {REPO: {"allow_mainline_merge": True}}}
            parser = build_parser()
            prev_cwd = os.getcwd()
            os.chdir(home / "roles" / "搭档")
            try:
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                    # Step 1: initial merge --mainline --merge-method squash hits behind -> update_branch_cmd preserves --merge-method squash!
                    buf1 = io.StringIO()
                    with redirect_stdout(buf1), self.assertRaises(ValidationError):
                        cmd_merge(
                            parser.parse_args(["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", f"{REPO}#30", "--merge-method", "squash"]),
                            gh, cfg, write_log=wl,
                        )
                    p1 = json.loads(buf1.getvalue())
                    upd_cmd = p1["update_branch_cmd"]
                    self.assertIn("--merge-method squash", upd_cmd)

                    # Step 2: execute generated update_branch_cmd verbatim -> recovery_cmd preserves --merge-method squash!
                    buf2 = io.StringIO()
                    upd_argv = shlex.split(upd_cmd)[1:]  # strip leading "loop"
                    with redirect_stdout(buf2):
                        rc2 = cmd_merge(parser.parse_args(upd_argv), gh, cfg, write_log=wl)
                    self.assertEqual(rc2, 3)
                    p2 = json.loads(buf2.getvalue())
                    self.assertTrue(p2["updated_branch"])
                    self.assertEqual(p2["new_head"], h_sync)
                    rec_cmd = p2["recovery_cmd"]
                    self.assertIn("--merge-method squash", rec_cmd)

                    # Step 3: execute generated reask_cmd verbatim & confirm new head h_sync
                    from xxn_lite_loop.commands_partner import cmd_reask

                    reask_buf = io.StringIO()
                    reask_argv = shlex.split(p2["reask_cmd"])[1:]
                    with redirect_stdout(reask_buf):
                        rc_rk = cmd_reask(parser.parse_args(reask_argv), gh, cfg, write_log=wl)
                    self.assertEqual(rc_rk, 0)
                    ask2_key = json.loads(reask_buf.getvalue())["key"]
                    cf2_rec = {
                        "v": 1,
                        "key": f"confirm:{ask2_key}",
                        "kind": "confirm",
                        "by": "用户",
                        "stage": "5",
                        "attempt": 1,
                        "refs": [ask2_key],
                        "at": "2026-01-01T00:16:00Z",
                        "decision": "同意",
                        "delegate_merge": True,
                        "targets": {REPO: {"base_branch": "main", "head": h_sync}},
                    }
                    c_cf = gh.add_comment(
                        ref,
                        render_record_comment("Mainline Loop Demo", cf2_rec, "批准"),
                        author=OWNER,
                    )
                    wl.append(ref, c_cf, cf2_rec)

                    # Step 4: execute generated recovery_cmd verbatim -> real GitHub PUT body MUST use merge_method="squash"!
                    buf4 = io.StringIO()
                    rec_argv = shlex.split(rec_cmd)[1:]
                    with redirect_stdout(buf4):
                        rc4 = cmd_merge(parser.parse_args(rec_argv), gh, cfg, write_log=wl)
                    self.assertEqual(rc4, 0)
                    self.assertEqual(len(state["merge_put_bodies"]), 1)
                    self.assertEqual(state["merge_put_bodies"][0]["merge_method"], "squash")
            finally:
                os.chdir(prev_cwd)

    def test_r1_fake_baseline_integrity_rejects_fork_and_cross_repo_fix_pr_witness(self) -> None:
        """FakeForge 3.修 ancestor exemption must NEVER accept fork or cross-repo PRs as verified same-repo witnesses."""
        from xxn_lite_loop.baseline_probe import inspect_fake_baseline_integrity

        anchor = _sha("fk-anchor")
        s1 = _sha("fk-s1")
        u_main = _sha("fk-u-main")
        f_fix = _sha("fk-f-fix")
        v_merge = _sha("fk-v-merge")
        baseline = "loop/org+app-7"

        def _build_data(*, pr_is_fork: bool, pr_same_repo: bool, pr_repo: str, commit_with_merged_pr: bool) -> dict[str, Any]:
            commits = [
                {"sha": s1, "merged_pr": f"{REPO}#10", "base_branch": baseline, "via_pr": True, "parents": [anchor]},
                {"sha": u_main, "parents": [anchor]},
                {"sha": f_fix, "parents": [s1, u_main]},
                (
                    {"sha": v_merge, "merged_pr": f"{pr_repo}#15", "base_branch": baseline, "via_pr": True, "parents": [s1, f_fix]}
                    if commit_with_merged_pr
                    else {"sha": v_merge, "parents": [s1, f_fix]}
                ),
            ]
            return {
                "repos": {
                    REPO: {
                        "default_branch": "main",
                        "default_branch_head": u_main,
                        "default_branch_commits": [anchor, u_main],
                        "branch_heads": {"main": u_main, baseline: v_merge},
                        "ancestry": {
                            s1: [anchor],
                            u_main: [anchor],
                            f_fix: [s1, u_main],
                            v_merge: [s1, f_fix],
                        },
                        "extra_prs": [
                            {
                                "pr": f"{pr_repo}#15",
                                "repo": pr_repo,
                                "state": "merged",
                                "merged": True,
                                "is_fork": pr_is_fork,
                                "same_repo": pr_same_repo,
                                "head": f_fix,
                                "merge_commit_sha": v_merge,
                                "landed_sha": v_merge,
                                "base_branch": baseline,
                            }
                        ],
                        "baselines": {
                            baseline: {
                                "anchor_sha": anchor,
                                "tip": v_merge,
                                "head": v_merge,
                                "commits": commits,
                            }
                        },
                    }
                }
            }

        # Positive: genuine same-repo merged PR witness -> ok
        ok_res = inspect_fake_baseline_integrity(
            _build_data(pr_is_fork=False, pr_same_repo=True, pr_repo=REPO, commit_with_merged_pr=False),
            REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_merge), require_anchor=True,
        )
        self.assertEqual(ok_res["status"], "ok", ok_res)
        self.assertEqual(ok_res["unlinked_commits"], [])

        # Negative A: fork PR (both without and with contradictory commit merged_pr/via_pr) -> mismatch!
        for with_flag in (False, True):
            with self.subTest(fork_with_commit_flag=with_flag):
                bad_fork = inspect_fake_baseline_integrity(
                    _build_data(pr_is_fork=True, pr_same_repo=False, pr_repo=REPO, commit_with_merged_pr=with_flag),
                    REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_merge), require_anchor=True,
                )
                self.assertEqual(bad_fork["status"], "mismatch", bad_fork)
                self.assertTrue(len(bad_fork["unlinked_commits"]) > 0, bad_fork)

        # Negative B: cross-repo PR (in extra_prs OR stored inside issue.prs) -> mismatch!
        for with_flag in (False, True):
            with self.subTest(cross_repo_with_commit_flag=with_flag):
                bad_cross = inspect_fake_baseline_integrity(
                    _build_data(pr_is_fork=False, pr_same_repo=False, pr_repo="other/app", commit_with_merged_pr=with_flag),
                    REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_merge), require_anchor=True,
                )
                self.assertEqual(bad_cross["status"], "mismatch", bad_cross)
                self.assertTrue(len(bad_cross["unlinked_commits"]) > 0, bad_cross)

        # Negative C: cross-repo PR stored inside issues["1"]["prs"] with commit carrying via_pr=True (no merged_pr) -> mismatch!
        issue_pr_data = _build_data(pr_is_fork=False, pr_same_repo=True, pr_repo="other/app", commit_with_merged_pr=False)
        moved_pr = issue_pr_data["repos"][REPO]["extra_prs"].pop()
        issue_pr_data["repos"][REPO]["issues"] = {
            "1": {"repo": REPO, "prs": {"3.修-B1#1": moved_pr}}
        }
        issue_pr_data["repos"][REPO]["baselines"][baseline]["commits"][-1]["via_pr"] = True
        bad_issue_cross = inspect_fake_baseline_integrity(
            issue_pr_data, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_merge), require_anchor=True,
        )
        self.assertEqual(bad_issue_cross["status"], "mismatch", bad_issue_cross)
        self.assertTrue(len(bad_issue_cross["unlinked_commits"]) > 0, bad_issue_cross)

    def test_r2_fake_baseline_integrity_cross_checks_sha_against_unindexed_and_borrowed_merged_pr(self) -> None:
        """FakeForge must reject fork/cross-repo SHAs even when the commit entry carries an unindexed or borrowed same-repo merged_pr."""
        from xxn_lite_loop.baseline_probe import inspect_fake_baseline_integrity

        anchor = _sha("r2-anchor")
        s1 = _sha("r2-s1")
        v_merge = _sha("r2-v-merge")
        baseline = "loop/org+app-8"

        def _make_single_commit_data(
            *,
            pr_is_fork: bool,
            pr_same_repo: bool,
            pr_repo: str,
            commit_merged_pr: str,
            store_in_issue: bool = False,
            include_valid_s1_pr: bool = False,
        ) -> dict[str, Any]:
            pr_rec = {
                "pr": f"{pr_repo}#15",
                "repo": pr_repo,
                "state": "merged",
                "merged": True,
                "is_fork": pr_is_fork,
                "same_repo": pr_same_repo,
                "head": v_merge,
                "merge_commit_sha": v_merge,
                "landed_sha": v_merge,
                "base_branch": baseline,
            }
            extra_prs: list[dict[str, Any]] = []
            issues: dict[str, Any] = {}
            if store_in_issue:
                issues["1"] = {"repo": REPO, "prs": {"3.修-B1#1": pr_rec}}
            else:
                extra_prs.append(pr_rec)
            commits: list[dict[str, Any]] = []
            if include_valid_s1_pr:
                extra_prs.append(
                    {
                        "pr": f"{REPO}#10",
                        "repo": REPO,
                        "state": "merged",
                        "merged": True,
                        "is_fork": False,
                        "same_repo": True,
                        "head": s1,
                        "merge_commit_sha": s1,
                        "landed_sha": s1,
                        "base_branch": baseline,
                    }
                )
                commits.append({"sha": s1, "merged_pr": f"{REPO}#10", "base_branch": baseline, "parents": [anchor]})
            commits.append(
                {
                    "sha": v_merge,
                    "merged_pr": commit_merged_pr,
                    "base_branch": baseline,
                    "via_pr": True,
                    "parents": [s1 if include_valid_s1_pr else anchor],
                }
            )
            return {
                "repos": {
                    REPO: {
                        "default_branch": "main",
                        "default_branch_head": anchor,
                        "default_branch_commits": [anchor],
                        "branch_heads": {"main": anchor, baseline: v_merge},
                        "issues": issues,
                        "extra_prs": extra_prs,
                        "baselines": {
                            baseline: {
                                "anchor_sha": anchor,
                                "tip": v_merge,
                                "head": v_merge,
                                "commits": commits,
                            }
                        },
                    }
                }
            }

        # Negative 1: fork PR with unindexed same-repo merged_pr -> mismatch
        bad_fork = inspect_fake_baseline_integrity(
            _make_single_commit_data(
                pr_is_fork=True, pr_same_repo=False, pr_repo=REPO, commit_merged_pr=f"{REPO}#999"
            ),
            REPO, baseline, anchor_sha=anchor, expected_landed_commits=(v_merge,), require_anchor=True,
        )
        self.assertEqual(bad_fork["status"], "mismatch", bad_fork)
        self.assertEqual([u["sha"] for u in bad_fork["unlinked_commits"]], [v_merge])

        # Negative 2: cross-repo PR (in extra_prs and in issues.prs) with unindexed same-repo merged_pr -> mismatch
        for in_issue in (False, True):
            with self.subTest(cross_repo_in_issue=in_issue):
                bad_cross = inspect_fake_baseline_integrity(
                    _make_single_commit_data(
                        pr_is_fork=False,
                        pr_same_repo=False,
                        pr_repo="other/app",
                        commit_merged_pr=f"{REPO}#999",
                        store_in_issue=in_issue,
                    ),
                    REPO, baseline, anchor_sha=anchor, expected_landed_commits=(v_merge,), require_anchor=True,
                )
                self.assertEqual(bad_cross["status"], "mismatch", bad_cross)
                self.assertEqual([u["sha"] for u in bad_cross["unlinked_commits"]], [v_merge])

        # Negative 3: fork PR borrowing an existing valid same-repo merged_pr belonging to another SHA -> mismatch
        bad_borrowed = inspect_fake_baseline_integrity(
            _make_single_commit_data(
                pr_is_fork=True,
                pr_same_repo=False,
                pr_repo=REPO,
                commit_merged_pr=f"{REPO}#10",
                include_valid_s1_pr=True,
            ),
            REPO, baseline, anchor_sha=anchor, expected_landed_commits=(s1, v_merge), require_anchor=True,
        )
        self.assertEqual(bad_borrowed["status"], "mismatch", bad_borrowed)
        self.assertEqual([u["sha"] for u in bad_borrowed["unlinked_commits"]], [v_merge])

        # Positive: genuine same-repo merged PR witness remains ok
        ok_res = inspect_fake_baseline_integrity(
            _make_single_commit_data(
                pr_is_fork=False, pr_same_repo=True, pr_repo=REPO, commit_merged_pr=f"{REPO}#15"
            ),
            REPO, baseline, anchor_sha=anchor, expected_landed_commits=(v_merge,), require_anchor=True,
        )
        self.assertEqual(ok_res["status"], "ok", ok_res)
        self.assertEqual(ok_res["unlinked_commits"], [])

        # Positive (B1 regression): TE-9 fix PR merged into baseline with inline merged_pr while open
        # same-repo mainline PR (base_branch="main") updates its head to follow baseline tip V_fix -> ok
        ml_follow_data = _make_single_commit_data(
            pr_is_fork=False, pr_same_repo=True, pr_repo=REPO, commit_merged_pr=f"{REPO}#15"
        )
        ml_follow_data["repos"][REPO]["extra_prs"] = [
            {
                "pr": f"{REPO}#20",
                "repo": REPO,
                "state": "open",
                "merged": False,
                "is_fork": False,
                "same_repo": True,
                "head": v_merge,
                "head_branch": baseline,
                "base_branch": "main",
            }
        ]
        ok_ml_follow = inspect_fake_baseline_integrity(
            ml_follow_data, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(v_merge,), require_anchor=True,
        )
        self.assertEqual(ok_ml_follow["status"], "ok", ok_ml_follow)
        self.assertEqual(ok_ml_follow["unlinked_commits"], [])
        self.assertEqual(ok_ml_follow["missing_expected_commits"], [])

        # Positive (B1 regression): multi-commit merged PR intermediate commit whose SHA is also the head
        # of another open same-repo PR -> ok
        c_mid = _sha("r2-c-mid")
        multi_commit_data = _make_single_commit_data(
            pr_is_fork=False, pr_same_repo=True, pr_repo=REPO, commit_merged_pr=f"{REPO}#15"
        )
        multi_commit_data["repos"][REPO]["extra_prs"].append(
            {
                "pr": f"{REPO}#21",
                "repo": REPO,
                "state": "open",
                "merged": False,
                "is_fork": False,
                "same_repo": True,
                "head": c_mid,
                "base_branch": baseline,
            }
        )
        multi_commit_data["repos"][REPO]["baselines"][baseline]["commits"].insert(
            0, {"sha": c_mid, "merged_pr": f"{REPO}#15", "base_branch": baseline, "parents": [anchor]}
        )
        ok_multi = inspect_fake_baseline_integrity(
            multi_commit_data, REPO, baseline, anchor_sha=anchor, expected_landed_commits=(v_merge,), require_anchor=True,
        )
        self.assertEqual(ok_multi["status"], "ok", ok_multi)
        self.assertEqual(ok_multi["unlinked_commits"], [])


if __name__ == "__main__":
    unittest.main()
