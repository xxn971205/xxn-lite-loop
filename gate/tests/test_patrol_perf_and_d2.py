"""Focused unit tests for Phase 4A:
- PatrolPreferences.interval_minutes (5..120, positional compat, template)
- Forge.list_loop_issues(..., include_comments=False) across FakeForge / GitHubForge / GitLabForge / MultiRepoForge
- patrol.py 2x comment elimination, ended_anchor (reconcile + view_tamper + log sha256 + closed watermark + live host_sessions + --issue + --dry-run)
- patrol.py takeover_pending first-read comment verification + corrupted/body anomalies + takeover_fingerprint 24h TTL + skip PR/baseline 404
- patrol.py skip PR hydration & baseline probe when no delivery/merge unit exists
- patrol.py no-H6 fallback `unverified_session_stale` reminder with cooldown (zero unverified 失联) + `interval_minutes` output
- wakeup.py exact 6 fields + event anchor `<issue_ref>:<record_key>` + `interval_minutes` injection
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.config_schema import (  # noqa: E402
    PATROL_FIELDS,
    PatrolPreferences,
    parse_preferences_yaml,
)
from xxn_lite_loop.config_template import render_config_template  # noqa: E402
from xxn_lite_loop.forge import UnavailableHostSessionStore  # noqa: E402
from xxn_lite_loop.forge_factory import MultiRepoForge  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.forge_http import HttpApiResponse  # noqa: E402
from xxn_lite_loop.patrol import PatrolRuntimeStore, cmd_patrol  # noqa: E402
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.wakeup import build_wakeup_signals  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import _sync_labels_and_ledger  # noqa: E402

OWNER = "alice"
REPO = "org/app"

VALID_DESIGN = """# 需求

## 需求目标
目标

## 范围
### 做
- 项1
### 不做
- 无

## 验收标准
- AC-1 标准1

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 场景1 | 步骤1 | 期望1 | 单测 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 实现 | 判定1 | org/app |

## 涉及仓库
- 主仓：org/app
"""


class _CountingRealLikeForge:
    """Protocol-only non-self-hydrated wrapper counting exact API calls made by patrol."""

    self_hydrated_prs = False

    def __init__(self, inner: FakeForge, fallback_dir: Path) -> None:
        self.queries = []
        self._inner = inner
        self._fallback_dir = fallback_dir
        self.counts: dict[str, int] = {
            "list_loop_issues_with_comments": 0,
            "list_loop_issues_meta_only": 0,
            "get_issue": 0,
            "get_pr": 0,
            "find_prs": 0,
            "inspect_baseline_integrity": 0,
            "inspect_mainline_landing": 0,
        }

    def reset_counts(self) -> None:
        for k in self.counts:
            self.counts[k] = 0

    def local_fallback_dir(self) -> Path:
        return self._fallback_dir

    def refresh(self) -> None:
        self._inner.refresh()

    def list_loop_issues(
        self, repos: Any, owner: str, *, include_ended: bool = False, include_comments: bool = True
    ) -> list[dict[str, Any]]:
        if include_comments:
            self.counts["list_loop_issues_with_comments"] += 1
        else:
            self.counts["list_loop_issues_meta_only"] += 1
        return self._inner.list_loop_issues(
            repos, owner, include_ended=include_ended, include_comments=include_comments
        )

    def list_loop_issues_by_state(self, repos, owner, **kwargs):
        if REPO in repos:
            self.queries.append((kwargs["state"], kwargs.get("updated_since")))
        return self._inner.list_loop_issues_by_state(repos, owner, **kwargs)

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        self.counts["get_issue"] += 1
        iss = dict(self._inner.get_issue(issue_ref))
        iss["prs"] = {}
        iss["merged_prs"] = {}
        return iss

    def add_comment(self, issue_ref: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._inner.add_comment(issue_ref, *args, **kwargs)

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        return self._inner.update_comment(issue_ref, comment_id, body)

    def update_issue(self, issue_ref: str, **kwargs: Any) -> dict[str, Any]:
        return self._inner.update_issue(issue_ref, **kwargs)

    def get_pr(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.counts["get_pr"] += 1
        return self._inner.get_pr(*args, **kwargs)

    def find_prs(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.counts["find_prs"] += 1
        return self._inner.find_prs(*args, **kwargs)

    def inspect_baseline_integrity(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.counts["inspect_baseline_integrity"] += 1
        return self._inner.inspect_baseline_integrity(*args, **kwargs)

    def inspect_mainline_landing(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.counts["inspect_mainline_landing"] += 1
        return self._inner.inspect_mainline_landing(*args, **kwargs)

    def query_sessions(self) -> Any:
        return self._inner.query_sessions()

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        return self._inner.get_session(fq_brief_key)

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        return self._inner.is_session_running_on_host(fq_brief_key)

    def terminate_session(self, fq_brief_key: str) -> bool:
        return self._inner.terminate_session(fq_brief_key)


class TestPatrolIntervalAndWakeup(unittest.TestCase):
    def test_bad_timestamps_keep_reminders_and_handoff_json_safe(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from xxn_lite_loop import patrol_runtime as runtime

        now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        ref = "org/app#1"
        options = dict(thresholds=runtime._patrol_thresholds({}), rt_all={}, now_dt=now)
        for stamp in (None, "invalid", "9999-12-31T23:59:59-12:00", "2026-01-01T10:30:00Z"):
            record = {"key": "ask:设计:2#1", "at": stamp}
            folded = SimpleNamespace(ref=ref, records=[record], by_key={"pending": record},
                                     issue={}, run={"state": "on"}, close=None, takeover_pending=False,
                                     unit_attempts={}, active_unanswered_asks=[record])
            brief = SimpleNamespace(brief={"at": stamp, "key": "brief:2#1"}, attempt=1)
            with mock.patch.object(runtime, "all_running_briefs", return_value=[("2", brief)]):
                stale, _ = runtime._collect_unverified_session_stale_reminders(
                    folded, folded_before_patrol_write=folded, pending_stop_fn=None, **options
                )
            next_out = {"actions": [{"issue": ref, "key": "task"}],
                        "waiting": [{"issue": ref, "on": "搭档", "ref": "pending"}]}
            with mock.patch.object(runtime, "loop_next", return_value=next_out), mock.patch.object(
                runtime, "all_running_briefs", return_value=[]
            ):
                bells, _, _, stop, handoff = runtime._collect_time_based_reminders_and_handoff(
                    hydrated_issues=[], folded_by_ref={ref: folded}, config={}, host_sessions=None,
                    scope="global", has_active_findings_or_suspects=False, **options,
                )
            self.assertTrue(stop)
            self.assertEqual(len(stale + bells), 4)
            self.assertEqual(len(handoff), 1)
            valid = stamp == "2026-01-01T10:30:00Z"
            for row in stale + bells + handoff:
                key = "elapsed_minutes" if "elapsed_minutes" in row else "elapsed_hours"
                expected = 90.0 if key == "elapsed_minutes" else 1.5
                self.assertEqual(row[key], expected if valid else None)
                self.assertNotRegex(row.get("message", ""), "Infinity|NaN|None|inf ")
            json.dumps(stale + bells + handoff, allow_nan=False)

    def test_finite_elapsed_units(self) -> None:
        from xxn_lite_loop.patrol_runtime import _finite_hours, _finite_minutes

        for value in (float("inf"), float("-inf"), float("nan")):
            self.assertIsNone(_finite_minutes(value))
            self.assertIsNone(_finite_hours(value))

    def test_patrol_interval_minutes_schema_positional_compat_and_template(self) -> None:
        self.assertIn("interval_minutes", PATROL_FIELDS)
        # Positional 6-arg compatibility preserved (test_config_layers.py:92)
        p6 = PatrolPreferences(120, 70, 60, 60, 15, 24)
        self.assertEqual(p6.ci_pending_grace_seconds, 300)
        self.assertEqual(p6.interval_minutes, 15)
        self.assertEqual(p6.to_dict()["interval_minutes"], 15)

        self.assertEqual(
            parse_preferences_yaml("patrol:\n  interval_minutes: 5\n", scope="personal")["patrol"]["interval_minutes"],
            5,
        )
        self.assertEqual(
            parse_preferences_yaml("patrol:\n  interval_minutes: 120\n", scope="repo")["patrol"]["interval_minutes"],
            120,
        )
        for bad_val in ("4", "121", "0", "-1", "true", "false", '"15"'):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValidationError):
                    parse_preferences_yaml(f"patrol:\n  interval_minutes: {bad_val}\n", scope="personal")

        rendered = render_config_template("personal")
        self.assertIn("interval_minutes: 15", rendered)

    def test_wakeup_keeps_exact_six_keys_embeds_event_anchor_and_interval_minutes(self) -> None:
        w = build_wakeup_signals(
            config={"patrol": {"interval_minutes": 30}},
            cwd="/tmp/repo",
            scheduler_needed=True,
            scheduler_reason="计划已落账",
            issue_ref=f"{REPO}#7",
            record_key="plan:v1",
        )
        expected_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
        self.assertEqual(set(w["scheduler"].keys()), expected_fields)
        self.assertEqual(set(w["patrol"].keys()), expected_fields)
        self.assertIn(f"{REPO}#7:plan:v1", w["scheduler"]["first_message"])
        self.assertIn(f"{REPO}#7:plan:v1", w["patrol"]["first_message"])
        self.assertIn("30", w["patrol"]["first_message"])
        self.assertIn("patrol.interval_minutes=30", w["patrol"]["first_message"])
        self.assertEqual(
            check_no_host_or_model_binding(json.dumps(w, ensure_ascii=False), label="wakeup-4a"),
            [],
        )


class TestForgeIncludeCommentsContract(unittest.TestCase):
    def test_github_and_gitlab_list_loop_issues_skip_comments_when_disabled(self) -> None:
        gh_calls: list[str] = []

        def gh_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            endpoint = next((arg for arg in cmd if arg.startswith("repos/")), "")
            gh_calls.append(endpoint)
            if "/comments" in endpoint:
                body = "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(
                    [{"id": 10, "user": {"login": OWNER}, "body": "c1", "created_at": "2026-01-01T00:00:00Z"}]
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")
            body = "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(
                [
                    {
                        "number": 1,
                        "title": "GH Meta",
                        "body": "body",
                        "state": "open",
                        "labels": [{"name": "loop"}],
                        "assignees": [{"login": OWNER}],
                        "updated_at": "2026-01-01T01:00:00Z",
                        "comments": 3,
                    }
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")

        gh_forge = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_runner)
        meta_only = gh_forge.list_loop_issues([REPO], OWNER, include_ended=True, include_comments=False)
        self.assertEqual(len(meta_only), 1)
        self.assertEqual(meta_only[0]["comments"], [])
        self.assertEqual(meta_only[0]["comments_count"], 3)
        self.assertEqual(meta_only[0]["updated_at"], "2026-01-01T01:00:00Z")
        self.assertFalse(any("/comments" in c for c in gh_calls), gh_calls)

        with_comments = gh_forge.list_loop_issues([REPO], OWNER, include_ended=True, include_comments=True)
        self.assertEqual(len(with_comments[0]["comments"]), 1)
        self.assertTrue(any("/comments" in c for c in gh_calls), gh_calls)

        gl_calls: list[str] = []

        def gl_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            endpoint = next((arg for arg in cmd if "projects/" in arg), "")
            gl_calls.append(endpoint)
            if "/notes" in endpoint:
                body = "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(
                    [{"id": 20, "author": {"username": OWNER}, "body": "n1", "created_at": "2026-01-01T00:00:00Z", "system": False}]
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")
            body = "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(
                [
                    {
                        "iid": 2,
                        "title": "GL Meta",
                        "description": "desc",
                        "state": "opened",
                        "labels": ["loop"],
                        "assignees": [{"username": OWNER}],
                        "updated_at": "2026-01-01T02:00:00Z",
                        "user_notes_count": 4,
                    }
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")

        gl_forge = GitLabForge(owner=OWNER, host="gitlab.example.com", pinned_token="tok", runner=gl_runner)
        gl_meta = gl_forge.list_loop_issues([REPO], OWNER, include_ended=True, include_comments=False)
        self.assertEqual(len(gl_meta), 1)
        self.assertEqual(gl_meta[0]["comments"], [])
        self.assertEqual(gl_meta[0]["comments_count"], 4)
        self.assertEqual(gl_meta[0]["updated_at"], "2026-01-01T02:00:00Z")
        self.assertFalse(any("/notes" in c for c in gl_calls), gl_calls)

        router = MultiRepoForge(
            main_repo=REPO,
            default_adapter=gh_forge,
            repo_adapters={REPO: gh_forge},
            repo_targets={},
        )
        gh_calls.clear()
        routed = router.list_loop_issues([REPO], OWNER, include_ended=True, include_comments=False)
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0]["comments"], [])
        self.assertFalse(any("/comments" in c for c in gh_calls), gh_calls)


class TestPatrolPerfAnchorsTakeoverAndNoH6(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.store_path = self.root / "forge.json"
        self.wl = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        self.config: dict[str, Any] = {
            "owner": OWNER,
            "repos": [REPO],
            "_repos_source": "explicit",
            "patrol": {"interval_minutes": 20, "stale_minutes": 60, "bell_reminder_minutes": 15},
        }
        self.inner = FakeForge(self.store_path)
        self.forge = _CountingRealLikeForge(self.inner, self.home)

    def _run_patrol(
        self,
        cli_args: list[str],
        *,
        host_store: Any | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args = loop_cli.build_parser().parse_args(["patrol", *cli_args])
        out = io.StringIO()
        prev = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "巡检")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                with contextlib.redirect_stdout(out):
                    rc = cmd_patrol(
                        args,
                        self.forge,
                        config or self.config,
                        write_log=self.wl,
                        host_store=(host_store if host_store is not None else self.forge),
                    )
        finally:
            os.chdir(prev)
        self.assertEqual(rc, 0, out.getvalue())
        return json.loads(out.getvalue())

    def _seed_ended_issue(
        self, title: str, *, sync_view: bool = True, plan_refs=None, brief_refs=None,
    ) -> str:
        ts = datetime.now(timezone.utc).isoformat()
        iss = self.inner.create_issue(REPO, title, VALID_DESIGN, OWNER, labels=["loop"])
        ref = iss["ref"]
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        records = [
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": ts},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": plan_refs or [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": ts},
            {"v": 1, "kind": "close", "key": "close:1", "by": "搭档", "stage": "", "refs": [], "result": "放弃", "reason": "取消", "at_stage": "", "at": ts},
        ]
        if brief_refs:
            records[-1:-1] = [
                {"v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                 "refs": brief_refs, "title": title, "session": "阶段", "done_when": ["C1"], "at": ts,
                 "branch": f"loopwork/org+app-{iss['number']}-3.1-r1"},
                {"v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1",
                 "attempt": 1, "refs": ["brief:3.1#1"], "brief": "brief:3.1#1", "reason": "取消", "at": ts},
            ]
        for r in records:
            c = self.inner.add_comment(ref, render_record_comment(title, r, r["kind"]), author=OWNER, created_at=ts)
            self.wl.append(ref, c, r)
        self.inner.update_issue(ref, state="closed", labels=["loop", "loop:已结束"])
        if sync_view:
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                _sync_labels_and_ledger(self.inner, ref, OWNER, write_log=self.wl)
        return ref

    def _seed_stage1_only_issue(self, title: str, *, brief_at: str | None = None) -> str:
        ts = brief_at or datetime.now(timezone.utc).isoformat()
        iss = self.inner.create_issue(REPO, title, VALID_DESIGN, OWNER, labels=["loop"])
        ref = iss["ref"]
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        for r in (
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": ts},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "定型", "stages": [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}], "gates": {"进入需求规划": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": ts},
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": ts},
            {"v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "refs": [], "title": f"{title}·1", "session": "阶段", "done_when": ["C1"], "at": ts},
        ):
            c = self.inner.add_comment(ref, render_record_comment(title, r, r["kind"]), author=OWNER, created_at=ts)
            self.wl.append(ref, c, r)
        return ref

    def test_closed_watermark_freezes_then_prunes_without_periodic_expiry(self):
        refs = [self._seed_ended_issue(f"Closed {i}") for i in range(15)]
        store = PatrolRuntimeStore()
        self.assertEqual(len(store.get_issue(refs[0])["ended_anchor"]), 7)
        self._run_patrol(["--dry-run", "--prescreen", "--force"])
        self.assertEqual(self.forge.counts["get_issue"], 0)
        store.path.unlink()
        self._seed_stage1_only_issue("Active")
        entries = [e for e in self.wl.load_all_entries() if e["issue"] != refs[0]]
        self.wl.path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        now = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
        self.config.update(repos=[REPO, "org/other"], owner="", repos_config={REPO: {"owner": OWNER}, "org/other": {"forge": "gitlab"}})
        with mock.patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self._run_patrol(["--dry-run"])
            self.assertFalse(store.path.exists())
            self.assertEqual(self.forge.counts["get_issue"], 16)
            self._run_patrol([])
            self.assertEqual(set(store.load_all()["repos"]), {REPO})
            self.assertTrue(all(store.get_issue(ref).get("ended_anchor") for ref in refs))
            for probe in ("get_pr", "find_prs", "inspect_baseline_integrity"):
                self.assertEqual(self.forge.counts[probe], 0)
            self.config["repos_config"]["org/other"] = {"owner": OWNER}
            for offset in (1, 10):
                self.forge.reset_counts()
                clock.now.return_value = now + timedelta(seconds=offset)
                self._run_patrol([])
                self.assertEqual(self.forge.counts["get_issue"], 1)
                self.assertIn("org/other", store.load_all()["repos"])
            self.assertEqual(self.forge.queries[:2], self.forge.queries[2:4])
            self.assertEqual([q[0] for q in self.forge.queries[:2]], ["closed", "open"])
            self.assertIsNone(self.forge.queries[1][1])
            self.assertEqual(datetime.fromisoformat(self.forge.queries[0][1]), now - timedelta(seconds=600))
            store.update(reminded_bells={f"action:{refs[0]}:k": "old"})
            clock.now.return_value = now + timedelta(minutes=11)
            self._run_patrol([])
            self.assertFalse(set(refs) & store.load_all()["issues"].keys())
            self.assertNotIn(f"action:{refs[0]}:k", store.load_all()["reminded_bells"])
            clock.now.return_value = now + timedelta(days=16)
            self.forge.reset_counts()
            self._run_patrol(["--dry-run", "--prescreen", "--force"])
            self._run_patrol([])
            self.assertEqual(self.forge.counts["get_issue"], 2)
            for ref in refs:
                self.inner.add_comment(ref, body="新评论", author="guest", created_at=(now + timedelta(days=16)).isoformat())
            for edit in ("comment", "reopen"):
                if edit == "reopen":
                    for ref in refs:
                        self.inner.update_issue(ref, state="open")
                self.forge.reset_counts()
                result = self._run_patrol(["--dry-run"])
                self.assertEqual(self.forge.counts["list_loop_issues_meta_only"], 0)
                self.assertEqual(self.forge.counts["get_issue"], 16)
            self.assertEqual({m["issue"] for m in result["would_record"]}, set(refs))

    def test_incremental_open_wins_and_missing_or_inaccurate_counts_force_reads(self):
        ref = self._seed_ended_issue("Counts")
        self._run_patrol([])
        query = self.forge.list_loop_issues_by_state
        for count in (None, True, 999, "open"):
            def changed(repos, owner, **options):
                rows = query(repos, owner, **options)
                if count == "open" and options["state"] == "open":
                    self.inner.update_issue(ref, state="open")
                    return query(repos, owner, **options)
                if count != "open" and rows:
                    rows[0]["comments_count"] = count
                return rows

            self.forge.reset_counts()
            with mock.patch.object(self.forge, "list_loop_issues_by_state", changed):
                result = self._run_patrol(["--dry-run"])
            self.assertEqual(self.forge.counts["get_issue"], 1)
        self.assertIn("view_tamper", str(result["would_record"]))

    def test_claims_intents_and_manual_close_wake_prescreen(self):
        refs = [self._seed_ended_issue(name) for name in ("Claim", "Light", "Intent", "Manual", "Foreign")]
        entries = [e for e in self.wl.load_all_entries() if e["issue"] != refs[-1]]
        self.wl.path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
        self._run_patrol([])
        for i, mode in enumerate(("worktree", "light")):
            path = self.home / "claims" / f"{i}.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"issue_ref": refs[i], "mode": mode, "repo": "org/child" if i else REPO}))
        intent = self.home / "receipt-intents" / "pending.json"
        intent.parent.mkdir()
        intent.write_text(json.dumps({"issue": refs[2]}))
        for ref in refs[3:]:
            self.inner.update_issue(ref, labels=["loop"])
        before = self.inner.get_issue(refs[-1])["comments"][:]
        for flags in (["--dry-run", "--prescreen"], []):
            result = self._run_patrol(flags)
            self.assertFalse(result["patrol_should_stop"])
            findings = result["would_record" if flags else "findings"]
            self.assertEqual({m["issue"] for m in findings}, set(refs))
            for category in ("unreleased_local_claim", "residual_receipt_intent", "closed_without_ended_label"):
                self.assertIn(category, str(findings))
        self.assertEqual(self.inner.get_issue(refs[-1])["comments"], before)
        for ref in refs:
            state = PatrolRuntimeStore().get_issue(ref)
            self.assertTrue(state["unsettled_closed"])
            self.assertNotIn("ended_anchor", state)
            self.assertNotIn("takeover_fingerprint", state)

    def test_participant_claim_reports_out_of_scope_main_readonly(self):
        ref = self._seed_ended_issue("Outside")
        self.config.update(repos=[REPO, "org/child"], groups={"child_only": ["org/child"]})
        path = self.home / "claims" / "child.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"issue_ref": ref, "mode": "light", "repo": "org/child", "released_at": None}))
        state = PatrolRuntimeStore().get_issue(ref)
        comments = list(self.inner.get_issue(ref)["comments"])
        for scope in (["--repo", "org/child"], ["--group", "child_only"]):
            for flags in (["--dry-run", "--prescreen"], []):
                out = self._run_patrol(scope + flags)
                self.assertFalse(out["patrol_should_stop"])
                finding, = out["would_record" if flags else "findings"]
                self.assertEqual(finding["issue"], ref)
                self.assertFalse(finding["recorded"])
                self.assertIn("unreleased_local_claim", str(finding["evidence"]))
                self.assertEqual(self.inner.get_issue(ref)["comments"], comments)
                self.assertEqual(PatrolRuntimeStore().get_issue(ref), state)

    def test_plan_anchor_does_not_mask_tampered_ledger_on_cold_machine(self):
        self._check_ledger_anchor_conflict(historical=True)

    def test_brief_anchor_does_not_mask_tampered_ledger_after_cache_loss(self):
        self._check_ledger_anchor_conflict(historical=False)

    def _check_ledger_anchor_conflict(self, historical):
        from xxn_lite_loop.baseline_integrity import BaselineAnchorStore
        from xxn_lite_loop.engine import default_baseline_branch

        sha = "a" * 40
        refs = [f"baseline-anchor:{REPO}:{sha}"]
        ref = self._seed_ended_issue("Anchor", **({"plan_refs": refs} if historical else {"brief_refs": refs}))
        issue = self.inner.get_issue(ref)
        BaselineAnchorStore().record_anchor_immutable(ref, REPO, default_baseline_branch(issue), sha)
        ledger = next(c for c in issue["comments"] if '"kind":"ledger"' in c["body"])
        self.assertIn(sha, ledger["body"])
        edited = ledger["body"].replace(sha, "b" * 40)
        self.inner.update_comment(ref, ledger["id"], edited)
        if historical:
            self.wl.path.unlink()
        store = PatrolRuntimeStore()
        store.path.unlink()
        for flags in (["--dry-run", "--prescreen"], [], []):
            out = self._run_patrol(flags)
            self.assertFalse(out["patrol_should_stop"])
            self.assertIn("view_tamper", str(out["would_record" if flags else "findings"]))
            self.assertTrue(any(c["body"] == edited for c in self.inner.get_issue(ref)["comments"]))
        self.assertTrue(store.get_issue(ref)["unsettled_closed"])
        self.assertNotIn("ended_anchor", store.get_issue(ref))

    def test_pruned_issues_still_detect_ledger_edits_local_claims_intents_and_logs(self):
        from xxn_lite_loop.baseline_integrity import BaselineAnchorStore
        from xxn_lite_loop.engine import default_baseline_branch

        refs = [self._seed_ended_issue(f"Historical {n}") for n in range(7)]
        anchor_ref = refs[2]
        branch = default_baseline_branch(self.inner.get_issue(anchor_ref))
        BaselineAnchorStore().record_anchor_immutable(anchor_ref, REPO, branch, "a" * 40)
        _sync_labels_and_ledger(self.inner, anchor_ref, OWNER, write_log=self.wl)
        with mock.patch("xxn_lite_loop.patrol.datetime", wraps=datetime) as clock:
            now = datetime.now(timezone.utc) + timedelta(minutes=12)
            clock.now.return_value = now
            self._run_patrol([])
            self.assertFalse(PatrolRuntimeStore().load_all()["issues"])
            changes = [("开关：已停", "开关：开工"), ("当前阶段：", "当前阶段：未知"), ("a" * 40, "b" * 40)]
            bodies = {}
            for ref, (old, new) in zip(refs, changes):
                ledger = next(c for c in self.inner.get_issue(ref)["comments"] if '"kind":"ledger"' in c["body"])
                self.assertIn(old, ledger["body"])
                bodies[ref] = ledger["body"].replace(old, new)
                self.inner.update_comment(ref, ledger["id"], bodies[ref])
                self.inner.add_comment(ref, author="guest", body="changed", created_at=now.isoformat())
            for directory, payload in (("claims", {"issue_ref": refs[3], "repo": REPO, "mode": "light"}),
                                       ("receipt-intents", {"issue": refs[4]})):
                path = self.home / directory / "old.json"
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(payload), encoding="utf-8")
            self.wl.append(refs[5], {"id": 99999, "body": "missing"},
                           {"key": "void:99999", "kind": "void", "takeover_void": True})
            self.inner.set_session(f"{refs[6]}:brief:3.1#1", state="running")
            for flags in (["--dry-run", "--prescreen"], []):
                out = self._run_patrol(flags)
                self.assertFalse(out["patrol_should_stop"])
                evidence = {f["issue"]: f["evidence"] for f in out["would_record" if flags else "findings"]}
                self.assertEqual(set(evidence), set(refs))
                for ref in refs[:3]:
                    self.assertIn("view_tamper", str(evidence[ref]))
                    self.assertTrue(any(c["body"] == bodies[ref] for c in self.inner.get_issue(ref)["comments"]))
            self.assertTrue(all(PatrolRuntimeStore().get_issue(ref)["unsettled_closed"] for ref in refs))

    def test_cache_failure_does_not_replace_state_or_mask_work(self):
        from gate.tests.fs_fixtures import assert_bytes_unchanged, snapshot_bytes, write_bytes_exact
        from xxn_lite_loop.patrol import _prescreen

        self._seed_ended_issue("Read errors")
        store = PatrolRuntimeStore()
        self._run_patrol([])
        before = snapshot_bytes(store.path)
        for target, error in (("file_lock", TimeoutError()), ("atomic_write_json", PermissionError())):
            with mock.patch("xxn_lite_loop.patrol_store." + target, side_effect=error), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                store.update(reminded_bells={"new": "now"})
            self.assertIn("WARNING:", err.getvalue())
            assert_bytes_unchanged(store.path, before)
            store = PatrolRuntimeStore()
        cooldown = store.path.with_name("patrol-prescreen-state.json")
        write_bytes_exact(cooldown, b"{")
        report = {"interval_minutes": 15}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(_prescreen(report, store, force=False), 10)
            self.assertEqual(_prescreen(report, store, force=True), 0)
        self.assertIn("WARNING:", err.getvalue())
        assert_bytes_unchanged(cooldown, b"{")
        bad = self.home / "claims" / "bad.json"
        bad.parent.mkdir(exist_ok=True)
        write_bytes_exact(bad, b"\xff")
        self.forge.reset_counts()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self._run_patrol(["--dry-run"])
        self.assertIn("WARNING:", err.getvalue())
        self.assertEqual(self.forge.counts["get_issue"], 1)
        assert_bytes_unchanged(bad, b"\xff")

    def test_damaged_runtime_is_never_replaced(self):
        from gate.tests.fs_fixtures import write_bytes_exact, assert_bytes_unchanged
        self._seed_ended_issue("Damaged")
        path = PatrolRuntimeStore().path
        for raw in (b"{", b"\xff", b'{}', b'{"v":true,"issues":{}}', b'{"v":1,"issues":{},"repos":{"org/app":{}}}'):
            write_bytes_exact(path, raw)
            for flags in (["--dry-run"], ["--dry-run", "--prescreen", "--force"], []):
                self.forge.reset_counts()
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self._run_patrol(flags)
                self.assertIn("WARNING:", err.getvalue())
                self.assertEqual(self.forge.counts["get_issue"], 1)
                assert_bytes_unchanged(path, raw)

    def test_ended_anchor_cache_hit_invalidations_dry_run_and_view_tamper_guard(self) -> None:
        ref = self._seed_ended_issue("EndedAnchorTest", sync_view=True)

        # 0) --dry-run MUST NOT write ended_anchor or patrol-runtime.json!
        rt_store = PatrolRuntimeStore(path=self.home / "state" / "patrol-runtime.json")
        if rt_store.path.exists():
            rt_store.path.unlink()
        p_dry = self._run_patrol(["--dry-run"])
        self.assertEqual(p_dry["interval_minutes"], 20)
        self.assertFalse(rt_store.path.exists(), "--dry-run must never create patrol-runtime.json")
        self.assertEqual(self.forge.counts["list_loop_issues_meta_only"], 1)
        self.assertEqual(self.forge.counts["list_loop_issues_with_comments"], 0)
        self.assertEqual(self.forge.counts["get_issue"], 1)

        # 1) Round 1 live patrol: deep audits once, writes ended_anchor with exact 7 keys
        self.forge.reset_counts()
        p1 = self._run_patrol([])
        self.assertEqual(p1["findings"], [])
        self.assertIs(p1["patrol_should_stop"], True)
        self.assertEqual(self.forge.counts["get_issue"], 1)
        anchor = rt_store.get_issue(ref).get("ended_anchor")
        self.assertIsInstance(anchor, dict)
        self.assertEqual(
            set(anchor.keys()),
            {"state", "labels", "updated_at", "comments_count", "body_sha256", "issue_write_log_sha256", "verified_at"},
        )

        # 2) Round 2 global patrol: cache hit -> 0 get_issue calls!
        self.forge.reset_counts()
        p2 = self._run_patrol([])
        self.assertEqual(self.forge.counts["list_loop_issues_meta_only"], 0)
        self.assertEqual(self.forge.counts["get_issue"], 0, "Ended anchor cache hit must skip get_issue")
        self.assertIs(p2["patrol_should_stop"], True)

        # 3) --issue forces deep audit even when anchor is fresh
        self.forge.reset_counts()
        self._run_patrol(["--issue", ref])
        self.assertGreaterEqual(self.forge.counts["get_issue"], 1)

        # 4) Orphan running host session invalidates ended_anchor immediately!
        self.inner.set_session(f"{ref}:brief:3.1#1", state="running", turns=1, context_pct=10)
        self.forge.reset_counts()
        p_orphan = self._run_patrol([])
        self.assertGreaterEqual(self.forge.counts["get_issue"], 1, "Orphan host session must force deep scan")
        self.assertTrue(any(f["finding"] == "对账不符" for f in p_orphan["findings"]), p_orphan)
        self.assertIsNone(rt_store.get_issue(ref).get("ended_anchor"))

        ref2 = self._seed_ended_issue("EndedAnchorLogHash", sync_view=True)
        self.inner.delete_session(f"{ref}:brief:3.1#1")
        self._run_patrol(["--issue", ref2])
        self.assertIsInstance(rt_store.get_issue(ref2).get("ended_anchor"), dict)

        # 5) Appending a takeover_void entry to write-log changes issue_write_log_sha256 -> invalidates cache!
        self.wl.append(
            ref2,
            {"id": 99999, "body": "void-note"},
            {"key": "void:99999", "kind": "void", "takeover_void": True},
        )
        self.forge.reset_counts()
        self._run_patrol([])
        # ref has finding already (deep scanned), ref2 MUST also be deep scanned due to write_log hash change
        self.assertGreaterEqual(self.forge.counts["get_issue"], 2)
        self.assertIsNone(rt_store.get_issue(ref2).get("ended_anchor"))

        # 6) View tamper on hot ended issue -> flagged as 对账不符, NEVER writes ended_anchor!
        ref3 = self._seed_ended_issue("EndedViewTamper", sync_view=True)
        iss3 = self.inner.get_issue(ref3)
        ledger_c = next(c for c in iss3["comments"] if '"kind":"ledger"' in c["body"])
        self.inner.update_comment(ref3, int(ledger_c["id"]), ledger_c["body"].replace("生命周期：", "私改生命周期："))
        p_tamper = self._run_patrol(["--issue", ref3])
        self.assertTrue(any(f["issue"] == ref3 and f["finding"] == "对账不符" for f in p_tamper["findings"]), p_tamper)
        self.assertIsNone(rt_store.get_issue(ref3).get("ended_anchor"))

    def test_takeover_pending_fingerprint_skips_pr_baseline_preserves_anomalies_and_checks_host(self) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        # Cold issue: comments exist on platform owned by OWNER, but NOT in local write-log!
        iss = self.inner.create_issue(REPO, "ColdTakeoverPerf", VALID_DESIGN + "\n私改正文\n", OWNER, labels=["loop"])
        ref = iss["ref"]
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        for r in (
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": ts},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": ts},
            {"v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "Cold·3.1", "session": "阶段", "done_when": ["C1"], "branch": f"loopwork/org+app-{iss['number']}-3.1-r1", "at": ts},
        ):
            self.inner.add_comment(ref, render_record_comment("ColdTakeoverPerf", r, r["kind"]), author=OWNER, created_at=ts)
        # Also inject a corrupted record comment
        self.inner.add_comment(ref, "坏记录\n\n<!-- loop:v1\n{bad json\n-->", author=OWNER, created_at=ts)

        # Round 1: reads comments once, skips PR hydration and baseline compare 404, writes takeover_fingerprint!
        self.forge.reset_counts()
        p1 = self._run_patrol([])
        self.assertEqual(self.forge.counts["get_issue"], 1)
        self.assertEqual(self.forge.counts["get_pr"], 0, "takeover_pending must skip PR hydration")
        self.assertEqual(self.forge.counts["find_prs"], 0, "takeover_pending must skip PR lookup")
        self.assertEqual(self.forge.counts["inspect_baseline_integrity"], 0, "takeover_pending must skip baseline compare")
        self.assertEqual(len(p1.get("takeover_pending") or []), 1)
        anomalies1 = p1["takeover_pending"][0].get("anomalies") or []
        cats1 = {a.get("category") for a in anomalies1}
        self.assertIn("body_hash", cats1, anomalies1)
        self.assertIn("corrupted_record", cats1, anomalies1)

        # Round 2 (no live host session on this machine): cache hit -> 0 get_issue, 0 PR, 0 baseline, preserves anomalies & stop=False (unstopped brief)
        self.forge.reset_counts()
        p2 = self._run_patrol([])
        self.assertEqual(self.forge.counts["get_issue"], 0, "takeover_fingerprint cache hit must skip get_issue")
        self.assertEqual(self.forge.counts["inspect_baseline_integrity"], 0)
        self.assertEqual(len(p2.get("takeover_pending") or []), 1)
        self.assertEqual(p2["takeover_pending"][0].get("anomalies"), anomalies1)
        self.assertIs(p2["patrol_should_stop"], False)

        # Round 3 (new orphan host session appears after cache was built): forces deep scan (still 0 PR/baseline!) and surfaces host_contradiction!
        iss_orphan = self.inner.create_issue(REPO, "ColdOrphanAfterCache", VALID_DESIGN, OWNER, labels=["loop"])
        ref_o = iss_orphan["ref"]
        intake_r = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts}
        self.inner.add_comment(ref_o, render_record_comment("ColdOrphanAfterCache", intake_r, "intake"), author=OWNER, created_at=ts)
        self._run_patrol([])
        self.inner.set_session(f"{ref_o}:brief:1#1", state="running", turns=1, context_pct=10)
        self.forge.reset_counts()
        p_orphan = self._run_patrol([])
        self.assertEqual(self.forge.counts["get_pr"], 0)
        self.assertEqual(self.forge.counts["inspect_baseline_integrity"], 0)
        tp_o = next(t for t in (p_orphan.get("takeover_pending") or []) if t["issue"] == ref_o)
        self.assertTrue(any(a.get("category") == "host_contradiction" for a in (tp_o.get("anomalies") or [])), tp_o)
        self.assertIs(p_orphan["patrol_should_stop"], False)

        # Cold issue with NO intake + corrupted record + live orphan host session must NOT return patrol_should_stop=True!
        iss_ni = self.inner.create_issue(REPO, "ColdNoIntakeOrphan", VALID_DESIGN, OWNER, labels=["loop"])
        ref_ni = iss_ni["ref"]
        self.inner.add_comment(ref_ni, "坏记录\n\n<!-- loop:v1\n{bad json\n-->", author=OWNER, created_at=ts)
        self.inner.set_session(f"{ref_ni}:brief:1#1", state="running", turns=1, context_pct=10)
        p_ni = self._run_patrol([])
        self.assertIs(p_ni["patrol_should_stop"], False, p_ni)
        tp_ni = next(t for t in (p_ni.get("takeover_pending") or []) if t["issue"] == ref_ni)
        self.assertTrue(any(a.get("category") == "host_contradiction" for a in (tp_ni.get("anomalies") or [])), tp_ni)

        # Cold issue WITHOUT platform owner non-ledger records must NOT be classified as takeover_pending
        empty_iss = self.inner.create_issue(REPO, "EmptyNoRecords", "plain", OWNER, labels=["loop"])
        self.forge.reset_counts()
        p3 = self._run_patrol(["--issue", empty_iss["ref"]])
        self.assertFalse(any(t["issue"] == empty_iss["ref"] for t in (p3.get("takeover_pending") or [])), p3)

    def test_no_delivery_unit_skips_hydration_and_no_h6_emits_unverified_session_stale(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
        ref = self._seed_stage1_only_issue("EarlyStageNoH6", brief_at=old_ts)
        unavail_host = UnavailableHostSessionStore("no H6 snapshot")

        # 1) Early stage (no merge unit) -> 0 PR hydration & 0 baseline probe calls!
        #    And with host_sessions is None -> 0 失联 findings, emits unverified_session_stale reminder!
        self.forge.reset_counts()
        p1 = self._run_patrol([], host_store=unavail_host)
        self.assertEqual(self.forge.counts["get_pr"], 0, "stage 1 issue must skip PR hydration")
        self.assertEqual(self.forge.counts["find_prs"], 0, "stage 1 issue must skip PR lookup")
        self.assertEqual(self.forge.counts["inspect_baseline_integrity"], 0, "stage 1 issue must skip baseline probe")
        self.assertEqual(p1["findings"], [], "host_sessions is None must NEVER record unverified 失联")
        stale_rems = [r for r in p1["reminders"] if r.get("type") == "unverified_session_stale"]
        self.assertEqual(len(stale_rems), 1, p1["reminders"])
        self.assertEqual(stale_rems[0]["issue"], ref)
        self.assertEqual(stale_rems[0]["target"], "brief:1#1")
        self.assertIs(stale_rems[0]["host_snapshot_available"], False)

        # 2) Immediate 2nd run is deduplicated by cooldown!
        p2 = self._run_patrol([], host_store=unavail_host)
        self.assertEqual(
            [r for r in p2["reminders"] if r.get("type") == "unverified_session_stale"],
            [],
            "unverified_session_stale must honor reminder cooldown",
        )

        # 3) Positive control: active delivery merge-unit brief (`3.1#1`) DOES call PR hydration & baseline probe
        ts_now = datetime.now(timezone.utc).isoformat()
        iss_del = self.inner.create_issue(REPO, "DeliveryStageHydrates", VALID_DESIGN, OWNER, labels=["loop"])
        ref_del = iss_del["ref"]
        bhash = hashlib.sha256(VALID_DESIGN.encode("utf-8")).hexdigest()[:12]
        for r in (
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts_now},
            {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "用户", "hash": bhash, "at": ts_now},
            {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]}], "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False, "at": ts_now},
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": ts_now},
            {"v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "Del·3.1", "session": "阶段", "done_when": ["C1"], "branch": f"loopwork/org+app-{iss_del['number']}-3.1-r1", "at": ts_now},
        ):
            c = self.inner.add_comment(ref_del, render_record_comment("DeliveryStageHydrates", r, r["kind"]), author=OWNER, created_at=ts_now)
            self.wl.append(ref_del, c, r)
        self.forge.reset_counts()
        self._run_patrol(["--issue", ref_del], host_store=unavail_host)
        self.assertGreaterEqual(self.forge.counts["get_pr"], 1, "Merge-unit issue must hydrate PRs")

    def test_ended_anchor_without_h6_snapshot_and_takeover_adopt_invalidation(self) -> None:
        unavail_host = UnavailableHostSessionStore("no H6")
        ref = self._seed_ended_issue("EndedNoH6", sync_view=True)
        rt_store = PatrolRuntimeStore(path=self.home / "state" / "patrol-runtime.json")

        rt_store.path.unlink()
        # Round 1 without H6 snapshot: deep scans and writes ended_anchor
        self.forge.reset_counts()
        p1 = self._run_patrol([], host_store=unavail_host)
        self.assertEqual(self.forge.counts["get_issue"], 1)
        self.assertIs(p1["patrol_should_stop"], True)
        self.assertIsInstance(rt_store.get_issue(ref).get("ended_anchor"), dict)

        # Round 2 without H6 snapshot: hits ended_anchor (0 get_issue calls)
        self.forge.reset_counts()
        p2 = self._run_patrol([], host_store=unavail_host)
        self.assertEqual(self.forge.counts["get_issue"], 0)
        self.assertIs(p2["patrol_should_stop"], True)

        # Round 3 when H6 snapshot returns with an orphan running session: immediate cache miss & 对账不符
        self.inner.set_session(f"{ref}:brief:3.1#1", state="running", turns=1, context_pct=5)
        self.forge.reset_counts()
        p3 = self._run_patrol([])
        self.assertGreaterEqual(self.forge.counts["get_issue"], 1)
        self.assertTrue(any(f["issue"] == ref and f["finding"] == "对账不符" for f in p3["findings"]), p3)

        # Takeover adopt invalidates takeover_fingerprint cleanly
        ts = datetime.now(timezone.utc).isoformat()
        iss_c = self.inner.create_issue(REPO, "ColdAdoptClear", VALID_DESIGN, OWNER, labels=["loop"])
        ref_c = iss_c["ref"]
        intake_r = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}, "at": ts}
        c_intake = self.inner.add_comment(ref_c, render_record_comment("ColdAdoptClear", intake_r, "intake"), author=OWNER, created_at=ts)
        self._run_patrol([])
        self.assertIsInstance(rt_store.get_issue(ref_c).get("takeover_fingerprint"), dict)
        # Simulate adopt-log by adding non-takeover_void entry
        self.wl.append(ref_c, c_intake, intake_r)
        self.forge.reset_counts()
        p_after_adopt = self._run_patrol([])
        self.assertFalse(any(t["issue"] == ref_c for t in (p_after_adopt.get("takeover_pending") or [])), p_after_adopt)
        self.assertIsNone(rt_store.get_issue(ref_c).get("takeover_fingerprint"))


if __name__ == "__main__":
    unittest.main()
