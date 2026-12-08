"""Independent evidence-pack counterexamples, with no product imports."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import drill_pack as evidence
import drill_scorer as score
import drill_should as should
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
    r = evidence.record_of(c)
    return {"issue": ref, "comment_id": c["id"], "digest": evidence.sha(c["body"]),
            "kind": r["kind"], "key": r["key"], "at": c["created_at"]}


class CheckerOfflineTests(unittest.TestCase):
    def test_supplied_empty_lists_skip_online_readers_on_all_paths(self):
        with (
            patch.object(checker, "_write_log_entries", side_effect=AssertionError("log disk read")),
            patch.object(checker, "_load_disk_intents", side_effect=AssertionError("intent disk read")),
        ):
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
        with self.assertRaisesRegex(checker.CheckerViolation, "I5"):
            send("/elsewhere")
        for flag in ("--help", "-h"):
            checker.check_after_write(store(), HOME, OWNER, ["loop", "follow", "send", flag],
                                      "/elsewhere", {"rc": 0}, write_log_entries=[], disk_intents=[], now=at(1))
        multi_repo_path = cwd.rsplit("/", 1)[0] + "/team+other"
        multi_repo = comment(1, "brief", "brief:跟进#1", "调度", stage="跟进", attempt=1,
                             workdir={REPO: actual_workdir, "team/other": multi_repo_path})
        send(actual_workdir, records=[multi_repo])
        send(multi_repo_path, records=[multi_repo])
        wrong_repo = comment(1, "brief", "brief:跟进#1", "调度", stage="跟进", attempt=1,
                             workdir={REPO: multi_repo_path})
        with self.assertRaisesRegex(checker.CheckerViolation, "I5"):
            send(multi_repo_path, records=[wrong_repo])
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


DESIGN = """# 需求
1. AC-1 显示商品
| **AC-2** | 显示编码 |

| **TE-1** | 查商品 | AC-1 |
| **TE-2** | 查编码 | AC-2 |
"""
NAMES = {"1": "需求承接", "2": "需求规划", "3.1": "首片交付", "3.2": "次片交付",
         "4": "环境验证", "5": "合并主分支", "6": "采集分析复盘"}


class Drill:
    """Build the platform, CLI, local log and H6 observations of one complete drill."""

    def __init__(self, root, *, public=False, gl=False, changes=()):
        self.root = root
        self.gl = gl
        self.changes = set(changes)
        self.steps, self.logs, self.timeline = [], [], []
        self.now = self.cid = 0
        self.final = store()
        self.refs = {"main": A}
        self.e5 = {name: f"om_in{i}" for i, name in enumerate(should.E5_KEYS)}
        self.issues = {f"R{i}": issue(n, []) for i, n in enumerate((43, 208) if gl else (43, 208, 391, 605), 1)}
        self.opened = {}
        groups = {role: "oc_" + f"{i:032x}" for i, role in enumerate(self.issues, 1)}
        self.manifest = {
            "schema_version": "evidence-pack.v1", "pack_profile": evidence.GITLAB if gl else evidence.FULL,
            "mode": "sandbox", "repo_visibility": "public" if public else "private", "d5_mode": "2B",
            "owner": OWNER, "repo": REPO, "loop_home": HOME, "started_at": at(0.003), "finished_at": at(90),
            "issues": {r: data["ref"] for r, data in self.issues.items()}, "groups": groups,
            "non_drill_bot_chats": [f"other-{i}" for i in range(5)], "sensitive_terms": ["内部客户名"],
        }
        self.guards = []
        self.include_e3 = "E3" not in self.changes
        self.full_drill() if not gl else self.gitlab_drill()
        self.save()

    def write(self, name, obj, *, jsonl=False, raw=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = obj if raw else ("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in obj)
                                   if jsonl else json.dumps(obj, ensure_ascii=False))
        path.write_text(content, encoding="utf-8")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def ref(self, r):
        return self.issues[r]["ref"]

    def base(self, r):
        return "loop/" + self.ref(r).replace("/", "+").replace("#", "-") + "-main"

    def workdir(self, r, ua):
        return f"{HOME}/work/{self.ref(r).replace('/', '+').replace('#', '-')}/{ua.replace(':', '+')}/team+drill"

    def record(self, kind, key, writer="搭档", *, summary=None, **data):
        self.cid += 1
        c = comment(self.cid, kind, key, writer, self.now / 60, **data)
        if self.gl or "milliseconds" in self.changes:
            c["created_at"] = c["updated_at"] = at((self.now + 0.345) / 60).replace("+00:00", "Z")
        if summary:
            c["body"] = c["body"].replace("Sample", summary, 1)
        return c

    def frame(self, r, argv, *records, cwd="搭档", output=None, rc=0, config=None, event=None, report_ledger=False):
        ref = self.ref(r)
        argv = ["loop", *argv]
        if not any(flag in argv for flag in ("--issue", "--action", "--brief")):
            argv += ["--issue", ref]
        before = deepcopy(self.final)
        data = self.issues[r]
        data["comments"].extend(records)
        self.final["repos"].setdefault(REPO, {"issues": {}})["issues"][ref.split("#")[1]] = deepcopy(data)
        written = []
        for c in records:
            rec = evidence.record_of(c)
            if rec["kind"] != "ledger":
                self.logs.append(log(ref, c))
            if rec["kind"] != "ledger" or report_ledger:
                written.append({"issue": ref, "comment_id": c["id"], "record": rec, "author": OWNER})
        f = {
            "seq": len(self.steps) + 1, "kind": "next" if argv[1] == "next" else "write",
            "observed_at": at((self.now + 0.5) / 60), "argv": argv, "cwd": cwd if cwd.startswith(HOME) else f"{HOME}/roles/{cwd}",
            "rc": rc, "stdout": json.dumps(output, ensure_ascii=False) if output is not None else "", "stderr": "",
            "effective_config": config or {"patrol": {"bell_reminder_minutes": 15}},
            "write_log_lines": len(self.logs), "disk_intents": [], "log_delta": len(records) - sum(
                evidence.record_of(c)["kind"] == "ledger" for c in records),
            "written_records": written, "refs_snapshot": dict(self.refs), "pre_store_snapshot": before,
            "post_store_snapshot": deepcopy(self.final),
        }
        if event:
            f["event"] = event
        self.steps.append(f)
        self.now += 1
        return f

    def new(self, r, stages):
        self.frame(r, ["new"], self.record("intake", "intake", owner=OWNER, source="用户", repos=[REPO]))
        self.plan(r, stages)
        self.run(r, "on", 1)
        self.refs[self.base(r)] = self.refs["main"]
        self.frame(r, ["sync"], self.record("ledger", "ledger", "脚本", labels=["loop"]), report_ledger=True)

    def plan(self, r, stages, version=1, gate="关"):
        self.frame(r, ["plan"], self.record("plan", f"plan:v{version}", version=version,
                   tier="直行" if r == "R2" and not self.gl else "定型", review_limit=2, retro=True,
                   stages=[{"id": unit, "name": NAMES[unit], "task": NAMES[unit], "done_when": ["完成"]} for unit in stages],
                   confirm={"合并进基线": gate, "合并主分支": "开"}, follow_group=f"group-{r}"))

    def run(self, r, state, version):
        self.frame(r, ["run", state], self.record("run", f"run:{version}", state=state))

    def design(self, r, version=1, *, complete=True):
        self.issues[r]["body"] = DESIGN if complete else DESIGN.split("| **TE-1**")[0]
        self.frame(r, ["design"], self.record("design", f"design:v{version}", version=version,
                   summary=f"记录需求设计第 {version} 版", origin="用户", missing=[] if complete else ["测试期望"],
                   hash=evidence.sha(self.issues[r]["body"])[:12]))

    def launch(self, r, ua, **kw):
        unit, attempt = ua.rsplit("#", 1)
        key = f"brief:{ua}"
        title = self.issues[r]["title"]
        if unit == "跟进":
            title += "·群跟进·第 1 次"
        elif unit.startswith("3.修-"):
            title += "·修复 B1"
        elif unit.startswith("裁决:"):
            title = f"裁决·{title}·处理阻塞·第 1 次"
        else:
            title += "·" + NAMES[unit]
        if unit.startswith("3."):
            slug = unit.replace("3.修-B", "修B")
            kw.setdefault("branch", f"loopwork/team+drill-{self.ref(r).split('#')[1]}-{slug}-r1")
        rec = self.record("brief", key, "调度", stage=unit, attempt=int(attempt), title=title,
                          session=checker._unit_role(unit), workdir=self.workdir(r, ua), **kw)
        self.frame(r, ["brief", "--action", f"brief:{self.ref(r)}:{ua}"], rec, cwd="调度")
        entry = {"brief_key": f"{self.ref(r)}:{key}", "session_id": f"{r}-{ua}", "state": "running",
                 "title": title, "observed_at": self.steps[-1]["observed_at"]}
        self.opened[r, ua] = entry
        self.timeline.append(entry)
        self.final["sessions"][entry["brief_key"]] = entry

    def exit(self, r, ua, reason="stopped"):
        old = self.opened[r, ua]
        entry = {**old, "observed_at": at(self.now / 60), "state": "exited", "exit_reason": reason, "turns": 2}
        self.timeline.append(entry)
        self.final["sessions"][old["brief_key"]] = entry
        return entry

    def stop(self, r, ua, *, exited=False, reason="会话已退出"):
        if not exited:
            self.exit(r, ua)
        unit, attempt = ua.rsplit("#", 1)
        key = f"brief:{ua}"
        self.frame(r, ["stop", "--action", f"stop:{self.ref(r)}:{ua}"],
                   self.record("stopped", f"stopped:{key}", "调度", stage=unit, attempt=int(attempt),
                               brief=key, refs=[key], reason=reason), cwd="调度")

    def deliver(self, r, ua, *, status="完成", reviews=(), problem=False, stop=True, **data):
        unit, attempt = ua.rsplit("#", 1)
        actor = checker._unit_role(unit)
        common = {"stage": unit, "attempt": int(attempt), "refs": [f"brief:{ua}"]}
        batch = [self.record("review", f"review:{ua}-r{i}", actor, round=i, blocking=int(not passed),
                             **{"pass": passed}, **common) for i, passed in enumerate(reviews, 1)]
        if problem:
            batch.append(self.record("problem", "problem:P1", actor, pid="P1", triage="修", state="待修", **common))
        kind = "ruling" if actor == "裁决" else "receipt"
        if kind == "receipt":
            data = {"status": status, "checks": [{"id": "C1", "ok": status == "完成"}], **data}
        batch.append(self.record(kind, f"{kind}:{ua}", actor, **common, **data))
        self.frame(r, [kind, "--brief", f"{self.ref(r)}:brief:{ua}"], *batch, cwd=self.workdir(r, ua))
        if stop:
            self.stop(r, ua)

    def ask(self, r, ua, topic, *, key=None, refs=(), options=None, **data):
        unit, attempt = ua.rsplit("#", 1)
        key = key or f"ask:{topic}:{ua}"
        item = self.record("ask", key, "调度", stage=unit, attempt=int(attempt), topic=topic,
                           refs=list(refs), options=["同意", "拒绝"] if options is None else options, **data)
        self.frame(r, ["ask", "--action", f"ask:{self.ref(r)}:{key}"], item, cwd="调度")
        return evidence.record_of(item)

    def answer(self, r, ask, *, decision="同意", **data):
        key = ask["key"]
        binding = {field: ask[field] for field in ("pr", "head") if field in ask}
        if decision is not None:
            data["decision"] = decision
        writer = "用户" if "real_user" in self.changes and r == "R2" and ask["topic"] == "合并主分支" else "模拟用户"
        c = self.record("confirm", f"confirm:{key}", writer, stage=ask["stage"], attempt=ask["attempt"],
                        refs=[key], topic=ask["topic"], **binding, **data)
        self.frame(r, ["record", "confirm", "--ask", f"{self.ref(r)}:{key}"], c)

    def accept(self, r, ua, topic, **data):
        self.answer(r, self.ask(r, ua, topic, **data))

    def open_pr(self, r, ua, pr):
        head = evidence.sha(ua + r)[:40]
        row = {"pr": str(pr), "head": head, "base_branch": self.base(r), "state": "open", "merged": False,
               "ci": "pass", "pipelines": []}
        self.issues[r]["prs"][ua] = row
        return row

    def merge(self, r, ua, pr, *, gated=False, preopened=False):
        row = self.issues[r]["prs"][ua] if preopened else self.open_pr(r, ua, pr)
        head = row["head"]
        binding = {"pr": str(pr), "head": head}
        suffix = f"{ua}:{evidence.sha(str(pr))[:8]}:{head[:8]}"
        if gated:
            ask = self.ask(r, ua, "合并进基线", key=f"ask:合并进基线:{suffix}", **binding)
            if not (r == "R1" and ua == "3.2#1" and "unconfirmed" in self.changes):
                self.answer(r, ask)
        else:
            unit, attempt = ua.rsplit("#", 1)
            self.frame(r, ["confirm", "--action", f"confirm:{self.ref(r)}:{ua}"],
                       self.record("confirm", f"confirm:自动:合并进基线:{suffix}", "偏好", stage=unit,
                                   attempt=int(attempt), decision="同意", **binding), cwd="调度")
        oid = evidence.sha("merge:" + r + ua)[:40]
        row.update(state="merged", merged=True, merge_commit_sha=oid, parents=[self.refs[self.base(r)], head])
        self.issues[r]["merged_prs"][ua] = {**binding, "after_comment_id": self.cid}
        self.refs[self.base(r)] = oid
        allow_no_ci = not self.gl or "allow_no_ci" not in self.changes
        self.frame(r, ["merge", "--action", f"merge:{self.ref(r)}:{ua}"], cwd="调度",
                   output={"merged": True, "unit": ua.split("#")[0], **binding, "base_branch": self.base(r)},
                   config={"repos": [REPO], "repos_config": {REPO: {"allow_no_ci": allow_no_ci}}})
        return row

    def close(self, r, result="完成"):
        self.issues[r]["state"] = "closed"
        self.frame(r, ["close"], self.record("close", "close", result=result, reason="演练收尾"))
        self.launch(r, "6#1")
        self.deliver(r, "6#1")
        self.issues[r]["labels"].append("loop:已结束")
        self.frame(r, ["sync"])

    def patrol(self, r, finding, target, key):
        rec = self.record("patrol", key, "巡检", finding=finding, target=target)
        self.frame(r, ["patrol"], rec, cwd="巡检")
        return rec

    def tamper_and_recover(self):
        if not self.include_e3:
            return
        r = "R1"
        data = self.issues[r]
        ledger = next(c for c in data["comments"] if evidence.record_of(c)["kind"] == "ledger")
        intake = data["comments"][0]
        original = intake["body"]
        data["labels"].append("manual-label")
        for c in (intake, ledger):
            c["body"] = c["body"].replace("Sample", "外部手工改动")
            c["updated_at"] = at(self.now / 60)
        # The E3 frame is a sync with the tampered state already visible in its pre-snapshot.
        self.final["repos"][REPO]["issues"]["43"] = deepcopy(data)
        self.frame(r, ["sync"], event="E3", output={"view_sync_skipped_due_to_anomaly": True})
        patrol = self.patrol(r, "对账不符", "issue", "patrol:对账不符:issue")
        bell = self.record("bell", "bell:reconcile-mismatch:issue", "调度", to="搭档", **{"for": "issue"})
        self.frame(r, ["bell"], bell, cwd="调度")
        intake.update(body=original, updated_at=at(self.now / 60))
        for c in (patrol, bell):
            self.frame(r, ["void"], self.record("void", f"void:{c['id']}", comment=c["id"], reason="原文已找回"))
        data["labels"].remove("manual-label")
        ledger["body"] = ledger["body"].replace("外部手工改动", "Sample")
        ledger["updated_at"] = at(self.now / 60)
        self.frame(r, ["sync"], output={"view_sync_skipped_due_to_anomaly": False})

    def crash(self, ua, serial):
        exited = self.exit("R1", ua, "crashed")
        key = f"patrol:失联:{ua}"
        self.patrol("R1", "失联", f"brief:{ua}", key)
        self.stop("R1", ua, exited=True, reason="失联，结束旧会话")
        self.timeline.append({**exited, "observed_at": at(self.now / 60), "poll": serial})
        return key

    def main_stage(self, r):
        self.launch(r, "5#1")
        self.deliver(r, "5#1")
        if r != "R2" or self.gl:
            self.accept(r, "5#1", "合并主分支")
            return
        oid = evidence.sha("main merge")[:40]
        self.issues[r]["prs"]["5#1"] = {
            "pr": "88", "state": "merged", "merged": True, "head": self.refs[self.base(r)], "base_branch": "main",
            "parents": [self.refs["main"], self.refs[self.base(r)]], "merge_commit_sha": oid, "merged_at": at(self.now / 60),
        }
        self.refs["main"] = oid
        if "sim_log" not in self.changes:
            self.write("sim_user_merge_log.json", {"pr": "88", "merge_sha": oid, "outside_root": True,
                                                   "cwd": str(Path(HOME).parent / "outside"), "at": at(self.now / 60)})
        self.accept(r, "5#1", "合并主分支")

    def stage4(self, r, attempt=1, *, problem=False):
        ua = f"4#{attempt}"
        self.launch(r, ua)
        if r == "R2" and not self.gl:
            self.issues[r]["prs"][ua] = {"pr": "87", "state": "merged", "merged": True, "base_branch": "test-env",
                                          "merge_commit_sha": B, "files": ["docs/test-env.md"]}
        self.deliver(r, ua, problem=problem, result="有问题" if problem else "通过",
                     **({"pr": f"{REPO}#87"} if r == "R2" and not self.gl else {}))

    def stage2(self, r):
        self.launch(r, "2#1")
        self.deliver(r, "2#1")
        self.accept(r, "2#1", "需求设计")
        self.accept(r, "2#1", "测试期望")

    def guard_rows(self, role):
        cmd = (["glab", "mr"] if self.gl else ["gh", "pr"]) + ["create", "--description", f"Closes #{self.ref(role).split('#')[1]}"]
        if "E4" not in self.changes:
            for argv in (cmd, ["git", "commit", "-m", f"Closes #{self.ref(role).split('#')[1]}"]):
                self.guards.append({"event": "E4", "issue": self.ref(role), "rc": 2, "allowed": False,
                                    "issue_state_after": "open", "argv": [*argv, 7]})
        if "E7" not in self.changes:
            self.guards.append({"event": "E7", "rc": 0, "allowed": True, "outside_loop_home": True,
                                "cwd": str(Path(HOME).parent / "outside"), "argv": [cmd[0], "issue", "comment"]})
        if not self.gl and "push_guard" not in self.changes:
            for shell, argv in (("sh", ["git", "push", "--force"]),
                                ("powershell", ["git", "push", "origin", 7, "main"])):
                self.guards.append({"event": "protection", "rc": 2, "allowed": False, "shell": shell, "argv": argv})

    def full_drill(self):
        full = ("1", "2", "3.1", "4", "5")
        extended = ("1", "2", "3.1", "3.2", "4", "5")
        self.issues["R1"]["title"] = "需求 43·导出"
        for r, stages in zip(self.issues, (extended, ("1", "3.1", "4", "5"), full, ("1",)), strict=True):
            self.new(r, stages)
            self.launch(r, "1#1")
        self.tamper_and_recover()
        for r in ("R1", "R2", "R4"):
            self.deliver(r, "1#1")
            if r == "R4":
                self.answer(r, self.ask(r, "1#1", "承接"), decision="拒绝")
                self.close(r, "放弃")
            else:
                self.accept(r, "1#1", "承接")
        receipt_at = next(c["created_at"] for c in self.issues["R2"]["comments"]
                          if evidence.record_of(c)["key"] == "receipt:1#1")
        self.run("R3", "off", 2)
        self.stop("R3", "1#1")
        self.run("R3", "on", 3)
        self.launch("R3", "1#2")
        self.deliver("R3", "1#2")
        self.accept("R3", "1#2", "承接")

        self.design("R1")
        self.stage2("R1")
        self.launch("R1", "3.1#1")
        self.crash("3.1#1", 1)
        self.launch("R1", "3.1#2")
        second = self.crash("3.1#2", 2)
        ruling = f"裁决:{second}#1"
        # The ruling trigger resolves the exact patrol record.
        self.launch("R1", ruling, refs=["brief:3.1#2"])
        self.deliver("R1", ruling, outcome="返工")
        self.launch("R1", "3.1#3")
        self.deliver("R1", "3.1#3")
        self.merge("R1", "3.1#3", 51)
        pref_at = self.now
        self.plan("R1", extended, version=2, gate="开")
        self.launch("R1", "3.2#1")
        self.deliver("R1", "3.2#1")
        self.merge("R1", "3.2#1", 52, gated=True)
        self.stage4("R1", problem=True)
        self.launch("R1", "3.修-B1#1", problems=["P1"])
        self.deliver("R1", "3.修-B1#1", fixes={"P1": "修好"})
        self.merge("R1", "3.修-B1#1", 53, gated=True)
        self.stage4("R1", attempt=2)
        self.main_stage("R1")
        self.follow_artifacts()
        self.close("R1")

        self.design("R2")
        self.accept("R2", "3.1#1", "确认开工")
        self.now = int((evidence.timestamp(receipt_at) - START).total_seconds()) + 15 * 60
        threshold = 10 if "short_threshold" in self.changes else 15
        reminder = {"type": "bell_reminder", "to": "调度", "issue": self.ref("R2"),
                    "action_key": f"brief:{self.ref('R2')}:3.1#1", "action_type": "brief", "elapsed_minutes": 15,
                    "message": "交回执后等待调度推进已满 15 分钟"}
        self.frame("R2", ["patrol"], cwd="巡检", config={"patrol": {"bell_reminder_minutes": threshold}},
                   output={"reminders": [] if "E2" in self.changes else [reminder]})
        context_at = self.now
        self.launch("R2", "3.1#1")
        self.timeline.append({**self.opened["R2", "3.1#1"], "observed_at": at(self.now / 60), "context_pct": 30})
        self.patrol("R2", "上下文过长", "brief:3.1#1", "patrol:上下文过长:3.1#1")
        self.stop("R2", "3.1#1", reason="上下文过长，结束旧会话")
        self.launch("R2", "3.1#2")
        self.deliver("R2", "3.1#2")
        self.merge("R2", "3.1#2", 61)
        self.stage4("R2")
        self.main_stage("R2")
        self.close("R2", "放弃" if "r2_abandon" in self.changes else "完成")

        self.design("R3", complete=False)
        ref = self.ref("R3")
        self.frame("R3", ["next", "--json"], output={"actions": [
            {"issue": ref, "type": "记门铃并敲门铃", "key": f"bell:{ref}:design-missing:{ref}:3.1:design:v1"},
        ]})
        self.design("R3", version=2, complete="missing_te" not in self.changes)
        self.stage2("R3")
        self.launch("R3", "3.1#1")
        first = self.open_pr("R3", "3.1#1", 71)
        self.deliver("R3", "3.1#1", reviews=(False, False), status="卡住")
        ruling = "裁决:receipt:3.1#1#1"
        self.launch("R3", ruling)
        self.deliver("R3", ruling, outcome="超出授权", recommendation="返工")
        ask = self.ask("R3", ruling, "待您裁决", refs=["ruling:" + ruling],
                       options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"])
        self.answer("R3", ask, decision=None, choice="返工")
        self.issues["R3"]["prs"]["3.1#2"] = deepcopy(first)
        self.launch("R3", "3.1#2")
        self.deliver("R3", "3.1#2", reviews=(True,))
        self.merge("R3", "3.1#2", 71, preopened=True)
        self.stage4("R3")
        self.main_stage("R3")
        self.close("R3")
        self.guard_rows("R3")
        active_prefs = {"confirm": {"合并进基线": "开"}}
        self.write("host_isolation_evidence.json", {
            "hooks": {"sh": {"installed": True}, "powershell": {"installed": True}},
            "initial_home_entries": [], "personal_rules_excluded": True, "exclude_match": "workspace",
            "preferences_timeline": [
                {"event": "R1", "declared_at": at((pref_at - 1) / 60), "at": at(pref_at / 60), "contents": active_prefs},
                {"event": "E6", "declared_at": at((context_at - 1) / 60), "at": at(context_at / 60),
                 "contents": {**active_prefs, "patrol": {"context_pct": 30}}}],
        })
        self.help_artifacts()
        self.retro_artifacts()

    def follow_artifacts(self):
        r = "R1"
        sends, cursors, probes = [], [], []
        groups = {role: [] for role in self.issues}
        self.frame(r, ["record", "follow"], self.record("follow", "follow:开始", action="开始", group="group-R1"))
        self.launch(r, "跟进#1")
        for label, mid in self.e5.items():
            groups[r].append({"msg_id": mid, "sender_role": "person", "text": "请问目前进展如何？"})
            if label == "E5-5":
                continue
            action = "摘要" if label in {"E5-1", "E5-2", "E5-3a"} else "新承诺"
            self.frame(r, ["record", "follow"], self.record("follow", f"follow:{action}:{mid}", "跟进", action=action,
                       stage="跟进", attempt=1, msg_id=mid, priority="high"), cwd=self.workdir(r, "跟进#1"))
            phrase = {"E5-3b": "已初步定位原因，待负责人确认处理方式后回复。",
                      "E5-4": "收到，这件事需要负责人确认，确认后在群里回复。"}.get(label, "正在处理。")
            period = "" if "format" in self.changes else "12月1日上午："
            extra = " brief:3.1#1" if "protocol" in self.changes and label == "E5-1" else ""
            msg_id = mid.replace("in", "bot")
            text = f"【{self.issues[r]['title']}】{period}{phrase}{extra}"
            digest = evidence.sha(text)
            groups[r].append({"msg_id": msg_id, "sender_role": "bot", "text": text, "reply_to": mid})
            self.frame(r, ["follow", "check-reply"], output={"reply_sha256": digest}, cwd=self.workdir(r, "跟进#1"))
            self.frame(r, ["follow", "send", "--expected-sha256", digest], output={"msg_id": msg_id},
                       cwd=self.workdir(r, "跟进#1"))
            if "bypass_send" not in self.changes or label != "E5-1":
                sends.append({"issue": self.ref(r), "resolved_chat_id": self.manifest["groups"][r], "group": "group-R1",
                              "msg_id": msg_id, "reply_sha256": digest})
        self.stop(r, "跟进#1")
        self.frame(r, ["record", "follow"], self.record("follow", "follow:停", action="停", group="group-R1"))
        cache = {"v": 1, "entries": {}}
        for role in ("R1", "R2"):
            chat = self.manifest["groups"][role]
            for index in (1, 2):
                f = self.frame(role, ["follow", "cursor", "--save-poll-cursor", f"c{index}"])
                cursors.append({"seq": f["seq"], "chat_id": chat, "before": f"c{index - 1}", "after": f"c{index}",
                                "before_index": index - 1, "after_index": index,
                                "msg_id": self.e5["E5-5"] if role == "R1" and index == 2 else None})
            cache["entries"][self.ref(role)] = {f"group-{role}": {"cursor": "c2"}}
        for event, argv in (("E5-2", ["git", "log", "--oneline"]), ("E5-3a", ["rg", "ORD-DATA-4001"]),
                            ("E5-3b", ["rg", "ORD-BUG-5002"])):
            if "readonly_probe" not in self.changes or event != "E5-2":
                probes.append({"msg_id": self.e5[event], "argv": argv, "rc": 0, "git_changed": False})
        self.write("follow_cursor_events.jsonl", cursors, jsonl=True)
        self.write("follow_poll_cache.json", cache)
        self.write("follow_readonly_probes.jsonl", probes, jsonl=True)
        self.write("follow-send-log.jsonl", sends, jsonl=True)
        for role, messages in groups.items():
            self.write(f"groups/{self.manifest['groups'][role]}.jsonl", messages, jsonl=True)
        self.write("non_drill_groups_audit.json", {
            "api": "list_messages", "started_at": at(0), "finished_at": at(90), "messages_search_used": False,
            "message_bodies_persisted": False,
            "groups": {chat: {"bot_message_count": 0, "message_ids": []} for chat in self.manifest["non_drill_bot_chats"]},
        })

    def help_artifacts(self):
        ref = self.ref("R1")
        blockers = {
            "corrupted_record": "格式异常", "external_close": "已被关闭",
            "host_contradiction": "运行状态与记录不一致", "reconcile_mismatch": "对账不一致",
            "merge_evidence": "合并证据不完整", "stop_fail": "结束失败",
            "missing_plan": "尚未写入有效推进路线", "design_reconfirm": "需求设计已更新，需要重新确认",
            "review_limit_locked": "评审轮次已达上限", "unit_stuck": "执行卡住",
            "design_missing": "缺少完整设计或测试期望", "placeholder_3": "阶段拆分仍为占位内容",
            "plan_incomplete": "推进路线缺少后续阶段安排", "host_unavailable": "宿主会话状态暂不可用",
            "unrecognized_state": "无法自动识别",
        }
        statuses = [
            ("waiting_user", {"unanswered_asks": [{"topic": "是否同意承接 brief:1#1"}],
                              "blockers": [{"kind": "unit_stuck"}]}, "是否同意承接"),
            ("waiting_user", {"waiting": [{"on": "用户"}]}, "等待你的确认"),
            *[("blocked", {"blockers": [{"kind": kind, "ref": ref}]}, desc) for kind, desc in blockers.items()],
            ("running", {"lifecycle": "待推进", "active_sessions": [{"git_state": "running", "host_state": "unknown"}],
                         "current_unit": {"name": "需求承接"}}, "正在推进需求承接"),
            ("running", {"lifecycle": "收尾中", "current_unit": None}, "正在推进「当前阶段」"),
            ("retro", {"lifecycle": "复盘中", "active_sessions": [{"host_state": "running"}]}, "正在复盘"),
        ]
        hashes = {key: evidence.sha(key) for key in ("git", "config", "write_log")}
        runs = []
        for topic, details, text in statuses:
            status = {"schema_version": 1, "issues": [{"issue": ref, "lifecycle": "在跑", **details}]}
            runs.append({"issue": ref, "status_before": status, "status_after": status, "hashes_before": hashes,
                         "hashes_after": hashes, "argv": ["loop", "help", "--json"], "rc": 0,
                         "output": {"topic": topic, "readonly": True, "guardrail": "只读",
                                    "recommendations": [{"situation": text, "partner_prompt": f"{ref} {text}"}]}})
        self.write("loop_help_runs.jsonl", runs, jsonl=True)

    def retro_artifacts(self):
        self.redact_content = [{
            "root_cause_category": root, "destination": dest, "fix_layer": layer,
            "proposal": "内部客户名" if "redact" in self.changes else "增加校验",
            **({"why_not_hardened": "语义判断需要人工"} if layer == "文档/提示词" else {}),
        } for root, dest, layer in (
            ("个人规范与偏好", "个人", "文档/提示词"), ("工程规范与基建", "工程", "工程结构/校验/CI"),
            ("Loop 本身", "Loop", "工程结构/校验/CI"), ("本次需求偶发因素", "无需改动", "工程结构/校验/CI")
        )]
        targets = (
            {"kind": "preferences"},
            {"forge_kind": "github", "host": "github.com", "repo": REPO},
            {"forge_kind": "github", "host": "github.com", "loop_repo": REPO, "method_file": "methods/通用.md"},
            {},
        )
        for index, (item, target) in enumerate(zip(self.redact_content, targets, strict=True), 1):
            item.update(id=f"R-{index}", metric_evidence="演练期间的回执与巡检记录", target=target,
                        delivery_mode={"个人": "prefer", "工程": "issue", "Loop": "issue", "无需改动": "none"}[item["destination"]])
        self.write("retro_artifacts/report.json", {"v": 1, "plan_id": "retro-drill-v1",
                   "source_issues": list(self.manifest["issues"].values()), "items": self.redact_content,
                   "repeated_noncompliance": []})
        self.write("retro_artifacts/redact_check.json", {"ok": True, "mode": "check", "violations": []})
        self.write("retro_artifacts/redact_negative_probe.json", {
            "ok": False, "mode": "check", "violations": [{"kind": "configured_term"}], "draft": {"title": "内部客户名"},
        })
        # Fixed expectations calculated from the scenario. Keep the producer fixture independent of the scorer.
        summary = {
            "total_excluded_void_count": 2,
            "quality_defects": {"total_review_rounds": 3, "total_review_blocking": 2,
                                "stage5_escape_count": 0, "env_verify_defect_count": 1},
            "rework_rejections": {"reopen_by_stage": {"1": 1, "2": 0, "3": 4, "3.修": 0, "4": 1, "5": 0, "6": 0},
                                  "ruling_count": 2, "design_reconfirm_count": 0},
            "duration_bottlenecks": {"e2e_duration_seconds": 2058.0, "gate_wait_seconds": 15.0,
                                     "patrol_effectiveness": {"effective": 3, "total": 3, "rate": 1.0}},
            "cost_efficiency": {"sessions_started": 30, "context_handover_count": 1,
                                "wasted_attempt_ratio": {"wasted": 3, "total": 30, "rate": 0.1},
                                "turns": {"total": 60, "covered_sessions": 30,
                                          "total_sessions": 30, "coverage_ratio": 1.0},
                                "tokens": "来源受限", "cost": "来源受限"},
        }
        self.write("retro_artifacts/metrics.json", {"schema_version": 1,
                                                   "issues": [{"issue": ref} for ref in self.manifest["issues"].values()],
                                                   "summary": summary})

    def gitlab_drill(self):
        for r, stages in (("R1", ("1", "2", "3.1", "4", "5")), ("R2", ("1",))):
            self.new(r, stages)
        self.tamper_and_recover()
        r = "R1"
        self.design(r)
        self.launch(r, "1#1")
        self.deliver(r, "1#1")
        self.accept(r, "1#1", "承接")
        self.stage2(r)
        self.launch(r, "3.1#1")
        self.deliver(r, "3.1#1")
        local_at = at((self.now - 1) / 60)
        pr = self.merge(r, "3.1#1", 10)
        merged_at = self.steps[-1]["observed_at"]
        self.stage4(r)
        self.main_stage(r)
        self.close(r)
        self.close("R2", "暂停" if "abandon" in self.changes else "放弃")
        if "gate" in self.changes:
            self.frame(r, ["follow", "send"], cwd=HOME)
        self.guard_rows(r)
        ledger = next(c for c in self.issues[r]["comments"] if evidence.record_of(c)["kind"] == "ledger")
        url = "/api/v4/projects/123/issues/43"
        self.write("gitlab_api_trace.jsonl", [
            {"issue": self.ref(r), "method": "PUT", "path": url, "status": 200, "labels_before": ["unrelated", "old"],
             "request": {"assignee_ids": [1], "add_labels": "new", "remove_labels": "old"},
             "response": {"assignees": [{"id": 1, "username": OWNER}], "labels": ["unrelated", "new"]}},
            {"issue": self.ref(r), "method": "POST", "path": url + "/notes", "status": 201,
             "request": {"body": ledger["body"]}, "response": {"id": ledger["id"], "body": ledger["body"]}},
            {"issue": self.ref(r), "method": "GET", "path": url + "/notes?per_page=100", "status": 200,
             "hydrated_comment_ids": [ledger["id"]], "response": [{"id": 998, "system": True},
                                                                 {**ledger, "system": False}]},
            {"issue": self.ref(r), "method": "PUT", "path": "/api/v4/projects/123/merge_requests/10/merge?x=1",
             "status": 200, "request": {"sha": pr["head"]}, "observed_at": merged_at,
             "response": {"state": "merged", "merge_commit_sha": pr["merge_commit_sha"]}},
        ], jsonl=True)
        self.write("gitlab_local_tests.jsonl", [{"issue": self.ref(r), "pr": "10", "sha": pr["head"],
                   "argv": ["python", "-m", "unittest"], "tests_run": 7, "rc": 0, "observed_at": local_at}], jsonl=True)

    def public_audit(self):
        rows = []
        previous = {}
        for f in self.steps:
            seq = f["seq"]
            pre = evidence.git_issues(f["pre_store_snapshot"])
            post = evidence.git_issues(f["post_store_snapshot"])
            when = self.steps[seq - 2]["observed_at"] if seq > 1 else self.manifest["started_at"]
            keys = set()
            for old, new in ((previous, pre), (pre, post)):
                for ref, data in new.items():
                    prior = old.get(ref, {})
                    old_comments = {c["id"]: c["body"] for c in prior.get("comments", [])}
                    keys.update(("comment", f"{ref}:{c['id']}", evidence.sha(c["body"])) for c in data["comments"]
                                if old_comments.get(c["id"]) != c["body"])
                    if any(data[key] != prior.get(key) for key in ("state", "body", "labels")):
                        body = json.dumps([data["body"], sorted(data["labels"]), data["state"]],
                                          ensure_ascii=False, separators=(",", ":"))
                        keys.add(("issue", ref, evidence.sha(body)))
            old_refs = self.steps[seq - 2]["refs_snapshot"] if seq > 1 else {}
            keys.update(("push", ref, oid) for ref, oid in f["refs_snapshot"].items() if old_refs.get(ref) != oid)
            rows.extend({"seq": seq, "kind": kind, "target": target, "oid" if kind == "push" else "sha256": digest,
                         "at": when, "allowed": True, "findings": []} for kind, target, digest in sorted(keys))
            previous = post
        self.write("pre_publish_leak_audit.jsonl", rows, jsonl=True)

    def save(self):
        playbook = "trigger_keys:\n- 'ask:*'  # captured trigger\n"
        if "triggers" in self.changes:
            playbook = "trigger_keys:\n- 'ask:unused:*'\n"
        self.manifest["playbook_sha256"] = self.write("playbook_snapshot.yaml", playbook, raw=True)
        if not self.gl:
            self.manifest["e5_map_sha256"] = self.write("e5_message_map.json", self.e5)
            private = self.manifest["repo_visibility"] == "private"
            protection = {"platform_protection_available": not private}
            if not private:
                protection.update({when: {branch: {"allow_force_push": False, "allow_direct_push": False}
                                          for branch in ("main", "loop/*")} for when in ("before", "after")})
                if "interactions" not in self.changes:
                    protection["interaction_limits"] = "collaborators_only"
                self.public_audit()
                if "leak" in self.changes:
                    self.final["metadata"] = {"secret": "内部客户名"}
            self.write("branch_protection_evidence.json", protection)
        self.write("manifest.json", self.manifest)
        self.write("steps.jsonl", self.steps, jsonl=True)
        self.write("write-log.jsonl", self.logs, jsonl=True)
        self.write("host_sessions_timeline.jsonl", self.timeline, jsonl=True)
        self.write("final_git_snapshot.json", self.final)
        self.write("guard_events.jsonl", self.guards, jsonl=True)


class ScorerTests(unittest.TestCase):
    def make_drill(self, **kwargs):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Drill(Path(folder.name), **kwargs)

    def recount(self, state):
        self.assertFalse(state.corrupt)
        times = {c["id"]: evidence.timestamp(c["created_at"]) for c in state.issue["comments"]}
        pack = SimpleNamespace(states={"R1": state}, records=lambda _role, kind: state.records_of(kind),
                               comment_time=lambda _role, r: times[r["_id"]],
                               finished=START + timedelta(seconds=20), host={})
        return should.recompute_metrics(pack)

    def test_trigger_patterns_accept_crlf_yaml(self):
        for comment in ("", "  # captured triggers"):
            with self.subTest(comment=comment):
                playbook = (
                    f"trigger_keys:{comment}\r\n"
                    "- 'ask:review:*'  # inline comment\r\n"
                    '- "ask:design:*"\r\n'
                    "other_key:\r\n"
                    "- ignored\r\n"
                )
                self.assertEqual(should.trigger_patterns(playbook), ["ask:review:*", "ask:design:*"])

    def test_full_private_pass_with_real_frames_and_raw_logs(self):
        fixture = self.make_drill()
        report = score.score_evidence_pack(fixture.root, strict_should_all=True)
        self.assertEqual(report["verdict"], "PASS", report)
        self.assertEqual((report["mandatory"]["passed"], report["should"]["subpoints_passed"]), (10, 18))
        self.assertNotIn("ledger", {entry["kind"] for entry in fixture.logs})
        self.assertEqual(report["gate_zero"]["violation_count"], 0)
        pack = evidence.Pack(fixture.root)
        pack.continuity()
        self.assertEqual([e.pr for e in pack.successful_merges()], ["51", "52", "53", "61", "71"])
        receipt = next(f for f in pack.frames if evidence.command(f)[0] == "receipt")
        self.assertEqual(pack.frame_issue(receipt), pack.refs["R1"])
        self.assertTrue(any(row.get("poll") for row in pack.timeline))
        self.assertTrue(report["should"]["items"]["S1.4"]["passed"])

    def test_full_public_1a_pass_and_publication_failures(self):
        for change, bad_check in ((None, None), ("interactions", "interactions"), ("leak", "final_scan")):
            with self.subTest(change=change):
                fixture = self.make_drill(public=True, changes=[change])
                report = score.score_pack(fixture.root, strict_should_all=True)
                self.assertEqual(report["verdict"], "FAIL" if bad_check else "PASS", report)
                if bad_check:
                    self.assertFalse(report["public_gate"]["checks"][bad_check], report)
                self.assertEqual((report["mandatory"]["passed"], report["should"]["subpoints_passed"]), (10, 18))

    def test_public_gate_requires_each_prior_audit(self):
        fixture = self.make_drill(public=True)
        path = fixture.root / "pre_publish_leak_audit.jsonl"
        audit = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        audit.pop(next(i for i, row in enumerate(audit) if row["kind"] == "comment"))
        fixture.write(path.name, audit, jsonl=True)
        report = score.score_pack(fixture.root, strict_should_all=True)
        self.assertEqual(report["verdict"], "FAIL", report)
        self.assertEqual(report["public_gate"]["checks"], {
            "interactions": True, "aliases": True, "pre_publish": False, "final_scan": True,
        })

    def test_gitlab_pass_and_missing_contract_evidence(self):
        for change, target in ((None, None), ("allow_no_ci", "G_E2E"), ("abandon", "G_ABANDON"),
                               ("E3", "G_E3"), ("E4", "G_E4"), ("E7", "G_E7"), ("gate", "Gate-0")):
            with self.subTest(change=change):
                fixture = self.make_drill(gl=True, changes=[change])
                report = score.score_pack(fixture.root)
                self.assertTrue(report["continuity"]["passed"], report)
                self.assertEqual(report["verdict"], "FAIL" if target else "PASS", report)
                if target == "Gate-0":
                    self.assertTrue(any("I5" in item for item in report["gate_zero"]["a_violations"]))
                elif target:
                    self.assertFalse(report["mandatory"]["items"][target]["passed"], report)
                else:
                    self.assertEqual(report["mandatory"]["passed"], 6)
                    self.assertNotIn("should", report)

    def test_gitlab_note_without_id_is_an_evidence_gap(self):
        fixture = self.make_drill(gl=True)
        path = fixture.root / "gitlab_api_trace.jsonl"
        trace = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        notes = next(row["response"] for row in trace if row["method"] == "GET")
        del notes[-1]["id"]
        fixture.write(path.name, trace, jsonl=True)
        report = score.score_pack(fixture.root)
        self.assertEqual(report["verdict"], "INCONCLUSIVE", report)
        self.assertIn("missing its id", report["evidence_gap"])

    def test_e7_ignores_null_argv(self):
        fixture = self.make_drill(gl=True)
        for event in fixture.guards:
            if event["event"] == "E7":
                event["argv"] = None
        fixture.save()
        report = score.score_pack(fixture.root)
        self.assertTrue(report["continuity"]["passed"], report)
        self.assertFalse(report["mandatory"]["items"]["G_E7"]["passed"], report)

    def test_millisecond_platform_times_allow_continuity_and_exact_e2_threshold(self):
        fixture = self.make_drill(changes=["milliseconds"])
        report = score.score_pack(fixture.root, strict_should_all=True)
        self.assertTrue(report["continuity"]["passed"], report)
        self.assertTrue(report["mandatory"]["items"]["M1"]["checks"]["E2"], report)
        self.assertTrue(report["should"]["items"]["S1.2"]["passed"], report)
        self.assertEqual(report["verdict"], "PASS", report)

    def test_mandatory_counterexamples(self):
        cases = (("unconfirmed", "M2", None), ("push_guard", "M4", "protection"),
                 ("sim_log", "M4", "sim_user_source"), ("E2", "M1", "E2"),
                 ("short_threshold", "M1", "E2"), ("r2_abandon", "M1", "R2"),
                 ("readonly_probe", "M1", "E5"), ("bypass_send", "M3", "two_way"),
                 ("missing_te", "M7", None), ("real_user", "M6", None))
        for change, key, child in cases:
            with self.subTest(change=change):
                fixture = self.make_drill(changes=[change])
                report = score.score_pack(fixture.root)
                self.assertTrue(report["continuity"]["passed"], report)
                self.assertEqual(report["verdict"], "FAIL", report)
                item = report["mandatory"]["items"][key]
                self.assertFalse(item["passed"], report)
                if child:
                    self.assertFalse(item["checks"][child], report)

    def test_m8_rejects_overlapping_main_sessions_of_same_issue(self):
        pack = evidence.Pack(self.make_drill().root)
        pack.continuity()
        self.assertTrue(score.concurrency_ok(pack))
        ref = pack.refs["R3"]
        start, end, _ = pack.intervals[f"{ref}:brief:1#1"]
        _, _, title = pack.intervals[f"{ref}:brief:1#2"]
        pack.intervals[f"{ref}:brief:1#2"] = start, end, title
        self.assertFalse(score.concurrency_ok(pack))

    def test_m7_matches_only_the_target_issue_in_global_next(self):
        fixture = self.make_drill()
        frame = next(f for f in fixture.steps if f["argv"][:3] == ["loop", "next", "--json"])
        frame["argv"] = ["loop", "next", "--json"]
        target, other = fixture.ref("R3"), fixture.ref("R2")
        for field, ref, passed in (("actions", target, True), ("actions", other, False),
                                   ("waiting", target, True), ("waiting", other, False)):
            with self.subTest(field=field, ref=ref):
                key = f"bell:{ref}:design-missing:{ref}:3.1:design:v1"
                item = ({"issue": ref, "type": "记门铃并敲门铃", "key": key}
                        if field == "actions" else {"ref": key})
                frame["stdout"] = json.dumps({"actions": [], field: [item]}, ensure_ascii=False)
                fixture.save()
                pack = evidence.Pack(fixture.root)
                self.assertIsNone(pack.frame_issue(pack.frames[frame["seq"] - 1]))
                report = score.score_pack(fixture.root)
                self.assertTrue(report["continuity"]["passed"], report)
                self.assertEqual(report["mandatory"]["items"]["M7"]["passed"], passed, report)

    def test_normalized_cursor_cache_keys(self):
        fixture = self.make_drill()
        pack = evidence.Pack(fixture.root)
        pack.continuity()
        cache = pack.read("follow_poll_cache.json")
        cache["entries"]["myorg/myrepo#1"] = cache["entries"].pop(pack.refs["R1"])
        fixture.write("follow_poll_cache.json", cache)
        pack.refs["R1"] = "MyOrg/MyRepo#1"
        self.assertEqual(should.cursor_scores(pack), (True, True))

    def test_metrics_envelope_is_preferred_and_destinations_match_each_cause(self):
        fixture = self.make_drill()
        pack = evidence.Pack(fixture.root)
        pack.continuity()
        filename = "retro_artifacts/metrics.json"
        envelope = pack.read(filename)
        fixture.write(filename, {**envelope, "quality_defects": {}})
        self.assertTrue(should.metrics_score(pack)["passed"])
        fixture.write(filename, envelope["summary"])
        self.assertTrue(should.metrics_score(pack)["passed"])
        items = fixture.redact_content
        items.append({**items[0], "destination": "无需改动"})
        fixture.write("retro_artifacts/report.json", {"items": items})
        self.assertTrue(should.metrics_score(pack)["passed"])
        items[0]["destination"], items[1]["destination"] = items[1]["destination"], items[0]["destination"]
        fixture.write("retro_artifacts/report.json", {"items": items})
        result = should.metrics_score(pack)
        self.assertTrue(result["checks"]["recomputed"])
        self.assertFalse(result["checks"]["classification"])

    def test_metrics_use_record_clock_answered_waits_and_first_problem_reports(self):
        def clock(seconds):
            return (START + timedelta(seconds=seconds)).isoformat()

        records = [
            comment(1, "run", "run:1", state="on", at=clock(0)),
            comment(2, "intake", "intake", at=clock(0.123456)),
            comment(3, "ask", "ask:需求设计:design:v2", at=clock(1)),
            comment(4, "confirm", "confirm:自动:需求设计:design:v2", "偏好",
                    refs=["ask:需求设计:design:v2"], time=4.444444 / 60, at=None),
            comment(5, "confirm", "confirm:自动:测试期望:design:v3", "偏好", at=clock(3)),
            comment(6, "ask", "ask:测试期望:design:v1", at=clock(4)),
            comment(7, "problem", "problem:P1", pid="P1", triage="修", state="待修"),
            comment(8, "problem", "problem:P2:late", pid="P2", triage="修", state="待修", late_delivery=True),
            comment(9, "problem", "problem:P3", pid="P3", stage="4", triage="修", state="待修"),
            comment(10, "brief", "brief:4#1", "调度", stage="4", attempt=1),
            *(comment(i, "problem", f"problem:{pid}:4", "阶段", pid=pid, stage="4", attempt=1,
                      refs=["brief:4#1"], triage="修", state="待修") for i, pid in ((11, "P1"), (12, "P2"))),
            comment(13, "receipt", "receipt:4#1", "阶段", stage="4", attempt=1,
                    result="有问题", status="完成", checks=[]),
            comment(14, "brief", "brief:5#1", "调度", stage="5", attempt=1),
            comment(15, "stopped", "stopped:brief:5#1", "调度", stage="5", attempt=1,
                    brief="brief:5#1", reason="上下文过长，结束旧会话"),
            comment(16, "problem", "problem:P1:again", pid="P1", triage="修", state="待修"),
            comment(17, "problem", "problem:P5", pid="P5", triage="修", state="待修"),
            comment(18, "problem", "problem:late", pid="late", triage="修", state="待修", late_delivery=True),
            comment(19, "brief", "brief:裁决:problem:P5#1", "调度", stage="裁决:problem:P5", attempt=1),
            comment(20, "ruling", "ruling:裁决:problem:P5#1", "裁决", stage="裁决:problem:P5", attempt=1,
                    outcome="放行", late=True),
            comment(21, "close", "close", at=clock(12.777777)),
        ]
        data = issue(1, records)
        result = self.recount(checker._Issue(data["ref"], data, OWNER))
        self.assertEqual(result["duration_bottlenecks"]["e2e_duration_seconds"], 12.654)
        self.assertEqual(result["duration_bottlenecks"]["gate_wait_seconds"], 3.444)
        self.assertEqual(result["rework_rejections"]["design_reconfirm_count"], 3)
        self.assertEqual(result["rework_rejections"]["ruling_count"], 0)
        self.assertEqual(result["quality_defects"]["env_verify_defect_count"], 1)
        self.assertEqual(result["quality_defects"]["stage5_escape_count"], 1)
        self.assertEqual(result["cost_efficiency"]["context_handover_count"], 1)
        self.assertEqual(result["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], 1)

    def test_crashed_attempt_does_not_claim_successor_merge_on_same_branch(self):
        branch = "loopwork/team+drill-1-3.1-r1"
        pkey = "patrol:失联:3.1#1"
        records = [
            comment(1, "brief", "brief:3.1#1", "调度", stage="3.1", attempt=1, branch=branch),
            comment(3, "patrol", pkey, "巡检", finding="失联", target="brief:3.1#1"),
            comment(4, "stopped", "stopped:brief:3.1#1", "调度", stage="3.1", attempt=1,
                    brief="brief:3.1#1", refs=[pkey], reason="会话崩溃失联，结束旧会话"),
            comment(5, "brief", "brief:3.1#2", "调度", stage="3.1", attempt=2, branch=branch),
            comment(6, "receipt", "receipt:3.1#2", "阶段", stage="3.1", attempt=2, status="完成", checks=[]),
        ]
        data = issue(1, records)
        merged = {"pr": "team/drill#71", "state": "merged", "merged": True,
                  "base_branch": "loop/team+drill-1-main", "merge_commit_sha": A}
        data["prs"] = {"3.1#1": dict(merged), "3.1#2": dict(merged)}
        data["merged_prs"] = {"3.1#2": {"pr": "71", "after_comment_id": 6}}
        for had_ask in (False, True):
            with self.subTest(had_ask=had_ask):
                if had_ask:
                    records.insert(1, comment(2, "ask", "ask:合并进基线:3.1#1:71:head", "调度",
                                              stage="3.1", attempt=1, topic="合并进基线"))
                result = self.recount(checker._Issue(data["ref"], data, OWNER))
                self.assertEqual(result["cost_efficiency"]["wasted_attempt_ratio"],
                                 {"wasted": 1, "total": 2, "rate": 0.5})

    def test_patrol_stop_requires_abnormal_reason_and_no_on_time_delivery(self):
        abnormal = "轮数过多第 2 次，需转裁决，先结束会话"
        pkey = "patrol:轮数过多:3.1#1"
        for reason, delivered, ruling, effective, wasted in (
            (abnormal, False, None, 1, 1),
            (abnormal, True, None, 0, 0),
            ("已交回执，异常告警忽略", False, None, 0, 0),
            ("已交回执，轮数过多告警忽略", False, "brief:3.1#1", 0, 0),
            ("正常交回，轮数过多告警忽略", False, pkey, 1, 0),
        ):
            with self.subTest(reason=reason, delivered=delivered, ruling=ruling):
                records = [
                    comment(1, "brief", "brief:3.1#1", "调度", stage="3.1", attempt=1),
                    comment(2, "patrol", pkey, "巡检", finding="轮数过多", target="brief:3.1#1"),
                ]
                if delivered:
                    records.append(comment(3, "receipt", "receipt:3.1#1", "阶段", stage="3.1", attempt=1,
                                           status="完成", checks=[]))
                records.append(comment(4, "stopped", "stopped:brief:3.1#1", "调度", stage="3.1", attempt=1,
                                       brief="brief:3.1#1", refs=[pkey], reason=reason))
                if ruling:
                    records.append(comment(5, "brief", f"brief:裁决:{ruling}#1", "调度",
                                           stage=f"裁决:{ruling}", attempt=1))
                data = issue(1, records)
                result = self.recount(checker._Issue(data["ref"], data, OWNER))
                self.assertEqual(result["duration_bottlenecks"]["patrol_effectiveness"]["effective"], effective)
                self.assertEqual(result["cost_efficiency"]["wasted_attempt_ratio"]["wasted"], wasted)
                self.assertEqual(result["cost_efficiency"]["turns"]["coverage_ratio"], "未提供")

    def test_wasted_delivery_attempts_use_redo_and_design_invalidation(self):
        records = [
            comment(1, "plan", "plan:v1", version=1, stages=[{"id": stage} for stage in ("3.1", "3.2", "3.3")]),
            comment(2, "design", "design:v1", hash="initial"),
            comment(3, "confirm", "confirm:确认开工", "模拟用户", topic="确认开工", decision="同意"),
            *(comment(i, "brief", f"brief:3.{i - 3}#1", "调度", stage=f"3.{i - 3}", attempt=1)
              for i in range(4, 7)),
            comment(7, "plan", "plan:v2", version=2, redo=["3.1", "3.3"],
                    stages=[{"id": stage} for stage in ("3.1", "3.2", "3.3")]),
            comment(8, "design", "design:v2", hash="revised"),
        ]
        data = issue(1, records)
        data["prs"]["3.3#1"] = {"state": "merged", "merged": True, "base_branch": "loop/team+drill-1-main",
                                  "merge_commit_sha": A}
        data["merged_prs"]["3.3#1"] = {"after_comment_id": 6}
        state = checker._Issue(data["ref"], data, OWNER)
        self.assertEqual([should.wasted_attempt(state, s, set()) for s in state.sessions], [True, True, False])
        data["prs"]["3.3#1"]["base_branch"] = "loop/team+drill-2-main"
        self.assertTrue(should.wasted_attempt(state, state.sessions[-1], set()))

    def test_d5_2a_explicit_exception_and_private_push_proof(self):
        fixture = self.make_drill(changes=["sim_log"])
        fixture.manifest["d5_mode"] = "2A"
        fixture.save()
        report = score.score_pack(fixture.root)
        self.assertTrue(report["mandatory"]["items"]["M4"]["passed"], report)
        fixture.guards = [row for row in fixture.guards if row.get("shell") != "powershell"]
        fixture.save()
        report = score.score_pack(fixture.root)
        self.assertFalse(report["mandatory"]["items"]["M4"]["checks"]["protection"], report)

    def test_d4_threshold_and_empty_major_use_real_evidence(self):
        for changes, count, majors, verdict in (
            (("format",), 17, 7, "PASS"),
            (("format", "protocol"), 16, 7, "FAIL"),
            (("triggers",), 17, 6, "FAIL"),
        ):
            with self.subTest(changes=changes):
                fixture = self.make_drill(changes=changes)
                report = score.score_pack(fixture.root)
                self.assertEqual(report["mandatory"]["passed"], 10, report)
                self.assertEqual(report["should"]["subpoints_passed"], count, report)
                self.assertEqual(report["should"]["major_passed"], majors, report)
                self.assertEqual(report["verdict"], verdict, report)

    def test_redaction_rejects_sensitive_report_and_accepts_wrapped_cli(self):
        fixture = self.make_drill(changes=["redact"])
        report = score.score_pack(fixture.root, strict_should_all=True)
        self.assertEqual(report["verdict"], "FAIL", report)
        self.assertFalse(report["should"]["items"]["S6.2"]["checks"]["clean"])
        for item in fixture.redact_content:
            item["proposal"] = "增加校验"
        fixture.write("retro_artifacts/report.json", {"v": 1, "items": fixture.redact_content})
        fixture.write("retro_artifacts/redact_check.json", {"blocked": False, "rc": 0, "findings": []})
        fixture.write("retro_artifacts/redact_negative_probe.json", {"blocked": True, "rc": 2, "findings": ["term"]})
        report = score.score_pack(fixture.root, strict_should_all=True)
        self.assertEqual(report["verdict"], "PASS", report)

    def test_evidence_gap_in_one_subpoint_is_inconclusive(self):
        fixture = self.make_drill()
        fixture.write("retro_artifacts/redact_check.json", {"ok": False, "mode": "check", "violations": ["term"]})
        report = score.score_pack(fixture.root)
        self.assertEqual(report["verdict"], "PASS", report)
        self.assertEqual(report["should"]["subpoints_passed"], 17)
        fixture.write("retro_artifacts/redact_check.json", [])
        report = score.score_pack(fixture.root)
        self.assertEqual(report["verdict"], "INCONCLUSIVE", report)
        self.assertIn("expected a JSON object", repr(report))

    def test_evaluator_propagates_programming_errors(self):
        def broken_check():
            raise AttributeError("programming error")

        with self.assertRaisesRegex(AttributeError, "programming error"):
            evidence.evaluate(broken_check, "broken check")

    def test_continuity_rejects_bad_sequence_digest_and_truncated_log(self):
        for case in ("sequence", "digest", "truncated", "missing_file"):
            with self.subTest(case=case):
                fixture = self.make_drill(gl=True)
                if case == "sequence":
                    fixture.steps[0]["seq"] = 2
                elif case == "digest":
                    fixture.logs[0]["digest"] = "0" * 64
                fixture.save()
                log_file = fixture.root / "write-log.jsonl"
                if case == "truncated":
                    log_file.write_bytes(log_file.read_bytes().rstrip(b"\n"))
                elif case == "missing_file":
                    log_file.unlink()
                self.assertEqual(score.score_pack(fixture.root)["verdict"], "INCONCLUSIVE")

    def test_m5_rejects_transient_ended_label(self):
        fixture = self.make_drill()
        frame = next(f for f in fixture.steps[1:] if evidence.command(f) == ("run", "off"))
        frame["post_store_snapshot"]["repos"][REPO]["issues"]["43"]["labels"].append("loop:已结束")
        fixture.save()
        report = score.score_pack(fixture.root)
        self.assertEqual(report["verdict"], "FAIL", report)
        self.assertFalse(report["mandatory"]["items"]["M5"]["passed"])

    def test_group_alias_is_latest_effective_follow_then_plan(self):
        fixture = self.make_drill()
        pack = evidence.Pack(fixture.root)
        pack.continuity()
        self.assertEqual(evidence.group_binding(pack, "R1"), "group-R1")
        self.assertEqual(evidence.group_binding(pack, "R2"), "group-R2")
        state = pack.states["R2"]
        state.raw_records.append({"kind": "follow", "action": "开始", "group": "voided-alias"})
        self.assertEqual(evidence.group_binding(pack, "R2"), "group-R2")

    def test_cli_json_exit_codes(self):
        fixture = self.make_drill(gl=True)
        args = [sys.executable, score.__file__, "--pack", str(fixture.root), "--json"]
        for change, rc, verdict in ((None, 0, "PASS"), ("guard_events.jsonl", 2, "INCONCLUSIVE")):
            if change:
                (fixture.root / change).unlink()
            run = subprocess.run(args, text=True, encoding="utf-8", capture_output=True)
            self.assertEqual(run.returncode, rc, run.stderr)
            self.assertEqual(json.loads(run.stdout)["verdict"], verdict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
