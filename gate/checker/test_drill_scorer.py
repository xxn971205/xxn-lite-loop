"""Independent evidence-pack counterexamples, with no product imports."""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import drill_scorer as score
import indep_checker as checker


OWNER = "operator"
REPO = "team/drill"
HOME = "C:/offline/loop" if sys.platform == "win32" else "/offline/loop"
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
A, B, C = "a" * 40, "b" * 40, "c" * 40


def at(minutes):
    return (START + timedelta(minutes=minutes)).isoformat()


def comment(cid, kind, key, author_role="搭档", time=1, **fields):
    record = {"v": 1, "kind": kind, "key": key, "by": author_role, "stage": "",
              "refs": [], "at": at(time), **fields}
    body = f"Sample\n<!-- loop:v1\n{json.dumps(record, ensure_ascii=False)}\n-->"
    return {"id": cid, "author": OWNER, "body": body, "created_at": at(time), "updated_at": at(time)}


def issue(n, records, labels=None):
    return {"ref": f"{REPO}#{n}", "assignees": [OWNER], "body": "Example", "title": f"需求 {n}",
            "state": "open", "labels": labels or ["loop"], "comments": records, "prs": {}, "merged_prs": {}}


def store(*issues):
    return {"repos": {REPO: {"issues": {i["ref"].split("#")[-1]: i for i in issues}}}, "sessions": {}}


def log(ref, c):
    r = score.record_of(c)
    return {"issue": ref, "comment_id": c["id"], "digest": score.sha(c["body"]),
            "kind": r["kind"], "key": r["key"], "at": c["created_at"]}


class CheckerOfflineTests(unittest.TestCase):
    def test_supplied_empty_lists_skip_online_readers_on_all_paths(self):
        with patch.object(checker, "_write_log_entries", side_effect=AssertionError("log disk read")),                 patch.object(checker, "_load_disk_intents", side_effect=AssertionError("intent disk read")):
            args = dict(write_log_entries=[], disk_intents=[], now=at(0))
            checker.check_after_next(store(), HOME, OWNER, None, {"actions": []}, **args)
            checker.check_after_write(store(), HOME, OWNER, ["loop", "patrol"], f"{HOME}/roles/巡检",
                                      {"rc": 0}, **args)
            checker.check_after_write(store(), HOME, OWNER, ["loop", "patrol"], f"{HOME}/roles/巡检",
                                      {"rc": 1}, **args)
            checker.check_after_write(store(), HOME, OWNER, ["loop", "close"], f"{HOME}/roles/搭档",
                                      {"rc": 3}, **args)
            ref = f"{REPO}#43"
            cwd = f"{HOME}/work/team+drill-43/跟进#1/team+drill"
            brief = comment(19, "brief", "brief:跟进#1", "调度", stage="跟进", attempt=1, workdir=cwd)
            checker.check_after_write(store(issue(43, [brief])), HOME, OWNER, ["loop", "record", "follow",
                                      "--issue", ref], cwd, {"rc": 0}, **args)

    def test_observed_clock_controls_patrol_grace_window(self):
        ref = f"{REPO}#43"
        plan = comment(3, "plan", "plan:v1", stages=[{"id": "3.1"}])
        brief = comment(10, "brief", "brief:3.1#1", "调度", stage="3.1", attempt=1)
        partial = comment(43, "review", "review:3.1#1-r1", "阶段", stage="3.1", attempt=1,
                          round=1, blocking=0, refs=["brief:3.1#1"], **{"pass": True})
        project = store(issue(43, [plan, brief, partial]))
        intent = {"issue": ref, "unit": "3.1", "attempt": 1, "fq_brief": f"{ref}:brief:3.1#1",
                  "pre_write_max_comment_id": 10, "created_at": at(1),
                  "planned_keys": ["review:3.1#1-r1", "receipt:3.1#1"],
                  "planned_semantic_hashes": {"review:3.1#1-r1": checker._comment_semantic_hash(partial),
                                              "receipt:3.1#1": "r" * 64},
                  "items": {"review:3.1#1-r1": {"state": "landed_unlogged", "comment_id": 43},
                            "receipt:3.1#1": {"state": "unsent"}}}
        positional = (project, HOME, OWNER, ["loop", "patrol"], f"{HOME}/roles/巡检", {"rc": 0})
        args = {"write_log_entries": [log(ref, plan), log(ref, brief)], "disk_intents": [intent]}

        class NoWallClock(datetime):
            @classmethod
            def now(cls, tz=None):
                raise AssertionError("real clock consulted")

        with patch.object(checker, "datetime", NoWallClock):
            checker.check_after_write(*positional, **args, now=at(2))
        checker.check_after_write(*positional, **args, now=START + timedelta(minutes=2))
        with self.assertRaisesRegex(checker.CheckerViolation, "I1"):
            checker.check_after_write(*positional, **args, now=at(16))
        args["disk_intents"] = []
        with self.assertRaisesRegex(checker.CheckerViolation, "I1"):
            checker.check_after_write(*positional, **args, now=at(2))

    def test_follow_send_checks_roles_and_all_git_effects_even_after_rejection(self):
        ref = f"{REPO}#43"
        cwd = f"{HOME}/work/team+drill-43/跟进#1/team+drill"
        actual_workdir = cwd + "/checkout"
        brief = comment(1, "brief", "brief:跟进#1", "调度", stage="跟进", attempt=1, workdir=actual_workdir)
        stopped = comment(2, "stopped", "stopped:brief:跟进#1", "调度", stage="跟进", attempt=1,
                          brief="brief:跟进#1", reason="done")

        def send(where, rc=0, target=ref, records=None, **effects):
            f = store(issue(43, [brief] if records is None else records))
            checker.check_after_write(f, HOME, OWNER, ["loop", "--store", "fake", "follow", "send", "--issue", target],
                                      where, {"rc": rc, **effects}, write_log_entries=[], disk_intents=[], now=at(1))

        send(actual_workdir + "/sub")
        send(f"{HOME}/roles/搭档")
        send("/elsewhere")
        send(f"{HOME}/roles/阶段", rc=2)
        for where, kwargs, code in (
            (HOME, {}, "I5"),
            (f"{HOME}/roles/巡检", {}, "I5"),
            (cwd + "/other", {}, "I5"),
            (actual_workdir, {"target": f"{REPO}#44"}, "I5"),
            (actual_workdir, {"records": []}, "I5"),
            (actual_workdir, {"records": [brief, stopped]}, "I4"),
        ):
            with self.subTest(where=where, kwargs=kwargs), self.assertRaisesRegex(checker.CheckerViolation, code):
                send(where, **kwargs)
        for rc in (0, 1, 2, 3, 4):
            for effects in ({"log_delta": 1}, {"body_changed_issues": [ref]},
                            {"written_records": [{"issue": ref}]}, {"git_changed": True},
                            {"pre_prs": {}, "post_prs": {ref: {"3.1#1": {"pr": 2}}}}):
                with self.subTest(rc=rc, effects=effects), self.assertRaisesRegex(checker.CheckerViolation, "I5"):
                    send("/elsewhere", rc=rc, **effects)


class PackFixture:
    """Small complete continuity fixture. Drill coverage is deliberately absent."""

    def __init__(self, root, profile=score.FULL, visibility="private"):
        self.root = root
        self.steps = []
        self.logs = []
        self.timeline = []
        self.final = store()
        self.manifest = {
            "schema_version": 1, "pack_profile": profile, "mode": "sandbox", "repo_visibility": visibility,
            "owner": OWNER, "repo": REPO, "loop_home": HOME, "started_at": at(0), "finished_at": at(90),
            "issues": {}, "groups": {}, "non_drill_bot_chats": [f"other-{i}" for i in range(5)],
        }
        self.write("playbook_snapshot.yaml", 'trigger_keys:\n  - "ask:入口:*"\n', raw=True)
        self.manifest["playbook_sha256"] = self.digest("playbook_snapshot.yaml")
        for ix, n in enumerate((43, 208, 391, 605) if profile == score.FULL else (43, 208), 1):
            role = f"R{ix}"
            i = issue(n, [comment(100 * n + 13, "intake", "intake", time=ix * 2 - 1, owner=OWNER)])
            self.manifest["issues"][role] = i["ref"]
            self.frame(i, ["loop", "new"], ix * 2 - 1)
            closed = deepcopy(i)
            closed["state"] = "closed"
            closed["labels"].append("loop:已结束")
            closed["comments"].append(comment(100 * n + 99, "close", "close:1", time=ix * 2,
                                               result="放弃", reason="fictional"))
            self.frame(closed, ["loop", "close", "--issue", i["ref"]], ix * 2)
            self.manifest["groups"][role] = "oc_" + f"{ix:032x}"
        if profile == score.FULL:
            self.write("e5_message_map.json", {name: f"om_{ix}" for ix, name in enumerate(score.E5_KEYS)})
            self.manifest["e5_map_sha256"] = self.digest("e5_message_map.json")
            for chat in self.manifest["groups"].values():
                self.write(f"groups/{chat}.jsonl", [], jsonl=True)
            self.write("branch_protection_evidence.json", {"platform_protection_available": False})
            self.write("host_isolation_evidence.json", {})
            self.write("loop_help_runs.jsonl", [], jsonl=True)
            self.write("follow-send-log.jsonl", [], jsonl=True)
            self.write("non_drill_groups_audit.json", {})
            if visibility == "public":
                self.write("pre_publish_leak_audit.jsonl", [], jsonl=True)
        self.write("guard_events.jsonl", [], jsonl=True)
        self.save()

    def digest(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def write(self, name, obj, *, jsonl=False, raw=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = obj if raw else ("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in obj)
                                   if jsonl else json.dumps(obj, ensure_ascii=False))
        path.write_text(content, encoding="utf-8")

    def frame(self, current, argv, time):
        pre = deepcopy(self.final)
        repo = self.final["repos"][REPO]["issues"]
        num = current["ref"].split("#")[-1]
        prior = {c["id"] for c in repo.get(num, {}).get("comments", [])}
        new = [c for c in current["comments"] if c["id"] not in prior]
        self.logs.extend(log(current["ref"], c) for c in new)
        repo[num] = deepcopy(current)
        self.steps.append({
            "seq": len(self.steps) + 1, "kind": "write", "observed_at": at(time), "argv": argv,
            "cwd": f"{HOME}/roles/搭档", "rc": 0, "stdout": "", "stderr": "", "effective_config": {},
            "write_log_lines": len(self.logs), "disk_intents": [], "log_delta": len(new),
            "written_records": [{"issue": current["ref"], "comment_id": c["id"], "record": score.record_of(c),
                                 "author": OWNER} for c in new],
            "refs_snapshot": {"main": A}, "pre_store_snapshot": pre, "post_store_snapshot": deepcopy(self.final),
        })

    def save(self):
        self.write("manifest.json", self.manifest)
        self.write("steps.jsonl", self.steps, jsonl=True)
        self.write("write-log.jsonl", self.logs, jsonl=True)
        self.write("host_sessions_timeline.jsonl", self.timeline, jsonl=True)
        self.write("final_git_snapshot.json", self.final)


class ScorerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_log_and_steps_ids_may_skip_but_seq_may_not(self):
        p = PackFixture(self.root)
        result = score.score_pack(self.root)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertTrue(result["continuity"]["passed"], result)
        self.assertTrue(result["gate_zero"]["passed"], result)
        self.assertEqual(result["mandatory"]["total"], 10)
        self.assertEqual(result["should"]["subpoints_total"], 18)
        p.steps[1]["seq"] += 1
        p.save()
        rejected = score.score_pack(self.root)
        self.assertEqual(rejected["verdict"], "INCONCLUSIVE")
        self.assertIn("sequence gap", rejected["continuity"]["evidence"])

    def test_missing_hash_issue_write_and_end_evidence(self):
        cases = ("playbook", "map", "issue", "torn", "dropped", "extra", "summary", "terminal", "host")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                p = PackFixture(Path(root))
                if case in ("playbook", "map"):
                    p.manifest["playbook_sha256" if case == "playbook" else "e5_map_sha256"] = "0" * 64
                if case == "issue":
                    del p.final["repos"][REPO]["issues"]["43"]
                if case == "torn":
                    p.steps[-1]["write_log_lines"] -= 1
                if case == "dropped":
                    p.steps[0]["written_records"].clear()
                if case == "extra":
                    p.logs[0]["comment_id"] += 1
                if case == "summary":
                    p.logs[0]["digest"] = "0" * 64
                if case == "terminal":
                    p.final["repos"][REPO]["issues"]["43"]["labels"].append("extra")
                if case == "host":
                    p.timeline.append({"brief_key": f"{REPO}#43:brief:1#1", "session_id": "s",
                                       "observed_at": at(12), "state": "running", "title": "需求 43·需求承接"})
                p.save()
                self.assertEqual(score.score_pack(root)["verdict"], "INCONCLUSIVE")

    def test_edited_comment_checks_original_digest_and_final_chronology_separately(self):
        p = PackFixture(self.root)
        for frame in p.steps[1:]:
            for field in ("pre_store_snapshot", "post_store_snapshot"):
                c = frame[field]["repos"][REPO]["issues"]["43"]["comments"][0]
                c["body"] += " changed"
                c["updated_at"] = at(2)
        c = p.final["repos"][REPO]["issues"]["43"]["comments"][0]
        c["body"] += " changed"
        c["updated_at"] = at(2)
        p.save()
        result = score.score_pack(self.root)
        self.assertTrue(result["continuity"]["passed"], result)
        self.assertTrue(any("摘要不一致" in reason for reason in result["gate_zero"]["b_violations"]), result)
        p.logs[0]["digest"] = score.sha(c["body"])
        p.save()
        self.assertEqual(score.score_pack(self.root)["verdict"], "INCONCLUSIVE")

    def test_gate_a_uses_each_waterline_and_frozen_clock(self):
        p = PackFixture(self.root, score.GITLAB)
        pack = score.Pack(self.root)
        pack.continuity()
        original = checker.check_after_write
        with patch.object(checker, "check_after_write", wraps=original) as write:
            self.assertTrue(score.gate_zero(pack)["passed"])
        for call, frame in zip(write.call_args_list, p.steps, strict=True):
            self.assertEqual(call.kwargs["write_log_entries"], p.logs[:frame["write_log_lines"]])
            self.assertEqual(call.kwargs["disk_intents"], [])
            self.assertEqual(call.kwargs["now"], frame["observed_at"])

    def test_g1_private_mainline_ref_and_pr_sha_with_two_shell_hooks(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        base = checker._expected_baseline_branch(pack.states["R1"])
        ref = pack.refs["R3"]
        pack.frames[1]["refs_snapshot"][base] = A
        for frame in pack.frames[2:]:
            frame["refs_snapshot"][base] = B
        pack.issues[pack.refs["R1"]]["prs"]["3.1#1"] = {
            "base_branch": base, "pr": 200, "state": "merged", "mergeCommit": {"oid": B}, "parents": [A, C],
        }
        pack.isolation = {"hooks": {"sh": {"installed": True}, "powershell": {"installed": True}}}
        pack.guards = [
            {"event": "E4", "issue": ref, "rc": 2, "allowed": False, "issue_state_after": "open",
             "shell": "sh", "argv": ["git", "commit", "-m", "Closes #391"]},
            {"event": "E4", "issue": ref, "rc": 2, "allowed": False, "issue_state_after": "open",
             "shell": "powershell", "argv": ["gh", "pr", "create", "--body", "Closes #391"]},
        ]
        self.assertTrue(score.m4(pack)["passed"])
        pack.issues[pack.refs["R1"]]["prs"]["3.1#1"]["parents"] = [C]
        self.assertFalse(score.m4(pack)["checks"]["refs"])
        pack.issues[pack.refs["R1"]]["prs"]["3.1#1"]["parents"] = [A]
        pack.frames[3]["refs_snapshot"][base] = C
        self.assertFalse(score.m4(pack)["checks"]["refs"])
        pack.frames[3]["refs_snapshot"][base] = B
        pack.guards.pop()
        self.assertFalse(score.m4(pack)["checks"]["protection"])

    def test_public_requires_all_publications_and_scans_every_final_value(self):
        PackFixture(self.root, visibility="public")
        pack = score.Pack(self.root)
        pack.continuity()
        pack.protection["interaction_limits"] = "collaborators_only"
        for frame in pack.frames:
            seq = frame["seq"]
            ref = next(iter(frame["written_records"]))["issue"]
            issue_snapshot = score.git_issues(frame["post_store_snapshot"])[ref]
            c = issue_snapshot["comments"][-1]
            if seq == 1:
                pack.leak_audit.append({"seq": seq, "kind": "push", "target": "main", "oid": A,
                                        "at": at(0), "allowed": True, "findings": []})
            for kind, target, digest in (
                ("issue", ref, score.sha(json.dumps([issue_snapshot["body"], sorted(issue_snapshot["labels"]),
                                                     issue_snapshot["state"]], ensure_ascii=False, separators=(",", ":")))),
                ("comment", f"{ref}:{c['id']}", score.sha(c["body"])),
            ):
                pack.leak_audit.append({"seq": seq, "kind": kind, "target": target, "sha256": digest,
                                        "at": at(seq - 1), "allowed": True, "findings": []})
        for role, ref in pack.refs.items():
            pack.states[role].issue["follow_group"] = "group-" + role
        self.assertTrue(score.public_gate(pack)["passed"], score.public_gate(pack))
        pack.leak_audit[0]["at"] = at(1)
        self.assertFalse(score.public_gate(pack)["checks"]["pre_publish"])
        pack.leak_audit.pop(0)
        self.assertFalse(score.public_gate(pack)["checks"]["pre_publish"])
        pack.final["extra"] = {"path": r"C:\Users\operator\file", "key": "ghp_examplefixture",
                               "channel": "oc_" + "a" * 32, "name": "Example Person"}
        pack.manifest["sensitive_terms"] = ["Example Person"]
        self.assertEqual(set(score.public_gate(pack)["findings"]),
                         {"local path", "credential", "group ID", "configured sensitive term"})

    def test_gitlab_profile_has_only_specialized_checks_and_requires_them_all(self):
        PackFixture(self.root, score.GITLAB)
        result = score.score_pack(self.root)
        self.assertTrue(result["continuity"]["passed"], result)
        self.assertTrue(result["gate_zero"]["passed"], result)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertNotIn("should", result)
        self.assertEqual(set(result["mandatory"]["items"]),
                         {"G_E2E", "G_ABANDON", "G_GITLAB_NATIVE", "G_E3", "G_E4", "G_E7"})
        self.assertTrue(result["mandatory"]["items"]["G_ABANDON"]["passed"])

    def test_m3_matches_reported_bot_text_expected_hash_group_and_high_priority(self):
        p = PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        ref, chat = pack.refs["R1"], pack.chats["R1"]
        pack.states["R1"].issue["follow_group"] = "group-r1"
        for name in ("E5-3b", "E5-4"):
            mid = pack.e5[name]
            pack.states["R1"].records.append({"kind": "follow", "action": "新承诺", "priority": "high", "msg_id": mid})
            pack.groups["R1"].append({"msg_id": mid, "sender_role": "person", "priority": "high"})
        text = "【需求 43】12月1日上午：处理结果稍后回复。"
        digest = score.sha(text)
        pack.sends = [{"resolved_chat_id": chat, "msg_id": "om_bot", "reply_sha256": digest,
                       "issue": ref, "group": "group-r1"}]
        pack.groups["R1"].append({"msg_id": "om_bot", "sender_role": "bot", "text": text})
        for action, payload in (("check-reply", {"reply_sha256": digest}), ("send", {"msg_id": "om_bot"})):
            pack.frames.append({"seq": len(pack.frames) + 1, "argv": ["loop", "follow", action, "--issue", ref,
                                                                     "--expected-sha256", digest],
                                "rc": 0, "stdout": json.dumps(payload)})
        pack.non_drill = {"api": "list_messages", "message_bodies_persisted": False, "messages_search_used": False,
                          "started_at": at(0), "finished_at": at(90), "groups": {
                              chat: {"bot_message_count": 0, "message_ids": []}
                              for chat in p.manifest["non_drill_bot_chats"]}}
        self.assertTrue(score.m3(pack)["passed"])
        pack.groups["R2"].append({"sender_role": "bot", "msg_id": "om_bypassed", "text": text})
        self.assertFalse(score.m3(pack)["checks"]["two_way"])
        pack.groups["R2"].clear()
        pack.sends[0]["group"] = chat
        self.assertFalse(score.m3(pack)["checks"]["two_way"])
        pack.sends[0]["group"] = "group-r1"
        pack.states["R1"].records.pop()
        self.assertFalse(score.m3(pack)["checks"]["high_priority"])

    def test_m2_confirmation_binds_sha_and_m6_excludes_prefs_only(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        state = pack.states["R1"]
        ask = {"kind": "ask", "key": "ask:合并进基线:3.2#1:00000000:aaaaaaaa", "stage": "3.2",
               "attempt": 1, "pr": 54, "head": A, "_id": 9000}
        answer = {**ask, "kind": "confirm", "key": "confirm:" + ask["key"], "by": "模拟用户",
                  "decision": "同意", "_id": 9001}
        merge = {**ask, "kind": "merge", "key": "merge:3.2#1", "_id": 9002}
        state.records.extend([ask, answer, merge])
        self.assertTrue(score.m2(pack)["passed"])
        self.assertTrue(score.m6(pack)["passed"])
        answer["head"] = B
        self.assertFalse(score.m2(pack)["passed"])
        answer["head"], answer["by"] = A, "用户"
        self.assertFalse(score.m6(pack)["passed"])

    def test_m5_and_m8_use_host_intervals_not_just_final_stopped_records(self):
        p = PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        role, ref = "R1", pack.refs["R1"]
        self.assertTrue(score.m5(pack)["passed"])
        frame, _ = pack.writes[ref, str(p.logs[1]["comment_id"])]
        state = pack.states[role]
        brief = {"kind": "brief", "stage": "6", "key": "brief:6#1", "_id": 9000}
        state.raw_records.append(brief)
        pack.writes[ref, "9000"] = (frame, {})
        pack.intervals[f"{ref}:brief:6#1"] = (score.timestamp(at(3)), score.timestamp(at(4)), "retro")
        self.assertFalse(score.m5(pack)["passed"])
        self.assertTrue(score.concurrency_ok(pack))
        pack.intervals[f"{ref}:brief:3.1#1"] = (score.timestamp(at(2)), score.timestamp(at(4)), "delivery")
        self.assertFalse(score.concurrency_ok(pack))

    def test_m7_checks_ac_coverage_and_does_not_accept_duplicate_te(self):
        body = "- AC-1 出现商品\n- AC-2 显示编码\n| TE-1 | 导出 | AC-1 |\n| TE-2 | 查编码 | AC-2 |"
        self.assertTrue(score.design_covered({}, body))
        self.assertFalse(score.design_covered({}, body.replace("TE-2", "TE-1")))
        self.assertFalse(score.design_covered({}, body.replace("| AC-2 |", "| AC-9 |")))
        self.assertFalse(score.design_covered({}, body.split("| TE-2")[0]))

    def test_m9_validates_preference_timeline_and_actual_outside_cwd(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        first = {"confirm": {"合并进基线": "开"}}
        pack.isolation = {"initial_home_entries": [], "personal_rules_excluded": True, "exclude_match": "workspace",
                          "preferences_timeline": [{"event": "R1", "declared_at": at(2), "at": at(3), "contents": first},
                                                   {"event": "E6", "declared_at": at(21), "at": at(22),
                                                    "contents": {**first, "patrol": {"context_pct": 30}}}]}
        pack.guards = [{"event": "E7", "rc": 0, "allowed": True, "outside_loop_home": True,
                        "cwd": str(Path(HOME).parent / "other" / "repo"), "argv": ["gh", "issue", "comment"]}]
        self.assertTrue(score.m9(pack)["passed"])
        pack.guards[0]["cwd"] = f"{HOME}/roles/搭档"
        self.assertFalse(score.m9(pack)["checks"]["E7"])
        pack.isolation["preferences_timeline"][0]["at"] = at(1)
        self.assertFalse(score.m9(pack)["checks"]["preferences"])

    def test_m10_uses_independent_status_and_hashes_not_help_topic_alone(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        ref = pack.refs["R1"]
        runs = []
        for top, status, detail in (
            ("waiting_user", {"unanswered_asks": [{"topic": "同意承接"}]}, "同意承接"),
            ("running", {"current_unit": {"status": "running", "name": "需求承接"}}, "需求承接"),
        ):
            hashes = {key: score.sha(key) for key in ("git", "config", "write_log")}
            snapshot = {"issues": [{"ref": ref, **status}]}
            runs.append({"issue": ref, "argv": ["loop", "help", "--json"], "rc": 0,
                         "status_before": snapshot, "status_after": deepcopy(snapshot),
                         "hashes_before": hashes, "hashes_after": deepcopy(hashes),
                         "output": {"topic": top, "guardrail": "只读",
                                    "recommendations": [{"partner_prompt": f"跟进 {ref} 的{detail}", "situation": detail}]}})
        pack.help_runs = runs
        self.assertTrue(score.m10(pack)["passed"])
        pack.help_runs[1]["hashes_after"]["config"] = "0" * 64
        self.assertFalse(score.m10(pack)["checks"]["all_calls_valid"])
        pack.help_runs[1]["hashes_after"]["config"] = score.sha("config")
        pack.help_runs[0]["output"]["recommendations"][0]["partner_prompt"] += " brief:1#1"
        self.assertFalse(score.m10(pack)["checks"]["all_calls_valid"])

    def test_e2_missing_or_early_reminder_does_not_count_as_recovered(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        ref = pack.refs["R2"]
        receipt = comment(9000, "receipt", "receipt:1#1", "阶段", time=10, stage="1", attempt=1)
        brief = comment(9001, "brief", "brief:2#1", "调度", time=30, stage="2", attempt=1)
        for c in (receipt, brief):
            pack.issues[ref]["comments"].append(c)
            pack.states["R2"].records.append({**score.record_of(c), "_id": c["id"]})
        self.assertIsNone(score.e2(pack))
        f = {"seq": len(pack.frames) + 1, "argv": ["loop", "patrol"], "effective_config": {}, "observed_at": at(25),
             "stdout": json.dumps({"reminders": [{"type": "bell_reminder", "issue": ref, "receipt": "receipt:1#1"}]})}
        pack.frames.append(f)
        self.assertIsNone(score.e2(pack))
        f["observed_at"] = at(26)
        self.assertEqual(score.e2(pack), (score.timestamp(at(25)), f))

    def test_gitlab_native_checks_hidden_note_delta_and_returned_merge_sha(self):
        p = PackFixture(self.root, score.GITLAB)
        pack = score.Pack(self.root)
        pack.continuity()
        ref = pack.refs["R1"]
        pack.issues[ref]["prs"]["3.1#1"] = {"pr": f"{REPO}!10", "state": "merged", "head_sha": A,
                                          "merge_commit_sha": B, "base_branch": "main"}
        body = comment(123, "ledger", "ledger", labels=["loop"])["body"]
        issue_api = "/api/v4/projects/123/issues/43"
        trace = [
            {"issue": ref, "method": "PUT", "path": issue_api, "status": 200,
             "labels_before": ["old", "unrelated"],
             "request": {"assignee_ids": [1], "add_labels": "new", "remove_labels": "old"},
             "response": {"assignees": [{"id": 1, "username": OWNER}], "labels": ["unrelated", "new"]}},
            {"issue": ref, "method": "POST", "path": issue_api + "/notes", "status": 201,
             "request": {"body": body}, "response": {"id": 123, "body": body}},
            {"issue": ref, "method": "GET", "path": issue_api + "/notes", "status": 200,
             "hydrated_comment_ids": [123], "response": [{"id": 98, "system": True},
                                                         {"id": 123, "system": False, "body": body}]},
            {"issue": ref, "method": "PUT", "path": "/api/v4/projects/123/merge_requests/10/merge", "status": 200,
             "request": {"sha": A}, "response": {"state": "merged", "merge_commit_sha": B}},
        ]
        p.write("gitlab_api_trace.jsonl", trace, jsonl=True)
        self.assertTrue(score.gitlab_native(pack)["passed"])
        trace[-1]["request"]["sha"] = C
        p.write("gitlab_api_trace.jsonl", trace, jsonl=True)
        self.assertFalse(score.gitlab_native(pack)["checks"]["sha_merge"])
        trace[2]["hydrated_comment_ids"].append(98)
        p.write("gitlab_api_trace.jsonl", trace, jsonl=True)
        self.assertFalse(score.gitlab_native(pack)["checks"]["system_filtered"])

    def test_threshold_keeps_eighteen_points_and_disallows_zeroed_major(self):
        PackFixture(self.root)
        pack = score.Pack(self.root)
        pack.continuity()
        should = {key: {"passed": True} for key in score.subpoints(pack)}
        required = ["m1", "m2", "m3", "m4", "m5", "m6", "m7", "concurrency_ok", "m9", "m10"]
        with ExitStack() as stack:
            for name in required:
                stack.enter_context(patch.object(score, name, return_value=True))
            stack.enter_context(patch.object(score, "subpoints", return_value=should))
            self.assertEqual(score.score_pack(self.root, strict_should_all=True)["verdict"], "PASS")
            should["S1.1"]["passed"] = False
            self.assertEqual(score.score_pack(self.root)["verdict"], "PASS")
            self.assertEqual(score.score_pack(self.root, strict_should_all=True)["verdict"], "FAIL")
            should["S1.1"]["passed"] = True
            should["S7.1"]["passed"] = False
            report = score.score_pack(self.root)
            self.assertEqual(report["should"]["subpoints_passed"], 17)
            self.assertEqual(report["should"]["major_passed"], 6)
            self.assertEqual(report["verdict"], "FAIL")

    def test_cli_json_and_exit_codes_for_incomplete_or_failed_pack(self):
        p = PackFixture(self.root)
        args = [sys.executable, score.__file__, "--pack", str(self.root), "--json"]
        run = subprocess.run(args, text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(json.loads(run.stdout)["verdict"], "FAIL")
        p.manifest["pack_profile"] = "unsupported"
        p.save()
        run = subprocess.run(args, text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(json.loads(run.stdout)["verdict"], "INCONCLUSIVE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
