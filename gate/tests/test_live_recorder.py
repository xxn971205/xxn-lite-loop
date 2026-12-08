"""Offline cross-platform unit tests for Issue #11 Phase 3 PR 3A live pre-execution recorder."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.schema import render_record_comment  # noqa: E402

from drill.live_lark_audit import audit_non_drill_groups, collect_drill_group_timeline  # noqa: E402
from drill.live_recorder import LiveRecorder  # noqa: E402
from drill.live_snapshots import (  # noqa: E402
    GitHubSnapshotProvider,
    GitLabSnapshotProvider,
    GlabTraceShim,
    collect_branch_protection,
    collect_git_ls_remote,
    enrich_gitlab_api_trace,
)
from drill.sandbox_io import write_json, write_utf8_lf  # noqa: E402

_BASE_SHA = "a" * 40
_HEAD_SHA = "b" * 40
_MERGE_SHA = "c" * 40


def _completed(cmd: list[str], *, rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout=stdout.encode("utf-8"), stderr=stderr.encode("utf-8"))


def _rec_body(record: dict[str, Any], human: str = "record") -> str:
    return render_record_comment("演练需求", {"v": 1, **record}, human)


class LiveRecorderTests(unittest.TestCase):
    def test_live_recorder_frame_recording_and_clock_skew_alignment(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-live-rec-") as td:
            root = Path(td).resolve()
            loop_home, pack_dir = root / "loop-home", root / "pack"
            work_cwd = loop_home / "roles" / "调度"
            work_cwd.mkdir(parents=True)
            cfg_path = root / "loop-config.json"
            write_json(cfg_path, {"owner": "alice", "repos": ["acme/demo"], "patrol": {"bell_reminder_minutes": 15}})
            write_json(
                loop_home / "host-sessions.json",
                {"v": 1, "trusted": True, "sessions": {"acme/demo#43:brief:1#1": {"state": "running", "turns": 1}}},
            )

            # Local clock at 09:00:00Z, platform comments 2s ahead (09:00:02Z).
            clock_now = [datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)]
            intake_body = _rec_body({"kind": "intake", "key": "intake", "by": "搭档", "at": "2026-12-08T09:00:02Z", "refs": [], "owner": "alice"}, "建单")
            ledger_body = _rec_body({"kind": "ledger", "key": "ledger", "by": "调度", "at": "2026-12-08T09:00:02Z", "refs": [], "labels": ["loop"]}, "账本")
            brief_meta = {"kind": "brief", "key": "brief:3.1#1", "by": "调度", "at": "2026-12-08T09:00:02Z", "refs": [], "stage": "3.1", "attempt": 1, "branch": "loopwork/r1-3-1"}
            brief_v1, brief_v2 = _rec_body(brief_meta, "派发 3.1"), _rec_body(brief_meta, "派发 3.1（编辑补录）")
            state: dict[str, Any] = {
                "comments": [],
                "refs": {"refs/heads/main": _BASE_SHA, "refs/heads/loop/acme+demo-43-main": _BASE_SHA},
            }

            class _FakeProvider:
                def snapshot(self, tracked_issues: Any, *, host_sessions: Any = None, pr_unit_bindings: Any = None) -> dict[str, Any]:
                    return {
                        "repos": {"acme/demo": {"issues": {"43": {
                            "ref": "acme/demo#43", "repo": "acme/demo", "number": 43, "title": "库存盘点", "body": "正文",
                            "assignee": "alice", "assignees": ["alice"], "labels": ["loop"], "state": "open", "closed_at": None,
                            "comments": list(state["comments"]), "prs": {}, "merged_prs": {},
                        }}}},
                        "prs": {},
                        "sessions": dict(host_sessions or {}),
                    }

            recorder = LiveRecorder(
                pack_dir=pack_dir, profile="full_5_12", repo="acme/demo", owner="alice",
                loop_home=loop_home, config_path=cfg_path, tracked_issues={"R1": "acme/demo#43"},
                groups={f"R{i}": f"oc_{i}111000000000000000000000000000{i}" for i in range(1, 5)},
                non_drill_bot_chats=[f"oc_bbbb000000000000000000000000000{i}" for i in range(1, 6)],
                snapshot_provider=_FakeProvider(),
                refs_collector=lambda: dict(state["refs"]),
                parents_collector=lambda oids: {oid: [_BASE_SHA, _HEAD_SHA] for oid in oids},
                clock_fn=lambda: clock_now[0],
                started_at="2026-12-08T08:59:58Z",
            )
            recorder.bind_issue("R2", "acme/demo#208")
            recorder.bind_pr_unit("acme/demo#43", "3.1#1", "acme/demo#10")
            recorder.set_e5_message_map({"E5-1": "om_01", "E5-2": "om_02", "E5-3a": "om_03", "E5-3b": "om_04", "E5-4": "om_05", "E5-5": "om_06"})

            def _cli_step1(argv: list[str], *, cwd: Path, env: Any) -> tuple[int, str, str]:
                self.assertIn("--forge", argv)
                self.assertEqual(env["XXN_LOOP_HOME"], str(loop_home))
                state["comments"] = [
                    {"id": 101, "author": "alice", "body": intake_body, "created_at": "2026-12-08T09:00:02Z", "updated_at": "2026-12-08T09:00:02Z", "url": ""},
                    {"id": 102, "author": "alice", "body": ledger_body, "created_at": "2026-12-08T09:00:02Z", "updated_at": "2026-12-08T09:00:02Z", "url": ""},
                    {"id": 103, "author": "alice", "body": brief_v1, "created_at": "2026-12-08T09:00:02Z", "updated_at": "2026-12-08T09:00:02Z", "url": ""},
                ]
                write_utf8_lf(
                    loop_home / "write-log.jsonl",
                    json.dumps({"issue": "acme/demo#43", "comment_id": 101, "kind": "intake"}) + "\n"
                    + json.dumps({"issue": "acme/demo#43", "comment_id": 103, "kind": "brief"}) + "\n",
                )
                return 0, json.dumps({"ok": True}), ""

            f1 = recorder.record_command(["brief", "--action", "open:acme/demo#43:3.1#1"], cwd=work_cwd, cli_runner=_cli_step1)
            self.assertEqual(f1["seq"], 1)
            self.assertEqual(f1["kind"], "write")
            self.assertEqual(f1["argv"], ["loop", "brief", "--action", "open:acme/demo#43:3.1#1"])
            self.assertEqual(f1["observed_at"], "2026-12-08T09:00:02Z")
            self.assertEqual((f1["write_log_lines"], f1["log_delta"]), (2, 2))
            self.assertEqual([r["comment_id"] for r in f1["written_records"]], [101, 103])
            self.assertIn("acme/demo#43:brief:1#1", f1["pre_store_snapshot"]["sessions"])

            # Step 2: local clock lags previous observed_at; edits comment 103 + advances protected branch.
            clock_now[0] = datetime(2026, 12, 8, 9, 0, 1, tzinfo=timezone.utc)

            def _cli_step2(argv: list[str], *, cwd: Path, env: Any) -> tuple[int, str, str]:
                state["comments"][2] = {
                    "id": 103, "author": "alice", "body": brief_v2,
                    "created_at": "2026-12-08T09:00:02Z", "updated_at": "2026-12-08T09:00:04Z", "url": "",
                }
                state["refs"]["refs/heads/loop/acme+demo-43-main"] = _MERGE_SHA
                return 0, json.dumps({"merged": True}), ""

            f2 = recorder.record_command(["merge", "--action", "merge:acme/demo#43:3.1#1"], cwd=work_cwd, cli_runner=_cli_step2)
            self.assertEqual(f2["seq"], 2)
            self.assertEqual(f2["started_at"], "2026-12-08T09:00:02Z")
            self.assertEqual(f2["observed_at"], "2026-12-08T09:00:04Z")
            self.assertEqual([r["comment_id"] for r in f2["written_records"]], [103])
            self.assertEqual(f2["commit_parents"], {_MERGE_SHA: [_BASE_SHA, _HEAD_SHA]})

            disk_steps = [json.loads(ln) for ln in (pack_dir / "steps.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([s["seq"] for s in disk_steps], [1, 2])

            def _help_cli(argv: list[str], *, cwd: Path, env: Any) -> tuple[int, str, str]:
                if "status" in argv:
                    return 0, json.dumps({"issues": [{"issue": "acme/demo#43", "lifecycle": "在跑", "active_sessions": [{}]}]}), ""
                return 0, json.dumps({"readonly": True, "topic": "running", "guardrail": "只读不修改", "recommendations": [{"situation": "在跑", "partner_prompt": "acme/demo#43 推进中"}]}), ""

            help_entry = recorder.record_help_run("acme/demo#43", cwd=work_cwd, cli_runner=_help_cli)
            self.assertEqual(help_entry["hashes_before"], help_entry["hashes_after"])
            self.assertEqual(help_entry["status_before"], help_entry["status_after"])

            manifest = recorder.export_pack()
            self.assertEqual(manifest["schema_version"], "evidence-pack.v1")
            self.assertEqual(manifest["pack_profile"], "full_5_12")
            self.assertLess(manifest["started_at"], manifest["finished_at"])
            self.assertEqual(hashlib.sha256((pack_dir / "e5_message_map.json").read_bytes()).hexdigest(), manifest["e5_map_sha256"])
            self.assertEqual(hashlib.sha256((pack_dir / "playbook_snapshot.yaml").read_bytes()).hexdigest(), manifest["playbook_sha256"])
            self.assertEqual((pack_dir / "write-log.jsonl").read_bytes(), (loop_home / "write-log.jsonl").read_bytes())

    def test_non_drill_groups_audit_forbids_messages_search_and_drops_bodies(self) -> None:
        chats = [f"oc_aaaa000000000000000000000000000{i}" for i in range(1, 6)]
        secret_user = "机密客户合同金额999万-绝不可落盘"
        secret_bot = "敏感业务告警正文-绝不可留痕"
        seen_cmds: list[list[str]] = []
        t_in = str(int(datetime(2026, 12, 8, 9, 10, 0, tzinfo=timezone.utc).timestamp() * 1000))
        t_out = str(int(datetime(2026, 12, 8, 8, 0, 0, tzinfo=timezone.utc).timestamp() * 1000))

        def _runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen_cmds.append(list(cmd))
            cid = json.loads(cmd[cmd.index("--params") + 1])["container_id"]
            items = [
                {"message_id": f"om_u_{cid[-1]}", "msg_type": "text", "create_time": t_in, "sender": {"sender_type": "user"}, "body": {"content": json.dumps({"text": secret_user}, ensure_ascii=False)}},
                {"message_id": f"om_old_{cid[-1]}", "msg_type": "text", "create_time": t_out, "sender": {"sender_type": "app"}, "body": {"content": json.dumps({"text": secret_bot}, ensure_ascii=False)}},
            ]
            if cid == chats[2]:
                items.append({"message_id": "om_bot_leak_03", "msg_type": "text", "create_time": t_in, "sender": {"sender_type": "app"}, "body": {"content": json.dumps({"text": secret_bot}, ensure_ascii=False)}})
            return _completed(cmd, rc=0, stdout=json.dumps({"code": 0, "data": {"items": items}}, ensure_ascii=False))

        result = audit_non_drill_groups(chats, started_at="2026-12-08T09:00:00Z", finished_at="2026-12-08T10:00:00Z", runner=_runner)
        self.assertEqual(len(seen_cmds), 5)
        for cmd in seen_cmds:
            self.assertNotIn("+messages-search", " ".join(cmd))
            self.assertEqual(cmd[:6], ["lark-cli", "api", "GET", "/open-apis/im/v1/messages", "--as", "bot"])

        self.assertEqual(result["api"], "list_messages")
        self.assertIs(result["messages_search_used"], False)
        self.assertIs(result["message_bodies_persisted"], False)
        for cid, entry in result["groups"].items():
            self.assertEqual(set(entry.keys()), {"bot_message_count", "message_ids"})
            expected = {"bot_message_count": 1, "message_ids": ["om_bot_leak_03"]} if cid == chats[2] else {"bot_message_count": 0, "message_ids": []}
            self.assertEqual(entry, expected)

        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(secret_user, serialized)
        self.assertNotIn(secret_bot, serialized)

        with self.assertRaises(RuntimeError) as ctx:
            audit_non_drill_groups([chats[0]], started_at="2026-12-08T09:00:00Z", finished_at="2026-12-08T10:00:00Z", runner=lambda cmd, **kw: _completed(cmd, rc=1, stdout=secret_user, stderr=secret_bot))
        self.assertNotIn(secret_user, str(ctx.exception))
        self.assertNotIn(secret_bot, str(ctx.exception))

    def test_drill_group_timeline_parses_text_reply_to_and_filters_system(self) -> None:
        t1 = str(int(datetime(2026, 12, 8, 9, 5, 0, tzinfo=timezone.utc).timestamp() * 1000))
        t2 = str(int(datetime(2026, 12, 8, 9, 6, 0, tzinfo=timezone.utc).timestamp() * 1000))
        t3 = str(int(datetime(2026, 12, 8, 9, 7, 0, tzinfo=timezone.utc).timestamp() * 1000))
        bot_reply = "【库存盘点】12月8日上午：已初步定位原因，待负责人确认处理方式后回复。"
        payload = {
            "code": 0,
            "data": {"items": [
                {"message_id": "om_sys_01", "msg_type": "system", "create_time": t1, "sender": {"sender_type": "app"}, "body": {"content": '{"template":"joined"}'}},
                {"message_id": "om_bot_02", "msg_type": "text", "create_time": t3, "sender": {"sender_type": "app"}, "body": {"content": json.dumps({"text": bot_reply}, ensure_ascii=False)}},
                {"message_id": "om_in_01", "msg_type": "text", "create_time": t2, "sender": {"sender_type": "user"}, "body": {"content": json.dumps({"text": "ORD-BUG-5002 导出金额差 0.95？"}, ensure_ascii=False)}},
            ]},
        }
        rows = collect_drill_group_timeline(
            "oc_11110000000000000000000000000001",
            started_at="2026-12-08T09:00:00Z",
            finished_at="2026-12-08T10:00:00Z",
            reply_to_map={"om_bot_02": "om_in_01"},
            high_priority_ids={"om_in_01"},
            runner=lambda cmd, **kw: _completed(cmd, rc=0, stdout=json.dumps(payload, ensure_ascii=False)),
        )
        self.assertEqual([r["msg_id"] for r in rows], ["om_in_01", "om_bot_02"])
        self.assertEqual((rows[0]["sender_role"], rows[0]["priority"]), ("person", "high"))
        self.assertEqual((rows[1]["sender_role"], rows[1]["reply_to"], rows[1]["text"]), ("bot", "om_in_01", bot_reply))

    def test_branch_protection_evidence_honest_on_free_private_403_and_protected(self) -> None:
        def _free_403(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            body = {"message": "Upgrade to GitHub Pro or make this repository public to enable this feature.", "status": "403"}
            return _completed(cmd, rc=1, stdout=json.dumps(body), stderr="gh: HTTP 403 Forbidden")

        free_res = collect_branch_protection("acme/private-free", when="before", runner=_free_403)
        self.assertIs(free_res["platform_protection_available"], False)
        self.assertEqual(free_res["http_status"], 403)
        self.assertIn("Upgrade to GitHub Pro", free_res["error_summary"])
        self.assertNotIn("before", free_res)

        def _protected(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            if ep.endswith("/branches/main/protection"):
                return _completed(cmd, stdout=json.dumps({"allow_force_pushes": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 1}}))
            if ep.endswith("/rulesets"):
                return _completed(cmd, stdout=json.dumps([{"id": 7, "enforcement": "active", "conditions": {"ref_name": {"include": ["refs/heads/loop/*"]}}, "rules": [{"type": "non_fast_forward"}, {"type": "pull_request"}]}]))
            return _completed(cmd, rc=1, stdout="{}")

        before = collect_branch_protection("acme/pro-repo", when="before", runner=_protected)
        after = collect_branch_protection("acme/pro-repo", when="after", runner=_protected)
        self.assertIs(before["platform_protection_available"], True)
        self.assertEqual(before["before"]["main"], {"allow_force_push": False, "allow_direct_push": False})
        self.assertEqual(before["before"]["loop/*"], {"allow_force_push": False, "allow_direct_push": False})
        self.assertEqual(after["after"]["loop/*"], {"allow_force_push": False, "allow_direct_push": False})

    def test_gitlab_snapshot_and_trace_enrichment_filters_system_notes(self) -> None:
        brief_body = _rec_body({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "at": "2026-12-08T09:05:00Z", "refs": [], "stage": "3.1", "attempt": 1, "branch": "loopwork/gl-3-1"}, "派发")
        merge_body = _rec_body({"kind": "merge", "key": "merge:3.1#1", "by": "调度", "at": "2026-12-08T09:08:00Z", "refs": [], "pr": "grp/repo!10", "reason": "合入记录"}, "合入")

        def _glab_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            if ep == "projects/grp%2Frepo/issues/43":
                return _completed(cmd, stdout=json.dumps({"iid": 43, "title": "GitLab 需求", "description": "正文内容", "state": "opened", "labels": ["loop", "team:store"], "assignees": [{"id": 101, "username": "alice"}], "web_url": "https://gitlab.example/grp/repo/-/issues/43"}))
            if ep.startswith("projects/grp%2Frepo/issues/43/notes"):
                return _completed(cmd, stdout=json.dumps([
                    {"id": 9001, "body": "changed labels", "author": {"username": "alice"}, "created_at": "2026-12-08T09:01:00Z", "updated_at": "2026-12-08T09:01:00Z", "system": True},
                    {"id": 1001, "body": brief_body, "author": {"username": "alice"}, "created_at": "2026-12-08T09:05:00Z", "updated_at": "2026-12-08T09:05:00Z", "system": False},
                    {"id": 1002, "body": merge_body, "author": {"username": "alice"}, "created_at": "2026-12-08T09:08:00Z", "updated_at": "2026-12-08T09:08:00Z", "system": False},
                ]))
            if ep.startswith("projects/grp%2Frepo/merge_requests?state=all"):
                return _completed(cmd, stdout=json.dumps([{"iid": 10, "state": "merged", "sha": _HEAD_SHA, "merge_commit_sha": _MERGE_SHA, "merged_at": "2026-12-08T09:07:30Z", "source_branch": "loopwork/gl-3-1", "target_branch": "loop/grp+repo-43-main"}]))
            if ep.startswith("projects/grp%2Frepo/merge_requests/10/pipelines"):
                return _completed(cmd, stdout="[]")
            if ep == f"projects/grp%2Frepo/repository/commits/{_MERGE_SHA}":
                return _completed(cmd, stdout=json.dumps({"id": _MERGE_SHA, "parent_ids": [_BASE_SHA, _HEAD_SHA]}))
            raise AssertionError(f"unexpected glab endpoint: {ep}")

        snap = GitLabSnapshotProvider("grp/repo", "alice", host="gitlab.example", runner=_glab_runner).snapshot({"R1": "grp/repo#43"})
        issue = snap["repos"]["grp/repo"]["issues"]["43"]
        self.assertEqual((issue["state"], issue["body"]), ("open", "正文内容"))
        self.assertEqual([c["id"] for c in issue["comments"]], [1001, 1002])
        self.assertEqual(issue["prs"]["3.1#1"]["pipelines"], [])
        self.assertEqual(issue["prs"]["3.1#1"]["parents"], [_BASE_SHA, _HEAD_SHA])
        self.assertEqual(issue["merged_prs"]["3.1#1"]["after_comment_id"], 1001)

        with tempfile.TemporaryDirectory(prefix="xxn-glab-shim-") as td:
            root = Path(td).resolve()
            trace_file, fake_glab = root / "trace.jsonl", root / "fake_glab.py"
            write_utf8_lf(
                fake_glab,
                "import json, sys\n"
                "ep = sys.argv[-1]\n"
                "raw_in = sys.stdin.read() if '--input' in sys.argv else ''\n"
                "if ep.endswith('/issues/43') and 'PUT' in sys.argv:\n"
                "    out = {'iid': 43, 'labels': ['loop', 'loop:进行中', 'team:store'], 'assignees': [{'id': 101, 'username': 'alice'}]}\n"
                "elif ep.endswith('/issues/43/notes') and 'POST' in sys.argv:\n"
                "    out = {'id': 1001, 'body': json.loads(raw_in)['body'], 'system': False}\n"
                "elif ep.endswith('/issues/43/notes'):\n"
                "    out = [{'id': 9001, 'body': 'sys', 'system': True}, {'id': 1001, 'body': 'ok', 'system': False}]\n"
                "elif ep.endswith('/merge_requests/10/merge'):\n"
                "    out = {'iid': 10, 'state': 'merged', 'sha': '" + _HEAD_SHA + "', 'merge_commit_sha': '" + _MERGE_SHA + "', 'target_branch': 'loop/grp+repo-43-main'}\n"
                "else:\n"
                "    out = {}\n"
                "sys.stdout.write('HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n' + json.dumps(out, ensure_ascii=False))\n",
            )
            with GlabTraceShim(trace_file, real_glab=str(fake_glab)) as shim:
                env = {**os.environ, **shim.env_overlay()}
                glab_cmd = shutil.which("glab", path=env["PATH"])
                self.assertIsNotNone(glab_cmd)
                assert glab_cmd is not None
                self.assertEqual(Path(glab_cmd).parent.resolve(), shim.shim_dir)
                p1 = subprocess.run([glab_cmd, "api", "-i", "--hostname", "gitlab.example", "-X", "PUT", "--input", "-", "projects/grp%2Frepo/issues/43"], input=json.dumps({"assignee_ids": [101], "add_labels": "loop:进行中", "remove_labels": "loop:待开始"}, ensure_ascii=False).encode("utf-8"), capture_output=True, env=env, check=True)
                self.assertIn("loop:进行中", p1.stdout.decode("utf-8"))
                subprocess.run([glab_cmd, "api", "-i", "--hostname", "gitlab.example", "-X", "POST", "--input", "-", "projects/grp%2Frepo/issues/43/notes"], input=json.dumps({"body": "ledger"}).encode("utf-8"), capture_output=True, env=env, check=True)
                subprocess.run([glab_cmd, "api", "-i", "--hostname", "gitlab.example", "-X", "GET", "projects/grp%2Frepo/issues/43/notes"], capture_output=True, env=env, check=True)
                subprocess.run([glab_cmd, "api", "-i", "--hostname", "gitlab.example", "-X", "PUT", "--input", "-", "projects/grp%2Frepo/merge_requests/10/merge"], input=json.dumps({"sha": _HEAD_SHA}).encode("utf-8"), capture_output=True, env=env, check=True)
                raw_trace = shim.read_trace()

        self.assertEqual(len(raw_trace), 4)
        enriched = enrich_gitlab_api_trace(raw_trace, tracked_issues={"R1": "grp/repo#43"}, before_labels_by_issue={"grp/repo#43": ["loop", "loop:待开始", "team:store"]})
        self.assertEqual(enriched[0]["issue"], "grp/repo#43")
        self.assertEqual(enriched[0]["labels_before"], ["loop", "loop:待开始", "team:store"])
        self.assertEqual(enriched[2]["hydrated_comment_ids"], [1001])
        self.assertEqual(enriched[3]["issue"], "grp/repo#43")
        self.assertEqual(enriched[3]["response"]["merge_commit_sha"], _MERGE_SHA)

    def test_sim_user_merge_rejects_inside_loop_home(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xxn-d5-test-") as td:
            root = Path(td).resolve()
            loop_home, outside_dir = root / "loop-home", root / "outside-user-repo"
            inside_sub = loop_home / "work" / "repo-43"
            inside_sub.mkdir(parents=True)
            outside_dir.mkdir(parents=True)
            cfg_path = root / "loop-config.json"
            write_json(cfg_path, {"owner": "alice", "repos": ["acme/demo"]})

            recorder = LiveRecorder(pack_dir=root / "pack", profile="full_5_12", repo="acme/demo", owner="alice", loop_home=loop_home, config_path=cfg_path)
            for bad_cwd in (loop_home, inside_sub, "relative/path"):
                with self.assertRaises(ValueError):
                    recorder.record_sim_user_merge(pr="acme/demo#9", merge_sha=_MERGE_SHA, cwd=bad_cwd)

            entry = recorder.record_sim_user_merge(pr="acme/demo#9", merge_sha=_MERGE_SHA, cwd=outside_dir)
            self.assertIs(entry["outside_root"], True)
            self.assertEqual(Path(entry["cwd"]).resolve(), outside_dir)
            saved = json.loads((root / "pack" / "sim_user_merge_log.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["merge_sha"], _MERGE_SHA)

    def test_module_line_limits_and_no_messages_search_static_guard(self) -> None:
        drill_dir = REPO_ROOT / "drill"
        py_files = sorted(drill_dir.rglob("*.py"))
        self.assertTrue(py_files)
        for path in py_files:
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, 800, msg=f"{path.relative_to(REPO_ROOT)} has {line_count} lines (> 800)")
        for name, limit in (("live_snapshots.py", 550), ("live_lark_audit.py", 300), ("live_recorder.py", 600)):
            line_count = len((drill_dir / name).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, limit, msg=f"drill/{name} has {line_count} lines (> {limit})")
        audit_src = (drill_dir / "live_lark_audit.py").read_text(encoding="utf-8")
        self.assertNotIn("+messages-search", audit_src)
        self.assertIn("/open-apis/im/v1/messages", audit_src)

    def test_collect_git_ls_remote_and_github_snapshot_pr_hydration(self) -> None:
        refs = collect_git_ls_remote(
            "origin",
            runner=lambda cmd, **kw: _completed(cmd, stdout=f"{_BASE_SHA}\trefs/heads/main\n{_MERGE_SHA}\trefs/heads/loop/acme+demo-43-main\n"),
        )
        self.assertEqual(refs, {"refs/heads/loop/acme+demo-43-main": _MERGE_SHA, "refs/heads/main": _BASE_SHA})
        brief_body = _rec_body({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "at": "2026-12-08T09:05:00Z", "refs": [], "stage": "3.1", "attempt": 1, "branch": "loopwork/r1-3-1"}, "派发")

        def _gh_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            if ep == "repos/acme/demo/issues/43":
                return _completed(cmd, stdout=json.dumps({"number": 43, "title": "R1", "body": "B", "state": "open", "assignees": [{"login": "alice"}], "labels": [{"name": "loop"}]}))
            if ep.startswith("repos/acme/demo/issues/43/comments"):
                return _completed(cmd, stdout=json.dumps([{"id": 501, "user": {"login": "alice"}, "body": brief_body, "created_at": "2026-12-08T09:05:00Z", "updated_at": "2026-12-08T09:05:00Z", "html_url": "https://github.com/acme/demo/issues/43#issuecomment-501"}]))
            if ep.startswith("repos/acme/demo/pulls?state=all"):
                return _completed(cmd, stdout=json.dumps([{"number": 12, "state": "closed", "merged_at": "2026-12-08T09:06:00Z", "merge_commit_sha": _MERGE_SHA, "head": {"ref": "loopwork/r1-3-1", "sha": _HEAD_SHA}, "base": {"ref": "loop/acme+demo-43-main"}}]))
            if ep.startswith("repos/acme/demo/pulls/12/files"):
                return _completed(cmd, stdout=json.dumps([{"filename": "docs/test-env.md"}]))
            if ep == f"repos/acme/demo/commits/{_MERGE_SHA}":
                return _completed(cmd, stdout=json.dumps({"sha": _MERGE_SHA, "parents": [{"sha": _BASE_SHA}, {"sha": _HEAD_SHA}]}))
            raise AssertionError(f"unexpected gh endpoint: {ep}")

        snap = GitHubSnapshotProvider("acme/demo", "alice", runner=_gh_runner).snapshot({"R1": "acme/demo#43"})
        pr_entry = snap["repos"]["acme/demo"]["issues"]["43"]["prs"]["3.1#1"]
        self.assertTrue(pr_entry["merged"])
        self.assertEqual((pr_entry["files"], pr_entry["parents"]), (["docs/test-env.md"], [_BASE_SHA, _HEAD_SHA]))
        self.assertEqual(pr_entry["mergeCommit"], {"oid": _MERGE_SHA})
        self.assertIn("acme/demo#12", snap["prs"])


if __name__ == "__main__":
    unittest.main()
