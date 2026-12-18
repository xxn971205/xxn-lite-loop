"""Tests for Issue #198 S-2: controlled mainline merge after forward-sync (TE-3),
MergePendingStore executed_verified recovery decoupling including GitLab Fast-Forward (TE-8),
stoploss close baseline decoupling + partner pure-baseline reconcile bell/patrol auto-void (TE-9),
and #189 zero-overlap / protected-file / version boundary invariants (TE-10).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
for _p in (SRC_DIR, CHECKER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import indep_checker  # noqa: E402
import xxn_lite_loop  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.commands_merge_mainline import cmd_merge_mainline  # noqa: E402
from xxn_lite_loop.engine import evaluate_issue, fold_issue, issue_lifecycle  # noqa: E402
from xxn_lite_loop.forge import ForgeError, ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import HttpApiResponse  # noqa: E402
from xxn_lite_loop.pr_hydration import MergePendingStore, MergeWitnessStore  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError  # noqa: E402

OWNER = "owner-u"
REPO = "org/app"
GL_REPO = "org/group/service"
ANCHOR = "1" * 40
SRC_SHA = "2" * 40
STAGE_LANDED = "3" * 40
MAIN_ADV = "4" * 40
SYNC_MERGE = "5" * 40
MAINLINE_LANDED = "6" * 40
UNLINKED_PUSH = "7" * 40
ALT_SHA = "8" * 40

ISSUE_189_FILES = frozenset(
    {
        ".xxn-loop/hints.md",
        "AGENTS.md",
        "README.md",
        "docs/try-it.md",
        "gate/run.py",
        "gate/scenarios/r5_scenarios.py",
        "gate/scenarios/req6_scenarios.py",
        "gate/scenarios/req7_help_scenarios.py",
        "gate/self_host_upgrade.py",
        "gate/tests/test_anti_rot_inventories.py",
        "gate/tests/test_brief_protocol_decoupling.py",
        "gate/tests/test_gate_local_and_jobs.py",
        "gate/tests/test_installer_and_update_check.py",
        "gate/tests/test_loop_help.py",
        "gate/tests/test_patrol_v3.py",
        "gate/tests/test_pr3_cli_friction_and_migrated_checks.py",
        "gate/tests/test_remote_path_sanitization.py",
        "gate/tests/test_req6_templates_and_design.py",
        "gate/tests/test_retro_notes.py",
        "gate/tests/test_self_host_upgrade.py",
        "gate/tests/test_skills_catalog_and_methods.py",
        "src/xxn_lite_loop/commands_retro.py",
        "src/xxn_lite_loop/commands_template.py",
        "src/xxn_lite_loop/design_convert.py",
        "src/xxn_lite_loop/design_validate.py",
        "src/xxn_lite_loop/engine/render.py",
        "src/xxn_lite_loop/guard.py",
        "src/xxn_lite_loop/installer.py",
        "src/xxn_lite_loop/loop.py",
        "src/xxn_lite_loop/methods/common.md",
        "src/xxn_lite_loop/methods/delivery.md",
        "src/xxn_lite_loop/methods/fix.md",
        "src/xxn_lite_loop/methods/intake.md",
        "src/xxn_lite_loop/methods/partner.md",
        "src/xxn_lite_loop/methods/planning.md",
        "src/xxn_lite_loop/methods/verification.md",
        "src/xxn_lite_loop/patrol.py",
        "src/xxn_lite_loop/patrol_runtime.py",
        "src/xxn_lite_loop/retro_notes.py",
        "src/xxn_lite_loop/skills/THIRD_PARTY_NOTICES.md",
        "src/xxn_lite_loop/skills/fix-merge-conflicts/SKILL.md",
        "src/xxn_lite_loop/skills_catalog.py",
        "src/xxn_lite_loop/templates/design.md",
    }
)

S1_EXCLUSIVE_FILES = frozenset(
    {
        "src/xxn_lite_loop/baseline_probe.py",
        "src/xxn_lite_loop/baseline_integrity.py",
        "src/xxn_lite_loop/pr_hydration.py",
        "src/xxn_lite_loop/forge_github.py",
        "src/xxn_lite_loop/forge_gitlab.py",
        "gate/tests/test_baseline_forward_sync_and_deleted_landing.py",
    }
)

S2_EXCLUSIVE_FILES = frozenset(
    {
        "src/xxn_lite_loop/commands_merge_mainline.py",
        "src/xxn_lite_loop/commands_session.py",
        "gate/tests/test_mainline_pending_recovery_and_stoploss_close.py",
    }
)

PROTECTED_CHECKER_AND_HEALTH_FILES = frozenset(
    {
        "gate/checker/indep_checker.py",
        "gate/checker/test_counterexamples.py",
        "policy/health-check.json",
        "gate/health_gate.py",
        "docs/testing-health-standard.md",
        "src/xxn_lite_loop/__init__.py",
    }
)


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


def _append_logged_record(
    forge: FakeForge,
    wl: JsonlWriteLogStore,
    ref: str,
    title: str,
    rec: dict[str, Any],
    *,
    at: str,
    body: str | None = None,
) -> int:
    full = {"v": 1, "at": at, **rec}
    rendered = render_record_comment(title, full, body or str(rec["kind"]))
    comment = forge.add_comment(ref, rendered, author=OWNER, created_at=at)
    wl.append(ref, {"id": comment["id"], "body": rendered, "author": OWNER}, full)
    return int(comment["id"])


def _seed_issue_fixture(
    root: Path,
    *,
    title: str = "S2-Test",
    baseline_tip: str = STAGE_LANDED,
    main_head: str = ANCHOR,
    commits: list[dict[str, Any]] | None = None,
    ancestry: dict[str, list[str]] | None = None,
    trees: dict[str, dict[str, str]] | None = None,
    default_branch_commits: list[str] | None = None,
    repos_config: dict[str, Any] | None = None,
    mainline_pr_required_ci: dict[str, str] | None = None,
    with_stage5: bool = True,
    with_ask: bool = True,
    with_confirm: bool = True,
    delegate_merge: bool = True,
    ask_targets: dict[str, dict[str, str]] | None = None,
    with_design: bool = False,
) -> dict[str, Any]:
    partner_dir = root / "roles" / "搭档"
    sched_dir = root / "roles" / "调度"
    for d in (partner_dir, sched_dir):
        d.mkdir(parents=True, exist_ok=True)
    store_path = root / "forge.json"
    config_path = root / "config.json"
    cfg: dict[str, Any] = {"owner": OWNER, "repos": [REPO]}
    cfg["repos_config"] = {REPO: {"allow_mainline_merge": True}}
    if repos_config is not None:
        cfg["repos_config"][REPO].update(repos_config.get(REPO, {}))
    config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    issue_body = "# S2 Test\n\n## 需求目标\n验证 S-2 交付。\n"
    forge = FakeForge(store_path, default_author=OWNER)
    iss = forge.create_issue(REPO, title, issue_body, OWNER, labels=["loop"])
    ref = iss["ref"]
    baseline = "loop/org+app-1-main"
    r_obj = forge._ensure_repo(REPO)
    r_obj["default_branch"] = "main"
    r_obj["mainline_enforced"] = True
    if mainline_pr_required_ci is not None:
        r_obj["mainline_pr_required_ci"] = dict(mainline_pr_required_ci)
    r_obj["branch_heads"] = {"main": main_head, baseline: baseline_tip}
    r_obj["default_branch_head"] = main_head
    r_obj["default_branch_commits"] = list(default_branch_commits or [ANCHOR, main_head])
    r_obj["ancestry"] = dict(ancestry or {STAGE_LANDED: [ANCHOR]})
    if trees is not None:
        r_obj["trees"] = trees
    r_obj["baselines"] = {
        baseline: {
            "tip": baseline_tip,
            "commits": list(
                commits
                if commits is not None
                else [{"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline}]
            ),
            "require_anchor": True,
        }
    }
    forge.data["repos"][REPO]["issues"]["1"]["baseline_anchors"] = {REPO: ANCHOR}
    forge.save()

    wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
    pr_id = f"{REPO}#10"
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "intake",
            "key": "intake",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "owner": OWNER,
            "source": "用户",
            "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        },
        at="2026-12-12T10:00:00Z",
    )
    if with_design:
        body_hash = hashlib.sha256(issue_body.encode("utf-8")).hexdigest()[:12]
        _append_logged_record(
            forge,
            wl,
            ref,
            title,
            {
                "kind": "design",
                "key": "design:v1",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "version": 1,
                "hash": body_hash,
                "origin": "正文",
                "missing": [],
            },
            at="2026-12-12T10:00:00.5Z",
        )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "plan",
            "key": "plan:v1",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "version": 1,
            "tier": "定型",
            "stages": [
                {"id": "3.1", "name": "交付", "task": "t", "done_when": ["C1"], "repo": REPO},
                {"id": "5", "name": "上线准备", "task": "t", "done_when": ["C1"]},
            ],
            "gates": {"进入阶段交付": "自动", "进入上线准备": "自动"},
            "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            "review_limit": 2,
            "retro": False,
        },
        at="2026-12-12T10:00:01Z",
    )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"},
        at="2026-12-12T10:00:02Z",
    )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "brief",
            "key": "brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": [],
            "title": "3.1",
            "session": "阶段",
            "repo": REPO,
            "done_when": ["C1"],
        },
        at="2026-12-12T10:00:03Z",
    )
    forge.set_pr(
        ref,
        "3.1#1",
        pr_id=pr_id,
        repo=REPO,
        head=SRC_SHA,
        base_branch=baseline,
        state="open",
        required_ci={"ci": "pass"},
        squash=True,
        squash_commit_sha=STAGE_LANDED,
        landed_sha=STAGE_LANDED,
        baseline_tip_sha=STAGE_LANDED,
    )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "delivery_pr": {"pr": pr_id, "head": SRC_SHA},
        },
        at="2026-12-12T10:00:04Z",
    )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "stopped",
            "key": "stopped:brief:3.1#1",
            "by": "调度",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "brief": "brief:3.1#1",
            "reason": "done",
        },
        at="2026-12-12T10:00:05Z",
    )
    _append_logged_record(
        forge,
        wl,
        ref,
        title,
        {
            "kind": "confirm",
            "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{SRC_SHA[:8]}",
            "by": "偏好",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["receipt:3.1#1"],
            "decision": "同意",
            "pr": pr_id,
            "head": SRC_SHA,
        },
        at="2026-12-12T10:00:06Z",
    )
    forge.mark_pr_merged(
        ref,
        "3.1#1",
        pr_id=pr_id,
        repo=REPO,
        head=SRC_SHA,
        base_branch=baseline,
        landed_sha=STAGE_LANDED,
        baseline_tip_sha=STAGE_LANDED,
        merged_at="2026-12-12T10:00:07Z",
    )
    # Restore post-stage baseline tip (e.g. forward-sync merge or unlinked push occurring AFTER stage PR merged)
    r_obj["branch_heads"][baseline] = baseline_tip
    r_obj["baselines"][baseline]["tip"] = baseline_tip
    forge.save()

    confirm_cid: int | None = None
    if with_stage5:
        _append_logged_record(
            forge,
            wl,
            ref,
            title,
            {
                "kind": "brief",
                "key": "brief:5#1",
                "by": "调度",
                "stage": "5",
                "attempt": 1,
                "refs": [],
                "title": "5",
                "session": "阶段",
                "done_when": ["C1"],
            },
            at="2026-12-12T10:00:08Z",
        )
        _append_logged_record(
            forge,
            wl,
            ref,
            title,
            {
                "kind": "receipt",
                "key": "receipt:5#1",
                "by": "阶段",
                "stage": "5",
                "attempt": 1,
                "refs": ["brief:5#1"],
                "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            },
            at="2026-12-12T10:00:09Z",
        )
        _append_logged_record(
            forge,
            wl,
            ref,
            title,
            {
                "kind": "stopped",
                "key": "stopped:brief:5#1",
                "by": "调度",
                "stage": "5",
                "attempt": 1,
                "refs": ["brief:5#1"],
                "brief": "brief:5#1",
                "reason": "done",
            },
            at="2026-12-12T10:00:10Z",
        )
        targets = ask_targets if ask_targets is not None else {REPO: {"base_branch": "main", "head": baseline_tip}}
        if with_ask:
            _append_logged_record(
                forge,
                wl,
                ref,
                title,
                {
                    "kind": "ask",
                    "key": "ask:合并主分支:5#1",
                    "by": "调度",
                    "stage": "5",
                    "attempt": 1,
                    "refs": ["receipt:5#1"],
                    "topic": "合并主分支",
                    "options": [],
                    "targets": targets,
                },
                at="2026-12-12T10:00:11Z",
            )
            if with_confirm:
                conf_rec: dict[str, Any] = {
                    "kind": "confirm",
                    "key": "confirm:ask:合并主分支:5#1",
                    "by": "用户",
                    "stage": "5",
                    "attempt": 1,
                    "refs": ["ask:合并主分支:5#1"],
                    "decision": "同意",
                    "delegate_merge": delegate_merge,
                }
                if delegate_merge:
                    conf_rec["targets"] = targets
                confirm_cid = _append_logged_record(
                    forge, wl, ref, title, conf_rec, at="2026-12-12T10:00:12Z"
                )

    return {
        "forge": forge,
        "wl": wl,
        "store_path": store_path,
        "config_path": config_path,
        "partner_dir": partner_dir,
        "sched_dir": sched_dir,
        "ref": ref,
        "baseline": baseline,
        "title": title,
        "confirm_cid": confirm_cid,
    }


def _make_gitlab_http_forge(
    *,
    repo: str,
    issue_payload: dict[str, Any],
    notes_payload: list[dict[str, Any]],
    mr_iid: int,
    mr_payload: dict[str, Any],
    baseline_branch: str,
    baseline_tip: str | None,
    head_on_default: bool,
    extra_compare_commits: list[dict[str, Any]] | None = None,
) -> GitLabForge:
    """Build a real GitLabForge backed by an in-memory HTTP responder for FF recovery tests."""
    enc_repo = quote(repo, safe="")
    enc_bl = quote(baseline_branch, safe="")
    proj_id = 42

    def _gl_resp(status: int, payload: Any) -> HttpApiResponse:
        return HttpApiResponse(
            status=status,
            headers={},
            body_text=json.dumps(payload, ensure_ascii=False),
            body_json=payload,
            returncode=0,
            stderr="",
        )

    def _responder(method: str, endpoint: str, **kwargs: Any) -> HttpApiResponse:
        ep = endpoint.lstrip("/")
        if method == "GET" and ep == f"projects/{enc_repo}":
            return _gl_resp(200, {"id": proj_id, "default_branch": "main"})
        if method == "GET" and ep == f"projects/{enc_repo}/issues/1":
            return _gl_resp(200, issue_payload)
        if method == "GET" and ep.startswith(f"projects/{enc_repo}/issues/1/notes"):
            return _gl_resp(200, notes_payload)
        if method == "GET" and ep.split("?", 1)[0] == f"projects/{enc_repo}/merge_requests/{mr_iid}":
            return _gl_resp(200, mr_payload)
        if method == "GET" and ep.startswith(f"projects/{enc_repo}/merge_requests?state=merged"):
            return _gl_resp(200, [mr_payload])
        if method == "GET" and ep == f"projects/{enc_repo}/repository/branches/{enc_bl}":
            if baseline_tip is None:
                return _gl_resp(404, {"message": "404 Branch Not Found"})
            return _gl_resp(200, {"name": baseline_branch, "commit": {"id": baseline_tip}})
        if method == "GET" and ep.startswith(f"projects/{enc_repo}/repository/commits/"):
            sha = ep.rsplit("/", 1)[-1]
            return _gl_resp(200, {"id": sha})
        if method == "GET" and ep.startswith(f"projects/{enc_repo}/repository/compare"):
            if "from=main&" in ep and f"to={mr_payload['sha']}" in ep:
                commits = [] if head_on_default else [{"id": mr_payload["sha"]}]
                return _gl_resp(200, {"commits": commits, "diffs": [], "compare_timeout": False})
            if baseline_tip and f"from={mr_payload['sha']}&to={baseline_tip}" in ep and baseline_tip != mr_payload["sha"]:
                return _gl_resp(200, {"commits": [{"id": baseline_tip}], "diffs": [], "compare_timeout": False})
            if f"from={mr_payload['sha']}&to={mr_payload['sha']}" in ep:
                return _gl_resp(200, {"commits": [], "diffs": [], "compare_timeout": False})
            if extra_compare_commits is not None:
                return _gl_resp(200, {"commits": extra_compare_commits, "diffs": [], "compare_timeout": False})
            return _gl_resp(200, {"commits": [], "diffs": [], "compare_timeout": False})
        if method in {"POST", "PUT"}:
            return _gl_resp(200, {"id": 999, "iid": 1, "labels": issue_payload.get("labels", [])})
        raise AssertionError(f"unexpected GitLab HTTP request: {method} {endpoint}")

    forge = GitLabForge(
        host="gitlab.example.com",
        owner=OWNER,
        pinned_token="glpat-test",
        resolve_token=False,
    )
    forge._client.request = mock.MagicMock(side_effect=_responder)  # type: ignore[method-assign]
    return forge


class TestTE3ForwardSyncControlledMainlineMerge(unittest.TestCase):
    """TE-3: Controlled `loop merge --mainline` succeeds after legitimate forward-sync and rejects evil sync."""

    def test_te3_forward_sync_controlled_mainline_merge_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=SYNC_MERGE,
                main_head=MAIN_ADV,
                default_branch_commits=[ANCHOR, MAIN_ADV],
                ancestry={
                    MAIN_ADV: [ANCHOR],
                    STAGE_LANDED: [ANCHOR],
                    SYNC_MERGE: [STAGE_LANDED, MAIN_ADV],
                },
                trees={
                    ANCHOR: {"shared.txt": "v0\n"},
                    STAGE_LANDED: {"shared.txt": "v0\n", "stage.txt": "stage-change\n"},
                    MAIN_ADV: {"shared.txt": "v0\n", "main.txt": "main-change\n"},
                    SYNC_MERGE: {
                        "shared.txt": "v0\n",
                        "stage.txt": "stage-change\n",
                        "main.txt": "main-change\n",
                    },
                },
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": MAIN_ADV, "parents": [ANCHOR]},
                    {"sha": SYNC_MERGE, "parents": [STAGE_LANDED, MAIN_ADV]},
                ],
                repos_config={REPO: {"merge_method": "squash"}},
                mainline_pr_required_ci={"ci": "pass"},
                ask_targets={REPO: {"base_branch": "main", "head": SYNC_MERGE}},
            )
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            # Precondition: Check #2 forward-sync passes cleanly with zero pending
            report = reconcile_issue(
                forge.get_issue(ref), OWNER, write_log=fx["wl"], forge=forge, config={"owner": OWNER, "repos": [REPO]}
            )
            self.assertTrue(report.ok, report.mismatches)
            self.assertEqual(report.checks["baseline_commits"], "pass")
            p_store = MergePendingStore(fallback_dir=root)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

            rc, out, err = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["status"], "已合并")
            self.assertIs(payload["merged"], True)
            self.assertIs(payload["delegated"], True)
            self.assertEqual(payload["head"], SYNC_MERGE)
            self.assertEqual(payload["repo"], REPO)

            w_store = MergeWitnessStore(fallback_dir=root)
            witness = w_store.load(ref, f"mainline:{REPO}")
            self.assertIsNotNone(witness)
            assert witness is not None
            self.assertEqual(witness["head"], SYNC_MERGE)
            self.assertEqual(witness["expected_head"], SYNC_MERGE)
            self.assertEqual(witness["base_branch"], "main")
            self.assertEqual(witness["landed_sha"], payload["landed_sha"])
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

    def test_te3_negative_evil_sync_merge_still_blocked_by_controlled_mainline_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=SYNC_MERGE,
                main_head=MAIN_ADV,
                default_branch_commits=[ANCHOR, MAIN_ADV],
                ancestry={
                    MAIN_ADV: [ANCHOR],
                    STAGE_LANDED: [ANCHOR],
                    SYNC_MERGE: [STAGE_LANDED, MAIN_ADV],
                },
                trees={
                    ANCHOR: {"shared.txt": "v0\n"},
                    STAGE_LANDED: {"shared.txt": "v0\n", "stage.txt": "stage-change\n"},
                    MAIN_ADV: {"shared.txt": "v0\n", "main.txt": "main-change\n"},
                    # Evil merge injects an unrelated file into H!
                    SYNC_MERGE: {
                        "shared.txt": "v0\n",
                        "stage.txt": "stage-change\n",
                        "main.txt": "main-change\n",
                        "evil.txt": "injected\n",
                    },
                },
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": MAIN_ADV, "parents": [ANCHOR]},
                    {"sha": SYNC_MERGE, "parents": [STAGE_LANDED, MAIN_ADV]},
                ],
                repos_config={REPO: {"merge_method": "squash"}},
                mainline_pr_required_ci={"ci": "pass"},
                ask_targets={REPO: {"base_branch": "main", "head": SYNC_MERGE}},
            )
            rc, out, err = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", fx["ref"], "--repo", REPO, "--json"],
                env_home=td,
            )
            self.assertEqual(rc, 1, (out, err))
            self.assertIn("对账不符", err)
            self.assertIsNone(MergeWitnessStore(fallback_dir=root).load(fx["ref"], f"mainline:{REPO}"))


class TestTE8ExecutedVerifiedRecoveryDecoupling(unittest.TestCase):
    """TE-8: `executed_verified` recovers past baseline/reconcile blocks (incl. GitLab FF), drift -> rc=4, `prepared` stays gated."""

    def test_te8_executed_verified_recovers_past_blocks_and_prepared_stays_gated(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=UNLINKED_PUSH,
                ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                ],
                repos_config={REPO: {"merge_method": "squash"}},
            )
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]
            confirm_cid = fx["confirm_cid"]
            assert confirm_cid is not None

            # Also add an unvoided reconcile patrol + reconcile bell to verify both Stage A invariants & reconcile_issue are bypassed ONLY for `executed_verified`!
            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": "patrol:1",
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [{"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}],
                },
                at="2026-12-12T10:00:20Z",
            )
            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:patrol:1",
                    "by": "调度",
                    "stage": "",
                    "refs": ["patrol:1"],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:patrol:1",
                },
                at="2026-12-12T10:00:21Z",
            )

            pr_id = f"{REPO}#77"
            merged_at = "2026-12-12T10:01:00Z"
            r_obj = forge.data["repos"][REPO]
            r_obj["extra_prs"] = [
                {
                    "repo": REPO,
                    "pr": pr_id,
                    "head": STAGE_LANDED,
                    "head_branch": baseline,
                    "base_branch": "main",
                    "same_repo": True,
                    "state": "merged",
                    "merged": True,
                    "squash": True,
                    "landed_sha": MAINLINE_LANDED,
                    "squash_commit_sha": MAINLINE_LANDED,
                    "merged_at": merged_at,
                }
            ]
            forge.save()

            p_store = MergePendingStore(fallback_dir=root)
            w_store = MergeWitnessStore(fallback_dir=root)

            # (1) `prepared` MUST stay blocked by Stage A invariants / reconcile_issue!
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="prepared",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
            )
            rc_prep, _, err_prep = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_prep, 1, err_prep)
            self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))
            self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))

            # (2) `executed_verified` with mismatched `--pr` fails rc=1 and keeps pending
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_bad_pr, _, _ = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", f"{REPO}#99", "--json"],
                env_home=td,
            )
            self.assertEqual(rc_bad_pr, 1)
            self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))

            # (3a) `executed_verified` with landed_sha drift -> rc=4, pending kept, no witness
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=ALT_SHA,
                merged_at=merged_at,
            )
            rc_cred_drift, _, _ = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_cred_drift, 4)
            self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))
            self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))

            # (3b) `executed_verified` with merged_at drift ONLY (matching landed_sha) -> rc=4, pending kept, no witness
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at="2026-12-12T10:02:00Z",
            )
            rc_time_drift, _, _ = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_time_drift, 4)
            self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))
            self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))

            # (4a) `executed_verified` Squash merge recovers witness & clears pending DESPITE baseline + bell blocks!
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_ok, out_ok, err_ok = _run_cli(
                fx["sched_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_ok, 0, (out_ok, err_ok))
            rec = json.loads(out_ok)
            self.assertEqual(rec["status"], "已合并")
            self.assertIs(rec["recovered"], True)
            self.assertIs(rec["delegated"], True)
            self.assertEqual(rec["landed_sha"], MAINLINE_LANDED)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))
            witness = w_store.load(ref, f"mainline:{REPO}")
            self.assertIsNotNone(witness)
            assert witness is not None
            self.assertEqual(witness["landed_sha"], MAINLINE_LANDED)
            self.assertEqual(witness["confirm_cid"], confirm_cid)

            # (4b) `executed_verified` non-squash Merge Commit (`merge_commit_sha` only, `squash_commit_sha=None`)
            w_store.path_for(ref, f"mainline:{REPO}").unlink()
            r_obj["extra_prs"][0]["squash"] = False
            r_obj["extra_prs"][0]["squash_commit_sha"] = None
            r_obj["extra_prs"][0]["landed_sha"] = None
            r_obj["extra_prs"][0]["merge_commit_sha"] = MAINLINE_LANDED
            forge.save()
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="merge",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_mc, out_mc, err_mc = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_mc, 0, (out_mc, err_mc))
            rec_mc = json.loads(out_mc)
            self.assertIs(rec_mc["recovered"], True)
            self.assertEqual(rec_mc["merge_method"], "merge")
            self.assertEqual(rec_mc["landed_sha"], MAINLINE_LANDED)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))
            w_mc = w_store.load(ref, f"mainline:{REPO}")
            self.assertIsNotNone(w_mc)
            assert w_mc is not None
            self.assertEqual(w_mc["merge_method"], "merge")
            self.assertEqual(w_mc["landed_sha"], MAINLINE_LANDED)

            # (5) `executed_verified` with 4-tuple drift on remote merged PR -> clears pending & returns rc=4
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=ALT_SHA,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_4t, _, _ = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_4t, 4)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

            # (6) `executed_verified` when remote PR is closed unmerged -> clears stale pending & returns rc=1
            r_obj["extra_prs"][0]["state"] = "closed"
            r_obj["extra_prs"][0]["merged"] = False
            forge.save()
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_closed, _, _ = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_closed, 1)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

            # (7) `executed_verified` when remote PR is still open -> clears stale pending, then Stage A invariants block rc=1
            r_obj["extra_prs"][0]["state"] = "open"
            r_obj["extra_prs"][0]["merged"] = False
            forge.save()
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
                landed_sha=MAINLINE_LANDED,
                merged_at=merged_at,
            )
            rc_open, _, err_open = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_open, 1, err_open)
            self.assertIsNone(p_store.load(ref, f"mainline:{REPO}"))

    def test_te8_prepared_blocked_by_baseline_reconcile_alone_without_history_bells(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=UNLINKED_PUSH,
                ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                ],
                repos_config={REPO: {"merge_method": "squash"}},
            )
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]
            confirm_cid = fx["confirm_cid"]
            assert confirm_cid is not None
            pr_id = f"{REPO}#78"
            forge.data["repos"][REPO]["extra_prs"] = [
                {
                    "repo": REPO,
                    "pr": pr_id,
                    "head": STAGE_LANDED,
                    "head_branch": baseline,
                    "base_branch": "main",
                    "same_repo": True,
                    "state": "merged",
                    "merged": True,
                    "squash": True,
                    "landed_sha": MAINLINE_LANDED,
                    "merged_at": "2026-12-12T10:01:00Z",
                }
            ]
            forge.save()

            p_store = MergePendingStore(fallback_dir=root)
            w_store = MergeWitnessStore(fallback_dir=root)
            p_store.save_mainline(
                ref,
                repo=REPO,
                pr_id=pr_id,
                expected_head=STAGE_LANDED,
                expected_base_branch="main",
                phase="prepared",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=confirm_cid,
                merge_method="squash",
            )
            rc_prep, _, err_prep = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["merge", "--mainline", "--issue", ref, "--repo", REPO, "--pr", pr_id, "--json"],
                env_home=td,
            )
            self.assertEqual(rc_prep, 1, err_prep)
            self.assertIn("对账不符", err_prep)
            self.assertIsNotNone(p_store.load(ref, f"mainline:{REPO}"))
            self.assertIsNone(w_store.load(ref, f"mainline:{REPO}"))

    def test_te8_gitlab_fast_forward_executed_verified_recovery_and_unlanded_rc4(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            partner_dir = root / "roles" / "搭档"
            partner_dir.mkdir(parents=True, exist_ok=True)
            ref = f"{GL_REPO}#1"
            baseline = "loop/org+group+service-1-main"
            mr_iid = 77
            pr_id = f"{GL_REPO}!{mr_iid}"
            merged_at = "2026-12-12T10:01:00Z"

            wl = JsonlWriteLogStore(path=root / "write-log.jsonl")
            intake_rec = {
                "v": 1,
                "kind": "intake",
                "key": "intake",
                "by": "搭档",
                "stage": "",
                "refs": [],
                "at": "2026-12-12T10:00:00Z",
                "owner": OWNER,
                "source": "用户",
                "repos": [GL_REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            }
            intake_body = render_record_comment("GL-FF", intake_rec, "intake")
            # Include an unvoided reconcile bell to prove FF recovery bypasses Stage A invariants/reconcile_issue
            bell_rec = {
                "v": 1,
                "kind": "bell",
                "key": f"bell:reconcile-mismatch:{ref}:close:{GL_REPO}_{baseline}",
                "by": "调度",
                "stage": "",
                "refs": [],
                "at": "2026-12-12T10:00:10Z",
                "to": "搭档",
                "for": f"reconcile-mismatch:{ref}:close:{GL_REPO}_{baseline}",
            }
            bell_body = render_record_comment("GL-FF", bell_rec, "bell")
            wl.append(ref, {"id": 101, "body": intake_body, "author": OWNER}, intake_rec)
            wl.append(ref, {"id": 102, "body": bell_body, "author": OWNER}, bell_rec)

            issue_payload = {
                "iid": 1,
                "title": "GL-FF",
                "description": "body",
                "state": "opened",
                "labels": ["loop"],
                "author": {"username": OWNER},
                "assignees": [{"username": OWNER}],
                "web_url": f"https://gitlab.example.com/{GL_REPO}/-/issues/1",
            }
            notes_payload = [
                {"id": 101, "body": intake_body, "author": {"username": OWNER}, "created_at": "2026-12-12T10:00:00Z", "system": False},
                {"id": 102, "body": bell_body, "author": {"username": OWNER}, "created_at": "2026-12-12T10:00:10Z", "system": False},
            ]
            base_mr = {
                "iid": mr_iid,
                "state": "merged",
                "sha": SYNC_MERGE,
                "source_branch": baseline,
                "target_branch": "main",
                "source_project_id": 42,
                "target_project_id": 42,
                "squash": False,
                "merge_commit_sha": None,
                "squash_commit_sha": None,
                "merged_at": merged_at,
                "web_url": f"https://gitlab.example.com/{GL_REPO}/-/merge_requests/{mr_iid}",
                "title": "[Loop] 合并主分支：GL-FF",
                "description": f"Loop: {ref}",
            }
            cfg = {"owner": OWNER, "repos": [GL_REPO], "forge": "gitlab"}
            args = argparse.Namespace(issue=ref, repo=GL_REPO, pr=pr_id, action=None, merge_method=None)

            p_store = MergePendingStore(fallback_dir=root)
            w_store = MergeWitnessStore(fallback_dir=root)

            # (a) FF landed on default branch (even with drifted baseline tip UNLINKED_PUSH) -> recovers witness!
            p_store.save_mainline(
                ref,
                repo=GL_REPO,
                pr_id=pr_id,
                expected_head=SYNC_MERGE,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=105,
                merge_method="merge",
                landed_sha=SYNC_MERGE,
                merged_at=merged_at,
            )
            gl_ok = _make_gitlab_http_forge(
                repo=GL_REPO,
                issue_payload=issue_payload,
                notes_payload=notes_payload,
                mr_iid=mr_iid,
                mr_payload=dict(base_mr),
                baseline_branch=baseline,
                baseline_tip=UNLINKED_PUSH,
                head_on_default=True,
            )
            out_buf = io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with contextlib.redirect_stdout(out_buf):
                    rc = cmd_merge_mainline(args, gl_ok, cfg, write_log=wl)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertEqual(payload["status"], "已合并")
            self.assertIs(payload["recovered"], True)
            self.assertEqual(payload["landed_sha"], SYNC_MERGE)
            self.assertIsNone(p_store.load(ref, f"mainline:{GL_REPO}"))
            witness = w_store.load(ref, f"mainline:{GL_REPO}")
            self.assertIsNotNone(witness)
            assert witness is not None
            self.assertEqual(witness["landed_sha"], SYNC_MERGE)
            self.assertEqual(witness["pr_id"], pr_id)

            # (b) FF NOT landed on default branch -> fail-closed rc=4, NO witness written!
            w_store.path_for(ref, f"mainline:{GL_REPO}").unlink()
            p_store.save_mainline(
                ref,
                repo=GL_REPO,
                pr_id=pr_id,
                expected_head=SYNC_MERGE,
                expected_base_branch="main",
                phase="executed_verified",
                confirm_key="confirm:ask:合并主分支:5#1",
                confirm_cid=105,
                merge_method="merge",
                landed_sha=SYNC_MERGE,
                merged_at=merged_at,
            )
            gl_not_landed = _make_gitlab_http_forge(
                repo=GL_REPO,
                issue_payload=issue_payload,
                notes_payload=notes_payload,
                mr_iid=mr_iid,
                mr_payload=dict(base_mr),
                baseline_branch=baseline,
                baseline_tip=None,
                head_on_default=False,
            )
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with self.assertRaises(CommitStageError) as ctx_err:
                    cmd_merge_mainline(args, gl_not_landed, cfg, write_log=wl)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(ctx_err.exception.exit_code, 4)
            self.assertIsNone(w_store.load(ref, f"mainline:{GL_REPO}"))

            # (c) Squash=True MR with empty squash_commit_sha & merge_commit_sha must NOT use FF fallback -> rc=4
            gl_squash_missing = _make_gitlab_http_forge(
                repo=GL_REPO,
                issue_payload=issue_payload,
                notes_payload=notes_payload,
                mr_iid=mr_iid,
                mr_payload={**base_mr, "squash": True},
                baseline_branch=baseline,
                baseline_tip=None,
                head_on_default=True,
            )
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with self.assertRaises(CommitStageError) as ctx_sq:
                    cmd_merge_mainline(args, gl_squash_missing, cfg, write_log=wl)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(ctx_sq.exception.exit_code, 4)
            self.assertIsNone(w_store.load(ref, f"mainline:{GL_REPO}"))


class TestTE9StoplossCloseAndPureBaselineAutoVoid(unittest.TestCase):
    """TE-9: Stoploss close (`暂停`/`放弃`) decouples baseline gate, partner auto-voids pure baseline alerts, non-baseline & `完成` remain strict."""

    def test_te9_partner_stoploss_all_steps_auto_voids_pure_baseline_alerts_and_passes_indep_checker(self) -> None:
        for close_result in ("暂停", "放弃"):
            with self.subTest(result=close_result):
                with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
                    root = Path(td)
                    baseline = "loop/org+app-1-main"
                    fx = _seed_issue_fixture(
                        root,
                        baseline_tip=UNLINKED_PUSH,
                        ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                        commits=[
                            {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                            {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                        ],
                        with_stage5=False,
                    )
                    forge: FakeForge = fx["forge"]
                    ref: str = fx["ref"]

                    patrol_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "patrol",
                            "key": "patrol:1",
                            "by": "巡检",
                            "stage": "",
                            "refs": [],
                            "finding": "对账不符",
                            "target": "issue",
                            "evidence": [
                                {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                            ],
                        },
                        at="2026-12-12T10:01:00Z",
                    )
                    patrol_bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:patrol:1",
                            "by": "调度",
                            "stage": "",
                            "refs": ["patrol:1"],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:patrol:1",
                        },
                        at="2026-12-12T10:01:01Z",
                    )
                    direct_bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                            "by": "调度",
                            "stage": "",
                            "refs": [],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                        },
                        at="2026-12-12T10:01:02Z",
                    )

                    rc, out, err = _run_cli(
                        fx["partner_dir"],
                        fx["store_path"],
                        fx["config_path"],
                        ["close", "--issue", ref, "--result", close_result, "--reason", "人工止损", "--all-steps"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 0, (out, err))
                    payload = json.loads(out)
                    self.assertEqual(payload["status"], "已结束")
                    self.assertIs(payload["ended"], True)
                    self.assertEqual(payload["result"], close_result)
                    self.assertIn("WARNING:", err)
                    self.assertTrue(payload.get("baseline_warnings"))
                    self.assertTrue(
                        all(w.get("category") == "baseline_commits" for w in payload["baseline_warnings"])
                    )
                    voided_list = payload.get("voided_baseline_reconcile_comments") or []
                    voided_cids = [v["comment_id"] for v in voided_list]
                    self.assertEqual(set(voided_cids), {patrol_cid, patrol_bell_cid, direct_bell_cid})
                    # Bells are voided BEFORE patrols for crash-safe idempotency
                    self.assertLess(voided_cids.index(patrol_bell_cid), voided_cids.index(patrol_cid))

                    forge.refresh()
                    final_iss = forge.get_issue(ref)
                    self.assertEqual(final_iss["state"], "closed")
                    self.assertIn("loop:已结束", final_iss["labels"])

                    # Independent checker MUST pass with zero violations!
                    indep_checker.check_final_state(
                        forge.data,
                        root,
                        OWNER,
                        issue_filter=ref,
                        step=f"stoploss-all-steps-{close_result}",
                        write_log_entries=fx["wl"].load_all_entries(),
                    )

    def test_te9_partner_close_then_scheduler_close_steps_with_transient_baseline_error(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=UNLINKED_PUSH,
                ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                ],
                with_stage5=False,
            )
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            direct_bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:close-step:close_issue:baseline",
                    "by": "调度",
                    "stage": "",
                    "refs": [],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:close-step:close_issue:baseline",
                },
                at="2026-12-12T10:01:00Z",
            )

            # Step 1: Partner records `close(放弃)` (non --all-steps)
            rc1, out1, err1 = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "放弃", "--reason", "需求作废"],
                env_home=td,
            )
            self.assertEqual(rc1, 0, (out1, err1))
            p1 = json.loads(out1)
            self.assertEqual(p1["status"], "新记")
            self.assertIn("WARNING:", err1)
            self.assertTrue(p1.get("baseline_warnings"))
            self.assertEqual(
                [v["comment_id"] for v in p1.get("voided_baseline_reconcile_comments", [])],
                [direct_bell_cid],
            )

            # Step 2: Scheduler runs `close-step:close_issue` even under transient ForgeNetworkError on side-channel baseline probe
            with mock.patch(
                "xxn_lite_loop.commands_session.evaluate_issue_baseline_integrity",
                side_effect=ForgeNetworkError("transient timeout"),
            ):
                rc2, out2, err2 = _run_cli(
                    fx["sched_dir"],
                    fx["store_path"],
                    fx["config_path"],
                    ["close", "--action", f"close-step:{ref}:close_issue"],
                    env_home=td,
                )
            self.assertEqual(rc2, 0, (out2, err2))
            p2 = json.loads(out2)
            self.assertEqual(p2["status"], "新记")
            self.assertEqual(p2["step"], "close_issue")
            self.assertIn("WARNING:", err2)
            self.assertEqual(p2["baseline_warnings"][0]["status"], "unavailable")

            # Step 3: Scheduler runs `close-step:label_done` -> degrades baseline to warning, writes NO reconcile bell
            rc3, out3, err3 = _run_cli(
                fx["sched_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--action", f"close-step:{ref}:label_done"],
                env_home=td,
            )
            self.assertEqual(rc3, 0, (out3, err3))
            p3 = json.loads(out3)
            self.assertEqual(p3["status"], "新记")
            self.assertEqual(p3["step"], "label_done")
            self.assertIn("WARNING:", err3)
            self.assertTrue(p3.get("baseline_warnings"))

            forge.refresh()
            final_iss = forge.get_issue(ref)
            self.assertEqual(final_iss["state"], "closed")
            self.assertIn("loop:已结束", final_iss["labels"])

            indep_checker.check_final_state(
                forge.data,
                root,
                OWNER,
                issue_filter=ref,
                step="stoploss-two-step-abandon",
                write_log_entries=fx["wl"].load_all_entries(),
            )

    def test_te9_non_baseline_mismatches_non_baseline_bells_scheduler_i5_and_complete_close_stay_blocked(self) -> None:
        # (a) Live write_log & body_hash mismatches MUST still hard-block partner stoploss with zero writes
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            fx = _seed_issue_fixture(root, with_stage5=False, with_design=True)
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]
            # Tamper issue body -> body_hash mismatch
            forge.update_issue(ref, body="# Tampered body\n")
            comment_count_before = len(forge.get_issue(ref)["comments"])
            rc_body, _, err_body = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "stop", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_body, 1, err_body)
            self.assertEqual(len(forge.get_issue(ref)["comments"]), comment_count_before)

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge = fx["forge"]
            ref = fx["ref"]
            # Inject an unlogged comment -> write_log mismatch
            forge.add_comment(
                ref,
                render_record_comment(
                    fx["title"],
                    {"v": 1, "kind": "run", "key": "run:unlogged", "by": "搭档", "stage": "", "refs": [], "state": "off", "at": "2026-12-12T10:02:00Z"},
                    "unlogged",
                ),
                author=OWNER,
            )
            comment_count_before = len(forge.get_issue(ref)["comments"])
            rc_wl, _, err_wl = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "放弃", "--reason", "stop"],
                env_home=td,
            )
            self.assertEqual(rc_wl, 1, err_wl)
            self.assertEqual(len(forge.get_issue(ref)["comments"]), comment_count_before)

        # (b) Live worktree leftover MUST still hard-block partner stoploss
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            fx = _seed_issue_fixture(root, with_stage5=False)
            ref = fx["ref"]
            leftover_wt = root / "work" / "org+app-1" / "3.1#1" / "repo"
            leftover_wt.mkdir(parents=True, exist_ok=True)
            (leftover_wt / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
            rc_wt, _, err_wt = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "stop", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_wt, 1, err_wt)
            self.assertIn("worktrees", err_wt)

        # (c) Historical non-baseline & mixed reconcile patrols/bells MUST NEVER be auto-voided
        non_baseline_tags = [
            "close:42",
            f"close:{REPO}_loop/org+app-1-main,42",
            "close:body",
            "close:host",
            "close:receipt-intents",
            "close:brief_3.1#1",
            "close:worktree_org+app-1",
            "close:claim_claim_3.1#1_1",
            f"close:{REPO}_loop/org+app-1-main,body",
            "close:other/repo_loop/other+repo-1-main",
            # B3: Repo prefix with underscore MUST NOT match participating repo `org/app`
            f"close:{REPO}_tools_{REPO}_tools!72",
            f"close:{REPO}_1_{REPO}_1#2",
            f"close:{REPO}_arbitrary_suffix",
        ]
        for tag in non_baseline_tags:
            with self.subTest(non_baseline_tag=tag):
                with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
                    root = Path(td)
                    fx = _seed_issue_fixture(root, with_stage5=False)
                    forge = fx["forge"]
                    ref = fx["ref"]
                    bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:{tag}",
                            "by": "调度",
                            "stage": "",
                            "refs": [],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:{tag}",
                        },
                        at="2026-12-12T10:01:00Z",
                    )
                    rc_nb, out_nb, err_nb = _run_cli(
                        fx["partner_dir"],
                        fx["store_path"],
                        fx["config_path"],
                        ["close", "--issue", ref, "--result", "暂停", "--reason", "stop", "--all-steps"],
                        env_home=td,
                    )
                    self.assertEqual(rc_nb, 0, (out_nb, err_nb))
                    res_nb = json.loads(out_nb)
                    self.assertIs(res_nb["ended"], False)
                    self.assertEqual(res_nb["next_required"], "blocked")
                    self.assertNotIn("voided_baseline_reconcile_comments", res_nb)
                    forge.refresh()
                    iss_nb = forge.get_issue(ref)
                    self.assertEqual(iss_nb["state"], "open")
                    self.assertNotIn("loop:已结束", iss_nb["labels"])
                    self.assertFalse(
                        any(f'"void:{bell_cid}"' in c["body"] for c in iss_nb["comments"]),
                        f"non-baseline bell {tag} must NEVER be auto-voided",
                    )

        # (d) Mixed patrol (baseline_commits + body_hash) & its linked bell MUST NEVER be auto-voided
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge = fx["forge"]
            ref = fx["ref"]
            mixed_p_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": "patrol:mixed",
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": "baseline", "reason": "unlinked"},
                        {"category": "body_hash", "target": "body", "reason": "mismatch"},
                    ],
                },
                at="2026-12-12T10:01:00Z",
            )
            mixed_b_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:patrol:mixed",
                    "by": "调度",
                    "stage": "",
                    "refs": ["patrol:mixed"],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:patrol:mixed",
                },
                at="2026-12-12T10:01:01Z",
            )
            rc_m, out_m, err_m = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "stop", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_m, 0, (out_m, err_m))
            res_m = json.loads(out_m)
            self.assertIs(res_m["ended"], False)
            self.assertNotIn("voided_baseline_reconcile_comments", res_m)
            forge.refresh()
            comments_m = forge.get_issue(ref)["comments"]
            self.assertFalse(any(f'"void:{mixed_p_cid}"' in c["body"] for c in comments_m))
            self.assertFalse(any(f'"void:{mixed_b_cid}"' in c["body"] for c in comments_m))

        # (e) Scheduler MUST NEVER auto-void even pure-baseline reconcile alerts (I5 boundary)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=UNLINKED_PUSH,
                ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                ],
                with_stage5=False,
            )
            forge = fx["forge"]
            ref = fx["ref"]
            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {"kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [], "result": "暂停", "reason": "stop", "at_stage": "5"},
                at="2026-12-12T10:01:00Z",
            )
            bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:close:baseline",
                    "by": "调度",
                    "stage": "",
                    "refs": [],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:close:baseline",
                },
                at="2026-12-12T10:01:01Z",
            )
            rc_sc, out_sc, err_sc = _run_cli(
                fx["sched_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--action", f"close-step:{ref}:close_issue", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_sc, 0, (out_sc, err_sc))
            res_sc = json.loads(out_sc)
            self.assertIs(res_sc["ended"], False)
            self.assertNotIn("voided_baseline_reconcile_comments", res_sc)
            forge.refresh()
            self.assertFalse(any(f'"void:{bell_cid}"' in c["body"] for c in forge.get_issue(ref)["comments"]))

        # (f) `loop close --result 完成` MUST keep `check_baseline=True` hard block and NEVER auto-void!
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(
                root,
                baseline_tip=UNLINKED_PUSH,
                ancestry={STAGE_LANDED: [ANCHOR], UNLINKED_PUSH: [STAGE_LANDED]},
                commits=[
                    {"sha": STAGE_LANDED, "via_pr": True, "base_branch": baseline},
                    {"sha": UNLINKED_PUSH, "parents": [STAGE_LANDED]},
                ],
            )
            forge = fx["forge"]
            ref = fx["ref"]
            # Even if mainline landing is mocked verified, baseline integrity still blocks close(完成)!
            r_obj = forge.data["repos"][REPO]
            r_obj["default_branch_head"] = MAINLINE_LANDED
            r_obj["default_branch_commits"] = [ANCHOR, MAINLINE_LANDED]
            r_obj["ancestry"][MAINLINE_LANDED] = [ANCHOR, UNLINKED_PUSH]
            r_obj["extra_prs"] = [
                {
                    "repo": REPO,
                    "pr": f"{REPO}#88",
                    "head": UNLINKED_PUSH,
                    "head_branch": baseline,
                    "base_branch": "main",
                    "same_repo": True,
                    "state": "merged",
                    "merged": True,
                    "squash": True,
                    "landed_sha": MAINLINE_LANDED,
                    "merged_at": "2026-12-12T10:02:00Z",
                }
            ]
            forge.save()

            rc_done, _, err_done = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "完成", "--reason", "try complete", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_done, 1, err_done)
            self.assertIn("对账不符", err_done)

    def test_te9_r1_b1_patrol_key_reuse_never_auto_voids_old_mixed_bell(self) -> None:
        """B1 regression: reused patrol key after voiding a mixed patrol MUST NOT cause the old mixed bell to be voided."""
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            reused_key = "patrol:issue:对账不符:1"
            old_mixed_patrol_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": reused_key,
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"},
                        {"category": "body_hash", "target": "body", "reason": "body drift"},
                    ],
                },
                at="2026-12-12T10:01:00Z",
            )
            old_mixed_bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:{reused_key}",
                    "by": "调度",
                    "stage": "",
                    "refs": [reused_key],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:{reused_key}",
                },
                at="2026-12-12T10:01:01Z",
            )
            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "void",
                    "key": f"void:{old_mixed_patrol_cid}",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "comment": old_mixed_patrol_cid,
                    "reason": "作废旧巡检",
                },
                at="2026-12-12T10:01:02Z",
            )
            new_pure_patrol_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": reused_key,
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                    ],
                },
                at="2026-12-12T10:01:03Z",
            )

            rc, out, err = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "stop", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc, 0, (out, err))
            payload = json.loads(out)
            self.assertIs(payload["ended"], False)
            self.assertEqual(payload["next_required"], "blocked")
            voided_cids = [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])]
            self.assertEqual(voided_cids, [new_pure_patrol_cid])
            self.assertNotIn(old_mixed_bell_cid, voided_cids)

            forge.refresh()
            iss = forge.get_issue(ref)
            self.assertEqual(iss["state"], "open")
            self.assertFalse(any(f'"void:{old_mixed_bell_cid}"' in c["body"] for c in iss["comments"]))

    def test_te9_r1_b2_close_persists_before_void_so_midway_failure_never_reopens_scheduling(self) -> None:
        """B2 regression: `close` MUST persist BEFORE `void` so an interrupted void never loses the stop condition."""
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                    "by": "调度",
                    "stage": "",
                    "refs": [],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                },
                at="2026-12-12T10:01:00Z",
            )

            orig_add = FakeForge.add_comment

            def _fail_void_before_send(self_ff: Any, issue_ref: str, body: str, **kwargs: Any) -> Any:
                if '"kind":"void"' in body:
                    raise ForgeNetworkError("pre-send failure on void", sent=False)
                return orig_add(self_ff, issue_ref, body, **kwargs)

            with mock.patch.object(FakeForge, "add_comment", _fail_void_before_send):
                rc_fail, out_fail, err_fail = _run_cli(
                    fx["partner_dir"],
                    fx["store_path"],
                    fx["config_path"],
                    ["close", "--issue", ref, "--result", "放弃", "--reason", "止损放弃", "--all-steps"],
                    env_home=td,
                )
            self.assertEqual(rc_fail, 3, (out_fail, err_fail))
            err_payload = json.loads(out_fail)
            self.assertEqual(err_payload["failed_step"], "void_baseline_reconcile")
            self.assertIn("close_record", err_payload["completed_steps"])
            self.assertTrue(err_payload["landed_comment_ids"])

            # Verify `close(放弃)` is ALREADY persisted and scheduler CANNOT resume normal delivery!
            forge.refresh()
            folded_mid = fold_issue(forge.get_issue(ref), OWNER)
            self.assertIsNotNone(folded_mid.close)
            assert folded_mid.close is not None
            self.assertEqual(folded_mid.close["result"], "放弃")
            self.assertEqual(issue_lifecycle(folded_mid), "收尾中")
            acts_mid, _ = evaluate_issue(folded_mid, {"owner": OWNER, "repos": [REPO]})
            self.assertFalse(any(a.get("type") in {"开会话", "记确认"} for a in acts_mid), acts_mid)

            # Verbatim retry finishes voiding the bell and closes to `loop:已结束` cleanly
            rc_retry, out_retry, err_retry = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "放弃", "--reason", "止损放弃", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc_retry, 0, (out_retry, err_retry))
            retry_payload = json.loads(out_retry)
            self.assertIs(retry_payload["ended"], True)
            self.assertEqual(
                [v["comment_id"] for v in retry_payload.get("voided_baseline_reconcile_comments", [])],
                [bell_cid],
            )
            forge.refresh()
            indep_checker.check_final_state(
                forge.data,
                root,
                OWNER,
                issue_filter=ref,
                step="b2-retry-recovery",
                write_log_entries=fx["wl"].load_all_entries(),
            )

    def test_te9_r1_b4_sent_timeout_reconciles_landed_void_or_fails_closed_rc4(self) -> None:
        """B4 regression: `sent=True` timeout after platform saved `void` reconciles write_log when re-read succeeds,
        or returns rc=4 (never misleading rc=3) when platform stays unreachable."""
        for mode_flags in ([], ["--all-steps"]):
            with self.subTest(mode="all-steps" if mode_flags else "single-step"):
                with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
                    root = Path(td)
                    baseline = "loop/org+app-1-main"
                    fx = _seed_issue_fixture(root, with_stage5=False)
                    forge: FakeForge = fx["forge"]
                    ref: str = fx["ref"]

                    bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                            "by": "调度",
                            "stage": "",
                            "refs": [],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                        },
                        at="2026-12-12T10:01:00Z",
                    )

                    orig_add = FakeForge.add_comment

                    def _save_then_timeout_on_void(self_ff: Any, issue_ref: str, body: str, **kwargs: Any) -> Any:
                        created = orig_add(self_ff, issue_ref, body, **kwargs)
                        if '"kind":"void"' in body:
                            raise ForgeNetworkError("simulated POST response timeout after save", sent=True)
                        return created

                    with mock.patch.object(FakeForge, "add_comment", _save_then_timeout_on_void):
                        rc, out, err = _run_cli(
                            fx["partner_dir"],
                            fx["store_path"],
                            fx["config_path"],
                            ["close", "--issue", ref, "--result", "暂停", "--reason", "超时自愈", *mode_flags],
                            env_home=td,
                        )
                    self.assertEqual(rc, 0, (out, err))
                    payload = json.loads(out)
                    self.assertEqual(
                        [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])],
                        [bell_cid],
                    )
                    forge.refresh()
                    rep = reconcile_issue(
                        forge.get_issue(ref), OWNER, write_log=fx["wl"], forge=forge, config={"owner": OWNER, "repos": [REPO]}
                    )
                    self.assertTrue(rep.ok, rep.mismatches)
                    if mode_flags:
                        self.assertIs(payload["ended"], True)
                        indep_checker.check_final_state(
                            forge.data,
                            root,
                            OWNER,
                            issue_filter=ref,
                            step="b4-self-healed",
                            write_log_entries=fx["wl"].load_all_entries(),
                        )

        # Subcase: platform saves `void` then times out (`sent=True`), AND subsequent re-read ALSO fails -> MUST return rc=4 (NOT rc=3!)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge = fx["forge"]
            ref = fx["ref"]

            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                    "by": "调度",
                    "stage": "",
                    "refs": [],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                },
                at="2026-12-12T10:01:00Z",
            )

            orig_add = FakeForge.add_comment
            orig_get = FakeForge.get_issue
            void_timed_out = {"hit": False}

            def _save_then_timeout_and_break_reread(self_ff: Any, issue_ref: str, body: str, **kwargs: Any) -> Any:
                created = orig_add(self_ff, issue_ref, body, **kwargs)
                if '"kind":"void"' in body:
                    void_timed_out["hit"] = True
                    raise ForgeNetworkError("simulated POST response timeout after save", sent=True)
                return created

            def _fail_get_after_timeout(self_ff: Any, issue_ref: str) -> Any:
                if void_timed_out["hit"]:
                    raise ForgeError("platform unreachable during probe")
                return orig_get(self_ff, issue_ref)

            with (
                mock.patch.object(FakeForge, "add_comment", _save_then_timeout_and_break_reread),
                mock.patch.object(FakeForge, "get_issue", _fail_get_after_timeout),
            ):
                rc_u, out_u, err_u = _run_cli(
                    fx["partner_dir"],
                    fx["store_path"],
                    fx["config_path"],
                    ["close", "--issue", ref, "--result", "放弃", "--reason", "断网未明", "--all-steps"],
                    env_home=td,
                )
            self.assertEqual(rc_u, 4, (out_u, err_u))
            u_payload = json.loads(out_u)
            self.assertEqual(u_payload["exit_code"], 4)
            self.assertIn("loop reconcile", u_payload["recovery"])
            self.assertTrue(u_payload["landed_comment_ids"])

    def test_te9_single_step_stoploss_retry_reuses_close_and_rejects_result_conflict(self) -> None:
        """Single-step stoploss retry preserves close-before-void, reuses same-result active close (no close:2),
        and rejects conflicting results with zero writes."""
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            patrol_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": "patrol:1",
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                    ],
                },
                at="2026-12-12T10:01:00Z",
            )
            bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:patrol:1",
                    "by": "调度",
                    "stage": "",
                    "refs": ["patrol:1"],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:patrol:1",
                },
                at="2026-12-12T10:01:01Z",
            )

            orig_add = FakeForge.add_comment

            def _fail_void_before_send(self_ff: Any, issue_ref: str, body: str, **kwargs: Any) -> Any:
                if '"kind":"void"' in body:
                    raise ForgeNetworkError("pre-send failure on void", sent=False)
                return orig_add(self_ff, issue_ref, body, **kwargs)

            # 1) Single-step stoploss persists close:1 BEFORE void fails with sent=False (rc=3)
            with mock.patch.object(FakeForge, "add_comment", _fail_void_before_send):
                rc_fail, out_fail, err_fail = _run_cli(
                    fx["partner_dir"],
                    fx["store_path"],
                    fx["config_path"],
                    ["close", "--issue", ref, "--result", "暂停", "--reason", "单步止损"],
                    env_home=td,
                )
            self.assertEqual(rc_fail, 3, (out_fail, err_fail))
            err_payload = json.loads(out_fail)
            self.assertEqual(err_payload["failed_step"], "void_baseline_reconcile")
            self.assertIn("close_record", err_payload["completed_steps"])
            self.assertTrue(err_payload["landed_comment_ids"])

            forge.refresh()
            folded_mid = fold_issue(forge.get_issue(ref), OWNER)
            self.assertIsNotNone(folded_mid.close)
            assert folded_mid.close is not None
            self.assertEqual(folded_mid.close["key"], "close:1")
            self.assertEqual(folded_mid.close["result"], "暂停")
            self.assertEqual(issue_lifecycle(folded_mid), "收尾中")
            acts_mid, _ = evaluate_issue(folded_mid, {"owner": OWNER, "repos": [REPO]})
            self.assertFalse(any(a.get("type") in {"开会话", "记确认"} for a in acts_mid), acts_mid)

            # 2) Conflicting result MUST be rejected rc=1 with ZERO writes (no close:2, no void)
            comments_before_conflict = len(forge.get_issue(ref)["comments"])
            rc_conf, _, err_conf = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "放弃", "--reason", "冲突改结果"],
                env_home=td,
            )
            self.assertEqual(rc_conf, 1, err_conf)
            self.assertIn("冲突", err_conf)
            forge.refresh()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), comments_before_conflict)

            # 3) Verbatim single-step retry reuses active close:1 (NO close:2!) and voids missing pure-baseline targets
            rc_retry, out_retry, err_retry = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "单步止损"],
                env_home=td,
            )
            self.assertEqual(rc_retry, 0, (out_retry, err_retry))
            retry_payload = json.loads(out_retry)
            self.assertEqual(retry_payload["status"], "已存在")
            self.assertEqual(retry_payload["key"], "close:1")
            voided_cids = [v["comment_id"] for v in retry_payload.get("voided_baseline_reconcile_comments", [])]
            self.assertEqual(voided_cids, [bell_cid, patrol_cid])

            forge.refresh()
            close_keys = [
                r["key"]
                for r in fold_issue(forge.get_issue(ref), OWNER).records
                if r.get("kind") == "close"
            ]
            self.assertEqual(close_keys, ["close:1"])

            # 4) A further idempotent single-step retry writes ZERO additional comments
            comments_after_retry = len(forge.get_issue(ref)["comments"])
            rc_idem, out_idem, err_idem = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "单步止损"],
                env_home=td,
            )
            self.assertEqual(rc_idem, 0, (out_idem, err_idem))
            idem_payload = json.loads(out_idem)
            self.assertEqual(idem_payload["status"], "已存在")
            self.assertEqual(idem_payload["key"], "close:1")
            self.assertNotIn("voided_baseline_reconcile_comments", idem_payload)
            forge.refresh()
            self.assertEqual(len(forge.get_issue(ref)["comments"]), comments_after_retry)

            # 5) Scheduler completes close steps and indep_checker passes with zero violations
            rc_s1, out_s1, err_s1 = _run_cli(
                fx["sched_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--action", f"close-step:{ref}:close_issue"],
                env_home=td,
            )
            self.assertEqual(rc_s1, 0, (out_s1, err_s1))
            rc_s2, out_s2, err_s2 = _run_cli(
                fx["sched_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--action", f"close-step:{ref}:label_done"],
                env_home=td,
            )
            self.assertEqual(rc_s2, 0, (out_s2, err_s2))
            forge.refresh()
            indep_checker.check_final_state(
                forge.data,
                root,
                OWNER,
                issue_filter=ref,
                step="single-step-stoploss-retry-reuse",
                write_log_entries=fx["wl"].load_all_entries(),
            )

    def test_te9_sent_timeout_readback_strictly_verifies_refs_stage_and_rendered_body(self) -> None:
        """`sent=True` timeout readback must verify full refs, stage, and rendered body across single-step and
        `--all-steps` for both `close` and `void`: mismatches return rc=4 without logging or advancing; exact matches succeed."""
        orig_add = FakeForge.add_comment

        def _mutate_comment_body(raw_body: str, mutation: str) -> str:
            if mutation == "refs":
                assert '"refs":[]' in raw_body, raw_body
                return raw_body.replace('"refs":[]', '"refs":["intake"]', 1)
            if mutation == "stage":
                assert '"stage":""' in raw_body, raw_body
                return raw_body.replace('"stage":""', '"stage":"3.2"', 1)
            if mutation == "body":
                parts = raw_body.split("\n\n")
                assert len(parts) >= 3, raw_body
                parts[1] = "被篡改的可见摘要正文"
                return "\n\n".join(parts)
            raise AssertionError(f"unknown mutation: {mutation}")

        # (1) Mismatch cases: 4 combinations x 3 mutations -> MUST return rc=4, never log foreign comment, never advance
        for mode_flags in ([], ["--all-steps"]):
            mode_label = "all-steps" if mode_flags else "single-step"
            for target_kind in ("close", "void"):
                for mutation in ("refs", "stage", "body"):
                    with self.subTest(mode=mode_label, target_kind=target_kind, mutation=mutation):
                        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                            os.environ, {"XXN_LOOP_HOME": td}, clear=False
                        ):
                            root = Path(td)
                            baseline = "loop/org+app-1-main"
                            fx = _seed_issue_fixture(root, with_stage5=False)
                            forge: FakeForge = fx["forge"]
                            ref: str = fx["ref"]

                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": [],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                                },
                                at="2026-12-12T10:01:00Z",
                            )

                            mutated_cid_holder: dict[str, int | None] = {"cid": None}

                            def _save_mutated_then_timeout(
                                self_ff: Any, issue_ref: str, body: str, **kwargs: Any
                            ) -> Any:
                                if f'"kind":"{target_kind}"' in body:
                                    tampered = _mutate_comment_body(body, mutation)
                                    created = orig_add(self_ff, issue_ref, tampered, **kwargs)
                                    mutated_cid_holder["cid"] = int(created["id"])
                                    raise ForgeNetworkError("simulated POST timeout after foreign save", sent=True)
                                return orig_add(self_ff, issue_ref, body, **kwargs)

                            with mock.patch.object(FakeForge, "add_comment", _save_mutated_then_timeout):
                                rc, out, err = _run_cli(
                                    fx["partner_dir"],
                                    fx["store_path"],
                                    fx["config_path"],
                                    ["close", "--issue", ref, "--result", "暂停", "--reason", "严格回读校验", *mode_flags],
                                    env_home=td,
                                )

                            self.assertEqual(rc, 4, (out, err))
                            payload = json.loads(out)
                            self.assertEqual(payload["exit_code"], 4)
                            self.assertIn("loop reconcile", payload["recovery"])

                            mutated_cid = mutated_cid_holder["cid"]
                            self.assertIsNotNone(mutated_cid)
                            logged_cids = {
                                int(e["comment_id"])
                                for e in fx["wl"].load_all_entries()
                                if e.get("comment_id") is not None
                            }
                            self.assertNotIn(mutated_cid, logged_cids)

                            forge.refresh()
                            iss = forge.get_issue(ref)
                            self.assertEqual(iss["state"], "open")
                            self.assertNotIn("loop:已结束", iss["labels"])
                            if target_kind == "close":
                                self.assertFalse(
                                    any('"kind":"void"' in c["body"] for c in iss["comments"]),
                                    "must not proceed to void when close readback is uncertain",
                                )

        # (2) Exact-match control: `sent=True` timeout on `close` with unmodified comment MUST recover & succeed (rc=0)
        for mode_flags in ([], ["--all-steps"]):
            mode_label = "all-steps" if mode_flags else "single-step"
            with self.subTest(exact_close_recovery_mode=mode_label):
                with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                    os.environ, {"XXN_LOOP_HOME": td}, clear=False
                ):
                    root = Path(td)
                    baseline = "loop/org+app-1-main"
                    fx = _seed_issue_fixture(root, with_stage5=False)
                    forge = fx["forge"]
                    ref = fx["ref"]

                    bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                            "by": "调度",
                            "stage": "",
                            "refs": [],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                        },
                        at="2026-12-12T10:01:00Z",
                    )

                    def _save_exact_close_then_timeout(
                        self_ff: Any, issue_ref: str, body: str, **kwargs: Any
                    ) -> Any:
                        created = orig_add(self_ff, issue_ref, body, **kwargs)
                        if '"kind":"close"' in body:
                            raise ForgeNetworkError("simulated POST response timeout after exact close save", sent=True)
                        return created

                    with mock.patch.object(FakeForge, "add_comment", _save_exact_close_then_timeout):
                        rc, out, err = _run_cli(
                            fx["partner_dir"],
                            fx["store_path"],
                            fx["config_path"],
                            ["close", "--issue", ref, "--result", "暂停", "--reason", "收尾超时自愈", *mode_flags],
                            env_home=td,
                        )
                    self.assertEqual(rc, 0, (out, err))
                    payload = json.loads(out)
                    self.assertEqual(payload["key"], "close:1")
                    self.assertEqual(
                        [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])],
                        [bell_cid],
                    )
                    forge.refresh()
                    rep = reconcile_issue(
                        forge.get_issue(ref), OWNER, write_log=fx["wl"], forge=forge, config={"owner": OWNER, "repos": [REPO]}
                    )
                    self.assertTrue(rep.ok, rep.mismatches)
                    if mode_flags:
                        self.assertIs(payload["ended"], True)
                        indep_checker.check_final_state(
                            forge.data,
                            root,
                            OWNER,
                            issue_filter=ref,
                            step="close-exact-timeout-self-healed",
                            write_log_entries=fx["wl"].load_all_entries(),
                        )

    def test_te9_b1_tampered_voided_mixed_patrol_never_auto_voids_bell(self) -> None:
        """B1 regression: editing a voided mixed patrol's remote body to pure baseline MUST NOT auto-void its bell."""
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XXN_LOOP_HOME": td}, clear=False):
            root = Path(td)
            baseline = "loop/org+app-1-main"
            fx = _seed_issue_fixture(root, with_stage5=False)
            forge: FakeForge = fx["forge"]
            ref: str = fx["ref"]

            mixed_patrol_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "patrol",
                    "key": "patrol:issue:对账不符:1",
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"},
                        {"category": "body_hash", "target": "body", "reason": "tampered"},
                    ],
                },
                at="2026-12-12T10:01:00Z",
            )
            bell_cid = _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "bell",
                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                    "by": "调度",
                    "stage": "",
                    "refs": ["patrol:issue:对账不符:1"],
                    "to": "搭档",
                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                },
                at="2026-12-12T10:01:01Z",
            )
            _append_logged_record(
                forge,
                fx["wl"],
                ref,
                fx["title"],
                {
                    "kind": "void",
                    "key": f"void:{mixed_patrol_cid}",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "comment": mixed_patrol_cid,
                    "reason": "作废巡检",
                },
                at="2026-12-12T10:01:02Z",
            )

            # Tamper the voided remote patrol comment to look like pure baseline_commits (write_log keeps original digest)
            tampered_body = render_record_comment(
                fx["title"],
                {
                    "v": 1,
                    "kind": "patrol",
                    "key": "patrol:issue:对账不符:1",
                    "by": "巡检",
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": [
                        {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                    ],
                    "at": "2026-12-12T10:01:00Z",
                },
                "patrol",
            )
            for c in forge.data["repos"][REPO]["issues"]["1"]["comments"]:
                if int(c["id"]) == mixed_patrol_cid:
                    c["body"] = tampered_body
            forge.save()

            rc, out, err = _run_cli(
                fx["partner_dir"],
                fx["store_path"],
                fx["config_path"],
                ["close", "--issue", ref, "--result", "暂停", "--reason", "止损", "--all-steps"],
                env_home=td,
            )
            self.assertEqual(rc, 0, (out, err))
            payload = json.loads(out)
            self.assertIs(payload["ended"], False)
            self.assertEqual(payload["next_required"], "blocked")
            self.assertNotIn("voided_baseline_reconcile_comments", payload)
            forge.refresh()
            iss = forge.get_issue(ref)
            self.assertEqual(iss["state"], "open")
            self.assertFalse(any(f'"void:{bell_cid}"' in c["body"] for c in iss["comments"]))

    def test_te9_b2_sent_timeout_readback_binds_send_time_title(self) -> None:
        """B2 regression: when issue title changes A -> B between POST and timeout re-read, original comment A recovers
        while foreign comment with title B is rejected rc=4 without logging."""
        orig_add = FakeForge.add_comment
        new_title = "S2-Test-Renamed-B"

        for target_kind in ("close", "void"):
            for remote_matches_sent in (True, False):
                with self.subTest(target_kind=target_kind, remote_matches_sent=remote_matches_sent):
                    with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                        os.environ, {"XXN_LOOP_HOME": td}, clear=False
                    ):
                        root = Path(td)
                        baseline = "loop/org+app-1-main"
                        fx = _seed_issue_fixture(root, with_stage5=False)
                        forge: FakeForge = fx["forge"]
                        ref: str = fx["ref"]
                        old_title: str = fx["title"]

                        bell_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            old_title,
                            {
                                "kind": "bell",
                                "key": f"bell:reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                                "by": "调度",
                                "stage": "",
                                "refs": [],
                                "to": "搭档",
                                "for": f"reconcile-mismatch:{ref}:close:{REPO}_{baseline}",
                            },
                            at="2026-12-12T10:01:00Z",
                        )

                        saved_cid_holder: dict[str, int | None] = {"cid": None}

                        def _rename_on_timeout(
                            self_ff: Any, issue_ref: str, body: str, **kwargs: Any
                        ) -> Any:
                            if f'"kind":"{target_kind}"' in body:
                                stored_body = body if remote_matches_sent else body.replace(old_title, new_title, 1)
                                created = orig_add(self_ff, issue_ref, stored_body, **kwargs)
                                saved_cid_holder["cid"] = int(created["id"])
                                self_ff.data["repos"][REPO]["issues"]["1"]["title"] = new_title
                                self_ff.save()
                                raise ForgeNetworkError("simulated timeout with concurrent title rename", sent=True)
                            return orig_add(self_ff, issue_ref, body, **kwargs)

                        with mock.patch.object(FakeForge, "add_comment", _rename_on_timeout):
                            rc, out, err = _run_cli(
                                fx["partner_dir"],
                                fx["store_path"],
                                fx["config_path"],
                                ["close", "--issue", ref, "--result", "暂停", "--reason", "标题变更超时测试", "--all-steps"],
                                env_home=td,
                            )

                        if remote_matches_sent:
                            self.assertEqual(rc, 0, (out, err))
                            payload = json.loads(out)
                            self.assertIs(payload["ended"], True)
                            self.assertEqual(
                                [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])],
                                [bell_cid],
                            )
                            forge.refresh()
                            rep = reconcile_issue(
                                forge.get_issue(ref),
                                OWNER,
                                write_log=fx["wl"],
                                forge=forge,
                                config={"owner": OWNER, "repos": [REPO]},
                            )
                            self.assertTrue(rep.ok, rep.mismatches)
                        else:
                            self.assertEqual(rc, 4, (out, err))
                            payload = json.loads(out)
                            self.assertEqual(payload["exit_code"], 4)
                            self.assertIn("loop reconcile", payload["recovery"])
                            logged_cids = {
                                int(e["comment_id"])
                                for e in fx["wl"].load_all_entries()
                                if e.get("comment_id") is not None
                            }
                            self.assertNotIn(saved_cid_holder["cid"], logged_cids)
                            forge.refresh()
                            self.assertEqual(forge.get_issue(ref)["state"], "open")

    def test_te9_b3_undo_void_restores_pure_baseline_patrol_so_bell_auto_voids(self) -> None:
        """B3 regression: after patrol -> void(patrol) -> void(void) -> bell, pure-baseline bell auto-voids
        while mixed patrol bell stays blocked."""
        for is_pure in (True, False):
            with self.subTest(is_pure=is_pure):
                with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                    os.environ, {"XXN_LOOP_HOME": td}, clear=False
                ):
                    root = Path(td)
                    baseline = "loop/org+app-1-main"
                    fx = _seed_issue_fixture(root, with_stage5=False)
                    forge: FakeForge = fx["forge"]
                    ref: str = fx["ref"]

                    evidence = [{"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}]
                    if not is_pure:
                        evidence.append({"category": "body_hash", "target": "body", "reason": "mismatch"})

                    patrol_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "patrol",
                            "key": "patrol:issue:对账不符:1",
                            "by": "巡检",
                            "stage": "",
                            "refs": [],
                            "finding": "对账不符",
                            "target": "issue",
                            "evidence": evidence,
                        },
                        at="2026-12-12T10:01:00Z",
                    )
                    void1_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "void",
                            "key": f"void:{patrol_cid}",
                            "by": "搭档",
                            "stage": "",
                            "refs": [],
                            "comment": patrol_cid,
                            "reason": "误作废巡检",
                        },
                        at="2026-12-12T10:01:01Z",
                    )
                    _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "void",
                            "key": f"void:{void1_cid}",
                            "by": "搭档",
                            "stage": "",
                            "refs": [],
                            "comment": void1_cid,
                            "reason": "撤销误作废",
                        },
                        at="2026-12-12T10:01:02Z",
                    )
                    bell_cid = _append_logged_record(
                        forge,
                        fx["wl"],
                        ref,
                        fx["title"],
                        {
                            "kind": "bell",
                            "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                            "by": "调度",
                            "stage": "",
                            "refs": ["patrol:issue:对账不符:1"],
                            "to": "搭档",
                            "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                        },
                        at="2026-12-12T10:01:03Z",
                    )

                    rc, out, err = _run_cli(
                        fx["partner_dir"],
                        fx["store_path"],
                        fx["config_path"],
                        ["close", "--issue", ref, "--result", "暂停", "--reason", "撤销作废后止损", "--all-steps"],
                        env_home=td,
                    )
                    self.assertEqual(rc, 0, (out, err))
                    payload = json.loads(out)
                    if is_pure:
                        self.assertIs(payload["ended"], True)
                        voided_cids = [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])]
                        self.assertEqual(voided_cids, [bell_cid, patrol_cid])
                        forge.refresh()
                        indep_checker.check_final_state(
                            forge.data,
                            root,
                            OWNER,
                            issue_filter=ref,
                            step="b3-undo-void-pure-baseline",
                            write_log_entries=fx["wl"].load_all_entries(),
                        )
                    else:
                        self.assertIs(payload["ended"], False)
                        self.assertEqual(payload["next_required"], "blocked")
                        self.assertNotIn("voided_baseline_reconcile_comments", payload)
                        forge.refresh()
                        self.assertEqual(forge.get_issue(ref)["state"], "open")

    def test_te9_a_historical_logged_patrol_and_void_tampered_to_plain_text_stays_blocked(self) -> None:
        """Scenario A contrast: logged `< bell_cid` same-key patrol or linked void edited to plain text or deleted
        MUST fail-closed and keep the bell unvoided under both `--all-steps` (`暂停`) and single-step (`放弃`)."""
        for mode in ("intact", "plain_text_tamper", "remote_deleted"):
            for close_variant in ("all_steps_pause", "single_step_abandon"):
                with self.subTest(mode=mode, close_variant=close_variant):
                    with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                        os.environ, {"XXN_LOOP_HOME": td}, clear=False
                    ):
                        root = Path(td)
                        baseline = "loop/org+app-1-main"
                        fx = _seed_issue_fixture(root, with_stage5=False)
                        forge: FakeForge = fx["forge"]
                        ref: str = fx["ref"]

                        p1_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "patrol",
                                "key": "patrol:issue:对账不符:1",
                                "by": "巡检",
                                "stage": "",
                                "refs": [],
                                "finding": "对账不符",
                                "target": "issue",
                                "evidence": [
                                    {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                                ],
                            },
                            at="2026-12-12T10:01:00Z",
                        )
                        v1_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "void",
                                "key": f"void:{p1_cid}",
                                "by": "搭档",
                                "stage": "",
                                "refs": [],
                                "comment": p1_cid,
                                "reason": "作废旧纯基线巡检",
                            },
                            at="2026-12-12T10:01:01Z",
                        )
                        p2_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "patrol",
                                "key": "patrol:issue:对账不符:1",
                                "by": "巡检",
                                "stage": "",
                                "refs": [],
                                "finding": "对账不符",
                                "target": "issue",
                                "evidence": [
                                    {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"},
                                    {"category": "body_hash", "target": "body", "reason": "tampered"},
                                ],
                            },
                            at="2026-12-12T10:01:02Z",
                        )
                        bell_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "bell",
                                "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                "by": "调度",
                                "stage": "",
                                "refs": ["patrol:issue:对账不符:1"],
                                "to": "搭档",
                                "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                            },
                            at="2026-12-12T10:01:03Z",
                        )
                        _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "void",
                                "key": f"void:{p2_cid}",
                                "by": "搭档",
                                "stage": "",
                                "refs": [],
                                "comment": p2_cid,
                                "reason": "作废混合巡检",
                            },
                            at="2026-12-12T10:01:04Z",
                        )
                        _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "void",
                                "key": f"void:{v1_cid}",
                                "by": "搭档",
                                "stage": "",
                                "refs": [],
                                "comment": v1_cid,
                                "reason": "撤销对旧纯基线巡检的作废",
                            },
                            at="2026-12-12T10:01:05Z",
                        )

                        comments = forge.data["repos"][REPO]["issues"]["1"]["comments"]
                        if mode == "plain_text_tamper":
                            for c in comments:
                                if int(c["id"]) in (v1_cid, p2_cid):
                                    c["body"] = "普通文本（原结构化块已被移除）"
                            forge.save()
                        elif mode == "remote_deleted":
                            forge.data["repos"][REPO]["issues"]["1"]["comments"] = [
                                c for c in comments if int(c["id"]) not in (v1_cid, p2_cid)
                            ]
                            forge.save()

                        if close_variant == "all_steps_pause":
                            cli_args = ["close", "--issue", ref, "--result", "暂停", "--reason", "止损", "--all-steps"]
                        else:
                            cli_args = ["close", "--issue", ref, "--result", "放弃", "--reason", "单步止损"]

                        rc, out, err = _run_cli(
                            fx["partner_dir"],
                            fx["store_path"],
                            fx["config_path"],
                            cli_args,
                            env_home=td,
                        )
                        self.assertEqual(rc, 0, (out, err))
                        payload = json.loads(out)
                        forge.refresh()
                        iss = forge.get_issue(ref)
                        self.assertEqual(iss["state"], "open")
                        self.assertFalse(any(f'"void:{bell_cid}"' in c["body"] for c in iss["comments"]))
                        voided_cids = [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])]
                        self.assertNotIn(bell_cid, voided_cids)
                        if close_variant == "all_steps_pause":
                            self.assertIs(payload["ended"], False)
                            self.assertEqual(payload["next_required"], "blocked")

    def test_te9_b_unlogged_void_before_bell_trusted_revocation_matrix(self) -> None:
        """Scenario B contrast: unlogged `< bell_cid` void is ignored iff revoked before bell
        or globally revoked without touching the same-key patrol or its void chain; otherwise fail-closed."""
        cases = (
            ("unrelated_revoked_before_bell", True),
            ("unrelated_revoked_after_bell", True),
            ("related_revoked_before_bell", True),
            ("related_revoked_after_bell", False),
            ("chain_revoked_after_bell", False),
        )
        for case_name, expect_auto_void in cases:
            for close_variant in ("all_steps_pause", "single_step_abandon"):
                with self.subTest(case_name=case_name, close_variant=close_variant):
                    with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                        os.environ, {"XXN_LOOP_HOME": td}, clear=False
                    ):
                        root = Path(td)
                        baseline = "loop/org+app-1-main"
                        fx = _seed_issue_fixture(root, with_stage5=False)
                        forge: FakeForge = fx["forge"]
                        ref: str = fx["ref"]

                        other_comment = forge.add_comment(ref, "无关普通讨论评论")
                        other_cid = int(other_comment["id"])

                        p1_cid = _append_logged_record(
                            forge,
                            fx["wl"],
                            ref,
                            fx["title"],
                            {
                                "kind": "patrol",
                                "key": "patrol:issue:对账不符:1",
                                "by": "巡检",
                                "stage": "",
                                "refs": [],
                                "finding": "对账不符",
                                "target": "issue",
                                "evidence": [
                                    {"category": "baseline_commits", "target": f"{REPO}:{baseline}", "reason": "unlinked"}
                                ],
                            },
                            at="2026-12-12T10:01:00Z",
                        )

                        def _add_unlogged_void(target_cid: int, at: str) -> int:
                            body = render_record_comment(
                                fx["title"],
                                {
                                    "v": 1,
                                    "kind": "void",
                                    "key": f"void:{target_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": target_cid,
                                    "reason": "未记账作废",
                                    "at": at,
                                },
                                f"未记账作废 #{target_cid}",
                            )
                            return int(forge.add_comment(ref, body)["id"])

                        if case_name == "unrelated_revoked_before_bell":
                            unlogged_v_cid = _add_unlogged_void(other_cid, "2026-12-12T10:01:01Z")
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{unlogged_v_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": unlogged_v_cid,
                                    "reason": "在门铃前撤销未记账无关作废",
                                },
                                at="2026-12-12T10:01:02Z",
                            )
                            bell_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": ["patrol:issue:对账不符:1"],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                },
                                at="2026-12-12T10:01:03Z",
                            )
                        elif case_name == "unrelated_revoked_after_bell":
                            unlogged_v_cid = _add_unlogged_void(other_cid, "2026-12-12T10:01:01Z")
                            bell_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": ["patrol:issue:对账不符:1"],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                },
                                at="2026-12-12T10:01:02Z",
                            )
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{unlogged_v_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": unlogged_v_cid,
                                    "reason": "撤销未记账无关作废",
                                },
                                at="2026-12-12T10:01:03Z",
                            )
                        elif case_name == "related_revoked_before_bell":
                            v1_cid = _add_unlogged_void(p1_cid, "2026-12-12T10:01:01Z")
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{v1_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": v1_cid,
                                    "reason": "在门铃前撤销未记账作废",
                                },
                                at="2026-12-12T10:01:02Z",
                            )
                            bell_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": ["patrol:issue:对账不符:1"],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                },
                                at="2026-12-12T10:01:03Z",
                            )
                        elif case_name == "related_revoked_after_bell":
                            unlogged_v_cid = _add_unlogged_void(p1_cid, "2026-12-12T10:01:01Z")
                            bell_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": ["patrol:issue:对账不符:1"],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                },
                                at="2026-12-12T10:01:02Z",
                            )
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{unlogged_v_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": unlogged_v_cid,
                                    "reason": "事后撤销对巡检的未记账作废",
                                },
                                at="2026-12-12T10:01:03Z",
                            )
                        else:
                            v1_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{p1_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": p1_cid,
                                    "reason": "作废巡检",
                                },
                                at="2026-12-12T10:01:01Z",
                            )
                            unlogged_v_cid = _add_unlogged_void(v1_cid, "2026-12-12T10:01:02Z")
                            bell_cid = _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "bell",
                                    "key": f"bell:reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                    "by": "调度",
                                    "stage": "",
                                    "refs": ["patrol:issue:对账不符:1"],
                                    "to": "搭档",
                                    "for": f"reconcile-mismatch:{ref}:patrol:issue:对账不符:1",
                                },
                                at="2026-12-12T10:01:03Z",
                            )
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{unlogged_v_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": unlogged_v_cid,
                                    "reason": "事后撤销作废链上的未记账作废",
                                },
                                at="2026-12-12T10:01:04Z",
                            )
                            _append_logged_record(
                                forge,
                                fx["wl"],
                                ref,
                                fx["title"],
                                {
                                    "kind": "void",
                                    "key": f"void:{v1_cid}",
                                    "by": "搭档",
                                    "stage": "",
                                    "refs": [],
                                    "comment": v1_cid,
                                    "reason": "事后撤销对巡检的作废",
                                },
                                at="2026-12-12T10:01:05Z",
                            )

                        if close_variant == "all_steps_pause":
                            cli_args = ["close", "--issue", ref, "--result", "暂停", "--reason", "止损", "--all-steps"]
                        else:
                            cli_args = ["close", "--issue", ref, "--result", "放弃", "--reason", "单步止损"]

                        rc, out, err = _run_cli(
                            fx["partner_dir"],
                            fx["store_path"],
                            fx["config_path"],
                            cli_args,
                            env_home=td,
                        )
                        self.assertEqual(rc, 0, (out, err))
                        payload = json.loads(out)
                        voided_cids = [v["comment_id"] for v in payload.get("voided_baseline_reconcile_comments", [])]
                        forge.refresh()
                        iss = forge.get_issue(ref)
                        if expect_auto_void:
                            self.assertEqual(voided_cids, [bell_cid, p1_cid])
                            if close_variant == "all_steps_pause":
                                self.assertIs(payload["ended"], True)
                                self.assertEqual(iss["state"], "closed")
                                indep_checker.check_final_state(
                                    forge.data,
                                    root,
                                    OWNER,
                                    issue_filter=ref,
                                    step=f"te9-b-{case_name}",
                                    write_log_entries=fx["wl"].load_all_entries(),
                                )
                            else:
                                self.assertEqual(iss["state"], "open")
                                self.assertTrue(any(f'"void:{bell_cid}"' in c["body"] for c in iss["comments"]))
                        else:
                            self.assertNotIn(bell_cid, voided_cids)
                            self.assertEqual(iss["state"], "open")
                            self.assertFalse(any(f'"void:{bell_cid}"' in c["body"] for c in iss["comments"]))
                            if close_variant == "all_steps_pause":
                                self.assertIs(payload["ended"], False)
                                self.assertEqual(payload["next_required"], "blocked")


class TestTE10StructuralBoundaryInvariants(unittest.TestCase):
    """TE-10: Timeless structural boundary checks for S-2 disjoint ownership and version format."""

    def test_te10_disjoint_ownership_and_semver_format(self) -> None:
        self.assertRegex(xxn_lite_loop.__version__, r"^\d+\.\d+\.\d+")
        self.assertEqual(S2_EXCLUSIVE_FILES & S1_EXCLUSIVE_FILES, set())
        self.assertEqual(S2_EXCLUSIVE_FILES & ISSUE_189_FILES, set())
        self.assertEqual(S2_EXCLUSIVE_FILES & PROTECTED_CHECKER_AND_HEALTH_FILES, set())
        self.assertEqual((S1_EXCLUSIVE_FILES | S2_EXCLUSIVE_FILES) & ISSUE_189_FILES, set())
        self.assertEqual((S1_EXCLUSIVE_FILES | S2_EXCLUSIVE_FILES) & PROTECTED_CHECKER_AND_HEALTH_FILES, set())


if __name__ == "__main__":
    unittest.main()
