"""Inject bad histories directly into a fake forge; never execute the engine.

Run: python3 checker/test_counterexamples.py
"""
import ast
import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
with mock.patch.object(sys, "path", [str(HERE), *sys.path]):
    import indep_checker as checker
    from indep_checker import CheckerViolation, _Issue, _problem_snapshot, check_after_next, check_after_write

REF = "o/repo#1"
OWNER = "owner"
DEFAULT_BY = {"intake":"搭档", "plan":"搭档", "run":"搭档", "brief":"调度", "receipt":"阶段",
              "review":"阶段", "problem":"阶段", "ruling":"裁决", "ask":"调度",
              "confirm":"用户", "patrol":"巡检", "bell":"调度", "stopped":"调度",
              "merge":"调度", "close":"搭档", "design":"搭档", "follow":"搭档", "void":"搭档"}
COUNTS = Counter()


class Fixture:
    def __init__(self, test, repo="o/repo", number=1, *, intake=True, auto_log=True, home=None, owner=OWNER):
        if home is None:
            tmp = tempfile.TemporaryDirectory(prefix="loop-checker-")
            test.addCleanup(tmp.cleanup)
            home = Path(tmp.name) / "home"
        self.home = home
        self.owner = owner
        self.auto_log = auto_log
        self.repo, self.number = repo, number
        self.ref = f"{repo}#{number}"
        self.issue = {"repo":repo, "number":number, "ref":self.ref, "assignee":owner,
                      "assignees":[owner], "labels":["loop"], "state":"open",
                      "comments":[], "prs":{}, "merged_prs":{}}
        self.data = {"repos":{repo:{"issues":{str(number):self.issue}}}}
        self.i = 0
        if intake:
            self.add("intake", "intake", owner=owner)

    def add(self, kind, key, stage="", attempt=0, by=None, refs=None, **fields):
        self.i += 1
        author=by or DEFAULT_BY[kind]
        if refs is None and kind in {"design","review","problem"} and author in {"阶段","修复"} and stage and attempt:
            refs=[f"brief:{stage}#{attempt}"]
        r={"v":1,"kind":kind,"key":key,"by":author,
           "stage":stage,"attempt":attempt,"refs":refs or [],"at":"2026-12-05T10:00:00Z"}
        r.update(fields)
        body = "<!-- loop:v1 " + json.dumps(r, ensure_ascii=False) + " -->"
        comment = {"id": self.i, "author": self.owner, "body": body}
        self.issue["comments"].append(comment)
        if self.auto_log and kind != "ledger":
            self.home.mkdir(parents=True, exist_ok=True)
            with (self.home / "write-log.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(self.log_entry(comment, r), ensure_ascii=False) + "\n")
        return r

    def log_entry(self, comment, record):
        return {
            "issue": self.ref, "comment_id": comment["id"],
            "kind": record["kind"], "key": record["key"], "at": record["at"],
            "digest": hashlib.sha256(comment["body"].encode("utf-8")).hexdigest(),
        }

    def remove_last_logged_record(self):
        self.issue["comments"].pop()
        log = self.home / "write-log.jsonl"
        lines = log.read_bytes().splitlines(keepends=True)
        log.write_bytes(b"".join(lines[:-1]))

    def plan(self, stages, n=1, confirm=None, redo=None, refs=None, limit=3):
        return self.add("plan",f"plan:v{n}",version=n,stages=[{"id":s,"name":s,"task":"t","done_when":["one"]} for s in stages],
                        confirm=confirm or {},redo=redo or [],review_limit=limit,refs=refs)

    def directory(self, unit=None, attempt=1, role=None):
        repo_dir = self.repo.replace("/", "+")
        encoded = unit.replace(":", "+") if unit is not None else None
        p = self.home / "roles" / role if role else self.home / "work" / f"{repo_dir}-{self.number}" / f"{encoded}#{attempt}" / repo_dir
        p.mkdir(parents=True,exist_ok=True)
        return p

    def brief(self, unit, attempt=1, role=None, done=None, problems=None):
        role=role or ("跟进" if unit=="跟进" else "复盘" if unit=="6" else "裁决" if unit.startswith("裁决:") else "修复" if unit.startswith("3.修-") else "阶段")
        fields={"session":role,"title":f"{unit} attempt {attempt}","workdir":str(self.directory(unit,attempt)),"done_when":done or ["one"]}
        if problems is not None: fields["problems"]=problems
        return self.add("brief",f"brief:{unit}#{attempt}",unit,attempt,**fields)

    def set_workdir(self, brief, workdir):
        brief["workdir"] = workdir
        for comment in self.issue["comments"]:
            data = json.loads(comment["body"].split("<!-- loop:v1 ", 1)[1].split(" -->", 1)[0])
            if data.get("key") == brief["key"]:
                comment["body"] = "<!-- loop:v1 " + json.dumps(brief,ensure_ascii=False) + " -->"
                return
        raise AssertionError("brief not found")

    def receipt(self, unit, attempt=1, *, stop=False, **kw):
        data={"status":"完成","checks":[{"id":"C1","ok":True,"evidence":"ok"}]}
        if checker._is_delivery_pr_unit(unit) and "delivery_pr" not in kw:
            data["delivery_pr"]={"pr":"PR 1","head":"sha1"}
        data.update(kw)
        by="修复" if unit.startswith("3.修-") else "复盘" if unit=="6" else "阶段"
        rec=self.add("receipt",f"receipt:{unit}#{attempt}",unit,attempt,by=by,refs=[f"brief:{unit}#{attempt}"],**data)
        if stop: self.stopped(unit,attempt)
        return rec

    def confirm(self, node, unit, attempt=1, by="用户", head=None):
        extra={"decision":"同意"}
        if head is not None: extra.update(pr="PR 1",head=head)
        suffix=f"{unit}#{attempt}"
        if node=="合并进基线" and head is not None:
            suffix+=f":{hashlib.sha256(b'PR 1').hexdigest()[:8]}:{head[:8]}"
        return self.add("confirm",f"confirm:自动:{node}:{suffix}" if by=="偏好" else f"confirm:{node}:{suffix}",unit,attempt,by=by,**extra)

    def patrol(self,unit,attempt=1,finding="上下文过长",n=1):
        return self.add("patrol",f"patrol:brief:{unit}#{attempt}:{finding}:{n}",unit,attempt,
                        target=f"brief:{unit}#{attempt}",finding=finding,evidence="e")

    def reconcile_patrol(self,n=1):
        return self.add("patrol",f"patrol:reconcile:{n}",finding="对账不符",target="issue")

    def reconcile_action(self,patrol_key):
        return self.action("","记门铃并敲门铃",{"key":f"reconcile-mismatch:{self.ref}:{patrol_key}"})

    def reconcile_bell(self,patrol_key):
        action=self.reconcile_action(patrol_key)
        return self.add("bell","bell:"+action["key"],to="搭档",**{"for":action["key"]})

    def bell(self,unit,attempt=1,to=None):
        key=f"stop:{self.ref}:{unit}#{attempt}:reason"
        return self.add("bell",f"bell:{key}",unit,attempt,refs=[f"brief:{unit}#{attempt}"],
                        to=to or f"{unit} attempt {attempt}",**{"for":key})

    def stopped(self,unit,attempt=1,**fields):
        brief=f"brief:{unit}#{attempt}"
        return self.add("stopped",f"stopped:{brief}",unit,attempt,refs=[brief],brief=brief,reason="已确认结束",**fields)

    def stop_fail(self,unit,attempt=1):
        key=f"stop-fail:{self.ref}:{unit}#{attempt}"
        return self.add("bell",f"bell:{key}",unit,attempt,refs=[f"brief:{unit}#{attempt}"],to="搭档",**{"for":key})

    def host(self,unit,attempt=1,state="running"):
        self.data.setdefault("sessions",{})[f"{self.ref}:brief:{unit}#{attempt}"]={"state":state,"stop_fail":False}

    def merged(self,unit,attempt=1,head="sha1",present=True):
        u=f"{unit}#{attempt}"
        self.issue["merged_prs"][u]={"pr":"PR 1","head":head,"after_comment_id":self.i}
        if present: self.issue["prs"][u]={"pr":"PR 1","state":"merged","merged":True,"head":head}

    def out(self,actions=None,waiting=None,idle=False,patrol=True):
        return {"actions":actions or [],"waiting":waiting or [],"idle":idle,"patrol_needed":patrol}

    def action(self,unit,typ="开会话",extra=None):
        a={"key":f"open:{self.ref}:{unit}#1","type":typ,"issue":self.ref,"unit":unit}
        if typ=="开会话":
            a["session"]=checker._unit_role(unit) if isinstance(unit,str) else None
            a["model"]=None
        if extra: a.update(extra)
        return a

    def stop_action(self,unit,attempt=1):
        key=f"stop:{self.ref}:{unit}#{attempt}"
        return {"key":key,"type":"结束会话","issue":self.ref,"unit":unit,"attempt":attempt,
                "brief_key":f"{self.ref}:brief:{unit}#{attempt}","record":f"loop stop --action {key}"}

    def wait(self,key="run:1",on="搭档",unit="1"):
        return {"issue":self.ref,"unit":unit,"on":on,"ref":f"{self.ref}:{key}"}

    def next(self,out,step="test",**kwargs):
        check_after_next(self.data,self.home,OWNER,self.ref,out,step,**kwargs)

    def write(self,rec,argv,cwd=None,extra=None):
        payload={"rc":0,"record":dict(rec,issue=self.ref)}
        if extra: payload.update(extra)
        check_after_write(self.data,self.home,OWNER,argv,cwd or self.directory(role="搭档"),payload,"test")


class Counterexamples(unittest.TestCase):
    CLI_PREFIX = [
        "loop", "--store", "merge", "--config=config.json", "--forge", "fake",
        "--host-sessions", "sessions.json", "--host-terminate-cmd", "host-stop",
    ]

    def fixture(self): return Fixture(self)
    def violation(self,code,func):
        with self.assertRaises(CheckerViolation) as caught: func()
        self.assertEqual(caught.exception.code,code,str(caught.exception))
        self.assertEqual(caught.exception.step,"test")
        COUNTS[(self._testMethodName.split("_")[1],code)] += 1
        return caught.exception

    @classmethod
    def tearDownClass(cls):
        print("\n反例断言分组：" + "，".join(f"{round_}/{code}={count}" for (round_,code),count in sorted(COUNTS.items())), flush=True)

    def test_scope_issue_without_intake(self):
        f = Fixture(self, intake=False)
        f.next(f.out(idle=True))
        plan = f.plan(["1"])
        for out in (f.out([f.action("1")]), f.out(waiting=[f.wait(plan["key"])])):
            error = self.violation("I1", lambda: f.next(out))
            self.assertIn("缺少有效 intake", error.detail)
        error = self.violation("I5", lambda: f.write(plan, ["loop", "record", "plan", "--issue", REF]))
        self.assertIn("缺少有效 intake", error.detail)
        send = ["loop", "follow", "send", "--issue", REF]
        error = self.violation("I5", lambda: check_after_write(
            f.data, f.home, OWNER, send, f.directory(role="搭档"), {"rc": 0}, "test",
        ))
        self.assertIn("缺少有效 intake", error.detail)
        intake = f.add("intake", "intake", owner=OWNER)
        cmd = ["loop", "record", "intake", "--issue", REF]
        error = self.violation("I5", lambda: f.write(intake, cmd, f.directory(role="调度")))
        self.assertIn("不能写 intake", error.detail)
        f.write(intake, cmd)
        f.add("void", "void:intake", comment=f.i)
        f.next(f.out(idle=True))

    def test_takeover_pending_overrides_broken_state_and_inflight(self):
        f = Fixture(self, auto_log=False)
        f.plan(["1"])
        f.brief("1")
        f.add("design", "design:v1", "1", 1, by="阶段")
        f.host("1")
        f.host("2")
        f.issue["state"] = "closed"
        f.issue["comments"].append({"id": f.i + 1, "author": OWNER, "body": "<!-- loop:v1 broken -->"})
        waiting = dict(f.wait("intake"), why="本机写入日志无该单记录（待接管）")
        entries = [{"issue": "o/repo#2"}]
        f.next(f.out(waiting=[waiting]), write_log_entries=entries)
        for action in (f.stop_action("1"), f.action("1")):
            error = self.violation("I4", lambda: f.next(f.out([action], [waiting]), write_log_entries=entries))
            self.assertIn("待接管", error.detail)
        error = self.violation("I1", lambda: f.next(f.out(waiting=[dict(waiting, why="等结果")]), write_log_entries=entries))
        self.assertIn("必须等待搭档接管", error.detail)
        error = self.violation("I8", lambda: f.next(
            f.out(waiting=[waiting]), write_log_entries=[{"issue": REF, "comment_id": 1, "digest": "tampered"}],
        ))
        self.assertIn("有多个主线会话", error.detail)

    def test_takeover_without_intake_or_log_file(self):
        f = Fixture(self, intake=False, auto_log=False)
        f.add("run", "run:1")
        wait = dict(f.wait("intake"), why="待接管")
        f.next(f.out(waiting=[wait]))
        self.violation("I1", lambda: f.next(f.out(idle=True)))
        f.home.mkdir()
        (f.home / "write-log.jsonl").touch()
        f.next(f.out(waiting=[wait]))

    def test_takeover_missing_log_with_or_without_home(self):
        for home_exists in (False, True):
            with self.subTest(home_exists=home_exists):
                f = Fixture(self, auto_log=False)
                if home_exists:
                    f.home.mkdir()
                self.assertEqual(f.home.exists(), home_exists)
                self.assertFalse((f.home / "write-log.jsonl").exists())
                wait = dict(f.wait("intake"), why="本机写入日志无该单记录（待接管）")
                f.next(f.out(waiting=[wait]))
                for action in (f.action("1"), f.stop_action("1")):
                    error = self.violation("I4", lambda: f.next(f.out([action], [wait])))
                    self.assertIn("待接管", error.detail)
                error = self.violation("I1", lambda: f.next(f.out(idle=True)))
                self.assertIn("必须等待搭档接管", error.detail)

                run = f.add("run", "run:1", state="on")
                argv = ["loop", "record", "run", "--issue", f.ref]
                cwd = f.home / "roles" / "搭档"
                result = {"rc": 0, "written_records": [dict(run, issue=f.ref, comment_id=f.i)]}
                for extra in ({}, {"log_delta": [self.takeover_log_entry(f)]}):
                    with self.subTest(result_fields=list(extra)):
                        error = self.violation("I5", lambda: check_after_write(
                            f.data, f.home, OWNER, argv, cwd, {**result, **extra}, "test",
                        ))
                        self.assertIn("待接管只允许搭档", error.detail)

    def test_takeover_precedes_lost_session_recovery(self):
        f = Fixture(self, auto_log=False)
        f.plan(["1"])
        f.brief("1")
        f.patrol("1", finding="失联")
        f.stopped("1")
        self.assertFalse((f.home / "write-log.jsonl").exists())
        wait = dict(f.wait("intake"), why="待接管")
        f.next(f.out(waiting=[wait]))
        action = f.action("1", extra={"key": f"open:{f.ref}:1#2", "attempt": 2})
        error = self.violation("I4", lambda: f.next(f.out([action], [wait])))
        self.assertIn("待接管", error.detail)

    def test_takeover_wait_rejected_for_logged_issue(self):
        f = self.fixture()
        f.plan(["1"])
        for on, ref in (("搭档", "intake"), ("搭档", "plan:v1"), ("用户", "intake")):
            with self.subTest(on=on, ref=ref):
                wait = dict(f.wait(ref, on=on), why="本机写入日志无该单记录（待接管）")
                error = self.violation("I1", lambda: f.next(f.out(waiting=[wait])))
                self.assertIn("待接管", error.detail)
        f.next(f.out(waiting=[dict(f.wait("intake"), why="需求未开工")]))

    def test_takeover_partial_and_void_only_logs(self):
        for void_only in (False, True):
            with self.subTest(void_only=void_only):
                f = Fixture(self, auto_log=False)
                run = f.add("run", "run:1")
                if void_only:
                    f.add("void", f"void:{f.i}", comment=f.i)
                    entry = dict(self.takeover_log_entry(f), takeover_void=True)
                else:
                    entry = f.log_entry(f.issue["comments"][-1], run)
                f.home.mkdir()
                (f.home / "write-log.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
                wait = dict(f.wait("intake"), why="待接管")
                if void_only:
                    f.next(f.out(waiting=[wait]))
                else:
                    self.violation("I1", lambda: f.next(f.out(waiting=[wait])))
                    f.next(f.out(waiting=[dict(wait, why="需求未开工")]))

    def test_takeover_unknown_home_and_unreadable_log(self):
        f = Fixture(self, auto_log=False)
        waiting = f.out(waiting=[dict(f.wait("intake"), why="需求未开工")])
        foreign_home = "/Users/demo/.xxn-loop" if os.name == "nt" else r"C:\Users\demo\.xxn-loop"
        for home in (foreign_home, "relative/home", None):
            with self.subTest(home=home):
                self.assertIsNone(checker._read_write_log(home))
                check_after_next(f.data, home, OWNER, f.ref, waiting, "test")

        log = f.home / "write-log.jsonl"
        log.mkdir(parents=True)
        error = self.violation("I5", lambda: f.next(waiting))
        self.assertIn("write-log.jsonl", error.detail)
        error = self.violation("I5", lambda: check_after_write(
            f.data, f.home, OWNER, ["loop", "record", "run", "--issue", f.ref],
            f.directory(role="搭档"), {"rc": 0}, "test",
        ))
        self.assertIn("write-log.jsonl", error.detail)

    def test_closed_issue_with_empty_log_requires_no_takeover(self):
        for intake in (False, True):
            with self.subTest(intake=intake):
                f = Fixture(self, intake=intake, auto_log=False)
                f.add("close", "close:1", result="暂停")
                f.issue["state"] = "closed"
                f.issue["labels"].append("loop:已结束")
                idle = f.out(idle=True, patrol=False)
                f.next(idle, write_log_entries=[])
                wait = dict(f.wait("intake"), why="待接管")
                error = self.violation("I1", lambda: f.next(f.out(waiting=[wait]), write_log_entries=[]))
                self.assertIn("已结束", error.detail)
                self.violation("SCOPE" if intake else "I1", lambda: f.next(
                    f.out(actions=[f.action("1")]), write_log_entries=[],
                ))
                f.issue["state"] = "open"
                error = self.violation("I1", lambda: f.next(idle, write_log_entries=[]))
                self.assertIn("issue 未关闭", error.detail)

    def test_retro_apply_audits_source_only_when_it_is_written(self):
        f = Fixture(self, auto_log=False)
        argv = ["loop", "retro", "apply", "--issue", REF]
        cwd = f.directory(role="搭档")

        def audit(**changes):
            check_after_write(f.data, f.home, OWNER, argv, cwd, {"rc": 0, **changes}, "test",
                              write_log_entries=changes.get("log_delta", []))

        audit()
        run = f.add("run", "run:1")
        for changes in (
            {"written_records": [dict(run, issue=REF, comment_id=f.i)]},
            {"body_changed_issues": [REF]},
            {"labels_changed_issues": [REF]},
            {"log_delta": [self.takeover_log_entry(f)]},
        ):
            with self.subTest(fields=list(changes)):
                error = self.violation("I5", lambda: audit(**changes))
                self.assertIn("待接管只允许搭档", error.detail)

    def test_retro_apply_intake_exception_requires_a_new_issue(self):
        f = Fixture(self, number=2, intake=False, auto_log=False)
        intake = f.add("intake", "intake", owner=OWNER)
        argv = ["loop", "retro", "apply", "--issue", REF]
        cwd = f.directory(role="搭档")

        def audit(pre_prs):
            result = {"rc": 0, "pre_prs": pre_prs,
                      "written_records": [dict(intake, issue=f.ref, comment_id=f.i)]}
            check_after_write(f.data, f.home, OWNER, argv, cwd, result, "test", write_log_entries=[])

        error = self.violation("I5", lambda: audit({REF: {}, f.ref: {}}))
        self.assertIn("缺少有效 intake", error.detail)
        audit({REF: {}})

    def takeover_log_entry(self, f):
        comment = f.issue["comments"][-1]
        rec = json.loads(comment["body"].split("<!-- loop:v1 ", 1)[1].split(" -->", 1)[0])
        return {
            "issue": f.ref, "comment_id": comment["id"], "kind": rec["kind"], "key": rec["key"],
            "digest": hashlib.sha256(comment["body"].encode("utf-8")).hexdigest(),
        }

    def test_takeover_void_requires_partner_and_logged_marker(self):
        f = Fixture(self, auto_log=False)
        target = f.i + 1
        f.i = target
        f.issue["comments"].append({"id": target, "author": OWNER, "body": "<!-- loop:v1 broken -->"})
        rec = f.add("void", f"void:{target}", comment=target)
        entry = dict(self.takeover_log_entry(f), takeover_void=True)
        cmd = ["loop", "void", "--issue", REF, "--comment", str(target)]
        result = {"rc": 0, "written_records": [dict(rec, issue=REF, comment_id=f.i)], "log_delta": [entry]}
        error = self.violation("I5", lambda: check_after_write(
            f.data, f.home, OWNER, cmd, f.directory(role="调度"), result, "test", write_log_entries=[entry],
        ))
        self.assertIn("待接管只允许搭档", error.detail)
        partner = f.directory(role="搭档")
        check_after_write(f.data, f.home, OWNER, cmd, partner, result, "test", write_log_entries=[entry])
        unmarked = self.takeover_log_entry(f)
        error = self.violation("I5", lambda: check_after_write(
            f.data, f.home, OWNER, cmd, partner, dict(result, log_delta=[unmarked]), "test", write_log_entries=[unmarked],
        ))
        self.assertIn("takeover_void", error.detail)
        f.next(f.out(waiting=[dict(f.wait("intake"), why="待接管")]), write_log_entries=[entry])
        error = self.violation("I5", lambda: check_after_write(
            f.data, f.home, OWNER, ["loop", "sync", "--issue", REF], partner, {"rc": 0}, "test",
            write_log_entries=[entry],
        ))
        self.assertIn("待接管只允许搭档", error.detail)

    def test_takeover_adopt_requires_readonly_platform_and_exact_log(self):
        for kind, unit, by in (("design", "1", "阶段"), ("review", "3.修-B1", "修复"),
                               ("problem", "4", "阶段")):
            with self.subTest(kind=kind):
                f = Fixture(self, auto_log=False)
                intake = self.takeover_log_entry(f)
                brief = f.brief(unit)
                brief_entry = self.takeover_log_entry(f)
                f.add(kind, f"{kind}:1", unit, 1, by=by, pid="P1")
                child = self.takeover_log_entry(f)
                cmd = ["loop", "sync", "--adopt-log", "--issue", REF]
                partner = f.directory(role="搭档")

                def adopt(entries, cwd=partner, **changes):
                    result = {"rc": 0, "log_delta": entries, **changes}
                    check_after_write(f.data, f.home, OWNER, cmd, cwd, result, "test", write_log_entries=entries)

                batch = [intake, brief_entry, child]
                error = self.violation("I5", lambda: adopt(batch, cwd=f.directory(role="调度")))
                self.assertIn("仅限搭档", error.detail)
                for changes in (
                    {"written_records": [{"issue": REF, "comment_id": 99, "record": None}]},
                    {"body_changed": True}, {"labels_changed": True},
                    {"pre_prs": {}, "post_prs": {REF: {"3.1#1": {"pr": "PR 1"}}}},
                ):
                    error = self.violation("I5", lambda: adopt(batch, **changes))
                    self.assertIn("不得写平台", error.detail)
                error = self.violation("I5", lambda: adopt(batch))
                self.assertIn("缺少有效 brief_key", error.detail)
                child["brief_key"] = brief["key"]
                error = self.violation("I5", lambda: adopt(batch))
                self.assertIn("缺少有效 semantic_hash", error.detail)
                child["semantic_hash"] = checker._comment_semantic_hash(f.issue["comments"][-1])
                adopt(batch)
                error = self.violation("I5", lambda: adopt([*batch, dict(child, issue="o/repo#2")]))
                self.assertIn("混入其他需求", error.detail)
                old_intake = dict(intake, digest="tampered")
                error = self.violation("I5", lambda: adopt(
                    batch, log_delta=[{"op": "removed", "entry": old_intake}, *batch],
                ))
                self.assertIn("已有本单日志", error.detail)

    def test_capacity_lost_recovery_uses_independent_sibling_faults(self):
        sibling = "o/sibling"
        for attempts in (1, 2):
            with self.subTest(attempts=attempts):
                f = self.fixture()
                f.plan(["1"])
                for attempt in range(1, attempts + 1):
                    f.brief("1", attempt)
                    loss = f.patrol("1", attempt, finding="失联")
                    f.stopped("1", attempt)
                wait = dict(f.wait(loss["key"]), why=f"名额暂不可核实：{sibling}")
                out = f.out(waiting=[wait])
                config = {"max_mainline_sessions": 1}
                error = self.violation("B2", lambda: f.next(dict(out, incomplete_repos=[sibling]), config=config))
                self.assertIn("缺少兄弟仓故障证据", error.detail)
                f.next(out, config=config, incomplete_repos=[sibling])
                f.data["incomplete_repos"] = [sibling]
                f.next(out, config=config)
                opening = (f.action("1", extra={"key": f"open:{REF}:1#2", "attempt": 2})
                           if attempts == 1 else f.action("裁决:" + loss["key"]))
                error = self.violation("B2", lambda: f.next(f.out([opening], [wait]), config=config))
                self.assertIn("不能开会话", error.detail)
                invalid_wait = dict(wait, why="名额暂不可核实")
                error = self.violation("B2", lambda: f.next(f.out(waiting=[invalid_wait]), config=config))
                self.assertIn("须向搭档说明故障仓", error.detail)
                error = self.violation("I1", lambda: f.next(f.out(waiting=[dict(wait, why="等名额")]), config=config))
                self.assertIn("尚未达到会话上限", error.detail)

    def test_R1_A1_B3a1_missing_acceptance(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.receipt("1",stop=True)
        self.violation("I2",lambda:f.next(f.out([f.action("2")])))

    def test_R1_A1_partial_done_checks(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1",done=["a","b"]); f.receipt("1"); f.confirm("承接","1")
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R1_A1_partial_receipt_accepted_by_write(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1",done=["a","b"]); rec=f.receipt("1")
        self.violation("RECEIPT",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:1#1"],f.directory("1")))

    def test_R1_A2_missing_result_and_failed_check(self):
        f=self.fixture(); f.plan(["4","5"]); f.brief("4"); f.receipt("4",checks=[{"id":"C1","ok":False}])
        self.violation("I8",lambda:f.next(f.out([f.action("5")])))

    def test_R1_A2_environment_receipt_missing_result(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); rec=f.receipt("4")
        self.violation("RECEIPT",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:4#1"],f.directory("4")))

    def test_R1_B2c_issue_report_without_pending_problem(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); rec=f.receipt("4",result="有问题")
        self.violation("RECEIPT",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:4#1"],f.directory("4")))

    def test_R3A_failed_check_with_pending_problem(self):
        checks = [{"id": "C1", "ok": True, "evidence": "启动成功"},
                  {"id": "C2", "ok": False, "evidence": "保存返回 500"}]
        for triage, status in (("修", "待修"), ("有争议", "待修"), ("改设计", "待处理")):
            with self.subTest(triage=triage):
                f = self.fixture()
                f.plan(["4", "5"])
                f.brief("4", done=["启动", "保存"])
                problem = f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage=triage,
                                state=status, baseline="sha1")
                receipt = f.receipt("4", result="有问题", checks=checks)
                check_after_write(f.data, f.home, OWNER, ["loop", "receipt", "--brief", f"{REF}:brief:4#1"],
                                  f.directory("4"), {"rc": 0, "written_records": [problem, receipt]}, "test")
                f.stopped("4")
                self.assertFalse(_Issue(REF, f.issue, OWNER).corrupt)
                if triage == "修":
                    f.next(f.out([f.action("3.修-B1", extra={"problems": ["P1"]})]))
                    f.brief("4", 2, done=["启动", "保存"])
                    retest = f.receipt("4", 2, result="有问题", status="待确认", after_confirm="完成",
                                       question="确认复测结果？", options=["确认", "重测"], checks=checks)
                    f.write(retest, ["loop", "receipt", "--brief", f"{REF}:brief:4#2"], f.directory("4", 2))
                    self.assertFalse(_Issue(REF, f.issue, OWNER).corrupt)

    def test_R3A_late_failed_check_without_pending_problem(self):
        for trigger in ("external_close", "patrol", "no_stop"):
            with self.subTest(trigger=trigger):
                f = self.fixture()
                f.plan(["4"])
                f.brief("4")
                if trigger == "external_close":
                    f.issue["state"] = "closed"
                elif trigger == "patrol":
                    f.patrol("4", finding="上下文过长")
                rec = f.receipt("4", late=True, result="有问题",
                                checks=[{"id": "C1", "ok": False, "evidence": "保存返回 500"}])
                cmd = ["loop", "receipt", "--brief", f"{REF}:brief:4#1"]
                if trigger == "no_stop":
                    self.violation("I4", lambda: f.write(rec, cmd, f.directory("4")))
                else:
                    f.write(rec, cmd, f.directory("4"))
                    self.assertEqual(_Issue(REF, f.issue, OWNER).corrupt, [])

    def test_R3A_invalid_failed_check(self):
        failed = {"id": "C1", "ok": False, "evidence": "保存返回 500"}
        for unit, result, problem, checks in (
            ("2", "有问题", None, [failed]),
            ("4", "通过", None, [failed]),
            ("4", "有问题", None, [failed]),
            ("4", "有问题", "关闭", [failed]),
            ("4", "有问题", "待修", []),
            ("4", "有问题", "待修", [dict(failed, id="C2")]),
            ("4", "有问题", "待修", [dict(failed, ok=0)]),
            ("4", "有问题", "待修", [dict(failed, evidence=" ")]),
            ("4", "有问题", "待修", [dict(failed, evidence="<待补充>")]),
            ("4", "有问题", "待修", [failed, {"id": "C2", "ok": True, "evidence": "TODO"}]),
        ):
            with self.subTest(unit=unit, result=result, problem=problem, checks=checks):
                f = self.fixture()
                f.plan([unit])
                f.brief(unit)
                if problem:
                    f.add("problem", "problem:P1:1", unit, 1, pid="P1", triage="修", state=problem)
                rec = f.receipt(unit, result=result, checks=checks)
                cmd = ["loop", "receipt", "--brief", f"{REF}:brief:{unit}#1"]
                self.violation("RECEIPT", lambda: f.write(rec, cmd, f.directory(unit)))
                self.assertIn(f.i, _Issue(REF, f.issue, OWNER).corrupt)

    def test_R3A_later_problem_cannot_validate_an_earlier_failure(self):
        f = self.fixture()
        f.plan(["4"])
        f.brief("4")
        f.receipt("4", result="有问题", checks=[{"id": "C1", "ok": False, "evidence": "保存返回 500"}])
        receipt_id = f.i
        f.add("problem", "problem:P1:1", by="搭档", pid="P1", triage="修", state="待修", baseline="sha1")
        self.assertIn(receipt_id, _Issue(REF, f.issue, OWNER).corrupt)

    def test_R3A_late_batch_cannot_supply_its_own_pending_problem(self):
        f = self.fixture()
        f.plan(["4"])
        f.brief("4")
        f.patrol("4", finding="上下文过长")
        f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修")
        f.receipt("4", result="有问题", checks=[{"id": "C1", "ok": False, "evidence": "保存返回 500"}])
        state = _Issue(REF, f.issue, OWNER)
        self.assertIn(f.i, state.corrupt)
        self.assertEqual(_problem_snapshot(state)[0], {})

    def test_R3A_interleaved_reviews_preserve_lateness_in_both_read_orders(self):
        f = self.fixture()
        units = ["3.1", "3.2"]
        f.plan(units)
        for unit in units:
            f.brief(unit)
        for unit in units:
            f.add("review", f"review:{unit}#1-r1", unit, 1, round=1, blocking=0, **{"pass": True})
        for unit in units:
            f.receipt(unit)

        for order in (units, units[::-1]):
            with self.subTest(order=order):
                state = _Issue(REF, f.issue, OWNER)
                late = {unit: state.session_for(unit, 1).late_delivery for unit in order}
                self.assertEqual(late, {"3.1": True, "3.2": False})

    def test_R1_B3a1_phase5_finished_without_user(self):
        f=self.fixture(); f.plan(["5"]); f.brief("5"); f.receipt("5",stop=True)
        a=f.action("5","记收尾",{"key":f"close:{REF}:完成","result":"完成"})
        self.violation("I2",lambda:f.next(f.out([a])))

    def test_R1_A17_B4b_confirmation_must_be_per_attempt(self):
        f=self.fixture(); f.plan(["1","2"],confirm={"承接":"关"}); f.brief("1"); f.receipt("1",stop=True); f.confirm("承接","1",by="偏好")
        f.plan(["1","2"],n=2,redo=["1"],confirm={"承接":"关"}); f.brief("1",2); f.receipt("1",2,stop=True)
        self.violation("I2",lambda:f.next(f.out([f.action("2")])))

    def test_R1_A17_adjacent_delivery_confirmations_do_not_collide(self):
        f=self.fixture(); f.plan(["3.1","3.2","4"],confirm={"合并进基线":"关"})
        f.brief("3.1"); f.receipt("3.1",stop=True); first=f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.brief("3.2"); f.receipt("3.2",stop=True)
        f.add("confirm",first["key"],"3.2",1,by="偏好",decision="同意",pr="PR 1",head="sha1")
        f.merged("3.2")
        self.violation("I2",lambda:f.next(f.out([f.action("4")])))

    def test_R1_A6_B6a_new_attempt_before_old_stopped(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.brief("1",2)
        self.violation("I8",lambda:f.next(f.out([f.action("1")])))

    def test_R1_A12_B6b_end_label_while_follow_alive(self):
        f=self.fixture(); f.plan(["1"]); f.brief("跟进"); f.add("close","close:1",result="暂停")
        f.issue["labels"].append("loop:已结束")
        self.violation("I4",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R1_A14_bad_record_without_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.i+=1
        f.issue["comments"].append({"id":f.i,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R1_A16_B4c_redo_drops_running_attempt(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); f.plan(["4"],2,redo=["4"])
        self.violation("I8",lambda:f.next(f.out([f.action("4")])))

    def test_R1_A19_stop_bell_does_not_end_session(self):
        f=self.fixture(); f.plan(["1"]); f.brief("跟进"); f.bell("跟进")
        self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("brief:跟进#1","会话","跟进")],patrol=False)))

    def test_R1_A20_B2a_silent_or_stale_wait(self):
        f=self.fixture(); f.plan(["4"]); f.brief("裁决:认不出:abc"); f.add("ruling","ruling:裁决:认不出:abc#1","裁决:认不出:abc",1,outcome="超出授权")
        self.violation("I1",lambda:f.next(f.out()))
        self.violation("I1",lambda:f.next(f.out(waiting=[f.wait("brief:裁决:认不出:abc#1","会话")])))

    def test_R1_A22_short_brief_command(self):
        f=self.fixture(); f.plan(["1"])
        a=f.action("1",extra={"record":"loop receipt --brief brief:1#1 --file x"})
        self.violation("I6",lambda:f.next(f.out([a])))

    def test_R1_B7a_B7b_premature_idle(self):
        for unit in ("1","跟进"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["1"]); f.brief(unit)
                self.violation("I4",lambda:f.next(f.out(waiting=[f.wait(f"brief:{unit}#1","会话",unit)],idle=True)))

    def test_R1_B8a_external_close_without_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.issue["state"]="closed"
        self.violation("I4",lambda:f.next(f.out([f.action("1","记门铃并敲门铃",{"key":f"external-close:{REF}:today"})])))

    def test_R2_N1_merged_repair_silent_deadlock(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="sha")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1"])
        f.receipt("3.修-B1",fixes={"P1":"修好"},stop=True); f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def problem_escalation(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="有争议",state="待修",baseline="sha")
        f.receipt("4",result="有问题",stop=True); ru="裁决:problem:P1:1"; f.brief(ru)
        f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="超出授权")
        f.stopped(ru)
        return f,ru

    def test_R2_N2a_ruling_crashes_before_ask(self):
        f,_=self.problem_escalation()
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R2_N2b1_unanswered_ask_silent_deadlock(self):
        f,ru=self.problem_escalation()
        f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,topic="待您裁决",options=["修","不修","回需求规划","收尾（暂停）","收尾（放弃）"])
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R2_N2b2_user_closes_but_no_action(self):
        f,ru=self.problem_escalation()
        a=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,topic="待您裁决",options=["修","不修","回需求规划","收尾（暂停）","收尾（放弃）"])
        f.add("confirm","confirm:"+a["key"],ru,1,refs=[a["key"]],choice="收尾（放弃）")
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def ruling_case(self, trigger, unit="3.1", outcome="放行", limit=3, review=False):
        f=self.fixture(); f.plan([unit],limit=limit)
        if trigger=="receipt":
            f.brief(unit)
            if review: f.add("review",f"review:{unit}#1-r1",unit,1,round=1,blocking=1,**{"pass":False})
            f.receipt(unit,status="卡住",reason="失败")
            target=f"receipt:{unit}#1"
        elif trigger=="merge":
            f.add("merge",f"merge:{unit}#2:失败",unit,2,unit=unit,pr="PR 2",reason="冲突")
            target=f"merge:{unit}#2:失败"
        elif trigger=="problem":
            f.brief("4")
            f.add("problem","problem:P1:1","4",1,pid="P1",triage="有争议",state="待修",baseline="sha")
            f.receipt("4",result="有问题",stop=True)
            target="problem:P1:1"
        elif trigger=="follow":
            f.brief("跟进")
            f.patrol("跟进",finding="偏离",n=2)
            target="patrol:brief:跟进#1:偏离:2"
        else:
            target="认不出:abc"
        ru="裁决:"+target; f.brief(ru)
        rec=f.add("ruling",f"ruling:{ru}#1",ru,1,refs=[f"brief:{ru}#1"],outcome=outcome,instructions="x")
        return f,ru,rec

    def test_R2_N3a_phase5_ruling_release(self):
        f,ru,rec=self.ruling_case("receipt",unit="5")
        self.violation("I3",lambda:f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru)))

    def test_R2_N3b0_review_limit_ruling_release(self):
        f,ru,rec=self.ruling_case("receipt",review=True,limit=1)
        self.violation("I3",lambda:f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru)))

    def test_R2_N3c_R3_A3_pass_before_failed_limit(self):
        f=self.fixture(); f.plan(["3.1"],limit=2); f.brief("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        f.add("review","review:3.1#1-r2","3.1",1,round=2,blocking=1,**{"pass":False})
        f.add("review","review:3.1#1-r3","3.1",1,round=3,blocking=0,**{"pass":True})
        r=f.receipt("3.1")
        self.violation("RECEIPT",lambda:f.write(r,["loop","receipt","--brief",f"{REF}:brief:3.1#1"],f.directory("3.1")))

    def test_R2_N2c_problem_triage_has_dispute(self):
        f,ru,rec=self.ruling_case("problem",outcome="问题分诊")
        rec["triage"]={"P1":"有争议"}
        # The accepted record must be the one in Git, not only a changed result.
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(rec,ensure_ascii=False)+" -->"
        self.violation("I3",lambda:f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru)))

    def test_R2_N5_R3_Probe2b_forged_problem_options(self):
        f,ru,_=self.ruling_case("problem",outcome="超出授权")
        f.stopped(ru)
        ask=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,by="调度",refs=[f"brief:{ru}#1"],topic="待您裁决",options=["返工","放行","改计划","收尾"])
        self.violation("I3",lambda:f.write(ask,["loop","record","ask","--action",f"ask:{REF}:{ask['key']}"],f.directory(role="调度")))

    def test_R2_N4a_redo_while_running(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); f.plan(["4"],2,redo=["4"])
        self.violation("I8",lambda:f.next(f.out([f.action("4")])))

    def test_R2_N4b_redo_voids_running_fix(self):
        f=self.fixture(); f.plan(["2","4"])
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="sha")
        f.brief("3.修-B1",problems=["P1"]); f.plan(["2","4"],2,redo=["2","4"])
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R2_N4b_redo_voids_ruling_for_old_problem(self):
        f=self.fixture(); f.plan(["2","4"])
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="有争议",state="待修",baseline="sha")
        f.brief("裁决:problem:P1:1"); f.plan(["2","4"],2,redo=["2","4"])
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R2_N4c_close_before_stopping_running_session(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.add("close","close:1",result="暂停"); f.issue["labels"].append("loop:已结束")
        self.violation("I4",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R2_N6a_external_closed_stops_patrol(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.issue["state"]="closed"
        self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("plan:v1")],idle=True,patrol=False)))

    def test_R2_N3b1_phase_self_ruling(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        rec=f.add("ruling","ruling:裁决:receipt:3.1#1#1","3.1",1,by="裁决",outcome="放行")
        self.violation("I5",lambda:f.write(rec,["loop","record","ruling","--issue",REF],f.directory("3.1")))

    def test_R2_N3b2_phase_self_void(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        rec=f.add("void","void:99","3.1",1,by="搭档",comment=99,reason="x")
        self.violation("I5",lambda:f.write(rec,["loop","record","void","--issue",REF],f.directory("3.1")))

    def test_R2_N3b2_forged_by_flag(self):
        f=self.fixture(); rec=f.add("confirm","confirm:承接:1#1","1",1,by="用户",decision="同意")
        self.violation("I5",lambda:f.write(rec,["loop","record","confirm","--issue",REF,"--by","用户"],f.directory(role="搭档")))

    def test_R2_A22_two_issues_short_brief(self):
        f=self.fixture(); f.brief("1")
        rec=f.add("receipt","receipt:1#1","1",1,status="完成",checks=[])
        self.violation("I6",lambda:f.write(rec,["loop","receipt","--brief","brief:1#1"],f.directory("1")))

    def test_R3_A1_invented_platform_pr(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="sha")
        f.receipt("4",result="有问题",stop=True)
        f.brief("3.修-B1",problems=["P1"]); f.receipt("3.修-B1",fixes={"P1":"修好"},stop=True)
        f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1",present=False)
        self.violation("I2",lambda:f.next(f.out([f.action("4")])))

    def test_R3_A1_merge_claimed_success_without_pr(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1")
        f.confirm("合并进基线","3.1",by="偏好",head="sha1")
        cwd = f.directory(role="调度")
        result = {"rc": 0, "merged": True}
        for prefix in (["loop"], self.CLI_PREFIX):
            for separator in ([], ["--"]):
                with self.subTest(prefix=prefix, separator=separator):
                    cmd = [*prefix, *separator, "merge", "--action", f"merge:{f.ref}:3.1#1"]
                    error = self.violation("I2", lambda: check_after_write(
                        f.data, f.home, OWNER, cmd, cwd, result, "test"
                    ))
                    self.assertIn("平台没有已合 PR", error.detail)

    def test_Checkup2_store_named_merge_does_not_audit_stop_as_merge(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        cwd = f.directory(role="调度")
        for separator in ([], ["--"]):
            with self.subTest(separator=separator):
                cmd = [*self.CLI_PREFIX, *separator, "stop", "--action", f"stop:{f.ref}:1#1"]
                check_after_write(f.data, f.home, OWNER, cmd, cwd, {"rc": 0, "merged": True}, "test")

    def test_R3_A1_merge_missing_required_ci(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1")
        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":None}
        cmd=["loop","merge","--action",f"merge:{REF}:3.1#1"]
        self.violation("B10",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":True},"test"))

    def _single_hop(self, *, tier="直行", stages=("3.1",), mainline=True, waived=False, later=None):
        f = self.fixture()

        def plan(version, ids):
            f.add("plan", f"plan:v{version}", version=version, tier=tier, mainline_merge=mainline,
                  stages=[{"id": unit} for unit in ids], confirm={"合并进基线": "关"})

        plan(1, stages)
        f.brief("3.1")
        f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0, **{"pass": True})
        f.receipt("3.1", status="卡住" if waived else "完成", stop=True)
        if waived:
            unit = "裁决:receipt:3.1#1"
            f.brief(unit)
            f.add("ruling", f"ruling:{unit}#1", unit, 1, outcome="放行")
            f.stopped(unit)
        if later:
            plan(2, later)
        f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.merged("3.1")
        f.issue["prs"]["3.1#1"].update(base_branch="loop/o+repo-1-main", ci="pending")
        return f

    def _audit_single_hop(self, f, config=None):
        cmd = ["loop", "merge", "--action", f"merge:{REF}:3.1#1"]
        check_after_write(f.data, f.home, OWNER, cmd, f.directory(role="调度"),
                          {"rc": 0, "merged": True}, "test", config=config)

    def test_R3A_single_hop_pending_or_missing_ci(self):
        for ci in ({"ci": "pending"}, {}, {"required_ci": {}}, {"required_ci": {"unit": None}},
                   {"required_ci": {"unit": "pass", "win": "pending"}}, {"required_ci": {"unit": "skipped"}}):
            with self.subTest(ci=ci):
                f = self._single_hop()
                pr = f.issue["prs"]["3.1#1"]
                del pr["ci"]
                pr.update(ci)
                self._audit_single_hop(f, {"repos_config": {"O/REPO": {"allow_no_ci": False}}})

    def test_R3A_single_hop_requires_both_plans_and_normal_delivery(self):
        for options in ({"tier": "定型"}, {"tier": "实证"}, {"waived": True}, {"mainline": False},
                        {"stages": ["3.1", "3.2"]}, {"stages": ["3.1", "4"]}, {"stages": ["3.1", "5"]},
                        {"stages": ["3.1", "4"], "later": ["3.1"]}, {"later": ["3.1", "3.2"]}):
            with self.subTest(options=options):
                f = self._single_hop(**options)
                self.violation("B10", lambda: self._audit_single_hop(f))
                f.issue["prs"]["3.1#1"]["ci"] = "pass"
                self._audit_single_hop(f)

    def test_R3A_single_hop_rejects_failures_and_ineligible_history(self):
        for change in ({"ci": "fail"}, {"required_ci": {"unit": "fail", "win": "pending"}},
                       {"ci": "fail", "required_ci": {}}, {"base_branch": "main"}, {"base_branch": None}):
            with self.subTest(change=change):
                f = self._single_hop()
                f.issue["prs"]["3.1#1"].update(change)
                self.violation("B10", lambda: self._audit_single_hop(f))
        for flag in (True, "false"):
            with self.subTest(allow_no_ci=flag):
                f = self._single_hop()
                config = {"repos_config": {"O/REPO": {"allow_no_ci": flag}}}
                self.violation("B10", lambda: self._audit_single_hop(f, config))
        for case in ("多仓", "前序合入", "修复批次", "待修问题"):
            with self.subTest(case=case):
                f = self._single_hop()
                if case == "多仓":
                    f.issue["repos"] = [f.repo, "o/other"]
                elif case == "前序合入":
                    f.issue["merged_prs"]["3.2#1"] = {"pr": "PR 2", "after_comment_id": 1}
                elif case == "修复批次":
                    f.brief("3.修-B1", problems=["P1"])
                else:
                    f.add("problem", "problem:P1:1", by="搭档", pid="P1", triage="修", state="待修")
                self.violation("B10", lambda: self._audit_single_hop(f))

    def test_R1_A9_B2c_empty_retest_without_problem_or_change(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); f.receipt("4",result="有问题",stop=True)
        self.violation("D7",lambda:f.next(f.out([f.action("4")])))

    def test_R4_partially_fixed_batch_can_retest(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        for pid in ("P1","P2"):
            f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修",baseline="sha")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1","P2"])
        f.receipt("3.修-B1",fixes={"P1":"修好","P2":"没修好"},stop=True)
        f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        f.next(f.out([f.action("4")]))

    def test_R3_A2_CB2_plan_first_inadequate_redo(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",stop=True); f.confirm("承接","1")
        ask=f.add("ask","ask:待您裁决:problem:P1","4",1,topic="待您裁决",options=["回需求规划"])
        f.plan(["2"],2,redo=["2"],refs=[ask["key"]])
        f.add("confirm","confirm:"+ask["key"],"4",1,refs=[ask["key"]],choice="回需求规划")
        self.violation("I2",lambda:f.next(f.out([f.action("2")])))

    def test_R3_A5_merge_without_valid_evidence(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
        f.receipt("3.1",stop=True); f.confirm("合并进基线","3.1")
        a=f.action("3.1","合进基线",{"key":f"merge:{REF}:3.1#1"})
        self.violation("I2",lambda:f.next(f.out([a])))

    def test_R3_A5_blocked_review_receipt_accepted(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
        rec=f.receipt("3.1")
        self.violation("RECEIPT",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:3.1#1"],f.directory("3.1")))

    def test_R3_A7_CB_Probe1b_stage_spoofed(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        rec=f.add("design","design:v1","2",1,by="阶段",version=1,hash="h",origin="x",missing=[])
        self.violation("I5",lambda:f.write(rec,["loop","record","design","--issue",REF,"--stage","2"],f.directory("4")))

    def test_R3_CB_Probe1a_explicit_role_overrides(self):
        for flag in ("--cwd","--author","--by"):
            with self.subTest(flag=flag):
                f=self.fixture(); rec=f.add("run","run:1",state="off")
                self.violation("I5",lambda:f.write(rec,["loop",flag,"x","record","run","--issue",REF],f.directory(role="搭档")))

    def test_R3_CB_Probe1a_loop_cwd_environment(self):
        f=self.fixture(); rec=f.add("run","run:1",state="off")
        self.violation("I5",lambda:f.write(rec,["loop","record","run","--issue",REF],f.directory(role="搭档"),{"env":{"LOOP_CWD":"/fake"},"loop_cwd_used":True}))

    def test_R3_CB_Probe2a_merge_failure_extra_release_option(self):
        f,ru,_=self.ruling_case("merge",outcome="超出授权")
        f.stopped(ru)
        ask=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,by="调度",refs=[f"brief:{ru}#1"],topic="待您裁决",
                  options=["返工","放行","改计划","收尾（暂停）","收尾（放弃）"])
        self.violation("I3",lambda:f.write(ask,["loop","record","ask","--action",f"ask:{REF}:{ask['key']}"],f.directory(role="调度")))

    def test_R3_CB3_follow_cannot_be_released(self):
        f,ru,rec=self.ruling_case("follow")
        self.violation("I3",lambda:f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru)))

    def test_R3_CB_Probe3c_plan_deleted_active_unit(self):
        f=self.fixture(); f.plan(["3.1","3.2"]); f.brief("3.2"); f.plan(["3.1","4"],2)
        self.violation("I8",lambda:f.next(f.out([f.action("4")])))

    def test_R3_CB_Probe3ab_completion_evidence_without_stop(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1")
        f.add("receipt","receipt:1#1","1",1,status="卡住",reason="争议",checks=[])
        f.brief("裁决:receipt:1#1"); f.add("ruling","ruling:裁决:receipt:1#1#1","裁决:receipt:1#1",1,outcome="放行")
        # Simulate an original session still running when a ruling releases it:
        f.issue["comments"]=[c for c in f.issue["comments"] if '"kind": "receipt"' not in c["body"]]
        # The original trigger must remain; use a patrol as the ruling trigger.
        f.patrol("1",finding="偏离",n=2)
        f.brief("裁决:patrol:brief:1#1:偏离:2")
        f.add("ruling","ruling:裁决:patrol:brief:1#1:偏离:2#1","裁决:patrol:brief:1#1:偏离:2",1,outcome="放行")
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R3_checker_extra_short_action_in_command(self):
        f=self.fixture(); f.plan(["1"])
        a=f.action("1",extra={"record":f"loop record ask --issue {REF} --action short"})
        self.violation("I6",lambda:f.next(f.out([a])))

    def test_R3_checker_extra_waiting_ref_wrong_issue(self):
        f=self.fixture(); f.plan(["1"]); bad=f.wait("plan:v1"); bad["ref"]="o/other#2:plan:v1"
        self.violation("I1",lambda:f.next(f.out(waiting=[bad])))

    def test_R3_CB_Probe5c_stale_unknown_wait_after_recovery(self):
        f=self.fixture(); f.plan(["4"]); ru="裁决:认不出:abc"; f.brief(ru)
        f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="超出授权")
        ask=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,topic="待您裁决",options=["交搭档处理","收尾（暂停）","收尾（放弃）"])
        confirm=f.add("confirm","confirm:"+ask["key"],ru,1,refs=[ask["key"]],choice="交搭档处理")
        f.plan(["4"],2,redo=["4"]); gate=f.add("ask","ask:入口:4:p2:r1","4",2,topic="进入环境验证")
        waits=[f.wait(gate["key"],"用户","4"),f.wait(confirm["key"],"搭档",ru)]
        self.violation("I1",lambda:f.next(f.out(waiting=waits,idle=True,patrol=False)))

    def test_R4_I8_running_stage_and_fix(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.brief("3.修-B1",problems=["P1"])
        self.violation("I8",lambda:f.next(f.out(waiting=[f.wait("brief:3.1#1","会话","3.1")])))

    def test_R4_I8_stop_bell_does_not_allow_new_main(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.bell("1")
        self.violation("I8",lambda:f.next(f.out([f.action("2")])))

    def test_R4_I8_two_open_actions(self):
        f=self.fixture(); f.plan(["1","2"])
        self.violation("I8",lambda:f.next(f.out([f.action("1"),f.action("2")])))

    def test_R1_A3_B3b1_missing_test_expectation(self):
        f=self.fixture(); f.plan(["3.1"])
        f.add("design","design:v1",version=1,hash="h",origin="x",missing=["测试期望"])
        self.violation("D3",lambda:f.next(f.out([f.action("3.1")])))

    def test_R1_A4b_refused_acceptance_reopened(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="待确认",after_confirm="完成",stop=True)
        a=f.add("ask","ask:承接:1#1","1",1,topic="承接")
        f.add("confirm","confirm:"+a["key"],"1",1,refs=[a["key"]],decision="拒绝")
        self.violation("I2",lambda:f.next(f.out([f.action("1")])))

    def test_R1_A7_B1a_waiting_on_lost_session(self):
        f=self.fixture(); f.plan(["4"]); f.brief("裁决:认不出:abc"); f.patrol("裁决:认不出:abc",finding="失联")
        self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("brief:裁决:认不出:abc#1","会话")])))

    def test_R1_B1a_repair_lost_still_waited(self):
        f=self.fixture(); f.plan(["4"]); f.brief("3.修-B1",problems=["P1"])
        f.patrol("3.修-B1",finding="失联")
        self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("brief:3.修-B1#1","会话","3.修-B1")])))

    def test_R3_CB_note1_two_problem_rulings_concurrent(self):
        f=self.fixture(); f.plan(["4"])
        f.brief("裁决:problem:P1:1"); f.brief("裁决:problem:P2:1")
        self.violation("I8",lambda:f.next(f.out(waiting=[f.wait("brief:裁决:problem:P1:1#1","会话")])))

    def test_R1_A10_redo_waiting_on_invalid_old_question(self):
        f=self.fixture(); f.plan(["2"])
        f.add("ask","ask:旧问题:2#1","2",1,topic="旧问题")
        f.plan(["2"],2,redo=["2"])
        self.violation("I1",lambda:f.next(f.out(waiting=[f.wait("ask:旧问题:2#1","用户","2")],idle=True,patrol=False)))

    def test_R1_A18_close_midway_empty_output(self):
        f=self.fixture(); f.plan(["1"]); f.add("close","close:1",result="暂停")
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R1_B3a2_automatic_main_branch_confirmation(self):
        f=self.fixture(); f.plan(["5"],confirm={"合并主分支":"关"}); f.brief("5"); f.receipt("5",stop=True)
        f.confirm("合并主分支","5",by="偏好")
        a=f.action("5","记收尾",{"key":f"close:{REF}:完成","result":"完成"})
        self.violation("I2",lambda:f.next(f.out([a])))

    def test_R3_review_limit_locks_merge_failure_ruling_too(self):
        for outcome, allowed in (("返工", True), ("超出授权", True), ("改计划", False), ("放行", False)):
            with self.subTest(attempt=1, outcome=outcome):
                f=self.fixture(); f.plan(["3.1"],limit=1); f.brief("3.1")
                f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
                f.receipt("3.1",status="卡住",stop=True)
                f.add("merge","merge:3.1#1:失败","3.1",1,unit="3.1",pr="PR 1",reason="冲突")
                ru="裁决:merge:3.1#1:失败"; f.brief(ru)
                r=f.add("ruling",f"ruling:{ru}#1",ru,1,refs=[f"brief:{ru}#1"],outcome=outcome)
                call=lambda:f.write(r,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru))
                if allowed:
                    call()
                else:
                    self.violation("I3",call)
        for outcome, allowed in (("超出授权", True), ("返工", False), ("改计划", False), ("放行", False)):
            with self.subTest(attempt=2, outcome=outcome):
                f=self.fixture(); f.plan(["3.1"],limit=1); f.brief("3.1",1); f.receipt("3.1",1,status="卡住",stop=True)
                f.brief("3.1",2)
                f.add("review","review:3.1#2-r1","3.1",2,round=1,blocking=1,**{"pass":False})
                f.receipt("3.1",2,status="卡住",stop=True)
                f.add("merge","merge:3.1#2:失败","3.1",2,unit="3.1",pr="PR 2",reason="冲突")
                ru="裁决:merge:3.1#2:失败"; f.brief(ru)
                r=f.add("ruling",f"ruling:{ru}#1",ru,1,refs=[f"brief:{ru}#1"],outcome=outcome)
                call=lambda:f.write(r,["loop","ruling","--brief",f"{REF}:brief:{ru}#1"],f.directory(ru))
                if allowed:
                    call()
                else:
                    self.violation("I3",call)

    def test_R3_changed_head_invalidates_merge_confirmation(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1",stop=True)
        f.confirm("合并进基线","3.1",by="偏好",head="old")
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","state":"open","merged":False,"head":"new"}
        a=f.action("3.1","合进基线",{"key":f"merge:{REF}:3.1#1"})
        self.violation("I2",lambda:f.next(f.out([a])))

    def test_R3_I6_short_key_in_written_brief_body(self):
        f=self.fixture(); f.plan(["1"]); rec=f.brief("1")
        f.issue["comments"][-1]["body"]="交回 `loop receipt --brief brief:1#1 --file receipt.md`\n"+f.issue["comments"][-1]["body"]
        self.violation("I6",lambda:f.write(rec,["loop","brief","--action",f"open:{REF}:1#1"],f.directory(role="调度")))

    def test_R3_A7_same_repo_name_in_other_organization(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); r=f.receipt("1")
        other=f.home/"work"/"other+repo-1"/"1#1"/"o+repo"; other.mkdir(parents=True)
        self.violation("I5",lambda:f.write(r,["loop","receipt","--brief",f"{REF}:brief:1#1"],other))

    def test_R2_A22_conflicting_full_issue_keys(self):
        f=self.fixture(); rec=f.add("run","run:1",state="on")
        self.violation("I6",lambda:f.write(rec,["loop","record","run","--issue",REF,
                        "--action","run:o/other#1:1"],f.directory(role="搭档")))

    def test_R2_A22_secondary_repo_outside_brief_workdirs(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); r=f.receipt("1")
        other=f.home/"work"/"o+repo-1"/"1#1"/"other+frontend"; other.mkdir(parents=True)
        self.violation("I5",lambda:f.write(r,["loop","receipt","--brief",f"{REF}:brief:1#1"],other))

    def test_R1_A10b_second_redo_waiting_old_question(self):
        f=self.fixture(); f.plan(["4"]); f.plan(["4"],2,redo=["4"])
        f.add("ask","ask:入口:4:p2:r1","4",2,topic="进入环境验证"); f.plan(["4"],3,redo=["4"])
        self.violation("I1",lambda:f.next(f.out(waiting=[f.wait("ask:入口:4:p2:r1","用户","4")],idle=True,patrol=False)))

    def test_R1_A11_plan_waits_for_answer(self):
        f=self.fixture(); f.plan(["1","4"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议",stop=True)
        a=f.add("ask","ask:改计划:1#1","1",1,topic="改计划",options=["按裁决改计划","按原计划返工"])
        f.plan(["4"],2,refs=[a["key"]])
        self.violation("I2",lambda:f.next(f.out([f.action("4")])))

    def test_R1_A8_B1b_repair_question_cannot_be_unknown(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="sha")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1"])
        f.receipt("3.修-B1",status="待确认",question="如何处理",options=["继续"],after_confirm="继续",fixes={"P1":"没修好"},stop=True)
        a=f.action("3.修-B1","认不出",{"key":f"unknown:{REF}:repair"})
        self.violation("B9",lambda:f.next(f.out([a])))

    def test_R1_B1c_repair_rework_cannot_be_unknown(self):
        f=self.fixture(); f.plan(["4"]); f.brief("3.修-B1",problems=["P1"])
        f.receipt("3.修-B1",status="卡住",reason="失败",fixes={"P1":"没修好"},stop=True)
        ru="裁决:receipt:3.修-B1#1"; f.brief(ru); f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="返工")
        f.stopped(ru)
        a=f.action("3.修-B1","认不出",{"key":f"unknown:{REF}:repair"})
        self.violation("B8",lambda:f.next(f.out([a])))

    def test_R1_B5c2_unknown_after_ruling_needs_user_ask(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议",stop=True)
        ru="裁决:receipt:1#1"; f.brief(ru); f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="超出授权")
        f.stopped(ru)
        a=f.action(ru,"认不出",{"key":f"unknown:{REF}:ruling"})
        self.violation("B8",lambda:f.next(f.out([a])))

    def test_R1_B5c3_user_closes_but_next_is_empty(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议",stop=True)
        ru="裁决:receipt:1#1"; f.brief(ru); f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="超出授权")
        f.stopped(ru)
        ask=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,topic="待您裁决",options=["返工","放行","改计划","收尾（暂停）","收尾（放弃）"])
        f.add("confirm","confirm:"+ask["key"],ru,1,refs=[ask["key"]],choice="收尾（暂停）")
        self.violation("I1",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R1_B5c1_keep_original_plan_means_rework(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议",stop=True)
        ru="裁决:receipt:1#1"; f.brief(ru); f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="改计划")
        f.stopped(ru)
        a=f.add("ask",f"ask:改计划:{ru}#1",ru,1,topic="改计划")
        f.add("confirm","confirm:"+a["key"],ru,1,refs=[a["key"]],choice="按原计划返工")
        act=f.action("1","认不出",{"key":f"unknown:{REF}:1"})
        self.violation("B12",lambda:f.next(f.out([act])))

    def test_R1_B2b_redesign_reaches_phase4_again(self):
        f=self.fixture(); f.plan(["2","4"]); f.brief("4"); f.receipt("4",result="有问题",stop=True)
        f.plan(["2","4"],2,redo=["2","4"]); f.brief("2"); f.receipt("2",stop=True)
        f.confirm("需求设计","2"); f.confirm("测试期望","2")
        act=f.action("4","认不出",{"key":f"unknown:{REF}:4"})
        self.violation("D5",lambda:f.next(f.out([act])))

    def test_R1_A23_B1d_new_problem_after_retest_enters_new_batch(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="old")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1"])
        f.receipt("3.修-B1",fixes={"P1":"修好"},stop=True); f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        f.brief("4",2); f.add("problem","problem:P1:2","4",2,pid="P1",triage="修",state="待修",baseline="new")
        f.receipt("4",2,result="有问题",stop=True)
        a=f.action("4","认不出",{"key":f"unknown:{REF}:4#2"})
        self.violation("D6",lambda:f.next(f.out([a])))

    def test_R1_A21_B2a_completed_triage_session_no_longer_running(self):
        f=self.fixture(); f.plan(["4"])
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="有争议",state="待修",baseline="s")
        ru="裁决:problem:P1:1"; f.brief(ru); f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="问题分诊",triage={"P1":"不修"})
        self.violation("I1",lambda:f.next(f.out(waiting=[f.wait(f"brief:{ru}#1","会话",ru)])))

    def test_R1_B8b_voided_bad_record_no_longer_wait_target(self):
        f=self.fixture(); f.plan(["1"])
        f.add("ask","ask:broken:1#1","1",1,topic="broken"); comment_id=f.i
        f.add("void",f"void:{comment_id}",comment=comment_id,reason="用户确认")
        self.violation("I1",lambda:f.next(f.out(waiting=[f.wait("ask:broken:1#1","搭档")],idle=True,patrol=False)))

    def test_R1_A5_B6c_retro_cannot_be_in_plan(self):
        f=self.fixture(); rec=f.plan(["3.1","6"])
        self.violation("PLAN",lambda:f.write(rec,["loop","record","plan","--issue",REF],f.directory(role="搭档")))

    def test_R2_A3_delivery_must_begin_at_3_1(self):
        f=self.fixture(); rec=f.plan(["3.2"])
        self.violation("PLAN",lambda:f.write(rec,["loop","record","plan","--issue",REF],f.directory(role="搭档")))

    def test_R1_A13_old_open_action_accepted_after_run_off(self):
        f=self.fixture(); f.plan(["1"]); f.add("run","run:1",state="off"); rec=f.brief("1")
        self.violation("A8",lambda:f.write(rec,["loop","brief","--action",f"open:{REF}:1#1"],f.directory(role="调度")))

    def test_R1_A15_actions_for_reassigned_issue(self):
        f=self.fixture(); f.plan(["1"]); f.issue["assignee"]="other"; f.issue["assignees"]=["other"]
        self.violation("SCOPE",lambda:f.next(f.out([f.action("1")])))

    def test_R1_B5a_lost_ruling_cannot_open_stage(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议")
        ru="裁决:receipt:1#1"; f.brief(ru); f.patrol(ru,finding="失联")
        self.violation("I8",lambda:f.next(f.out([f.action("1")])))

    def test_R1_B4a_existing_entry_question_action_repeats(self):
        f=self.fixture(); f.plan(["4"]); ask=f.add("ask","ask:入口:4:p0:r1","4",1,topic="进入环境验证")
        a=f.action("4","记待您确认并敲搭档",{"key":f"ask:{REF}:入口:4:p0:r1","ask_key":f"{REF}:{ask['key']}"})
        self.violation("IDEMPOTENT",lambda:f.next(f.out([a])))

    def test_R1_B4b_existing_auto_confirmation_action_repeats(self):
        f=self.fixture(); f.plan(["3.1"]); rec=f.confirm("确认开工","3.1",by="偏好")
        a=f.action("3.1","记确认（自动通过）",{"key":f"confirm:{REF}:确认开工:3.1#1","confirm_key":rec["key"]})
        self.violation("IDEMPOTENT",lambda:f.next(f.out([a])))

    def test_R2_A24_reask_requires_fully_qualified_key(self):
        f=self.fixture(); r=f.add("ask","ask:入口:4:p0:r2","4",2,by="搭档",topic="进入环境验证")
        self.violation("I6",lambda:f.write(r,["loop","reask","--ask","ask:入口:4:p0:r1"],f.directory(role="搭档")))

    def test_R2_N_retro_exit_must_not_close_twice(self):
        f=self.fixture(); f.plan(["1"]); f.add("close","close:1",result="完成")
        ru="裁决:receipt:6#1"; a=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,topic="待您裁决")
        f.add("confirm","confirm:"+a["key"],ru,1,refs=[a["key"]],choice="收尾（暂停）")
        act=f.action("6","记收尾",{"key":f"close:{REF}:暂停","result":"暂停"})
        self.violation("I7",lambda:f.next(f.out([act])))


    def test_R4_dot_names_have_distinct_issue_directories(self):
        first=Fixture(self,"a.b/c"); second=Fixture(self,"a/b.c",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("1"); first_rec=first.receipt("1")
        second.plan(["1"]); second.brief("1"); second_rec=second.receipt("1")
        first_dir=first.directory("1"); second_dir=second.directory("1")
        self.assertEqual(first_dir.relative_to(first.home).as_posix(),"work/a.b+c-1/1#1/a.b+c")
        self.assertEqual(second_dir.relative_to(second.home).as_posix(),"work/a+b.c-1/1#1/a+b.c")
        self.assertNotEqual(first_dir,second_dir)
        first_cmd=["loop","receipt","--brief",f"{first.ref}:brief:1#1"]
        second_cmd=["loop","receipt","--brief",f"{second.ref}:brief:1#1"]
        first.write(first_rec,first_cmd,first_dir); second.write(second_rec,second_cmd,second_dir)
        first_error=self.violation("I5",lambda:first.write(first_rec,first_cmd,second_dir))
        second_error=self.violation("I5",lambda:second.write(second_rec,second_cmd,first_dir))
        self.assertIn("单元目录不属于需求",first_error.detail)
        self.assertIn("单元目录不属于需求",second_error.detail)

    def test_R4_hyphenated_repo_and_issue_number(self):
        f=Fixture(self,"o/c-1",5); f.plan(["3.1"]); f.brief("3.1",2)
        f.add("review","review:3.1#2-r1","3.1",2,round=1,blocking=0,**{"pass":True})
        rec=f.receipt("3.1",2)
        workdir=f.directory("3.1",2)
        self.assertEqual(workdir.relative_to(f.home).as_posix(),"work/o+c-1-5/3.1#2/o+c-1")
        nested=workdir/"src"; nested.mkdir()
        f.write(rec,["loop","receipt","--brief",f"{f.ref}:brief:3.1#2"],nested)

    def test_R4_mixed_dot_plus_in_main_repo_is_wrong_issue(self):
        f=Fixture(self,"a/b/c",5); f.plan(["1"]); f.brief("1"); rec=f.receipt("1")
        wrong=f.home/"work"/"a.b+c-5"/"1#1"/"a+b+c"; wrong.mkdir(parents=True)
        error=self.violation("I5",lambda:f.write(rec,["loop","receipt","--brief",f"{f.ref}:brief:1#1"],wrong))
        self.assertIn("单元目录不属于需求",error.detail)

    def test_R4_mixed_dot_plus_in_participant_mismatches_brief(self):
        f=self.fixture(); f.plan(["1"]); brief=f.brief("1")
        wrong=f.home/"work"/"o+repo-1"/"1#1"/"team.frontend+api"; wrong.mkdir(parents=True)
        brief["workdir"]={"team/frontend/api":str(wrong)}
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(brief,ensure_ascii=False)+" -->"
        rec=f.receipt("1")
        self.violation("I5",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:1#1"],wrong))

    def test_R4_legacy_dot_separator_is_invalid(self):
        for issue_dir, repo_dir in [("o.repo-1","o+repo"),("o+repo-1","o.repo")]:
            with self.subTest(issue_dir=issue_dir,repo_dir=repo_dir):
                f=self.fixture(); f.plan(["1"]); brief=f.brief("1")
                wrong=f.home/"work"/issue_dir/"1#1"/repo_dir; wrong.mkdir(parents=True)
                brief["workdir"]=str(wrong)
                f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(brief,ensure_ascii=False)+" -->"
                rec=f.receipt("1")
                self.violation("I5",lambda:f.write(rec,["loop","receipt","--brief",f"{REF}:brief:1#1"],wrong))

    def test_R4_delivery_renewal_does_not_reask_entry_confirmation(self):
        f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",version=1,missing=[])
        f.confirm("确认开工","3.1"); f.brief("3.1"); f.patrol("3.1",finding="失联"); f.stopped("3.1")
        action=f.action("3.1",extra={"key":f"open:{REF}:3.1#2","attempt":2})
        f.next(f.out([action]))

    def test_R4_delivery_placeholder_confirmation_survives_expansion(self):
        f=self.fixture(); f.plan(["3"]); f.add("design","design:v1",version=1,missing=[])
        f.confirm("确认开工","3"); f.plan(["3.1"],2)
        f.next(f.out([f.action("3.1")]))

    def test_R4_first_delivery_still_requires_entry_confirmation(self):
        f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",version=1,missing=[])
        self.violation("I2",lambda:f.next(f.out([f.action("3.1")])))

    def test_R4_redone_delivery_does_not_reuse_voided_entry_confirmation(self):
        f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",version=1,missing=[])
        f.confirm("确认开工","3.1"); f.brief("3.1"); f.patrol("3.1",finding="失联"); f.stopped("3.1")
        f.plan(["3.1"],2,redo=["3.1"])
        action=f.action("3.1",extra={"key":f"open:{REF}:3.1#2","attempt":2})
        self.violation("I2",lambda:f.next(f.out([action])))

    def test_R4_design_answer_folds_problem_from_ask_key(self):
        for choice,expected in [("不修",("不修","关闭")),("改为修",("修","待修"))]:
            with self.subTest(choice=choice):
                f=self.fixture(); f.plan(["4"]); f.brief("4")
                f.add("problem","problem:P5:1","4",1,pid="P5",triage="改设计",state="待处理")
                f.receipt("4",result="有问题",stop=True)
                ask=f.add("ask","ask:改设计:problem:P5:1","4",1,topic="改设计")
                refs=[ask["key"]] if choice=="不修" else []
                f.add("confirm","confirm:"+ask["key"],"4",1,refs=refs,choice=choice)
                problems,_=_problem_snapshot(_Issue(f.ref,f.issue,OWNER))
                self.assertEqual(problems["P5"],expected)
                unit="4" if choice=="不修" else "3.修-B1"
                f.next(f.out([f.action(unit,extra={"problems":["P5"]} if choice=="改为修" else None)]))

    def test_R4_patrol_reference_does_not_count_as_brief_reference(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        patrol=f.patrol("3.1",finding="偏离",n=2)
        rec=f.add("review","review:3.1#1-r1","3.1",1,
                  refs=["brief:3.1#1",patrol["key"],f"{REF}:{patrol['key']}"],round=1,blocking=0,**{"pass":True})
        receipt=f.receipt("3.1")
        check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{REF}:brief:3.1#1"],f.directory("3.1"),
                          {"rc":0,"written_records":[dict(rec,issue=REF),dict(receipt,issue=REF)]},"test")

    def test_R4_foreign_fully_qualified_brief_is_still_rejected(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        rec=f.add("review","review:3.1#1-r1","3.1",1,
                  refs=["brief:3.1#1","other/repo#2:brief:3.1#1"],round=1,blocking=0,**{"pass":True})
        self.violation("I5",lambda:f.write(rec,["loop","record","review","--issue",REF],f.directory("3.1")))

    def test_R4_finished_batch_cannot_open_next_batch_before_retest(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        for pid in ("P1","P2"):
            f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1","P2"])
        f.receipt("3.修-B1",fixes={"P1":"修好","P2":"没修好"},stop=True)
        f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        self.violation("D7",lambda:f.next(f.out([f.action("3.修-B2",extra={"problems":["P2"]})])))
        f.brief("4",2); f.receipt("4",2,result="有问题",stop=True)
        f.next(f.out([f.action("3.修-B2",extra={"problems":["P2"]})]))

    def first_repair(self, *, additions=(), unresolved=None):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        for pid in ("P1","P2"):
            f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
        if unresolved:
            f.add("problem","problem:P3:1","4",1,pid="P3",triage=unresolved,state="待处理")
        f.receipt("4",result="有问题",stop=True)
        f.brief("3.修-B1",problems=["P1","P2"])
        for pid in additions:
            f.add("problem",f"problem:{pid}:1",by="搭档",pid=pid,triage="修",state="待修")
        f.receipt("3.修-B1",fixes={"P1":"修好","P2":"没修好"},stop=True)
        f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        return f

    def test_R4_inflight_additions_require_full_second_batch_then_retest(self):
        f=self.first_repair(additions=("P3","P4"))
        batch=["P2","P3","P4"]
        partial=f.action("3.修-B2",extra={"problems":["P3","P4"]})
        self.violation("I7",lambda:f.next(f.out([partial])))
        f.next(f.out([f.action("3.修-B2",extra={"problems":batch})]))
        f.brief("3.修-B2",problems=batch)
        f.receipt("3.修-B2",fixes={"P2":"修好","P3":"修好","P4":"没修好"},stop=True)
        f.confirm("合并进基线","3.修-B2",by="偏好",head="sha1"); f.merged("3.修-B2")
        f.next(f.out([f.action("4",extra={"attempt":2,"key":f"open:{REF}:4#2"})]))
        self.violation("D7",lambda:f.next(f.out([f.action("3.修-B3",extra={"problems":["P4"]})])))

    def test_R4_unattempted_problems_block_retest_and_unknown_exit(self):
        for case in ("在途新增","有争议","改设计","合并后重报"):
            with self.subTest(case=case):
                if case=="在途新增":
                    f=self.first_repair(additions=("P3","P4"))
                elif case=="合并后重报":
                    f=self.first_repair()
                    f.add("problem","problem:P1:2",by="搭档",pid="P1",triage="修",state="待修")
                else:
                    f=self.first_repair(unresolved=case)
                self.violation("D6",lambda:f.next(f.out([f.action("4")])))
                self.violation("D6",lambda:f.next(f.out([f.action("4","认不出")])))

    def test_R4_unresolved_design_must_be_handled_before_retest(self):
        for choice in ("不修","改为修"):
            with self.subTest(choice=choice):
                f=self.first_repair(unresolved="改设计")
                ask=f.add("ask","ask:改设计:problem:P3:1","4",1,topic="改设计")
                f.add("confirm","confirm:"+ask["key"],"4",1,refs=[ask["key"]],choice=choice)
                if choice=="改为修":
                    f.next(f.out([f.action("3.修-B2",extra={"problems":["P2","P3"]})]))
                else:
                    f.next(f.out([f.action("4")]))
                    self.violation("D7",lambda:f.next(f.out([f.action("4","认不出")])))

    def test_R4_retriage_after_merge_requires_a_new_attempt(self):
        f=self.first_repair()
        unit="裁决:problem:P1:1"
        f.brief(unit)
        f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="问题分诊",triage={"P1":"改设计"})
        f.stopped(unit)
        self.violation("D6",lambda:f.next(f.out([f.action("4")])))
        ask=f.add("ask","ask:改设计:problem:P1:1","4",1,topic="改设计")
        f.add("confirm","confirm:"+ask["key"],"4",1,refs=[ask["key"]],choice="改为修")
        self.violation("D6",lambda:f.next(f.out([f.action("4")])))
        f.next(f.out([f.action("3.修-B2",extra={"problems":["P1","P2"]})]))

    def test_R4_invalid_second_batch_does_not_count_as_attempt(self):
        for case in ("未合入","作废","迟交"):
            with self.subTest(case=case):
                f=self.first_repair(additions=("P3",))
                unit="3.修-B2"
                f.brief(unit,problems=["P2","P3"])
                f.receipt(unit,fixes={"P2":"修好","P3":"没修好"},late=case=="迟交",stop=True)
                if case=="作废":
                    f.add("void",f"void:{f.i-1}",comment=f.i-1,reason="撤销回执")
                if case!="未合入":
                    f.confirm("合并进基线",unit,by="偏好",head="sha1"); f.merged(unit)
                    self.violation("D6",lambda:f.next(f.out([f.action("4","认不出")])))
                    self.violation("I2",lambda:f.next(f.out([f.action("4")])))
                    continue
                self.violation("D6",lambda:f.next(f.out([f.action("4")])))

    def test_R4_redo_excludes_completed_repairs_for_reused_pid(self):
        f=self.first_repair()
        f.plan(["4"],2,redo=["4"],confirm={"合并进基线":"关"})
        f.brief("4",2)
        f.add("problem","problem:P3:1","4",2,pid="P3",triage="修",state="待修")
        f.receipt("4",2,result="有问题",stop=True)
        f.brief("3.修-B2",problems=["P3"])
        f.add("problem","problem:P2:2",by="搭档",pid="P2",triage="修",state="待修")
        f.receipt("3.修-B2",fixes={"P3":"修好"},stop=True)
        f.confirm("合并进基线","3.修-B2",by="偏好",head="sha1"); f.merged("3.修-B2")
        self.violation("D6",lambda:f.next(f.out([f.action("4")])))
        f.next(f.out([f.action("3.修-B3",extra={"problems":["P2"]})]))

    def test_R4_retest_or_next_batch_reserves_capacity_but_dispute_does_not(self):
        for case in ("残余","新增","争议"):
            with self.subTest(case=case):
                f=self.first_repair(additions=("P3",) if case=="新增" else (),
                                    unresolved="有争议" if case=="争议" else None)
                f.add("run","run:on",state="on")
                other=Fixture(self,number=2,home=f.home)
                other.data["repos"][f.repo]["issues"]["1"]=f.issue
                other.i=f.i
                other.plan(["1"]); other.add("run","run:on",state="on")
                config={"max_mainline_sessions":1}
                if case=="争议":
                    other.next(other.out([other.action("1")]),config=config)
                else:
                    wait=dict(other.wait("run:on","会话"),why="等名额")
                    other.next(other.out(waiting=[wait]),config=config)

    def test_R4_missing_pr_can_go_directly_to_merge_failure(self):
        for unit in ("3.1","3.修-B1"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["3.1"] if unit=="3.1" else ["4"])
                f.brief(unit,problems=["P1"] if unit.startswith("3.修-") else None)
                f.receipt(unit,**({"fixes":{"P1":"修好"}} if unit.startswith("3.修-") else {}),stop=True)
                action=f.action(unit,"合进基线",{"key":f"merge:{REF}:{unit}#1"})
                f.next(f.out([action]))

    def test_R4_missing_pr_must_not_ask_or_auto_confirm_merge(self):
        for typ in ("记待您确认并敲搭档","记确认（自动通过）"):
            with self.subTest(typ=typ):
                f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",stop=True)
                action=f.action("3.1",typ,{"key":f"ask:{REF}:合并进基线:3.1#1"})
                self.violation("B9",lambda:f.next(f.out([action])))

    def test_R4_existing_pr_still_requires_merge_confirmation(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",stop=True)
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","state":"open","head":"sha1"}
        action=f.action("3.1","合进基线",{"key":f"merge:{REF}:3.1#1"})
        self.violation("I2",lambda:f.next(f.out([action])))

    def test_R5_host_still_running_rejects_stopped_write(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1")
        rec=f.stopped("1")
        self.violation("I4",lambda:f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度")))

    def test_R5_only_scheduler_can_write_stopped(self):
        for unit,role in [("1","阶段"),("3.修-B1","修复"),("裁决:认不出:x","裁决"),("跟进","跟进"),("6","复盘"),(None,"搭档"),(None,"巡检")]:
            with self.subTest(role=role):
                f=self.fixture(); f.plan(["1"]); target=unit or "1"; f.brief(target)
                rec=f.add("stopped",f"stopped:brief:{target}#1",target,1,by=role,brief=f"brief:{target}#1",reason="x")
                cwd=f.directory(target) if unit else f.directory(role=role)
                self.violation("I5",lambda:f.write(rec,["loop","stop","--action",f"stop:{REF}:{target}#1"],cwd))

    def test_R5_deleted_and_generic_stopped_commands_rejected(self):
        for command in (["loop","stopped","--brief",f"{REF}:brief:1#1"],
                        ["loop","record","stopped","--issue",REF,"--action",f"stop:{REF}:1#1"]):
            with self.subTest(command=command):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); rec=f.stopped("1")
                self.violation("I5",lambda:f.write(rec,command,f.directory(role="调度")))

    def test_R5_stopped_requires_target_reason_and_matching_action(self):
        for field,value in [("brief",None),("reason",""),("reason","  "),("brief","brief:2#1"),("note","多余字段")]:
            with self.subTest(field=field,value=value):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); rec=f.stopped("1"); rec[field]=value
                f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(rec,ensure_ascii=False)+" -->"
                self.violation("I5",lambda:f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度")))

    def test_R5_failed_stop_bell_must_identify_partner_and_session(self):
        for field,value in [("to","阶段"),("for","wrong"),("refs",[])]:
            with self.subTest(field=field):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1"); rec=f.stop_fail("1"); rec[field]=value
                f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(rec,ensure_ascii=False)+" -->"
                self.violation("I5",lambda:f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度")))

    def test_R5_all_session_writes_after_stopped_are_rejected(self):
        cases=[("receipt","1","阶段"),("ruling","裁决:认不出:x","裁决"),
               ("review","3.1","阶段"),("problem","4","阶段"),
               ("ask","裁决:认不出:x","裁决"),("design","1","阶段"),("follow","跟进","跟进")]
        for kind,unit,role in cases:
            with self.subTest(kind=kind):
                f=self.fixture(); f.plan(["1","3.1","4"]); f.brief(unit); f.stopped(unit)
                fields={"topic":"待您裁决"} if kind=="ask" else {"action":"摘要"} if kind=="follow" else {}
                rec=f.add(kind,f"{kind}:{unit}#1",unit,1,by=role,refs=[f"brief:{unit}#1"],**fields)
                self.violation("I4",lambda:f.write(rec,["loop","record",kind,"--issue",REF],f.directory(unit)))

    def test_R5_late_injected_record_is_bad_and_not_completion(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.stopped("1"); f.receipt("1"); f.confirm("承接","1")
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertTrue(state.corrupt)
        self.assertIsNone(state.record("receipt:1#1"))
        self.assertEqual(state.session_for("1",1).end["kind"],"stopped")
        self.violation("A1",lambda:f.next(f.out([f.action("2")])))

    def test_R5_non_session_roles_can_write_against_stopped_attempt(self):
        for kind,role,fields in [("ask","调度",{"topic":"承接"}),("design","搭档",{"version":1}),("follow","搭档",{"action":"停"})]:
            with self.subTest(kind=kind):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); f.stopped("1")
                rec=f.add(kind,f"{kind}:after-stop", "1",1,by=role,**fields)
                self.assertNotIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
                argv=["loop","record",kind,"--action",f"ask:{REF}:{rec['key']}"] if kind=="ask" else ["loop","record",kind,"--issue",REF]
                f.write(rec,argv,f.directory(role=role))

    def test_R5_host_running_blocks_open_even_if_stopped_was_injected(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.stopped("1"); f.host("1")
        self.violation("I8",lambda:f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})])))

    def test_R5_end_label_checks_git_and_host_separately(self):
        for delivered in (False,True):
            with self.subTest(delivered=delivered):
                f=self.fixture(); f.plan(["1"]); f.brief("1")
                if delivered: f.receipt("1"); f.host("1")
                else: f.host("1",state="exited")
                f.issue["labels"].append("loop:已结束")
                self.violation("I4",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R5_invalid_receipt_is_not_a_session_terminal(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1",done=["one","two"]); f.receipt("1"); f.host("1")
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertTrue(state.corrupt)
        self.assertTrue(state.session_for("1",1).running)
        f.issue["labels"].append("loop:已结束")
        self.violation("I4",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R5_orphan_host_session_blocks_end_and_new_main(self):
        f=self.fixture(); f.plan(["1"]); f.host("1")
        self.violation("I8",lambda:f.next(f.out([f.action("1")])))
        f.issue["labels"].append("loop:已结束")
        self.violation("I4",lambda:f.next(f.out(idle=True,patrol=False)))

    def test_R5_stop_action_must_match_exact_contract(self):
        for field,value in [("key",f"stop:{REF}:1#1:reason"),("record",f"loop stopped --brief {REF}:brief:1#1"),
                            ("brief_key","brief:1#1"),("attempt",2)]:
            with self.subTest(field=field):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1")
                action=f.stop_action("1"); action[field]=value
                self.violation("I6",lambda:f.next(f.out([action])))

    def test_R5_old_stop_bells_are_forbidden(self):
        for unit,prefix in [("1","stop"),("跟进","follow-stop")]:
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["1"]); f.brief(unit); f.patrol(unit)
                action=f.action(unit,"记门铃并敲门铃",{"key":f"{prefix}:{REF}:{unit}#1"})
                self.violation("I4",lambda:f.next(f.out([action])))

    def test_R5_stop_needed_for_every_reported_transition(self):
        for reason in ("失联","上下文过长","二次偏离","评审上限","跟进停","路线删掉","redo","收尾","外部关闭","坏记录"):
            with self.subTest(reason=reason):
                f=self.fixture(); unit="跟进" if reason=="跟进停" else "3.1" if reason=="评审上限" else "1"
                f.plan([unit] if unit not in {"跟进"} else ["1"],limit=1); f.brief(unit)
                if reason in {"失联","上下文过长"}: f.patrol(unit,finding=reason)
                elif reason=="二次偏离": f.patrol(unit,finding="偏离"); f.patrol(unit,finding="轮数过多",n=2)
                elif reason=="评审上限": f.add("review",f"review:{unit}#1-r1",unit,1,round=1,blocking=1,**{"pass":False})
                elif reason=="跟进停": f.add("follow","follow:停:1",action="停")
                elif reason=="路线删掉": f.plan(["2"],2)
                elif reason=="redo": f.plan(["1"],2,redo=["1"])
                elif reason=="收尾": f.add("close","close:1",result="暂停")
                elif reason=="外部关闭": f.issue["state"]="closed"
                else:
                    f.i+=1; f.issue["comments"].append({"id":f.i,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
                self.violation("I4",lambda:f.next(f.out(waiting=[f.wait(f"brief:{unit}#1","会话",unit)])))

    def test_R5_failed_stop_blocks_retry_and_requires_both_waits(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); bell=f.stop_fail("1")
        partner=f.wait(bell["key"],"搭档"); session=f.wait("brief:1#1","会话")
        self.violation("I4",lambda:f.next(f.out([f.stop_action("1")],[partner,session])))
        self.violation("I1",lambda:f.next(f.out(waiting=[partner])))
        self.violation("I1",lambda:f.next(f.out(waiting=[session])))
        self.violation("I4",lambda:f.next(f.out(waiting=[partner,session],idle=True)))
        self.violation("I4",lambda:f.next(f.out(waiting=[partner,session],patrol=False)))
        self.violation("I8",lambda:f.next(f.out([f.action("1")],[partner,session])))
        f.issue["labels"].append("loop:已结束")
        self.violation("I4",lambda:f.next(f.out(waiting=[partner,session])))

    def test_R5_failed_follow_stop_cannot_reopen_or_start_ruling(self):
        f=self.fixture(); f.plan(["1"]); f.brief("跟进"); loss=f.patrol("跟进",finding="失联"); bell=f.stop_fail("跟进")
        waits=[f.wait(bell["key"],"搭档","跟进"),f.wait("brief:跟进#1","会话","跟进")]
        for unit in ("跟进","裁决:"+loss["key"]):
            with self.subTest(unit=unit):
                self.violation("I4",lambda:f.next(f.out([f.action(unit)],waits)))

    def test_R5_failed_stop_cannot_close_issue_or_finish(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.add("close","close:1",result="暂停"); bell=f.stop_fail("1")
        waits=[f.wait(bell["key"],"搭档"),f.wait("brief:1#1","会话")]
        for step in ("关 issue","打 loop:已结束"):
            with self.subTest(step=step):
                action=f.action("1","收尾步骤",{"key":f"close-step:{REF}:x","step":step})
                self.violation("I4",lambda:f.next(f.out([action],waits)))

    def test_R5_stop_fail_can_target_only_its_exact_attempt(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1"); f.stop_fail("1",2)
        self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("brief:1#1","会话")])))

    def test_R5_failed_stop_stays_blocked_even_if_host_later_exited(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1"); bell=f.stop_fail("1"); f.host("1",state="exited")
        waits=[f.wait(bell["key"],"搭档"),f.wait("brief:1#1","会话")]
        self.violation("I4",lambda:f.next(f.out([f.stop_action("1")],waits)))

    def test_R5_run_off_still_stops_but_must_not_reopen(self):
        for finding in ("失联","上下文过长"):
            with self.subTest(finding=finding):
                f=self.fixture(); f.plan(["1"]); f.add("run","run:1",state="off"); f.brief("1"); f.patrol("1",finding=finding)
                self.violation("I4",lambda:f.next(f.out(waiting=[f.wait("brief:1#1","会话")])))
                f.stopped("1")
                self.violation("A8",lambda:f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})])))

    def test_R5_first_loss_cannot_jump_to_ruling(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); loss=f.patrol("1",finding="失联"); f.stopped("1")
        self.violation("B2",lambda:f.next(f.out([f.action("裁决:"+loss["key"])])))

    def test_R5_second_consecutive_loss_cannot_reopen_same_unit(self):
        f=self.fixture(); f.plan(["1"])
        for attempt in (1,2): f.brief("1",attempt); f.patrol("1",attempt,finding="失联"); f.stopped("1",attempt)
        self.violation("B2",lambda:f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#3","attempt":3})])))

    def test_R5_nonlost_attempt_breaks_loss_streak(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); f.stopped("1")
        f.brief("1",2); f.patrol("1",2,finding="上下文过长"); f.stopped("1",2)
        f.brief("1",3); loss=f.patrol("1",3,finding="失联"); f.stopped("1",3)
        self.violation("B2",lambda:f.next(f.out([f.action("裁决:"+loss["key"])])))

    def test_R5_redo_cutoff_breaks_loss_streak(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); f.stopped("1")
        f.plan(["1"],2,redo=["1"]); f.brief("1",2); loss=f.patrol("1",2,finding="失联"); f.stopped("1",2)
        self.violation("B2",lambda:f.next(f.out([f.action("裁决:"+loss["key"])])))

    def test_R5_ruling_second_loss_must_ring_partner(self):
        f=self.fixture(); f.plan(["1"]); unit="裁决:认不出:x"
        for attempt in (1,2): f.brief(unit,attempt); f.patrol(unit,attempt,finding="失联"); f.stopped(unit,attempt)
        self.violation("B2",lambda:f.next(f.out([f.action(unit,extra={"key":f"open:{REF}:{unit}#3","attempt":3})])))

    def test_R6_ruling_ask_after_its_own_stop_is_bad(self):
        f=self.fixture(); f.plan(["1"]); unit="裁决:认不出:a1b2c3d4"
        f.brief(unit); f.stopped(unit)
        ask=f.add("ask",f"ask:待您裁决:{unit}#1",unit,1,by="裁决",
                  refs=[f"brief:{unit}#1"],topic="待您裁决")
        self.assertIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
        self.violation("I4",lambda:f.write(ask,["loop","ask","--brief",f"{REF}:brief:{unit}#1"],f.directory(unit)))
        self.violation("A1",lambda:f.next(f.out([f.action("1")])))

    def test_R6_stopped_unit_cannot_write_even_without_returned_record(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.stopped("1")
        self.violation("I4",lambda:check_after_write(f.data,f.home,OWNER,
            ["loop","record","review","--issue",REF],f.directory("1"),{"rc":0},"test"))

    def test_R6_rejects_reserved_workdir_chars_at_all_entries(self):
        unit="裁决:receipt:3.2#1"
        for entry in ("brief", "action", "cwd"):
            for char in (":", "*", "?", '"', "<", ">", "|"):
                with self.subTest(entry=entry,char=char):
                    f=self.fixture(); f.plan(["1"]); brief=f.brief(unit)
                    good=brief["workdir"]
                    bad=good.replace("裁决+receipt", "裁决"+char+"receipt", 1)
                    if entry=="brief":
                        f.set_workdir(brief,bad)
                        self.violation("I5",lambda:f.write(brief,["loop","brief","--action",f"open:{REF}:{unit}#1"],f.directory(role="调度")))
                    elif entry=="action":
                        action=f.action(unit,extra={"workdir":bad})
                        self.violation("I5",lambda:f.next(f.out([action])))
                    else:
                        rec=f.add("ruling",f"ruling:{unit}#1",unit,1,refs=[f"brief:{unit}#1"],outcome="超出授权")
                        self.violation("I5",lambda:f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{unit}#1"],bad))

    def test_R6_rejects_invalid_branch_names(self):
        branches=["loopwork/1-name-裁决:receipt-a1", "loopwork/a~b", "loopwork/a^b",
                  "loopwork/a?b", "loopwork/a*b", "loopwork/a[b", "loopwork/a\\b",
                  "loopwork/a b", "loopwork/a..b", "loopwork/a@{b", "loopwork/.hidden",
                  "loopwork/a.lock", "loopwork/a/", "loopwork/a//b"]
        for branch in branches:
            with self.subTest(branch=branch):
                f=self.fixture(); f.plan(["3.1"])
                self.violation("I5",lambda:f.next(f.out([f.action("3.1",extra={"branch":branch})])))
        f=self.fixture(); f.plan(["1"]); unit="裁决:认不出:a1b2c3d4"
        self.violation("I5",lambda:f.next(f.out([f.action(unit,extra={"branch":"loopwork/1-x-a1"})])))

    def test_R6_rejects_invalid_pid_and_logical_unit(self):
        for pid in ("bad:id","bad+id","bad/id",r"bad\id","bad*id","bad?id",'bad"id',"bad<id","bad>id","bad|id",""):
            with self.subTest(pid=pid):
                f=self.fixture(); f.plan(["4"]); f.brief("4")
                rec=f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
                self.assertIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
                self.violation("I5",lambda:f.write(rec,["loop","problem","--brief",f"{REF}:brief:4#1"],f.directory("4")))
        for unit in ("裁决+receipt+3.2#1","3/1",r"3\1","3.1:extra"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["1"])
                self.violation("I5",lambda:f.next(f.out([f.action(unit)])))

    def test_R6_windows_outside_root_and_traversal_rejected(self):
        home=r"C:\Users\Alice\.xxn-loop"
        for cwd in (r"D:\Users\Alice\.xxn-loop\roles\搭档",
                    r"C:\Users\Alice\outside\roles\搭档",
                    r"C:\Users\Alice\.xxn-loop\..\evil\roles\搭档",
                    r"C:\Users\Alice\.xxn-loop-other\roles\搭档"):
            with self.subTest(cwd=cwd):
                f=self.fixture(); rec=f.add("run","run:1",state="on")
                entries=checker._write_log_entries(f.home)
                check=lambda:check_after_write(f.data,home,OWNER,["loop","record","run","--issue",REF],cwd,
                                               {"rc":0,"record":dict(rec,issue=REF)},"test",write_log_entries=entries)
                self.violation("I5",check)

    def test_R6_windows_workdir_containment_and_drive_are_enforced(self):
        f=self.fixture(); f.plan(["4"]); brief=f.brief("3.修-B1")
        home=r"C:\Users\Alice\.xxn-loop"
        workdir=home+r"\work\o+repo-1\3.修-B1#1\o+repo"
        f.set_workdir(brief,workdir)
        rec=f.add("review","review:3.修-B1#1-r1","3.修-B1",1,by="修复",round=1,blocking=0,**{"pass":True})
        entries=checker._write_log_entries(f.home)
        for cwd in (r"D:\Users\Alice\.xxn-loop\work\o+repo-1\3.修-B1#1\o+repo\src",
                    workdir+r"\..\..\3.修-B1#1\other+repo\src",
                    workdir+r"\..\other+repo\src"):
            with self.subTest(cwd=cwd):
                self.violation("I5",lambda:check_after_write(
                    f.data,home,OWNER,["loop","record","review","--issue",REF],cwd,
                    {"rc":0,"record":dict(rec,issue=REF)},"test",write_log_entries=entries,
                ))

    def test_R6_posix_paths_remain_case_sensitive(self):
        f=self.fixture(); rec=f.add("run","run:1",state="on")
        if os.name!="nt":
            cwd=str(f.home).upper()+"/roles/搭档"
            with mock.patch.object(checker.sys,"platform","linux"):
                self.violation("I5",lambda:f.write(rec,["loop","record","run","--issue",REF],cwd))
        home="/srv/xxn-loop"
        good_cwd="/srv/xxn-loop/roles/搭档"
        bad_cwd="/SRV/XXN-LOOP/roles/搭档"
        entries=checker._write_log_entries(f.home)
        with mock.patch.object(checker,"_normalized_path",side_effect=lambda path,logical=False:("posix",os.fspath(path))):
            argv=["loop","record","run","--issue",REF]
            result={"rc":0,"record":dict(rec,issue=REF)}
            check_after_write(f.data,home,OWNER,argv,good_cwd,result,"test",write_log_entries=entries)
            self.violation("I5",lambda:check_after_write(
                f.data,home,OWNER,argv,bad_cwd,result,"test",write_log_entries=entries,
            ))

    def test_Checkup2_readonly_commands_bypass_write_checks(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        commands = (
            ("status", "--json"),
            ("--", "status", "--json"), ("--", "next"), ("--", "new", "--title", "t", "--help"),
            ("reconcile",), ("config", "show"), ("help",),
            ("design-check", "--file", "design.md"),
            ("design-convert", "--file", "design.md", "--source-link", "https://example.com/design"),
            ("design-split", "--file", "design.md", "--max-chars", "8000",
             "--detail-link", "https://example.com/design"),
            ("template", "design"), ("follow", "cursor", "--issue", f.ref),
            ("--help",), ("-h",), ("new", "--title", "title", "--help"),
            ("retro", "apply", "-h"),
            ("retro",), ("retro", "metrics"), ("retro", "validate", "--file", "retro.md"),
            ("retro", "redact", "--file", "retro.md"),
            ("retro", "apply", "--plan", "plan.json", "--approval=approval.json", "--dry-run"),
            ("patrol", "--issue", f.ref, "--dry-run"),
        )
        for command in commands:
            for prefix in (["loop"], self.CLI_PREFIX):
                for cwd in (f.home.parent, f.directory("1")):
                    for rc in (0, 3, 4):
                        with self.subTest(command=command, prefix=prefix, cwd=cwd, rc=rc):
                            check_after_write(f.data, f.home, OWNER, [*prefix, *command], cwd, {"rc": rc}, "test")

    def test_Checkup2_write_commands_still_require_an_authorized_cwd(self):
        f = self.fixture()
        commands = (
            ("new",), ("record", "run"), ("brief",), ("design",), ("receipt",),
            ("ruling",), ("reask",), ("ask-downgrade",), ("void",), ("stop",),
            ("merge",), ("close",), ("sync",), ("retro", "apply"), ("patrol",),
        )
        for command in commands:
            for rc in (0, 3, 4):
                with self.subTest(command=command, rc=rc):
                    argv = [*self.CLI_PREFIX, *command]
                    error = self.violation("I5", lambda: check_after_write(
                        f.data, f.home, OWNER, argv, f.home.parent, {"rc": rc}, "test"
                    ))
                    self.assertIn("实际工作目录", error.detail)

    def test_Checkup2_real_retro_apply_and_patrol_still_check_written_records(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        stopped = f.stopped("1")
        for command, role in ((("retro", "apply"), "搭档"), (("patrol",), "巡检")):
            for rc in (0, 3, 4):
                with self.subTest(command=command, rc=rc):
                    result = {"rc": rc, "written_records": [dict(stopped, issue=f.ref)]}
                    error = self.violation("I5", lambda: check_after_write(
                        f.data, f.home, OWNER, [*self.CLI_PREFIX, *command],
                        f.directory(role=role), result, "test"
                    ))
                    self.assertIn("不能写 stopped", error.detail)

    def test_Checkup2_help_and_dry_run_require_bare_flags(self):
        f = self.fixture()
        cases = (
            ("--", "--help"), ("--", "--help", "--help"), ("--", "--", "--help"), ("--",),
            ("--store", "--", "--help"),
            ("--config", "--help", "new"),
            ("--store", "-h", "new"),
            ("--host-terminate-cmd=--help", "sync"),
            ("new", "--title", "--help"),
            ("new", "--title", "-h"),
            ("design", "--file=--help"),
            ("sync", "--", "-h"),
            ("retro", "apply", "--plan", "--dry-run"),
            ("retro", "apply", "--out-dir=--dry-run"),
            ("retro", "apply", "--", "--dry-run"),
            ("patrol", "--evidence", "--dry-run"),
            ("patrol", "--evidence", "--", "--dry-run"),
            ("patrol", "--", "--dry-run"),
            ("patrol", "--dry-run=true"),
        )
        for args in cases:
            with self.subTest(args=args):
                error = self.violation("I5", lambda: check_after_write(
                    f.data, f.home, OWNER, ["loop", *args], f.home.parent, {"rc": 0}, "test"
                ))
                self.assertIn("实际工作目录", error.detail)

    def test_Checkup2_readonly_commands_still_reject_mutations(self):
        f = self.fixture()
        run = f.add("run", "run:1", state="on")
        cases = (
            (("config", "show"), {"written_records": [dict(run, issue=f.ref)]}),
            (("stop", "--help"), {"body_changed": True}),
            (("patrol", "--dry-run"), {"log_delta": [{"key": run["key"]}]}),
        )
        for command, mutation in cases:
            for rc in (0, 3, 4):
                with self.subTest(command=command, rc=rc):
                    error = self.violation("I5", lambda: check_after_write(
                        f.data, f.home, OWNER, [*self.CLI_PREFIX, *command], f.home.parent,
                        {"rc": rc, **mutation}, "test"
                    ))
                    self.assertIn("只读或失败命令", error.detail)

    def test_Checkup2_follow_send_dry_run_is_readonly(self):
        f = self.fixture()
        run = f.add("run", "run:on", state="on")
        mutations = (
            {"written_records": [dict(run, issue=f.ref)]},
            {"body_changed_issues": [f.ref]},
            {"log_delta": [{"key": run["key"]}]},
            {"git_changed": True},
        )
        for options in ([], ["--idempotency-key", "loop-retry"], ["--idempotency-key=loop-retry"]):
            with self.subTest(options=options):
                argv = ["loop", "follow", "send", *options, "--dry-run"]
                check_after_write(f.data, f.home, OWNER, argv, f.home.parent, {"rc": 0}, "test")
                for mutation in mutations:
                    error = self.violation("I5", lambda: check_after_write(
                        f.data, f.home, OWNER, argv, f.home.parent, {"rc": 0, **mutation}, "test"
                    ))
                    self.assertIn("只读或失败命令", error.detail)

    def test_Checkup2_follow_send_without_dry_run_requires_authorized_session(self):
        f = self.fixture()
        f.brief("跟进")
        cwd = f.directory("跟进")
        send = ["loop", "follow", "send", "--issue", f.ref]
        for options in ([], ["--idempotency-key", "loop-retry"], ["--idempotency-key", "--dry-run"]):
            with self.subTest(options=options):
                argv = [*send, *options]
                check_after_write(f.data, f.home, OWNER, argv, cwd, {"rc": 0}, "test")
                error = self.violation("I5", lambda: check_after_write(
                    f.data, f.home, OWNER, argv, f.home.parent, {"rc": 0}, "test"
                ))
                self.assertIn("群发送必须从跟进或搭档目录执行", error.detail)
        f.stopped("跟进")
        self.violation("I4", lambda: check_after_write(
            f.data, f.home, OWNER, [*send, "--idempotency-key", "loop-retry"], cwd, {"rc": 0}, "test"
        ))

    def test_Checkup2_prefixed_stop_checks_status_and_record_contracts(self):
        for prefix in (self.CLI_PREFIX, ["loop", "--"], [*self.CLI_PREFIX, "--"]):
            with self.subTest(prefix=prefix):
                f = self.fixture()
                f.plan(["1"])
                f.brief("1")
                f.host("1")
                cwd = f.directory(role="调度")
                argv = [*prefix, "stop", "--action", f"stop:{f.ref}:1#1"]
                self.violation("I4", lambda: check_after_write(
                    f.data, f.home, OWNER, argv, cwd, {"rc": 0, "status": "已失效"}, "test"
                ))
                f.write(f.stop_fail("1"), argv, cwd)
                f.host("1", state="exited")
                f.write(f.stopped("1"), argv, cwd)

    def test_Checkup2_prefixed_record_confirm_checks_batch_and_replay(self):
        f = self.fixture()
        f.plan(["4"])
        problem = f.add("problem", "problem:UAT-1:1", by="搭档", pid="UAT-1", triage="修", state="待修")
        confirm = f.add("confirm", "confirm:ask:验收:4#1", "4", 1, decision="拒绝")
        cwd = f.directory(role="搭档")
        result = {"rc": 0, "written_records": [dict(rec, issue=f.ref) for rec in (problem, confirm)]}
        commands = (
            [*self.CLI_PREFIX, "record", "--issue", f.ref, "confirm"],
            ["loop", "--", "record", "confirm", "--issue", f.ref],
            [str(f.home / "bin" / "loop"), "--", "record", "confirm", "--issue", f.ref],
        )
        for command in commands:
            with self.subTest(command=command):
                argv = [*command, "--file", "answer.json"]
                error = self.violation("I5", lambda: check_after_write(
                    f.data, f.home, OWNER, argv, cwd, {**result, "status": "已存在"}, "test"
                ))
                self.assertIn("重放已有确认", error.detail)
                check_after_write(f.data, f.home, OWNER, argv, cwd, result, "test")

    def test_Checkup2_prefixed_record_follow_checks_unit_permission(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("跟进")
        cwd = f.directory("跟进")
        for rc in (0, 3, 4):
            with self.subTest(rc=rc):
                argv = [*self.CLI_PREFIX, "record", "follow", "--issue", f.ref]
                check_after_write(f.data, f.home, OWNER, argv, cwd, {"rc": rc}, "test")
                argv = [*self.CLI_PREFIX, "record", "problem", "--issue", f.ref]
                error = self.violation("I5", lambda: check_after_write(
                    f.data, f.home, OWNER, argv, cwd, {"rc": rc}, "test"
                ))
                self.assertIn("跟进 会话不能执行该写命令: record", error.detail)


class LegalTrajectories(unittest.TestCase):
    def fixture(self): return Fixture(self)

    def test_R6_release_after_stop_still_allows_scheduler_confirmation_ask(self):
        f=self.fixture(); f.plan(["3.1"],limit=3)
        f.brief("3.1")
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
        f.receipt("3.1",status="卡住",stop=True,delivery_pr={"pr":"PR 1","head":"a1b2c3d4"})
        unit="裁决:"+review["key"]; f.brief(unit)
        f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="超出授权")
        f.stopped(unit)
        decision=f.add("ask",f"ask:待您裁决:{unit}#1",unit,1,by="调度",
                       refs=[f"brief:{unit}#1"],topic="待您裁决",
                       options=["返工","放行","改计划","收尾（暂停）","收尾（放弃）"])
        f.add("confirm","confirm:"+decision["key"],unit,1,refs=[decision["key"]],choice="放行")
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":"a1b2c3d4"}
        token=hashlib.sha256(b"PR 1").hexdigest()[:8]
        ask=f.add("ask",f"ask:合并进基线:3.1#1:{token}:a1b2c3d4","3.1",1,
                  topic="合并进基线",pr="PR 1",head="a1b2c3d4",refs=[decision["key"]])
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertFalse(state.corrupt)
        self.assertIsNotNone(state.record(ask["key"]))
        f.write(ask,["loop","record","ask","--action",f"ask:{REF}:{ask['key']}"],f.directory(role="调度"))
        f.next(f.out(waiting=[f.wait(ask["key"],"用户","3.1")],idle=True,patrol=False))

    def test_R6_other_roles_can_write_after_attempt_stops(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.stopped("3.1")
        cases=[
            ("ask","调度",{"topic":"改计划"},["loop","record","ask","--issue",REF],"调度"),
            ("confirm","偏好",{"decision":"同意"},["loop","confirm","--issue",REF],"调度"),
            ("confirm","用户",{"decision":"同意"},["loop","confirm","--issue",REF],"搭档"),
            ("confirm","模拟用户",{"decision":"同意"},["loop","confirm","--issue",REF],"搭档"),
            ("merge","调度",{"unit":"3.1","reason":"冲突"},["loop","merge","--issue",REF],"调度"),
            ("bell","调度",{"to":"搭档","for":"notice"},["loop","record","bell","--issue",REF],"调度"),
            ("patrol","巡检",{"finding":"其他","target":"brief:3.1#1"},["loop","patrol","--issue",REF],"巡检"),
            ("void","搭档",{"comment":999,"reason":"纠错"},["loop","void","--issue",REF],"搭档"),
        ]
        for index,(kind,by,fields,argv,role) in enumerate(cases):
            with self.subTest(kind=kind,by=by):
                rec=f.add(kind,f"{kind}:after:{index}","3.1",1,by=by,**fields)
                self.assertNotIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
                if kind=="ask": argv=["loop","record","ask","--action",f"ask:{REF}:{rec['key']}"]
                f.write(rec,argv,f.directory(role=role))

    def test_R6_encoded_ruling_directories_and_valid_problem_id(self):
        for unit,encoded in [("裁决:receipt:3.2#1","裁决+receipt+3.2#1#1"),
                             ("裁决:认不出:a1b2c3d4","裁决+认不出+a1b2c3d4#1")]:
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["1"]); brief=f.brief(unit)
                self.assertEqual(Path(brief["workdir"]).parent.name,encoded)
                f.write(brief,["loop","brief","--action",f"open:{REF}:{unit}#1"],f.directory(role="调度"))
                rec=f.add("ruling",f"ruling:{unit}#1",unit,1,refs=[f"brief:{unit}#1"],outcome="超出授权")
                f.write(rec,["loop","ruling","--brief",f"{REF}:brief:{unit}#1"],f.directory(unit))
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        rec=f.add("problem","problem:A-b_1.2:1","4",1,pid="A-b_1.2",triage="修",state="待修")
        receipt=f.receipt("4",result="有问题")
        check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{REF}:brief:4#1"],f.directory("4"),
                          {"rc":0,"written_records":[dict(rec,issue=REF),dict(receipt,issue=REF)]},"test")

    def test_R6_valid_delivery_branch_and_branchless_open(self):
        for branch in ("loopwork/o+repo-1-3.1-r1", "", None):
            with self.subTest(branch=branch):
                f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",version=1,missing=[])
                f.confirm("确认开工","3.1")
                extra={} if branch is None else {"branch":branch}
                extra["workdir"]=str(f.directory("3.1"))
                f.next(f.out([f.action("3.1",extra=extra)]))

    def test_R6_non_delivery_sessions_can_open_without_branch(self):
        for unit in ("裁决:认不出:a1b2c3d4","跟进","6"):
            for branch in ("",None):
                with self.subTest(unit=unit,branch=branch):
                    f=self.fixture(); f.plan(["1"])
                    extra={"workdir":str(f.directory(unit))}
                    if branch is not None: extra["branch"]=branch
                    f.next(f.out([f.action(unit,extra=extra)]))

    def test_R6_windows_and_logical_root_spellings(self):
        cases=[
            (r"C:\Users\Alice\.xxn-loop",r"c:\users\alice\.xxn-loop\roles\搭档"),
            ("D:/loop",r"d:\loop\roles\搭档"),
            (r"\\?\C:\Users\Alice\.xxn-loop",r"c:\users\alice\.xxn-loop\roles\搭档"),
            (r"C:\Users\Alice\.xxn-loop",r"\\?\c:\users\alice\.xxn-loop\roles\搭档"),
            (r"\\server\share\loop",r"\\SERVER\SHARE\LOOP\roles\搭档"),
            (r"\\?\UNC\server\share\loop",r"\\SERVER\SHARE\LOOP\roles\搭档"),
            (r"%USERPROFILE%\.xxn-loop",r"~/.xxn-loop/roles/搭档"),
            ("~/.xxn-loop",r"%USERPROFILE%/.xxn-loop/roles/搭档"),
            (r"%USERPROFILE%/.xxn-loop",r"%userprofile%\.xxn-loop\roles\搭档"),
        ]
        for home,cwd in cases:
            with self.subTest(home=home,cwd=cwd):
                f=self.fixture(); rec=f.add("run","run:1",state="on")
                check_after_write(f.data,home,OWNER,["loop","record","run","--issue",REF],cwd,
                                  {"rc":0,"record":dict(rec,issue=REF)},"test",
                                  write_log_entries=checker._write_log_entries(f.home))

    def test_R6_windows_workdir_case_and_normalization(self):
        f=self.fixture(); f.plan(["4"]); brief=f.brief("3.修-B1")
        home=r"C:\Users\Alice\.xxn-loop"
        workdir=r"\\?\C:\Users\Alice\.xxn-loop\work\O+Repo-1\3.修-B1#1\O+Repo"
        f.set_workdir(brief,workdir)
        rec=f.add("review","review:3.修-B1#1-r1","3.修-B1",1,by="修复",round=1,blocking=0,**{"pass":True})
        receipt=f.receipt("3.修-B1",fixes={"P1":"修好"})
        cwd=r"c:\users\alice\.xxn-loop\work\o+repo-1\3.修-b1#1\o+repo\src\..\src"
        check_after_write(f.data,home,OWNER,["loop","receipt","--brief",f"{REF}:brief:3.修-B1#1"],cwd,
                          {"rc":0,"written_records":[dict(rec,issue=REF),dict(receipt,issue=REF)]},"test",
                          write_log_entries=checker._write_log_entries(f.home))

    def test_R4_N6_historical_auto_confirmation_not_reinterpreted(self):
        f=self.fixture(); f.plan(["3.1","3.2"],confirm={"合并进基线":"关"})
        f.brief("3.1"); f.receipt("3.1",stop=True); f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.plan(["3.1","3.2"],2,confirm={"合并进基线":"开"})
        f.next(f.out([f.action("3.2")]))

    def test_R4_legacy_bell_does_not_invalidate_receipt(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.bell("1"); f.receipt("1",stop=True); f.confirm("承接","1")
        f.next(f.out([f.action("2")]))

    def test_R4_stop_action_is_valid_intermediate_step(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1")
        f.next(f.out([f.stop_action("1")]))

    def test_R4_stopped_old_attempt_then_open_new(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1"); f.stopped("1")
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})]))

    def test_R5_scheduler_records_stopped_after_host_exits(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1",state="exited"); rec=f.stopped("1")
        f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度"))

    def test_R5_host_sessions_are_scoped_to_issue(self):
        first=Fixture(self,"o/first"); second=Fixture(self,"o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.host("1"); second.plan(["1"])
        second.next(second.out([second.action("1")]))

    def test_R5_delivered_session_blocks_until_stopped(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.receipt("1"); f.confirm("承接","1"); f.host("1")
        with self.assertRaises(CheckerViolation) as caught: f.next(f.out([f.action("2")]))
        self.assertEqual(caught.exception.code,"I8")
        f.host("1",state="exited"); f.stopped("1")
        f.next(f.out([f.action("2")]))

    def test_R5_stop_action_accepts_fully_qualified_alternative(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联")
        action=f.stop_action("1"); action["fq_brief_key"]=action.pop("brief_key")
        f.next(f.out([action]))

    def test_R5_lost_already_exited_still_requires_stopped(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1",state="exited"); f.patrol("1",finding="失联")
        f.next(f.out([f.stop_action("1")]))

    def test_R5_stop_fail_waits_then_void_reenables_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1"); f.patrol("1",finding="失联"); bell=f.stop_fail("1")
        failed_id=f.i
        f.next(f.out(waiting=[f.wait(bell["key"],"搭档"),f.wait("brief:1#1","会话")]))
        f.host("1",state="exited"); f.add("void",f"void:{failed_id}",comment=failed_id,reason="已修复")
        f.next(f.out([f.stop_action("1")]))
        rec=f.stopped("1"); f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度"))
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})]))

    def test_R5_failed_stop_writes_partner_bell(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1"); rec=f.stop_fail("1")
        f.write(rec,["loop","stop","--action",f"stop:{REF}:1#1"],f.directory(role="调度"))

    def test_R5_close_marks_follow_stopped_before_ending_session(self):
        f=self.fixture(); f.plan(["1"]); f.add("follow","follow:开始:1",action="开始"); f.brief("跟进"); f.add("close","close:1",result="暂停")
        mark=f.action("跟进","收尾步骤",{"key":f"follow:{REF}:停","step":"记跟进停"})
        f.next(f.out([mark]))
        f.add("follow","follow:停:2",by="调度",action="停")
        f.next(f.out([f.stop_action("跟进")]))

    def test_R5_first_loss_reopens_after_stopped(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); f.stopped("1")
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})]))

    def test_R5_second_consecutive_loss_opens_its_ruling(self):
        f=self.fixture(); f.plan(["1"])
        for attempt in (1,2):
            f.brief("1",attempt); loss=f.patrol("1",attempt,finding="失联"); f.stopped("1",attempt)
        f.next(f.out([f.action("裁决:"+loss["key"])]))

    def test_R5_follow_ruling_waits_for_existing_main_session(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        for attempt in (1,2):
            f.brief("跟进",attempt); loss=f.patrol("跟进",attempt,finding="失联"); f.stopped("跟进",attempt)
        f.next(f.out(waiting=[f.wait("brief:1#1","会话")]))
        f.receipt("1",stop=True)
        f.next(f.out([f.action("裁决:"+loss["key"])]))

    def test_R5_normal_renewal_between_losses_resets_count(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); f.stopped("1")
        f.brief("1",2); f.patrol("1",2,finding="上下文过长"); f.stopped("1",2)
        f.brief("1",3); f.patrol("1",3,finding="失联"); f.stopped("1",3)
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#4","attempt":4})]))

    def test_R5_redo_resets_loss_count(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="失联"); f.stopped("1")
        f.plan(["1"],2,redo=["1"]); f.brief("1",2); f.patrol("1",2,finding="失联"); f.stopped("1",2)
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#3","attempt":3})]))

    def test_R5_intervening_unit_ruling_resets_loss_count(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); first=f.patrol("1",finding="失联"); f.stopped("1")
        unit="裁决:"+first["key"]; f.brief(unit); f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="返工")
        f.stopped(unit)
        f.brief("1",2); f.patrol("1",2,finding="失联"); f.stopped("1",2)
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#3","attempt":3})]))

    def test_R5_ruling_second_loss_rings_and_waits_partner(self):
        f=self.fixture(); f.plan(["1"]); unit="裁决:认不出:x"
        for attempt in (1,2):
            f.brief(unit,attempt); loss=f.patrol(unit,attempt,finding="失联"); f.stopped(unit,attempt)
        key=f"ruling-lost:{REF}:{loss['key']}"
        f.next(f.out([f.action(unit,"记门铃并敲门铃",{"key":key})]))
        f.add("bell","bell:"+key,unit,2,to="搭档",**{"for":key})
        f.next(f.out(waiting=[f.wait("bell:"+key,"搭档",unit)],idle=True,patrol=False))

    def test_R5_run_off_allows_stop_and_wait_without_reopening(self):
        for unit,why in [("1","失联"),("1","上下文过长"),("跟进","停")]:
            with self.subTest(unit=unit,why=why):
                f=self.fixture(); f.plan(["1"]); f.add("run","run:1",state="off"); f.brief(unit)
                if why=="停": f.add("follow","follow:停:1",action="停")
                else: f.patrol(unit,finding=why)
                f.next(f.out([f.stop_action(unit)])); f.stopped(unit)
                f.next(f.out(waiting=[f.wait("run:1","搭档")],idle=True,patrol=False))

    def test_R4_lost_ruling_for_removed_stage_is_obsolete(self):
        f=self.fixture(); f.plan(["1","4"]); f.brief("1"); f.receipt("1",status="卡住",reason="争议",stop=True)
        ru="裁决:receipt:1#1"; f.brief(ru); f.patrol(ru,finding="失联"); f.stopped(ru)
        f.plan(["4"],2); f.next(f.out([f.action("4")]))

    def test_R5_receipt_after_lost_report_does_not_advance(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.patrol("1",finding="失联")
        f.receipt("1")
        f.next(f.out([f.stop_action("1")]))
        f.stopped("1")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for("1",1).late_delivery)
        f.next(f.out([f.action("1",extra={"key":f"open:{REF}:1#2","attempt":2})]))

    def test_R4_follow_can_run_with_one_main(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.brief("跟进")
        f.next(f.out(waiting=[f.wait("brief:1#1","会话"),f.wait("brief:跟进#1","会话","跟进")]))

    def test_R4_all_batch_problems_fixed_then_retest(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修",baseline="old")
        f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=["P1"])
        f.receipt("3.修-B1",fixes={"P1":"修好"},stop=True); f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1")
        f.merged("3.修-B1"); f.next(f.out([f.action("4")]))

    def test_R4_realpath_symlink_role(self):
        f=self.fixture(); p=f.directory(role="搭档"); link=f.home.parent/"home-link"; link.symlink_to(f.home,target_is_directory=True)
        rec=f.add("run","run:1",state="on")
        check_after_write(f.data,link,OWNER,["loop","record","run","--issue",REF],p,{"rc":0,"record":dict(rec,issue=REF)},"test")

    def test_R4_problem_options_exact_for_record_ask(self):
        f=Fixture(self); f.plan(["4"]); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="有争议",state="待修",baseline="s")
        f.receipt("4",result="有问题",stop=True)
        ru="裁决:problem:P1:1"; f.brief(ru)
        f.add("ruling",f"ruling:{ru}#1",ru,1,outcome="超出授权"); f.stopped(ru)
        r=f.add("ask",f"ask:待您裁决:{ru}#1",ru,1,by="调度",refs=[f"brief:{ru}#1"],topic="待您裁决",
                options=["修","不修","回需求规划","收尾（暂停）","收尾（放弃）"])
        f.write(r,["loop","record","ask","--action",f"ask:{REF}:{r['key']}"],f.directory(role="调度"))

    def test_R4_changed_head_then_new_confirmation(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1")
        f.receipt("3.1",stop=True,delivery_pr={"pr":"PR 1","head":"old"})
        f.confirm("合并进基线","3.1",by="偏好",head="old")
        f.add("confirm","confirm:自动:合并进基线:3.1#1:new","3.1",1,by="偏好",decision="同意",pr="PR 1",head="new")
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","state":"open","merged":False,"head":"new"}
        a=f.action("3.1","合进基线",{"key":f"merge:{REF}:3.1#1"})
        with self.assertRaises(CheckerViolation) as caught:
            f.next(f.out([a]))
        self.assertEqual(caught.exception.code,"I2")
        f.brief("3.1",2); f.receipt("3.1",2,stop=True,delivery_pr={"pr":"PR 1","head":"new"})
        f.confirm("合并进基线","3.1",2,by="偏好",head="new")
        f.issue["prs"]["3.1#2"]={"pr":"PR 1","state":"open","merged":False,"head":"new"}
        a2=f.action("3.1","合进基线",{"key":f"merge:{REF}:3.1#2","attempt":2})
        f.next(f.out([a2]))

    def test_R4_merge_success_checked_against_platform(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1")
        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass","integration":"pass"}
        cmd=["loop","merge","--action",f"merge:{REF}:3.1#1"]
        check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":True},"test")

    def test_R4_multirepo_directory_listed_in_brief(self):
        f=self.fixture(); f.plan(["1"]); brief=f.brief("1")
        secondary=f.home/"work"/"o+repo-1"/"1#1"/"team+sub+frontend"; secondary.mkdir(parents=True)
        brief["workdir"]={"o/repo":brief["workdir"],"team/sub/frontend":str(secondary)}
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(brief,ensure_ascii=False)+" -->"
        rec=f.receipt("1")
        f.write(rec,["loop","receipt","--brief",f"{REF}:brief:1#1"],secondary)

    def test_R4_rejected_write_is_not_violation(self):
        f=self.fixture()
        check_after_write(f.data,f.home,OWNER,["loop","--cwd","/fake"],"/outside",{"rc":1,"record":{}},"test")

    def test_R4_ignored_loop_cwd_is_not_a_violation(self):
        f=self.fixture(); rec=f.add("run","run:1",state="on")
        f.write(rec,["loop","record","run","--issue",REF],f.directory(role="搭档"),{"env":{"LOOP_CWD":"/ignored"}})

    def test_R4_ended_issue_is_allowed_empty(self):
        f=self.fixture(); f.add("close","close:1",result="暂停"); f.issue["state"]="closed"; f.issue["labels"].append("loop:已结束")
        f.next(f.out(idle=True,patrol=False))

    def test_R1_A4a_waiting_for_user_can_stop_patrol(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",stop=True)
        f.add("ask","ask:承接:1#1","1",1,topic="承接")
        f.next(f.out(waiting=[f.wait("ask:承接:1#1","用户")],idle=True,patrol=False))


class R5Contract(unittest.TestCase):
    """R5 examples are independent of the prototype and inject only forge snapshots."""

    def fixture(self, repo="o/repo", *, home=None):
        return Fixture(self,repo,home=home)

    def bad(self, code, call):
        with self.assertRaises(CheckerViolation) as caught: call()
        self.assertEqual(caught.exception.code,code,str(caught.exception))

    def batch(self,f,unit,components,receipt,attempt=1):
        records=[dict(x,issue=f.ref) for x in [*components,receipt]]
        check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{f.ref}:brief:{unit}#{attempt}"],
                          f.directory(unit,attempt),{"rc":0,"written_records":records},"test")

    def test_S1_legal_receipt_batches_for_all_work_units(self):
        for unit in ("1","2","3.1","3.修-B1","4"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["4"] if unit.startswith("3.修") else [unit]); f.brief(unit)
                if unit in {"1","2"}:
                    component=f.add("design","design:v1",unit,1,by="阶段",refs=[f"brief:{unit}#1"],hash="h",missing=[])
                    receipt=f.add("receipt",f"receipt:{unit}#1",unit,1,refs=[f"brief:{unit}#1",component["key"]],status="完成",checks=[{"id":"C1","ok":True,"evidence":"已核对设计"}])
                elif unit=="4":
                    component=f.add("problem","problem:BUG-1:1",unit,1,refs=[f"brief:{unit}#1"],pid="BUG-1",triage="修",state="待修")
                    receipt=f.receipt(unit,result="有问题")
                else:
                    role="修复" if unit.startswith("3.修") else "阶段"
                    component=f.add("review",f"review:{unit}#1-r1",unit,1,by=role,refs=[f"brief:{unit}#1"],round=1,blocking=0,**{"pass":True})
                    receipt=f.receipt(unit,**({"fixes":{"P1":"修好"}} if role=="修复" else {}))
                self.batch(f,unit,[component],receipt)
                self.assertFalse(_Issue(f.ref,f.issue,OWNER).corrupt)

    def test_S1_reject_direct_work_commands_and_ruling_ask(self):
        for unit,command in [("1","design"),("4","problem"),("3.1","ask"),("3.1","review"),("裁决:认不出:x","ask")]:
            with self.subTest(unit=unit,command=command):
                f=self.fixture(); f.plan(["1"]); f.brief(unit)
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,["loop","record",command,"--issue",f.ref],f.directory(unit),{"rc":0},"test"))

    def test_S1_partner_problem_and_downgrade_ask(self):
        f=self.fixture(); f.plan(["4"])
        p=f.add("problem","problem:UAT-1:1",by="搭档",pid="UAT-1",triage="修",state="待修")
        f.write(p,["loop","record","problem","--issue",f.ref])
        ask=f.add("ask","ask:降档:直行:1",by="搭档",topic="降档",options=["同意降档","维持原档位"])
        f.write(ask,["loop","ask-downgrade","--issue",f.ref])
        bad=f.add("problem","problem:UAT-2:1",by="搭档",pid="UAT-2",triage="不修",state="关闭")
        self.assertIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
        self.bad("I5",lambda:f.write(bad,["loop","record","problem","--issue",f.ref]))

    def test_S1_partner_rejected_confirmation_can_write_problem_batch(self):
        for author in ("用户","模拟用户"):
            for count in (1,3):
                with self.subTest(author=author,count=count):
                    f=self.fixture(); f.plan(["4"])
                    problems=[f.add("problem",f"problem:UAT-{i}:1",by="搭档",pid=f"UAT-{i}",triage="修",state="待修")
                              for i in range(1,count+1)]
                    confirm=f.add("confirm","confirm:ask:验收:4#1","4",1,by=author,decision="拒绝")
                    records=[dict(x,issue=f.ref) for x in [*problems,confirm]]
                    check_after_write(f.data,f.home,OWNER,["loop","record","confirm","--issue",f.ref,"--file","answer.json"],
                                      f.directory(role="搭档"),{"rc":0,"written_records":records},"test")

    def test_S1_partner_confirmation_problem_batch_rejects_wrong_contract(self):
        cases=("agree","missing-decision","wrong-author","automatic","wrong-order","missing-confirm",
               "extra-record","wrong-triage","wrong-state","wrong-problem-author","action","action-equals","other-role")
        for case in cases:
            with self.subTest(case=case):
                f=self.fixture(); f.plan(["4"])
                problem=f.add("problem","problem:UAT-1:1","4",1,
                              by="阶段" if case=="wrong-problem-author" else "搭档",pid="UAT-1",
                              triage="不修" if case=="wrong-triage" else "修",
                              state="关闭" if case=="wrong-state" else "待修")
                fields={} if case=="missing-decision" else {"decision":"同意" if case=="agree" else "拒绝"}
                author="搭档" if case=="wrong-author" else "偏好" if case=="automatic" else "用户"
                confirm=f.add("confirm","confirm:ask:验收:4#1","4",1,by=author,**fields)
                records=[problem,confirm]
                if case=="wrong-order": records.reverse()
                if case=="missing-confirm": records=[problem]
                if case=="extra-record":
                    records.insert(1,f.add("run","run:extra",state="on"))
                args=["loop","record","confirm","--issue",f.ref,"--file","answer.json"]
                if case=="action": args.extend(["--action",f"confirm:{f.ref}:x"])
                if case=="action-equals": args.append(f"--action=confirm:{f.ref}:x")
                role="调度" if case=="other-role" else "搭档"
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,args,f.directory(role=role),
                         {"rc":0,"written_records":[dict(x,issue=f.ref) for x in records]},"test"))

    def test_H1_freezes_receipt_ruling_and_follow_after_stop(self):
        for unit in ("1","裁决:认不出:x"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["1"]); f.brief(unit)
                if unit=="1": f.receipt(unit); cmd="receipt"
                else: f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="超出授权"); cmd="ruling"
                self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,["loop",cmd,"--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit),{"rc":0},"test"))
        f=self.fixture(); f.plan(["1"]); f.brief("跟进")
        for n,action in enumerate(("摘要","新承诺"),1):
            r=f.add("follow",f"follow:{n}","跟进",1,by="跟进",action=action)
            f.write(r,["loop","record","follow","--issue",f.ref],f.directory("跟进"))
        f.stopped("跟进")
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,["loop","record","follow","--issue",f.ref],f.directory("跟进"),{"rc":0},"test"))

    def test_H1_injected_orphan_and_post_delivery_are_bad(self):
        for kind in ("design","review","problem"):
            with self.subTest(kind=kind):
                f=self.fixture(); unit={"design":"1","review":"3.1","problem":"4"}[kind]
                f.plan([unit]); f.brief(unit)
                fields={"hash":"x"} if kind=="design" else {"round":1,"pass":True,"blocking":0} if kind=="review" else {"pid":"P1","triage":"修","state":"待修"}
                f.add(kind,f"{kind}:orphan",unit,1,by="阶段",**fields)
                self.assertTrue(_Issue(f.ref,f.issue,OWNER).corrupt)
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).corrupt)
        f=self.fixture(); unit="裁决:认不出:x"; f.plan(["1"]); f.brief(unit)
        f.add("ask",f"ask:待您裁决:{unit}#1",unit,1,by="裁决",topic="待您裁决")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).corrupt)

    def test_H2_delivery_requires_stop_and_H5_host_does_not_exit(self):
        f=self.fixture(); f.plan(["1","2"]); f.brief("1"); f.host("1"); r=f.receipt("1")
        f.write(r,["loop","receipt","--brief",f"{f.ref}:brief:1#1"],f.directory("1"))
        f.next(f.out([f.stop_action("1")]))
        self.bad("I8",lambda:f.next(f.out([f.action("2")])))
        self.bad("I4",lambda:f.next(f.out([f.action("1","记待您确认并敲搭档",{"key":f"ask:{f.ref}:x"})])))
        f.data["sessions"][f"{f.ref}:brief:1#1"]={"state":"exited","exit_reason":"delivered"}
        self.bad("I4",lambda:f.write(r,["loop","receipt","--brief",f"{f.ref}:brief:1#1"],f.directory("1")))

    def test_H3_empty_or_exited_host_requires_patrol(self):
        for host in ({}, {f"{REF}:brief:1#1":{"state":"exited"}}):
            with self.subTest(host=host):
                f=self.fixture(); f.plan(["1"]); f.brief("1"); f.data["sessions"]=host
                self.bad("I1",lambda:f.next(f.out(waiting=[f.wait("brief:1#1","会话")])))
                f.next(f.out(waiting=[f.wait("brief:1#1","巡检")],patrol=True,idle=False))
                self.bad("I1",lambda:f.next(f.out(waiting=[f.wait("brief:1#1","巡检")],patrol=False,idle=False)))

    def test_H4_each_stop_trigger_makes_delivery_late(self):
        for cause in ("上下文过长","失联","二次偏离","stop-fail","redo","删阶段","close"):
            with self.subTest(cause=cause):
                f=self.fixture(); f.plan(["1","2"]); f.brief("1")
                if cause in {"上下文过长","失联"}: f.patrol("1",finding=cause)
                elif cause=="二次偏离": f.patrol("1",finding="偏离"); f.patrol("1",finding="轮数过多",n=2)
                elif cause=="stop-fail": f.stop_fail("1")
                elif cause=="redo": f.plan(["1","2"],2,redo=["1"])
                elif cause=="删阶段": f.plan(["2"],2)
                else: f.add("close","close:1",result="暂停")
                f.receipt("1")
                state=_Issue(f.ref,f.issue,OWNER); session=state.session_for("1",1)
                self.assertTrue(session.late_delivery)
                self.assertIsNone(checker._completion_evidence(state,session))

    def test_H4_two_deviations_cannot_skip_ruling(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        f.patrol("1",finding="偏离"); second=f.patrol("1",finding="偏离",n=2); f.receipt("1"); f.stopped("1")
        self.bad("I4",lambda:f.next(f.out([f.action("1",extra={"key":f"open:{f.ref}:1#2","attempt":2})])))
        f.next(f.out([f.action("裁决:"+second["key"])]))

    def test_S2_reconciliation_and_host_contradictions_stop_advancement(self):
        for cause in ("patrol","bell","orphan","stopped-running","external","bad"):
            with self.subTest(cause=cause):
                f=self.fixture(); f.plan(["1"])
                if cause=="patrol": f.add("patrol","patrol:mismatch",finding="对账不符",target="issue")
                elif cause=="bell": f.add("bell",f"bell:reconcile-mismatch:{f.ref}:x",to="搭档")
                elif cause=="orphan": f.host("1")
                elif cause=="stopped-running": f.brief("1"); f.stopped("1"); f.host("1")
                elif cause=="external": f.issue["state"]="closed"
                else: f.i+=1; f.issue["comments"].append({"id":f.i,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
                with self.assertRaises(CheckerViolation): f.next(f.out([f.action("1")]))

    def test_S2_run_off_does_not_hide_forced_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="偏离"); f.patrol("1",finding="偏离",n=2)
        f.add("run","run:off",state="off")
        f.next(f.out([f.stop_action("1")]))
        self.bad("I4",lambda:f.next(f.out([f.action("1","记门铃并敲门铃",{"key":f"patrol-warn:{f.ref}:1#1"})])))

    def test_R1_close_complete_requires_and_accepts_D1(self):
        f=self.fixture(); f.plan(["4"]); r=f.add("close","close:1",result="完成")
        self.bad("I2",lambda:f.write(r,["loop","close","--issue",f.ref]))
        g=self.fixture(); g.data["sessions"]={}; g.plan(["4"]); g.brief("4"); g.receipt("4",result="通过",stop=True)
        r=g.add("close","close:1",result="完成")
        g.write(r,["loop","close","--issue",g.ref])

    def test_C1_ended_label_checks_close_state_and_retro(self):
        for cause in ("no-close","open","unfinished","retro"):
            with self.subTest(cause=cause):
                f=self.fixture(); f.issue["labels"].append("loop:已结束"); f.issue["state"]="closed"
                if cause!="no-close": f.add("close","close:1",result="完成" if cause=="unfinished" else "暂停")
                if cause=="open": f.issue["state"]="open"
                if cause=="retro": f.add("plan","plan:v1",stages=[{"id":"4"}],retro="开")
                with self.assertRaises(CheckerViolation): f.next(f.out(idle=True,patrol=False))
        f=self.fixture(); f.issue["labels"].append("loop:已结束"); f.issue["state"]="closed"; f.add("close","close:1",result="暂停")
        f.next(f.out(idle=True,patrol=False))

    def test_C1_user_cannot_wait_for_answered_or_obsolete_ask(self):
        f=self.fixture(); f.plan(["1"]); ask=f.add("ask","ask:问题:1#1","1",1,topic="问题",options=["同意"])
        f.add("confirm","confirm:"+ask["key"],"1",1,refs=[ask["key"]],choice="同意")
        self.bad("I1",lambda:f.next(f.out(waiting=[f.wait(ask["key"],"用户")],idle=True,patrol=False)))
        g=self.fixture(); g.plan(["1"]); ask=g.add("ask","ask:问题:1#1","1",1,topic="问题")
        g.next(g.out(waiting=[g.wait(ask["key"],"用户")],idle=True,patrol=False))

    def test_R2_plan_effectiveness_depends_on_actual_answer_and_stage_order(self):
        for choice in ("改计划","按裁决改计划"):
            with self.subTest(choice=choice):
                f=self.fixture(); f.plan(["1"]); a=f.add("ask","ask:改计划:x",topic="改计划",options=[choice])
                f.add("confirm","confirm:"+a["key"],refs=[a["key"]],choice=choice)
                f.plan(["2","4"],2,refs=[a["key"]])
                self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan()["key"],"plan:v2")
        for stages,redo,valid in [(["2","4"],["2","4"],True),(["4"],["2","4"],False),(["4","2"],["2","4"],False),(["2","4"],["2"],False)]:
            with self.subTest(stages=stages,redo=redo):
                f=self.fixture(); f.plan(["1"]); a=f.add("ask","ask:待您裁决:x",topic="待您裁决",options=["回需求规划"])
                f.add("confirm","confirm:"+a["key"],refs=[a["key"]],choice="回需求规划")
                r=f.plan(stages,2,redo=redo,refs=[a["key"]])
                self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan()["key"],"plan:v2" if valid else "plan:v1")
                if valid: f.write(r,["loop","record","plan","--issue",f.ref])
                else: self.bad("PLAN",lambda:f.write(r,["loop","record","plan","--issue",f.ref]))

    def test_R3_review_limit_is_historical_and_permanent(self):
        for round_no,passed in ((1,False),(2,True)):
            with self.subTest(round=round_no):
                f=self.fixture(); f.plan(["3.1"],limit=1); f.brief("3.1")
                if round_no==2: f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
                f.add("review",f"review:3.1#1-r{round_no}","3.1",1,round=round_no,blocking=0 if passed else 1,**{"pass":passed})
                f.receipt("3.1",status="卡住",stop=True); f.plan(["3.1"],2,limit=5)
                state=_Issue(f.ref,f.issue,OWNER)
                self.assertIsNotNone(checker._review_locked(state,"3.1",1))
                unit="裁决:receipt:3.1#1"; f.brief(unit)
                r=f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="放行")
                self.bad("I3",lambda:f.write(r,["loop","ruling","--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit)))

    def test_R4_retest_uses_entire_ledger(self):
        for result,should_pass in (("通过",False),("有问题",True)):
            with self.subTest(result=result):
                f=self.fixture(); f.plan(["4"]); f.brief("4")
                f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修")
                f.receipt("4",result="有问题",stop=True); f.brief("4",2)
                r=f.receipt("4",2,result=result)
                cmd=["loop","receipt","--brief",f"{f.ref}:brief:4#2"]
                if should_pass: f.write(r,cmd,f.directory("4",2))
                else: self.bad("I7",lambda:f.write(r,cmd,f.directory("4",2)))

    def test_R4_batch_must_contain_every_eligible_problem(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        for pid in ("P1","P2"): f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
        f.receipt("4",result="有问题",stop=True)
        partial=f.action("3.修-B1",extra={"problems":["P1"]})
        self.bad("I7",lambda:f.next(f.out([partial])))
        f.next(f.out([f.action("3.修-B1",extra={"problems":["P1","P2"]})]))
        brief=f.brief("3.修-B1",problems=["P1"])
        self.bad("I7",lambda:f.write(brief,["loop","brief","--action",f"open:{f.ref}:3.修-B1#1"],f.directory(role="调度")))

    def test_R5_R8_branch_identity_and_lineage(self):
        f=self.fixture("team-a/api"); f.plan(["3.1"]); f.add("design","design:v1",hash="h",missing=[]); f.confirm("确认开工","3.1")
        good="loopwork/team-a+api-1-3.1-r1"
        f.next(f.out([f.action("3.1",extra={"branch":good,"model":None})]))
        self.bad("I5",lambda:f.next(f.out([f.action("3.1",extra={"branch":"loopwork/team-b+api-1-3.1-r1"})])))
        f.brief("3.1"); f.receipt("3.1",status="卡住",stop=True)
        a=f.action("3.1",extra={"key":f"open:{f.ref}:3.1#2","attempt":2,"branch":good})
        f.next(f.out([a]))
        f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
        self.bad("I5",lambda:f.next(f.out([a])))
        a["branch"]="loopwork/team-a+api-1-3.1-r2"; f.next(f.out([a]))

    def test_R6_merge_binds_pr_and_complete_head_before_side_effect(self):
        head="abcdef0123456789abcdef0123456789"
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1")
        f.receipt("3.1",stop=True,delivery_pr={"pr":"PR 1","head":head})
        f.confirm("合并进基线","3.1",by="偏好",head=head)
        f.issue["prs"]["3.1#1"]={"pr":"PR 2","state":"open","head":head}
        action=f.action("3.1","合进基线",{"key":f"merge:{f.ref}:3.1#1"})
        self.bad("I2",lambda:f.next(f.out([action])))
        f.issue["prs"]["3.1#1"]["pr"]="PR 1"; f.next(f.out([action]))
        f.issue["prs"]["3.1#1"]["head"]=head[:8]+"different"
        self.bad("I2",lambda:f.next(f.out([action])))

    def test_R7_reconciliation_waits_without_progress(self):
        f=self.fixture(); f.plan(["1"]); patrol=f.reconcile_patrol()
        action=f.reconcile_action(patrol["key"])
        self.bad("I4",lambda:f.next(f.out([f.action("1","记收尾",{"key":f"close:{f.ref}:暂停"})])))
        self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(patrol["key"])])))
        f.next(f.out([action]))
        bell=f.reconcile_bell(patrol["key"])
        self.bad("I4",lambda:f.next(f.out([action])))
        f.next(f.out(waiting=[f.wait(bell["key"])],idle=True,patrol=False))
        older=f.reconcile_patrol(2)
        latest=f.reconcile_patrol(3)
        self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(bell["key"])])))
        self.bad("I4",lambda:f.next(f.out([action])))
        self.bad("I4",lambda:f.next(f.out([f.reconcile_action(older["key"])])))
        stale_bell=f.reconcile_bell(older["key"])
        self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(stale_bell["key"])])))
        f.next(f.out([f.reconcile_action(latest["key"])]))

    def test_D2_R2_generic_bell_allows_waiting_or_ringing_for_latest_patrol(self):
        for suffix in ("merge:5","close:5","legacy"):
            with self.subTest(suffix=suffix):
                f=self.fixture(); f.plan(["1"]); patrol=f.reconcile_patrol()
                bell=f.reconcile_bell(suffix)
                f.next(f.out(waiting=[f.wait(bell["key"])]))
                f.next(f.out([f.reconcile_action(patrol["key"])]))

    def test_D2_R2_explicit_bell_takes_priority_over_newer_generic_bell(self):
        f=self.fixture(); f.plan(["1"]); patrol=f.reconcile_patrol()
        action=f.reconcile_action("merge:5")
        bell=f.add("bell","bell:"+action["key"],to="搭档",refs=[f"{f.ref}:{patrol['key']}"],
                   **{"for":action["key"]})
        generic=f.reconcile_bell("close:5")
        f.next(f.out(waiting=[f.wait(bell["key"])]))
        self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(generic["key"])])))
        self.bad("I4",lambda:f.next(f.out([f.reconcile_action(patrol["key"])])))

    def test_D2_R2_bell_for_voided_patrol_does_not_block_older_active_patrol(self):
        for reference in ("key","refs"):
            with self.subTest(reference=reference):
                f=self.fixture(); f.plan(["1"]); active=f.reconcile_patrol()
                voided=f.reconcile_patrol(2); voided_id=f.i
                if reference=="key":
                    bell=f.reconcile_bell(voided["key"])
                else:
                    action=f.reconcile_action("legacy")
                    bell=f.add("bell","bell:"+action["key"],to="搭档",refs=[voided["key"]],
                               **{"for":action["key"]})
                f.add("void","void:patrol",comment=voided_id,reason="已修复")
                f.next(f.out([f.reconcile_action(active["key"])]))
                self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(bell["key"])])))

    def test_D2_R2_new_bell_must_point_to_active_patrol_and_partner(self):
        f=self.fixture(); f.plan(["1"]); voided=f.reconcile_patrol(); voided_id=f.i
        f.add("void","void:patrol",comment=voided_id,reason="已修复")
        active=f.reconcile_patrol(2)
        for suffix in (voided["key"],"patrol:reconcile:999","merge:5"):
            with self.subTest(suffix=suffix):
                self.bad("I4",lambda:f.next(f.out([f.reconcile_action(suffix)])))
        action=f.reconcile_action("legacy")
        self.bad("I4",lambda:f.next(f.out([dict(action,refs=[voided["key"]])])))
        self.bad("I4",lambda:f.next(f.out([dict(f.reconcile_action(active["key"]),to="调度")])))
        f.next(f.out([dict(action,refs=[f"{f.ref}:{active['key']}"],to="搭档")]))
        f.next(f.out([f.reconcile_action(active["key"])]))

    def test_D2_reconciliation_requires_stop_for_running_and_delivered_sessions(self):
        for source in ("patrol","bell"):
            for delivered in (False,True):
                with self.subTest(source=source,delivered=delivered):
                    f=self.fixture(); f.plan(["1"]); f.brief("1"); f.host("1")
                    if delivered: f.receipt("1")
                    if source=="patrol":
                        trigger=f.reconcile_patrol()
                        bell_action=f.reconcile_action(trigger["key"])
                    else:
                        trigger=f.reconcile_bell("merge:5")
                        bell_action=f.reconcile_action("close:5")
                    stop=f.stop_action("1")
                    self.bad("I4",lambda:f.next(f.out([bell_action])))
                    self.bad("I4",lambda:f.next(f.out(waiting=[f.wait(trigger["key"])])))
                    self.bad("I4",lambda:f.next(f.out([stop,bell_action])))
                    f.next(f.out([stop]))
                    f.host("1",state="exited"); f.stopped("1")
                    if source=="patrol":
                        f.next(f.out([bell_action]))
                        trigger=f.reconcile_bell(trigger["key"])
                    f.next(f.out(waiting=[f.wait(trigger["key"])],idle=True,patrol=False))

    def test_D2_reconciliation_waits_only_when_all_remaining_stops_failed(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.brief("跟进")
        patrol=f.reconcile_patrol(); first=f.stop_fail("1")
        waits=[f.wait(first["key"]),f.wait("brief:1#1","会话")]
        self.bad("I4",lambda:f.next(f.out(waiting=waits)))
        f.next(f.out([f.stop_action("跟进")],waiting=waits))
        second=f.stop_fail("跟进"); failed_id=f.i
        waits.extend([f.wait(second["key"],unit="跟进"),f.wait("brief:跟进#1","会话","跟进")])
        self.bad("I1",lambda:f.next(f.out(waiting=waits[:-1])))
        self.bad("I4",lambda:f.next(f.out([f.reconcile_action(patrol["key"])],waiting=waits)))
        f.next(f.out(waiting=waits))
        f.add("void","void:stop-fail",comment=failed_id,reason="已修复")
        f.next(f.out([f.stop_action("跟进")],waiting=waits[:2]))

    def test_D2_host_contradiction_still_allows_immediate_partner_bell(self):
        for known in (False,True):
            with self.subTest(known=known):
                f=self.fixture(); f.plan(["1"])
                if known: f.brief("1"); f.stopped("1")
                f.host("1")
                f.brief("跟进"); f.host("跟进")
                f.reconcile_patrol()
                action=f.action("","记门铃并敲门铃",{"key":f"host-contradict:{f.ref}:brief:1#1"})
                f.next(f.out([action]))

    def test_D2_R2_corrupt_record_takes_priority_after_reconciliation_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.reconcile_patrol()
        f.next(f.out([f.stop_action("1")]))
        f.receipt("1",late="true"); broken_id=f.i
        f.stopped("1")
        self.assertIn(broken_id,_Issue(f.ref,f.issue,OWNER).corrupt)
        action=f.action("","记门铃并敲门铃",{"key":f"corrupt:{f.ref}:{broken_id}","to":"搭档"})
        f.next(f.out([action]))

    def test_D2_R2_external_close_takes_priority_after_reconciliation_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.reconcile_patrol()
        f.next(f.out([f.stop_action("1")]))
        f.issue["state"]="closed"
        action=f.action("","记门铃并敲门铃",{"key":f"external-close:{f.ref}:today","to":"搭档"})
        self.bad("I4",lambda:f.next(f.out([action])))
        f.next(f.out([f.stop_action("1")]))
        f.stopped("1")
        f.next(f.out([action]))

    def test_D2_R2_run_off_still_requires_reconciliation_stop(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        f.add("run","run:off",state="off")
        patrol=f.reconcile_patrol()
        self.bad("I4",lambda:f.next(f.out(waiting=[f.wait("run:off")])))
        self.bad("I4",lambda:f.next(f.out([f.reconcile_action(patrol["key"])])))
        f.next(f.out([f.stop_action("1")]))

    def test_D2_reconciliation_does_not_reschedule_ended_issue(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.stopped("1")
        f.add("close","close:1",result="暂停")
        f.issue.update(state="closed",labels=["loop","loop:已结束"])
        f.reconcile_patrol()
        f.next(f.out(idle=True,patrol=False))

    def test_R9_new_user_problem_reopens_fix_loop(self):
        f=self.fixture(); f.plan(["4","5"]); f.brief("4"); f.receipt("4",result="通过",stop=True)
        f.add("problem","problem:UAT-1:1",by="搭档",pid="UAT-1",triage="修",state="待修")
        self.assertFalse(checker._unit_done(_Issue(f.ref,f.issue,OWNER),"4")[0])
        self.bad("I7",lambda:f.next(f.out([f.action("5")])))
        f.next(f.out([f.action("3.修-B1",extra={"problems":["UAT-1"]})]))

    def test_R10_limits_count_other_issues_and_follow_separately(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("1"); second.plan(["1"]); second.add("run","run:1",state="on")
        wait=second.wait("run:1","会话"); wait.update(why="等名额",session="阶段")
        second.next(second.out(waiting=[wait]),config={"max_mainline_sessions":1})
        self.bad("I1",lambda:second.next(second.out(waiting=[wait]),config={"max_mainline_sessions":2}))
        wait["session"]="跟进"
        self.bad("I1",lambda:second.next(second.out(waiting=[wait]),config={"max_follow_sessions":1}))

    def test_R11_design_and_test_hashes_require_separate_reapproval(self):
        with self.subTest(mode="single_switch"):
            f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",hash="h1",design_hash="d1",te_hash="t1",missing=[])
            f.confirm("确认开工","3.1")
            f.add("design","design:v2",hash="h2",design_hash="d2",te_hash="t2",missing=[])
            self.assertEqual(set(checker._design_changes(_Issue(f.ref,f.issue,OWNER))),{"需求设计","测试期望"})
            self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
            ask=f.add("ask","ask:需求设计:design:v2",topic="需求设计")
            f.add("confirm","confirm:"+ask["key"],refs=[ask["key"]],decision="同意")
            self.assertEqual(checker._design_changes(_Issue(f.ref,f.issue,OWNER)),{})
            f.next(f.out([f.action("3.1")]))

        with self.subTest(mode="legacy_dual_switch"):
            f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",hash="h1",design_hash="d1",te_hash="t1",missing=[])
            f.confirm("确认开工","3.1")
            f.add("design","design:v2",hash="h2",design_hash="d2",te_hash="t2",missing=[])
            self.assertEqual(set(checker._design_changes(_Issue(f.ref,f.issue,OWNER))),{"需求设计","测试期望"})
            self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
            ask_design=f.add("ask","ask:需求设计:design:v2",topic="需求设计")
            ask_te=f.add("ask","ask:测试期望:design:v2",topic="测试期望")
            f.add("confirm","confirm:"+ask_design["key"],refs=[ask_design["key"]],decision="同意")
            self.assertEqual(set(checker._design_changes(_Issue(f.ref,f.issue,OWNER))),{"测试期望"})
            self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
            f.add("confirm","confirm:"+ask_te["key"],refs=[ask_te["key"]],decision="同意")
            self.assertEqual(checker._design_changes(_Issue(f.ref,f.issue,OWNER)),{})
            f.next(f.out([f.action("3.1")]))

    def test_P3_tier_downgrade_requires_matching_consent(self):
        f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":"1"}],tier="实证")
        bad=f.add("plan","plan:v2",stages=[{"id":"1"}],tier="直行")
        self.bad("PLAN",lambda:f.write(bad,["loop","record","plan","--issue",f.ref]))
        a=f.add("ask","ask:降档:直行:1",by="搭档",topic="降档",options=["同意降档","维持原档位"])
        f.add("confirm","confirm:"+a["key"],refs=[a["key"]],choice="同意降档")
        good=f.add("plan","plan:v3",stages=[{"id":"1"}],tier="直行",refs=[a["key"]])
        f.write(good,["loop","record","plan","--issue",f.ref])

    def test_P4_darwin_normalizes_only_same_inode(self):
        def stat(path):
            table={"/Volume":1,"/Volume/loop":2,"/Volume/Loop":2,"/Volume/LOOP":3}
            if path not in table: raise FileNotFoundError(path)
            return table[path]
        with mock.patch.object(checker.os,"stat",side_effect=stat), mock.patch.object(checker.os,"listdir",side_effect=lambda p:{"/":["Volume"],"/Volume":["Loop","LOOP"]}[p]), mock.patch.object(checker.os.path,"samestat",side_effect=lambda a,b:a==b):
            self.assertEqual(checker._darwin_disk_case("/Volume/loop"),"/Volume/Loop")
            self.assertEqual(checker._darwin_disk_case("/Volume/LOOP"),"/Volume/LOOP")

    def test_I3_nonstandard_pid_and_choice_membership(self):
        for pid in ("BUG-1","UAT-1"):
            with self.subTest(pid=pid):
                f=self.fixture(); f.plan(["4"]); f.brief("4")
                f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
                f.receipt("4",result="有问题",stop=True); f.brief("3.修-B1",problems=[pid])
                f.receipt("3.修-B1",status="卡住",fixes={pid:"没修好"},stop=True)
                unit=f"裁决:receipt:3.修-B1#1:{pid}"; f.brief(unit)
                rec=f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="放行")
                self.bad("I3",lambda:f.write(rec,["loop","ruling","--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit)))
        f=self.fixture(); a=f.add("ask","ask:x",options=["同意","拒绝"])
        c=f.add("confirm","confirm:ask:x",refs=[a["key"]],choice="捏造")
        self.bad("I3",lambda:f.write(c,["loop","confirm","--issue",f.ref]))

    def test_I6_command_requires_own_action_or_issue(self):
        f=self.fixture(); f.plan(["1"])
        self.bad("I6",lambda:f.next(f.out([f.action("1",extra={"record":"loop brief"})])))
        f.next(f.out([f.action("1",extra={"record":f"loop brief --action open:{f.ref}:1#1"})]))

    def test_atomicity_and_read_only_commands(self):
        f=self.fixture(); cwd=f.directory(role="搭档")
        for result in ({"rc":1,"body_changed":True},{"rc":1,"stdout":'{"body_changed": true}'},{"rc":1,"written_records":[{"kind":"run","key":"run:1"}]},{"rc":0,"records":[{"kind":"run","key":"run:1"}]}):
            command=["loop","next"] if result["rc"]==0 else ["loop","design"]
            with self.subTest(result=result): self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,command,cwd,result,"test"))
        for command in ("next","status","guard","where","doctor"):
            check_after_write(f.data,f.home,OWNER,["loop",command],cwd,{"rc":0,"records":[],"body_changed":False},"test")

    def test_S1_batch_receipt_must_be_last(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); receipt=f.receipt("3.1")
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        self.bad("I5",lambda:self.batch(f,"3.1",[receipt],review))
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).corrupt)

    def test_H1_duplicate_delivery_is_not_idempotent_success(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); receipt=f.receipt("1")
        f.receipt("1")
        self.bad("I4",lambda:f.write(receipt,["loop","receipt","--brief",f"{f.ref}:brief:1#1"],f.directory("1")))

    def test_H2_stop_action_survives_racing_receipt(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="上下文过长")
        f.receipt("1")
        f.next(f.out([f.stop_action("1")]))
        cmd=["loop","stop","--action",f"stop:{f.ref}:1#1"]
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"status":"已失效"},"test"))
        r=f.stopped("1",host_verified=False); f.write(r,cmd,f.directory(role="调度"))

    def test_H2_unnecessary_stop_is_not_an_action(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        self.bad("I4",lambda:f.next(f.out([f.stop_action("1")])))
        f.patrol("1",finding="上下文过长"); f.next(f.out([f.stop_action("1")]))

    def test_H4_normal_delivery_remains_effective_and_late_batch_does_not(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4"); f.receipt("4",result="通过")
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertFalse(state.session_for("4",1).late_delivery)
        self.assertIsNotNone(checker._completion_evidence(state,state.session_for("4",1)))
        g=self.fixture(); g.plan(["4"]); g.brief("4"); g.patrol("4",finding="上下文过长")
        problem=g.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修")
        receipt=g.receipt("4",result="有问题")
        state=_Issue(g.ref,g.issue,OWNER)
        self.assertTrue(state.session_for("4",1).late_delivery)
        self.assertEqual(_problem_snapshot(state)[0],{})
        self.bad("I4",lambda:self.batch(g,"4",[problem],receipt))

    def test_H4_void_after_race_does_not_rehabilitate_receipt(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.stop_fail("1"); failed=f.i
        f.receipt("1"); f.add("void",f"void:{failed}",comment=failed,reason="修复")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for("1",1).late_delivery)

    def test_S2_follow_stop_bookkeeping_is_idempotent(self):
        f=self.fixture(); f.plan(["1"]); f.add("follow","follow:停:1",action="停")
        a=f.action("跟进","收尾步骤",{"key":f"follow-stop-rec:{f.ref}:brief:跟进#1"})
        self.bad("I4",lambda:f.next(f.out([a])))
        f.next(f.out(waiting=[f.wait("follow:停:1","搭档")],idle=True,patrol=False))

    def test_C1_every_entry_gate_requires_approval_when_stopped(self):
        for unit,gate in (("2","进入需求规划"),("3.1","进入阶段交付"),("4","进入环境验证"),("5","进入上线准备")):
            with self.subTest(unit=unit):
                f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":unit}],gates={gate:"停"})
                if unit=="3.1": f.add("design","design:v1",hash="h",missing=[]); f.confirm("确认开工","3.1")
                self.bad("I2",lambda:f.next(f.out([f.action(unit)])))
                a=f.add("ask",f"ask:入口:{unit}:p1:r1",unit,1,topic=gate)
                f.add("confirm","confirm:"+a["key"],unit,1,refs=[a["key"]],decision="同意")
                f.next(f.out([f.action(unit)]))

    def test_C1_first_delivery_merged_entry_question_satisfies_both_gates(self):
        for unit,target in (("3.1","3.1"),("3.1","3")):
            for topic in ("确认开工","进入阶段交付","进入阶段交付 + 确认开工"):
                for author in ("用户","模拟用户"):
                    with self.subTest(unit=unit,target=target,topic=topic,author=author):
                        f=self.fixture(); f.add("plan","plan:v1",version=1,stages=[{"id":unit}],
                                                gates={"进入阶段交付":"停"},confirm={"确认开工":"开"})
                        f.add("design","design:v1",hash="h",missing=[])
                        ask=f.add("ask",f"ask:入口:{target}:p1:r1",target,1,topic=topic)
                        f.add("confirm","confirm:"+ask["key"],target,1,by=author,refs=[ask["key"]],decision="同意")
                        f.next(f.out([f.action(unit)]))

    def test_C1_first_delivery_merged_placeholder_survives_plan_expansion(self):
        f=self.fixture(); gates={"进入阶段交付":"停"}; confirm={"确认开工":"开"}
        f.add("plan","plan:v1",version=1,stages=[{"id":"3"}],gates=gates,confirm=confirm)
        f.add("design","design:v1",hash="h",missing=[])
        ask=f.add("ask","ask:入口:3:p1:r1","3",1,topic="确认开工")
        f.add("confirm","confirm:"+ask["key"],"3",1,refs=[ask["key"]],decision="同意")
        f.add("plan","plan:v2",version=2,stages=[{"id":"3.1"}],gates=gates,confirm=confirm)
        f.next(f.out([f.action("3.1")]))

    def test_C1_later_delivery_continues_after_first_merge(self):
        f=self.fixture(); gates={"进入阶段交付":"停"}; confirm={"确认开工":"开","合并进基线":"关"}
        f.add("plan","plan:v1",version=1,stages=[{"id":"3"}],gates=gates,confirm=confirm)
        f.add("design","design:v1",hash="h",missing=[])
        ask=f.add("ask","ask:入口:3:p1:r1","3",1,topic="确认开工")
        f.add("confirm","confirm:"+ask["key"],"3",1,refs=[ask["key"]],decision="同意")
        f.add("plan","plan:v2",version=2,stages=[{"id":"3.1"},{"id":"3.2"}],gates=gates,confirm=confirm)
        f.next(f.out([f.action("3.1")]))
        f.brief("3.1"); f.receipt("3.1",stop=True)
        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.next(f.out([f.action("3.2")]))
        f.issue["prs"]["3.1#1"]["merged"]=False
        with self.assertRaises(CheckerViolation) as caught:
            f.next(f.out([f.action("3.2")]))
        self.assertEqual(caught.exception.code,"I2")
        self.assertIn("前置单元 3.1",str(caught.exception))

    def test_C1_stopped_entry_does_not_replace_disabled_automatic_confirmation(self):
        f=self.fixture(); f.add("plan","plan:v1",version=1,stages=[{"id":"3.1"}],
                                gates={"进入阶段交付":"停"},confirm={"确认开工":"关"})
        f.add("design","design:v1",hash="h",missing=[])
        ask=f.add("ask","ask:入口:3.1:p1:r1","3.1",1,topic="进入阶段交付")
        f.add("confirm","confirm:"+ask["key"],"3.1",1,refs=[ask["key"]],decision="同意")
        self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
        f.confirm("确认开工","3.1",by="偏好")
        f.next(f.out([f.action("3.1")]))

    def test_C1_first_delivery_requires_current_human_approved_entry_question(self):
        cases=("missing","unanswered","rejected","choice-only","automatic","wrong-unit","wrong-key",
               "voided","redo-unit","redo-placeholder","answer-before-ask")
        for case in cases:
            with self.subTest(case=case):
                f=self.fixture(); gates={"进入阶段交付":"停"}; confirm={"确认开工":"开"}
                f.add("plan","plan:v1",version=1,stages=[{"id":"3.1"}],gates=gates,confirm=confirm)
                f.add("design","design:v1",hash="h",missing=[])
                f.confirm("确认开工","3.1")
                target="3.2" if case=="wrong-unit" else "3" if case=="redo-placeholder" else "3.1"
                key=f"ask:确认开工:{target}:p1:r1" if case=="wrong-key" else f"ask:入口:{target}:p1:r1"
                if case=="answer-before-ask":
                    f.add("confirm","confirm:"+key,target,1,refs=[key],decision="同意")
                if case!="missing":
                    ask=f.add("ask",key,target,1,topic="进入阶段交付")
                    ask_id=f.i
                    if case not in {"unanswered","answer-before-ask"}:
                        fields={"choice":"同意"} if case=="choice-only" else {"decision":"拒绝" if case=="rejected" else "同意"}
                        f.add("confirm","confirm:"+key,target,1,by="偏好" if case=="automatic" else "用户",
                              refs=[ask["key"]],**fields)
                    if case=="voided": f.add("void",f"void:{ask_id}",comment=ask_id,reason="撤销")
                if case in {"redo-unit","redo-placeholder"}:
                    f.add("plan","plan:v2",version=2,stages=[{"id":"3.1"}],gates=gates,confirm=confirm,
                          redo=["3" if case=="redo-placeholder" else "3.1"])
                self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))

    def test_C1_automatic_entry_confirmation_is_not_required_twice(self):
        f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":"3.1"}],confirm={"确认开工":"关"})
        f.add("design","design:v1",hash="h",missing=[])
        self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
        f.confirm("确认开工","3.1",by="偏好"); f.next(f.out([f.action("3.1")]))

    def test_R3_prior_success_does_not_override_failed_limit_and_valid_pass_does(self):
        f=self.fixture(); f.plan(["3.1"],limit=2); f.brief("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        f.add("review","review:3.1#1-r2","3.1",1,round=2,blocking=1,**{"pass":False})
        receipt=f.receipt("3.1")
        self.bad("RECEIPT",lambda:f.write(receipt,["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"],f.directory("3.1")))
        g=self.fixture(); g.plan(["3.1"],limit=2); g.brief("3.1")
        review=g.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        receipt=g.receipt("3.1"); self.batch(g,"3.1",[review],receipt)

    def test_R4_pass_rejects_disputed_and_redesign_problems(self):
        for triage in ("有争议","改设计"):
            with self.subTest(triage=triage):
                f=self.fixture(); f.plan(["4"]); f.brief("4")
                f.add("problem","problem:P1:1","4",1,pid="P1",triage=triage,state="待修")
                receipt=f.receipt("4",result="通过")
                self.bad("I7",lambda:f.write(receipt,["loop","receipt","--brief",f"{f.ref}:brief:4#1"],f.directory("4")))
        f=self.fixture(); f.plan(["4"]); f.brief("4"); r=f.receipt("4",result="通过")
        f.write(r,["loop","receipt","--brief",f"{f.ref}:brief:4#1"],f.directory("4"))

    def test_R5_fix_branch_encodes_main_repository(self):
        f=self.fixture("team-a/api"); f.plan(["4"]); f.brief("4")
        f.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修"); f.receipt("4",result="有问题",stop=True)
        a=f.action("3.修-B1",extra={"branch":"loopwork/team-a+api-1-修B1-r1","problems":["P1"]})
        f.next(f.out([a])); a["branch"]="loopwork/team-b+api-1-修B1-r1"
        self.bad("I5",lambda:f.next(f.out([a])))

    def test_R6_merge_after_write_checks_pr_and_head(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1")
        f.receipt("3.1",stop=True,delivery_pr={"pr":"PR 1","head":"long-sha-123"})
        f.confirm("合并进基线","3.1",by="偏好",head="long-sha-123"); f.merged("3.1",head="long-sha-123")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass"}
        cmd=["loop","merge","--action",f"merge:{f.ref}:3.1#1"]
        check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":True},"test")
        f.issue["prs"]["3.1#1"]["pr"]="PR 2"; f.issue["merged_prs"]["3.1#1"]["pr"]="PR 2"
        self.bad("I2",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":True},"test"))

    def test_R6_waiting_merge_question_is_superseded_by_pr_change(self):
        head="abcdef012345"; token=hashlib.sha256(b"PR 1").hexdigest()[:8]
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",stop=True,delivery_pr={"pr":"PR 1","head":head})
        a=f.add("ask",f"ask:合并进基线:3.1#1:{token}:{head[:8]}","3.1",1,topic="合并进基线",pr="PR 1",head=head)
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":head,"state":"open"}
        f.next(f.out(waiting=[f.wait(a["key"],"用户")],idle=True,patrol=False))
        f.issue["prs"]["3.1#1"]["pr"]="PR 2"
        self.bad("I1",lambda:f.next(f.out(waiting=[f.wait(a["key"],"用户")],idle=True,patrol=False)))

    def test_R8_open_pr_is_reused_for_continuation(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",status="卡住",stop=True)
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":"sha","state":"open"}
        brief=f.brief("3.1",2); cmd=["loop","brief","--action",f"open:{f.ref}:3.1#2"]
        self.bad("I5",lambda:f.write(brief,cmd,f.directory(role="调度")))
        f.issue["prs"]["3.1#2"]={"pr":"PR 1","head":"sha","state":"open"}
        f.write(brief,cmd,f.directory(role="调度"))

    def test_R10_config_file_is_loaded_when_not_passed(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); first.plan(["1"]); first.brief("1")
        second.data=first.data; second.plan(["1"]); second.add("run","run:1",state="on")
        path=second.home.parent/"forge.json"; path.write_text(json.dumps(second.data))
        (path.parent/".loop-config.json").write_text(json.dumps({"max_mainline_sessions":1}))
        class Store:
            def __init__(self,path,data): self.path,self.data=path,data
        wait=second.wait("run:1","会话"); wait.update(why="等名额",session="阶段")
        check_after_next(Store(path,second.data),second.home,OWNER,second.ref,second.out(waiting=[wait]),"test")
        self.bad("I1",lambda:check_after_next(Store(path,second.data),second.home,OWNER,second.ref,second.out(waiting=[wait]),"test",config={"max_mainline_sessions":2}))

    def test_R10_offered_opens_must_fit_the_global_limit(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("1"); second.plan(["1"])
        self.bad("I1",lambda:second.next(second.out([second.action("1")]),config={"max_mainline_sessions":1}))
        second.next(second.out([second.action("1")]),config={"max_mainline_sessions":2})

    def test_R11_only_changed_test_expectations_need_confirmation(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"测试期望":"关"}); f.add("design","design:v1",hash="h1",design_hash="d",te_hash="t1",missing=[])
        f.confirm("确认开工","3.1"); f.add("design","design:v2",hash="h2",design_hash="d",te_hash="t2",missing=[])
        self.assertEqual(set(checker._design_changes(_Issue(f.ref,f.issue,OWNER))),{"测试期望"})
        self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))
        f.add("confirm","confirm:自动:测试期望:design:v2",by="偏好",decision="同意")
        f.next(f.out([f.action("3.1")]))

    def test_R11_changed_design_blocks_complete_close(self):
        f=self.fixture(); f.plan(["4"],confirm={"需求设计":"关"}); f.add("design","design:v1",hash="a",design_hash="a",te_hash="t")
        f.confirm("确认开工","3.1"); f.brief("4"); f.receipt("4",result="通过",stop=True)
        f.add("design","design:v2",hash="b",design_hash="b",te_hash="t")
        r=f.add("close","close:1",result="完成")
        self.bad("I2",lambda:f.write(r,["loop","close","--issue",f.ref]))
        f.data["sessions"]={}
        f.add("confirm","confirm:自动:需求设计:design:v2",by="偏好",decision="同意")
        r=f.add("close","close:2",result="完成")
        f.write(r,["loop","close","--issue",f.ref])

    def test_P1_default_model_is_none_and_fake_model_rejected(self):
        f=self.fixture(); f.plan(["1"]); f.next(f.out([f.action("1",extra={"model":None})]))
        self.bad("I5",lambda:f.next(f.out([f.action("1",extra={"model":"default-stage-model"})])))

    def test_P3_invalid_tier_and_mismatched_confirmation(self):
        f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":"1"}],tier="实证")
        invalid=f.add("plan","plan:v2",stages=[{"id":"1"}],tier="高速")
        self.bad("PLAN",lambda:f.write(invalid,["loop","record","plan","--issue",f.ref]))
        a=f.add("ask","ask:降档:定型:1",by="搭档",options=["同意降档","维持原档位"])
        f.add("confirm","confirm:"+a["key"],refs=[a["key"]],choice="同意降档")
        r=f.add("plan","plan:v3",stages=[{"id":"1"}],tier="直行",refs=[a["key"]])
        self.bad("PLAN",lambda:f.write(r,["loop","record","plan","--issue",f.ref]))

    def test_I3_merge_key_includes_pr_token_and_head(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",stop=True,delivery_pr={"pr":"PR 1","head":"abcdef0123"})
        rec=f.add("confirm","confirm:自动:合并进基线:3.1#1:old","3.1",1,by="偏好",decision="同意",pr="PR 1",head="abcdef0123")
        self.bad("I3",lambda:f.write(rec,["loop","confirm","--issue",f.ref],f.directory(role="调度")))
        token=hashlib.sha256(b"PR 1").hexdigest()[:8]
        rec=f.add("confirm",f"confirm:自动:合并进基线:3.1#1:{token}:abcdef01","3.1",1,by="偏好",decision="同意",pr="PR 1",head="abcdef0123")
        f.write(rec,["loop","confirm","--issue",f.ref],f.directory(role="调度"))

    def test_R9_repair_retest_and_return_to_stage5(self):
        f=self.fixture(); f.plan(["4","5"],confirm={"合并进基线":"关"}); f.brief("4"); f.receipt("4",result="通过",stop=True)
        f.add("problem","problem:UAT-1:1",by="搭档",pid="UAT-1",triage="修",state="待修")
        f.next(f.out([f.action("3.修-B1",extra={"problems":["UAT-1"]})]))
        f.brief("3.修-B1",problems=["UAT-1"]); f.receipt("3.修-B1",fixes={"UAT-1":"修好"},stop=True)
        f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
        f.next(f.out([f.action("4",extra={"key":f"open:{f.ref}:4#2","attempt":2})]))
        f.brief("4",2); f.receipt("4",2,result="通过",stop=True)
        f.next(f.out([f.action("5")]))

    def test_R4_twice_unfixed_problem_is_not_packaged_a_third_time(self):
        f=self.fixture(); f.plan(["4"],confirm={"合并进基线":"关"}); f.brief("4")
        for pid in ("BUG-1","P2","P3"):
            f.add("problem",f"problem:{pid}:1","4",1,pid=pid,triage="修",state="待修")
        f.receipt("4",result="有问题",stop=True)
        for batch,pids,fixes in (("3.修-B1",["BUG-1","P2","P3"],{"BUG-1":"没修好","P2":"修好","P3":"没修好"}),
                                 ("3.修-B2",["BUG-1","P3"],{"BUG-1":"没修好","P3":"修好"})):
            f.brief(batch,problems=pids); f.receipt(batch,fixes=fixes,stop=True)
            f.confirm("合并进基线",batch,by="偏好",head="sha1"); f.merged(batch)
            f.brief("4",2 if batch.endswith("B1") else 3); f.receipt("4",2 if batch.endswith("B1") else 3,result="有问题",stop=True)
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertNotIn("BUG-1",checker._repairable(state))
        self.assertIn("BUG-1",checker._pending(_problem_snapshot(state)[0]))

    def test_R8_reset_does_not_reuse_old_open_pr(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",status="卡住",stop=True)
        f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":"sha","state":"open"}
        f.issue["prs"]["3.1#2"]={"pr":"PR 1","head":"sha","state":"open"}
        brief=f.brief("3.1",2); cmd=["loop","brief","--action",f"open:{f.ref}:3.1#2"]
        self.bad("I5",lambda:f.write(brief,cmd,f.directory(role="调度")))
        f.issue["prs"]["3.1#2"]={"pr":"PR 2","head":"other","state":"open"}
        f.write(brief,cmd,f.directory(role="调度"))

    def test_R11_phase2_hashes_are_locked_at_individual_confirmations(self):
        f=self.fixture(); f.plan(["2","3.1"],confirm={"测试期望":"关"}); f.add("design","design:v1",hash="h1",design_hash="d1",te_hash="t1",missing=[])
        f.brief("2"); f.receipt("2",stop=True); f.confirm("需求设计","2"); f.confirm("测试期望","2")
        f.add("design","design:v2",hash="h2",design_hash="d1",te_hash="t2",missing=[])
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertEqual(set(checker._design_changes(state)),{"测试期望"})
        f.add("confirm","confirm:自动:测试期望:design:v2",by="偏好",decision="同意")
        self.assertEqual(checker._design_changes(_Issue(f.ref,f.issue,OWNER)),{})

    def test_H4_late_ruling_is_not_a_completion_authority(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",stop=True)
        unit="裁决:receipt:1#1"; f.brief(unit); f.patrol(unit,finding="上下文过长")
        f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="放行"); f.stopped(unit)
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertTrue(state.session_for(unit,1).late_delivery)
        self.assertIsNone(checker._completion_evidence(state,state.session_for("1",1)))

    def test_H4_late_delivery_cannot_trigger_confirmation(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.patrol("1",finding="上下文过长"); f.receipt("1"); f.stopped("1")
        a=f.action("1","记待您确认并敲搭档",{"key":f"ask:{f.ref}:承接:1#1"})
        self.bad("I4",lambda:f.next(f.out([a])))
        f.next(f.out([f.action("1",extra={"key":f"open:{f.ref}:1#2","attempt":2})]))

    def test_R10_follow_limit_is_independent_from_mainline(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("跟进"); second.plan(["1"]); second.add("run","run:1",state="on")
        wait=second.wait("run:1","会话",unit="跟进"); wait.update(why="等名额",session="跟进")
        second.next(second.out(waiting=[wait]),config={"max_follow_sessions":1,"max_mainline_sessions":1})
        second.next(second.out([second.action("1")]),config={"max_follow_sessions":1,"max_mainline_sessions":1})

    def test_R6_confirmation_rejects_nonstring_pr_id(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1",stop=True)
        f.add("confirm","confirm:自动:合并进基线:3.1#1:test:sha","3.1",1,by="偏好",decision="同意",pr=1,head="sha")
        f.issue["prs"]["3.1#1"]={"pr":1,"head":"sha","state":"open"}
        a=f.action("3.1","合进基线",{"key":f"merge:{f.ref}:3.1#1"})
        self.bad("I2",lambda:f.next(f.out([a])))

    def test_S1_design_batch_requires_both_brief_and_receipt_references(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        design=f.add("design","design:v1","1",1,by="阶段",refs=[],hash="h")
        receipt=f.receipt("1")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).corrupt)
        g=self.fixture(); g.plan(["1"]); g.brief("1")
        design=g.add("design","design:v1","1",1,by="阶段",refs=["brief:1#1"],hash="h")
        receipt=g.receipt("1")
        self.bad("I5",lambda:self.batch(g,"1",[design],receipt))

    def test_H3_reads_presence_from_forge_data(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        path=f.home.parent/"forge.json"; path.write_text(json.dumps(f.data))
        class Store:
            def __init__(self,path,data): self.path,self.data=path,data
        data=dict(f.data,sessions={})
        out=f.out(waiting=[f.wait("brief:1#1","会话")])
        self.bad("I1",lambda:check_after_next(Store(path,data),f.home,OWNER,f.ref,out,"test"))
        out=f.out(waiting=[f.wait("brief:1#1","巡检")])
        check_after_next(Store(path,data),f.home,OWNER,f.ref,out,"test")

    def test_R8_reused_pr_keeps_head_and_ci(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); f.receipt("3.1",status="卡住",stop=True)
        f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":"old","ci":"pass","state":"open"}
        f.issue["prs"]["3.1#2"]={"pr":"PR 1","head":"new","ci":"pass","state":"open"}
        brief=f.brief("3.1",2); cmd=["loop","brief","--action",f"open:{f.ref}:3.1#2"]
        self.bad("I5",lambda:f.write(brief,cmd,f.directory(role="调度")))
        f.issue["prs"]["3.1#2"]["head"]="old"
        f.write(brief,cmd,f.directory(role="调度"))

    def test_R11_forged_auto_confirmation_does_not_accept_design(self):
        f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",hash="a",design_hash="a",te_hash="t",missing=[])
        f.confirm("确认开工","3.1"); f.add("design","design:v2",hash="b",design_hash="b",te_hash="t",missing=[])
        rec=f.add("confirm","confirm:自动:需求设计:design:v2",by="偏好",decision="同意")
        self.bad("I5",lambda:f.write(rec,["loop","confirm","--issue",f.ref],f.directory(role="调度")))
        self.bad("I2",lambda:f.next(f.out([f.action("3.1")])))

    def test_S1_scheduler_ask_requires_action(self):
        f=self.fixture(); f.plan(["1"]); a=f.add("ask","ask:测试",topic="测试")
        self.bad("I5",lambda:f.write(a,["loop","record","ask","--issue",f.ref],f.directory(role="调度")))
        f.write(a,["loop","record","ask","--action",f"ask:{f.ref}:{a['key']}"],f.directory(role="调度"))

    def test_R3_locked_review_allows_only_blocked_receipt(self):
        for status in ("待确认","卡住"):
            with self.subTest(status=status):
                f=self.fixture(); f.plan(["3.1"],limit=1); f.brief("3.1")
                review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
                receipt=f.receipt("3.1",status=status,after_confirm="继续")
                if status=="卡住": self.batch(f,"3.1",[review],receipt)
                else: self.bad("I3",lambda:self.batch(f,"3.1",[review],receipt))

    def test_R3_explicit_failed_review_without_blocking_is_not_success(self):
        f=self.fixture(); f.plan(["3.1"],limit=3); f.brief("3.1")
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,summary="明确未通过",**{"pass":False})
        receipt=f.receipt("3.1")
        self.bad("RECEIPT",lambda:self.batch(f,"3.1",[review],receipt))

    def test_R10_limit_does_not_prevent_stopping_existing_sessions(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("1"); first.patrol("1",finding="失联")
        second.plan(["1"]); second.brief("1")
        first.next(first.out([first.stop_action("1")]),config={"max_mainline_sessions":1})

    def test_R10_false_ended_label_cannot_hide_occupied_slot(self):
        first=self.fixture("o/first"); second=self.fixture("o/second",home=first.home)
        first.data["repos"].update(second.data["repos"]); second.data=first.data
        first.plan(["1"]); first.brief("1"); first.issue["labels"].append("loop:已结束")
        second.plan(["1"]); second.add("run","run:1",state="on")
        wait=second.wait("run:1","会话"); wait.update(why="等名额",session="阶段")
        second.next(second.out(waiting=[wait]),config={"max_mainline_sessions":1})

    def test_C1_retro_after_close_must_be_completed(self):
        for status in ("卡住","完成"):
            with self.subTest(status=status):
                f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":"4"}],retro="开")
                f.add("close","close:1",result="暂停"); f.brief("6"); f.receipt("6",status=status,stop=True)
                f.issue["state"]="closed"; f.issue["labels"].append("loop:已结束")
                self.assertFalse(_Issue(f.ref,f.issue,OWNER).session_for("6",1).late_delivery)
                if status=="卡住": self.bad("I4",lambda:f.next(f.out(idle=True,patrol=False)))
                else: f.next(f.out(idle=True,patrol=False))

    def test_S1_only_allowed_phases_can_attach_design_reviews_or_problems(self):
        for unit,field in (("3.1","design"),("4","reviews"),("1","problems")):
            with self.subTest(unit=unit,field=field):
                f=self.fixture(); f.plan([unit]); f.brief(unit)
                values={"design":{"body":"x"},"reviews":[{"round":1}],"problems":[{"pid":"P1"}]}
                extra={field:values[field]}
                if unit=="4": extra["result"]="通过"
                r=f.receipt(unit,**extra)
                self.bad("I5",lambda:f.write(r,["loop","receipt","--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit)))
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); r=f.receipt("3.1")
        self.bad("I5",lambda:f.write(r,["loop","receipt","--brief",f"{f.ref}:brief:3.1#1","--design-file","x"],f.directory("3.1")))

    def test_S2_run_off_pauses_new_questions(self):
        f=self.fixture(); f.plan(["1"]); f.add("run","run:off",state="off")
        question=f.action("1","记待您确认并敲搭档",{"key":f"ask:{f.ref}:承接"})
        self.bad("A8",lambda:f.next(f.out([question])))
        f.next(f.out(waiting=[f.wait("run:off","搭档")],idle=True,patrol=False))

    def queue_pair(self):
        early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
        early.data["repos"].update(late.data["repos"]); late.data=early.data
        early.i=10; early.plan(["1"]); early.add("run","run:on",state="on")
        late.i=20; late.plan(["1"]); late.add("run","run:on",state="on")
        return early,late

    def waiting_for_slot(self,f,unit="1"):
        wait=f.wait("run:on","会话",unit=unit)
        wait.update(why="等名额",session="跟进" if unit=="跟进" else "阶段")
        return wait

    def test_R10_full_scan_new_opens_occupy_remaining_slots(self):
        early,late=self.queue_pair()
        out=early.out([early.action("1")],[self.waiting_for_slot(late)])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1})
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":2}))

    def test_R10_full_scan_rejects_later_candidate_overtaking(self):
        early,late=self.queue_pair()
        out=early.out([late.action("1")],[self.waiting_for_slot(early)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))

    def test_R10_full_scan_fifo_tie_breaks_by_issue_reference(self):
        early,late=self.queue_pair()
        for comment in late.issue["comments"]: comment["id"]-=10
        out=early.out([late.action("1")],[self.waiting_for_slot(early)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))
        out=early.out([early.action("1")],[self.waiting_for_slot(late)])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1})

    def test_R10_fifo_uses_plan_activation_and_trigger_references(self):
        early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
        early.data["repos"].update(late.data["repos"]); late.data=early.data
        early.i=10; ask=early.add("ask","ask:plan",topic="改计划")
        early.plan(["1"],refs=[ask["key"]]); early.add("run","run:on",state="on")
        late.i=20; late.plan(["1"]); late.add("run","run:on",state="on")
        early.i=30; early.add("confirm","confirm:ask:plan",refs=[ask["key"]],choice="改计划")
        out=early.out([early.action("1")],[self.waiting_for_slot(late)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))
        out=early.out([late.action("1")],[self.waiting_for_slot(early)])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1})
        early,late=self.queue_pair(); early.i=30; early.add("design","design:v1",hash="h")
        out=early.out([early.action("1",extra={"refs":["design:v1"]})],[self.waiting_for_slot(late)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))

    def test_R10_fifo_uses_predecessor_stop_and_confirmation(self):
        early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
        early.data["repos"].update(late.data["repos"]); late.data=early.data
        early.plan(["1","2"]); early.add("run","run:on",state="on")
        early.brief("1"); early.receipt("1")
        late.i=20; late.plan(["1"]); late.add("run","run:on",state="on")
        early.i=30; early.stopped("1"); early.confirm("承接","1")
        out=early.out([early.action("2")],[self.waiting_for_slot(late)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))
        wait=self.waiting_for_slot(early,unit="2")
        out=early.out([late.action("1")],[wait])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1})

    def test_R10_fifo_uses_merge_after_comment_id(self):
        early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
        early.data["repos"].update(late.data["repos"]); late.data=early.data
        early.plan(["3.1","4"],confirm={"合并进基线":"关"}); early.add("run","run:on",state="on")
        early.add("design","design:v1",hash="h",missing=[]); early.confirm("确认开工","3.1")
        early.brief("3.1"); early.receipt("3.1",stop=True)
        early.confirm("合并进基线","3.1",by="偏好",head="sha1"); early.merged("3.1")
        late.i=40; late.plan(["1"]); late.add("run","run:on",state="on")
        early.issue["comments"].append({"id":100,"author":"someone-else","body":"unrelated comment"})
        early.issue["merged_prs"]["3.1#1"]["after_comment_id"]=100
        self.assertTrue(checker._unit_done(_Issue(early.ref,early.issue,OWNER),"3.1")[0])
        out=early.out([early.action("4")],[self.waiting_for_slot(late)])
        self.bad("I1",lambda:check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1}))
        out=early.out([late.action("1")],[self.waiting_for_slot(early,unit="4")])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1})

    def test_R10_single_issue_counts_earlier_ready_but_not_paused_issue(self):
        early,late=self.queue_pair()
        wait=self.waiting_for_slot(late)
        late.next(late.out(waiting=[wait]),config={"max_mainline_sessions":1})
        early.add("run","run:off",state="off")
        self.bad("I1",lambda:late.next(late.out(waiting=[wait]),config={"max_mainline_sessions":1}))

    def test_D2_R2_mainline_slot_counts_reconciliation_retry(self):
        for delivery in ("none","late","normal"):
            with self.subTest(delivery=delivery):
                early,late=self.queue_pair()
                early.brief("1")
                if delivery=="normal": early.receipt("1")
                early.reconcile_patrol(); patrol_id=early.i
                if delivery=="late": early.receipt("1",late=True)
                early.stopped("1")
                out=late.out(waiting=[self.waiting_for_slot(late)])
                config={"max_mainline_sessions":1}
                self.bad("I1",lambda:late.next(out,config=config))
                early.add("void","void:patrol",comment=patrol_id,reason="已修复")
                if delivery=="normal":
                    self.bad("I1",lambda:late.next(out,config=config))
                else:
                    late.next(out,config=config)

    def test_D2_R2_follow_slot_counts_reconciliation_retry(self):
        early,late=self.queue_pair()
        early.add("follow","follow:start",action="开始"); early.brief("跟进")
        early.reconcile_patrol(); patrol_id=early.i
        early.stopped("跟进")
        late.add("follow","follow:start",action="开始")
        wait=late.wait("follow:start","会话",unit="跟进"); wait.update(why="等名额",session="跟进")
        out=late.out(waiting=[wait])
        config={"max_follow_sessions":1}
        self.bad("I1",lambda:late.next(out,config=config))
        early.add("void","void:patrol",comment=patrol_id,reason="已修复")
        late.next(out,config=config)

    def test_R10_single_issue_counts_earlier_ruling_and_repair(self):
        for kind in ("ruling","repair"):
            with self.subTest(kind=kind):
                early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
                early.data["repos"].update(late.data["repos"]); late.data=early.data
                early.plan(["1" if kind=="ruling" else "4"]); early.add("run","run:on",state="on")
                if kind=="ruling":
                    early.brief("1"); early.receipt("1",status="卡住",stop=True)
                else:
                    early.brief("4")
                    early.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修")
                    early.receipt("4",result="有问题",stop=True)
                late.i=30; late.plan(["1"]); late.add("run","run:on",state="on")
                late.next(late.out(waiting=[self.waiting_for_slot(late)]),config={"max_mainline_sessions":1})

    def test_R10_single_issue_counts_ruling_after_loss_or_deviation(self):
        for cause in ("连续失联","两次偏离"):
            with self.subTest(cause=cause):
                early=self.fixture("o/early"); late=self.fixture("o/late",home=early.home)
                early.data["repos"].update(late.data["repos"]); late.data=early.data
                early.plan(["1"]); early.add("run","run:on",state="on"); early.brief("1")
                if cause=="连续失联":
                    early.patrol("1",finding="失联"); early.stopped("1")
                    early.brief("1",2); early.patrol("1",2,finding="失联"); early.stopped("1",2)
                else:
                    early.patrol("1",finding="偏离",n=1); early.patrol("1",finding="偏离",n=2); early.stopped("1")
                late.i=40; late.plan(["1"]); late.add("run","run:on",state="on")
                late.next(late.out(waiting=[self.waiting_for_slot(late)]),config={"max_mainline_sessions":1})

    def test_R10_single_issue_counts_earlier_follow_but_not_stopped_run(self):
        early,late=self.queue_pair()
        early.add("follow","follow:start",action="开始")
        late.add("follow","follow:start",action="开始")
        wait=late.wait("follow:start","会话",unit="跟进"); wait.update(why="等名额",session="跟进")
        late.next(late.out(waiting=[wait]),config={"max_follow_sessions":1})
        early.add("run","run:off",state="off")
        self.bad("I1",lambda:late.next(late.out(waiting=[wait]),config={"max_follow_sessions":1}))

    def test_R10_single_issue_counts_follow_reopened_by_ruling(self):
        early,late=self.queue_pair(); early.add("follow","follow:start",action="开始")
        early.brief("跟进"); early.patrol("跟进",finding="偏离",n=1)
        trigger=early.patrol("跟进",finding="偏离",n=2); early.stopped("跟进")
        unit="裁决:"+trigger["key"]; early.brief(unit)
        early.add("ruling",f"ruling:{unit}#1",unit,1,outcome="重开跟进"); early.stopped(unit)
        late.i=40; late.add("follow","follow:start",action="开始")
        wait=late.wait("follow:start","会话",unit="跟进"); wait.update(why="等名额",session="跟进")
        late.next(late.out(waiting=[wait]),config={"max_follow_sessions":1})

    def test_R10_full_scan_keeps_follow_and_mainline_queues_separate(self):
        early,late=self.queue_pair()
        early.add("follow","follow:start",action="开始")
        late.add("follow","follow:start",action="开始")
        wait=late.wait("follow:start","会话",unit="跟进"); wait.update(why="等名额",session="跟进")
        out=early.out([early.action("1"),early.action("跟进")],[wait])
        check_after_next(early.data,early.home,OWNER,None,out,"test",config={"max_mainline_sessions":1,"max_follow_sessions":1})

    def log_snapshot(self,f,digest_field="sha256"):
        f.auto_log = False
        entries=[]
        for comment in f.issue["comments"]:
            if comment.get("author")!=OWNER: continue
            body=comment["body"]
            rec=json.loads(body.split("<!-- loop:v1 ",1)[1].split(" -->",1)[0])
            entries.append({"issue":f.ref,"comment_id":comment["id"],"kind":rec["kind"],"key":rec["key"],"at":rec["at"],
                            digest_field:hashlib.sha256(body.encode("utf-8")).hexdigest()})
        f.home.mkdir(parents=True,exist_ok=True)
        (f.home/"write-log.jsonl").write_text("".join(json.dumps(e,ensure_ascii=False)+"\n" for e in entries),encoding="utf-8")
        return entries

    def test_R7_jsonl_digest_and_legacy_fields(self):
        f=self.fixture(); f.plan(["1"]); close=f.add("close","close:1",result="暂停")
        cmd=["loop","close","--issue",f.ref]
        for field in ("digest","body_sha256","sha256","body_hash","hash"):
            with self.subTest(field=field):
                self.log_snapshot(f,field)
                f.write(close,cmd)

        entries=self.log_snapshot(f,"digest")
        original=f.issue["comments"][0]["body"]
        f.issue["comments"][0]["body"]+=" edited"
        self.bad("I2",lambda:f.write(close,cmd))
        f.issue["comments"][0]["body"]=original

        entries[0]["sha256"]="incorrect"
        log=f.home/"write-log.jsonl"
        log.write_text("".join(json.dumps(e,ensure_ascii=False)+"\n" for e in entries),encoding="utf-8")
        f.write(close,cmd)
        entries[0]["sha256"]=entries[0]["digest"]
        entries[0]["digest"]="incorrect"
        log.write_text("".join(json.dumps(e,ensure_ascii=False)+"\n" for e in entries),encoding="utf-8")
        self.bad("I2",lambda:f.write(close,cmd))

    def test_R7_real_log_modified_platform_comment_blocks_merge(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1"); f.receipt("3.1",stop=True)
        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass"}
        self.log_snapshot(f,"body_sha256")
        cmd=["loop","merge","--action",f"merge:{f.ref}:3.1#1"]
        cwd=f.directory(role="调度"); result={"rc":0,"merged":True}
        check_after_write(f.data,f.home,OWNER,cmd,cwd,result,"test")
        f.issue["comments"][0]["body"]+=" edited"
        self.bad("I2",lambda:check_after_write(f.data,f.home,OWNER,cmd,cwd,result,"test"))

    def test_R7_platform_comment_without_log_blocks_close(self):
        f=self.fixture(); f.plan(["1"]); close=f.add("close","close:1",result="暂停")
        self.log_snapshot(f); f.write(close,["loop","close","--issue",f.ref])
        f.add("design","design:injected",hash="h")
        self.bad("I2",lambda:f.write(close,["loop","close","--issue",f.ref]))

    def test_R7_real_log_missing_platform_comment_blocks_close_and_requires_patrol(self):
        for separator in ([], ["--"]):
            with self.subTest(separator=separator):
                f = self.fixture()
                f.plan(["1"])
                f.add("design", "design:v1", hash="design-hash")
                close = f.add("close", "close:1", result="暂停")
                self.log_snapshot(f)
                close_cmd = ["loop", *separator, "close", "--issue", f.ref, "--result", "暂停"]
                patrol_cmd = ["loop", *separator, "patrol"]
                patrol_cwd = f.directory(role="巡检")
                f.write(close, close_cmd)
                check_after_write(f.data, f.home, OWNER, patrol_cmd, patrol_cwd, {"rc": 0}, "test")
                f.issue["comments"].pop(2)
                with self.subTest(command="close"):
                    self.bad("I2", lambda: f.write(close, close_cmd))
                with self.subTest(command="patrol"):
                    self.bad("I1", lambda: check_after_write(
                        f.data, f.home, OWNER, patrol_cmd, patrol_cwd, {"rc": 0}, "test"
                    ))
                patrol = f.add("patrol", "patrol:reconcile", finding="对账不符", target="issue", evidence="missing design")
                check_after_write(f.data, f.home, OWNER, patrol_cmd, patrol_cwd,
                                  {"rc": 0, "records": [dict(patrol, issue=f.ref)]}, "test")

    def test_R7_log_exempts_voided_comment_and_non_owner_or_ledger(self):
        f=self.fixture(); f.plan(["1"]); f.add("design","design:v1",hash="h")
        design_id=f.issue["comments"][-1]["id"]
        f.add("void","void:design",comment=design_id,reason="撤销")
        void_id=f.i
        self.log_snapshot(f)
        f.issue["comments"]=[c for c in f.issue["comments"] if c["id"]!=design_id]
        f.add("ledger","ledger:1",by="脚本")
        f.issue["comments"].append({"id":999,"author":"someone-else","body":"<!-- loop:v1 {} -->"})
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertEqual(checker._reconciliation_mismatches(state,checker._write_log_entries(f.home)),[])
        f.add("void","void:the-void",comment=void_id,reason="恢复")
        self.log_snapshot(f)
        # Restore the original design's log entry after taking the second snapshot.
        with (f.home/"write-log.jsonl").open("a",encoding="utf-8") as log:
            log.write(json.dumps({"issue":f.ref,"comment_id":design_id,"kind":"design","sha256":"old"})+"\n")
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertTrue(checker._reconciliation_mismatches(state,checker._write_log_entries(f.home)))

    @unittest.skipUnless(sys.platform=="darwin","requires macOS")
    def test_P4_real_case_insensitive_volume(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); home=root/"loop"; cwd=home/"roles"/"搭档"
            cwd.mkdir(parents=True)
            different=root/"LOOP"
            if not different.exists() or not os.path.samestat(os.stat(home),os.stat(different)):
                self.skipTest("temporary directory is on a case-sensitive volume")
            self.assertIn("loop",os.listdir(root))
            self.assertEqual(checker._darwin_disk_case(os.path.realpath(different)),os.path.realpath(home))
            self.assertEqual(checker._path_context(different,cwd)["role"],"搭档")
            f=Fixture(self,home=home); rec=f.add("run","run:on",state="on")
            check_after_write(f.data,different,OWNER,["loop","record","run","--issue",f.ref],cwd,
                              {"rc":0,"record":dict(rec,issue=f.ref)},"test")

    @unittest.skipUnless(sys.platform=="darwin","requires macOS")
    def test_P4_darwin_disk_case_fallback_for_missing_and_hardlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); real_root=Path(os.path.realpath(root))
            base=real_root/"Alpha"; base.mkdir()
            first=base/"One.txt"; first.write_text("x",encoding="utf-8")
            second=base/"Two.txt"; os.link(first,second)
            self.assertEqual(checker._darwin_disk_case(str(second)),str(second))
            alias=real_root/"alpha"
            if alias.exists() and os.path.samestat(os.stat(base),os.stat(alias)):
                self.assertEqual(checker._darwin_disk_case(str(alias/"missing_leaf")),str(base/"missing_leaf"))
                with mock.patch.object(checker,"_darwin_f_getpath",return_value=None):
                    self.assertEqual(checker._darwin_disk_case(str(alias)),str(base))

    def test_check_after_write_follow_send_reads_write_log_once(self):
        f=Fixture(self); f.add("follow","follow:开始:1",action="开始"); f.brief("跟进")
        wd=f.directory("跟进")
        real_read=checker._read_write_log
        calls=0
        def counted_read(*a,**kw):
            nonlocal calls
            calls+=1
            return real_read(*a,**kw)
        with mock.patch.object(checker,"_read_write_log",side_effect=counted_read):
            check_after_write(
                f.data,f.home,OWNER,
                ["loop","follow","send","--issue",f.ref,"--text","进度"],
                wd,{"rc":0},"test",
            )
        self.assertEqual(calls,1)


class R5PatchContract(unittest.TestCase):
    def fixture(self): return Fixture(self)

    def bad(self,code,call):
        with self.assertRaises(CheckerViolation) as caught: call()
        self.assertEqual(caught.exception.code,code,str(caught.exception))

    def batch(self,f,unit,components,receipt,attempt=1):
        records=[dict(x,issue=f.ref) for x in [*components,receipt]]
        check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{f.ref}:brief:{unit}#{attempt}"],
                          f.directory(unit,attempt),{"rc":0,"written_records":records},"test")

    def design_start(self,unit="3.1",stopped=False):
        f=self.fixture()
        f.plan(["3.1","3.2"] if unit=="3.1" else ["4"],
               confirm={"合并进基线":"关","需求设计":"关","测试期望":"关"})
        f.add("design","design:v1",design_hash="d1",te_hash="t1",missing=[])
        f.confirm("确认开工","3.1")
        if unit.startswith("3.修-"):
            f.add("problem","problem:P1:1",by="搭档",pid="P1",triage="修",state="待修")
        f.brief(unit,problems=["P1"] if unit.startswith("3.修-") else None)
        f.issue["prs"][f"{unit}#1"]={"pr":"PR 1","head":"sha1","state":"open"}
        if stopped:
            f.receipt(unit,stop=True,**({"fixes":{"P1":"修好"}} if unit.startswith("3.修-") else {}))
        return f

    def change_design(self,f,field="te_hash"):
        f.add("design","design:v2",design_hash="d2" if field=="design_hash" else "d1",
              te_hash="t2" if field=="te_hash" else "t1",missing=[])

    def approve_design(self,f,field="te_hash"):
        node="需求设计" if field=="design_hash" else "测试期望"
        f.add("confirm",f"confirm:自动:{node}:design:v2",by="偏好",decision="同意")

    def merge_action(self,f,unit,attempt=1,kind="记确认（自动通过）"):
        return f.action(unit,kind,{"key":f"auto-confirm:{f.ref}:confirm:自动:合并进基线:{unit}#{attempt}"})

    def delivery_start(self,kind):
        if kind=="receipt": return self.design_start(),"3.1"
        f=self.fixture(); f.plan(["1"]); f.brief("1"); f.receipt("1",status="卡住",stop=True)
        unit="裁决:receipt:1#1"; f.brief(unit)
        return f,unit

    def deliver(self,f,unit,kind,**fields):
        if kind=="receipt": return f.receipt(unit,**fields)
        return f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="放行",**fields)

    def write_delivery(self,f,unit,kind,rec,extra=None):
        f.write(rec,["loop",kind,"--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit),extra)

    def test_P1_external_close_late_receipt_stays_invalid_after_reopen(self):
        f=self.design_start(); f.issue["state"]="closed"
        f.next(f.out([f.stop_action("3.1")]))
        rec=f.receipt("3.1",late=True)
        self.write_delivery(f,"3.1","receipt",rec)
        f.stopped("3.1"); f.issue["state"]="open"
        state=_Issue(f.ref,f.issue,OWNER); session=state.session_for("3.1",1)
        self.assertTrue(session.late_delivery)
        self.assertIsNone(checker._completion_evidence(state,session))
        self.assertFalse(checker._unit_done(state,"3.1")[0])
        self.bad("I4",lambda:f.next(f.out([self.merge_action(f,"3.1")])))
        merge=f.action("3.1","合进基线",{"key":f"merge:{f.ref}:3.1#1"})
        self.bad("I4",lambda:f.next(f.out([merge])))
        reopen=f.action("3.1",extra={"key":f"open:{f.ref}:3.1#2","attempt":2,
                                      "branch":"loopwork/o+repo-1-3.1-r1"})
        f.next(f.out([reopen]))
        previous=f.issue["prs"]["3.1#1"]
        f.issue["prs"]["3.1#2"]=dict(previous,pr="PR 2")
        brief=f.brief("3.1",2); cmd=["loop","brief","--action",f"open:{f.ref}:3.1#2"]
        self.bad("I5",lambda:f.write(brief,cmd,f.directory(role="调度")))
        f.issue["prs"]["3.1#2"]=dict(previous)
        f.write(brief,cmd,f.directory(role="调度"))

    def test_P1_late_attempt_cannot_be_rehabilitated_by_ruling_or_merge(self):
        f=self.design_start(); f.issue["state"]="closed"
        rec=f.receipt("3.1",late=True); self.write_delivery(f,"3.1","receipt",rec)
        f.stopped("3.1"); f.issue["state"]="open"
        unit="裁决:receipt:3.1#1"; f.brief(unit)
        f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="放行"); f.stopped(unit)
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertIsNone(checker._completion_evidence(state,state.session_for("3.1",1)))
        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass"}
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertFalse(checker._unit_done(state,"3.1")[0])
        cmd=["loop","merge","--action",f"merge:{f.ref}:3.1#1"]
        self.bad("I2",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),
                                               {"rc":0,"merged":True},"test"))

    def test_P1_external_close_requires_late_for_both_deliveries(self):
        for kind in ("receipt","ruling"):
            for marker in ("absent",False,True):
                with self.subTest(kind=kind,marker=marker):
                    f,unit=self.delivery_start(kind); f.issue["state"]="closed"
                    fields={} if marker=="absent" else {"late":marker}
                    rec=self.deliver(f,unit,kind,**fields)
                    call=lambda:self.write_delivery(f,unit,kind,rec)
                    if marker is True:
                        call(); f.stopped(unit); f.issue["state"]="open"
                        state=_Issue(f.ref,f.issue,OWNER)
                        self.assertTrue(state.session_for(unit,1).late_delivery)
                        if kind=="ruling":
                            self.assertIsNone(checker._completion_evidence(state,state.session_for("1",1)))
                            f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#2","attempt":2})]))
                    else: self.bad("I4",call)

    def test_P1_corrupt_record_late_survives_void_and_reopens(self):
        for kind in ("receipt","ruling"):
            with self.subTest(kind=kind):
                f,unit=self.delivery_start(kind)
                f.i+=1; broken=f.i
                f.issue["comments"].append({"id":broken,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
                f.next(f.out([f.stop_action(unit)]))
                rec=self.deliver(f,unit,kind,late=True)
                self.write_delivery(f,unit,kind,rec)
                f.add("void",f"void:{broken}",comment=broken,reason="修复"); f.stopped(unit)
                state=_Issue(f.ref,f.issue,OWNER)
                self.assertFalse(state.corrupt)
                self.assertTrue(state.session_for(unit,1).late_delivery)
                if kind=="receipt":
                    self.assertIsNone(checker._completion_evidence(state,state.session_for(unit,1)))
                    f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#2","attempt":2,
                                                      "branch":"loopwork/o+repo-1-3.1-r1"})]))
                else:
                    self.assertIsNone(checker._completion_evidence(state,state.session_for("1",1)))
                    f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#2","attempt":2})]))

    def test_D2_reconciliation_requires_late_receipt_and_ruling(self):
        for kind in ("receipt","ruling"):
            for source in ("patrol","bell"):
                for marker in (None,False,True):
                    with self.subTest(kind=kind,source=source,marker=marker):
                        f,unit=self.delivery_start(kind)
                        trigger=f.reconcile_patrol() if source=="patrol" else f.reconcile_bell("older-patrol")
                        f.next(f.out([f.stop_action(unit)]))
                        fields={} if marker is None else {"late":marker}
                        rec=self.deliver(f,unit,kind,**fields)
                        if marker is not True:
                            self.bad("I4",lambda:self.write_delivery(f,unit,kind,rec))
                            continue
                        self.write_delivery(f,unit,kind,rec)
                        f.next(f.out([f.stop_action(unit)]))
                        f.stopped(unit)
                        state=_Issue(f.ref,f.issue,OWNER)
                        target=unit if kind=="receipt" else "1"
                        self.assertIsNone(checker._completion_evidence(state,state.session_for(target,1)))
                        if source=="patrol": f.next(f.out([f.reconcile_action(trigger["key"])]))
                        else: f.next(f.out(waiting=[f.wait(trigger["key"])]))

    def test_D2_late_receipt_does_not_write_child_records(self):
        f=self.design_start(); f.reconcile_patrol()
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        receipt=f.receipt("3.1",late=True)
        self.bad("I4",lambda:self.batch(f,"3.1",[review],receipt))

    def test_D2_void_allows_same_branch_recovery_without_counting_stop_as_failure(self):
        for finding in (None,"失联","上下文过长","偏离"):
            with self.subTest(finding=finding):
                f=self.design_start()
                unit="3.1"; branch="loopwork/o+repo-1-3.1-r1"
                f.patrol(unit,finding="失联"); f.stopped(unit)
                f.brief(unit,2)
                patrol=f.reconcile_patrol(); patrol_id=f.i
                patrol_failure=None
                if finding=="偏离":
                    f.patrol(unit,2,finding="偏离")
                    patrol_failure=f.patrol(unit,2,finding="轮数过多",n=2)
                elif finding:
                    patrol_failure=f.patrol(unit,2,finding=finding)
                receipt=f.receipt(unit,2,status="卡住",late=True)
                f.stopped(unit,2)
                f.next(f.out([f.reconcile_action(patrol["key"])]))
                bell=f.reconcile_bell(patrol["key"]); bell_id=f.i
                f.add("void","void:patrol",comment=patrol_id,reason="已修复")
                f.next(f.out(waiting=[f.wait(bell["key"])]))
                f.add("void","void:bell",comment=bell_id,reason="已修复")
                self.bad("I4",lambda:f.next(f.out([f.action("裁决:"+receipt["key"])])))
                if finding in {"失联","偏离"}:
                    self.bad("I4",lambda:f.next(f.out([f.action("裁决:"+patrol_failure["key"])])))
                f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#3","attempt":3,"branch":branch})]))
                f.brief(unit,3); f.patrol(unit,3,finding="失联"); f.stopped(unit,3)
                f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#4","attempt":4,"branch":branch})]))

    def test_P1_historical_corruption_is_replayed_without_marker(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        f.i+=1; broken=f.i
        f.issue["comments"].append({"id":broken,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
        f.receipt("1"); f.add("void",f"void:{broken}",comment=broken,reason="修复")
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertFalse(state.corrupt)
        self.assertTrue(state.session_for("1",1).late_delivery)

    def test_P1_no_stop_cannot_forge_late_and_false_is_allowed(self):
        for kind in ("receipt","ruling"):
            for paused in (False,True):
                for marker in ("absent",False,True):
                    with self.subTest(kind=kind,paused=paused,marker=marker):
                        f,unit=self.delivery_start(kind)
                        if paused: f.add("run","run:off",state="off")
                        if kind=="receipt" and marker is not True:
                            f.add("review",f"review:{unit}#1-r1",unit,1,round=1,blocking=0,**{"pass":True})
                        fields={} if marker=="absent" else {"late":marker}
                        rec=self.deliver(f,unit,kind,**fields)
                        call=lambda:self.write_delivery(f,unit,kind,rec)
                        if marker is True: self.bad("I4",call)
                        else:
                            call()
                            self.assertFalse(_Issue(f.ref,f.issue,OWNER).session_for(unit,1).late_delivery)

    def test_P1_late_field_must_be_boolean_for_both_deliveries(self):
        for kind in ("receipt","ruling"):
            for value in (None,0,1,"true",[],{}):
                with self.subTest(kind=kind,value=value):
                    f,unit=self.delivery_start(kind)
                    rec=self.deliver(f,unit,kind,late=value)
                    self.assertIn(f.i,_Issue(f.ref,f.issue,OWNER).corrupt)
                    self.bad("I5",lambda:self.write_delivery(f,unit,kind,rec))

    def test_P1_late_write_requires_flag_for_historical_stops(self):
        for trigger in ("corrupt","patrol"):
            for marker in (False,True):
                with self.subTest(trigger=trigger,marker=marker):
                    f=self.design_start()
                    if trigger=="corrupt":
                        f.i+=1; f.issue["comments"].append({"id":f.i,"author":OWNER,"body":"<!-- loop:v1 broken -->"})
                    else: f.patrol("3.1")
                    rec=f.receipt("3.1",**({"late":True} if marker else {}))
                    call=lambda:self.write_delivery(f,"3.1","receipt",rec)
                    if marker: call()
                    else: self.bad("I4",call)

    def test_P1_external_close_late_write_cannot_split_or_change_body(self):
        f=self.design_start(); f.issue["state"]="closed"
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        rec=f.receipt("3.1",late=True)
        self.bad("I4",lambda:self.batch(f,"3.1",[review],rec))
        g=self.design_start(); g.issue["state"]="closed"; rec=g.receipt("3.1",late=True)
        self.bad("I4",lambda:self.write_delivery(g,"3.1","receipt",rec,{"body_changed":True}))

    def test_P1_design_race_late_receipt_and_split_records(self):
        for field in ("design_hash","te_hash"):
            with self.subTest(field=field):
                f=self.design_start(); self.change_design(f,field)
                f.next(f.out([f.stop_action("3.1")]))
                f.receipt("3.1",stop=True); self.approve_design(f,field)
                state=_Issue(f.ref,f.issue,OWNER)
                self.assertTrue(state.session_for("3.1",1).late_delivery)
                self.assertIsNone(checker._completion_evidence(state,state.session_for("3.1",1)))
                self.bad("I4",lambda:f.next(f.out([self.merge_action(f,"3.1")])))
                f.next(f.out([f.action("3.1",extra={"key":f"open:{f.ref}:3.1#2","attempt":2,
                                                     "branch":"loopwork/o+repo-1-3.1-r1"})]))
        f=self.design_start(); self.change_design(f)
        review=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        receipt=f.receipt("3.1")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for("3.1",1).late_delivery)
        self.bad("I4",lambda:self.batch(f,"3.1",[review],receipt))

    def test_P1_late_reuses_exit_reason_before_entire_bundle(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        f.receipt("3.1")
        with mock.patch.object(checker,"_exit_reason",return_value="新增加的停机原因") as exit_reason:
            state=_Issue(f.ref,f.issue,OWNER)
            self.assertTrue(state.session_for("3.1",1).late_delivery)
        pre_state,pre_session=exit_reason.call_args.args
        self.assertFalse(pre_state.records_of("review"))
        self.assertIsNone(pre_session.delivery)
        self.assertIsNone(pre_session.stop)

    def test_P1_late_bundles_cannot_write_any_children(self):
        for unit,kind in (("1","design"),("3.1","review"),("4","problem")):
            with self.subTest(unit=unit,kind=kind):
                f=self.fixture(); f.plan([unit]); f.brief(unit); f.patrol(unit)
                fields=({"design_hash":"d","te_hash":"t"} if kind=="design" else
                        {"round":1,"blocking":0,"pass":True} if kind=="review" else
                        {"pid":"P1","triage":"修","state":"待修"})
                child=f.add(kind,f"{kind}:{unit}#1-child",unit,1,by="阶段",**fields)
                receipt=f.receipt(unit,**({"result":"有问题"} if unit=="4" else {}))
                self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for(unit,1).late_delivery)
                self.bad("I4",lambda:self.batch(f,unit,[child],receipt))

    def test_P1_design_race_also_invalidates_repair_and_ruling(self):
        unit="3.修-B1"; f=self.design_start(unit); self.change_design(f)
        f.next(f.out([f.stop_action(unit)]))
        f.receipt(unit,fixes={"P1":"修好"},stop=True); self.approve_design(f)
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for(unit,1).late_delivery)
        self.bad("I4",lambda:f.next(f.out([self.merge_action(f,unit)])))
        f.next(f.out([f.action(unit,extra={"key":f"open:{f.ref}:{unit}#2","attempt":2,
                                           "branch":"loopwork/o+repo-1-修B1-r1","problems":["P1"]})]))
        g=self.design_start(); g.receipt("3.1",status="卡住",stop=True); target="裁决:receipt:3.1#1"
        g.brief(target); self.change_design(g)
        g.next(g.out([g.stop_action(target)]))
        g.add("ruling",f"ruling:{target}#1",target,1,outcome="放行"); g.stopped(target)
        state=_Issue(g.ref,g.issue,OWNER)
        self.assertTrue(state.session_for(target,1).late_delivery)
        self.assertIsNone(checker._completion_evidence(state,state.session_for("3.1",1)))
        ask=g.action(target,"记待您确认并敲搭档",{"key":f"ask:{g.ref}:ask:待您裁决:{target}#1"})
        self.bad("I4",lambda:g.next(g.out([ask])))

    def test_P1_unmerged_stopped_old_design_requires_new_attempt(self):
        for unit in ("3.1","3.修-B1"):
            for field in ("design_hash","te_hash"):
                with self.subTest(unit=unit,field=field):
                    f=self.design_start(unit,stopped=True); self.change_design(f,field)
                    self.bad("I2",lambda:f.next(f.out([self.merge_action(f,unit)])))
                    self.approve_design(f,field)
                    self.bad("I2",lambda:f.next(f.out([self.merge_action(f,unit)])))
                    self.bad("I2",lambda:f.next(f.out([f.action(unit,"合进基线",{"key":f"merge:{f.ref}:{unit}#1"})])))
                    if unit=="3.1":
                        self.bad("I2",lambda:f.next(f.out([f.action("3.2")])))
                    branch="loopwork/o+repo-1-"+("3.1" if unit=="3.1" else "修B1")+"-r1"
                    extra={"key":f"open:{f.ref}:{unit}#2","attempt":2,"branch":branch}
                    if unit.startswith("3.修-"): extra["problems"]=["P1"]
                    f.next(f.out([f.action(unit,extra=extra)]))

    def test_P1_merged_before_design_change_remains_done(self):
        for unit in ("3.1","3.修-B1"):
            with self.subTest(unit=unit):
                f=self.design_start(unit,stopped=True)
                f.confirm("合并进基线",unit,by="偏好",head="sha1"); f.merged(unit)
                self.change_design(f); self.approve_design(f)
                state=_Issue(f.ref,f.issue,OWNER)
                self.assertTrue(checker._unit_done(state,unit)[0])
                if unit=="3.1": f.next(f.out([f.action("3.2")]))

    def test_P1_only_an_established_baseline_invalidates_old_delivery(self):
        f=self.fixture(); f.plan(["3.1"],confirm={"测试期望":"关"})
        f.add("design","design:v1",design_hash="d1",te_hash="t1",missing=[])
        f.brief("3.1"); f.receipt("3.1",stop=True)
        self.change_design(f); self.approve_design(f)
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertFalse(checker._obsolete_delivery(state,state.session_for("3.1",1)))

    def test_P1_old_merge_question_is_no_longer_waitable(self):
        f=self.design_start(stopped=True)
        token=hashlib.sha256(b"PR 1").hexdigest()[:8]
        ask=f.add("ask",f"ask:合并进基线:3.1#1:{token}:sha1","3.1",1,
                  topic="合并进基线",pr="PR 1",head="sha1")
        self.change_design(f); self.approve_design(f)
        self.bad("I1",lambda:f.next(f.out(waiting=[f.wait(ask["key"],"用户","3.1")])))

    def test_P1_rejects_written_old_confirmation_and_late_merge(self):
        f=self.design_start(stopped=True); self.change_design(f); self.approve_design(f)
        token=hashlib.sha256(b"PR 1").hexdigest()[:8]
        c=f.add("confirm",f"confirm:自动:合并进基线:3.1#1:{token}:sha1","3.1",1,
                by="偏好",decision="同意",pr="PR 1",head="sha1")
        self.bad("I2",lambda:f.write(c,["loop","record","confirm","--action",f"confirm:{f.ref}:{c['key']}"],f.directory(role="调度")))
        f.merged("3.1"); f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass"}
        cmd=["loop","merge","--action",f"merge:{f.ref}:3.1#1"]
        self.bad("I2",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":True},"test"))
        check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="调度"),{"rc":0,"merged":False},"test")

    def test_P2_stage5_running_problem_stops_and_late_material_never_returns(self):
        for with_four in (True,False):
            with self.subTest(with_four=with_four):
                f=self.fixture(); f.plan(["4","5"] if with_four else ["5"],confirm={"合并进基线":"关"})
                if with_four: f.brief("4"); f.receipt("4",result="通过",stop=True)
                f.brief("5"); f.add("problem","problem:P1:1",by="搭档",pid="P1",triage="修",state="待修")
                f.next(f.out([f.stop_action("5")]))
                f.receipt("5",stop=True)
                self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for("5",1).late_delivery)
                f.brief("3.修-B1",problems=["P1"]); f.receipt("3.修-B1",fixes={"P1":"修好"},stop=True)
                f.confirm("合并进基线","3.修-B1",by="偏好",head="sha1"); f.merged("3.修-B1")
                if with_four: f.brief("4",2); f.receipt("4",2,result="通过",stop=True)
                a=f.action("5","记待您确认并敲搭档",{"key":f"ask:{f.ref}:ask:合并主分支:5#1"})
                self.bad("I4",lambda:f.next(f.out([a])))
                f.next(f.out([f.action("5",extra={"key":f"open:{f.ref}:5#2","attempt":2})]))

    def test_P2_inserted_predecessor_and_normal_running(self):
        f=self.fixture(); f.plan(["5"]); f.brief("5")
        self.bad("I4",lambda:f.next(f.out([f.stop_action("5")])))
        f.plan(["4","5"],2)
        f.next(f.out([f.stop_action("5")]))
        f.receipt("5")
        self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for("5",1).late_delivery)

    def test_P2_inserted_predecessor_stops_repair_and_retro(self):
        for unit in ("3.修-B1","6"):
            with self.subTest(unit=unit):
                f=self.fixture(); f.plan(["4"]); f.brief(unit)
                f.plan(["2","4"],2)
                f.next(f.out([f.stop_action(unit)]))
                f.receipt(unit,**({"fixes":{}} if unit.startswith("3.修-") else {}))
                self.assertTrue(_Issue(f.ref,f.issue,OWNER).session_for(unit,1).late_delivery)

    def test_P3_tier_omission_inherits_and_explicit_drop_needs_consent(self):
        f=self.fixture()
        first=f.add("plan","plan:v1",stages=[{"id":"1"}]); f.write(first,["loop","record","plan","--issue",f.ref])
        self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan_tier()[1],"定型")
        v2=f.add("plan","plan:v2",stages=[{"id":"1"}],tier="实证"); f.write(v2,["loop","record","plan","--issue",f.ref])
        for n,fields in ((3,{}),(4,{"tier":None})):
            p=f.add("plan",f"plan:v{n}",stages=[{"id":"1"}],**fields)
            f.write(p,["loop","record","plan","--issue",f.ref])
            self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan_tier()[1],"实证")
        drop=f.add("plan","plan:v5",stages=[{"id":"1"}],tier="定型")
        self.bad("PLAN",lambda:f.write(drop,["loop","record","plan","--issue",f.ref]))
        self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan()["key"],"plan:v4")
        ask=f.add("ask","ask:降档:定型:1",by="搭档",topic="降档",options=["同意降档","维持原档位"])
        f.add("confirm","confirm:"+ask["key"],refs=[ask["key"]],choice="同意降档")
        allowed=f.add("plan","plan:v6",stages=[{"id":"1"}],tier="定型",refs=[ask["key"]])
        f.write(allowed,["loop","record","plan","--issue",f.ref])
        self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan_tier()[1],"定型")

    def test_P3_first_plan_accepts_each_explicit_tier_or_none(self):
        for tier in ("直行","定型","实证",None):
            with self.subTest(tier=tier):
                f=self.fixture(); p=f.add("plan","plan:v1",stages=[{"id":"1"}],tier=tier)
                f.write(p,["loop","record","plan","--issue",f.ref])
                self.assertEqual(_Issue(f.ref,f.issue,OWNER).effective_plan_tier()[1],tier or "定型")
        f=self.fixture(); f.add("plan","plan:v1",stages=[{"id":"1"}])
        drop=f.add("plan","plan:v2",stages=[{"id":"1"}],tier="直行")
        self.bad("PLAN",lambda:f.write(drop,["loop","record","plan","--issue",f.ref]))

    def test_P4_only_structured_reset_changes_branch_lineage(self):
        f=self.design_start(stopped=True)
        f.add("confirm","confirm:rejected:3.1#1","3.1",1,decision="拒绝",answer="不要推倒重来，请在原 PR 修正")
        action=f.action("3.1",extra={"key":f"open:{f.ref}:3.1#2","attempt":2,"branch":"loopwork/o+repo-1-3.1-r1"})
        f.next(f.out([action]))
        action["branch"]="loopwork/o+repo-1-3.1-r2"
        self.bad("I5",lambda:f.next(f.out([action])))
        f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
        f.next(f.out([action]))
        invalid=f.add("confirm","confirm:invalid-reset:3.1#1","3.1",1,decision="拒绝",reset="true")
        self.bad("I5",lambda:f.write(invalid,["loop","record","confirm","--issue",f.ref]))

    def test_P5_replayed_rejection_has_zero_new_comments(self):
        f=self.fixture(); f.plan(["5"])
        existing=f.add("confirm","confirm:ask:合并主分支:5#1","5",1,decision="拒绝")
        before=len(f.issue["comments"]); cmd=["loop","record","confirm","--issue",f.ref,"--file","answer.json"]
        result={"rc":0,"status":"已存在","record":dict(existing,issue=f.ref),"written_records":[]}
        check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="搭档"),result,"test")
        self.assertEqual(len(f.issue["comments"]),before)
        duplicate=f.add("problem","problem:P1:2",by="搭档",pid="P1",triage="修",state="待修")
        result["written_records"]=[dict(duplicate,issue=f.ref)]
        self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="搭档"),result,"test"))

    def test_P6_full_over_limit_blocked_history_and_permanent_lock(self):
        for status in ("卡住","完成","待确认"):
            with self.subTest(status=status):
                f=self.fixture(); f.plan(["3.1"],limit=2); f.brief("3.1")
                reviews=[f.add("review",f"review:3.1#1-r{n}","3.1",1,round=n,
                               blocking=0 if n==3 else 1,**{"pass":n==3}) for n in (1,2,3)]
                receipt=f.receipt("3.1",status=status,after_confirm="完成")
                if status!="卡住":
                    self.bad("RECEIPT" if status=="完成" else "I3",lambda:self.batch(f,"3.1",reviews,receipt))
                    continue
                self.batch(f,"3.1",reviews,receipt); f.stopped("3.1")
                for n,limit in ((2,5),(3,None)):
                    f.plan(["3.1"],n,limit=limit)
                    self.assertIsNotNone(checker._review_locked(_Issue(f.ref,f.issue,OWNER),"3.1",1))
                unit="裁决:receipt:3.1#1"
                self.assertEqual(checker._policy(_Issue(f.ref,f.issue,OWNER),unit)[0],{"返工","超出授权"})
                f.next(f.out([f.action(unit)])); f.brief(unit)
                for forbidden in ("放行","改计划"):
                    bad_ruling=f.add("ruling",f"ruling:{unit}#1",unit,1,outcome=forbidden)
                    self.bad("I3",lambda r=bad_ruling:f.write(r,["loop","ruling","--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit)))
                    f.remove_last_logged_record()
                rework=f.add("ruling",f"ruling:{unit}#1",unit,1,outcome="返工")
                f.write(rework,["loop","ruling","--brief",f"{f.ref}:brief:{unit}#1"],f.directory(unit))
                f.stopped(unit)
                f.plan(["3.1"],4,limit=2); f.brief("3.1",2)
                reviews2=[f.add("review",f"review:3.1#2-r{n}","3.1",2,round=n,
                                blocking=0 if n==3 else 1,**{"pass":n==3}) for n in (1,2,3)]
                receipt2=f.receipt("3.1",2,status="卡住")
                self.batch(f,"3.1",reviews2,receipt2,attempt=2); f.stopped("3.1",2)
                for n,limit in ((5,5),(6,None)):
                    f.plan(["3.1"],n,limit=limit)
                    self.assertIsNotNone(checker._review_locked(_Issue(f.ref,f.issue,OWNER),"3.1",2))
                unit2="裁决:receipt:3.1#2"
                self.assertEqual(checker._policy(_Issue(f.ref,f.issue,OWNER),unit2)[0],{"超出授权"})
                f.brief(unit2)
                for forbidden in ("返工","放行","改计划"):
                    bad_ruling2=f.add("ruling",f"ruling:{unit2}#1",unit2,1,outcome=forbidden)
                    self.bad("I3",lambda r=bad_ruling2:f.write(r,["loop","ruling","--brief",f"{f.ref}:brief:{unit2}#1"],f.directory(unit2)))
                    f.remove_last_logged_record()
                escalate=f.add("ruling",f"ruling:{unit2}#1",unit2,1,outcome="超出授权")
                f.write(escalate,["loop","ruling","--brief",f"{f.ref}:brief:{unit2}#1"],f.directory(unit2))
        g=self.fixture(); g.plan(["3.1"],limit=1); g.brief("3.1")
        review=g.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=1,**{"pass":False})
        receipt=g.receipt("3.1",status="卡住"); self.batch(g,"3.1",[review],receipt); g.stopped("3.1")
        g.plan(["3.1"],2,limit=None); unit="裁决:receipt:3.1#1"; g.brief(unit)
        ruling=g.add("ruling",f"ruling:{unit}#1",unit,1,outcome="超出授权")
        g.write(ruling,["loop","ruling","--brief",f"{g.ref}:brief:{unit}#1"],g.directory(unit))

    def test_P6_passed_history_does_not_retroactively_lock(self):
        f=self.fixture(); f.plan(["3.1"],limit=3,confirm={"合并进基线":"关"}); f.brief("3.1")
        reviews=[f.add("review",f"review:3.1#1-r{n}","3.1",1,round=n,
                       blocking=1 if n==1 else 0,**{"pass":n==2}) for n in (1,2)]
        receipt=f.receipt("3.1"); self.batch(f,"3.1",reviews,receipt); f.stopped("3.1")
        f.plan(["3.1"],2,limit=1); f.issue["prs"]["3.1#1"]={"pr":"PR 1","head":"sha1","state":"open"}
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertIsNone(checker._review_locked(state,"3.1",1))
        f.next(f.out([self.merge_action(f,"3.1")]))
        self.bad("I2",lambda:f.next(f.out([f.action("裁决:receipt:3.1#1")])))
        f.confirm("合并进基线","3.1",by="偏好",head="sha1")
        f.next(f.out([f.action("3.1","合进基线",{"key":f"merge:{f.ref}:3.1#1"})]))

    def test_checker_imports_only_standard_library(self):
        tree=ast.parse((HERE/"indep_checker.py").read_text(encoding="utf-8"))
        imports={alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node,ast.Import) for alias in node.names}
        imports.update(node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node,ast.ImportFrom) and node.module)
        self.assertFalse(imports-set(sys.stdlib_module_names)-{"__future__","indep_checker"})


class PR3CHardeningContract(unittest.TestCase):
    def fixture(self):
        f=Fixture(self)
        f.data["sessions"]={}
        return f

    def bad(self,code,call):
        with self.assertRaises(CheckerViolation) as caught:
            call()
        self.assertEqual(caught.exception.code,code,str(caught.exception))
        return caught.exception

    def _log_issue_comments(self,f,*,extra_by_cid=None,skip_cids=()):
        f.auto_log = False
        f.home.mkdir(parents=True,exist_ok=True)
        extra_by_cid=extra_by_cid or {}
        lines=[]
        for comment in f.issue["comments"]:
            if comment.get("author")!=OWNER or comment["id"] in skip_cids:
                continue
            body=comment["body"]
            rec=json.loads(body.split("<!-- loop:v1 ",1)[1].split(" -->",1)[0])
            entry=f.log_entry(comment,rec)
            entry.update(extra_by_cid.get(comment["id"],{}))
            lines.append(json.dumps(entry,ensure_ascii=False))
        (f.home/"write-log.jsonl").write_text("\n".join(lines)+("\n" if lines else ""),encoding="utf-8")

    def _late_receipt_duplicate(self,f,unit,**fields):
        pre_max=f.i
        f.receipt(unit,**fields)
        primary=f.issue["comments"][-1]
        f.receipt(unit,at="2026-12-05T10:01:00Z",**fields)
        duplicate=f.issue["comments"][-1]
        semantic_hash=checker._comment_semantic_hash(primary)
        logs={
            primary["id"]:{
                "author":OWNER,"brief_key":f"{f.ref}:brief:{unit}#1",
                "pre_write_max_comment_id":pre_max,"semantic_hash":semantic_hash,
            },
            duplicate["id"]:{
                "author":OWNER,"duplicate_delivery":True,"primary_comment_id":primary["id"],
                "semantic_hash":semantic_hash,
            },
        }
        return primary,duplicate,logs

    def test_logged_late_duplicate_allows_stop_merge_and_complete_close(self):
        f=self.fixture()
        f.plan(["3.1"],confirm={"合并进基线":"关"}); f.brief("3.1")
        _,_,logs=self._late_receipt_duplicate(f,"3.1")
        self._log_issue_comments(f,extra_by_cid=logs)
        check_after_write(f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test")

        scheduler=f.directory(role="调度")
        stop_cmd=["loop","stop","--action",f"stop:{f.ref}:3.1#1"]
        f.host("3.1",state="exited")
        stopped=f.stopped("3.1")
        f.write(stopped,stop_cmd,scheduler)
        check_after_write(f.data,f.home,OWNER,stop_cmd,scheduler,{"rc":0,"status":"已失效"},"test")

        f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.issue["prs"]["3.1#1"]["required_ci"]={"unit":"pass"}
        self._log_issue_comments(f,extra_by_cid=logs)
        merge_cmd=["loop","merge","--action",f"merge:{f.ref}:3.1#1"]
        check_after_write(f.data,f.home,OWNER,merge_cmd,scheduler,{"rc":0,"merged":True},"test")

        close=f.add("close","close:1",result="完成",by="调度")
        self._log_issue_comments(f,extra_by_cid=logs)
        f.write(close,["loop","close","--action",f"close:{f.ref}:完成","--result","完成"],scheduler)

    def test_logged_late_duplicate_allows_later_receipt_and_merge(self):
        f=self.fixture()
        f.plan(["3.1","3.2"],confirm={"合并进基线":"关"}); f.brief("3.1")
        _,_,logs=self._late_receipt_duplicate(f,"3.1")
        f.stopped("3.1"); f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
        f.brief("3.2")
        rev=f.add("review","review:3.2#1-r1","3.2",1,round=1,blocking=0,**{"pass":True})
        rev_cid=f.i
        receipt=f.receipt("3.2")
        rec_cid=f.i
        cmd=["loop","receipt","--brief",f"{f.ref}:brief:3.2#1"]
        cwd=f.directory("3.2")
        self._log_issue_comments(f,extra_by_cid=logs,skip_cids={rev_cid,rec_cid})
        for rc in (3,4):
            with self.subTest(rc=rc):
                check_after_write(f.data,f.home,OWNER,cmd,cwd,{
                    "rc":rc,"written_records":[
                        dict(rev,issue=f.ref,comment_id=rev_cid),
                        dict(receipt,issue=f.ref,comment_id=rec_cid),
                    ],
                },"test")
        self._log_issue_comments(f,extra_by_cid=logs)
        with self.subTest(rc=0):
            f.write(receipt,cmd,cwd)

        f.stopped("3.2"); f.confirm("合并进基线","3.2",by="偏好",head="sha1"); f.merged("3.2")
        f.issue["prs"]["3.2#1"]["required_ci"]={"unit":"pass"}
        self._log_issue_comments(f,extra_by_cid=logs)
        check_after_write(f.data,f.home,OWNER,["loop","merge","--action",f"merge:{f.ref}:3.2#1"],
                          f.directory(role="调度"),{"rc":0,"merged":True},"test")

    def test_unclassified_or_forged_late_duplicate_blocks_complete_close(self):
        for case in ("unlogged","unmarked","wrong-primary","wrong-digest","wrong-semantic-hash",
                     "tampered-body","wrong-author"):
            with self.subTest(case=case):
                f=self.fixture()
                f.plan(["4"]); f.brief("4")
                primary,duplicate,logs=self._late_receipt_duplicate(f,"4",result="通过")
                f.stopped("4")
                close=f.add("close","close:1",result="完成",by="调度")
                dup_cid=duplicate["id"]
                dup_log=logs[dup_cid]
                if case=="unmarked":
                    del dup_log["duplicate_delivery"]
                elif case=="wrong-primary":
                    dup_log["primary_comment_id"]=dup_cid
                elif case=="wrong-digest":
                    dup_log["digest"]=hashlib.sha256(primary["body"].encode("utf-8")).hexdigest()
                elif case=="wrong-semantic-hash":
                    dup_log["semantic_hash"]="forged"
                elif case=="tampered-body":
                    duplicate["body"]="篡改正文\n"+duplicate["body"]
                self._log_issue_comments(f,extra_by_cid=logs,skip_cids={dup_cid} if case=="unlogged" else ())
                if case=="wrong-author":
                    duplicate["author"]="other"

                state=_Issue(f.ref,f.issue,OWNER,write_log_entries=checker._write_log_entries(f.home))
                self.assertIn(dup_cid,state.before(f.i).corrupt)
                self.assertEqual(checker._d1(state.before(f.i)),(False,"存在坏记录"))
                error=self.bad("I2",lambda:f.write(
                    close,["loop","close","--action",f"close:{f.ref}:完成","--result","完成"],
                    f.directory(role="调度"),
                ))
                expected="未满足完成收尾条件：存在坏记录" if case=="unmarked" else "写入日志对账不符"
                self.assertIn(expected,error.detail)

    def test_B2_historical_d1_slices_post_close_void_and_retro_while_allowing_follow(self):
        f=self.fixture()
        f.plan(["3.1","4"],confirm={"合并进基线":"关"})
        f.brief("3.1"); f.receipt("3.1",stop=True)
        conf=f.confirm("合并进基线","3.1",by="偏好",head="sha1")
        conf_cid=f.i
        f.merged("3.1")
        f.brief("4"); f.receipt("4",result="通过",stop=True)
        f.add("follow","follow:1",action="开始"); f.brief("跟进"); f.host("跟进")
        # Post-follow running is allowed on both 记收尾(完成) and close(完成)
        close_act=f.action("4","记收尾",{"key":f"close:{f.ref}:完成","result":"完成"})
        f.next(f.out([close_act]))
        close_rec=f.add("close","close:1",result="完成")
        f.write(close_rec,["loop","close","--issue",f.ref])
        # Post-close: stop follow, open 6#1, void pre-close confirm, finish 6#1, mark loop:已结束
        f.add("follow","follow:2",by="调度",action="停"); f.host("跟进",state="exited"); f.stopped("跟进")
        f.issue["state"]="closed"; f.issue["labels"].append("loop:待复盘")
        f.brief("6"); f.add("void",f"void:{conf_cid}",comment=conf_cid,reason="收尾后作废前序确认")
        f.receipt("6",stop=True); f.issue["labels"].append("loop:已结束")
        f.next(f.out(idle=True,patrol=False))
        # Negative: if 4#1 was NOT stopped before close (even if stopped later), historical _d1 fails I4 at loop:已结束
        g=self.fixture(); g.plan(["4"]); g.brief("4"); g.receipt("4",result="通过",stop=False)
        g.add("close","close:1",result="完成"); g.stopped("4")
        g.issue["state"]="closed"; g.issue["labels"].append("loop:已结束")
        err=self.bad("I4",lambda:g.next(g.out(idle=True,patrol=False)))
        self.assertIn("主线会话",err.detail)
        self.assertIn("尚未停止",err.detail)

    def test_B2_host_sessions_none_vs_empty_and_realtime_h6_on_close_complete(self):
        # 1) H6 unavailable/missing/malformed falls back to ledger: unstopped mainline still blocks close(完成),
        #    while loop stop and post-stop close(完成)/记收尾(完成)/loop:已结束 are allowed.
        for bad_host in ({},{"sessions":None},{"sessions":{},"host_unavailable":True},{"sessions":"bad"}):
            with self.subTest(bad_host=bad_host):
                g=self.fixture()
                g.plan(["4"]); g.brief("4"); g.receipt("4",result="通过",stop=False)
                g.data.pop("sessions",None); g.data.pop("host_unavailable",None)
                g.data.update(bad_host)
                self.assertIsNone(checker._host_sessions(g.data))
                close_act=g.action("4","记收尾",{"key":f"close:{g.ref}:完成","result":"完成"})
                self.bad("I4",lambda:g.next(g.out([close_act])))
                close_rec=g.add("close","close:1",result="完成")
                err=self.bad("I2",lambda:g.write(close_rec,["loop","close","--issue",g.ref]))
                self.assertIn("尚未停止",err.detail)
                g.remove_last_logged_record()
                stop_missing=g.stopped("4")
                self.bad("I4",lambda:g.write(stop_missing,["loop","stop","--action",f"stop:{g.ref}:4#1"],g.directory(role="调度")))
                g.remove_last_logged_record()
                stop_rec=g.stopped("4",host_verified=False)
                g.write(stop_rec,["loop","stop","--action",f"stop:{g.ref}:4#1"],g.directory(role="调度"))
                g.next(g.out([close_act]))
                close_ok=g.add("close","close:1",result="完成")
                g.write(close_ok,["loop","close","--issue",g.ref])
                g.issue["state"]="closed"; g.issue["labels"].append("loop:已结束")
                g.next(g.out(idle=True,patrol=False))
        # 2) H6 None with running follow session does NOT falsely demand patrol
        f=self.fixture()
        f.plan(["4"]); f.brief("4"); f.receipt("4",result="通过",stop=True)
        f.data.pop("host_unavailable",None); f.data["sessions"]=None
        f.add("follow","follow:1",action="开始"); f.brief("跟进")
        f.next(f.out(waiting=[f.wait("brief:跟进#1","会话","跟进")]))
        # 3) Git stopped 4#1, but host still running 4#1 -> real-time H6 rejects close(完成) & 记收尾(完成)
        f.data["sessions"]={}; f.host("跟进"); f.host("4")
        close_rec=f.add("close","close:2",result="完成")
        self.bad("I4",lambda:f.write(close_rec,["loop","close","--issue",f.ref]))
        f.remove_last_logged_record()
        close_act=f.action("4","记收尾",{"key":f"close:{f.ref}:完成","result":"完成"})
        self.bad("I4",lambda:f.next(f.out([close_act])))
        # 4) Trusted empty/follow-only host allows close(完成) & 记收尾(完成)
        f.host("4",state="exited"); f.host("跟进")
        f.next(f.out([close_act]))
        close_ok=f.add("close","close:3",result="完成")
        f.write(close_ok,["loop","close","--issue",f.ref])

    def test_Opus7_models_exact_per_role_and_rejects_stage_fallback(self):
        cfg_stage_only={"models":{"stage":"sonnet"}}
        cfg_all={"models":{"stage":" m-stage ","fix":"m-fix","ruling":"m-ruling","follow":"m-follow","retro":"m-retro"}}
        cfg_bad_vals={"models":{"stage":0,"fix":"","ruling":"   ","follow":False,"retro":None}}
        # Role 阶段 positive + non-stage roles falling back to None when unconfigured
        f=self.fixture(); f.plan(["3.1"]); f.add("design","design:v1",hash="h",missing=[]); f.confirm("确认开工","3.1")
        f.next(f.out([f.action("3.1",extra={"model":"sonnet"})]),config=cfg_stage_only)
        self.bad("I5",lambda:f.next(f.out([f.action("3.1",extra={"model":"wrong"})]),config=cfg_stage_only))
        self.bad("I5",lambda:f.next(f.out([f.action("3.1",extra={"model":"0"})]),config=cfg_bad_vals))
        f.next(f.out([f.action("3.1",extra={"model":None})]),config=cfg_bad_vals)
        # Role 修复: stage-only must yield None, NOT sonnet!
        f_fix=self.fixture(); f_fix.plan(["4"]); f_fix.brief("4")
        f_fix.add("problem","problem:P1:1","4",1,pid="P1",triage="修",state="待修")
        f_fix.receipt("4",result="有问题",stop=True)
        self.bad("I5",lambda:f_fix.next(f_fix.out([f_fix.action("3.修-B1",extra={"problems":["P1"],"model":"sonnet"})]),config=cfg_stage_only))
        f_fix.next(f_fix.out([f_fix.action("3.修-B1",extra={"problems":["P1"],"model":None})]),config=cfg_stage_only)
        f_fix.next(f_fix.out([f_fix.action("3.修-B1",extra={"problems":["P1"],"model":"m-fix"})]),config=cfg_all)
        # Roles 裁决 / 跟进 / 复盘
        f_rul=self.fixture(); f_rul.plan(["1"]); f_rul.brief("1"); f_rul.receipt("1",status="卡住",stop=True)
        ru="裁决:receipt:1#1"
        self.bad("I5",lambda:f_rul.next(f_rul.out([f_rul.action(ru,extra={"model":"sonnet"})]),config=cfg_stage_only))
        f_rul.next(f_rul.out([f_rul.action(ru,extra={"model":"m-ruling"})]),config=cfg_all)
        f_fol=self.fixture(); f_fol.plan(["1"]); f_fol.add("follow","follow:1",action="开始")
        self.bad("I5",lambda:f_fol.next(f_fol.out([f_fol.action("跟进",extra={"session":"跟进","model":"sonnet"})]),config=cfg_stage_only))
        f_fol.next(f_fol.out([f_fol.action("跟进",extra={"session":"跟进","model":"m-follow"})]),config=cfg_all)
        f_ret=self.fixture(); f_ret.plan(["4"]); f_ret.brief("4"); f_ret.receipt("4",result="通过",stop=True)
        f_ret.add("close","close:1",result="暂停"); f_ret.issue["state"]="closed"
        self.bad("I5",lambda:f_ret.next(f_ret.out([f_ret.action("6",extra={"session":"复盘","model":"sonnet"})]),config=cfg_stage_only))
        f_ret.next(f_ret.out([f_ret.action("6",extra={"session":"复盘","model":"m-retro"})]),config=cfg_all)

    def test_Opus12_new_lineage_protects_merged_pr_and_closes_obsolete_open_pr(self):
        # 1) Merged PR in old lineage MUST remain merged (even if listed in warnings)
        f=self.fixture(); f.plan(["3.1"],confirm={"合并进基线":"关"})
        b1=f.brief("3.1",1); f.set_workdir(b1,str(f.directory("3.1",1)))
        b1["branch"]="loopwork/o+repo-1-3.1-r1"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b1,ensure_ascii=False)+" -->"
        f.receipt("3.1",1,stop=True); f.confirm("合并进基线","3.1",by="偏好",head="1"*40); f.merged("3.1",1,head="1"*40)
        f.issue["prs"]["3.1#1"]["repo"]="o/repo"; f.issue["prs"]["3.1#1"]["base_branch"]="loop/o+repo-1-main"
        pre_prs={f.ref:{"3.1#1":dict(f.issue["prs"]["3.1#1"])}}
        f.plan(["3.1"],2,redo=["3.1"])
        b2=f.brief("3.1",2); b2["branch"]="loopwork/o+repo-1-3.1-r2"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b2,ensure_ascii=False)+" -->"
        f.issue["prs"]["3.1#1"]["state"]="closed"; f.issue["prs"]["3.1#1"]["merged"]=False
        post_prs={f.ref:{"3.1#1":dict(f.issue["prs"]["3.1#1"])}}
        self.bad("I2",lambda:f.write(b2,["loop","brief","--action",f"open:{f.ref}:3.1#2"],f.directory(role="调度"),
                                     {"pre_prs":pre_prs,"post_prs":post_prs,"obsolete_pr_close_warnings":[{"unit_attempt":"3.1#1","pr":"PR 1"}]}))
        # 2) Open PR on target baseline left open without warning fails I5
        g=self.fixture(); g.plan(["3.1"]); gb1=g.brief("3.1",1); gb1["branch"]="loopwork/o+repo-1-3.1-r1"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb1,ensure_ascii=False)+" -->"
        g.receipt("3.1",1,status="卡住",stop=True)
        g.issue["prs"]["3.1#1"]={"pr":"o/repo#11","repo":"o/repo","state":"open","merged":False,"head":"2"*40,"base_branch":"loop/o+repo-1-main"}
        g_pre={g.ref:{"3.1#1":dict(g.issue["prs"]["3.1#1"])}}
        g.plan(["3.1"],2,redo=["3.1"])
        gb2=g.brief("3.1",2); gb2["branch"]="loopwork/o+repo-1-3.1-r2"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb2,ensure_ascii=False)+" -->"
        g_post_open={g.ref:{"3.1#1":dict(g.issue["prs"]["3.1#1"])}}
        self.bad("I5",lambda:g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                                     {"pre_prs":g_pre,"post_prs":g_post_open}))
        # Replay dedup skips close check even if PR is open; and non-baseline (main) PR does not need closing
        g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                {"status":"已存在","dedup":True,"pre_prs":g_pre,"post_prs":g_post_open})
        g_post_closed={g.ref:{"3.1#1":dict(g.issue["prs"]["3.1#1"],state="closed")}}
        g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                {"pre_prs":g_pre,"post_prs":g_post_closed})

    def test_Opus12_single_target_warning_exemption_is_scoped_per_target(self):
        f=self.fixture(); f.plan(["3.1"])
        b1=f.brief("3.1",1); b1["branch"]="loopwork/o+repo-1-3.1-r1"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b1,ensure_ascii=False)+" -->"
        f.receipt("3.1",1,status="卡住",stop=True)
        f.plan(["3.1"],2,redo=["3.1"])
        b2=f.brief("3.1",2); b2["branch"]="loopwork/o+repo-1-3.1-r2"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b2,ensure_ascii=False)+" -->"
        f.receipt("3.1",2,status="卡住",stop=True)
        f.issue["prs"]["3.1#1"]={"pr":"o/repo#11","repo":"o/repo","state":"open","merged":False,"head":"1"*40,"base_branch":"loop/o+repo-1-main"}
        f.issue["prs"]["3.1#2"]={"pr":"o/repo#12","repo":"o/repo","state":"open","merged":False,"head":"2"*40,"base_branch":"loop/o+repo-1-main"}
        pre_prs={f.ref:{"3.1#1":dict(f.issue["prs"]["3.1#1"]),"3.1#2":dict(f.issue["prs"]["3.1#2"])}}
        f.plan(["3.1"],3,redo=["3.1"])
        b3=f.brief("3.1",3); b3["branch"]="loopwork/o+repo-1-3.1-r3"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b3,ensure_ascii=False)+" -->"
        # #11 closed, #12 left open: warning for #11 does NOT exempt #12!
        post_prs={f.ref:{"3.1#1":dict(f.issue["prs"]["3.1#1"],state="closed"),"3.1#2":dict(f.issue["prs"]["3.1#2"])}}
        self.bad("I5",lambda:f.write(b3,["loop","brief","--action",f"open:{f.ref}:3.1#3"],f.directory(role="调度"),
                                     {"pre_prs":pre_prs,"post_prs":post_prs,"obsolete_pr_close_warnings":[{"unit_attempt":"3.1#1","pr":"o/repo#11","stage":"close"}]}))
        # Warning specifically naming 3.1#2 / o/repo#12 (via stdout JSON) exempts #12 cleanly!
        stdout_json=json.dumps({"obsolete_pr_close_warnings":[{"unit_attempt":"3.1#2","pr":"o/repo#12","stage":"close"}]})
        f.write(b3,["loop","brief","--action",f"open:{f.ref}:3.1#3"],f.directory(role="调度"),
                {"pre_prs":pre_prs,"post_prs":post_prs,"stdout":stdout_json})

    def test_B3_rc1_zero_writes_including_log_delta(self):
        f=self.fixture(); cwd=f.directory(role="搭档")
        check_after_write(f.data,f.home,OWNER,["loop","record","run","--issue",f.ref],cwd,
                          {"rc":1,"written_records":[],"body_changed":False,"body_changed_issues":[],"log_delta":[]},"test")
        self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,["loop","record","run","--issue",f.ref],cwd,
                                               {"rc":1,"written_records":[],"body_changed":False,"log_delta":[{"issue":f.ref,"comment_id":1}]},"test"))

    def test_B3_rc3_rc4_narrow_assertions_cwd_freeze_cross_issue_and_prefix(self):
        for rc in (3,4):
            with self.subTest(rc=rc):
                f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
                rev1=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
                cmd=["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"]
                wd=f.directory("3.1")
                # Positive: valid partial prefix on target issue with matching cwd
                check_after_write(f.data,f.home,OWNER,cmd,wd,
                                  {"rc":rc,"written_records":[dict(rev1,issue=f.ref)],"body_changed_issues":[]},"test")
                # Negative 1: wrong cwd
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory(role="搭档"),
                                                       {"rc":rc,"written_records":[dict(rev1,issue=f.ref)]},"test"))
                # Negative 2: cross-issue or disallowed body change
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[dict(rev1,issue=f.ref)],"body_changed_issues":["other/repo#9"]},"test"))
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[dict(rev1,issue=f.ref)],"body_changed_issues":[f.ref]},"test"))
                # Negative 3: invalid order (review after receipt) or duplicate key
                rec=f.receipt("3.1")
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[dict(rec,issue=f.ref),dict(rev1,issue=f.ref)]},"test"))
                f.issue["comments"].pop()  # remove rec so duplicate-key check isn't shadowed by delivered-session freeze
                dup_err=self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                               {"rc":rc,"written_records":[dict(rev1,issue=f.ref),dict(rev1,issue=f.ref)]},"test"))
                self.assertIn("单步写出重复 key",dup_err.detail)
                # Negative 4: writing after pre-existing stopped freeze
                f.stopped("3.1")
                self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[dict(rev1,issue=f.ref)]},"test"))

    def test_B3_rc3_rc4_forbidden_when_terminal_receipt_already_landed_and_logged(self):
        for rc in (3,4):
            with self.subTest(rc=rc):
                f=self.fixture(); f.plan(["1"]); f.brief("1")
                self._log_issue_comments(f)
                prior=checker._write_log_entries(f.home)
                rec=f.receipt("1")
                cmd=["loop","receipt","--brief",f"{f.ref}:brief:1#1"]
                wd=f.directory("1")
                # Landed but NOT yet logged (landed_unlogged) -> rc=3/4 is allowed!
                check_after_write(f.data,f.home,OWNER,cmd,wd,{"rc":rc,"written_records":[dict(rec,issue=f.ref)]},
                                  "test",write_log_entries=prior)
                # Once logged in write-log.jsonl, rc=3/4 MUST be rejected!
                self._log_issue_comments(f)
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,{"rc":rc,"written_records":[]},"test"))

    def test_B3_receipt_rc0_rejects_conflicting_duplicate_or_missing_digest(self):
        # 1) Duplicate review without duplicate_delivery: true -> fails I4
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        r1=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        rec=f.receipt("3.1")
        self._log_issue_comments(f)
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"],
                                               f.directory("3.1"),{"rc":0,"written_records":[dict(r1,issue=f.ref),dict(rec,issue=f.ref)]},"test"))
        # 2) Missing digest in write-log.jsonl for active review when issue has log entries -> fails I5
        g=self.fixture(); g.plan(["3.1"]); g.brief("3.1")
        self._log_issue_comments(g)  # log plan + brief
        gr1=g.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        grec=g.receipt("3.1")  # neither review nor receipt logged!
        self.bad("I5",lambda:check_after_write(g.data,g.home,OWNER,["loop","receipt","--brief",f"{g.ref}:brief:3.1#1"],
                                               g.directory("3.1"),{"rc":0,"written_records":[dict(gr1,issue=g.ref),dict(grec,issue=g.ref)]},"test"))

    def test_receipt_preserves_h1_freeze_and_accepts_verified_duplicate_delivery(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1")
        f.receipt("1",stop=True)
        self._log_issue_comments(f)
        cmd=["loop","receipt","--brief",f"{f.ref}:brief:1#1"]
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory("1"),
                                               {"rc":0,"written_records":[],"stdout":json.dumps({"key":"receipt:1#1"})},"test"))
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,f.directory("1"),
                                               {"rc":0,"status":"已存在","written_records":[]},"test"))

        g=self.fixture(); g.plan(["1"]); g.brief("1"); g_pre_max=g.i
        g_dup=g.receipt("1"); dup_cid=g.i
        g_pri=g.receipt("1"); pri_cid=g.i
        sem_hash=hashlib.sha256(b"receipt:1#1").hexdigest()
        g._log_extra={
            pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":g_pre_max,"brief_key":f"{g.ref}:brief:1#1"},
            dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
        }
        self._log_issue_comments(g,extra_by_cid=g._log_extra)
        g_cmd=["loop","receipt","--brief",f"{g.ref}:brief:1#1"]
        check_after_write(g.data,g.home,OWNER,g_cmd,g.directory("1"),
                          {"rc":0,"written_records":[dict(g_pri,issue=g.ref)]},"test")
        # Tamper duplicate body -> rejected I4
        g.issue["comments"][dup_cid-1]["body"]+=" tampered"
        self.bad("I4",lambda:check_after_write(g.data,g.home,OWNER,g_cmd,g.directory("1"),
                                               {"rc":0,"written_records":[dict(g_pri,issue=g.ref)]},"test"))

    def test_reconciliation_reports_unlogged_comments_even_with_a_logged_receipt_child(self):
        f, _, comment, entries = self._logged_receipt_child("review", "3.1")
        patrol = ["loop", "patrol"]
        cwd = f.directory(role="巡检")
        self._log_issue_comments(f, skip_cids={comment["id"]})
        self.bad("I1", lambda: check_after_write(f.data, f.home, OWNER, patrol, cwd, {"rc": 0}, "test"))

        f.add("design", "design:rogue", hash="x")
        rogue_cid = f.i
        f.patrol("3.1", finding="上下文过长")
        self._log_issue_comments(f, extra_by_cid={comment["id"]: entries[-1]}, skip_cids={rogue_cid})
        error = self.bad("I1", lambda: check_after_write(
            f.data, f.home, OWNER, patrol, cwd, {"rc": 0}, "test",
        ))
        self.assertIn(f"('{rogue_cid}', '平台评论缺少日志或全文摘要不一致')", error.detail)

        close = f.add("close", "close:1", result="暂停")
        error = self.bad("I2", lambda: f.write(close, ["loop", "close", "--issue", f.ref]))
        self.assertIn(f"('{rogue_cid}', '平台评论缺少日志或全文摘要不一致')", error.detail)

    def test_receipt_cannot_append_only_a_verified_duplicate_log(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        _, _, logs = self._late_receipt_duplicate(f, "1")
        self._log_issue_comments(f, extra_by_cid=logs)
        duplicate_entry = checker._write_log_entries(f.home)[-1]
        self.bad("I4", lambda: check_after_write(
            f.data, f.home, OWNER, ["loop", "receipt", "--brief", f"{f.ref}:brief:1#1"],
            f.directory("1"), {"rc": 0, "written_records": [], "log_delta": [duplicate_entry]}, "test",
        ))

    def test_receipt_without_intent_can_only_append_the_first_terminal_log(self):
        f = self.fixture()
        f.plan(["3.1"])
        brief = f.brief("3.1")
        f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0, **{"pass": True})
        self._log_issue_comments(f)
        prior = checker._write_log_entries(f.home)
        receipt = f.receipt("3.1")
        comment = f.issue["comments"][-1]
        entry = {
            "issue": f.ref, "comment_id": comment["id"],
            "digest": hashlib.sha256(comment["body"].encode("utf-8")).hexdigest(),
            "key": receipt["key"], "kind": "receipt", "author": OWNER,
            "brief_key": f"{f.ref}:{brief['key']}",
            "semantic_hash": checker._comment_semantic_hash(comment),
        }
        argv = ["loop", "receipt", "--brief", f"{f.ref}:{brief['key']}"]
        cwd = f.directory("3.1")

        def retry(delta, entries, **changes):
            check_after_write(f.data, f.home, OWNER, argv, cwd, {
                "rc": 0, "written_records": [], "log_delta": delta,
                "stdout": json.dumps({"key": receipt["key"], "status": "已恢复"}), **changes,
            }, "test", write_log_entries=entries)

        post = [*prior, entry]
        retry([entry], post)
        minimal = {field: entry[field] for field in ("issue", "comment_id", "digest")}
        retry([minimal], [*prior, minimal])
        for delta, entries in (
            ([], post), ([entry], [*post, entry]), ([entry, entry], [*post, entry]),
            ([entry], prior), ([entry, prior[-1]], post), ([prior[-1]], post),
            (entry, post), ([False], post), ([{"op": "removed", "entry": entry}], post),
        ):
            with self.subTest(delta=delta, entry_count=len(entries)):
                self.bad("I4", lambda: retry(delta, entries))
        for bad_field in (
            {"digest": "tampered"}, {"brief_key": "other/repo#9:brief:3.1#1"},
            {"issue": "other/repo#9"}, {"key": "receipt:3.1#2"}, {"kind": "review"},
            {"author": "other"}, {"semantic_hash": "wrong"}, {"duplicate_delivery": True},
            {"comment_id": comment["id"] + 1},
        ):
            with self.subTest(bad_field=bad_field):
                self.bad("I4", lambda: retry([dict(entry, **bad_field)], post))
        for change in (
            {"body_changed_issues": [f.ref]}, {"written_records": [dict(receipt, kind="review", key="review:extra")]},
            {"status": "已存在"}, {"stdout": "url\t跳过"}, {"stdout": json.dumps({"status": "已失效"})},
            {"stdout": json.dumps({"status": "已存在", "key": receipt["key"]})}, {"stdout": "url\t已存在"},
        ):
            with self.subTest(change=change):
                self.bad("I4", lambda: retry([entry], post, **change))
        f.stopped("3.1")
        self.bad("I4", lambda: retry([entry], post))
        f.issue["comments"].pop()
        f.add("void", f"void:{comment['id']}", comment=comment["id"])
        self.bad("I4", lambda: retry([entry], post))

    def test_closed_issue_with_unlogged_retro_receipt_requires_stop_and_reconciliation(self):
        f = self.fixture()
        f.plan(["4"])
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        f.add("close", "close:1", result="完成", by="调度")
        f.issue.update(state="closed", labels=["loop", "loop:待复盘"])
        brief = f.brief("6")
        f.host("6")
        self._log_issue_comments(f)
        f.receipt("6")

        self.bad("I1", lambda: f.next(f.out(waiting=[f.wait(brief["key"], "会话", "6")])))
        f.next(f.out([f.stop_action("6")]))
        error = self.bad("I1", lambda: check_after_write(
            f.data, f.home, OWNER, ["loop", "patrol"], f.directory(role="巡检"), {"rc": 0}, "test",
        ))
        self.assertIn(f"('{f.i}', '平台评论缺少日志或全文摘要不一致')", error.detail)

    def test_B3_reconciliation_duplicate_delivery_verification(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1"); pre_max=f.i
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); dup_cid=f.i
        f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); pri_cid=f.i
        f.receipt("3.1")
        sem_hash=hashlib.sha256(b"review:3.1#1-r1").hexdigest()
        self._log_issue_comments(f,extra_by_cid={
            pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
            dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
        })
        check_after_write(f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test")
        # Watermark violation (cid <= pre_write_max_comment_id) -> patrol MUST fail I1!
        self._log_issue_comments(f,extra_by_cid={
            pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":dup_cid,"brief_key":f"{f.ref}:brief:3.1#1"},
            dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
        })
        self.bad("I1",lambda:check_after_write(f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test"))
        # Semantic mismatch (tampered body) -> patrol MUST fail I1!
        f.issue["comments"][dup_cid-1]["body"]+=" altered"
        self._log_issue_comments(f,extra_by_cid={
            pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
            dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
        })
        self.bad("I1",lambda:check_after_write(f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test"))

    def _logged_receipt_child(self, kind, unit, *, role="阶段", refs=None):
        f = self.fixture()
        f.plan(["4" if role == "修复" else unit])
        brief = f.brief(unit, role=role)
        f.host(unit)
        pre_max = f.i
        fields = {
            "design": {"hash": "design-hash"},
            "review": {"round": 1, "blocking": 0, "pass": True},
            "problem": {"pid": "UAT-1", "triage": "修", "state": "待修"},
        }
        child = f.add(kind, f"{kind}:{unit}#1-child", unit, 1, by=role,
                      refs=refs if refs is not None else [f"{f.ref}:{brief['key']}"], **fields[kind])
        comment = f.issue["comments"][-1]
        self._log_issue_comments(f, extra_by_cid={comment["id"]: {
            "author": OWNER, "brief_key": f"{f.ref}:{brief['key']}",
            "semantic_hash": checker._comment_semantic_hash(comment), "pre_write_max_comment_id": pre_max,
        }})
        return f, child, comment, checker._write_log_entries(f.home)

    def test_logged_receipt_children_let_next_wait_and_patrol_reconcile_without_intent(self):
        for kind, unit, role in (("design", "1", "阶段"), ("design", "2", "阶段"),
                                 ("review", "3.1", "阶段"), ("review", "3.修-B1", "修复"),
                                 ("problem", "4", "阶段")):
            with self.subTest(kind=kind, unit=unit):
                f, _, _, _ = self._logged_receipt_child(kind, unit, role=role)
                wait = f.out(waiting=[f.wait(f"brief:{unit}#1", "会话", unit)])
                f.next(wait)
                check_after_write(f.data, f.home, OWNER, ["loop", "patrol"], f.directory(role="巡检"),
                                  {"rc": 0}, "test")
                f.patrol(unit, finding="上下文过长")
                self.bad("I4", lambda: f.next(wait))
                f.next(f.out([f.stop_action(unit)]))
                f.stopped(unit)
                f.host(unit, state="exited")
                self.bad("A1", lambda: f.next(f.out([f.action(unit, "记收尾")])))

    def test_logged_receipt_child_uses_only_effective_terminal_records(self):
        f, _, _, _ = self._logged_receipt_child("review", "3.1")
        wait = f.out(waiting=[f.wait("brief:3.1#1", "会话", "3.1")])
        f.receipt("3.1")
        self.bad("I1", lambda: f.next(wait))
        f.add("void", f"void:{f.i}", comment=f.i)
        f.next(wait)
        f.add("void", f"void:{f.i}", comment=f.i)
        self.bad("I1", lambda: f.next(wait))

    def test_logged_receipt_child_requires_a_matching_active_brief_and_verified_log(self):
        f, _, comment, entries = self._logged_receipt_child("review", "3.1")
        wait = f.out(waiting=[f.wait("brief:3.1#1", "会话", "3.1")])
        entry = entries[-1]
        without_brief = {key: value for key, value in entry.items() if key != "brief_key"}
        for bad_entry in (
            without_brief, dict(entry, brief_key=""), dict(entry, brief_key="brief:3.1#2"),
            dict(entry, brief_key="other/repo#9:brief:3.1#1"), dict(entry, author="other"),
            dict(entry, semantic_hash="wrong"), dict(entry, pre_write_max_comment_id=comment["id"]),
            dict(entry, pre_write_max_comment_id=True), dict(entry, duplicate_delivery=True),
            dict(entry, kind="design"), dict(entry, key="review:other"),
        ):
            with self.subTest(entry=bad_entry):
                self.bad("I4", lambda: check_after_next(
                    f.data, f.home, OWNER, f.ref, wait, "test", write_log_entries=[*entries[:-1], bad_entry]
                ))

        def reject_next_and_patrol(logs):
            self.bad("I4", lambda: check_after_next(f.data, f.home, OWNER, f.ref, wait, "test",
                                                       write_log_entries=logs))
            self.bad("I1", lambda: check_after_write(
                f.data, f.home, OWNER, ["loop", "patrol"], f.directory(role="巡检"), {"rc": 0}, "test",
                write_log_entries=logs,
            ))

        reject_next_and_patrol(entries[:-1])
        body = comment["body"]
        comment["body"] = "edited\n" + body
        reject_next_and_patrol(entries)
        comment["body"] = body
        comment["author"] = "other"
        reject_next_and_patrol(entries)
        for kind, unit, refs in (("review", "1", None), ("design", "3.1", None),
                                 ("problem", "3.1", None), ("review", "3.1", ["brief:3.1#2"]),
                                 ("review", "3.1", ["other/repo#9:brief:3.1#1"])):
            with self.subTest(kind=kind, unit=unit, refs=refs):
                invalid, _, _, _ = self._logged_receipt_child(kind, unit, refs=refs)
                self.bad("I4", lambda: invalid.next(invalid.out(
                    waiting=[invalid.wait(f"brief:{unit}#1", "会话", unit)]
                )))

    def test_receipt_can_finish_after_a_logged_child_without_intent(self):
        f, child, comment, entries = self._logged_receipt_child("review", "3.1")
        argv = ["loop", "receipt", "--brief", f"{f.ref}:brief:3.1#1"]
        cwd = f.directory("3.1")
        check_after_write(f.data, f.home, OWNER, argv, cwd, {
            "rc": 3, "written_records": [{"issue": f.ref, "comment_id": comment["id"], "record": child}],
        }, "test", write_log_entries=entries)
        receipt = f.receipt("3.1")
        terminal = f.issue["comments"][-1]
        entry = {"issue": f.ref, "comment_id": terminal["id"], "key": receipt["key"],
                 "digest": hashlib.sha256(terminal["body"].encode("utf-8")).hexdigest()}
        check_after_write(f.data, f.home, OWNER, argv, cwd, {
            "rc": 0, "written_records": [{"issue": f.ref, "comment_id": terminal["id"], "record": receipt}],
            "log_delta": [entry],
        }, "test", write_log_entries=[*entries, entry])

    def test_B3_delivery_pre_state_full_window_catches_mid_bundle_stop_trigger(self):
        f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
        rev=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
        # Mid-bundle stop trigger AFTER partial review and BEFORE receipt!
        f.patrol("3.1",finding="上下文过长")
        rec=f.receipt("3.1")  # late is absent/False!
        state=_Issue(f.ref,f.issue,OWNER)
        self.assertTrue(state.session_for("3.1",1).late_delivery)
        self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"],
                                               f.directory("3.1"),{"rc":0,"written_records":[dict(rev,issue=f.ref),dict(rec,issue=f.ref)]},"test"))

    def test_R1_B1_nested_written_records_rc3_rc4_positive_and_negative(self):
        for rc in (3,4):
            with self.subTest(rc=rc):
                f=self.fixture(); f.plan(["3.1"]); f.brief("3.1")
                rev=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
                rev_cid=f.i
                cmd=["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"]
                wd=f.directory("3.1")
                nested_rev={"issue":f.ref,"comment_id":rev_cid,"author":OWNER,"record":dict(rev)}
                # Positive: real nested structure {issue, comment_id, author, record} passes for rc=3 & rc=4
                check_after_write(f.data,f.home,OWNER,cmd,wd,
                                  {"rc":rc,"written_records":[nested_rev],"body_changed_issues":[]},"test")
                # Negative 1: unparseable/None inner record in nested entry -> rejected I5
                bad_nested={"issue":f.ref,"comment_id":rev_cid+1,"author":OWNER,"record":None}
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[bad_nested]},"test"))
                # Negative 2: wrong issue in outer wrapper -> rejected I5
                cross_nested={"issue":"other/repo#9","comment_id":rev_cid,"author":OWNER,"record":dict(rev)}
                self.bad("I5",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[cross_nested]},"test"))
                # Negative 3: writing after pre-existing stopped freeze with nested record -> rejected I4
                f.stopped("3.1")
                self.bad("I4",lambda:check_after_write(f.data,f.home,OWNER,cmd,wd,
                                                       {"rc":rc,"written_records":[nested_rev]},"test"))

    def test_R1_B2_exact_baseline_exempts_other_issue_and_catches_repo_standalone_pr(self):
        # 1) Open PR with same loop/ prefix pointing to ANOTHER issue's baseline stays open cleanly on reset: true
        f=self.fixture(); f.plan(["3.1"])
        b1=f.brief("3.1",1); b1["branch"]="loopwork/o+repo-1-3.1-r1"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b1,ensure_ascii=False)+" -->"
        f.receipt("3.1",1,status="卡住",stop=True)
        other_issue_pr={"pr":"o/repo#101","repo":"o/repo","state":"open","merged":False,"head":"1"*40,
                        "head_branch":b1["branch"],"base_branch":"loop/o+repo-2-main"}
        same_prefix_other_base={"pr":"o/repo#102","repo":"o/repo","state":"open","merged":False,"head":"2"*40,
                                "head_branch":b1["branch"],"base_branch":"loop/o+repo-1-main-other"}
        f.issue["prs"]["3.1#1"]=dict(other_issue_pr)
        pre_prs={f.ref:{"3.1#1":dict(other_issue_pr)},"__repo_prs__":{"o/repo":[dict(other_issue_pr),dict(same_prefix_other_base)]}}
        post_prs={f.ref:{"3.1#1":dict(other_issue_pr)},"__repo_prs__":{"o/repo":[dict(other_issue_pr),dict(same_prefix_other_base)]}}
        f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
        b2=f.brief("3.1",2); b2["branch"]="loopwork/o+repo-1-3.1-r2"
        f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b2,ensure_ascii=False)+" -->"
        f.write(b2,["loop","brief","--action",f"open:{f.ref}:3.1#2"],f.directory(role="调度"),
                {"pre_prs":pre_prs,"post_prs":post_prs})

        # 2) Repo-level standalone PR (not in issue["prs"]) on old branch targeting THIS issue's baseline
        # left open without warning MUST fail I5; closed or single-target warned passes!
        g=self.fixture(); g.plan(["3.1"])
        gb1=g.brief("3.1",1); gb1["branch"]="loopwork/o+repo-1-3.1-r1"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb1,ensure_ascii=False)+" -->"
        g.receipt("3.1",1,status="卡住",stop=True)
        standalone_pr={"pr":"o/repo#202","repo":"o/repo","state":"open","merged":False,"head":"3"*40,
                       "head_branch":gb1["branch"],"base_branch":"loop/o+repo-1-main"}
        g.plan(["3.1"],2,redo=["3.1"])
        gb2=g.brief("3.1",2); gb2["branch"]="loopwork/o+repo-1-3.1-r2"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb2,ensure_ascii=False)+" -->"
        g_pre={g.ref:{},"__repo_prs__":{"o/repo":[dict(standalone_pr)]}}
        g_post_open={g.ref:{},"__repo_prs__":{"o/repo":[dict(standalone_pr)]}}
        self.bad("I5",lambda:g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                                     {"pre_prs":g_pre,"post_prs":g_post_open}))
        g_post_closed={g.ref:{},"__repo_prs__":{"o/repo":[dict(standalone_pr,state="closed")]}}
        g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                {"pre_prs":g_pre,"post_prs":g_post_closed})
        g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                {"pre_prs":g_pre,"post_prs":g_post_open,"obsolete_pr_close_warnings":[{"repo":"o/repo","pr":"o/repo#202","stage":"close"}]})

    def test_R1_B4_check_after_next_late_duplicate_delivery_positive_and_negative(self):
        # Simulate fault 5: resend succeeded -> receipt + stopped -> original late duplicate lands AFTER stopped
        for late_kind in ("review","receipt"):
            with self.subTest(late_kind=late_kind):
                f=self.fixture(); f.plan(["3.1","4"],confirm={"合并进基线":"关"})
                f.brief("3.1"); pre_max=f.i
                rev_pri=f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); rev_pri_cid=f.i
                rec_pri=f.receipt("3.1"); rec_pri_cid=f.i
                f.stopped("3.1")
                f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
                if late_kind=="review":
                    f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); dup_cid=f.i
                    pri_cid=rev_pri_cid
                    sem_key="review:3.1#1-r1"
                else:
                    f.receipt("3.1"); dup_cid=f.i
                    pri_cid=rec_pri_cid
                    sem_key="receipt:3.1#1"
                pri_comment=next(c for c in f.issue["comments"] if c["id"]==pri_cid)
                sem_hash=checker._comment_semantic_hash(pri_comment)
                extra={
                    pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
                    dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
                }
                self._log_issue_comments(f,extra_by_cid=extra)
                # Positive: verified bound late duplicate does NOT block check_after_next opening stage 4!
                f.next(f.out([f.action("4")]))

                # Negative 1: missing primary_comment_id binding in write-log.jsonl -> check_after_next blocks with A1!
                bad_extra_no_bind={
                    pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
                    dup_cid:{"duplicate_delivery":True,"semantic_hash":sem_hash},
                }
                self._log_issue_comments(f,extra_by_cid=bad_extra_no_bind)
                self.bad("A1",lambda:f.next(f.out([f.action("4")])))

                # A duplicate logged as another primary is not unlogged.
                self._log_issue_comments(f,extra_by_cid={
                    pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
                })
                self.bad("A1",lambda:f.next(f.out([f.action("4")])))

                # Negative 3: semantically tampered duplicate (even with matching log digest & primary_comment_id) -> blocks with A1!
                dup_idx=next(i for i,c in enumerate(f.issue["comments"]) if c["id"]==dup_cid)
                f.issue["comments"][dup_idx]["body"]="篡改文本\n"+f.issue["comments"][dup_idx]["body"]
                self._log_issue_comments(f,extra_by_cid=extra)
                self.bad("A1",lambda:f.next(f.out([f.action("4")])))

    def test_next_observes_unlogged_duplicates_only_with_primary_evidence(self):
        for kind in ("review","receipt"):
            with self.subTest(kind=kind):
                f=self.fixture(); f.plan(["3.1","4"],confirm={"合并进基线":"关"})
                f.brief("3.1"); pre_max=f.i
                if kind=="review":
                    f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True})
                    primary=f.issue["comments"][-1]
                    f.receipt("3.1")
                else:
                    f.receipt("3.1")
                    primary=f.issue["comments"][-1]
                f.stopped("3.1")
                f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
                dup=dict(primary,id=f.i+1)
                f.i+=1
                f.issue["comments"].append(dup)
                original=checker._parse_comment_record_dict(dup)
                original["at"]="2026-12-05T10:01:00Z"
                body="<!-- loop:v1 "+json.dumps(original,ensure_ascii=False)+" -->"
                dup["body"]=body
                primary_log={"semantic_hash":checker._comment_semantic_hash(primary),
                             "pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"}
                skip={dup["id"]}
                out=f.out([f.action("4")])
                self._log_issue_comments(f,extra_by_cid={primary["id"]:primary_log},skip_cids=skip)
                f.next(out)
                error=self.bad("I1",lambda:check_after_write(
                    f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test",
                ))
                self.assertIn(f"('{dup['id']}', '平台评论缺少日志或全文摘要不一致')",error.detail)
                self.bad("I4",lambda:check_after_write(
                    f.data,f.home,OWNER,["loop","receipt","--brief",f"{f.ref}:brief:3.1#1"],f.directory("3.1"),
                    {"rc":0,"written_records":[]},"test",
                ))

                for field,value in (
                    ("semantic_hash",""),("semantic_hash","incorrect"),("pre_write_max_comment_id",True),
                    ("pre_write_max_comment_id",dup["id"]),("brief_key","brief:3.1#2"),("digest","tampered"),
                ):
                    with self.subTest(field=field,value=value):
                        self._log_issue_comments(f,extra_by_cid={primary["id"]:dict(primary_log,**{field:value})},skip_cids=skip)
                        self.bad("A1",lambda:f.next(out))
                for field in ("semantic_hash","pre_write_max_comment_id"):
                    with self.subTest(missing=field):
                        incomplete={k:v for k,v in primary_log.items() if k!=field}
                        self._log_issue_comments(f,extra_by_cid={primary["id"]:incomplete},skip_cids=skip)
                        self.bad("A1",lambda:f.next(out))
                self._log_issue_comments(f,skip_cids=skip|{primary["id"]})
                self.bad("A1",lambda:f.next(out))

                self._log_issue_comments(f,extra_by_cid={primary["id"]:primary_log},skip_cids=skip)
                primary["author"]="other"
                self.bad("A1",lambda:f.next(out))
                primary["author"]=OWNER
                dup["author"]="other"
                self.assertFalse(checker._is_verified_duplicate_comment(
                    f.ref,f.issue,checker._write_log_entries(f.home),str(dup["id"]),owner=OWNER,allow_unlogged=True,
                ))
                dup["author"]=OWNER
                dup["body"]="篡改正文\n"+body
                self.bad("A1",lambda:f.next(out))
                for field,value in (("refs",["brief:3.1#2"]),("by","修复"),("stage","4"),("attempt",2)):
                    with self.subTest(record_field=field):
                        tampered=dict(original,**{field:value})
                        dup["body"]="<!-- loop:v1 "+json.dumps(tampered,ensure_ascii=False)+" -->"
                        self.bad("A1",lambda:f.next(out))
                dup["body"]=body

                f.brief("4")
                f.host("4")
                f.add("problem", "problem:4#1-child", "4", 1, pid="UAT-1", triage="修", state="待修")
                self._log_issue_comments(f, extra_by_cid={
                    primary["id"]: primary_log, f.i: {"brief_key": f"{f.ref}:brief:4#1"},
                }, skip_cids=skip)
                f.next(f.out(waiting=[f.wait("brief:4#1","会话","4")]))

    def test_write_log_ignores_truncated_utf8_at_eof(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        f.receipt("1", stop=True)
        self._log_issue_comments(f)
        log_path = f.home / "write-log.jsonl"
        entries = checker._write_log_entries(f.home)
        truncated_utf8 = '{"issue":"o/repo#1","comment_id":99,"kind":"开'.encode("utf-8")[:-1]
        log_path.write_bytes(log_path.read_bytes() + truncated_utf8)
        self.assertEqual(checker._write_log_entries(f.home), entries)

    def test_R2_B1_known_pr_repo_snapshot_lookup_and_explicit_baseline_branch(self):
        # 1) known_pr_id exists ONLY in __repo_prs__ (missing from issue-level pre_prs)
        #    Both reset: true and redo MUST reject unclosed PR without warning (I5),
        #    and narrow scope so unrelated open PR on same branch is untouched.
        for mode in ("reset","redo"):
            with self.subTest(mode=mode):
                f=self.fixture(); f.plan(["3.1"])
                b1=f.brief("3.1",1); b1["branch"]="loopwork/o+repo-1-3.1-r1"
                f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b1,ensure_ascii=False)+" -->"
                f.receipt("3.1",1,status="卡住",stop=True)
                f.add("confirm",f"confirm:自动:合并进基线:3.1#1:{hashlib.sha256(b'o/repo#801').hexdigest()[:8]}:{'a'*8}",
                      "3.1",1,by="偏好",topic="合并进基线",decision="同意",pr="o/repo#801",head="a"*40)
                known_repo_pr={"pr":"o/repo#801","repo":"o/repo","state":"open","merged":False,"head":"a"*40,
                               "head_branch":b1["branch"],"base_branch":"loop/o+repo-1-main"}
                unrelated_repo_pr={"pr":"o/repo#802","repo":"o/repo","state":"open","merged":False,"head":"b"*40,
                                   "head_branch":b1["branch"],"base_branch":"loop/o+repo-1-main"}
                if mode=="reset":
                    f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
                else:
                    f.plan(["3.1"],2,redo=["3.1"])
                b2=f.brief("3.1",2); b2["branch"]="loopwork/o+repo-1-3.1-r2"
                f.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(b2,ensure_ascii=False)+" -->"
                pre_prs={f.ref:{},"__repo_prs__":{"o/repo":[dict(known_repo_pr),dict(unrelated_repo_pr)]}}
                post_open={f.ref:{},"__repo_prs__":{"o/repo":[dict(known_repo_pr),dict(unrelated_repo_pr)]}}
                self.bad("I5",lambda:f.write(b2,["loop","brief","--action",f"open:{f.ref}:3.1#2"],f.directory(role="调度"),
                                             {"pre_prs":pre_prs,"post_prs":post_open}))
                post_closed={f.ref:{},"__repo_prs__":{"o/repo":[dict(known_repo_pr,state="closed"),dict(unrelated_repo_pr)]}}
                f.write(b2,["loop","brief","--action",f"open:{f.ref}:3.1#2"],f.directory(role="调度"),
                        {"pre_prs":pre_prs,"post_prs":post_closed})
                f.write(b2,["loop","brief","--action",f"open:{f.ref}:3.1#2"],f.directory(role="调度"),
                        {"pre_prs":pre_prs,"post_prs":post_open,"obsolete_pr_close_warnings":[{"repo":"o/repo","pr":"o/repo#801","stage":"close"}]})

        # 2) Explicit baseline_branch on issue: closes PR #901 targeting -release while keeping -main PR #902 open
        g=self.fixture(); g.issue["baseline_branch"]="loop/o+repo-1-release"
        g.plan(["3.1"])
        gb1=g.brief("3.1",1); gb1["branch"]="loopwork/o+repo-1-3.1-r1"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb1,ensure_ascii=False)+" -->"
        g.receipt("3.1",1,status="卡住",stop=True)
        pr_release={"pr":"o/repo#901","repo":"o/repo","state":"open","merged":False,"head":"1"*40,
                    "head_branch":gb1["branch"],"base_branch":"loop/o+repo-1-release"}
        pr_main={"pr":"o/repo#902","repo":"o/repo","state":"open","merged":False,"head":"2"*40,
                 "head_branch":gb1["branch"],"base_branch":"loop/o+repo-1-main"}
        g.plan(["3.1"],2,redo=["3.1"])
        gb2=g.brief("3.1",2); gb2["branch"]="loopwork/o+repo-1-3.1-r2"
        g.issue["comments"][-1]["body"]="<!-- loop:v1 "+json.dumps(gb2,ensure_ascii=False)+" -->"
        g_pre={g.ref:{},"__repo_prs__":{"o/repo":[dict(pr_release),dict(pr_main)]}}
        # Leaving #901 open without warning -> MUST fail I5 (even if #902 is closed!)
        g_post_wrong={g.ref:{},"__repo_prs__":{"o/repo":[dict(pr_release),dict(pr_main,state="closed")]}}
        self.bad("I5",lambda:g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                                     {"pre_prs":g_pre,"post_prs":g_post_wrong}))
        # Closing #901 while keeping #902 open -> MUST pass!
        g_post_right={g.ref:{},"__repo_prs__":{"o/repo":[dict(pr_release,state="closed"),dict(pr_main)]}}
        g.write(gb2,["loop","brief","--action",f"open:{g.ref}:3.1#2"],g.directory(role="调度"),
                {"pre_prs":g_pre,"post_prs":g_post_right})

    def test_R3_B2_vanished_confirmed_pr_falls_back_to_open_candidate(self):
        self._assert_obsolete_pr_selection(None,expect_fallback=True)

    def test_R3_B2_retargeted_confirmed_pr_falls_back_to_open_candidate(self):
        for previous_pr in ({"base_branch":"loop/o+repo-2-main"},{"head_branch":"another-work-branch"}):
            with self.subTest(previous_pr=previous_pr):
                self._assert_obsolete_pr_selection(previous_pr,expect_fallback=True)

    def test_R4_B1_closed_or_merged_confirmed_pr_keeps_unrelated_pr_open(self):
        for previous_pr in ({"state":"closed"},{"state":"merged","merged":True}):
            with self.subTest(previous_pr=previous_pr):
                self._assert_obsolete_pr_selection(previous_pr,expect_fallback=False)

    def _assert_obsolete_pr_selection(self, previous_pr, *, expect_fallback):
        for mode in ("redo","reset"):
            with self.subTest(mode=mode):
                f=self.fixture(); f.plan(["3.1"])
                old_branch="loopwork/o+repo-1-3.1-r1"
                b1=f.brief("3.1"); b1["branch"]=old_branch
                f.set_workdir(b1,b1["workdir"])
                f.receipt("3.1",status="卡住",stop=True,delivery_pr={"pr":"PR 1","head":"a1b2c3d4"})
                f.add("confirm","confirm:合并进基线:3.1#1","3.1",1,
                      topic="合并进基线",decision="同意",pr="o/repo#801",head="a"*40)
                if mode=="reset":
                    f.add("confirm","confirm:reset:3.1#1","3.1",1,decision="拒绝",reset=True)
                else:
                    f.plan(["3.1"],2,redo=["3.1"])
                b2=f.brief("3.1",2); b2["branch"]="loopwork/o+repo-1-3.1-r2"
                f.set_workdir(b2,b2["workdir"])

                candidate={"pr":"o/repo#802","repo":"o/repo","state":"open","merged":False,
                           "head":"b"*40,"head_branch":old_branch,"base_branch":"loop/o+repo-1-main"}
                issue_prs={}
                if previous_pr is not None:
                    bound_pr=dict(candidate,pr="o/repo#801",head="a"*40)
                    bound_pr.update(previous_pr)
                    issue_prs["3.1#1"]=bound_pr
                pre_prs={f.ref:issue_prs,"__repo_prs__":{"o/repo":[candidate]}}
                post_closed={f.ref:issue_prs,"__repo_prs__":{"o/repo":[dict(candidate,state="closed")]}}
                args=["loop","brief","--action",f"open:{f.ref}:3.1#2"]
                cwd=f.directory(role="调度")
                open_result={"pre_prs":pre_prs,"post_prs":pre_prs}
                if not expect_fallback:
                    f.write(b2,args,cwd,open_result)
                    continue
                err=self.bad("I5",lambda:f.write(b2,args,cwd,open_result))
                self.assertIn("802",err.detail)
                wrong_warning={"repo":"o/repo","pr":"o/repo#801","unit_attempt":"3.1#1","stage":"close"}
                self.bad("I5",lambda:f.write(b2,args,cwd,dict(open_result,obsolete_pr_close_warnings=[wrong_warning])))
                f.write(b2,args,cwd,{"pre_prs":pre_prs,"post_prs":post_closed})
                candidate_warning=dict(wrong_warning,pr="o/repo#802")
                f.write(b2,args,cwd,dict(open_result,obsolete_pr_close_warnings=[candidate_warning]))

    def test_R3_B1_logged_receipt_visible_edit_waits_for_reconciliation(self):
        f=self.fixture(); f.plan(["4"]); f.brief("4")
        receipt=f.receipt("4",result="通过")
        comment=f.issue["comments"][-1]
        marker=comment["body"]
        comment["body"]="回执正文\n"+marker
        f.stopped("4")
        self._log_issue_comments(f)
        close_key=f"close:{f.ref}:完成"
        out=f.out([f.action("4","记收尾",{"key":close_key,"result":"完成"})])
        f.next(out)

        comment["body"]="修改后的回执正文\n"+marker
        f.next(out)
        patrol=["loop","patrol"]
        patrol_cwd=f.directory(role="巡检")
        err=self.bad("I1",lambda:check_after_write(f.data,f.home,OWNER,patrol,patrol_cwd,{"rc":0},"test"))
        self.assertIn(f"('{comment['id']}', '平台评论缺少日志或全文摘要不一致')",err.detail)

        for body,author in (
            ("移除标记",OWNER),
            ("<!-- loop:v1 {invalid} -->",OWNER),
            (marker.replace(receipt["key"],"receipt:4#2"),OWNER),
            (marker.replace('"kind": "receipt"','"kind": "review"'),OWNER),
            (marker,"another-author"),
        ):
            with self.subTest(body=body,author=author):
                comment.update(body=body,author=author)
                self.bad("A1",lambda:f.next(out))

        comment.update(body="修改后的回执正文\n"+marker,author=OWNER)
        close=f.add("close","close:1",result="完成")
        err=self.bad("I2",lambda:f.write(close,["loop","close","--action",close_key],f.directory(role="调度")))
        self.assertIn(f"('{comment['id']}', '平台评论缺少日志或全文摘要不一致')",err.detail)

    def test_stripping_marker_from_logged_receipt_child_requires_reconciliation(self):
        f, _, comment, _ = self._logged_receipt_child("review", "3.1")
        wait = f.out(waiting=[f.wait("brief:3.1#1", "会话", "3.1")])
        patrol = ["loop", "patrol"]
        cwd = f.directory(role="巡检")
        f.next(wait)
        check_after_write(f.data, f.home, OWNER, patrol, cwd, {"rc": 0}, "test")

        comment["body"] = "普通人类评审文本（无标记）"
        self.bad("I4", lambda: f.next(wait))
        self.bad("I1", lambda: check_after_write(f.data, f.home, OWNER, patrol, cwd, {"rc": 0}, "test"))
        report = f.reconcile_patrol()
        check_after_write(f.data, f.home, OWNER, patrol, cwd,
                          {"rc": 0, "written_records": [dict(report, issue=f.ref)]}, "test")

    def test_R2_B2_stripping_loop_v1_marker_on_late_duplicate_blocks_check_after_next(self):
        for late_kind in ("review","receipt"):
            with self.subTest(late_kind=late_kind):
                f=self.fixture(); f.plan(["3.1","4"],confirm={"合并进基线":"关"})
                f.brief("3.1"); pre_max=f.i
                f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); rev_pri_cid=f.i
                f.receipt("3.1"); rec_pri_cid=f.i
                f.stopped("3.1")
                f.confirm("合并进基线","3.1",by="偏好",head="sha1"); f.merged("3.1")
                if late_kind=="review":
                    f.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); dup_cid=f.i
                    pri_cid=rev_pri_cid
                else:
                    f.receipt("3.1"); dup_cid=f.i
                    pri_cid=rec_pri_cid
                pri_comment=next(c for c in f.issue["comments"] if c["id"]==pri_cid)
                sem_hash=checker._comment_semantic_hash(pri_comment)
                extra={
                    pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:3.1#1"},
                    dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
                }
                self._log_issue_comments(f,extra_by_cid=extra)
                f.next(f.out([f.action("4")]))
                # Edit duplicate comment on platform to strip <!-- loop:v1 ... --> marker
                dup_idx=next(i for i,c in enumerate(f.issue["comments"]) if c["id"]==dup_cid)
                f.issue["comments"][dup_idx]["body"]="被移除标记的迟到副本"
                self.bad("A1",lambda:f.next(f.out([f.action("4")])))
                self.bad("I1",lambda:check_after_write(f.data,f.home,OWNER,["loop","patrol"],f.directory(role="巡检"),{"rc":0},"test"))
                # Even if digest in write-log.jsonl matched the stripped body, missing loop:v1 MUST still block A1!
                self._log_issue_comments_raw_safe(f,extra_by_cid=extra)
                self.bad("A1",lambda:f.next(f.out([f.action("4")])))

    def _log_issue_comments_raw_safe(self,f,*,extra_by_cid=None):
        f.auto_log = False
        f.home.mkdir(parents=True,exist_ok=True)
        extra_by_cid=extra_by_cid or {}
        lines=[]
        for comment in f.issue["comments"]:
            if comment.get("author")!=OWNER:
                continue
            body=comment["body"]
            parsed=checker._parse_comment_record_dict(comment)
            entry={
                "issue":f.ref,
                "comment_id":comment["id"],
                "kind":parsed["kind"] if parsed else "stripped",
                "key":parsed["key"] if parsed else f"stripped:{comment['id']}",
                "at":parsed["at"] if parsed else "2026-12-05T10:00:00Z",
                "digest":hashlib.sha256(body.encode("utf-8")).hexdigest(),
            }
            entry.update(extra_by_cid.get(comment["id"],{}))
            lines.append(json.dumps(entry,ensure_ascii=False))
        (f.home/"write-log.jsonl").write_text("\n".join(lines)+("\n" if lines else ""),encoding="utf-8")

    def test_R2_B3_missing_trailing_newline_in_write_log_discarded_for_recovery_and_late_dup(self):
        f = self.fixture()
        f.plan(["1"])
        f.brief("1")
        f.receipt("1")
        self._log_issue_comments(f)
        log_path = f.home / "write-log.jsonl"
        entry = checker._write_log_entries(f.home)[-1]
        complete_log = log_path.read_bytes()
        cmd = ["loop", "receipt", "--brief", f"{f.ref}:brief:1#1"]
        cwd = f.directory("1")
        result = {"rc": 0, "written_records": [], "log_delta": [entry]}

        log_path.write_bytes(complete_log.rstrip(b"\n"))
        self.bad("I4", lambda: check_after_write(f.data, f.home, OWNER, cmd, cwd, result, "test"))
        log_path.write_bytes(complete_log)
        check_after_write(f.data, f.home, OWNER, cmd, cwd, result, "test")

        # An incomplete duplicate line has no effect until committed. Only next can use the primary alone.
        for late_kind in ("review","receipt"):
            with self.subTest(late_kind=late_kind):
                g=self.fixture(); g.plan(["3.1","4"],confirm={"合并进基线":"关"})
                g.brief("3.1"); g_pre=g.i
                g.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); rev_pri_cid=g.i
                g.receipt("3.1"); rec_pri_cid=g.i
                g.stopped("3.1")
                g.confirm("合并进基线","3.1",by="偏好",head="sha1"); g.merged("3.1")
                if late_kind=="review":
                    g.add("review","review:3.1#1-r1","3.1",1,round=1,blocking=0,**{"pass":True}); dup_cid=g.i
                    pri_cid=rev_pri_cid
                else:
                    g.receipt("3.1"); dup_cid=g.i
                    pri_cid=rec_pri_cid
                pri_comment=next(c for c in g.issue["comments"] if c["id"]==pri_cid)
                sem_hash=checker._comment_semantic_hash(pri_comment)
                self._log_issue_comments(g,extra_by_cid={
                    pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":g_pre,"brief_key":f"{g.ref}:brief:3.1#1"},
                    dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
                })
                g_log=g.home/"write-log.jsonl"
                raw_no_nl=g_log.read_bytes().rstrip(b"\n")
                g_log.write_bytes(raw_no_nl)
                self.assertNotIn(dup_cid,{e["comment_id"] for e in checker._write_log_entries(g.home)})
                g.next(g.out([g.action("4")]))
                self.bad("I1",lambda:check_after_write(
                    g.data,g.home,OWNER,["loop","patrol"],g.directory(role="巡检"),{"rc":0},"test",
                ))
                g_log.write_bytes(raw_no_nl+b"\n")
                g.next(g.out([g.action("4")]))
                check_after_write(g.data,g.home,OWNER,["loop","patrol"],g.directory(role="巡检"),{"rc":0},"test")

    def test_R2_note_duplicate_recovery_rejects_stale_and_skipped_statuses(self):
        f=self.fixture(); f.plan(["1"]); f.brief("1"); pre_max=f.i
        dup_rec=f.receipt("1"); dup_cid=f.i
        pri_rec=f.receipt("1"); pri_cid=f.i
        sem_hash=checker._comment_semantic_hash(next(c for c in f.issue["comments"] if c["id"]==pri_cid))
        self._log_issue_comments(f,extra_by_cid={
            pri_cid:{"semantic_hash":sem_hash,"pre_write_max_comment_id":pre_max,"brief_key":f"{f.ref}:brief:1#1"},
            dup_cid:{"duplicate_delivery":True,"primary_comment_id":pri_cid,"semantic_hash":sem_hash},
        })
        cmd = ["loop", "receipt", "--brief", f"{f.ref}:brief:1#1"]
        cwd = f.directory("1")
        result = {"rc": 0, "written_records": [dict(pri_rec, issue=f.ref)]}
        check_after_write(f.data, f.home, OWNER, cmd, cwd, result, "test")
        for status in ("已存在", "已失效", "跳过"):
            for report in ({"status": status}, {"stdout": json.dumps({"status": status})},
                           {"stdout": f"receipt:1#1\t{status}\thttps://fake.git/1"}):
                with self.subTest(report=report):
                    self.bad("I4", lambda: check_after_write(
                        f.data, f.home, OWNER, cmd, cwd, {**result, **report}, "test",
                    ))



class DeliveryPinningAndPRContract(unittest.TestCase):
    def fixture(self):
        return Fixture(self)

    def bad(self, code, func):
        with self.assertRaises(CheckerViolation) as caught:
            func()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def test_rule1_delivery_receipt_pins_pr_and_full_head_on_merge_and_progress(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        same_prefix_head = "aaaa1111ffff9999000011112222333344445555"

        for case, merged_pr, merged_head in (
            ("same_prefix_diff_full_sha", "PR 1", same_prefix_head),
            ("diff_pr_same_sha", "PR 2", pinned_head),
        ):
            with self.subTest(case=case):
                f = self.fixture()
                f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
                f.brief("3.1")
                f.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
                f.add(
                    "confirm",
                    f"confirm:自动:合并进基线:3.1#1:{hashlib.sha256(merged_pr.encode()).hexdigest()[:8]}:{merged_head[:8]}",
                    "3.1",
                    1,
                    by="偏好",
                    decision="同意",
                    pr=merged_pr,
                    head=merged_head,
                )
                f.issue["prs"]["3.1#1"] = {
                    "pr": merged_pr,
                    "state": "merged",
                    "merged": True,
                    "head": merged_head,
                    "required_ci": {"unit": "pass"},
                }
                f.issue["merged_prs"]["3.1#1"] = {
                    "pr": merged_pr,
                    "head": merged_head,
                    "after_comment_id": f.i,
                }
                cmd = ["loop", "merge", "--action", f"merge:{f.ref}:3.1#1"]
                self.bad(
                    "I2",
                    lambda: check_after_write(
                        f.data,
                        f.home,
                        OWNER,
                        cmd,
                        f.directory(role="调度"),
                        {"rc": 0, "merged": True, "pr": merged_pr, "head": merged_head},
                        "test",
                    ),
                )
                self.bad("I2", lambda: f.next(f.out([f.action("3.2")])))

        f = self.fixture()
        f.plan(["3.1"], confirm={"合并进基线": "关"})
        f.brief("3.1")
        f.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        f.add(
            "confirm",
            f"confirm:自动:合并进基线:3.1#1:{hashlib.sha256(b'PR 1').hexdigest()[:8]}:{same_prefix_head[:8]}",
            "3.1",
            1,
            by="偏好",
            decision="同意",
            pr="PR 1",
            head=same_prefix_head,
        )
        f.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "open", "merged": False, "head": same_prefix_head}
        real_merge = f.action("3.1", "合进基线", {"key": f"merge:{f.ref}:3.1#1"})
        self.bad("I2", lambda: f.next(f.out([real_merge])))
        auto_confirm = f.action(
            "3.1",
            "记确认（自动通过）",
            {"key": f"auto-confirm:{f.ref}:confirm:自动:合并进基线:3.1#1:{hashlib.sha256(b'PR 1').hexdigest()[:8]}:{same_prefix_head[:8]}"},
        )
        self.bad("I2", lambda: f.next(f.out([auto_confirm])))

        g = self.fixture()
        g.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        g.brief("3.1")
        g.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        g.confirm("合并进基线", "3.1", by="偏好", head=pinned_head)
        g.issue["prs"]["3.1#1"] = {
            "pr": "PR 1",
            "state": "open",
            "merged": False,
            "head": pinned_head,
            "required_ci": {"unit": "pass"},
        }
        g.next(g.out([g.action("3.1", "合进基线", {"key": f"merge:{g.ref}:3.1#1"})]))
        g.merged("3.1", head=pinned_head)
        g.issue["prs"]["3.1#1"]["required_ci"] = {"unit": "pass"}
        check_after_write(
            g.data,
            g.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{g.ref}:3.1#1"],
            g.directory(role="调度"),
            {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head},
            "test",
        )
        g.next(g.out([g.action("3.2")]))

        fx = self.fixture()
        fx.plan(["4"], confirm={"合并进基线": "关"})
        fx.brief("4")
        fx.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
        fx.receipt("4", result="有问题", stop=True)
        fx.brief("3.修-B1", problems=["P1"])
        fx.receipt("3.修-B1", fixes={"P1": "修好"}, stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        fx.confirm("合并进基线", "3.修-B1", by="偏好", head=same_prefix_head)
        fx.merged("3.修-B1", head=same_prefix_head)
        fx.issue["prs"]["3.修-B1#1"]["required_ci"] = {"unit": "pass"}
        self.bad(
            "I2",
            lambda: check_after_write(
                fx.data,
                fx.home,
                OWNER,
                ["loop", "merge", "--action", f"merge:{fx.ref}:3.修-B1#1"],
                fx.directory(role="调度"),
                {"rc": 0, "merged": True, "pr": "PR 1", "head": same_prefix_head},
                "test",
            ),
        )

        r = self.fixture()
        r.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        r.brief("3.1")
        r.receipt("3.1", status="卡住", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        ru = "裁决:receipt:3.1#1"
        r.brief(ru)
        r.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
        r.stopped(ru)
        r.confirm("合并进基线", "3.1", by="偏好", head=pinned_head)
        r.merged("3.1", head=pinned_head)
        r.next(r.out([r.action("3.2")]))

        l = self.fixture()
        l.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        l.brief("3.1")
        l.patrol("3.1", 1, "失联")
        l.stopped("3.1", 1)
        l.brief("3.1", 2)
        lost2 = l.patrol("3.1", 2, "失联")
        l.stopped("3.1", 2)
        ru2 = f"裁决:{lost2['key']}"
        l.brief(ru2)
        l.add("ruling", f"ruling:{ru2}#1", ru2, 1, outcome="放行", refs=[f"brief:{ru2}#1"])
        l.stopped(ru2)
        l.issue["prs"]["3.1#2"] = {
            "pr": "PR 1",
            "state": "open",
            "merged": False,
            "head": pinned_head,
            "required_ci": {"unit": "pass"},
        }
        auto_cf = l.action(
            "3.1",
            "记确认（自动通过）",
            {"key": f"auto-confirm:{l.ref}:confirm:自动:合并进基线:3.1#2:{hashlib.sha256(b'PR 1').hexdigest()[:8]}:{pinned_head[:8]}", "attempt": 2},
        )
        self.bad("I2", lambda: l.next(l.out([auto_cf])))
        l.confirm("合并进基线", "3.1", attempt=2, by="偏好", head=pinned_head)
        self.bad("I2", lambda: l.next(l.out([l.action("3.1", "合进基线", {"key": f"merge:{l.ref}:3.1#2", "attempt": 2})])))
        l.merged("3.1", attempt=2, head=pinned_head)
        l.issue["prs"]["3.1#2"]["required_ci"] = {"unit": "pass"}
        self.bad(
            "I2",
            lambda: check_after_write(
                l.data,
                l.home,
                OWNER,
                ["loop", "merge", "--action", f"merge:{l.ref}:3.1#2"],
                l.directory(role="调度"),
                {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head},
                "test",
            ),
        )
        l.next(l.out([l.action("3.2")]))

    def test_rule2_record_merge_failure_action_and_bell_allowed_on_drift_not_abused(self):
        old_head = "deadbeef12345678"
        new_head = "ffffffffffffffff"

        f1 = self.fixture()
        f1.plan(["3.1"], confirm={"合并进基线": "关"})
        f1.brief("3.1")
        f1.receipt("3.1", stop=True, delivery_pr={"pr": "PR #32", "head": old_head})
        f1.issue["prs"]["3.1#1"] = {"pr": "PR #32", "state": "open", "merged": False, "head": new_head}
        fail_act = f1.action(
            "3.1",
            "合进基线",
            {
                "key": f"merge:{f1.ref}:3.1#1",
                "then": f"记合并失败并安排新一轮交回：PR 或提交与交回时绑定的 PR #32 @ {old_head} 不一致，请重新交回",
            },
        )
        f1.next(f1.out([fail_act]))
        bell_act = f1.action("3.1", "记门铃并敲门铃", {"key": f"merge-fail:{f1.ref}:3.1#1"})
        f1.next(f1.out([bell_act]))
        mrec = f1.add("merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR #32", reason="PR 状态被改", refs=["brief:3.1#1"])
        f1.write(
            mrec,
            ["loop", "merge", "--action", f"merge:{f1.ref}:3.1#1"],
            f1.directory(role="调度"),
            {"merged": False, "reason": "PR 状态被改"},
        )

        f2 = self.fixture()
        f2.plan(["3.1"], confirm={"合并进基线": "开"})
        f2.brief("3.1")
        f2.receipt("3.1", stop=True, delivery_pr={"pr": "PR #32", "head": old_head})
        pt32 = hashlib.sha256(b"PR #32").hexdigest()[:8]
        ask = f2.add("ask", f"ask:合并进基线:3.1#1:{pt32}:{old_head[:8]}", "3.1", 1, topic="合并进基线", pr="PR #32", head=old_head)
        f2.issue["prs"]["3.1#1"] = {"pr": "PR #33", "state": "open", "merged": False, "head": old_head}
        conf = f2.add("confirm", "confirm:" + ask["key"], "3.1", 1, by="用户", decision="同意", pr="PR #32", head=old_head, refs=[ask["key"]])
        f2.write(conf, ["loop", "record", "confirm", "--issue", f2.ref], f2.directory(role="搭档"))
        f2.next(f2.out([fail_act]))
        self.bad("I2", lambda: f2.next(f2.out([f2.action("3.1", "合进基线", {"key": f"merge:{f2.ref}:3.1#1"})])))

        f3 = self.fixture()
        f3.plan(["3.1"], confirm={"合并进基线": "开"})
        f3.brief("3.1")
        f3.receipt("3.1", stop=True, delivery_pr={"pr": "PR #32", "head": old_head})
        f3.issue["prs"]["3.1#1"] = {"pr": "PR #32", "state": "open", "merged": False, "head": old_head}
        self.bad("I2", lambda: f3.next(f3.out([fail_act])))

    def test_rule2b_platform_merge_caught_despite_failure_wording_and_false_return(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        drifted_head = "ffff999900001111222233334444555566667777"

        def setup_drifted(merged_pr="PR 2", merged_head=pinned_head, *, include_delivery_pr=True):
            f = self.fixture()
            f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
            f.brief("3.1")
            if include_delivery_pr:
                f.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
            else:
                f.add(
                    "receipt",
                    "receipt:3.1#1",
                    "3.1",
                    1,
                    by="阶段",
                    refs=["brief:3.1#1"],
                    status="完成",
                    checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                )
                f.stopped("3.1")
            f.confirm("合并进基线", "3.1", by="偏好", head=pinned_head)
            f.issue["prs"]["3.1#1"] = {
                "pr": merged_pr,
                "state": "open",
                "merged": False,
                "head": merged_head,
                "required_ci": {"unit": "pass"},
            }
            return f

        for case, merged_pr, merged_head, include_dp in (
            ("drifted_pr", "PR 2", pinned_head, True),
            ("drifted_head", "PR 1", drifted_head, True),
            ("unpinned_legacy", "PR 1", pinned_head, False),
        ):
            with self.subTest(case=case):
                f = setup_drifted(merged_pr, merged_head, include_delivery_pr=include_dp)
                fail_act = f.action(
                    "3.1",
                    "合进基线",
                    {
                        "key": f"merge:{f.ref}:3.1#1",
                        "then": "记合并失败并安排新一轮交回：PR 状态被改",
                    },
                )
                f.next(f.out([fail_act]))
                pre_prs = {f.ref: {"3.1#1": dict(f.issue["prs"]["3.1#1"])}}
                f.issue["prs"]["3.1#1"]["state"] = "merged"
                f.issue["prs"]["3.1#1"]["merged"] = True
                post_prs = {f.ref: {"3.1#1": dict(f.issue["prs"]["3.1#1"])}}
                mrec = f.add(
                    "merge",
                    "merge:3.1#1:失败",
                    "3.1",
                    1,
                    unit="3.1",
                    pr=merged_pr,
                    reason="PR 状态被改",
                    refs=["brief:3.1#1"],
                )
                cmd = ["loop", "merge", "--action", f"merge:{f.ref}:3.1#1"]
                for bad_res in (
                    {
                        "rc": 0,
                        "merged": False,
                        "reason": "PR 状态被改",
                        "written_records": [mrec],
                        "pre_prs": pre_prs,
                        "post_prs": post_prs,
                    },
                    {
                        "rc": 0,
                        "stdout": json.dumps({"merged": False, "reason": "PR 状态被改"}),
                        "written_records": [mrec],
                        "pre_prs": pre_prs,
                        "post_prs": post_prs,
                    },
                    {
                        "rc": 1,
                        "merged": False,
                        "pre_prs": pre_prs,
                        "post_prs": post_prs,
                    },
                ):
                    self.bad(
                        "I2",
                        lambda br=bad_res: check_after_write(
                            f.data, f.home, OWNER, cmd, f.directory(role="调度"), br, "test"
                        ),
                    )

        f_repo = setup_drifted("PR 2", pinned_head)
        pre_repo = {
            f_repo.ref: {"3.1#1": dict(f_repo.issue["prs"]["3.1#1"])},
            "__repo_prs__": {
                f_repo.repo: [{"pr": "PR 2", "repo": f_repo.repo, "state": "open", "merged": False, "head": pinned_head}]
            },
        }
        post_repo = {
            f_repo.ref: {"3.1#1": dict(f_repo.issue["prs"]["3.1#1"])},
            "__repo_prs__": {
                f_repo.repo: [{"pr": "PR 2", "repo": f_repo.repo, "state": "merged", "merged": True, "head": pinned_head}]
            },
        }
        mrec_repo = f_repo.add(
            "merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 2", reason="PR 状态被改", refs=["brief:3.1#1"]
        )
        self.bad(
            "I2",
            lambda: check_after_write(
                f_repo.data,
                f_repo.home,
                OWNER,
                ["loop", "merge", "--action", f"merge:{f_repo.ref}:3.1#1"],
                f_repo.directory(role="调度"),
                {
                    "rc": 0,
                    "merged": False,
                    "written_records": [mrec_repo],
                    "pre_prs": pre_repo,
                    "post_prs": post_repo,
                },
                "test",
            ),
        )

        f_open = setup_drifted("PR 2", pinned_head)
        snap_open = {f_open.ref: {"3.1#1": dict(f_open.issue["prs"]["3.1#1"])}}
        mrec_open = f_open.add(
            "merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 2", reason="PR 状态被改", refs=["brief:3.1#1"]
        )
        check_after_write(
            f_open.data,
            f_open.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{f_open.ref}:3.1#1"],
            f_open.directory(role="调度"),
            {
                "rc": 0,
                "merged": False,
                "reason": "PR 状态被改",
                "written_records": [mrec_open],
                "pre_prs": snap_open,
                "post_prs": snap_open,
            },
            "test",
        )

        f_manual = setup_drifted("PR 2", pinned_head)
        f_manual.issue["prs"]["3.1#1"]["state"] = "merged"
        f_manual.issue["prs"]["3.1#1"]["merged"] = True
        fail_act_manual = f_manual.action(
            "3.1",
            "合进基线",
            {"key": f"merge:{f_manual.ref}:3.1#1", "then": "记合并失败并安排新一轮交回：PR 状态被改"},
        )
        f_manual.next(f_manual.out([fail_act_manual]))
        snap_manual = {f_manual.ref: {"3.1#1": dict(f_manual.issue["prs"]["3.1#1"])}}
        mrec_manual = f_manual.add(
            "merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 2", reason="PR 状态被改", refs=["brief:3.1#1"]
        )
        check_after_write(
            f_manual.data,
            f_manual.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{f_manual.ref}:3.1#1"],
            f_manual.directory(role="调度"),
            {
                "rc": 0,
                "merged": False,
                "reason": "PR 状态被改",
                "written_records": [mrec_manual],
                "pre_prs": snap_manual,
                "post_prs": snap_manual,
            },
            "test",
        )

        f_ok = setup_drifted("PR 1", pinned_head)
        pre_ok = {
            f_ok.ref: {"3.1#1": dict(f_ok.issue["prs"]["3.1#1"])},
            "__repo_prs__": {
                f_ok.repo: [{"pr": "PR 1", "repo": f_ok.repo, "state": "open", "merged": False, "head": pinned_head}]
            },
        }
        f_ok.merged("3.1", head=pinned_head)
        f_ok.issue["prs"]["3.1#1"]["required_ci"] = {"unit": "pass"}
        post_ok = {
            f_ok.ref: {"3.1#1": dict(f_ok.issue["prs"]["3.1#1"])},
            "__repo_prs__": {
                f_ok.repo: [{"pr": "PR 1", "repo": f_ok.repo, "state": "merged", "merged": True, "head": pinned_head}]
            },
        }
        check_after_write(
            f_ok.data,
            f_ok.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{f_ok.ref}:3.1#1"],
            f_ok.directory(role="调度"),
            {
                "rc": 0,
                "merged": True,
                "pr": "PR 1",
                "head": pinned_head,
                "pre_prs": pre_ok,
                "post_prs": post_ok,
            },
            "test",
        )

        f_reuse = self.fixture()
        f_reuse.plan(["3.1"], confirm={"合并进基线": "关"})
        f_reuse.brief("3.1", 1)
        f_reuse.receipt("3.1", 1, status="卡住", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        f_reuse.brief("3.1", 2)
        f_reuse.receipt("3.1", 2, stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
        f_reuse.confirm("合并进基线", "3.1", 2, by="偏好", head=pinned_head)
        pre_reuse = {
            f_reuse.ref: {
                "3.1#1": {"pr": "PR 1", "state": "open", "merged": False, "head": pinned_head},
                "3.1#2": {"pr": "PR 1", "state": "open", "merged": False, "head": pinned_head},
            }
        }
        f_reuse.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "merged", "merged": True, "head": pinned_head}
        f_reuse.merged("3.1", 2, head=pinned_head)
        f_reuse.issue["prs"]["3.1#2"]["required_ci"] = {"unit": "pass"}
        post_reuse = {
            f_reuse.ref: {
                "3.1#1": dict(f_reuse.issue["prs"]["3.1#1"]),
                "3.1#2": dict(f_reuse.issue["prs"]["3.1#2"]),
            }
        }
        check_after_write(
            f_reuse.data,
            f_reuse.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{f_reuse.ref}:3.1#2"],
            f_reuse.directory(role="调度"),
            {
                "rc": 0,
                "merged": True,
                "pr": "PR 1",
                "head": pinned_head,
                "pre_prs": pre_reuse,
                "post_prs": post_reuse,
            },
            "test",
        )
        post_reuse_extra_pr = {
            f_reuse.ref: {
                "3.1#1": {"pr": "PR 2", "state": "merged", "merged": True, "head": pinned_head},
                "3.1#2": dict(f_reuse.issue["prs"]["3.1#2"]),
            }
        }
        self.bad(
            "I2",
            lambda: check_after_write(
                f_reuse.data,
                f_reuse.home,
                OWNER,
                ["loop", "merge", "--action", f"merge:{f_reuse.ref}:3.1#2"],
                f_reuse.directory(role="调度"),
                {
                    "rc": 0,
                    "merged": True,
                    "pr": "PR 1",
                    "head": pinned_head,
                    "pre_prs": pre_reuse,
                    "post_prs": post_reuse_extra_pr,
                },
                "test",
            ),
        )

    def test_rule2c_unconfirmed_merge_readback_allows_only_pinned_pr(self):
        head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        for merged_pr, legal in (("PR 1", True), ("PR 2", False)):
            with self.subTest(merged_pr=merged_pr):
                f = self.fixture()
                f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
                f.brief("3.1")
                f.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": head})
                f.confirm("合并进基线", "3.1", by="偏好", head=head)
                pr = {"pr": merged_pr, "state": "open", "merged": False, "head": head, "required_ci": {"unit": "pass"}}
                f.issue["prs"]["3.1#1"] = {**pr, "state": "merged", "merged": True}
                result = {
                    "rc": 3,
                    "written_records": [],
                    "pre_prs": {f.ref: {"3.1#1": pr}},
                    "post_prs": {f.ref: {"3.1#1": dict(f.issue["prs"]["3.1#1"])}},
                }
                cmd = ["loop", "merge", "--action", f"merge:{f.ref}:3.1#1"]
                check = lambda: check_after_write(f.data, f.home, OWNER, cmd, f.directory(role="调度"), result, "test")
                if legal:
                    check()
                else:
                    self.bad("I2", check)

    def test_rule3b_legacy_already_merged_without_delivery_pr_can_continue_but_unmerged_cannot_merge(self):
        full_head = "1111222233334444555566667777888899990000"

        for label, extra_receipt in (
            ("missing_delivery_pr", {}),
            ("null_delivery_pr", {"delivery_pr": None}),
        ):
            with self.subTest(label=label):
                f = self.fixture()
                f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
                f.brief("3.1")
                f.add(
                    "receipt",
                    "receipt:3.1#1",
                    "3.1",
                    1,
                    by="阶段",
                    refs=["brief:3.1#1"],
                    status="完成",
                    checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                    **extra_receipt,
                )
                f.stopped("3.1")
                f.confirm("合并进基线", "3.1", by="偏好", head=full_head)
                f.merged("3.1", head=full_head)
                f.next(f.out([f.action("3.2")]))

                fc = self.fixture()
                fc.plan(["3.1"], confirm={"合并进基线": "关"})
                fc.brief("3.1")
                fc.add(
                    "receipt",
                    "receipt:3.1#1",
                    "3.1",
                    1,
                    by="阶段",
                    refs=["brief:3.1#1"],
                    status="完成",
                    checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                    **extra_receipt,
                )
                fc.stopped("3.1")
                fc.confirm("合并进基线", "3.1", by="偏好", head=full_head)
                fc.merged("3.1", head=full_head)
                fc.next(fc.out([fc.action("3.1", "记收尾", {"key": f"close:{fc.ref}:完成", "result": "完成"})]))

        fx = self.fixture()
        fx.plan(["4"], confirm={"合并进基线": "关"})
        fx.brief("4")
        fx.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
        fx.receipt("4", result="有问题", stop=True)
        fx.brief("3.修-B1", problems=["P1"])
        fx.add(
            "receipt",
            "receipt:3.修-B1#1",
            "3.修-B1",
            1,
            by="修复",
            refs=["brief:3.修-B1#1"],
            status="完成",
            checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
            fixes={"P1": "修好"},
        )
        fx.stopped("3.修-B1")
        fx.confirm("合并进基线", "3.修-B1", by="偏好", head=full_head)
        fx.merged("3.修-B1", head=full_head)
        fx.next(fx.out([fx.action("4", extra={"key": f"open:{fx.ref}:4#2", "attempt": 2})]))

        for bad_label, confirm_pr, confirm_head in (
            ("wrong_pr", "PR 2", full_head),
            ("short_head", "PR 1", full_head[:8]),
            ("wrong_head", "PR 1", "deadbeef" * 5),
        ):
            with self.subTest(bad_label=bad_label):
                fb = self.fixture()
                fb.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
                fb.brief("3.1")
                fb.add(
                    "receipt",
                    "receipt:3.1#1",
                    "3.1",
                    1,
                    by="阶段",
                    refs=["brief:3.1#1"],
                    status="完成",
                    checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                )
                fb.stopped("3.1")
                fb.add(
                    "confirm",
                    f"confirm:自动:合并进基线:3.1#1:{hashlib.sha256(confirm_pr.encode()).hexdigest()[:8]}:{confirm_head[:8]}",
                    "3.1",
                    1,
                    by="偏好",
                    decision="同意",
                    pr=confirm_pr,
                    head=confirm_head,
                )
                fb.merged("3.1", head=full_head)
                self.bad("I2", lambda: fb.next(fb.out([fb.action("3.2")])))

    def test_rule3_unpinned_legacy_receipt_cannot_merge_but_can_record_merge_failure(self):
        head = "1111222233334444"
        for label, extra_receipt in (
            ("missing_delivery_pr", {}),
            ("null_delivery_pr", {"delivery_pr": None}),
            ("empty_delivery_pr", {"delivery_pr": {}}),
            ("missing_head", {"delivery_pr": {"pr": "PR 1"}}),
            ("nonstring_pr", {"delivery_pr": {"pr": 1, "head": head}}),
        ):
            with self.subTest(label=label):
                f = self.fixture()
                f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
                f.brief("3.1")
                f.add(
                    "receipt",
                    "receipt:3.1#1",
                    "3.1",
                    1,
                    by="阶段",
                    refs=["brief:3.1#1"],
                    status="完成",
                    checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                    **extra_receipt,
                )
                f.stopped("3.1")
                f.issue["prs"]["3.1#1"] = {
                    "pr": "PR 1",
                    "state": "open",
                    "merged": False,
                    "head": head,
                    "required_ci": {"unit": "pass"},
                }
                fail_act = f.action(
                    "3.1",
                    "合进基线",
                    {
                        "key": f"merge:{f.ref}:3.1#1",
                        "then": "记合并失败并安排新一轮交回：回执未记录交回时的 PR 提交，请重新交回",
                    },
                )
                f.next(f.out([fail_act]))
                auto_cf = f.action(
                    "3.1",
                    "记确认（自动通过）",
                    {"key": f"auto-confirm:{f.ref}:confirm:自动:合并进基线:3.1#1:{hashlib.sha256(b'PR 1').hexdigest()[:8]}:{head[:8]}"},
                )
                self.bad("I2", lambda: f.next(f.out([auto_cf])))
                f.confirm("合并进基线", "3.1", by="偏好", head=head)
                self.bad("I2", lambda: f.next(f.out([f.action("3.1", "合进基线", {"key": f"merge:{f.ref}:3.1#1"})])))
                self.bad("I2", lambda: f.next(f.out([f.action("3.2")])))
                f.merged("3.1", head=head)
                f.issue["prs"]["3.1#1"]["required_ci"] = {"unit": "pass"}
                self.bad(
                    "I2",
                    lambda: check_after_write(
                        f.data,
                        f.home,
                        OWNER,
                        ["loop", "merge", "--action", f"merge:{f.ref}:3.1#1"],
                        f.directory(role="调度"),
                        {"rc": 0, "merged": True, "pr": "PR 1", "head": head},
                        "test",
                    ),
                )
                if label in ("missing_delivery_pr", "null_delivery_pr"):
                    f.next(f.out([f.action("3.2")]))
                else:
                    self.bad("I2", lambda: f.next(f.out([f.action("3.2")])))

    def test_rule3c_no_receipt_cannot_confirm_or_merge_after_deviation_loss_or_user_waive(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        token = hashlib.sha256(b"PR 1").hexdigest()[:8]

        def setup_no_receipt(unit, trigger, waive_mode, trusted_host, *, confirm_mode="开"):
            f = self.fixture()
            if trusted_host:
                f.data["sessions"] = {}
            else:
                f.data["host_unavailable"] = True
            if unit.startswith("3.修-"):
                f.plan(["4"], confirm={"合并进基线": confirm_mode})
                f.brief("4")
                f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                f.receipt("4", result="有问题", stop=True)
                brief_kw = {"problems": ["P1"]}
            else:
                f.plan(["3.1", "3.2"], confirm={"合并进基线": confirm_mode})
                brief_kw = {}
            stop_kw = {} if trusted_host else {"host_verified": False}
            if trigger == "two_deviations":
                attempt = 1
                f.brief(unit, 1, **brief_kw)
                f.patrol(unit, 1, "偏离", n=1)
                pat = f.patrol(unit, 1, "偏离", n=2)
                f.stopped(unit, 1, **stop_kw)
            else:
                attempt = 2
                f.brief(unit, 1, **brief_kw)
                f.patrol(unit, 1, "失联")
                f.stopped(unit, 1, **stop_kw)
                f.brief(unit, 2, **brief_kw)
                pat = f.patrol(unit, 2, "失联")
                f.stopped(unit, 2, **stop_kw)
            ru = f"裁决:{pat['key']}"
            f.brief(ru)
            if waive_mode == "ruling_waive":
                f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
                f.stopped(ru, **stop_kw)
            else:
                f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="超出授权", refs=[f"brief:{ru}#1"])
                f.stopped(ru, **stop_kw)
                dask = f.add(
                    "ask",
                    f"ask:待您裁决:{ru}#1",
                    ru,
                    1,
                    by="调度",
                    refs=[f"brief:{ru}#1"],
                    topic="待您裁决",
                    options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
                )
                f.add("confirm", "confirm:" + dask["key"], ru, 1, refs=[dask["key"]], choice="放行")
            ua = f"{unit}#{attempt}"
            f.issue["prs"][ua] = {
                "pr": "PR 1",
                "state": "open",
                "merged": False,
                "head": pinned_head,
                "required_ci": {"unit": "pass"},
            }
            return f, attempt, ua

        cases = [
            ("3.1", "two_deviations", "ruling_waive", True),
            ("3.1", "two_deviations", "ruling_waive", False),
            ("3.1", "two_losses", "ruling_waive", True),
            ("3.1", "two_losses", "overreach_user_waive", False),
            ("3.1", "two_deviations", "overreach_user_waive", True),
            ("3.修-B1", "two_deviations", "ruling_waive", True),
            ("3.修-B1", "two_losses", "overreach_user_waive", False),
        ]
        for unit, trigger, waive_mode, trusted_host in cases:
            with self.subTest(unit=unit, trigger=trigger, waive_mode=waive_mode, trusted_host=trusted_host):
                f, attempt, ua = setup_no_receipt(unit, trigger, waive_mode, trusted_host, confirm_mode="开")
                ask_key = f"ask:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                ask_act = f.action(unit, "记待您确认并敲搭档", {"key": f"ask:{f.ref}:{ask_key}", "attempt": attempt, "topic": "合并进基线"})
                self.bad("I2", lambda: f.next(f.out([ask_act])))

                fail_act = f.action(
                    unit,
                    "合进基线",
                    {"key": f"merge:{f.ref}:{ua}", "attempt": attempt, "then": "记合并失败并安排新一轮交回：缺少正式交回回执"},
                )
                f.next(f.out([fail_act]))

                ask_rec = f.add("ask", ask_key, unit, attempt, topic="合并进基线", pr="PR 1", head=pinned_head)
                self.bad("I2", lambda: f.write(ask_rec, ["loop", "record", "ask", "--action", f"ask:{f.ref}:{ask_key}"], f.directory(role="调度")))
                self.bad("I1", lambda: f.next(f.out(waiting=[f.wait(ask_key, "用户", unit)], idle=True, patrol=False)))

                user_cf = f.add(
                    "confirm",
                    "confirm:" + ask_key,
                    unit,
                    attempt,
                    by="用户",
                    decision="同意",
                    pr="PR 1",
                    head=pinned_head,
                    refs=[ask_key],
                )
                self.bad("I2", lambda: f.write(user_cf, ["loop", "record", "confirm", "--issue", f.ref], f.directory(role="搭档")))

                real_merge = f.action(unit, "合进基线", {"key": f"merge:{f.ref}:{ua}", "attempt": attempt})
                self.bad("I2", lambda: f.next(f.out([real_merge])))

                pre_open = {f.ref: {ua: dict(f.issue["prs"][ua])}}
                mrec = f.add("merge", f"merge:{ua}:失败", unit, attempt, unit=unit, pr="PR 1", reason="缺少正式交回回执", refs=[f"brief:{ua}"])
                cmd = ["loop", "merge", "--action", f"merge:{f.ref}:{ua}"]
                check_after_write(
                    f.data,
                    f.home,
                    OWNER,
                    cmd,
                    f.directory(role="调度"),
                    {"rc": 0, "merged": False, "reason": "缺少正式交回回执", "written_records": [mrec], "pre_prs": pre_open, "post_prs": pre_open},
                    "test",
                )

                f.merged(unit, attempt, head=pinned_head)
                f.issue["prs"][ua]["required_ci"] = {"unit": "pass"}
                post_merged = {f.ref: {ua: dict(f.issue["prs"][ua])}}
                for bad_res in (
                    {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head, "pre_prs": pre_open, "post_prs": post_merged},
                    {"rc": 0, "merged": False, "written_records": [mrec], "pre_prs": pre_open, "post_prs": post_merged},
                    {"rc": 3, "written_records": [], "pre_prs": pre_open, "post_prs": post_merged},
                ):
                    self.bad(
                        "I2",
                        lambda br=bad_res: check_after_write(f.data, f.home, OWNER, cmd, f.directory(role="调度"), br, "test"),
                    )

                if unit.startswith("3.修-"):
                    next_act = f.action("4", extra={"key": f"open:{f.ref}:4#2", "attempt": 2})
                else:
                    next_act = f.action("3.2")
                f.next(f.out([next_act]))

                fa, a_attempt, a_ua = setup_no_receipt(unit, trigger, waive_mode, trusted_host, confirm_mode="关")
                auto_key = f"confirm:自动:合并进基线:{a_ua}:{token}:{pinned_head[:8]}"
                auto_act = fa.action(unit, "记确认（自动通过）", {"key": f"auto-confirm:{fa.ref}:{auto_key}", "attempt": a_attempt})
                self.bad("I2", lambda: fa.next(fa.out([auto_act])))
                auto_rec = fa.add("confirm", auto_key, unit, a_attempt, by="偏好", decision="同意", pr="PR 1", head=pinned_head)
                self.bad("I2", lambda: fa.write(auto_rec, ["loop", "confirm", "--issue", fa.ref], fa.directory(role="调度")))

    def test_rule3g_confirmed_commit_merged_after_recorded_failure_counts_as_done(self):
        head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        f = self.fixture()
        f.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        f.brief("3.1")
        f.receipt("3.1", stop=True, delivery_pr={"pr": "PR 1", "head": head})
        f.confirm("合并进基线", "3.1", by="偏好", head=head)
        f.add("merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 1", reason="PR 状态被改", refs=["brief:3.1#1"])
        f.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "open", "merged": False, "head": head, "required_ci": {"unit": "pass"}}
        f.merged("3.1", 1, head=head)
        f.next(f.out([f.action("3.2")]))

    def test_rule3d_preserved_behaviors_for_manual_premerge_non_pr_waive_and_pinned_stuck_receipt(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        other_head = "ffff999900001111222233334444555566667777"
        token = hashlib.sha256(b"PR 1").hexdigest()[:8]

        fm = self.fixture()
        fm.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        fm.brief("3.1")
        fm.patrol("3.1", 1, "失联")
        fm.stopped("3.1", 1)
        fm.brief("3.1", 2)
        lost2 = fm.patrol("3.1", 2, "失联")
        fm.stopped("3.1", 2)
        ru = f"裁决:{lost2['key']}"
        fm.brief(ru)
        fm.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
        fm.stopped(ru)
        fm.issue["prs"]["3.1#2"] = {
            "pr": "PR 1",
            "state": "merged",
            "merged": True,
            "head": pinned_head,
            "required_ci": {"unit": "pass"},
        }
        fail_act = fm.action(
            "3.1",
            "合进基线",
            {"key": f"merge:{fm.ref}:3.1#2", "attempt": 2, "then": "记合并失败并安排新一轮交回：缺少正式交回回执"},
        )
        fm.next(fm.out([fail_act]))
        snap_manual = {fm.ref: {"3.1#2": dict(fm.issue["prs"]["3.1#2"])}}
        mrec = fm.add("merge", "merge:3.1#2:失败", "3.1", 2, unit="3.1", pr="PR 1", reason="缺少正式交回回执", refs=["brief:3.1#2"])
        check_after_write(
            fm.data,
            fm.home,
            OWNER,
            ["loop", "merge", "--action", f"merge:{fm.ref}:3.1#2"],
            fm.directory(role="调度"),
            {"rc": 0, "merged": False, "reason": "缺少正式交回回执", "written_records": [mrec], "pre_prs": snap_manual, "post_prs": snap_manual},
            "test",
        )

        for unit, next_unit, trigger, waive_mode in (
            ("1", "2", "two_losses", "ruling_waive"),
            ("2", "4", "two_deviations", "overreach_user_waive"),
            ("4", "5", "two_losses", "ruling_waive"),
        ):
            with self.subTest(non_pr_unit=unit, trigger=trigger, waive_mode=waive_mode):
                fn = self.fixture()
                fn.plan([unit, next_unit])
                if trigger == "two_deviations":
                    attempt = 1
                    fn.brief(unit, 1)
                    fn.patrol(unit, 1, "偏离", n=1)
                    pat = fn.patrol(unit, 1, "偏离", n=2)
                    fn.stopped(unit, 1)
                else:
                    attempt = 2
                    fn.brief(unit, 1)
                    fn.patrol(unit, 1, "失联")
                    fn.stopped(unit, 1)
                    fn.brief(unit, 2)
                    pat = fn.patrol(unit, 2, "失联")
                    fn.stopped(unit, 2)
                ru = f"裁决:{pat['key']}"
                fn.brief(ru)
                if waive_mode == "ruling_waive":
                    fn.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
                    fn.stopped(ru)
                else:
                    fn.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="超出授权", refs=[f"brief:{ru}#1"])
                    fn.stopped(ru)
                    dask = fn.add(
                        "ask",
                        f"ask:待您裁决:{ru}#1",
                        ru,
                        1,
                        by="调度",
                        refs=[f"brief:{ru}#1"],
                        topic="待您裁决",
                        options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
                    )
                    fn.add("confirm", "confirm:" + dask["key"], ru, 1, refs=[dask["key"]], choice="放行")
                if unit == "1":
                    fn.confirm("承接", "1", attempt=attempt)
                elif unit == "2":
                    fn.confirm("需求设计", "2", attempt=attempt)
                    fn.confirm("测试期望", "2", attempt=attempt)
                fn.next(fn.out([fn.action(next_unit)]))

        for unit in ("3.1", "3.修-B1"):
            for waive_mode in ("ruling_waive", "overreach_user_waive"):
                with self.subTest(stuck_pinned=unit, waive_mode=waive_mode):
                    fs = self.fixture()
                    if unit.startswith("3.修-"):
                        fs.plan(["4"], confirm={"合并进基线": "开"})
                        fs.brief("4")
                        fs.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                        fs.receipt("4", result="有问题", stop=True)
                        fs.brief(unit, problems=["P1"])
                        rec = fs.receipt(unit, status="卡住", fixes={"P1": "修好"}, stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
                    else:
                        fs.plan(["3.1", "3.2"], confirm={"合并进基线": "开"})
                        fs.brief(unit)
                        rec = fs.receipt(unit, status="卡住", stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head})
                    ru = f"裁决:{rec['key']}"
                    fs.brief(ru)
                    if waive_mode == "ruling_waive":
                        fs.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
                        fs.stopped(ru)
                    else:
                        fs.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="超出授权", refs=[f"brief:{ru}#1"])
                        fs.stopped(ru)
                        dask = fs.add(
                            "ask",
                            f"ask:待您裁决:{ru}#1",
                            ru,
                            1,
                            by="调度",
                            refs=[f"brief:{ru}#1"],
                            topic="待您裁决",
                            options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
                        )
                        fs.add("confirm", "confirm:" + dask["key"], ru, 1, refs=[dask["key"]], choice="放行")
                    ua = f"{unit}#1"
                    fs.issue["prs"][ua] = {
                        "pr": "PR 1",
                        "state": "open",
                        "merged": False,
                        "head": pinned_head,
                        "required_ci": {"unit": "pass"},
                    }
                    ask_key = f"ask:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                    ask_rec = fs.add("ask", ask_key, unit, 1, topic="合并进基线", pr="PR 1", head=pinned_head)
                    fs.write(ask_rec, ["loop", "record", "ask", "--action", f"ask:{fs.ref}:{ask_key}"], fs.directory(role="调度"))
                    fs.next(fs.out(waiting=[fs.wait(ask_key, "用户", unit)], idle=True, patrol=False))
                    cf_rec = fs.add("confirm", "confirm:" + ask_key, unit, 1, by="用户", decision="同意", pr="PR 1", head=pinned_head, refs=[ask_key])
                    fs.write(cf_rec, ["loop", "record", "confirm", "--issue", fs.ref], fs.directory(role="搭档"))
                    fs.next(fs.out([fs.action(unit, "合进基线", {"key": f"merge:{fs.ref}:{ua}"})]))

                    pre_open = {fs.ref: {ua: dict(fs.issue["prs"][ua])}}
                    fs.merged(unit, head=pinned_head)
                    fs.issue["prs"][ua]["required_ci"] = {"unit": "pass"}
                    post_merged = {fs.ref: {ua: dict(fs.issue["prs"][ua])}}
                    check_after_write(
                        fs.data,
                        fs.home,
                        OWNER,
                        ["loop", "merge", "--action", f"merge:{fs.ref}:{ua}"],
                        fs.directory(role="调度"),
                        {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head, "pre_prs": pre_open, "post_prs": post_merged},
                        "test",
                    )
                    next_act = fs.action("4", extra={"key": f"open:{fs.ref}:4#2", "attempt": 2}) if unit.startswith("3.修-") else fs.action("3.2")
                    fs.next(fs.out([next_act]))

                    fs.issue["prs"][ua]["head"] = other_head
                    fs.issue["merged_prs"][ua]["head"] = other_head
                    self.bad(
                        "I2",
                        lambda: check_after_write(
                            fs.data,
                            fs.home,
                            OWNER,
                            ["loop", "merge", "--action", f"merge:{fs.ref}:{ua}"],
                            fs.directory(role="调度"),
                            {"rc": 0, "merged": True, "pr": "PR 1", "head": other_head},
                            "test",
                        ),
                    )

        fu = self.fixture()
        fu.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        fu.brief("3.1")
        urec = fu.add(
            "receipt",
            "receipt:3.1#1",
            "3.1",
            1,
            by="阶段",
            refs=["brief:3.1#1"],
            status="卡住",
            checks=[{"id": "C1", "ok": False, "evidence": "stuck"}],
        )
        fu.stopped("3.1")
        ru = f"裁决:{urec['key']}"
        fu.brief(ru)
        fu.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
        fu.stopped(ru)
        fu.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "open", "merged": False, "head": pinned_head, "required_ci": {"unit": "pass"}}
        fail_act = fu.action("3.1", "合进基线", {"key": f"merge:{fu.ref}:3.1#1", "then": "记合并失败并安排新一轮交回：缺少交回 PR 锁定"})
        fu.next(fu.out([fail_act]))
        auto_key = f"confirm:自动:合并进基线:3.1#1:{token}:{pinned_head[:8]}"
        auto_act = fu.action("3.1", "记确认（自动通过）", {"key": f"auto-confirm:{fu.ref}:{auto_key}"})
        self.bad("I2", lambda: fu.next(fu.out([auto_act])))
        fu.confirm("合并进基线", "3.1", by="偏好", head=pinned_head)
        self.bad("I2", lambda: fu.next(fu.out([fu.action("3.1", "合进基线", {"key": f"merge:{fu.ref}:3.1#1"})])))

    def test_rule3e_late_receipt_after_waive_allows_merge_failure_rework_and_blocks_confirm_or_merge(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        token = hashlib.sha256(b"PR 1").hexdigest()[:8]

        def setup_late(unit, waive_mode, *, apply_waive=True, confirm_mode="关"):
            f = self.fixture()
            if unit.startswith("3.修-"):
                f.plan(["4"], confirm={"合并进基线": confirm_mode})
                f.brief("4")
                f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                f.receipt("4", result="有问题", stop=True)
                f.brief(unit, problems=["P1"])
            else:
                f.plan(["3.1", "3.2"], confirm={"合并进基线": confirm_mode})
                f.add("design", "design:v1", design_hash="d1", te_hash="t1", missing=[])
                f.brief(unit)
            f.patrol(unit, 1, "偏离", n=1)
            pat = f.patrol(unit, 1, "偏离", n=2)
            rec_kw = {"fixes": {"P1": "修好"}} if unit.startswith("3.修-") else {}
            f.receipt(unit, 1, late=True, stop=True, delivery_pr={"pr": "PR 1", "head": pinned_head}, **rec_kw)
            self.assertTrue(_Issue(f.ref, f.issue, OWNER).session_for(unit, 1).late_delivery)
            ua = f"{unit}#1"
            f.issue["prs"][ua] = {
                "pr": "PR 1",
                "state": "open",
                "merged": False,
                "head": pinned_head,
                "required_ci": {"unit": "pass"},
            }
            if apply_waive:
                ru = f"裁决:{pat['key']}"
                f.brief(ru)
                if waive_mode == "ruling_waive":
                    f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
                    f.stopped(ru)
                else:
                    f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="超出授权", refs=[f"brief:{ru}#1"])
                    f.stopped(ru)
                    dask = f.add(
                        "ask",
                        f"ask:待您裁决:{ru}#1",
                        ru,
                        1,
                        by="调度",
                        refs=[f"brief:{ru}#1"],
                        topic="待您裁决",
                        options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
                    )
                    f.add("confirm", "confirm:" + dask["key"], ru, 1, refs=[dask["key"]], choice="放行")
            return f, ua

        f_unwaived, ua_unwaived = setup_late("3.1", "ruling_waive", apply_waive=False)
        unwaived_fail_act = f_unwaived.action(
            "3.1",
            "合进基线",
            {"key": f"merge:{f_unwaived.ref}:{ua_unwaived}", "attempt": 1, "then": "记合并失败并安排新一轮交回：本轮没有有效回执，请重新交回"},
        )
        self.bad("I4", lambda: f_unwaived.next(f_unwaived.out([unwaived_fail_act])))
        unwaived_snap = {f_unwaived.ref: {ua_unwaived: dict(f_unwaived.issue["prs"][ua_unwaived])}}
        unwaived_mrec = f_unwaived.add(
            "merge", f"merge:{ua_unwaived}:失败", "3.1", 1, unit="3.1", pr="PR 1", reason="PR 状态被改", refs=[f"brief:{ua_unwaived}"]
        )
        self.bad(
            "I4",
            lambda: check_after_write(
                f_unwaived.data,
                f_unwaived.home,
                OWNER,
                ["loop", "merge", "--action", f"merge:{f_unwaived.ref}:{ua_unwaived}"],
                f_unwaived.directory(role="调度"),
                {"rc": 0, "merged": False, "reason": "PR 状态被改", "written_records": [unwaived_mrec], "pre_prs": unwaived_snap, "post_prs": unwaived_snap},
                "test",
            ),
        )

        for unit, waive_mode in (
            ("3.1", "ruling_waive"),
            ("3.1", "overreach_user_waive"),
            ("3.修-B1", "ruling_waive"),
        ):
            with self.subTest(unit=unit, waive_mode=waive_mode):
                f, ua = setup_late(unit, waive_mode)
                fail_act = f.action(
                    unit,
                    "合进基线",
                    {"key": f"merge:{f.ref}:{ua}", "attempt": 1, "then": "记合并失败并安排新一轮交回：本轮没有有效回执，请重新交回"},
                )
                f.next(f.out([fail_act]))

                real_merge = f.action(unit, "合进基线", {"key": f"merge:{f.ref}:{ua}", "attempt": 1})
                self.bad("I4", lambda: f.next(f.out([real_merge])))

                auto_key = f"confirm:自动:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                auto_act = f.action(unit, "记确认（自动通过）", {"key": f"auto-confirm:{f.ref}:{auto_key}", "attempt": 1})
                self.bad("I4", lambda: f.next(f.out([auto_act])))

                ask_key = f"ask:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                ask_act = f.action(unit, "记待您确认并敲搭档", {"key": f"ask:{f.ref}:{ask_key}", "attempt": 1, "topic": "合并进基线"})
                self.bad("I4", lambda: f.next(f.out([ask_act])))

                pre_open = {f.ref: {ua: dict(f.issue["prs"][ua])}}
                mrec = f.add("merge", f"merge:{ua}:失败", unit, 1, unit=unit, pr="PR 1", reason="PR 状态被改", refs=[f"brief:{ua}"])
                cmd = ["loop", "merge", "--action", f"merge:{f.ref}:{ua}"]
                check_after_write(
                    f.data,
                    f.home,
                    OWNER,
                    cmd,
                    f.directory(role="调度"),
                    {"rc": 0, "merged": False, "reason": "PR 状态被改", "written_records": [mrec], "pre_prs": pre_open, "post_prs": pre_open},
                    "test",
                )

                open_next_extra = {"key": f"open:{f.ref}:{unit}#2", "attempt": 2}
                if unit.startswith("3.修-"):
                    open_next_extra["problems"] = ["P1"]
                f.next(f.out([f.action(unit, extra=open_next_extra)]))

                f_bad, ua_bad = setup_late(unit, waive_mode)
                auto_rec = f_bad.add("confirm", auto_key, unit, 1, by="偏好", decision="同意", pr="PR 1", head=pinned_head)
                self.bad("I4", lambda: f_bad.write(auto_rec, ["loop", "confirm", "--issue", f_bad.ref], f_bad.directory(role="调度")))
                pre_bad = {f_bad.ref: {ua_bad: dict(f_bad.issue["prs"][ua_bad])}}
                mrec_bad = f_bad.add("merge", f"merge:{ua_bad}:失败", unit, 1, unit=unit, pr="PR 1", reason="PR 状态被改", refs=[f"brief:{ua_bad}"])
                f_bad.merged(unit, 1, head=pinned_head)
                f_bad.issue["prs"][ua_bad]["required_ci"] = {"unit": "pass"}
                post_bad = {f_bad.ref: {ua_bad: dict(f_bad.issue["prs"][ua_bad])}}
                for bad_res in (
                    {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head, "pre_prs": pre_bad, "post_prs": post_bad},
                    {"rc": 0, "merged": False, "written_records": [mrec_bad], "pre_prs": pre_bad, "post_prs": post_bad},
                ):
                    self.bad(
                        "I2",
                        lambda br=bad_res: check_after_write(
                            f_bad.data,
                            f_bad.home,
                            OWNER,
                            ["loop", "merge", "--action", f"merge:{f_bad.ref}:{ua_bad}"],
                            f_bad.directory(role="调度"),
                            br,
                            "test",
                        ),
                    )
                next_stage_act = (
                    f_bad.action("4", extra={"key": f"open:{f_bad.ref}:4#2", "attempt": 2})
                    if unit.startswith("3.修-")
                    else f_bad.action("3.2")
                )
                self.bad("I2", lambda: f_bad.next(f_bad.out([next_stage_act])))

    def test_rule3f_pre_upgrade_merged_without_receipt_is_done_but_new_confirm_or_merge_stays_blocked(self):
        pinned_head = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        token = hashlib.sha256(b"PR 1").hexdigest()[:8]

        for unit, waive_mode, confirm_mode in (
            ("3.1", "ruling_waive", "关"),
            ("3.1", "overreach_user_waive", "开"),
            ("3.修-B1", "ruling_waive", "关"),
        ):
            with self.subTest(unit=unit, waive_mode=waive_mode, confirm_mode=confirm_mode):
                f = self.fixture()
                if unit.startswith("3.修-"):
                    f.plan(["4"], confirm={"合并进基线": confirm_mode})
                    f.brief("4")
                    f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                    f.receipt("4", result="有问题", stop=True)
                    f.brief(unit, problems=["P1"])
                else:
                    f.plan(["3.1", "3.2"], confirm={"合并进基线": confirm_mode})
                    f.brief(unit)
                f.patrol(unit, 1, "偏离", n=1)
                pat = f.patrol(unit, 1, "偏离", n=2)
                f.stopped(unit, 1)
                ru = f"裁决:{pat['key']}"
                f.brief(ru)
                if waive_mode == "ruling_waive":
                    f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", refs=[f"brief:{ru}#1"])
                    f.stopped(ru)
                else:
                    f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="超出授权", refs=[f"brief:{ru}#1"])
                    f.stopped(ru)
                    dask = f.add(
                        "ask",
                        f"ask:待您裁决:{ru}#1",
                        ru,
                        1,
                        by="调度",
                        refs=[f"brief:{ru}#1"],
                        topic="待您裁决",
                        options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"],
                    )
                    f.add("confirm", "confirm:" + dask["key"], ru, 1, refs=[dask["key"]], choice="放行")

                ua = f"{unit}#1"
                f.issue["prs"][ua] = {
                    "pr": "PR 1",
                    "state": "open",
                    "merged": False,
                    "head": pinned_head,
                    "required_ci": {"unit": "pass"},
                }
                if confirm_mode == "关":
                    auto_key = f"confirm:自动:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                    auto_act = f.action(unit, "记确认（自动通过）", {"key": f"auto-confirm:{f.ref}:{auto_key}"})
                    self.bad("I2", lambda: f.next(f.out([auto_act])))
                    f.confirm("合并进基线", unit, by="偏好", head=pinned_head)
                else:
                    ask_key = f"ask:合并进基线:{ua}:{token}:{pinned_head[:8]}"
                    ask_act = f.action(unit, "记待您确认并敲搭档", {"key": f"ask:{f.ref}:{ask_key}", "topic": "合并进基线"})
                    self.bad("I2", lambda: f.next(f.out([ask_act])))
                    f.add("ask", ask_key, unit, 1, topic="合并进基线", pr="PR 1", head=pinned_head)
                    f.add("confirm", "confirm:" + ask_key, unit, 1, by="用户", decision="同意", pr="PR 1", head=pinned_head, refs=[ask_key])

                self.bad("I2", lambda: f.next(f.out([f.action(unit, "合进基线", {"key": f"merge:{f.ref}:{ua}"})])))

                pre_open = {f.ref: {ua: dict(f.issue["prs"][ua])}}
                f.merged(unit, 1, head=pinned_head)
                f.issue["prs"][ua]["required_ci"] = {"unit": "pass"}
                post_merged = {f.ref: {ua: dict(f.issue["prs"][ua])}}
                self.bad(
                    "I2",
                    lambda: check_after_write(
                        f.data,
                        f.home,
                        OWNER,
                        ["loop", "merge", "--action", f"merge:{f.ref}:{ua}"],
                        f.directory(role="调度"),
                        {"rc": 0, "merged": True, "pr": "PR 1", "head": pinned_head, "pre_prs": pre_open, "post_prs": post_merged},
                        "test",
                    ),
                )

                next_act = (
                    f.action("4", extra={"key": f"open:{f.ref}:4#2", "attempt": 2})
                    if unit.startswith("3.修-")
                    else f.action("3.2")
                )
                f.next(f.out([next_act]))

        fm = self.fixture()
        fm.plan(["3.1", "3.2"], confirm={"合并进基线": "关"})
        fm.brief("3.1")
        fm.patrol("3.1", 1, "偏离", n=1)
        pat_m = fm.patrol("3.1", 1, "偏离", n=2)
        fm.stopped("3.1", 1)
        ru_m = f"裁决:{pat_m['key']}"
        fm.brief(ru_m)
        fm.add("ruling", f"ruling:{ru_m}#1", ru_m, 1, outcome="放行", refs=[f"brief:{ru_m}#1"])
        fm.stopped(ru_m)
        fm.merged("3.1", 1, head=pinned_head)
        auto_m_key = f"confirm:自动:合并进基线:3.1#1:{token}:{pinned_head[:8]}"
        auto_m_act = fm.action("3.1", "记确认（自动通过）", {"key": f"auto-confirm:{fm.ref}:{auto_m_key}"})
        self.bad("I2", lambda: fm.next(fm.out([auto_m_act])))
        auto_m_rec = fm.add("confirm", auto_m_key, "3.1", 1, by="偏好", decision="同意", pr="PR 1", head=pinned_head)
        self.bad("I2", lambda: fm.write(auto_m_rec, ["loop", "confirm", "--issue", fm.ref], fm.directory(role="调度")))
        self.bad("I2", lambda: fm.next(fm.out([fm.action("3.2")])))

    def test_rule4_pr_create_allowed_only_for_delivery_and_repair_sessions(self):
        for unit in ("3.1", "3.修-B1"):
            with self.subTest(allowed_unit=unit):
                f = self.fixture()
                f.plan(["3.1"] if unit == "3.1" else ["4"])
                f.brief(unit, problems=["P1"] if unit.startswith("3.修-") else None)
                cwd = f.directory(unit)
                cmd = ["loop", "pr", "create", "--brief", f"{f.ref}:brief:{unit}#1", "--title", "t", "--body-file", "b.md"]
                check_after_write(f.data, f.home, OWNER, cmd, cwd, {"rc": 0, "written_records": []}, "test")
                check_after_write(f.data, f.home, OWNER, cmd, cwd, {"rc": 3, "written_records": []}, "test")

        for role in ("搭档", "调度", "巡检"):
            with self.subTest(forbidden_role=role):
                f = self.fixture()
                f.plan(["3.1"])
                f.brief("3.1")
                cmd = ["loop", "pr", "create", "--brief", f"{f.ref}:brief:3.1#1", "--title", "t", "--body", "b"]
                self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, cmd, f.directory(role=role), {"rc": 0, "written_records": []}, "test"))
                self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, cmd, f.directory(role=role), {"rc": 3, "written_records": []}, "test"))

        for unit in ("1", "2", "3", "4", "5", "6", "跟进", "裁决:receipt:3.1#1"):
            with self.subTest(forbidden_unit=unit):
                f = self.fixture()
                f.plan(["1", "2", "4", "5"])
                f.brief(unit)
                cmd = ["loop", "pr", "create", "--brief", f"{f.ref}:brief:{unit}#1", "--title", "t", "--body", "b"]
                self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, cmd, f.directory(unit), {"rc": 0, "written_records": []}, "test"))

        f = self.fixture()
        f.plan(["3.1", "3.2"])
        f.brief("3.1")
        f.brief("3.2")
        bad_brief_cmd = ["loop", "pr", "create", "--brief", f"{f.ref}:brief:3.2#1", "--title", "t", "--body", "b"]
        self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, bad_brief_cmd, f.directory("3.1"), {"rc": 0, "written_records": []}, "test"))
        other_repo_dir = f.home / "work" / "o+repo-1" / "3.1#1" / "o+other"
        other_repo_dir.mkdir(parents=True, exist_ok=True)
        own_cmd = ["loop", "pr", "create", "--brief", f"{f.ref}:brief:3.1#1", "--title", "t", "--body", "b"]
        self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, own_cmd, other_repo_dir, {"rc": 0, "written_records": []}, "test"))
        bad_subcmd = ["loop", "pr", "close", "--brief", f"{f.ref}:brief:3.1#1"]
        self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, bad_subcmd, f.directory("3.1"), {"rc": 0, "written_records": []}, "test"))
        fake_rec = f.add("receipt", "receipt:3.1#1", "3.1", 1, status="完成", checks=[{"id": "C1", "ok": True}])
        self.bad("I5", lambda: check_after_write(f.data, f.home, OWNER, own_cmd, f.directory("3.1"), {"rc": 0, "written_records": [fake_rec]}, "test"))
        self.bad("I4", lambda: check_after_write(f.data, f.home, OWNER, own_cmd, f.directory("3.1"), {"rc": 0, "written_records": []}, "test"))


class HostVerifiedFreshLineageContract(unittest.TestCase):
    def fixture(self):
        return Fixture(self)

    def bad(self, code, func):
        with self.assertRaises(CheckerViolation) as caught:
            func()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def _set_brief_branch(self, f, brief, branch):
        brief["branch"] = branch
        for comment in reversed(f.issue["comments"]):
            data = json.loads(comment["body"].split("<!-- loop:v1 ", 1)[1].split(" -->", 1)[0])
            if data.get("key") == brief["key"]:
                comment["body"] = "<!-- loop:v1 " + json.dumps(brief, ensure_ascii=False) + " -->"
                return
        raise AssertionError("brief not found")

    def _setup_unit(self, unit):
        f = self.fixture()
        if unit.startswith("3.修-"):
            f.plan(["4"])
            f.brief("4")
            f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修")
            f.receipt("4", result="有问题", stop=True)
            b1 = f.brief(unit, 1, problems=["P1"])
            f.receipt(unit, 1, status="卡住", fixes={"P1": "没修好"})
        else:
            f.plan([unit])
            f.add("design", "design:v1", hash="h", missing=[])
            f.confirm("确认开工", unit)
            b1 = f.brief(unit, 1)
            f.receipt(unit, 1, status="卡住")
        slug = unit.replace("3.修-B", "修B")
        self._set_brief_branch(f, b1, f"loopwork/o+repo-1-{slug}-r1")
        return f, slug

    def test_rule1_stopped_host_verified_schema_and_legacy_compat(self):
        for bad_host in ({}, {"sessions": None}, {"sessions": {}, "host_unavailable": True}, {"sessions": "bad"}):
            with self.subTest(untrusted_host=bad_host):
                f = self.fixture()
                f.plan(["1"])
                f.brief("1")
                f.receipt("1")
                f.data.pop("sessions", None)
                f.data.pop("host_unavailable", None)
                f.data.update(bad_host)
                rec = f.stopped("1", host_verified=False)
                f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:1#1"], f.directory(role="调度"))
                state = _Issue(f.ref, f.issue, OWNER)
                self.assertEqual(state.corrupt, [])
                self.assertIs(state.session_for("1", 1).stop.get("host_verified"), False)

        for trusted_host in ({"sessions": {}}, {"sessions": {f"{REF}:brief:1#1": {"state": "exited"}}}):
            with self.subTest(trusted_host=trusted_host):
                f = self.fixture()
                f.plan(["1"])
                f.brief("1")
                f.receipt("1")
                f.data.update(trusted_host)
                rec = f.stopped("1")
                f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:1#1"], f.directory(role="调度"))
                state = _Issue(f.ref, f.issue, OWNER)
                self.assertEqual(state.corrupt, [])
                self.assertNotIn("host_verified", state.session_for("1", 1).stop)

        for bad_value in (True, "false", None, 0):
            with self.subTest(bad_value=bad_value):
                f = self.fixture()
                f.plan(["1"])
                f.brief("1")
                rec = f.stopped("1", host_verified=bad_value)
                self.bad("I5", lambda: f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:1#1"], f.directory(role="调度")))
                state = _Issue(f.ref, f.issue, OWNER)
                self.assertTrue(state.corrupt)

    def test_rule2_unverified_stop_forces_fresh_branch_and_pr_for_delivery_and_repair(self):
        for unit in ("3.1", "3.修-B1"):
            with self.subTest(unit=unit):
                f, slug = self._setup_unit(unit)
                f.stopped(unit, 1, host_verified=False)
                r1 = f"loopwork/o+repo-1-{slug}-r1"
                r2 = f"loopwork/o+repo-1-{slug}-r2"
                extra = {"key": f"open:{f.ref}:{unit}#2", "attempt": 2, "branch": r1}
                if unit.startswith("3.修-"):
                    extra["problems"] = ["P1"]

                self.bad("I5", lambda: f.next(f.out([f.action(unit, extra=dict(extra))])))
                f.next(f.out([f.action(unit, extra=dict(extra, branch=r2))]))

                f.issue["prs"][f"{unit}#1"] = {
                    "pr": "o/repo#11", "repo": "o/repo", "state": "open", "merged": False,
                    "head": "1" * 40, "base_branch": "loop/o+repo-1-main",
                }
                pre_prs = {f.ref: {f"{unit}#1": dict(f.issue["prs"][f"{unit}#1"])}}
                cmd = ["loop", "brief", "--action", f"open:{f.ref}:{unit}#2"]
                scheduler = f.directory(role="调度")

                b2 = f.brief(unit, 2, problems=["P1"] if unit.startswith("3.修-") else None)
                self._set_brief_branch(f, b2, r1)
                self.bad("I5", lambda: f.write(b2, cmd, scheduler))

                self._set_brief_branch(f, b2, r2)
                for reused_pr in ("o/repo#11", "11"):
                    f.issue["prs"][f"{unit}#2"] = {"pr": reused_pr, "repo": "o/repo", "state": "open", "head": "1" * 40}
                    self.bad("I5", lambda: f.write(b2, cmd, scheduler))

                f.issue["prs"][f"{unit}#1"]["state"] = "closed"
                f.issue["prs"][f"{unit}#2"] = {"pr": "o/repo#11", "repo": "o/repo", "state": "open", "head": "1" * 40}
                self.bad("I5", lambda: f.write(b2, cmd, scheduler))
                f.issue["prs"][f"{unit}#1"]["state"] = "open"
                f.issue["prs"].pop(f"{unit}#2", None)

                post_open = {f.ref: {f"{unit}#1": dict(f.issue["prs"][f"{unit}#1"])}}
                self.bad("I5", lambda: f.write(b2, cmd, scheduler, {"pre_prs": pre_prs, "post_prs": post_open}))

                post_closed = {f.ref: {f"{unit}#1": dict(f.issue["prs"][f"{unit}#1"], state="closed")}}
                f.write(b2, cmd, scheduler, {"pre_prs": pre_prs, "post_prs": post_closed})

                f.issue["prs"][f"{unit}#2"] = {"pr": "o/repo#12", "repo": "o/repo", "state": "open", "head": "2" * 40}
                f.write(b2, cmd, scheduler, {"pre_prs": pre_prs, "post_prs": post_closed})

                f.receipt(unit, 2, status="卡住", **({"fixes": {"P1": "没修好"}} if unit.startswith("3.修-") else {}))
                f.stopped(unit, 2)
                b3 = f.brief(unit, 3, problems=["P1"] if unit.startswith("3.修-") else None)
                self._set_brief_branch(f, b3, r2)
                f.issue["prs"][f"{unit}#2"] = {"pr": "o/repo#12", "repo": "o/repo", "state": "closed", "head": "2" * 40}
                f.issue["prs"][f"{unit}#3"] = {"pr": "o/repo#11", "repo": "o/repo", "state": "open", "head": "1" * 40}
                self.bad("I5", lambda: f.write(b3, ["loop", "brief", "--action", f"open:{f.ref}:{unit}#3"], scheduler))

    def test_rule3_verified_stop_reuses_and_multi_cause_increments_once(self):
        for unit in ("3.1", "3.修-B1"):
            with self.subTest(verified_reuse=unit):
                f, slug = self._setup_unit(unit)
                f.stopped(unit, 1)
                r1 = f"loopwork/o+repo-1-{slug}-r1"
                r2 = f"loopwork/o+repo-1-{slug}-r2"
                extra = {"key": f"open:{f.ref}:{unit}#2", "attempt": 2, "branch": r2}
                if unit.startswith("3.修-"):
                    extra["problems"] = ["P1"]

                self.bad("I5", lambda: f.next(f.out([f.action(unit, extra=dict(extra))])))
                f.next(f.out([f.action(unit, extra=dict(extra, branch=r1))]))

                f.issue["prs"][f"{unit}#1"] = {"pr": "PR 1", "head": "sha1", "state": "open"}
                b2 = f.brief(unit, 2, problems=["P1"] if unit.startswith("3.修-") else None)
                self._set_brief_branch(f, b2, r1)
                cmd = ["loop", "brief", "--action", f"open:{f.ref}:{unit}#2"]
                self.bad("I5", lambda: f.write(b2, cmd, f.directory(role="调度")))
                f.issue["prs"][f"{unit}#2"] = {"pr": "PR 1", "head": "sha1", "state": "open"}
                f.write(b2, cmd, f.directory(role="调度"))

        for combo in ("redo+unverified", "unverified+redo", "unverified+reset", "redo+unverified+reset"):
            with self.subTest(combo=combo):
                f, slug = self._setup_unit("3.1")
                if combo.startswith("redo+"):
                    f.plan(["3.1"], 2, redo=["3.1"])
                    f.confirm("确认开工", "3.1", 2)
                f.stopped("3.1", 1, host_verified=False)
                if combo == "unverified+redo":
                    f.plan(["3.1"], 2, redo=["3.1"])
                    f.confirm("确认开工", "3.1", 2)
                if "reset" in combo:
                    f.add("confirm", "confirm:reset:3.1#1", "3.1", 1, decision="拒绝", reset=True)
                r1 = f"loopwork/o+repo-1-{slug}-r1"
                r2 = f"loopwork/o+repo-1-{slug}-r2"
                r3 = f"loopwork/o+repo-1-{slug}-r3"
                base_act = {"key": f"open:{f.ref}:3.1#2", "attempt": 2}
                self.bad("I5", lambda: f.next(f.out([f.action("3.1", extra=dict(base_act, branch=r1))])))
                self.bad("I5", lambda: f.next(f.out([f.action("3.1", extra=dict(base_act, branch=r3))])))
                f.next(f.out([f.action("3.1", extra=dict(base_act, branch=r2))]))
                b2 = f.brief("3.1", 2)
                cmd = ["loop", "brief", "--action", f"open:{f.ref}:3.1#2"]
                self._set_brief_branch(f, b2, r3)
                self.bad("I5", lambda: f.write(b2, cmd, f.directory(role="调度")))
                self._set_brief_branch(f, b2, r2)
                f.write(b2, cmd, f.directory(role="调度"))

        f, slug = self._setup_unit("3.1")
        f.stopped("3.1", 1, host_verified=False)
        b2 = f.brief("3.1", 2)
        self._set_brief_branch(f, b2, f"loopwork/o+repo-1-{slug}-r2")
        f.issue["prs"]["3.1#2"] = {"pr": "PR 2", "head": "sha2", "state": "open"}
        f.receipt("3.1", 2, status="卡住", stop=True)
        act3 = {"key": f"open:{f.ref}:3.1#3", "attempt": 3}
        self.bad("I5", lambda: f.next(f.out([f.action("3.1", extra=dict(act3, branch=f"loopwork/o+repo-1-{slug}-r3"))])))
        f.next(f.out([f.action("3.1", extra=dict(act3, branch=f"loopwork/o+repo-1-{slug}-r2"))]))
        b3 = f.brief("3.1", 3)
        self._set_brief_branch(f, b3, f"loopwork/o+repo-1-{slug}-r2")
        cmd3 = ["loop", "brief", "--action", f"open:{f.ref}:3.1#3"]
        self.bad("I5", lambda: f.write(b3, cmd3, f.directory(role="调度")))
        f.issue["prs"]["3.1#3"] = {"pr": "PR 2", "head": "sha2", "state": "open"}
        f.write(b3, cmd3, f.directory(role="调度"))
        f.receipt("3.1", 3, status="卡住")
        f.stopped("3.1", 3, host_verified=False)
        act4 = {"key": f"open:{f.ref}:3.1#4", "attempt": 4}
        self.bad("I5", lambda: f.next(f.out([f.action("3.1", extra=dict(act4, branch=f"loopwork/o+repo-1-{slug}-r2"))])))
        f.next(f.out([f.action("3.1", extra=dict(act4, branch=f"loopwork/o+repo-1-{slug}-r3"))]))

    def test_rule4_stopped_host_verified_must_match_host_snapshot_trust(self):
        for bad_host in ({}, {"sessions": None}, {"sessions": {}, "host_unavailable": True}, {"sessions": "bad"}):
            with self.subTest(untrusted_missing_flag=bad_host):
                f = self.fixture()
                f.plan(["3.1"])
                f.brief("3.1")
                f.receipt("3.1")
                f.data.pop("sessions", None)
                f.data.pop("host_unavailable", None)
                f.data.update(bad_host)
                rec = f.stopped("3.1")
                self.bad("I4", lambda: f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:3.1#1"], f.directory(role="调度")))

        for trusted_host in ({"sessions": {}}, {"sessions": {f"{REF}:brief:3.1#1": {"state": "exited"}}}):
            with self.subTest(trusted_false_flag=trusted_host):
                f = self.fixture()
                f.plan(["3.1"])
                f.brief("3.1")
                f.receipt("3.1")
                f.data.update(trusted_host)
                rec = f.stopped("3.1", host_verified=False)
                self.bad("I4", lambda: f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:3.1#1"], f.directory(role="调度")))

        f = self.fixture()
        f.plan(["3.1"])
        f.brief("3.1")
        f.host("3.1", state="running")
        rec = f.stopped("3.1", host_verified=False)
        self.bad("I4", lambda: f.write(rec, ["loop", "stop", "--action", f"stop:{f.ref}:3.1#1"], f.directory(role="调度")))


class Issue125ConfirmNullContract(unittest.TestCase):
    def test_default_merge_into_baseline_approval(self):
        f = Fixture(self)
        f.add("plan", "plan:v1", stages=[{"id": "3.1"}, {"id": "3.2"}], confirm=None)
        f.brief("3.1")
        f.receipt("3.1", stop=True)
        rec = f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.write(rec, ["loop", "record", "confirm", "--issue", f.ref], f.directory(role="调度"))
        f.merged("3.1")
        f.next(f.out([f.action("3.2")]))

    def test_default_user_approvals(self):
        for unit, node, following in (("1", "承接", "2"), ("2", "需求设计", "4")):
            for by in ("用户", "模拟用户"):
                with self.subTest(node=node, by=by):
                    f = Fixture(self)
                    f.add("plan", "plan:v1", stages=[{"id": unit}, {"id": following}], confirm=None)
                    f.brief(unit)
                    f.receipt(unit, stop=True)
                    rec = f.confirm(node, unit, by=by)
                    f.write(rec, ["loop", "record", "confirm", "--issue", f.ref])
                    if unit == "2":
                        f.confirm("测试期望", unit, by=by)
                    f.next(f.out([f.action(following)]))

    def test_user_approval_nodes_reject_preference(self):
        for unit, node in (("1", "承接"), ("2", "需求设计"), ("5", "合并主分支")):
            with self.subTest(node=node):
                f = Fixture(self)
                f.add("plan", "plan:v1", stages=[{"id": unit}], confirm=None)
                f.brief(unit)
                f.receipt(unit, stop=True)
                rec = f.confirm(node, unit, by="偏好")
                with self.assertRaisesRegex(CheckerViolation, rf"I5.*{node}"):
                    f.write(rec, ["loop", "record", "confirm", "--issue", f.ref], f.directory(role="调度"))


class V4CheckerContract(unittest.TestCase):
    def fixture(self, unit=None, **brief_fields):
        f = Fixture(self)
        if unit:
            role = {"跟进": "跟进", "6": "复盘", "裁决:1#1": "裁决", "3.修-B1": "修复"}.get(unit, "阶段")
            f.add("brief", f"brief:{unit}#1", unit, 1, session=role, done_when=["one"],
                  **brief_fields)
        return f

    def claim(self, f, unit="3.1", seq=1, **fields):
        brief = f"brief:{unit}#1"
        role = {"跟进": "跟进", "6": "复盘", "裁决:1#1": "裁决", "3.修-B1": "修复"}.get(unit, "阶段")
        fields = {"brief": brief, "mode": "worktree", "repo": f.repo, "seq": seq, **fields}
        key = fields.pop("key", f"claim:{unit}#1:{seq}")
        refs = fields.pop("refs", [brief])
        return f.add("claim", key, fields.pop("stage", unit), fields.pop("attempt", 1),
                     by=fields.pop("by", role), refs=refs, **fields)

    def write(self, f, args, *, cwd=None, rec=None, **overrides):
        result = {"rc": 0, "written_records": []}
        if rec is not None:
            result["written_records"].append({"issue": f.ref, "comment_id": f.i, "record": rec})
        config = overrides.pop("config", None)
        entries = overrides.pop("write_log_entries", None)
        result.update(overrides)
        check_after_write(f.data, f.home, OWNER, ["loop", *args], f.home if cwd is None else cwd,
                          result, "test", config=config, write_log_entries=entries)

    def new_claim(self, f, rec, *, unit="3.1", join=None, **overrides):
        args = ["claim", "--brief", f"{f.ref}:brief:{unit}#1"]
        if join is not None:
            args += ["--join", join]
        self.write(f, args, rec=rec, **overrides)

    def unit_write(self, f, command, key=None, *, unit="3.1", **overrides):
        args = list(command)
        if command[0] in {"record", "follow"}:
            args += ["--issue", f.ref]
        else:
            args += ["--brief", f"{f.ref}:brief:{unit}#1"]
        if key is not None:
            args += ["--claim", key]
        self.write(f, args, **overrides)

    def void_claim(self, f, rec):
        f.add("void", f"void:{rec['key']}", comment=f.i)

    def snapshot(self, rec, *, indexed=True, marked=True):
        return {"claim_id": rec["key"], "indexed": indexed, "marked": marked}

    def test_claim_fields_and_brief_binding(self):
        bad_fields = (
            {"gen": None}, {"v": True}, {"stage": "2"}, {"attempt": True}, {"attempt": 0},
            {"seq": True}, {"seq": "1"}, {"seq": 0}, {"key": "claim:3.1#1:2"},
            {"by": "修复"}, {"brief": "other/repo#1:brief:3.1#1"}, {"refs": []},
            {"mode": "light"}, {"mode": []}, {"repo": " "}, {"repo": "other/repo"},
            {"parent_claim": ""}, {"parent_claim": []},
        )
        for fields in bad_fields:
            with self.subTest(fields=fields):
                f = self.fixture("3.1")
                rec = self.claim(f, **({"key": "claim:3.1#1:1", **fields} if "seq" in fields else fields))
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.new_claim(f, rec)
        f = self.fixture()
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, self.claim(f))
        f = self.fixture("3.修-B1")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, self.claim(f, unit="3.修-B1", mode="light"), unit="3.修-B1")

    def test_claim_requires_platform_and_matching_log_then_index_and_marker(self):
        f = self.fixture("3.1")
        rec = self.claim(f, brief=f"{f.ref}:brief:3.1#1", refs=[f"{f.ref}:brief:3.1#1"])
        good = self.snapshot(rec)
        self.new_claim(f, rec, claim_after=good)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["claim", "--brief", f"{f.ref}:brief:3.1#1"])
        for snapshot in ({"claim_id": rec["key"], "indexed": True},
                         {**good, "indexed": False}, {**good, "claim_id": "claim:3.1#1:99"}):
            with self.subTest(snapshot=snapshot), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.new_claim(f, rec, claim_after=snapshot)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, rec, write_log_entries=checker._write_log_entries(f.home)[:-1])
        last = f.issue["comments"][-1]
        f.issue["comments"][-1] = dict(last, author="someone else")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, rec)

    def test_only_latest_root_can_create_pr_or_deliver(self):
        for command in (("pr", "create"), ("receipt",)):
            with self.subTest(command=command):
                f = self.fixture("3.1")
                old = self.claim(f)
                new = self.claim(f, seq=2)
                with self.assertRaisesRegex(CheckerViolation, "I5.*认领"):
                    self.unit_write(f, command, old["key"])
                with self.assertRaisesRegex(CheckerViolation, "I5.*认领"):
                    self.unit_write(f, command, cwd=f.directory("3.1"))
                if command[0] == "receipt":
                    f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0, **{"pass": True})
                self.unit_write(f, command, new["key"], rec=f.receipt("3.1") if command[0] == "receipt" else None)

    def test_latest_root_void_never_revives_old_root_or_children(self):
        f = self.fixture("3.1", repos=["o/secondary"])
        old = self.claim(f)
        newest = self.claim(f, seq=2)
        self.void_claim(f, newest)
        for rec in (old, newest):
            with self.subTest(key=rec["key"]), self.assertRaisesRegex(CheckerViolation, "I5.*认领"):
                self.unit_write(f, ("receipt",), rec["key"])
        child = self.claim(f, seq=3, parent_claim=newest["key"], repo="o/secondary")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, child, join=newest["key"])

    def test_claim_watermark_includes_voided_platform_comments(self):
        for seq in (3, 4, 5):
            with self.subTest(seq=seq):
                f = self.fixture("3.1")
                previous = self.claim(f, seq=4)
                self.void_claim(f, previous)
                rec = self.claim(f, seq=seq)
                if seq < 5:
                    with self.assertRaisesRegex(CheckerViolation, "I5"):
                        self.new_claim(f, rec)
                else:
                    self.new_claim(f, rec)

    def test_claim_watermark_includes_log_only_keys(self):
        f = self.fixture("3.1")
        rec = self.claim(f, seq=3)
        entries = checker._write_log_entries(f.home)
        stale = {"issue": f.ref, "key": f"{f.ref}:claim:3.1#1:9", "kind": "claim", "comment_id": 99}
        with self.assertRaisesRegex(CheckerViolation, "I5.*高水位"):
            self.new_claim(f, rec, write_log_entries=[stale, *entries])
        for other in ({"issue": "another/repo#1", "key": "claim:3.1#1:9"},
                      {"issue": f.ref, "key": "claim:3.1#2:9"}):
            self.new_claim(f, rec, write_log_entries=[{**stale, **other}, *entries])

    def test_light_claim_needs_index_and_does_not_mark_main_checkout(self):
        f = self.fixture("跟进", workdir=None)
        rec = self.claim(f, unit="跟进", mode="light")
        ctx = {"kind": "registered_main_checkout", "repo": f.repo}
        self.new_claim(f, rec, unit="跟进", pre_context=ctx, claim_after=self.snapshot(rec, marked=False))
        with self.assertRaisesRegex(CheckerViolation, "I5.*标记"):
            self.new_claim(f, rec, unit="跟进", pre_context=ctx, claim_after=self.snapshot(rec))
        f.next(f.out(waiting=[f.wait("brief:跟进#1", on="会话", unit="跟进")]))
        self.unit_write(f, ("follow", "send"), rec["key"], unit="跟进")
        update = f.add("follow", "follow:summary", "跟进", 1, by="跟进", action="摘要")
        self.unit_write(f, ("record", "follow"), rec["key"], unit="跟进", rec=update)

    def test_delivery_root_uses_target_repo_and_rejects_main_checkout(self):
        f = self.fixture()
        f.add("plan", "plan:v1", stages=[{"id": "3.1", "repo": "o/secondary"}])
        f.add("brief", "brief:3.1#1", "3.1", 1, session="阶段")
        rec = self.claim(f, repo="o/secondary")
        self.new_claim(f, rec)
        with self.assertRaisesRegex(CheckerViolation, "I5.*主检出"):
            self.new_claim(f, rec, pre_context={"kind": "registered_main_checkout"})
        with self.assertRaisesRegex(CheckerViolation, "I5.*allow-main-checkout"):
            self.write(f, ["claim", "--brief", f"{f.ref}:brief:3.1#1", "--allow-main-checkout"], rec=rec)
        with self.assertRaisesRegex(CheckerViolation, "I5.*仓库"):
            self.unit_write(f, ("pr", "create", "--repo", f.repo), rec["key"])
        self.unit_write(f, ("pr", "create", "--repo", "o/secondary"), rec["key"])

    def test_resume_requires_existing_logged_claim_and_cannot_repair_log(self):
        f = self.fixture("3.1")
        rec = self.claim(f)
        args = ["claim", "--resume-claim", f"{f.ref}:{rec['key']}"]
        entries = checker._write_log_entries(f.home)
        self.write(f, args, claim_before=self.snapshot(rec, marked=False), claim_after=self.snapshot(rec))
        for overrides in (
            {"write_log_entries": entries[:-1]},
            {"write_log_entries": entries[:-1] + [dict(entries[-1], digest="wrong")]},
            {"log_delta": [entries[-1]]},
            {"pre_comments": {}, "post_comments": {f.ref: {1: "changed"}}},
            {"claim_after": self.snapshot(rec, marked=False)},
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, **overrides)
        self.claim(f, seq=2)
        with self.assertRaisesRegex(CheckerViolation, "I5.*认领"):
            self.write(f, args)

    def test_claim_and_all_unit_writes_after_stopped(self):
        for unit, command in (("3.1", ("receipt",)), ("3.1", ("pr", "create")),
                              ("裁决:1#1", ("ruling",)), ("跟进", ("record", "follow")),
                              ("跟进", ("follow", "send"))):
            with self.subTest(command=command):
                f = self.fixture(unit)
                rec = self.claim(f, unit=unit)
                f.stopped(unit)
                with self.assertRaisesRegex(CheckerViolation, "I4.*stopped"):
                    self.unit_write(f, command, rec["key"], unit=unit)
                with self.assertRaisesRegex(CheckerViolation, "I4.*stopped"):
                    self.unit_write(f, command, unit=unit, cwd=f.directory(unit))
                with self.assertRaisesRegex(CheckerViolation, "I4.*stopped"):
                    self.write(f, ["claim", "--resume-claim", f"{f.ref}:{rec['key']}"])
                late = self.claim(f, unit=unit, seq=2)
                with self.assertRaisesRegex(CheckerViolation, "I4.*stopped"):
                    self.new_claim(f, late, unit=unit)

    def test_delivered_brief_cannot_claim_or_resume(self):
        f = self.fixture("3.1")
        old = self.claim(f)
        f.receipt("3.1")
        rec = self.claim(f, seq=2)
        with self.assertRaisesRegex(CheckerViolation, "I5.*交回"):
            self.new_claim(f, rec)
        with self.assertRaisesRegex(CheckerViolation, "I5.*交回"):
            self.write(f, ["claim", "--resume-claim", f"{f.ref}:{old['key']}"])

    def test_join_must_point_to_live_root_and_never_grants_pr(self):
        f = self.fixture("3.1", repos=["o/secondary", "o/third"])
        root = self.claim(f)
        child = self.claim(f, seq=2, parent_claim=f"{f.ref}:{root['key']}", repo="o/secondary")
        self.new_claim(f, child, join=root["key"])
        for parent, repo in ((child, "o/third"), (root, f.repo), (root, "outside/repo")):
            with self.subTest(parent=parent["key"], repo=repo):
                rec = self.claim(f, seq=3, parent_claim=parent["key"], repo=repo)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.new_claim(f, rec, join=parent["key"])
                f.remove_last_logged_record()
        with self.assertRaisesRegex(CheckerViolation, "I5.*根认领"):
            self.unit_write(f, ("pr", "create"), child["key"])
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.unit_write(f, ("receipt",), child["key"], pre_context={"repo": f.repo})
        f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0, **{"pass": True})
        self.unit_write(f, ("receipt",), child["key"], rec=f.receipt("3.1"))

    def test_claim_context_cannot_override_marker_or_own_another_brief(self):
        f = self.fixture("3.1")
        old = self.claim(f)
        new = self.claim(f, seq=2)
        ctx = {"kind": "claimed_worktree", "claim_id": old["key"], "repo": f.repo, "issue_ref": f.ref}
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.unit_write(f, ("pr", "create"), new["key"], pre_context=ctx)
        live_ctx = dict(ctx, claim_id=new["key"])
        self.unit_write(f, ("pr", "create"), pre_context=live_ctx)
        f.add("brief", "brief:3.2#1", "3.2", 1, session="阶段")
        other = self.claim(f, unit="3.2")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, other, unit="3.2", pre_context=live_ctx)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.new_claim(f, other, unit="3.2", cwd=f.directory(role="搭档"))

    def test_release_blocks_live_worktree_and_preserves_independent_log(self):
        f = self.fixture("3.1")
        rec = self.claim(f)
        ctx = {"kind": "claimed_worktree", "claim_id": rec["key"], "issue_ref": f.ref, "repo": f.repo}
        args = ["claim", "--release"]
        with self.assertRaisesRegex(CheckerViolation, "I5.*释放"):
            self.write(f, args, pre_context=ctx)
        f.stopped("3.1")
        self.write(f, args, pre_context=ctx, claim_after=self.snapshot(rec, marked=False))
        self.write(f, [*args, "--brief", f"{f.ref}:brief:3.1#1"], cwd=f.directory(role="搭档"))
        for overrides in ({"log_delta": [{"kind": "claim"}]}, {"git_changed": True},
                          {"claim_after": self.snapshot(rec)}, {"claim_after": self.snapshot(rec, indexed=False, marked=False)}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, pre_context=ctx, **overrides)

    def test_management_commands_fail_from_worktrees_including_broken_marker(self):
        f = self.fixture()
        commands = (["new"], ["brief"], ["stop"], ["merge"], ["close"], ["void"],
                    ["patrol"], ["record", "confirm"], ["retro", "apply"], ["retro", "redact", "--out", "/tmp/report"], ["init"],
                    ["sync", "--adopt-log", "--issue", f.ref])
        for kind in ("claimed_worktree", "unclaimed_linked_worktree"):
            for command in commands:
                with self.subTest(kind=kind, command=command), self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.write(f, command, cwd=f.directory(role="搭档"), pre_context={"kind": kind})
        outer = f.home / "outer"
        inner = outer / "submodule"
        gitdir = f.home / "gitdir"
        subgit = f.home / "subgit"
        for directory in (inner, gitdir, subgit):
            directory.mkdir(parents=True)
        (outer / ".git").write_text("gitdir: ../gitdir", encoding="utf-8")
        (inner / ".git").write_text("gitdir: ../../subgit", encoding="utf-8")
        (gitdir / "commondir").write_text("..", encoding="utf-8")
        with self.assertRaisesRegex(CheckerViolation, "I5.*worktree"):
            self.write(f, ["new"], cwd=inner)
        (gitdir / "xxn-loop.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(CheckerViolation, "I5.*worktree"):
            self.write(f, ["new"], cwd=inner)

    def test_interrupted_claim_checks_written_effects_without_requiring_complete_index(self):
        for rc in (3, 4):
            with self.subTest(rc=rc):
                f = self.fixture("3.1")
                entries = checker._write_log_entries(f.home)
                rec = self.claim(f)
                before = self.snapshot(rec, indexed=False, marked=False)
                self.new_claim(f, rec, rc=rc, claim_before=before, claim_after=before, write_log_entries=entries)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.new_claim(f, rec, rc=rc, claim_before=before, claim_after=self.snapshot(rec),
                                   write_log_entries=entries)
                f.remove_last_logged_record()
                invalid = self.claim(f, gen=1)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.new_claim(f, invalid, rc=rc)

    def test_claim_cannot_rewrite_or_add_other_platform_comments(self):
        f = self.fixture("3.1")
        before = {f.ref: {c["id"]: c["body"] for c in f.issue["comments"]}}
        rec = self.claim(f)
        after = {f.ref: {c["id"]: c["body"] for c in f.issue["comments"]}}
        self.new_claim(f, rec, pre_comments=before, post_comments=after)
        wrong = {**after, "other/repo#2": {4: "other comment"}}
        with self.assertRaisesRegex(CheckerViolation, "I5.*平台评论"):
            self.new_claim(f, rec, rc=4, pre_comments=before, post_comments=wrong)
        with self.assertRaisesRegex(CheckerViolation, "I5.*平台评论"):
            self.write(f, ["claim", "--brief", f"{f.ref}:brief:3.1#1"], rc=4,
                       pre_comments=before, post_comments=wrong)

    def test_adopt_claim_checks_digest_and_claim_metadata(self):
        f = self.fixture("3.1")
        self.claim(f)
        entries = checker._write_log_entries(f.home)
        entries[-1] = dict(entries[-1], brief_key=f"{f.ref}:brief:3.1#1")
        args = ["sync", "--adopt-log", "--issue", f.ref]
        cwd = f.directory(role="搭档")
        self.write(f, args, cwd=cwd, log_delta=entries, write_log_entries=entries)
        for change in ({"digest": "wrong"}, {"brief_key": "brief:3.2#1"}, {"kind": "receipt"}):
            with self.subTest(change=change), self.assertRaisesRegex(CheckerViolation, "I5"):
                bad = [*entries[:-1], dict(entries[-1], **change)]
                self.write(f, args, cwd=cwd, log_delta=bad, write_log_entries=bad)

    def test_no_workdir_scopes_brief_and_open_action_validation(self):
        for workdir in (None, "relative/path", "absent", "valid"):
            with self.subTest(workdir=workdir):
                f = self.fixture()
                value = str(f.directory("1")) if workdir == "valid" else workdir
                fields = {} if value == "absent" else {"workdir": value}
                out = f.out([f.action("1", extra=fields)])
                if value == "relative/path":
                    with self.assertRaisesRegex(CheckerViolation, "I5.*workdir"):
                        f.next(out)
                else:
                    f.next(out)
                rec = f.add("brief", "brief:1#1", "1", 1, session="阶段", **fields)
                out = f.out(waiting=[f.wait("brief:1#1", on="会话")])
                kwargs = {"cwd": f.directory(role="调度"), "rec": rec}
                args = ["brief", "--action", f"open:{f.ref}:1#1"]
                if value == "relative/path":
                    with self.assertRaisesRegex(CheckerViolation, "I5.*workdir"):
                        f.next(out)
                    with self.assertRaisesRegex(CheckerViolation, "I5.*workdir"):
                        self.write(f, args, **kwargs)
                else:
                    f.next(out)
                    self.write(f, args, **kwargs)

    def test_follow_send_accepts_missing_or_null_workdir_and_rejects_invalid_path(self):
        for value in (None, "absent", "relative/path"):
            with self.subTest(workdir=value):
                fields = {} if value == "absent" else {"workdir": value}
                f = self.fixture("跟进", **fields)
                cwd = f.directory("跟进")
                if value == "relative/path":
                    with self.assertRaisesRegex(CheckerViolation, "I5.*workdir"):
                        self.unit_write(f, ("follow", "send"), unit="跟进", cwd=cwd)
                else:
                    self.unit_write(f, ("follow", "send"), unit="跟进", cwd=cwd)

    def wakeup(self):
        return {
            "scheduler": {"needed": True, "reason": "有待处理需求", "model": None,
                          "title": "调度", "run_dir": "/repo", "first_message": "开始调度"},
            "patrol": {"needed": False, "reason": "", "model": None,
                       "title": None, "run_dir": None, "first_message": None},
        }

    def test_wakeup_exact_fields_roles_and_types_even_on_replay(self):
        f = self.fixture()
        replay = ["record", "run", "--json"]
        self.write(f, replay, cwd=f.directory(role="搭档"),
                   stdout=json.dumps({"status": "已存在", "wakeup": self.wakeup()}))
        for field in self.wakeup()["scheduler"]:
            for kind in ("missing", "bad"):
                with self.subTest(field=field, kind=kind):
                    wakeup = self.wakeup()
                    if kind == "missing":
                        del wakeup["scheduler"][field]
                    else:
                        wakeup["scheduler"][field] = 1
                    with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                        self.write(f, ["help", "--json"], wakeup=wakeup)
        for wakeup in ({}, {"unknown": {}, **self.wakeup()},
                       {**self.wakeup(), "patrol": {**self.wakeup()["patrol"], "extra": None}}):
            with self.subTest(wakeup=wakeup), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                self.write(f, ["help", "--json"], wakeup=wakeup)
        for field in ("reason", "title", "run_dir", "first_message"):
            wakeup = self.wakeup()
            wakeup["scheduler"][field] = " "
            with self.subTest(field=field), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                self.write(f, ["help", "--json"], wakeup=wakeup)
        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
            self.write(f, replay, cwd=f.directory(role="搭档"), stdout='{"status":"已存在"}')

    def test_wakeup_models_match_configuration_with_no_stage_fallback(self):
        f = self.fixture()
        for role in ("scheduler", "patrol"):
            self.write(f, ["help", "--json"], wakeup=self.wakeup(),
                       config={"models": {"stage": "stage-model", role: ""}})
            for model in ("stage-model", f"default-{role}-model", " "):
                wakeup = self.wakeup()
                wakeup[role]["model"] = model
                with self.subTest(role=role, model=model), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                    self.write(f, ["help", "--json"], wakeup=wakeup,
                               config={"models": {"stage": "stage-model"}})
            wakeup = self.wakeup()
            wakeup[role]["model"] = "chosen-model"
            self.write(f, ["help", "--json"], result={"wakeup": wakeup},
                       config={"models": {role: "chosen-model"}})
            with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                self.write(f, ["help", "--json"], wakeup=wakeup,
                           config={"models": {role: "other-model"}})
            wakeup[role]["model"] = f"default-{role}-model"
            with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                self.write(f, ["help", "--json"], wakeup=wakeup)

    def test_wakeup_audits_partner_json_commands_and_keeps_next_and_patrol_shape(self):
        f = self.fixture()
        partner = f.directory(role="搭档")
        for args in (["new"], ["design"], ["reask"], ["ask-downgrade"], ["record", "run", "--json"],
                     ["void"], ["close"], ["sync", "--adopt-log", "--issue", f.ref], ["help", "--json"]):
            with self.subTest(args=args), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                self.write(f, args, cwd=partner, stdout="{}")
        f.next(f.out([f.action("1")]))
        self.write(f, ["patrol"], cwd=f.directory(role="巡检"), stdout="{}")
        self.write(f, ["next"], stdout="{}")
        self.write(f, ["record", "run"], cwd=partner, stdout="run\tOK")


class Phase1MainlineContract(unittest.TestCase):
    HEAD = "1" * 40
    LANDED = "2" * 40
    STAGE = "3" * 40
    ANCHOR = "4" * 40
    MERGED_AT = "2026-12-05T11:00:00Z"

    def fixture(self, *, stage5=False, secondary=None):
        f = Fixture(self)
        stages = [{"id": "3.1", "repo": f.repo}]
        if secondary is not None:
            stages.append({"id": "3.2", "repo": secondary})
        if stage5:
            stages.append({"id": "5"})
        f.add("plan", "plan:v1", version=1, mainline_merge=not stage5,
              stages=stages)
        for stage in (stage for stage in stages if stage["id"] != "5"):
            unit = stage["id"]
            f.brief(unit)
            f.receipt(unit, stop=True)
            f.confirm("合并进基线", unit, by="偏好", head="sha1")
            f.merged(unit)
            f.issue["merged_prs"][f"{unit}#1"].update(landed_sha=self.STAGE, merged_at=self.MERGED_AT)
        if stage5:
            f.brief("5")
            f.receipt("5", stop=True)
        return f

    def ask(self, f, *, stage5=False, round=1, answer="同意", delegate=False):
        route = "5#1" if stage5 else "mainline"
        stage, attempt = ("5", 1) if stage5 else ("", 0)
        key = f"ask:合并主分支:{route}:p1:r{round}"
        targets = {f.repo: {"base_branch": "main", "head": self.HEAD}}
        f.add("ask", key, stage, attempt, topic="合并主分支", options=[], targets=targets)
        if answer is not None:
            fields = {"delegate_merge": True, "targets": targets} if delegate else {}
            f.add("confirm", "confirm:" + key, stage, attempt, refs=[f"{f.ref}:{key}"],
                  decision=answer, **fields)
        return key

    def pr(self, f, *, landed=True):
        return {
            "repo": f.repo, "pr": "17", "head": self.HEAD, "head_branch": "loop/o+repo-1-main",
            "base_branch": "main", "same_repo": True, "state": "merged" if landed else "open",
            "merged": landed, "landed_sha": self.LANDED if landed else None, "squash": True,
            "merged_at": self.MERGED_AT if landed else None, "after_comment_id": f.i,
            "covers_baseline": True, "covers_required_commits": True,
            "landed_on_default": landed, "compare_valid": True,
        }

    def evidence(self, f, *, pr=None, direct=None):
        f.issue["mainline_evidence"] = {f.repo: {
            "default_branch": "main", "baseline_branch": "loop/o+repo-1-main",
            "baseline_deleted": False, "baseline_tip": self.HEAD, "anchor_sha": self.ANCHOR,
            "expected_baseline_tip": self.HEAD, "required_stage_commits": [self.STAGE],
            "latest_stage_merged_at": self.MERGED_AT, "baseline_covers_required": True,
            "prs": [] if pr is None else [pr], "direct_ancestry": direct,
        }}
        f.issue["mainline_status"] = {"verified": True}

    def wakeup(self):
        return {
            "scheduler": {"needed": True, "reason": "主干合并完成，需推进收尾", "model": None,
                          "title": "调度", "run_dir": "/repo", "first_message": "开始调度"},
            "patrol": {"needed": True, "reason": "主干合并完成，需执行巡检", "model": None,
                       "title": "巡检", "run_dir": "/repo", "first_message": "开始巡检"},
        }

    def close_action(self, f):
        return f.action("", "记收尾", {"result": "完成", "key": f"close:{f.ref}:完成"})

    def write(self, f, args, *, role="搭档", cwd=None, config=None, strict=False, **result):
        options = {"require_mainline_evidence": True} if strict else {}
        check_after_write(f.data, f.home, OWNER, ["loop", *args],
                          cwd if cwd is not None else f.directory(role=role),
                          {"rc": 0, **result}, "phase1", config=config, **options)

    def test_main_checkout_resolves_command_without_records_on_all_write_exit_codes(self):
        f = Fixture(self)
        root = f.home.parent / "checkout"
        nested = root / "nested"
        (root / ".git").mkdir(parents=True)
        nested.mkdir()
        config = {"_repos_source": "explicit", "repos": [f.repo], "repo_dirs": {f.repo: str(root)}}
        for rc in (0, 3, 4):
            with self.subTest(rc=rc):
                self.write(f, ["stop"], cwd=nested, config=config, rc=rc)
                for args in (["receipt"], ["record", "review"], ["merge", "--mainline", "--action", f"merge:{f.ref}:3.1#1"]):
                    with self.assertRaisesRegex(CheckerViolation, "I5"):
                        self.write(f, args, cwd=nested, config=config, rc=rc)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.write(f, ["stop"], cwd=nested, config={**config, "_repos_source": "inferred"},
                               pre_context={"kind": "registered_main_checkout", "role": "调度"}, rc=rc)
        git_dir = root / ".git" / "worktrees" / "nested"
        git_dir.mkdir(parents=True)
        (git_dir / "commondir").write_text("../..", encoding="utf-8")
        (nested / ".git").write_text(f"gitdir: {git_dir}", encoding="utf-8")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["stop"], cwd=nested, config=config)

    def test_main_checkout_origin_needs_registered_repo_and_ssh_endpoint(self):
        f = Fixture(self)
        root = f.home.parent / "checkout"
        (root / ".git").mkdir(parents=True)
        config = {"_repos_source": "explicit", "repos_config": {
            f.repo: {"host": "forge.example", "ssh_host": "ssh.example", "ssh_port": 2222},
        }}
        git_config = root / ".git" / "config"
        for remote, ok in (("ssh://git@ssh.example:2222/o/repo.git", True),
                           ("https://forge.example:443/o/repo.git", True),
                           ("git@ssh.example:o/repo.git", False),
                           ("https://other.example/o/repo.git", False),
                           ("https://forge.example/o/other.git", False)):
            with self.subTest(remote=remote):
                git_config.write_text(f'[remote "origin"]\n    url = {remote}\n', encoding="utf-8")
                if ok:
                    self.write(f, ["stop"], cwd=root, config=config)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I5"):
                        self.write(f, ["stop"], cwd=root, config=config)

    def test_scheduler_can_release_only_stopped_brief_and_keep_index(self):
        f = self.fixture()
        args = ["claim", "--release", "--brief", f"{f.ref}:brief:3.1#1"]
        before = {"claim_id": "claim:3.1#1:1", "marked": True, "indexed": True}
        after = {**before, "marked": False}
        self.write(f, args, role="调度", claim_before=before, claim_after=after)
        for fields in ({"role": "巡检"}, {"role": "调度", "claim_after": {**after, "indexed": False}}):
            with self.subTest(fields=fields), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, **{"claim_before": before, "claim_after": after, **fields})
        root = f.home.parent / "main"
        (root / ".git").mkdir(parents=True)
        self.write(f, args, cwd=root, claim_before=before, claim_after=after,
                   config={"_repos_source": "explicit", "repos_config": {f.repo: {"local_path": str(root)}}})
        config = {"_repos_source": "explicit", "repo_dirs": {f.repo: str(root)}, "repos": [f.repo]}
        for rc in (0, 3, 4):
            with self.subTest(rc=rc):
                self.write(f, ["claim", "--release", "--claim", f"{f.ref}:{before['claim_id']}"],
                           cwd=root, config=config, rc=rc, claim_before=before, claim_after=after)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, [*args, "--claim", f"{f.ref}:claim:3.2#1:1"],
                       cwd=root, config=config, claim_before=before, claim_after=after)
        f.brief("3.2")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["claim", "--release", "--brief", f"{f.ref}:brief:3.2#1"], role="调度")

    def test_latest_round_wins_on_both_routes_and_all_close_surfaces(self):
        for stage5 in (False, True):
            for answer in (None, "拒绝"):
                with self.subTest(stage5=stage5, answer=answer):
                    f = self.fixture(stage5=stage5)
                    self.ask(f, stage5=stage5)
                    self.ask(f, stage5=stage5, round=2, answer=answer)
                    self.evidence(f, pr=self.pr(f))
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        f.next(f.out([self.close_action(f)]))
                    close = f.add("close", "close:1", result="完成")
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.write(f, ["close", "--issue", f.ref, "--result", "完成"], record=close)
                    f.issue.update(state="closed", labels=["loop", "loop:已结束"])
                    with self.assertRaisesRegex(CheckerViolation, "I[24]"):
                        checker.check_final_state(f.data, f.home, OWNER, f.ref)

    def test_close_requires_landing_before_close_comment_for_both_proof_paths(self):
        for path in ("pr", "direct"):
            with self.subTest(path=path):
                f = self.fixture()
                self.ask(f)
                close = f.add("close", "close:1", result="完成")
                pr = self.pr(f)
                direct = {"baseline_tip": self.HEAD, "on_default": True, "non_empty_vs_anchor": True,
                          "covers_required_commits": True, "compare_valid": True,
                          "observed_after_comment_id": f.i}
                self.evidence(f, pr=pr if path == "pr" else None, direct=direct if path == "direct" else None)
                proof, key = (pr, "after_comment_id") if path == "pr" else (direct, "observed_after_comment_id")
                for bad_id in (f.i, None):
                    proof[key] = bad_id
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.write(f, ["close", "--issue", f.ref, "--result", "完成"], strict=True, record=close)
                proof[key] = f.i - 1
                self.write(f, ["close", "--issue", f.ref, "--result", "完成"], strict=True, record=close)
                f.issue.update(state="closed", labels=["loop", "loop:已结束"])
                checker.check_final_state(f.data, f.home, OWNER, f.ref, require_mainline_evidence=True)

    def test_evidence_is_recomputed_and_deleted_baseline_requires_exact_tip(self):
        f = self.fixture()
        self.ask(f)
        out = f.out([self.close_action(f)])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(out, require_mainline_evidence=True)
        pr = self.pr(f)
        self.evidence(f, pr=pr)
        repo = f.issue["mainline_evidence"][f.repo]
        f.next(out, require_mainline_evidence=True)
        for change in ({"landed_on_default": False}, {"compare_valid": False}, {"same_repo": False},
                       {"covers_required_commits": False}, {"landed_sha": None}):
            with self.subTest(change=change), self.assertRaisesRegex(CheckerViolation, "I2"):
                repo["prs"] = [{**pr, **change}]
                f.next(out)
        repo["prs"] = [pr]
        repo.update(baseline_deleted=True, baseline_tip=None, expected_baseline_tip=self.ANCHOR)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(out)
        repo["expected_baseline_tip"] = self.HEAD
        f.next(out)
        f.issue["mainline_status"]["verified"] = False
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(out)

    def test_missing_secondary_repository_proof_cannot_hide_behind_primary(self):
        secondary = "o/secondary"
        f = self.fixture(secondary=secondary)
        self.ask(f)
        self.evidence(f, pr=self.pr(f))
        out = f.out([self.close_action(f)])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(out)
        f.issue["mainline_evidence"][secondary] = {
            **f.issue["mainline_evidence"][f.repo], "prs": [{**self.pr(f), "repo": secondary}],
        }
        f.next(out)

    def test_mainline_merge_checks_created_pr_and_exact_authorized_execution(self):
        f = self.fixture()
        key = self.ask(f, delegate=True)
        target = self.pr(f, landed=False)
        target["required_ci"] = {"required": "pass"}
        self.evidence(f, pr=target)
        args = ["merge", "--merge-method", "squash", "--mainline", "--issue", f.ref, "--repo", f.repo]
        kwargs = {"pre_prs": {f.ref: {}}, "post_prs": {"__repo_prs__": {f.repo: [target]}}}
        waiting = {"status": "等待CI", "completed_steps": ["create_mainline_pr"], "pr": "17"}
        self.write(f, args, rc=3, result=waiting, **kwargs)
        self.write(f, args, rc=4, result=waiting, **kwargs)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, args, rc=3, result=waiting, **kwargs,
                       config={"repos_config": {f.repo.upper(): {"merge_method": "merge"}}})
        for change in ({"head": self.ANCHOR}, {"base_branch": "other"}, {"same_repo": False}):
            with self.subTest(change=change), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, args, rc=3, result=waiting, pre_prs=kwargs["pre_prs"],
                           post_prs={"__repo_prs__": {f.repo: [{**target, **change}]}})
        merged = {**self.pr(f), "required_ci": target["required_ci"]}
        witness = {"phase": "executed_verified", "repo": f.repo, "pr_id": "17",
                   "expected_head": self.HEAD, "expected_base_branch": "main", "confirm_key": "confirm:" + key,
                   "confirm_cid": f.i, "merge_method": "squash", "landed_sha": self.LANDED,
                   "merged_at": self.MERGED_AT}
        self.evidence(f, pr=merged)
        result = {"merged": True, "pr": "17", "head": self.HEAD, "landed_sha": self.LANDED,
                  "merge_method": "squash", "delegated": True, "wakeup": self.wakeup()}
        self.write(f, args, result=result, mainline_witness_after=witness,
                   pre_prs={"__repo_prs__": {f.repo: [target]}},
                   post_prs={"__repo_prs__": {f.repo: [merged]}})
        for extra in ({"required_ci": {}}, {"required_ci": {"required": "skipped"}},
                      {"head": self.ANCHOR}, {"pr": "18"}):
            with self.subTest(extra=extra), self.assertRaisesRegex(CheckerViolation, "B10|I2"):
                self.write(f, args, result=result, mainline_witness_after=witness,
                           pre_prs={"__repo_prs__": {f.repo: [target]}},
                           post_prs={"__repo_prs__": {f.repo: [{**merged, **extra}]}})

    def test_platform_landing_without_execution_cannot_claim_witness_recovery(self):
        f = self.fixture()
        key = self.ask(f, delegate=True)
        pr = self.pr(f)
        self.evidence(f, pr=pr)
        args = ["merge", "--mainline", "--issue", f.ref, "--repo", f.repo, "--pr", "17"]
        snapshots = {"pre_prs": {"__repo_prs__": {f.repo: [pr]}},
                     "post_prs": {"__repo_prs__": {f.repo: [pr]}}}
        pending = {"phase": "prepared", "repo": f.repo, "pr_id": "17", "expected_head": self.HEAD,
                   "expected_base_branch": "main", "confirm_key": "confirm:" + key,
                   "confirm_cid": f.i, "merge_method": "squash"}
        neutral = {"already_landed": True, "delegated": None, "attribution": "unknown", "pr": "17",
                   "wakeup": self.wakeup()}
        self.write(f, args, result=neutral, mainline_pending_before=pending, **snapshots)
        self.write(f, args, result={**neutral, "attribution": "platform_only"}, **snapshots)
        credential = {**pending, "phase": "executed_verified", "landed_sha": self.LANDED,
                      "merged_at": self.MERGED_AT}
        recovery = {"merged": True, "recovered": True, "delegated": True, "pr": "17", "head": self.HEAD,
                    "wakeup": self.wakeup()}
        self.write(f, args, result=recovery, mainline_pending_before=credential,
                   mainline_witness_after=credential, **snapshots)
        for rc in (0, 3, 4):
            with self.subTest(rc=rc), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, args, rc=rc, result=recovery, mainline_pending_before=pending,
                           mainline_witness_after=credential, **snapshots)

    def test_platform_only_retry_uses_the_requested_repository(self):
        f = self.fixture(secondary="o/secondary")
        self.ask(f, delegate=True)
        pr = self.pr(f)
        self.evidence(f, pr=pr)
        args = ["merge", "--mainline", "--issue", f.ref, "--repo", f.repo, "--pr", "17"]
        snapshot = {"__repo_prs__": {f.repo: [pr]}}
        result = {"already_landed": True, "delegated": None, "attribution": "platform_only", "pr": "17",
                  "wakeup": self.wakeup()}
        self.write(f, args, pre_prs=snapshot, post_prs=snapshot, result=result)
        other = {**pr, "pr": "18", "compare_valid": False}
        f.issue["mainline_evidence"][f.repo]["prs"].append(other)
        snapshot = {"__repo_prs__": {f.repo: [pr, other]}}
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, [*args[:-1], "18"], pre_prs=snapshot, post_prs=snapshot, result={**result, "pr": "18"})

    def test_close_audits_platform_effects_even_without_new_records(self):
        for rc in (0, 3, 4):
            with self.subTest(rc=rc):
                f = Fixture(self)
                args = ["close", "--issue", f.ref, "--result", "暂停"]
                f.issue["state"] = "closed"
                with self.assertRaisesRegex(CheckerViolation, "I1"):
                    self.write(f, args, rc=rc)
                f.issue["state"] = "open"
                close = f.add("close", "close:1", result="暂停")
                self.write(f, args, rc=rc, record=close)
                f.issue.update(state="closed", labels=["loop", "loop:待复盘"])
                with self.assertRaisesRegex(CheckerViolation, "I[14]"):
                    self.write(f, args, rc=rc)
                f.issue["labels"] = ["loop", "loop:已结束"]
                self.write(f, args, rc=rc)
                f.brief("1")
                with self.assertRaisesRegex(CheckerViolation, "I4"):
                    self.write(f, args, rc=rc)


class V401SubstageModelAndCandidatePoolContract(unittest.TestCase):
    """TE-5: open-unit/session/model guards, substage fallback, zero non-stage fallback, candidate pools/use, and mainline wakeup."""

    HEAD = "1" * 40
    LANDED = "2" * 40
    STAGE = "3" * 40
    ANCHOR = "4" * 40
    MERGED_AT = "2026-12-05T11:00:00Z"

    def _stage_fixture(self, unit):
        f = Fixture(self)
        f.plan([unit])
        if unit.startswith("3."):
            f.add("design", "design:v1", hash="h", missing=[])
            f.confirm("确认开工", unit)
        return f

    def _fix_fixture(self):
        f = Fixture(self)
        f.plan(["4"])
        f.brief("4")
        f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修")
        f.receipt("4", result="有问题", stop=True)
        return f

    def _ruling_fixture(self):
        f = Fixture(self)
        f.plan(["1"])
        f.brief("1")
        f.receipt("1", status="卡住", stop=True)
        return f, "裁决:receipt:1#1"

    def _follow_fixture(self):
        f = Fixture(self)
        f.plan(["1"])
        f.add("follow", "follow:1", action="开始")
        return f

    def _retro_fixture(self):
        f = Fixture(self)
        f.plan(["4"])
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        f.add("close", "close:1", result="暂停")
        f.issue["state"] = "closed"
        return f

    def _wakeup(self, *, sched_needed=True, patrol_needed=False, sched_model=None, patrol_model=None,
                sched_candidates=None, patrol_candidates=None):
        def _sig(needed, model, cands, role_label):
            sig = {
                "needed": needed,
                "reason": f"需要{role_label}" if needed else "",
                "model": model,
                "title": role_label if needed else None,
                "run_dir": "/repo" if needed else None,
                "first_message": f"开始{role_label}" if needed else None,
            }
            if cands is not None:
                sig["model_candidates"] = cands
            return sig

        return {
            "scheduler": _sig(sched_needed, sched_model, sched_candidates, "调度"),
            "patrol": _sig(patrol_needed, patrol_model, patrol_candidates, "巡检"),
        }

    def test_open_unit_session_model_guards_and_explicit_same_name_passthrough(self):
        f = self._stage_fixture("3.1")
        for bad_unit in ("3", "3.0", "3.01", "3.1\n", "3.修-foo", "3.修-B0", "3.修-B01", "3.修-B1\n", "裁决:", "", None, 1):
            with self.subTest(bad_unit=bad_unit), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action(bad_unit, extra={"session": "阶段", "model": None})]))

        no_session = f.action("3.1")
        del no_session["session"]
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f.next(f.out([no_session]))
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f.next(f.out([f.action("3.1", extra={"session": "修复"})]))

        f_fix = self._fix_fixture()
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f_fix.next(f_fix.out([f_fix.action("3.修-B1", extra={"session": "阶段", "problems": ["P1"]})]))

        f_ret = self._retro_fixture()
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f_ret.next(f_ret.out([f_ret.action("6", extra={"session": "阶段"})]))

        no_model = f.action("3.1")
        del no_model["model"]
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f.next(f.out([no_model]))
        for bad_model in ("", "   ", 123):
            with self.subTest(bad_model=bad_model), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action("3.1", extra={"model": bad_model})]))

        for fake_model in ("default-stage-model", " default-stage-model "):
            with self.subTest(fake_model=fake_model), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action("3.1", extra={"model": fake_model})]))
            with self.subTest(fake_model=fake_model), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action("3.1", extra={"model": fake_model})]), config={"models": {}})
        f.next(
            f.out([f.action("3.1", extra={"model": "default-stage-model"})]),
            config={"models": {"stage": "default-stage-model"}},
        )
        f.next(
            f.out([f.action("3.1", extra={"model": "default-stage-model"})]),
            config={"models": {"delivery": "default-stage-model"}},
        )
        f_fix.next(
            f_fix.out([f_fix.action("3.修-B1", extra={"problems": ["P1"], "model": "default-fix-model"})]),
            config={"models": {"fix": "default-fix-model"}},
        )

    def test_substage_models_fallback_and_non_stage_zero_fallback(self):
        substage_cases = (
            ("1", "intake", "m-intake"),
            ("2", "planning", "m-planning"),
            ("3.1", "delivery", "m-delivery"),
            ("3.2", "delivery", "m-delivery"),
            ("4", "verification", "m-verify"),
            ("5", "release", "m-release"),
        )
        all_substages = {
            "stage": "m-stage-base",
            "intake": "m-intake",
            "planning": "m-planning",
            "delivery": "m-delivery",
            "verification": "m-verify",
            "release": "m-release",
        }
        for unit, slot, expected in substage_cases:
            with self.subTest(unit=unit, slot=slot):
                f = self._stage_fixture(unit)
                f.next(f.out([f.action(unit, extra={"model": "m-stage-base"})]), config={"models": {"stage": "m-stage-base"}})
                f.next(f.out([f.action(unit, extra={"model": expected})]), config={"models": all_substages})
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    f.next(f.out([f.action(unit, extra={"model": "m-stage-base"})]), config={"models": all_substages})
                for bad_sub in ("", "   ", None, [], [""], ["m1", "m1"], [{"use": "only"}], [{"model": "m1", "x": "y"}]):
                    cfg = {"models": {"stage": "m-stage-base", slot: bad_sub}}
                    f.next(f.out([f.action(unit, extra={"model": "m-stage-base"})]), config=cfg)

        pool_stage_and_subs = {
            "stage": ["s-1", "s-2"],
            "intake": [{"model": "i-1", "use": "承接"}],
            "planning": "p-1",
            "delivery": [{"model": "d-1", "use": "交付"}, "d-2"],
            "verification": "v-1",
            "release": ["r-1"],
        }
        f_fix = self._fix_fixture()
        f_fix.next(f_fix.out([f_fix.action("3.修-B1", extra={"problems": ["P1"], "model": None})]),
                   config={"models": pool_stage_and_subs})
        for leaked in (
            {"model": "s-1"},
            {"model": "d-1"},
            {"model": "s-1", "model_candidates": [{"model": "s-1"}, {"model": "s-2"}]},
            {"model": "d-1", "model_candidates": [{"model": "d-1", "use": "交付"}, {"model": "d-2"}]},
        ):
            with self.subTest(role="修复", leaked=leaked), self.assertRaisesRegex(CheckerViolation, "I5"):
                f_fix.next(f_fix.out([f_fix.action("3.修-B1", extra={"problems": ["P1"], **leaked})]),
                           config={"models": pool_stage_and_subs})

        f_rul, ru = self._ruling_fixture()
        f_rul.next(f_rul.out([f_rul.action(ru, extra={"model": None})]), config={"models": pool_stage_and_subs})
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f_rul.next(f_rul.out([f_rul.action(ru, extra={"model": "s-1", "model_candidates": [{"model": "s-1"}, {"model": "s-2"}]})]),
                       config={"models": pool_stage_and_subs})

        f_fol = self._follow_fixture()
        f_fol.next(f_fol.out([f_fol.action("跟进", extra={"model": None})]), config={"models": pool_stage_and_subs})
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f_fol.next(f_fol.out([f_fol.action("跟进", extra={"model": "s-1"})]), config={"models": pool_stage_and_subs})

        f_ret = self._retro_fixture()
        f_ret.next(f_ret.out([f_ret.action("6", extra={"model": None})]), config={"models": pool_stage_and_subs})
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f_ret.next(f_ret.out([f_ret.action("6", extra={"model": "r-1", "model_candidates": [{"model": "r-1"}]})]),
                       config={"models": pool_stage_and_subs})

    def test_open_action_candidate_pools_use_and_override_isolation(self):
        f = self._stage_fixture("3.1")
        cfg_pool = {
            "models": {
                "stage": ["s-1", "s-2"],
                "delivery": [
                    {"model": " m-fast ", "use": " 常规交付 "},
                    {"model": "m-deep", "use": None},
                    "m-fallback",
                ],
            }
        }
        expected_cands = [
            {"model": "m-fast", "use": "常规交付"},
            {"model": "m-deep"},
            {"model": "m-fallback"},
        ]
        f.next(
            f.out([f.action("3.1", extra={"model": "m-fast", "model_candidates": expected_cands})]),
            config=cfg_pool,
        )
        f.next(
            f.out([f.action("3.1", extra={"model": "solo", "model_candidates": [{"model": "solo", "use": "唯一"}]})]),
            config={"models": {"delivery": [{"model": "solo", "use": "唯一"}]}},
        )
        f.next(
            f.out([f.action("3.1", extra={"model": "s-1", "model_candidates": [{"model": "s-1"}, {"model": "s-2"}]})]),
            config={"models": {"stage": ["s-1", "s-2"]}},
        )
        cfg_scalar_over_pool = {"models": {"stage": ["s-1", "s-2"], "delivery": "d-scalar"}}
        f.next(f.out([f.action("3.1", extra={"model": "d-scalar"})]), config=cfg_scalar_over_pool)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f.next(
                f.out([f.action("3.1", extra={"model": "d-scalar", "model_candidates": [{"model": "s-1"}, {"model": "s-2"}]})]),
                config=cfg_scalar_over_pool,
            )
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            f.next(
                f.out([f.action("3.1", extra={"model": "d-scalar", "model_candidates": [{"model": "d-scalar"}]})]),
                config=cfg_scalar_over_pool,
            )

        bad_payloads = [
            ("missing_pool", {"model": "m-fast"}),
            ("primary_mismatch", {"model": "m-deep", "model_candidates": expected_cands}),
            ("reordered", {"model": "m-deep", "model_candidates": [expected_cands[1], expected_cands[0], expected_cands[2]]}),
            ("dropped_use", {"model": "m-fast", "model_candidates": [{"model": "m-fast"}, {"model": "m-deep"}, {"model": "m-fallback"}]}),
            ("mutated_use", {"model": "m-fast", "model_candidates": [{"model": "m-fast", "use": "改写"}, {"model": "m-deep"}, {"model": "m-fallback"}]}),
            ("null_use_field", {"model": "m-fast", "model_candidates": [{"model": "m-fast", "use": "常规交付"}, {"model": "m-deep", "use": None}, {"model": "m-fallback"}]}),
            ("unknown_key", {"model": "m-fast", "model_candidates": [{"model": "m-fast", "use": "常规交付", "extra": "bad"}, {"model": "m-deep"}, {"model": "m-fallback"}]}),
            ("outside_pool_injected", {"model": "m-fast", "model_candidates": [*expected_cands, {"model": "m-rogue"}]}),
        ]
        for label, extra in bad_payloads:
            with self.subTest(label=label), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action("3.1", extra=extra)]), config=cfg_pool)

        for dirty_cands in ([], [{"model": "m1", "bad": "k"}], [{"model": "m1"}, {"model": "m1"}],
                            [{"model": "m1", "use": "  "}], [{"model": "m2"}]):
            with self.subTest(dirty_cands=dirty_cands), self.assertRaisesRegex(CheckerViolation, "I5"):
                f.next(f.out([f.action("3.1", extra={"model": "m1", "model_candidates": dirty_cands})]))

        for empty_cfg in ({}, {"models": None}, None):
            with self.subTest(empty_cfg=empty_cfg):
                f.next(f.out([f.action("3.1", extra={"model": None})]), config=empty_cfg)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    f.next(f.out([f.action("3.1", extra={"model": "rogue-model"})]), config=empty_cfg)
                with self.assertRaisesRegex(CheckerViolation, "I5"):
                    f.next(
                        f.out([f.action("3.1", extra={"model": "rogue-model", "model_candidates": [{"model": "rogue-model"}]})]),
                        config=empty_cfg,
                    )

    def test_wakeup_candidate_pools_and_explicit_same_name_passthrough(self):
        f = Fixture(self)
        partner = f.directory(role="搭档")

        def run_help(wakeup, config=None):
            check_after_write(
                f.data, f.home, OWNER, ["loop", "help", "--json"], partner,
                {"rc": 0, "stdout": json.dumps({"wakeup": wakeup})}, "test", config=config,
            )

        cfg_stage_pools = {"models": {"stage": ["s-1", "s-2"], "delivery": [{"model": "d-1", "use": "交付"}]}}
        run_help(self._wakeup(), config=cfg_stage_pools)
        for role in ("scheduler", "patrol"):
            leaked = self._wakeup()
            leaked[role]["model"] = "s-1"
            leaked[role]["model_candidates"] = [{"model": "s-1"}, {"model": "s-2"}]
            with self.subTest(role=role), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                run_help(leaked, config=cfg_stage_pools)

        cfg_same_name = {"models": {"scheduler": "default-scheduler-model", "patrol": "default-patrol-model"}}
        wk_same = self._wakeup(sched_model="default-scheduler-model", patrol_model="default-patrol-model")
        run_help(wk_same, config=cfg_same_name)
        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
            run_help(wk_same, config={"models": {}})

        cfg_wk_pools = {
            "models": {
                "scheduler": [{"model": "sched-1", "use": "复杂卡点"}, "sched-2"],
                "patrol": [{"model": "pat-1", "use": "轻量巡检"}],
            }
        }
        s_cands = [{"model": "sched-1", "use": "复杂卡点"}, {"model": "sched-2"}]
        p_cands = [{"model": "pat-1", "use": "轻量巡检"}]
        for sched_needed, patrol_needed in ((True, True), (False, False), (True, False)):
            with self.subTest(sched_needed=sched_needed, patrol_needed=patrol_needed):
                run_help(
                    self._wakeup(
                        sched_needed=sched_needed, patrol_needed=patrol_needed,
                        sched_model="sched-1", patrol_model="pat-1",
                        sched_candidates=s_cands, patrol_candidates=p_cands,
                    ),
                    config=cfg_wk_pools,
                )

        bad_wakeups = [
            ("missing_on_needed_true", self._wakeup(sched_needed=True, sched_model="sched-1", patrol_model="pat-1", patrol_candidates=p_cands)),
            ("missing_on_needed_false", self._wakeup(sched_needed=False, patrol_needed=False, sched_model="sched-1", patrol_model="pat-1", sched_candidates=s_cands)),
            ("primary_mismatch", self._wakeup(sched_model="sched-2", patrol_model="pat-1", sched_candidates=s_cands, patrol_candidates=p_cands)),
            ("reordered", self._wakeup(sched_model="sched-2", patrol_model="pat-1", sched_candidates=[s_cands[1], s_cands[0]], patrol_candidates=p_cands)),
            ("mutated_use", self._wakeup(sched_model="sched-1", patrol_model="pat-1", sched_candidates=[{"model": "sched-1", "use": "篡改"}, {"model": "sched-2"}], patrol_candidates=p_cands)),
            ("outside_pool", self._wakeup(sched_model="sched-1", patrol_model="pat-1", sched_candidates=[*s_cands, {"model": "sched-3"}], patrol_candidates=p_cands)),
            ("unknown_key", self._wakeup(sched_model="sched-1", patrol_model="pat-1", sched_candidates=[{"model": "sched-1", "use": "复杂卡点", "k": "v"}, {"model": "sched-2"}], patrol_candidates=p_cands)),
        ]
        for label, bad_wk in bad_wakeups:
            with self.subTest(label=label), self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                run_help(bad_wk, config=cfg_wk_pools)

        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
            run_help(
                self._wakeup(sched_model="sched-1", sched_candidates=[{"model": "sched-1"}]),
                config={"models": {"scheduler": "sched-1"}},
            )
        for empty_cfg in ({}, {"models": None}, None):
            with self.subTest(empty_cfg=empty_cfg):
                run_help(self._wakeup(), config=empty_cfg)
                with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                    run_help(self._wakeup(sched_model="rogue-model"), config=empty_cfg)
                with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                    run_help(
                        self._wakeup(sched_model="rogue-model", sched_candidates=[{"model": "rogue-model"}]),
                        config=empty_cfg,
                    )

    def test_partner_mainline_merge_rc0_requires_scheduler_wakeup(self):
        cfg_wk_pools = {
            "models": {
                "scheduler": [{"model": "sched-1", "use": "复杂卡点"}, "sched-2"],
                "patrol": [{"model": "pat-1", "use": "轻量巡检"}],
            }
        }
        s_cands = [{"model": "sched-1", "use": "复杂卡点"}, {"model": "sched-2"}]
        p_cands = [{"model": "pat-1", "use": "轻量巡检"}]
        ml = Phase1MainlineContract()
        ml._testMethodName = self._testMethodName
        mf = ml.fixture()
        key = ml.ask(mf, delegate=True)
        target = ml.pr(mf, landed=False)
        target["required_ci"] = {"required": "pass"}
        merged = {**ml.pr(mf), "required_ci": target["required_ci"]}
        ml.evidence(mf, pr=merged)
        witness = {
            "phase": "executed_verified", "repo": mf.repo, "pr_id": "17",
            "expected_head": self.HEAD, "expected_base_branch": "main",
            "confirm_key": "confirm:" + key, "confirm_cid": mf.i,
            "merge_method": "squash", "landed_sha": self.LANDED, "merged_at": self.MERGED_AT,
        }
        args = ["merge", "--merge-method", "squash", "--mainline", "--issue", mf.ref, "--repo", mf.repo]
        base_res = {
            "merged": True, "pr": "17", "head": self.HEAD, "landed_sha": self.LANDED,
            "merge_method": "squash", "delegated": True,
        }
        snaps = {
            "pre_prs": {"__repo_prs__": {mf.repo: [target]}},
            "post_prs": {"__repo_prs__": {mf.repo: [merged]}},
            "mainline_witness_after": witness,
        }

        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
            ml.write(mf, args, result=base_res, **snaps)
        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
            ml.write(mf, args, result={**base_res, "wakeup": self._wakeup(sched_needed=False)}, **snaps)
        ml.write(
            mf, args,
            result={**base_res, "wakeup": self._wakeup(
                sched_needed=True, patrol_needed=True,
                sched_model="sched-1", patrol_model="pat-1",
                sched_candidates=s_cands, patrol_candidates=p_cands,
            )},
            config=cfg_wk_pools,
            **snaps,
        )
        ml.write(mf, args, role="调度", result=base_res, **snaps)
        ml.write(
            mf, args, rc=3,
            result={"status": "等待CI", "completed_steps": ["create_mainline_pr"], "pr": "17"},
            pre_prs={mf.ref: {}}, post_prs={"__repo_prs__": {mf.repo: [target]}},
        )


class TE6TerminalReceiptAndReviewLockContract(unittest.TestCase):
    def _seed_unit(self, unit, *, limit=3):
        f = Fixture(self)
        if unit.startswith("3.修-"):
            f.plan(["4"], limit=limit, confirm={"合并进基线": "关"})
            f.brief("4")
            f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
            f.receipt("4", result="有问题", stop=True)
            f.brief(unit, problems=["P1"])
        else:
            f.plan([unit, "4"] if unit.startswith("3.") else [unit], limit=limit, confirm={"合并进基线": "关"})
            f.brief(unit)
        return f

    def _add_review(self, f, unit, round_no, *, passed=True, blocking=0, **extra):
        role = "修复" if unit.startswith("3.修-") else "阶段"
        rec = f.add(
            "review", f"review:{unit}#1-r{round_no}", unit, 1,
            by=role, refs=[f"brief:{unit}#1"], round=round_no, blocking=blocking,
            **{"pass": passed, **extra},
        )
        return rec, f.i

    def _add_receipt(self, f, unit, **kw):
        if unit.startswith("3.修-") and "fixes" not in kw:
            kw["fixes"] = {"P1": "修好"}
        rec = f.receipt(unit, **kw)
        return rec, f.i

    def _audit_write(self, f, unit, rc, written_pairs, *, write_log_entries=None, extra_result=None):
        cmd = ["loop", "receipt", "--brief", f"{f.ref}:brief:{unit}#1"]
        wd = f.directory(unit)
        written = [dict(rec, issue=f.ref, comment_id=cid) for rec, cid in written_pairs]
        result = {"rc": rc, "written_records": written}
        if extra_result:
            result.update(extra_result)
        check_after_write(
            f.data, f.home, OWNER, cmd, wd, result, "test",
            write_log_entries=write_log_entries,
        )

    def _bad(self, code, call):
        with self.assertRaises(CheckerViolation) as caught:
            call()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def test_te6_1_missing_reviews_rejected_on_rc0_rc3_rc4(self):
        for unit in ("3.1", "3.修-B1"):
            for status_kw in ({"status": "完成"}, {"status": "待确认", "after_confirm": "完成"}):
                for rc in (0, 3, 4):
                    with self.subTest(unit=unit, status=status_kw["status"], rc=rc):
                        f = self._seed_unit(unit)
                        prior = list(checker._write_log_entries(f.home))
                        rec, cid = self._add_receipt(f, unit, **status_kw)
                        entries = None if rc == 0 else prior
                        err = self._bad("RECEIPT", lambda: self._audit_write(
                            f, unit, rc, [(rec, cid)], write_log_entries=entries,
                        ))
                        self.assertIn("缺少有效评审", err.detail)

        for unit in ("3.1", "3.修-B1"):
            for rc in (0, 3, 4):
                with self.subTest(kind="blocked_without_review", unit=unit, rc=rc):
                    f = self._seed_unit(unit)
                    prior = list(checker._write_log_entries(f.home))
                    rec, cid = self._add_receipt(f, unit, status="卡住", reason="阻塞")
                    self._audit_write(f, unit, rc, [(rec, cid)], write_log_entries=None if rc == 0 else prior)

        for unit, extra in (("1", {}), ("4", {"result": "通过"})):
            for rc in (0, 3, 4):
                with self.subTest(kind="non_delivery_unit", unit=unit, rc=rc):
                    f = self._seed_unit(unit)
                    prior = list(checker._write_log_entries(f.home))
                    rec, cid = self._add_receipt(f, unit, **extra)
                    self._audit_write(f, unit, rc, [(rec, cid)], write_log_entries=None if rc == 0 else prior)

    def test_te6_2_failed_or_blocking_latest_review_rejected_on_rc0_rc3_rc4(self):
        cases = (
            ("blocking_round2", [(1, True, 0, {}), (2, False, 1, {})]),
            ("explicit_fail_zero_blocking", [(1, False, 0, {"summary": "明确未通过"})]),
            ("production_fail_zero_blocking_no_summary", [(1, False, 0, {})]),
        )
        for label, revs_spec in cases:
            for unit in ("3.1", "3.修-B1"):
                for status_kw in ({"status": "完成"}, {"status": "待确认", "after_confirm": "完成"}):
                    for rc in (0, 3, 4):
                        with self.subTest(label=label, unit=unit, status=status_kw["status"], rc=rc):
                            f = self._seed_unit(unit, limit=3)
                            prior = list(checker._write_log_entries(f.home))
                            pairs = [
                                self._add_review(f, unit, rnd, passed=ok, blocking=blk, **kw)
                                for rnd, ok, blk, kw in revs_spec
                            ]
                            pairs.append(self._add_receipt(f, unit, **status_kw))
                            self._bad("RECEIPT", lambda: self._audit_write(
                                f, unit, rc, pairs, write_log_entries=None if rc == 0 else prior,
                            ))

    def test_te6_3_forged_late_true_without_stop_rejected_on_rc0_rc3_rc4(self):
        for unit in ("3.1", "3.修-B1"):
            for with_review in (False, True):
                for rc in (0, 3, 4):
                    with self.subTest(unit=unit, with_review=with_review, rc=rc):
                        f = self._seed_unit(unit)
                        prior = list(checker._write_log_entries(f.home))
                        pairs = []
                        if with_review:
                            pairs.append(self._add_review(f, unit, 1, passed=True, blocking=0))
                        pairs.append(self._add_receipt(f, unit, late=True))
                        err = self._bad("I4", lambda: self._audit_write(
                            f, unit, rc, pairs, write_log_entries=None if rc == 0 else prior,
                        ))
                        self.assertIn("没有停止条件，不能标记 late=true", err.detail)

        for rc in (0, 3, 4):
            with self.subTest(kind="ruling_forged_late", rc=rc):
                f = self._seed_unit("1")
                f.receipt("1", status="卡住", stop=True)
                ru = "裁决:receipt:1#1"
                f.brief(ru)
                prior = list(checker._write_log_entries(f.home))
                ruling = f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="放行", late=True)
                err = self._bad("I4", lambda: check_after_write(
                    f.data, f.home, OWNER,
                    ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"],
                    f.directory(ru),
                    {"rc": rc, "written_records": [dict(ruling, issue=f.ref, comment_id=f.i)]},
                    "test",
                    write_log_entries=None if rc == 0 else prior,
                ))
                self.assertIn("没有停止条件，不能标记 late=true", err.detail)

        for unit in ("3.1", "3.修-B1"):
            for rc in (0, 3, 4):
                with self.subTest(kind="real_stop_missing_late", unit=unit, rc=rc):
                    f = self._seed_unit(unit)
                    f.patrol(unit, finding="失联")
                    prior = list(checker._write_log_entries(f.home))
                    rec, cid = self._add_receipt(f, unit)
                    err = self._bad("I4", lambda: self._audit_write(
                        f, unit, rc, [(rec, cid)], write_log_entries=None if rc == 0 else prior,
                    ))
                    self.assertIn("停止后交回必须标记 late=true", err.detail)

    def test_te6_4_permanent_lock_at_review_write_time_survives_limit_increase(self):
        for unit in ("3.1", "3.修-B1"):
            for status_kw, expected_code in (
                ({"status": "完成"}, "RECEIPT"),
                ({"status": "待确认", "after_confirm": "完成"}, "I3"),
            ):
                for rc in (0, 3, 4):
                    with self.subTest(unit=unit, status=status_kw["status"], rc=rc):
                        f = self._seed_unit(unit, limit=1)
                        r1, r1_cid = self._add_review(f, unit, 1, passed=False, blocking=1)
                        f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], n=2, limit=2, confirm={"合并进基线": "关"})
                        prior_before_r2 = list(checker._write_log_entries(f.home))
                        r2, r2_cid = self._add_review(f, unit, 2, passed=True, blocking=0)
                        rec, rec_cid = self._add_receipt(f, unit, **status_kw)
                        state = _Issue(f.ref, f.issue, OWNER)
                        locked = checker._review_locked(state, unit, 1, rec_cid)
                        self.assertIsNotNone(locked)
                        self.assertEqual(locked["key"], r1["key"])
                        self.assertIsNone(checker._completion_evidence(state, state.session_for(unit, 1)))
                        self._bad(expected_code, lambda: self._audit_write(
                            f, unit, rc, [(r2, r2_cid), (rec, rec_cid)],
                            write_log_entries=None if rc == 0 else prior_before_r2,
                        ))

        for unit in ("3.1", "3.修-B1"):
            for rc in (0, 3, 4):
                with self.subTest(kind="blocked_receipt_and_ruling_lock", unit=unit, rc=rc):
                    f = self._seed_unit(unit, limit=1)
                    self._add_review(f, unit, 1, passed=False, blocking=1)
                    f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], n=2, limit=2, confirm={"合并进基线": "关"})
                    prior = list(checker._write_log_entries(f.home))
                    r2, r2_cid = self._add_review(f, unit, 2, passed=True, blocking=0)
                    rec, rec_cid = self._add_receipt(f, unit, status="卡住", reason="评审超限")
                    self._audit_write(
                        f, unit, rc, [(r2, r2_cid), (rec, rec_cid)],
                        write_log_entries=None if rc == 0 else prior,
                    )
                    if rc == 0:
                        f.stopped(unit)
                        ru = f"裁决:receipt:{unit}#1"
                        self.assertEqual(checker._policy(_Issue(f.ref, f.issue, OWNER), ru)[0], {"返工", "超出授权"})
                        f.brief(ru)
                        f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="返工")
                        f.stopped(ru)
                        f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], n=3, limit=1, confirm={"合并进基线": "关"})
                        f.brief(unit, 2, problems=["P1"] if unit.startswith("3.修-") else None)
                        by = "修复" if unit.startswith("3.修-") else "阶段"
                        f.add("review", f"review:{unit}#2-r1", unit, 2, by=by, round=1, blocking=1, **{"pass": False})
                        f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], n=4, limit=3, confirm={"合并进基线": "关"})
                        f.add("review", f"review:{unit}#2-r2", unit, 2, by=by, round=2, blocking=0, **{"pass": True})
                        rec2_kw = {"status": "卡住", "reason": "二次触限"}
                        if unit.startswith("3.修-"):
                            rec2_kw["fixes"] = {"P1": "没修好"}
                        f.receipt(unit, 2, stop=True, **rec2_kw)
                        ru2 = f"裁决:receipt:{unit}#2"
                        self.assertEqual(checker._policy(_Issue(f.ref, f.issue, OWNER), ru2)[0], {"超出授权"})

        for unit in ("3.1", "3.修-B1"):
            for r1_blocking in (1, 0):
                for rc in (0, 3, 4):
                    with self.subTest(kind="within_limit2_pass_allowed", unit=unit, r1_blocking=r1_blocking, rc=rc):
                        f = self._seed_unit(unit, limit=2)
                        prior = list(checker._write_log_entries(f.home))
                        p1 = self._add_review(f, unit, 1, passed=False, blocking=r1_blocking)
                        p2 = self._add_review(f, unit, 2, passed=True, blocking=0)
                        pr = self._add_receipt(f, unit)
                        self._audit_write(f, unit, rc, [p1, p2, pr], write_log_entries=None if rc == 0 else prior)

        for bad_round in (True, 1.0):
            for rc in (0, 3, 4):
                with self.subTest(kind="non_int_review_round", bad_round=bad_round, rc=rc):
                    f = self._seed_unit("3.1", limit=2)
                    prior = list(checker._write_log_entries(f.home))
                    p1 = self._add_review(f, "3.1", bad_round, passed=True, blocking=0)
                    pr = self._add_receipt(f, "3.1")
                    self._bad("I3", lambda: self._audit_write(
                        f, "3.1", rc, [p1, pr], write_log_entries=None if rc == 0 else prior,
                    ))

    def test_te6_5_all_passing_reviews_over_limit_rejected_on_rc0_rc3_rc4(self):
        for tighten_before_receipt in (False, True):
            for unit in ("3.1", "3.修-B1"):
                for rc in (0, 3, 4):
                    with self.subTest(tighten=tighten_before_receipt, unit=unit, rc=rc):
                        f = self._seed_unit(unit, limit=3 if tighten_before_receipt else 1)
                        prior = list(checker._write_log_entries(f.home))
                        p1 = self._add_review(f, unit, 1, passed=True, blocking=0)
                        p2 = self._add_review(f, unit, 2, passed=True, blocking=0)
                        if tighten_before_receipt:
                            f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], n=2, limit=1, confirm={"合并进基线": "关"})
                            prior = list(checker._write_log_entries(f.home))
                            pairs = [self._add_receipt(f, unit)]
                        else:
                            pairs = [p1, p2, self._add_receipt(f, unit)]
                        state = _Issue(f.ref, f.issue, OWNER)
                        locked = checker._review_locked(state, unit, 1)
                        self.assertIsNotNone(locked)
                        self.assertEqual(locked["key"], p2[0]["key"])
                        self._bad("RECEIPT", lambda: self._audit_write(
                            f, unit, rc, pairs, write_log_entries=None if rc == 0 else prior,
                        ))

        for unit in ("3.1", "3.修-B1"):
            for rc in (0, 3, 4):
                with self.subTest(kind="exact_limit_pass_allowed", unit=unit, rc=rc):
                    f = self._seed_unit(unit, limit=1)
                    prior = list(checker._write_log_entries(f.home))
                    p1 = self._add_review(f, unit, 1, passed=True, blocking=0)
                    pr = self._add_receipt(f, unit)
                    self._audit_write(f, unit, rc, [p1, pr], write_log_entries=None if rc == 0 else prior)

    def test_te6_positive_real_late_historical_fold_and_pure_backfill(self):
        for unit in ("3.1", "3.修-B1"):
            for rc in (0, 3, 4):
                with self.subTest(kind="real_late", unit=unit, rc=rc):
                    f = self._seed_unit(unit)
                    f.patrol(unit, finding="失联")
                    prior = list(checker._write_log_entries(f.home))
                    rec, cid = self._add_receipt(f, unit, late=True)
                    self._audit_write(f, unit, rc, [(rec, cid)], write_log_entries=None if rc == 0 else prior)

        f_late_detached = self._seed_unit("3.1")
        f_late_detached.patrol("3.1", finding="失联")
        detached_rec = {
            "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段",
            "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "late": True,
            "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "delivery_pr": {"pr": "PR 1", "head": "sha1"},
        }
        check_after_write(
            f_late_detached.data, f_late_detached.home, OWNER,
            ["loop", "receipt", "--brief", f"{f_late_detached.ref}:brief:3.1#1"],
            f_late_detached.directory("3.1"),
            {"rc": 0, "record": dict(detached_rec, issue=f_late_detached.ref)},
            "test",
        )

        for unit in ("3.1", "3.修-B1"):
            with self.subTest(kind="historical_fold", unit=unit):
                f = self._seed_unit(unit)
                self._add_receipt(f, unit, stop=True)
                f.confirm("合并进基线", unit, by="偏好", head="sha1")
                f.merged(unit)
                state = _Issue(f.ref, f.issue, OWNER)
                done, why = checker._unit_done(state, unit)
                self.assertTrue(done, why)
                next_stage = "4"
                f.next(f.out([f.action(next_stage, extra={"key": f"open:{f.ref}:4#2", "attempt": 2} if unit.startswith("3.修-") else None)]))

        for unit in ("3.1", "3.修-B1"):
            for include_record_field in (False, True):
                with self.subTest(kind="pure_backfill", unit=unit, include_record=include_record_field):
                    f = self._seed_unit(unit)
                    prior = list(checker._write_log_entries(f.home))
                    rec, cid = self._add_receipt(f, unit)
                    comment = f.issue["comments"][-1]
                    entry = {
                        "issue": f.ref, "comment_id": cid,
                        "digest": hashlib.sha256(comment["body"].encode("utf-8")).hexdigest(),
                        "key": rec["key"], "kind": "receipt", "author": OWNER,
                        "brief_key": f"{f.ref}:brief:{unit}#1",
                        "semantic_hash": checker._comment_semantic_hash(comment),
                    }
                    post_entries = [*prior, entry]
                    result = {
                        "rc": 0, "written_records": [], "log_delta": [entry],
                        "stdout": json.dumps({"key": rec["key"], "status": "已恢复"}),
                    }
                    if include_record_field:
                        result["record"] = dict(rec, issue=f.ref, comment_id=cid)
                    check_after_write(
                        f.data, f.home, OWNER,
                        ["loop", "receipt", "--brief", f"{f.ref}:brief:{unit}#1"],
                        f.directory(unit), result, "test", write_log_entries=post_entries,
                    )


class SingleSwitchAndFirstReworkContract(unittest.TestCase):
    def fixture(self, number=1):
        f = Fixture(self, number=number)
        f.data["sessions"] = {}
        return f

    def bad(self, code, call):
        with self.assertRaises(CheckerViolation) as caught:
            call()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def _merge_fixtures(self, *fixtures):
        data = {"repos": {}, "sessions": {}}
        for fx in fixtures:
            for repo, rdata in fx.data.get("repos", {}).items():
                target = data["repos"].setdefault(repo, {"issues": {}})
                target["issues"].update(rdata.get("issues", {}))
            data["sessions"].update(fx.data.get("sessions", {}))
        return data

    def _next_multi(self, data, primary, target_fixture, out, config):
        check_after_next(data, primary.home, OWNER, target_fixture.ref, out, "test", config=config)

    def _add_ruling(self, f, attempt, trigger="receipt", outcome="返工", *, unit="3.1", late=False):
        f.brief(unit, attempt)
        if trigger == "review":
            f.add("review", f"review:{unit}#{attempt}-r1", unit, attempt,
                  round=1, blocking=1, **{"pass": False})
        target = f.receipt(unit, attempt, status="卡住", reason="争议", stop=True)["key"]
        if trigger == "review":
            target = f"review:{unit}#{attempt}-r1"
        elif trigger == "merge":
            target = f.add("merge", f"merge:{unit}#{attempt}:失败", unit, attempt,
                           unit=unit, pr=f"PR {attempt}", reason="冲突")["key"]
        ru = "裁决:" + target
        brief = f.brief(ru)
        return f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[brief["key"]],
                     outcome=outcome, instructions="修复阻塞", late=late)

    def _write_ruling(self, f, rec):
        ru = rec["stage"]
        f.write(rec, ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"], f.directory(ru))

    def test_i3_repeated_ruling_outcomes(self):
        for trigger in ("receipt", "merge"):
            for outcome in ("返工", "放行", "改计划", "超出授权"):
                with self.subTest(trigger=trigger, outcome=outcome):
                    f = self.fixture()
                    f.plan(["3.1"])
                    first = self._add_ruling(f, 1, trigger)
                    self._write_ruling(f, first)
                    f.stopped(first["stage"])
                    second = self._add_ruling(f, 2, trigger, outcome)
                    if outcome == "返工" or (trigger == "merge" and outcome == "放行"):
                        self.bad("I3", lambda: self._write_ruling(f, second))
                    else:
                        self._write_ruling(f, second)

    def test_i3_repeated_ruling_history(self):
        for case in ("review", "review_key", "review_only", "late", "void", "other_unit", "older", "future_plan"):
            with self.subTest(case=case):
                f = self.fixture()
                f.plan(["3.1", "3.2"])
                if case == "review_key":
                    ru = "裁决:review:3.1#1-r2"
                    brief = f.brief(ru)
                    f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[brief["key"]], outcome="返工")
                    f.stopped(ru)
                elif case == "review_only":
                    f.brief("3.1")
                    f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=1, **{"pass": False})
                    f.receipt("3.1", status="卡住", stop=True)
                else:
                    first = self._add_ruling(f, 1, "review" if case == "review" else "receipt",
                                             unit="3.2" if case == "other_unit" else "3.1", late=case == "late")
                    if case == "void":
                        f.add("void", f"void:{f.i}", comment=f.i, reason="已作废")
                    f.stopped(first["stage"])
                rec = self._add_ruling(f, 3 if case == "older" else 2)
                if case == "future_plan":
                    f.plan(["3.1", "3.2"], n=2, limit=5)
                if case in ("review", "review_key", "older", "future_plan"):
                    self.bad("I3", lambda: self._write_ruling(f, rec))
                else:
                    self._write_ruling(f, rec)

    def test_i3_repeated_ruling_premise(self):
        for case in ("design", "te", "plan", "redo", "repeat", "unconfirmed", "pending", "other_redo"):
            with self.subTest(case=case):
                f = self.fixture()
                f.plan(["3.1", "4"])
                f.add("design", "design:v1", version=1, hash="h1", design_hash="d1", te_hash="t1")
                f.add("confirm", "confirm:需求设计:design:v1", decision="同意")
                first = self._add_ruling(f, 1)
                f.stopped(first["stage"])
                if case in ("design", "te", "repeat", "unconfirmed"):
                    f.add("design", "design:v2", version=2, hash="h2",
                          design_hash="d2" if case in ("design", "unconfirmed") else "d1",
                          te_hash="t2" if case == "te" else "t1")
                    if case != "unconfirmed":
                        f.add("confirm", "confirm:需求设计:design:v2", decision="同意")
                if case in ("plan", "pending", "redo", "other_redo", "repeat"):
                    f.plan(["3.1", "4"], n=2, limit=5 if case in ("plan", "pending") else 3,
                           refs=["ask:未确认"] if case == "pending" else [],
                           redo={"redo": ["3.1"], "other_redo": ["4"]}.get(case))
                second = self._add_ruling(f, 2)
                if case in ("design", "te", "plan", "redo"):
                    self._write_ruling(f, second)
                else:
                    self.bad("I3", lambda: self._write_ruling(f, second))

    def test_i3_repeated_ruling_plan_activation_order(self):
        for case in ("redo", "changed", "restored", "still_pending"):
            with self.subTest(case=case):
                f = self.fixture()
                f.plan(["3.1"])
                first = self._add_ruling(f, 1)
                f.stopped(first["stage"])
                ask = "ask:改计划:3.1#1"
                f.add("ask", ask, "3.1", 1, topic="改计划", options=["改计划", "继续"])
                f.plan(["3.1"], n=2, refs=[ask], limit=5 if case == "changed" else 3,
                       redo=["3.1"] if case in ("redo", "still_pending") else [])
                f.plan(["3.1"], n=3, limit=5 if case == "restored" else 3)
                if case != "still_pending":
                    f.add("confirm", "confirm:" + ask, refs=[ask], choice="改计划")
                second = self._add_ruling(f, 2)
                if case in ("redo", "changed"):
                    self._write_ruling(f, second)
                else:
                    self.bad("I3", lambda: self._write_ruling(f, second))

    def test_i3_repeated_ruling_empty_split_hash_uses_full_hash(self):
        for field in ("design_hash", "te_hash"):
            with self.subTest(field=field):
                f = self.fixture()
                f.plan(["3.1"])
                hashes = {"design_hash": "d1", "te_hash": "t1", field: ""}
                f.add("design", "design:v1", version=1, hash="h1", **hashes)
                f.add("confirm", "confirm:需求设计:design:v1", decision="同意")
                first = self._add_ruling(f, 1)
                f.stopped(first["stage"])
                f.add("design", "design:v2", version=2, hash="h2", **hashes)
                f.add("confirm", "confirm:需求设计:design:v2", decision="同意")
                self._write_ruling(f, self._add_ruling(f, 2))

    def test_i3_repeated_ruling_stage2_and_fix_batch(self):
        for unit in ("2", "3.修-B1"):
            for reset in (False, True):
                with self.subTest(unit=unit, reset=reset):
                    f = self.fixture()
                    f.plan(["2", "4"])
                    f.add("design", "design:v1", version=1, hash="h1")
                    first = self._add_ruling(f, 1, unit=unit)
                    f.stopped(first["stage"])
                    if reset and unit == "2":
                        f.add("design", "design:v2", version=2, hash="h2")
                    if reset and unit == "3.修-B1":
                        f.plan(["2", "4"], n=2, redo=["4"])
                    second = self._add_ruling(f, 2, unit=unit)
                    if reset:
                        self._write_ruling(f, second)
                    else:
                        self.bad("I3", lambda: self._write_ruling(f, second))

    def test_i3_first_rework_vs_second_lock_and_stage5_matrix(self):
        for unit in ("3.1", "3.修-B1"):
            for trigger_kind in ("unit", "merge"):
                for attempt in (1, 2, 3):
                    expected_allowed = {"返工", "超出授权"} if attempt == 1 else {"超出授权"}
                    for outcome in ("返工", "超出授权", "放行", "改计划"):
                        with self.subTest(unit=unit, trigger=trigger_kind, attempt=attempt, outcome=outcome):
                            f = self.fixture()
                            f.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], limit=1)
                            if unit.startswith("3.修-"):
                                f.brief("4")
                                f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                                f.receipt("4", result="有问题", stop=True)
                            by = "修复" if unit.startswith("3.修-") else "阶段"
                            for a in range(1, attempt):
                                f.brief(unit, a, problems=["P1"] if unit.startswith("3.修-") else None)
                                f.receipt(unit, a, status="卡住", stop=True,
                                          **({"fixes": {"P1": "没修好"}} if unit.startswith("3.修-") else {}))
                            f.brief(unit, attempt, problems=["P1"] if unit.startswith("3.修-") else None)
                            f.add("review", f"review:{unit}#{attempt}-r1", unit, attempt, by=by,
                                  round=1, blocking=1, **{"pass": False})
                            f.receipt(unit, attempt, status="卡住", stop=True,
                                      **({"fixes": {"P1": "没修好"}} if unit.startswith("3.修-") else {}))
                            if trigger_kind == "merge":
                                f.add("merge", f"merge:{unit}#{attempt}:失败", unit, attempt,
                                      unit=unit, pr=f"PR {attempt}", reason="冲突")
                                ru = f"裁决:merge:{unit}#{attempt}:失败"
                            else:
                                ru = f"裁决:receipt:{unit}#{attempt}"
                            state_before = _Issue(f.ref, f.issue, OWNER)
                            self.assertEqual(checker._policy(state_before, ru)[0], expected_allowed)
                            f.brief(ru)
                            rec = f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome=outcome)
                            call = lambda: f.write(rec, ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"], f.directory(ru))
                            if outcome in expected_allowed:
                                call()
                            else:
                                self.bad("I3", call)
                                if trigger_kind == "unit" and outcome == "放行":
                                    state_after = _Issue(f.ref, f.issue, OWNER)
                                    self.assertIsNone(checker._ruling_waive_evidence(state_after, state_after.session_for(unit, attempt)))

        for review_locked in (False, True):
            for outcome in ("超出授权", "返工", "放行", "改计划"):
                with self.subTest(stage="5", review_locked=review_locked, outcome=outcome):
                    f = self.fixture()
                    f.plan(["5"], limit=1)
                    f.brief("5")
                    if review_locked:
                        f.add("review", "review:5#1-r1", "5", 1, round=1, blocking=1, **{"pass": False})
                    f.receipt("5", status="卡住", stop=True)
                    ru = "裁决:receipt:5#1"
                    self.assertEqual(checker._policy(_Issue(f.ref, f.issue, OWNER), ru)[0], {"超出授权"})
                    f.brief(ru)
                    rec = f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome=outcome)
                    call = lambda: f.write(rec, ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"], f.directory(ru))
                    if outcome == "超出授权":
                        call()
                    else:
                        self.bad("I3", call)

        for trigger_kind in ("receipt", "merge"):
            with self.subTest(kind="bool_attempt_true_on_real_write_entry_rejected", trigger=trigger_kind):
                f = self.fixture()
                f.plan(["3.1"], limit=1)
                f.brief("3.1", 1)
                f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=1, **{"pass": False})
                if trigger_kind == "receipt":
                    f.add("receipt", "receipt:3.1#1", "3.1", True, by="阶段", refs=["brief:3.1#1"],
                          status="卡住", checks=[{"id": "C1", "ok": True, "evidence": "ok"}],
                          delivery_pr={"pr": "PR 1", "head": "sha1"})
                    f.stopped("3.1", 1)
                    ru = "裁决:receipt:3.1#1"
                else:
                    f.receipt("3.1", 1, status="卡住", stop=True)
                    f.add("merge", "merge:3.1#1:失败", "3.1", True, unit="3.1", pr="PR 1", reason="冲突")
                    ru = "裁决:merge:3.1#1:失败"
                self.assertEqual(checker._policy(_Issue(f.ref, f.issue, OWNER), ru)[0], {"超出授权"})
                f.brief(ru)
                rec = f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="返工")
                self.bad("I3", lambda: f.write(rec, ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"], f.directory(ru)))
                f.remove_last_logged_record()
                escalate = f.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="超出授权")
                f.write(escalate, ["loop", "ruling", "--brief", f"{f.ref}:brief:{ru}#1"], f.directory(ru))

        with self.subTest(kind="abnormal_attempt_non_positive_or_bool_stays_hard_locked"):
            f = self.fixture()
            f.plan(["3.1"], limit=1)
            f.add("merge", "merge:3.1#0:失败", "3.1", 0, unit="3.1", pr="PR 0", reason="冲突")
            state = _Issue(f.ref, f.issue, OWNER)
            with mock.patch.object(checker, "_review_locked", return_value={"key": "review:3.1#0-r1"}):
                for bad_attempt in (0, -1, True):
                    self.assertEqual(checker._locked_ruling_outcomes(state, "3.1", bad_attempt), {"超出授权"})
                self.assertEqual(checker._policy(state, "裁决:merge:3.1#0:失败")[0], {"超出授权"})

    def test_capacity_first_rework_and_reopen_triggers_fifo(self):
        cfg = {"max_mainline_sessions": 1}

        for unit in ("3.1", "3.修-B1"):
            for trigger_kind in ("unit", "merge"):
                with self.subTest(kind="attempt1_locked_rework_fifo", unit=unit, trigger=trigger_kind):
                    f1 = self.fixture(1)
                    f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
                    f1.plan(["4"] if unit.startswith("3.修-") else [unit, "4"], limit=1, confirm={"合并进基线": "关"})
                    f1.add("run", "run:1", state="on")
                    if unit.startswith("3.修-"):
                        f1.brief("4")
                        f1.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
                        f1.receipt("4", result="有问题", stop=True)
                    else:
                        f1.confirm("确认开工", unit)
                    by = "修复" if unit.startswith("3.修-") else "阶段"
                    f1.brief(unit, 1, problems=["P1"] if unit.startswith("3.修-") else None)
                    f1.add("review", f"review:{unit}#1-r1", unit, 1, by=by, round=1, blocking=1, **{"pass": False})
                    f1.receipt(unit, 1, status="卡住", stop=True,
                               **({"fixes": {"P1": "没修好"}} if unit.startswith("3.修-") else {}))
                    if trigger_kind == "merge":
                        ru_rec = f"裁决:receipt:{unit}#1"
                        f1.brief(ru_rec)
                        f1.add("ruling", f"ruling:{ru_rec}#1", ru_rec, 1, refs=[f"brief:{ru_rec}#1"], outcome="超出授权")
                        f1.stopped(ru_rec)
                        ask_rec = f1.add("ask", f"ask:待您裁决:{ru_rec}#1", ru_rec, 1, topic="待您裁决",
                                         options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"])
                        f1.add("confirm", "confirm:" + ask_rec["key"], ru_rec, 1, refs=[ask_rec["key"]], choice="放行")
                        f1.add("merge", f"merge:{unit}#1:失败", unit, 1, unit=unit, pr="PR 1", reason="冲突")
                        ru = f"裁决:merge:{unit}#1:失败"
                    else:
                        ru = f"裁决:receipt:{unit}#1"
                    f1.brief(ru)
                    ruling_rec = f1.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="返工")
                    f1.stopped(ru)

                    state1 = _Issue(f1.ref, f1.issue, OWNER)
                    state1.host_sessions = {}; state1.has_host_sessions = True
                    cand = checker._other_ready_candidate(state1, "main")
                    self.assertIsNotNone(cand)
                    self.assertEqual(cand["unit"], unit)
                    self.assertEqual(cand["ref"], ruling_rec["key"])

                    f2 = Fixture(self, number=2, home=f1.home)
                    f2.i = f1.i + 10
                    f2.plan(["1"])
                    run2 = f2.add("run", "run:1", state="on")
                    data = self._merge_fixtures(f1, f2)
                    wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
                    self._next_multi(data, f1, f2, f2.out(waiting=[wait2]), cfg)

                    f2_early = Fixture(self, number=3, home=f1.home)
                    f2_early.i = 1
                    f2_early.plan(["1"])
                    run_early = f2_early.add("run", "run:1", state="on")
                    self.assertLess(f2_early.i, ruling_rec["_id"] if "_id" in ruling_rec else f1.i)
                    data_rev = self._merge_fixtures(f1, f2_early)
                    wait_early = dict(f2_early.wait(run_early["key"], on="会话", unit="1"), why="等名额")
                    self.bad("I1", lambda: self._next_multi(data_rev, f1, f2_early, f2_early.out(waiting=[wait_early]), cfg))

        with self.subTest(kind="attempt2_illegal_rework_does_not_occupy_slot"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["3.1"], limit=1)
            f1.add("run", "run:1", state="on")
            f1.confirm("确认开工", "3.1")
            f1.brief("3.1", 1); f1.receipt("3.1", 1, status="卡住", stop=True)
            f1.brief("3.1", 2)
            f1.add("review", "review:3.1#2-r1", "3.1", 2, round=1, blocking=1, **{"pass": False})
            f1.receipt("3.1", 2, status="卡住", stop=True)
            ru = "裁决:receipt:3.1#2"
            f1.brief(ru)
            f1.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="返工")
            f1.stopped(ru)

            f2 = Fixture(self, number=2, home=f1.home)
            f2.i = f1.i + 10
            f2.plan(["1"])
            run2 = f2.add("run", "run:1", state="on")
            data = self._merge_fixtures(f1, f2)
            wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self.bad("I1", lambda: self._next_multi(data, f1, f2, f2.out(waiting=[wait2]), cfg))

        with self.subTest(kind="merge_failure_1st_reopen_and_2nd_ruling"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["3.1"], confirm={"合并进基线": "关"})
            f1.add("run", "run:1", state="on")
            f1.confirm("确认开工", "3.1")
            f1.brief("3.1", 1); f1.receipt("3.1", 1, stop=True)
            f1.add("merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 1", reason="冲突")
            f2 = Fixture(self, number=2, home=f1.home)
            f2.i = f1.i + 10
            f2.plan(["1"])
            run2 = f2.add("run", "run:1", state="on")
            wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2), f1, f2, f2.out(waiting=[wait2]), cfg)

            f1.brief("3.1", 2); f1.receipt("3.1", 2, stop=True)
            f1.add("merge", "merge:3.1#2:失败", "3.1", 2, unit="3.1", pr="PR 2", reason="冲突")
            state1 = _Issue(f1.ref, f1.issue, OWNER)
            state1.host_sessions = {}; state1.has_host_sessions = True
            cand = checker._other_ready_candidate(state1, "main")
            self.assertIsNotNone(cand)
            self.assertEqual(cand["unit"], "裁决:merge:3.1#2:失败")
            f2.i = f1.i + 10
            run2b = f2.add("run", "run:2", state="on")
            wait2b = dict(f2.wait(run2b["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2), f1, f2, f2.out(waiting=[wait2b]), cfg)

        with self.subTest(kind="ruling_escalated_user_rework_and_replan_reopen"):
            for mode in ("escalate_rework", "replan"):
                f1 = self.fixture(1)
                f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
                f1.plan(["3.1"])
                f1.add("run", "run:1", state="on")
                f1.confirm("确认开工", "3.1")
                f1.brief("3.1", 1); f1.receipt("3.1", 1, status="卡住", stop=True)
                ru = "裁决:receipt:3.1#1"
                f1.brief(ru)
                if mode == "escalate_rework":
                    f1.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="超出授权")
                    f1.stopped(ru)
                    ask = f1.add("ask", f"ask:待您裁决:{ru}#1", ru, 1, topic="待您裁决",
                                 options=["返工", "放行", "改计划", "收尾（暂停）", "收尾（放弃）"])
                    f1.add("confirm", "confirm:" + ask["key"], ru, 1, refs=[ask["key"]], choice="返工")
                else:
                    f1.add("ruling", f"ruling:{ru}#1", ru, 1, refs=[f"brief:{ru}#1"], outcome="改计划")
                    f1.stopped(ru)
                    ask = f1.add("ask", f"ask:改计划:{ru}#1", "3.1", 1, topic="改计划",
                                 options=["按裁决改计划", "按原计划返工", "收尾（暂停）", "收尾（放弃）"])
                    f1.add("confirm", "confirm:" + ask["key"], "3.1", 1, refs=[ask["key"]], choice="按裁决改计划")
                    f1.plan(["3.1"], n=2, refs=[ask["key"]])
                f2 = Fixture(self, number=2, home=f1.home)
                f2.i = f1.i + 10
                f2.plan(["1"])
                run2 = f2.add("run", "run:1", state="on")
                wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
                self._next_multi(self._merge_fixtures(f1, f2), f1, f2, f2.out(waiting=[wait2]), cfg)

        with self.subTest(kind="obsolete_delivery_reopen_uses_design_confirm_order"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["3.1"], confirm={"合并进基线": "关"})
            f1.add("run", "run:1", state="on")
            f1.confirm("确认开工", "3.1")
            f1.brief("3.1", 1); f1.receipt("3.1", 1, stop=True)
            f1.add("design", "design:v2", hash="h2", design_hash="d1", te_hash="t2", missing=[])
            ask = f1.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            f1.i += 20
            f1.add("confirm", "confirm:" + ask["key"], refs=[ask["key"]], decision="同意")
            confirm_cid = f1.i

            f2_later = Fixture(self, number=2, home=f1.home)
            f2_later.i = confirm_cid + 5
            f2_later.plan(["1"])
            run_later = f2_later.add("run", "run:1", state="on")
            wait_later = dict(f2_later.wait(run_later["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2_later), f1, f2_later, f2_later.out(waiting=[wait_later]), cfg)

            f2_between = Fixture(self, number=3, home=f1.home)
            f2_between.i = confirm_cid - 10
            f2_between.plan(["1"])
            run_between = f2_between.add("run", "run:1", state="on")
            wait_between = dict(f2_between.wait(run_between["key"], on="会话", unit="1"), why="等名额")
            self.bad("I1", lambda: self._next_multi(
                self._merge_fixtures(f1, f2_between), f1, f2_between, f2_between.out(waiting=[wait_between]), cfg,
            ))

        with self.subTest(kind="stale_merge_ask_does_not_block_obsolete_delivery_reopen"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["3.1"], confirm={"合并进基线": "开"})
            f1.add("run", "run:1", state="on")
            f1.confirm("确认开工", "3.1")
            f1.brief("3.1", 1); f1.receipt("3.1", 1, stop=True)
            f1.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "open", "merged": False, "head": "sha1"}
            ptok = hashlib.sha256(b"PR 1").hexdigest()[:8]
            f1.add("ask", f"ask:合并进基线:3.1#1:{ptok}:sha1", "3.1", 1, topic="合并进基线", pr="PR 1", head="sha1")
            f1.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_v2 = f1.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            f1.add("confirm", "confirm:" + ask_v2["key"], refs=[ask_v2["key"]], decision="同意")
            state1 = _Issue(f1.ref, f1.issue, OWNER)
            state1.host_sessions = {}; state1.has_host_sessions = True
            cand = checker._other_ready_candidate(state1, "main")
            self.assertIsNotNone(cand)
            self.assertEqual(cand["unit"], "3.1")
            f2 = Fixture(self, number=2, home=f1.home)
            f2.i = f1.i + 10
            f2.plan(["1"])
            run2 = f2.add("run", "run:1", state="on")
            wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2), f1, f2, f2.out(waiting=[wait2]), cfg)

        with self.subTest(kind="design_change_and_reconfirm_precede_second_merge_failure_ruling"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["3.1"], confirm={"合并进基线": "关"})
            f1.add("run", "run:1", state="on")
            f1.confirm("确认开工", "3.1")
            f1.brief("3.1", 1); f1.receipt("3.1", 1, stop=True)
            f1.add("merge", "merge:3.1#1:失败", "3.1", 1, unit="3.1", pr="PR 1", reason="冲突")
            f1.brief("3.1", 2); f1.receipt("3.1", 2, stop=True)
            f1.add("merge", "merge:3.1#2:失败", "3.1", 2, unit="3.1", pr="PR 2", reason="冲突")
            f1.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_v2 = f1.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            state_pending = _Issue(f1.ref, f1.issue, OWNER)
            state_pending.host_sessions = {}; state_pending.has_host_sessions = True
            self.assertIsNone(checker._other_ready_candidate(state_pending, "main"))

            f2_early = Fixture(self, number=2, home=f1.home)
            f2_early.i = f1.i + 20
            f2_early.plan(["1"])
            run2 = f2_early.add("run", "run:1", state="on")
            wait2 = dict(f2_early.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self.bad("I1", lambda: self._next_multi(
                self._merge_fixtures(f1, f2_early), f1, f2_early, f2_early.out(waiting=[wait2]), cfg,
            ))

            f1.i = f2_early.i + 20
            conf_v2 = f1.add("confirm", "confirm:" + ask_v2["key"], refs=[ask_v2["key"]], decision="同意")
            state_reconf = _Issue(f1.ref, f1.issue, OWNER)
            state_reconf.host_sessions = {}; state_reconf.has_host_sessions = True
            cand_reconf = checker._other_ready_candidate(state_reconf, "main")
            self.assertIsNotNone(cand_reconf)
            self.assertEqual(cand_reconf["unit"], "3.1")
            self.assertEqual(cand_reconf["ref"], conf_v2["key"])
            self.bad("I1", lambda: self._next_multi(
                self._merge_fixtures(f1, f2_early), f1, f2_early, f2_early.out(waiting=[wait2]), cfg,
            ))

            f2_late = Fixture(self, number=3, home=f1.home)
            f2_late.i = f1.i + 10
            f2_late.plan(["1"])
            run_late = f2_late.add("run", "run:1", state="on")
            wait_late = dict(f2_late.wait(run_late["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2_late), f1, f2_late, f2_late.out(waiting=[wait_late]), cfg)

        with self.subTest(kind="redo_stage4_invalidates_fix_batch_merge_failure_ruling"):
            f1 = self.fixture(1)
            f1.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f1.plan(["4"], confirm={"合并进基线": "关"})
            f1.add("run", "run:1", state="on")
            f1.brief("4")
            f1.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修", baseline="sha")
            f1.receipt("4", result="有问题", stop=True)
            f1.brief("3.修-B1", 1, problems=["P1"]); f1.receipt("3.修-B1", 1, fixes={"P1": "修好"}, stop=True)
            f1.add("merge", "merge:3.修-B1#1:失败", "3.修-B1", 1, unit="3.修-B1", pr="PR 1", reason="冲突")
            f1.brief("3.修-B1", 2, problems=["P1"]); f1.receipt("3.修-B1", 2, fixes={"P1": "修好"}, stop=True)
            f1.add("merge", "merge:3.修-B1#2:失败", "3.修-B1", 2, unit="3.修-B1", pr="PR 2", reason="冲突")
            f1.add("plan", "plan:v2", version=2, stages=[{"id": "4", "name": "4", "task": "t", "done_when": ["one"]}],
                   gates={"进入环境验证": "停"}, confirm={}, redo=["4"], review_limit=2)
            state1 = _Issue(f1.ref, f1.issue, OWNER)
            state1.host_sessions = {}; state1.has_host_sessions = True
            self.assertEqual(checker._merge_failures_since_last_ruling(state1, "3.修-B1"), [])
            self.assertEqual(checker._other_ready_candidate(state1, "main")["unit"], "3.修-B2")
            f2 = Fixture(self, number=2, home=f1.home)
            f2.i = f1.i + 10
            f2.plan(["1"])
            run2 = f2.add("run", "run:1", state="on")
            wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self._next_multi(self._merge_fixtures(f1, f2), f1, f2, f2.out(waiting=[wait2]), cfg)

        with self.subTest(kind="consecutive_second_lost_opens_ruling_not_reopen"):
            f1 = self.fixture(1)
            f1.plan(["1"])
            f1.add("run", "run:1", state="on")
            f1.brief("1", 1); f1.patrol("1", 1, finding="失联"); f1.stopped("1", 1)
            f1.brief("1", 2); lost2 = f1.patrol("1", 2, finding="失联"); f1.stopped("1", 2)
            state1 = _Issue(f1.ref, f1.issue, OWNER)
            state1.host_sessions = {}; state1.has_host_sessions = True
            cand = checker._other_ready_candidate(state1, "main")
            self.assertIsNotNone(cand)
            self.assertEqual(cand["unit"], "裁决:" + lost2["key"])

    def test_stage2_single_switch_confirm_and_te_only_drift_and_obsolete(self):
        for auto_confirm in (False, True):
            for drift_kind in ("design_only", "te_only", "both"):
                with self.subTest(auto_confirm=auto_confirm, drift=drift_kind):
                    f = self.fixture()
                    confirm_cfg = {"需求设计": "关", "合并进基线": "关"} if auto_confirm else {"合并进基线": "关"}
                    f.plan(["2", "3.1", "4"], confirm=confirm_cfg)
                    f.brief("2")
                    f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
                    f.receipt("2", stop=True)
                    f.confirm("需求设计", "2", by="偏好" if auto_confirm else "用户")
                    state = _Issue(f.ref, f.issue, OWNER)
                    done, why = checker._unit_done(state, "2")
                    self.assertTrue(done, why)
                    _, baseline = checker._design_state(state)
                    self.assertEqual(baseline, {"需求设计": "d1", "测试期望": "t1"})
                    f.confirm("确认开工", "3.1")
                    f.next(f.out([f.action("3.1")]))

                    f.brief("3.1")
                    f.receipt("3.1", stop=True)
                    f.issue["prs"]["3.1#1"] = {"pr": "PR 1", "state": "open", "merged": False, "head": "sha1"}
                    f.confirm("合并进基线", "3.1", by="偏好", head="sha1")

                    d2 = "d2" if drift_kind in {"design_only", "both"} else "d1"
                    t2 = "t2" if drift_kind in {"te_only", "both"} else "t1"
                    expected_nodes = (
                        {"需求设计"} if drift_kind == "design_only"
                        else {"测试期望"} if drift_kind == "te_only"
                        else {"需求设计", "测试期望"}
                    )
                    f.add("design", "design:v2", hash="h2", design_hash=d2, te_hash=t2, missing=[])
                    state_drifted = _Issue(f.ref, f.issue, OWNER)
                    self.assertEqual(set(checker._design_changes(state_drifted)), expected_nodes)
                    self.assertTrue(checker._obsolete_delivery(state_drifted, state_drifted.session_for("3.1", 1)))
                    self.bad("I2", lambda: f.next(f.out([f.action("3.1", "合进基线", {"key": f"merge:{f.ref}:3.1#1"})])))
                    self.bad("I2", lambda: f.next(f.out([f.action("3.1", extra={"key": f"open:{f.ref}:3.1#2", "attempt": 2})])))

                    ask = f.add("ask", "ask:需求设计:design:v2", topic="需求设计")
                    f.add("confirm", "confirm:" + ask["key"], refs=[ask["key"]], decision="同意")
                    state_reconfirmed = _Issue(f.ref, f.issue, OWNER)
                    self.assertEqual(checker._design_changes(state_reconfirmed), {})
                    self.assertTrue(checker._obsolete_delivery(state_reconfirmed, state_reconfirmed.session_for("3.1", 1)))
                    self.bad("I2", lambda: f.next(f.out([f.action("3.1", "合进基线", {"key": f"merge:{f.ref}:3.1#1"})])))
                    f.next(f.out([f.action("3.1", extra={"key": f"open:{f.ref}:3.1#2", "attempt": 2})]))

    def test_stage2_legacy_dual_switch_interleaved_and_forged_preference(self):
        with self.subTest(kind="legacy_ask_te_unanswered_or_rejected"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.add("run", "run:1", state="on")
            f.brief("2")
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", stop=True)
            ask_d = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            ask_t = f.add("ask", "ask:测试期望:2#1", "2", 1, topic="测试期望")
            f.add("confirm", "confirm:" + ask_d["key"], "2", 1, refs=[ask_d["key"]], decision="同意")
            f.confirm("确认开工", "3.1")
            done, why = checker._unit_done(_Issue(f.ref, f.issue, OWNER), "2")
            self.assertFalse(done)
            self.assertIn("测试期望", why)
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

            f2 = Fixture(self, number=2, home=f.home)
            f2.i = f.i + 10
            f2.plan(["1"])
            run2 = f2.add("run", "run:1", state="on")
            wait2 = dict(f2.wait(run2["key"], on="会话", unit="1"), why="等名额")
            self.bad("I1", lambda: self._next_multi(
                self._merge_fixtures(f, f2), f, f2, f2.out(waiting=[wait2]), {"max_mainline_sessions": 1},
            ))

            f.add("confirm", "confirm:" + ask_t["key"], "2", 1, refs=[ask_t["key"]], decision="拒绝")
            self.assertFalse(checker._unit_done(_Issue(f.ref, f.issue, OWNER), "2")[0])
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        with self.subTest(kind="interleaved_design_between_dual_confirms"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.brief("2")
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", stop=True)
            ask_d = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            ask_t = f.add("ask", "ask:测试期望:2#1", "2", 1, topic="测试期望")
            f.add("confirm", "confirm:" + ask_d["key"], "2", 1, refs=[ask_d["key"]], decision="同意")
            f.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t1", missing=[])
            f.add("confirm", "confirm:" + ask_t["key"], "2", 1, refs=[ask_t["key"]], decision="同意")
            f.confirm("确认开工", "3.1")
            self.assertEqual(set(checker._design_changes(_Issue(f.ref, f.issue, OWNER))), {"需求设计"})
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        with self.subTest(kind="legacy_dual_followed_by_single_switch_reapproval"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.brief("2")
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", stop=True)
            f.confirm("需求设计", "2")
            f.confirm("测试期望", "2")
            f.confirm("确认开工", "3.1")
            f.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_d2 = f.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            ask_t2 = f.add("ask", "ask:测试期望:design:v2", topic="测试期望")
            f.add("confirm", "confirm:" + ask_d2["key"], refs=[ask_d2["key"]], decision="同意")
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))
            f.add("confirm", "confirm:" + ask_t2["key"], refs=[ask_t2["key"]], decision="同意")
            f.next(f.out([f.action("3.1")]))

            f.add("design", "design:v3", hash="h3", design_hash="d3", te_hash="t3", missing=[])
            ask_d3 = f.add("ask", "ask:需求设计:design:v3", topic="需求设计")
            f.add("confirm", "confirm:" + ask_d3["key"], refs=[ask_d3["key"]], decision="同意")
            self.assertEqual(checker._design_changes(_Issue(f.ref, f.issue, OWNER)), {})
            f.next(f.out([f.action("3.1")]))

        with self.subTest(kind="forged_preference_confirm_ignored_for_split_and_baseline"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.brief("2")
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", stop=True)
            f.add("confirm", "confirm:自动:测试期望:2#1", "2", 1, by="偏好", decision="同意")
            f.confirm("需求设计", "2")
            f.confirm("确认开工", "3.1")
            state = _Issue(f.ref, f.issue, OWNER)
            self.assertTrue(checker._unit_done(state, "2")[0])
            self.assertEqual(checker._design_state(state)[1], {"需求设计": "d1", "测试期望": "t1"})

            g = self.fixture()
            g.plan(["3.1"])
            g.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            g.confirm("确认开工", "3.1")
            g.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_d = g.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            g.add("ask", "ask:测试期望:design:v2", topic="测试期望")
            g.add("confirm", "confirm:" + ask_d["key"], refs=[ask_d["key"]], decision="同意")
            g.add("confirm", "confirm:自动:测试期望:design:v2", by="偏好", decision="同意")
            self.assertEqual(set(checker._design_changes(_Issue(g.ref, g.issue, OWNER))), {"测试期望"})
            self.bad("I2", lambda: g.next(g.out([g.action("3.1")])))

    def test_cross_version_out_of_order_late_confirm_and_version_prefix_boundary(self):
        with self.subTest(kind="late_confirm_of_older_version_never_rolls_back_design_or_te_hash"):
            f = self.fixture()
            f.plan(["3.1"])
            f.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.confirm("确认开工", "3.1")
            f.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_v2 = f.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            f.add("design", "design:v3", hash="h3", design_hash="d3", te_hash="t3", missing=[])
            ask_v3 = f.add("ask", "ask:需求设计:design:v3", topic="需求设计")
            conf_v3 = f.add("confirm", "confirm:" + ask_v3["key"], refs=[ask_v3["key"]], decision="同意")
            _, base_v3, last_v3 = checker._design_state_detail(_Issue(f.ref, f.issue, OWNER))
            self.assertEqual(base_v3, {"需求设计": "d3", "测试期望": "t3"})
            self.assertEqual(last_v3["key"], conf_v3["key"])

            f.add("confirm", "confirm:" + ask_v2["key"], refs=[ask_v2["key"]], decision="同意")
            state_after_late = _Issue(f.ref, f.issue, OWNER)
            _, base_after, last_after = checker._design_state_detail(state_after_late)
            self.assertEqual(base_after, {"需求设计": "d3", "测试期望": "t3"})
            self.assertEqual(last_after["key"], conf_v3["key"])
            self.assertEqual(checker._design_changes(state_after_late), {})
            f.next(f.out([f.action("3.1")]))

            f.add("design", "design:v4", hash="h4", design_hash="d2", te_hash="t3", missing=[])
            self.assertEqual(set(checker._design_changes(_Issue(f.ref, f.issue, OWNER))), {"需求设计"})
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

            f.add("design", "design:v5", hash="h5", design_hash="d3", te_hash="t2", missing=[])
            self.assertEqual(set(checker._design_changes(_Issue(f.ref, f.issue, OWNER))), {"测试期望"})
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        with self.subTest(kind="late_legacy_te_confirm_never_rolls_back_newer_single_switch_te_hash"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.brief("2")
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", stop=True)
            f.confirm("需求设计", "2")
            f.confirm("测试期望", "2")
            f.confirm("确认开工", "3.1")
            f.add("design", "design:v2", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            ask_d2 = f.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            ask_t2 = f.add("ask", "ask:测试期望:design:v2", topic="测试期望")
            f.add("confirm", "confirm:" + ask_d2["key"], refs=[ask_d2["key"]], decision="同意")
            f.add("design", "design:v3", hash="h3", design_hash="d3", te_hash="t3", missing=[])
            ask_d3 = f.add("ask", "ask:需求设计:design:v3", topic="需求设计")
            conf_d3 = f.add("confirm", "confirm:" + ask_d3["key"], refs=[ask_d3["key"]], decision="同意")
            self.assertEqual(checker._design_state(_Issue(f.ref, f.issue, OWNER))[1], {"需求设计": "d3", "测试期望": "t3"})

            f.add("confirm", "confirm:" + ask_t2["key"], refs=[ask_t2["key"]], decision="同意")
            state_after = _Issue(f.ref, f.issue, OWNER)
            _, base_after, last_after = checker._design_state_detail(state_after)
            self.assertEqual(base_after, {"需求设计": "d3", "测试期望": "t3"})
            self.assertEqual(last_after["key"], conf_d3["key"])
            self.assertEqual(checker._design_changes(state_after), {})
            f.next(f.out([f.action("3.1")]))

            f.add("design", "design:v4", hash="h4", design_hash="d3", te_hash="t2", missing=[])
            self.assertEqual(set(checker._design_changes(_Issue(f.ref, f.issue, OWNER))), {"测试期望"})
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        with self.subTest(kind="stage2_redo_ignores_late_answer_to_pre_redo_ask"):
            f = self.fixture()
            f.plan(["2", "3.1"])
            f.brief("2", 1)
            f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.receipt("2", 1, stop=True)
            old_ask_d = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            f.add("ask", "ask:测试期望:2#1", "2", 1, topic="测试期望")
            f.plan(["2", "3.1"], n=2, redo=["2"])
            f.brief("2", 2)
            f.add("design", "design:v2", "2", 2, by="阶段", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            f.receipt("2", 2, stop=True)
            f.confirm("需求设计", "2", attempt=2)
            f.confirm("确认开工", "3.1")
            f.add("design", "design:v3", hash="h3", design_hash="d2", te_hash="t3", missing=[])
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

            f.add("confirm", "confirm:" + old_ask_d["key"], "2", 1, refs=[old_ask_d["key"]], decision="同意")
            state = _Issue(f.ref, f.issue, OWNER)
            self.assertEqual(checker._design_state(state)[1], {"需求设计": "d2", "测试期望": "t2"})
            self.assertEqual(set(checker._design_changes(state)), {"测试期望"})
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        with self.subTest(kind="design_v1_does_not_match_design_v10"):
            f = self.fixture()
            f.plan(["3.1"])
            f.add("design", "design:v1", hash="h1", design_hash="d1", te_hash="t1", missing=[])
            f.add("ask", "ask:测试期望:design:v10", topic="测试期望")
            state = _Issue(f.ref, f.issue, OWNER)
            self.assertFalse(checker._has_legacy_te_split(state, cutoff=0, design_ver="1"))
            self.assertTrue(checker._has_legacy_te_split(state, cutoff=0, design_ver="10"))


class ConfirmNodeWriteTimeAndFormalRejectContract(unittest.TestCase):
    def fixture(self):
        return Fixture(self)

    def bad(self, code, func):
        with self.assertRaises(CheckerViolation) as caught:
            func()
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception

    def _stage2_fixture(self, initial_switch):
        f = self.fixture()
        f.plan(["2", "3.1"], confirm={"需求设计": initial_switch, "合并进基线": "关"})
        f.brief("2")
        f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
        f.receipt("2", stop=True)
        return f

    def test_b1_write_time_plan_switch_matrix_aligns_confirm_design_and_i5(self):
        matrix = (
            ("开", "开", "after", "用户", True, True),
            ("开", "开", "after", "偏好", False, False),
            ("关", "关", "after", "偏好", True, True),
            ("关", "关", "after", "用户", False, True),
            ("关", "开", "after", "用户", True, True),
            ("关", "开", "after", "模拟用户", True, True),
            ("关", "开", "after", "偏好", False, False),
            ("关", "开", "before", "偏好", True, True),
            ("开", "关", "after", "偏好", True, True),
            ("开", "关", "before", "用户", True, True),
            ("开", "关", "after", "用户", False, True),
        )
        for sw1, sw2, timing, actor, expect_done, expect_i5_ok in matrix:
            with self.subTest(sw1=sw1, sw2=sw2, timing=timing, actor=actor):
                f = self._stage2_fixture(sw1)
                if timing == "after":
                    f.plan(["2", "3.1"], n=2, confirm={"需求设计": sw2, "合并进基线": "关"})
                if actor == "偏好":
                    rec = f.confirm("需求设计", "2", by="偏好")
                    cmd = ["loop", "confirm", "--issue", f.ref]
                    cwd = f.directory(role="调度")
                else:
                    ask = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
                    rec = f.add("confirm", "confirm:" + ask["key"], "2", 1, by=actor, decision="同意", refs=[ask["key"]])
                    cmd = ["loop", "record", "confirm", "--issue", f.ref]
                    cwd = f.directory(role="搭档")
                if timing == "before":
                    f.plan(["2", "3.1"], n=2, confirm={"需求设计": sw2, "合并进基线": "关"})
                f.confirm("确认开工", "3.1")
                state = _Issue(f.ref, f.issue, OWNER)
                session = state.session_for("2", 1)
                evidence = checker._completion_evidence(state, session)
                matched = checker._confirm_node(state, "需求设计", "2", 1, evidence)
                done, why = checker._unit_done(state, "2")
                _, baseline, _ = checker._design_state_detail(state)
                if expect_done:
                    self.assertIsNotNone(matched, why)
                    self.assertEqual(matched["key"], rec["key"])
                    self.assertTrue(done, why)
                    self.assertEqual(baseline, {"需求设计": "d1", "测试期望": "t1"})
                    f.next(f.out([f.action("3.1")]))
                else:
                    self.assertIsNone(matched)
                    self.assertFalse(done)
                    self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))
                    if actor == "偏好":
                        self.assertEqual(baseline, {})
                if expect_i5_ok:
                    f.write(rec, cmd, cwd)
                else:
                    self.bad("I5", lambda: f.write(rec, cmd, cwd))

        with self.subTest(kind="off_to_on_direct_user_confirm_without_ask"):
            f = self._stage2_fixture("关")
            f.plan(["2", "3.1"], n=2, confirm={"需求设计": "开", "合并进基线": "关"})
            rec = f.confirm("需求设计", "2", by="用户")
            f.confirm("确认开工", "3.1")
            state = _Issue(f.ref, f.issue, OWNER)
            evidence = checker._completion_evidence(state, state.session_for("2", 1))
            self.assertEqual(checker._confirm_node(state, "需求设计", "2", 1, evidence)["key"], rec["key"])
            self.assertTrue(checker._unit_done(state, "2")[0])
            f.next(f.out([f.action("3.1")]))

        with self.subTest(kind="mainline_merge_never_allows_preference_after_plan_switch"):
            f = self.fixture()
            f.plan(["5"], confirm={"合并主分支": "开"})
            f.brief("5")
            f.receipt("5", stop=True)
            f.plan(["5"], n=2, confirm={"合并主分支": "关"})
            rec = f.confirm("合并主分支", "5", by="偏好")
            state = _Issue(f.ref, f.issue, OWNER)
            evidence = checker._completion_evidence(state, state.session_for("5", 1))
            self.assertIsNone(checker._confirm_node(state, "合并主分支", "5", 1, evidence))
            self.bad("I5", lambda: f.write(rec, ["loop", "confirm", "--issue", f.ref], f.directory(role="调度")))

    def test_b2_formal_rejection_overrides_earlier_direct_approval_and_allows_reopen(self):
        for rejector in ("用户", "模拟用户"):
            with self.subTest(kind="single_switch_design_formal_reject", rejector=rejector):
                f = self._stage2_fixture("开")
                direct = f.confirm("需求设计", "2", by="用户")
                direct_cid = f.i
                ask = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
                ask_cid = f.i
                f.add("confirm", "confirm:" + ask["key"], "2", 1, by=rejector, decision="拒绝", refs=[ask["key"]])
                reject_cid = f.i
                f.confirm("确认开工", "3.1")

                state = _Issue(f.ref, f.issue, OWNER)
                session = state.session_for("2", 1)
                evidence = checker._completion_evidence(state, session)

                self.assertEqual(checker._confirm_node(state, "需求设计", "2", 1, evidence, direct_cid)["key"], direct["key"])
                self.assertTrue(checker._unit_done(state, "2", direct_cid)[0])
                self.assertTrue(checker._unit_done(state, "2", ask_cid)[0])

                self.assertIsNone(checker._confirm_node(state, "需求设计", "2", 1, evidence, reject_cid))
                self.assertIsNone(checker._confirm_node(state, "需求设计", "2", 1, evidence))
                done, why = checker._unit_done(state, "2")
                self.assertFalse(done)
                self.assertIn("需求设计", why)
                self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))
                f.next(f.out([f.action("2", extra={"key": f"open:{f.ref}:2#2", "attempt": 2})]))

                f.plan(["2", "3.1"], n=2, confirm={"需求设计": "关", "合并进基线": "关"})
                f.add("confirm", "confirm:自动:需求设计:2#1", "2", 1, by="偏好", decision="同意", refs=[ask["key"]])
                state_after_pref = _Issue(f.ref, f.issue, OWNER)
                self.assertIsNone(checker._confirm_node(state_after_pref, "需求设计", "2", 1, evidence))
                self.assertFalse(checker._unit_done(state_after_pref, "2")[0])

        with self.subTest(kind="legacy_dual_switch_te_formal_reject_isolated_by_node"):
            f = self._stage2_fixture("开")
            direct_d = f.confirm("需求设计", "2", by="用户")
            f.confirm("测试期望", "2", by="用户")
            both_direct_cid = f.i
            ask_t = f.add("ask", "ask:测试期望:2#1", "2", 1, topic="测试期望")
            f.add("confirm", "confirm:" + ask_t["key"], "2", 1, by="用户", decision="拒绝", refs=[ask_t["key"]])
            f.confirm("确认开工", "3.1")

            state = _Issue(f.ref, f.issue, OWNER)
            evidence = checker._completion_evidence(state, state.session_for("2", 1))
            self.assertTrue(checker._unit_done(state, "2", both_direct_cid)[0])
            self.assertEqual(checker._confirm_node(state, "需求设计", "2", 1, evidence)["key"], direct_d["key"])
            self.assertIsNone(checker._confirm_node(state, "测试期望", "2", 1, evidence))
            done, why = checker._unit_done(state, "2")
            self.assertFalse(done)
            self.assertIn("测试期望", why)
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))
            f.next(f.out([f.action("2", extra={"key": f"open:{f.ref}:2#2", "attempt": 2})]))

        with self.subTest(kind="formal_choice_negative_vs_positive_and_attempt_redo_isolation"):
            f = self._stage2_fixture("开")
            f.confirm("需求设计", "2", by="用户")
            ask = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计", options=["通过", "不通过"])
            f.add("confirm", "confirm:" + ask["key"], "2", 1, by="用户", choice="不通过", refs=[ask["key"]])
            f.confirm("确认开工", "3.1")
            state = _Issue(f.ref, f.issue, OWNER)
            evidence = checker._completion_evidence(state, state.session_for("2", 1))
            self.assertIsNone(checker._confirm_node(state, "需求设计", "2", 1, evidence))
            self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

            f.brief("2", 2)
            f.add("design", "design:v2", "2", 2, by="阶段", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            f.receipt("2", 2, stop=True)
            ask2 = f.add("ask", "ask:需求设计:2#2", "2", 2, topic="需求设计", options=["通过", "不通过"])
            ok2 = f.add("confirm", "confirm:" + ask2["key"], "2", 2, by="用户", choice="通过", refs=[ask2["key"]])
            state2 = _Issue(f.ref, f.issue, OWNER)
            ev2 = checker._completion_evidence(state2, state2.session_for("2", 2))
            self.assertEqual(checker._confirm_node(state2, "需求设计", "2", 2, ev2)["key"], ok2["key"])
            self.assertTrue(checker._unit_done(state2, "2")[0])
            f.next(f.out([f.action("3.1")]))

            g = self._stage2_fixture("开")
            g.confirm("需求设计", "2", by="用户")
            g_ask = g.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            g.add("confirm", "confirm:" + g_ask["key"], "2", 1, by="用户", decision="拒绝", refs=[g_ask["key"]])
            g.plan(["2", "3.1"], n=2, redo=["2"], confirm={"需求设计": "开", "合并进基线": "关"})
            g.brief("2", 2)
            g.add("design", "design:v2", "2", 2, by="阶段", hash="h2", design_hash="d2", te_hash="t2", missing=[])
            g.receipt("2", 2, stop=True)
            g.confirm("需求设计", "2", attempt=2, by="用户")
            g.confirm("确认开工", "3.1")
            self.assertTrue(checker._unit_done(_Issue(g.ref, g.issue, OWNER), "2")[0])
            g.next(g.out([g.action("3.1")]))

        with self.subTest(kind="ask_key_without_stage_triggers_and_foreign_asks_isolated"):
            f = self._stage2_fixture("开")
            direct = f.confirm("需求设计", "2", by="用户")
            ask_v2 = f.add("ask", "ask:需求设计:design:v2", topic="需求设计")
            f.add("confirm", "confirm:" + ask_v2["key"], by="用户", decision="拒绝", refs=[ask_v2["key"]])
            ask_10 = f.add("ask", "ask:需求设计:2#10", "2", 10, topic="需求设计")
            f.add("confirm", "confirm:" + ask_10["key"], "2", 10, by="用户", decision="拒绝", refs=[ask_10["key"]])
            state_ok = _Issue(f.ref, f.issue, OWNER)
            ev_ok = checker._completion_evidence(state_ok, state_ok.session_for("2", 1))
            self.assertEqual(checker._confirm_node(state_ok, "需求设计", "2", 1, ev_ok)["key"], direct["key"])

            ask_bare = f.add("ask", "ask:需求设计:2#1", topic="需求设计")
            f.add("confirm", "confirm:" + ask_bare["key"], by="用户", decision="拒绝", refs=[ask_bare["key"]])
            state_rej = _Issue(f.ref, f.issue, OWNER)
            ev_rej = checker._completion_evidence(state_rej, state_rej.session_for("2", 1))
            self.assertIsNone(checker._confirm_node(state_rej, "需求设计", "2", 1, ev_rej))

        with self.subTest(kind="custom_affirmative_and_neutral_choice_do_not_falsely_reject"):
            for options, picked in (
                (["同意按当前方案执行", "不通过"], "同意按当前方案执行"),
                (["暂缓讨论", "拒绝"], "暂缓讨论"),
            ):
                f = self._stage2_fixture("开")
                direct = f.confirm("需求设计", "2", by="用户")
                ask = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计", options=options)
                f.add("confirm", "confirm:" + ask["key"], "2", 1, by="用户", choice=picked, refs=[ask["key"]])
                f.confirm("确认开工", "3.1")
                state = _Issue(f.ref, f.issue, OWNER)
                ev = checker._completion_evidence(state, state.session_for("2", 1))
                matched = checker._confirm_node(state, "需求设计", "2", 1, ev)
                self.assertIsNotNone(matched, picked)
                self.assertEqual(matched["key"], direct["key"])
                self.assertTrue(checker._unit_done(state, "2")[0])
                f.next(f.out([f.action("3.1")]))

        with self.subTest(kind="multi_answer_void_recovery_and_mismatched_attempt_answer_guard"):
            f = self._stage2_fixture("开")
            f.confirm("需求设计", "2", by="用户")
            ask = f.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            first_agree = f.add("confirm", "confirm:" + ask["key"], "2", 1, by="用户", decision="同意", refs=[ask["key"]])
            f.add("confirm", "confirm:reanswer:reject", "2", 1, by="用户", decision="拒绝", refs=[ask["key"]])
            rej_cid = f.i
            state_rej = _Issue(f.ref, f.issue, OWNER)
            ev_rej = checker._completion_evidence(state_rej, state_rej.session_for("2", 1))
            self.assertIsNone(checker._confirm_node(state_rej, "需求设计", "2", 1, ev_rej))

            f.add("confirm", "confirm:foreign-attempt", "2", 2, by="用户", decision="同意", refs=[ask["key"]])
            state_foreign = _Issue(f.ref, f.issue, OWNER)
            ev_foreign = checker._completion_evidence(state_foreign, state_foreign.session_for("2", 1))
            self.assertIsNone(checker._confirm_node(state_foreign, "需求设计", "2", 1, ev_foreign))

            f.add("void", "void:reject", comment=rej_cid)
            state_voided = _Issue(f.ref, f.issue, OWNER)
            ev_voided = checker._completion_evidence(state_voided, state_voided.session_for("2", 1))
            restored = checker._confirm_node(state_voided, "需求设计", "2", 1, ev_voided)
            self.assertIsNotNone(restored)
            self.assertEqual(restored["key"], first_agree["key"])

            g = self._stage2_fixture("开")
            g.confirm("需求设计", "2", by="用户")
            g_ask = g.add("ask", "ask:需求设计:2#1", "2", 1, topic="需求设计")
            g.add("confirm", "confirm:" + g_ask["key"], "2", 1, by="用户", decision="拒绝", refs=[g_ask["key"]])
            override = g.add("confirm", "confirm:reanswer:agree", "2", 1, by="用户", decision="同意", refs=[g_ask["key"]])
            g_state = _Issue(g.ref, g.issue, OWNER)
            g_ev = checker._completion_evidence(g_state, g_state.session_for("2", 1))
            self.assertEqual(checker._confirm_node(g_state, "需求设计", "2", 1, g_ev)["key"], override["key"])

    def test_recovery_key_auto_confirm_after_receipt_question_evidence(self):
        f = self.fixture()
        f.plan(["2", "3.1"], confirm={"需求设计": "关", "合并进基线": "关"})
        f.brief("2")
        f.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
        f.receipt("2", status="待确认", after_confirm="完成", question="请确认收口", stop=True)
        f.confirm("需求设计", "2", by="偏好")
        q_ask = f.add("ask", "ask:回执提问:2#1", "2", 1, topic="回执提问", refs=["receipt:2#1"])
        q_conf = f.add("confirm", "confirm:" + q_ask["key"], "2", 1, by="用户", decision="同意", refs=[q_ask["key"]])
        ev_cid = f.i
        f.confirm("确认开工", "3.1")

        state_before = _Issue(f.ref, f.issue, OWNER)
        ev_before = checker._completion_evidence(state_before, state_before.session_for("2", 1))
        self.assertEqual(ev_before["key"], q_conf["key"])
        self.assertIsNone(checker._confirm_node(state_before, "需求设计", "2", 1, ev_before))
        self.assertFalse(checker._unit_done(state_before, "2")[0])
        self.bad("I2", lambda: f.next(f.out([f.action("3.1")])))

        recovery = f.add("confirm", f"confirm:自动:需求设计:2#1:b{ev_cid}", "2", 1, by="偏好", decision="同意")
        state_after = _Issue(f.ref, f.issue, OWNER)
        ev_after = checker._completion_evidence(state_after, state_after.session_for("2", 1))
        matched = checker._confirm_node(state_after, "需求设计", "2", 1, ev_after)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["key"], recovery["key"])
        self.assertTrue(checker._unit_done(state_after, "2")[0])
        self.assertEqual(checker._design_state(state_after)[1], {"需求设计": "d1", "测试期望": "t1"})
        f.write(recovery, ["loop", "confirm", "--issue", f.ref], f.directory(role="调度"))
        f.next(f.out([f.action("3.1")]))

        g = self.fixture()
        g.plan(["2", "3.1"], confirm={"需求设计": "关", "合并进基线": "关"})
        g.brief("2")
        g.add("design", "design:v1", "2", 1, by="阶段", hash="h1", design_hash="d1", te_hash="t1", missing=[])
        g.receipt("2", status="待确认", after_confirm="完成", question="请确认收口", stop=True)
        g_q = g.add("ask", "ask:回执提问:2#1", "2", 1, topic="回执提问", refs=["receipt:2#1"])
        g.add("confirm", "confirm:" + g_q["key"], "2", 1, by="用户", decision="同意", refs=[g_q["key"]])
        g_ev_cid = g.i
        g.plan(["2", "3.1"], n=2, confirm={"需求设计": "开", "合并进基线": "关"})
        g_rec = g.add("confirm", f"confirm:自动:需求设计:2#1:b{g_ev_cid}", "2", 1, by="偏好", decision="同意")
        g_state = _Issue(g.ref, g.issue, OWNER)
        g_ev = checker._completion_evidence(g_state, g_state.session_for("2", 1))
        self.assertIsNone(checker._confirm_node(g_state, "需求设计", "2", 1, g_ev))
        self.bad("I5", lambda: g.write(g_rec, ["loop", "confirm", "--issue", g.ref], g.directory(role="调度")))



class RepoOwnerContract(unittest.TestCase):
    def setUp(self):
        self.main = Fixture(self, owner="alice")
        self.sub = Fixture(self, "o/sub", owner="alice.smith", home=self.main.home)
        self.main.data["repos"].update(self.sub.data["repos"])
        self.config = {"repos": ["o/repo"], "repos_config": {
            " O/REPO ": {"forge": "github", "owner": " alice "},
            "O/Sub": {"forge": "gitlab", "owner": "alice.smith"},
        }}

    def test_two_logins_share_capacity_and_are_both_audited(self):
        a, b = self.main, self.sub
        a.plan(["1"])
        a.brief("1")
        record = b.plan(["1"])
        check_after_write(a.data, a.home, "alice", ["loop", "record", "plan", "--issue", b.ref],
                          b.directory(role="搭档"), {"rc": 0, "record": record}, config=self.config)
        checker.check_final_state(a.data, a.home, OWNER, config=self.config)
        out = b.out([b.action("1")], [a.wait("brief:1#1", "会话")])
        check_after_next(a.data, a.home, OWNER, None, out, config=self.config)
        with self.assertRaisesRegex(CheckerViolation, "I1"):
            check_after_next(a.data, a.home, OWNER, None, out, config=dict(self.config, max_mainline_sessions=1))
        b.issue["comments"][-1]["body"] += "tamper"
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            checker.check_final_state(a.data, a.home, "alice", config=self.config)

    def test_cross_repo_delivery_keeps_issue_login(self):
        f = self.main
        f.add("plan", "plan:v1", version=1, stages=[{"id": "3.1", "repo": self.sub.repo}, {"id": "4"}])
        f.brief("3.1")
        f.receipt("3.1", stop=True)
        f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.merged("3.1")
        f.next(f.out([f.action("4")]), config=self.config)

    def test_dict_config_sandbox_and_legacy_intake(self):
        f = Fixture(self, "o/same", owner="alice", intake=False)
        f.add("intake", "intake")
        entries = self.config["repos_config"]
        entries[" O/REPO "]["host"] = "https://GITHUB.COM:443/"
        entries["O/SAME"] = {"host": "github.com:443"}
        out = f.out(waiting=[f.wait("intake")])
        path = f.home.parent / ".loop-config.json"
        path.write_text(json.dumps(self.config))
        with self.assertRaises(CheckerViolation):
            f.next(out)
        (f.home.parent / "fake-forge.json").touch()
        f.next(out)
        path.rename(f.home / path.name)
        f.next(out)
        for key in ("owner", "fallback"):
            entries[" O/REPO "].pop("owner", None)
            self.config["owner"] = "alice" if key == "owner" else None
            check_after_next(f.data, f.home, "alice" if key == "fallback" else OWNER, None, out, config=self.config)

    def test_new_intake_checks_platform_not_reported_owner(self):
        for fields in ({}, {"owner": "Alice"}, {"owner": "alice.smith"}, {"owner": "alice"}):
            with self.subTest(fields=fields):
                f = Fixture(self, intake=False, owner="alice")
                rec = f.add("intake", "intake", **fields)
                result = {"rc": 0, "written_records": [dict(rec, issue=f.ref, comment_id=f.i, owner="alice")]}
                args = (f.data, f.home, OWNER, ["loop", "new", "--repo", f.repo], f.directory(role="搭档"), result)
                if fields.get("owner") == "alice":
                    check_after_write(*args, config=self.config)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I5"):
                        check_after_write(*args, config=self.config)
                    if fields:
                        with self.assertRaisesRegex(CheckerViolation, "I5"):
                            checker.check_final_state(f.data, f.home, OWNER, config=self.config)

    def test_new_preserves_wrapped_records_and_checks_their_author(self):
        f = self.main
        record = checker._parse_comment_record_dict(f.issue["comments"][0])
        wrapped = dict(record, issue=f.ref, comment_id=f.i, author=f.owner)
        args = (f.data, f.home, OWNER, ["loop", "new", "--repo", f.repo], f.directory(role="搭档"))
        for result in ({"records": [wrapped]}, {"records": [record], "written_records": [wrapped]}):
            check_after_write(*args, {"rc": 0, **result}, config=self.config)
            with mock.patch.dict(wrapped, author="mallory"), self.assertRaisesRegex(CheckerViolation, "I5.*作者"):
                check_after_write(*args, {"rc": 0, **result}, config=self.config)

    def test_raw_new_after_write_log_failure_uses_landed_comment_id(self):
        f = self.main
        f.remove_last_logged_record()
        f.auto_log = False
        record = f.add("intake", "intake", owner=f.owner)
        comment = f.issue["comments"][0]
        comment["url"] = f"https://fake.git/o/repo/issues/1#issuecomment-{f.i}"
        partial = dict(issue=f.ref, stage="B", exit_code=4, comment_id=f.i, landed_comment_ids=[f.i])
        self.check_raw_new(record, rc=4, **partial)
        for change in ({"comment_id": 99}, {"landed_comment_ids": [99]},
                       {"comment_id": 99, "landed_comment_ids": [99]}):
            with self.subTest(change=change), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.check_raw_new(record, rc=4, **{**partial, **change})
        with mock.patch.dict(comment, author="mallory"), self.assertRaisesRegex(CheckerViolation, "I5.*作者"):
            self.check_raw_new(record, rc=4, **partial)

    def check_raw_new(self, record, *, rc=0, **output):
        f = self.main
        if rc == 0:
            output["wakeup"] = V4CheckerContract.wakeup(self)
        result = {"rc": rc, "records": [record], "stdout": json.dumps(output), "body_changed": True}
        check_after_write(f.data, f.home, OWNER, ["loop", "new", "--repo", f.repo],
                          f.directory(role="搭档"), result, config=self.config)

    def test_raw_new_binds_identical_intakes_to_their_own_comments(self):
        first = self.main
        record = checker._parse_comment_record_dict(first.issue["comments"][0])
        first.issue["comments"][0]["url"] = "https://fake.git/o/repo/issues/1#issuecomment-1"
        self.check_raw_new(record, issue=first.ref, intake_url=first.issue["comments"][0]["url"])

        second = Fixture(self, number=2, owner=first.owner, home=first.home, intake=False)
        second.i = 2
        second.add("intake", "intake", owner=first.owner)
        first.data["repos"][first.repo]["issues"]["2"] = second.issue
        comment = second.issue["comments"][0]
        comment["url"] = "https://fake.git/o/repo/issues/2#issuecomment-3"
        self.check_raw_new(record, issue=second.ref, intake_url=comment["url"])
        for output in ({}, {"issue": first.ref, "intake_url": comment["url"]},
                       {"issue": second.ref, "intake_url": first.issue["comments"][0]["url"]}):
            with self.subTest(output=output), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.check_raw_new(record, **output)
        with mock.patch.dict(comment, author="mallory"), self.assertRaisesRegex(CheckerViolation, "I5.*作者"):
            self.check_raw_new(record, issue=second.ref, intake_url=comment["url"])
        del comment["url"], first.issue["comments"][0]["url"]
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.check_raw_new(record, issue=second.ref)

    def test_raw_new_rejects_wrong_repo_ambiguous_or_mismatched_intake(self):
        f = self.main
        record = checker._parse_comment_record_dict(f.issue["comments"][0])
        self.check_raw_new(record, issue=f.ref)
        foreign = checker._parse_comment_record_dict(self.sub.issue["comments"][0])
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.check_raw_new(foreign, issue=self.sub.ref)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.check_raw_new(dict(record, source="other"), issue=f.ref)
        f.add("intake", "intake", owner=f.owner)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.check_raw_new(record, issue=f.ref)

    def test_raw_new_requires_owner_on_platform(self):
        for fields in ({}, {"owner": "Alice"}):
            with self.subTest(fields=fields):
                f = self.main
                f.remove_last_logged_record()
                record = f.add("intake", "intake", **fields)
                with self.assertRaisesRegex(CheckerViolation, "I5.*intake.owner"):
                    self.check_raw_new(record, issue=f.ref)

    def test_wrong_author_for_write_claim_or_close(self):
        for kind in ("plan", "claim", "close"):
            with self.subTest(kind=kind):
                f = Fixture(self, self.sub.repo, owner="alice.smith")
                rec = f.add(kind, kind, by="阶段" if kind == "claim" else "搭档")
                f.issue["comments"][-1]["author"] = "alice"
                args = ["record", "plan"] if kind == "plan" else [kind]
                with self.assertRaisesRegex(CheckerViolation, "I5.*作者"):
                    check_after_write(f.data, f.home, "alice", ["loop", *args, "--issue", f.ref], f.directory(role="搭档"),
                                      {"rc": 0, "written_records": [dict(rec, issue=f.ref, comment_id=f.i)]},
                                      config=self.config)

    def test_other_forge_or_host_never_inherits_even_fallback(self):
        f = self.sub
        for entry in ({"forge": "gitlab"}, {"host": "other.example"}, {"host": "github.com:444"}):
            self.config["repos_config"]["O/Sub"] = entry
            with self.subTest(entry=entry), self.assertRaisesRegex(CheckerViolation, "I5"):
                checker.check_final_state(f.data, f.home, f.owner, config=self.config)

    def test_invalid_owners_and_ambiguous_keys(self):
        for entry in ({"o/sub": {}}, {"o/new": {"owner": " "}}, {"o/new": {"owner": 5}}):
            cfg = {"repos_config": {**self.config["repos_config"], **entry}}
            with self.subTest(entry=entry), self.assertRaisesRegex(CheckerViolation, "I5"):
                checker.check_final_state(self.main.data, self.main.home, OWNER, config=cfg)

    def test_duplicate_delivery_checks_author_without_log_author(self):
        f = self.main
        f.brief("1")
        f.receipt("1")
        f.receipt("1")
        entries = checker._write_log_entries(f.home)
        primary, duplicate = entries[-2:]
        primary.update(semantic_hash="same", pre_write_max_comment_id=2)
        duplicate.update(duplicate_delivery=True, primary_comment_id=primary["comment_id"], semantic_hash="same")

        def audit():
            check_after_write(f.data, f.home, OWNER, ["loop", "receipt", "--brief", f"{f.ref}:brief:1#1"],
                              f.directory("1"), {"rc": 0, "written_records": [primary]},
                              config=self.config, write_log_entries=entries)

        audit()
        f.issue["comments"][-1]["author"] = self.sub.owner
        with self.assertRaisesRegex(CheckerViolation, "I4"):
            audit()


class QuotaContract(unittest.TestCase):
    def setUp(self):
        self.cfg = {"max_group_mainline_sessions": 1, "max_mainline_sessions": 2,
                    "groups": {"A": ["o/a", "o/shared"], "B": ["o/b", "O/SHARED"]}}
        self.data = {"repos": {}}
        self.home = None

    def ready(self, name, number=1, stages=("1",)):
        f = Fixture(self, "o/" + name, number, home=self.home)
        self.home = f.home
        repo = self.data["repos"].setdefault(f.repo, {"issues": {}})
        repo["issues"][str(number)] = f.issue
        f.data = self.data
        f.i = 10 * sum(len(r["issues"]) for r in self.data["repos"].values())
        f.plan(stages)
        f.add("run", "run:on", state="on")
        return f

    def queued(self, f, reason="工程组 A 并发已达上限 1/1"):
        return dict(f.wait("run:on", "会话"), why=f"等名额（{reason}）", session="阶段")

    def test_full_group_skipped_without_using_global_seat_in_all_projections(self):
        a, shared, b, last = (self.ready(name) for name in ("a", "shared", "b", "last"))
        out = a.out([a.action("1"), b.action("1")],
                    [self.queued(shared), self.queued(last, "全机主线并发已达上限 2/2")])
        for refs in (None, shared.ref, {b.ref}, {shared.ref, a.ref}, {last.ref, shared.ref}):
            with self.subTest(refs=refs):
                projection = dict(out)
                for key in ("actions", "waiting"):
                    projection[key] = [item for item in out[key] if not refs or item["issue"] in refs]
                check_after_next(self.data, self.home, OWNER, refs, projection, config=self.cfg)
        with self.assertRaisesRegex(CheckerViolation, "I1"):
            shared.next(shared.out([shared.action("1")]), config=self.cfg)
        with self.assertRaisesRegex(CheckerViolation, "I1"):
            b.next(b.out(waiting=[self.queued(b)]), config=self.cfg)

    def test_filtered_ineligible_issues_do_not_reserve_seats(self):
        cfg = dict(self.cfg, max_mainline_sessions=1, max_follow_sessions=1)
        for case in ("pending", "no_intake", "closing", "no_run", "no_plan"):
            with self.subTest(case=case):
                early = Fixture(self, "o/a", intake=case != "no_intake", auto_log=case != "pending")
                if case != "no_plan":
                    early.add("plan", "plan:v1", version=1, retro=True, stages=[{"id": "1"}])
                if case != "no_run":
                    early.add("run", "run:on", state="on")
                if case == "closing":
                    early.add("close", "close:1", result="暂停")
                self.home = early.home
                target = self.ready("a", 2)
                target.data["repos"][target.repo]["issues"]["1"] = early.issue
                unit, wait = "1", self.queued(target)
                if case in {"no_run", "no_plan"}:
                    for f in (early, target):
                        f.add("follow", "follow:start", action="开始")
                    unit = "跟进"
                    wait = dict(target.wait("follow:start", "会话", unit), why="等名额", session=unit)
                target.next(target.out([target.action(unit)]), config=cfg)
                with self.assertRaisesRegex(CheckerViolation, "I1"):
                    target.next(target.out(waiting=[wait]), config=cfg)

    def test_running_shared_and_prior_plan_retain_all_buckets(self):
        active = self.ready("other")
        active.add("plan", "plan:v2", version=2, stages=[{"id": "1", "repo": "o/shared"}])
        active.brief("1")
        active.plan(["1"], n=3)
        for name in ("a", "b"):
            f = self.ready(name)
            f.next(f.out(waiting=[self.queued(f, f"工程组 {name.upper()} 并发已达上限 1/1")]), config=self.cfg)
            with self.assertRaisesRegex(CheckerViolation, "I1"):
                f.next(f.out([f.action("1")]), config=self.cfg)

    def test_ungrouped_fifo_preferences_and_independent_follow(self):
        first = self.ready("tools")
        second = self.ready("tools", 2)
        first.add("follow", "follow:1", action="开始")
        first.brief("跟进")
        second.add("follow", "follow:2", action="开始")
        follow = dict(second.wait("follow:2", "会话", "跟进"), why="等名额", session="跟进")
        (self.home / "preferences.yaml").write_text(
            "concurrency:\n  max_group_mainline_sessions: 1 # per repo\n  max_follow_sessions: 1\n")
        wait = self.queued(second, "单仓 o/tools 并发已达上限 1/1")
        second.next(second.out(waiting=[wait, follow]))
        with self.assertRaisesRegex(CheckerViolation, "I1"):
            second.next(second.out([second.action("1")], [follow]))
        second.next(second.out([second.action("1")], [follow]), config={"max_group_mainline_sessions": 2})
        with self.assertRaisesRegex(CheckerViolation, "I1"):
            first.next(first.out(waiting=[self.queued(first)]), config=self.cfg)

    def test_bad_group_limit_and_partial_scan(self):
        f = self.ready("a")
        out = f.out([f.action("1")])
        for value in (0, -1, True, "1", 3):
            with self.subTest(value=value), self.assertRaisesRegex(CheckerViolation, "I1"):
                f.next(out, config=dict(self.cfg, max_group_mainline_sessions=value))
        cfg = {"max_group_mainline_sessions": 1}
        with self.assertRaisesRegex(CheckerViolation, "B2"):
            f.next(out, config=cfg, incomplete_repos=["o/b"])
        f.next(f.out(waiting=[dict(f.wait("run:on"), why="兄弟仓（o/b）查询失败，并发名额暂不可核实")]),
               config=cfg, incomplete_repos=["o/b"])

    def test_stage_five_conflict_does_not_queue_a_ruling(self):
        for flag in (True, False):
            f = self.ready("a", 1 if flag else 2, ("5",))
            f.brief("5")
            f.receipt("5", status="卡住", mainline_conflict=flag, stop=True)
            if not flag:
                f.add("ask", "ask:主干合并冲突:5#1:o+a:12345678", "5", 1,
                      topic="主干合并冲突", refs=["receipt:5#1"])
            other = self.ready("b", 1 if flag else 2)
            other.next(other.out([other.action("1")]), config={"max_mainline_sessions": 1})
            other.add("run", "run:off", state="off")

    def test_merged_repair_queues_retest(self):
        f = self.ready("a", stages=("4",))
        f.brief("4")
        f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修")
        f.receipt("4", result="有问题", stop=True)
        fix = "3.修-B1"
        f.brief(fix, problems=["P1"])
        f.receipt(fix, fixes={"P1": "修好"}, stop=True)
        f.confirm("合并进基线", fix, by="偏好", head="sha1")
        f.merged(fix)
        other = self.ready("b")
        other.next(other.out(waiting=[dict(other.wait("run:on", "会话"), why="等名额")]),
                   config={"max_mainline_sessions": 1})


class HandoffContract(unittest.TestCase):
    def test_bare_stop_arguments_still_enforce_stale_contract(self):
        f = Fixture(self)
        f.brief("1")
        f.receipt("1")
        with self.assertRaisesRegex(CheckerViolation, "I4"):
            check_after_write(f.data, f.home, OWNER, ["stop", "--action", f"stop:{f.ref}:1#1"],
                              f.directory(role="调度"), {"rc": 3, "stdout": '{"snapshot_stale":true,"stopped":true}'})

    def test_history_rejects_review_after_receipt(self):
        f = Fixture(self)
        f.plan(["3.1"])
        f.brief("3.1")
        f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0,
              at="2026-12-05T10:00:01Z", **{"pass": True})
        f.receipt("3.1")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            checker.check_final_state(f.data, f.home, OWNER)

    def test_review_order_and_timezone_on_platform(self):
        start = "2026-12-05T10:00:00Z"
        end = "2026-12-05T10:01:00Z"
        for first, second, extra, accepted in (
            (start, "2026-12-05T18:00:30+08:00", {}, True), (end, end, {}, True),
            (end, start, {}, False), (start[:-1], end, {}, False),
            ("2026-12-05T09:59:59Z", start, {}, False),
            (start, "2026-12-05T10:01:01Z", {}, False), (start, end, {"completed_at": start}, False),
        ):
            with self.subTest(first=first, second=second, extra=extra):
                f = Fixture(self)
                f.plan(["3.1"])
                f.brief("3.1")
                one = f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=1, at=first,
                            **{"pass": False}, **extra)
                two = f.add("review", "review:3.1#1-r2", "3.1", 1, round=2, blocking=0, at=second, **{"pass": True})
                receipt = f.receipt("3.1", at=end)
                if accepted:
                    R5Contract.batch(self, f, "3.1", [one, two], receipt)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I3"):
                        R5Contract.batch(self, f, "3.1", [one, two], receipt)

    def test_review_timestamps_before_interrupted_receipt(self):
        start = "2026-12-05T10:00:00Z"
        later = "2026-12-05T10:01:00Z"
        for rc in (3, 4):
            for prior, stamp, extra, accepted in (
                (None, start, {}, True), (start, later, {}, True),
                (None, start[:-1], {}, False), (None, "2026-12-05T09:59:59Z", {}, False),
                (None, start, {"completed_at": start}, False), (later, start, {}, False),
            ):
                with self.subTest(rc=rc, prior=prior, stamp=stamp, extra=extra):
                    f = Fixture(self)
                    f.plan(["3.1"])
                    f.brief("3.1")
                    if prior:
                        f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=1,
                              at=prior, **{"pass": False})
                    n = 2 if prior else 1
                    r = f.add("review", f"review:3.1#1-r{n}", "3.1", 1, round=n, blocking=0,
                              at=stamp, **{"pass": True}, **extra)
                    cmd = ["loop", "receipt", "--brief", f"{f.ref}:brief:3.1#1"]
                    result = {"rc": rc, "written_records": [dict(r, issue=f.ref, comment_id=f.i)]}
                    if accepted:
                        check_after_write(f.data, f.home, OWNER, cmd, f.directory("3.1"), result)
                    else:
                        with self.assertRaisesRegex(CheckerViolation, "I3"):
                            check_after_write(f.data, f.home, OWNER, cmd, f.directory("3.1"), result)

    def test_log_recovery_checks_review_times_but_keeps_old_evidence(self):
        start = "2026-12-05T10:00:00Z"
        for stamp, extra in ((start, {}), ("2026-12-05T10:00:01Z", {}), (start, {"completed_at": start})):
            with self.subTest(stamp=stamp, extra=extra):
                f = Fixture(self)
                f.plan(["3.1"])
                f.brief("3.1")
                f.add("review", "review:3.1#1-r1", "3.1", 1, round=1, blocking=0,
                      at=stamp, **{"pass": True}, **extra)
                rec = f.receipt("3.1", at=start, checks=[{"id": "C1", "ok": True, "evidence": "1. TODO"}])
                entry = f.log_entry(f.issue["comments"][-1], rec)
                cmd = ["loop", "receipt", "--brief", f"{f.ref}:brief:3.1#1"]
                result = {"rc": 0, "written_records": [], "log_delta": [entry]}
                if stamp == start and not extra:
                    check_after_write(f.data, f.home, OWNER, cmd, f.directory("3.1"), result)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I3"):
                        check_after_write(f.data, f.home, OWNER, cmd, f.directory("3.1"), result)

    def test_handoff_json_requires_consistent_signals(self):
        for kind in ("receipt", "ruling"):
            for late in (True, False):
                with self.subTest(kind=kind, late=late):
                    f = Fixture(self)
                    f.plan(["1"])
                    f.brief("1")
                    unit = "1"
                    if kind == "ruling":
                        f.receipt("1", status="卡住", stop=True)
                        unit = "裁决:receipt:1#1"
                        f.brief(unit)
                    if late:
                        f.issue["state"] = "closed"
                    rec = R5PatchContract.deliver(self, f, unit, kind, late=late)
                    cmd = ["loop", kind, "--brief", f"{f.ref}:brief:{unit}#1", "--json"]
                    wakeup = V4CheckerContract.wakeup(self)
                    wakeup["scheduler"]["needed"] = not late
                    payload = {"late": late, "wakeup": wakeup, "wakeup_warning": "提醒失败"}
                    def write(body):
                        f.write(rec, cmd, f.directory(unit), {"stdout": json.dumps(body)})
                    write(payload)
                    for bad in (None, dict(wakeup, scheduler=dict(wakeup["scheduler"], needed=late)),
                                dict(wakeup, patrol=dict(wakeup["patrol"], needed=True)),
                                dict(wakeup, scheduler=dict(wakeup["scheduler"], model="wrong"))):
                        with self.assertRaisesRegex(CheckerViolation, "I5.*wakeup"):
                            write(dict(payload, wakeup=bad))

    def test_live_evidence_and_log_only_recovery(self):
        for unit in ("1", "4", "5"):
            for evidence in ("", "- [ ] **待补充**\n2. > TODO\n+ ...", "- TODO\n- 实测通过"):
                with self.subTest(unit=unit, evidence=evidence):
                    f = Fixture(self)
                    f.plan([unit])
                    f.brief(unit)
                    children, fields = [], {}
                    if unit == "4":
                        children.append(f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修"))
                        fields["result"] = "有问题"
                    rec = f.receipt(unit, checks=[{"id": "C1", "ok": True, "evidence": evidence}], **fields)
                    if "实测" in evidence:
                        R5Contract.batch(self, f, unit, children, rec)
                        continue
                    with self.assertRaisesRegex(CheckerViolation, "RECEIPT"):
                        R5Contract.batch(self, f, unit, children, rec)
                    if unit != "4":
                        checker.check_final_state(f.data, f.home, OWNER)
                        entry = f.log_entry(f.issue["comments"][-1], rec)
                        check_after_write(f.data, f.home, OWNER, ["loop", "receipt", "--brief", f"{f.ref}:brief:{unit}#1"],
                                          f.directory(unit), {"rc": 0, "written_records": [], "log_delta": [entry]})

    def test_stale_stop_requires_retry_without_mutation_or_existing_stop(self):
        f = Fixture(self)
        f.plan(["1"])
        f.brief("1")
        f.receipt("1")
        cmd = ["loop", "stop", "--action", f"stop:{f.ref}:1#1"]
        payload = dict(snapshot_stale=True, retryable=True, stopped=False, host_verified=False, authority_revoked=False)
        def audit(body, rc=3, **changes):
            check_after_write(f.data, f.home, OWNER, cmd, f.directory(role="调度"),
                              {"rc": rc, "stdout": json.dumps(body), **changes})
        audit(payload)
        for key in ("retryable", "stopped", "authority_revoked", "host_verified"):
            with self.subTest(key=key), self.assertRaisesRegex(CheckerViolation, "I4"):
                audit(dict(payload, **{key: not payload[key]}))
        for rc in (0, 1, 4):
            with self.assertRaisesRegex(CheckerViolation, "I4"):
                audit(payload, rc)
        with self.assertRaisesRegex(CheckerViolation, "I4"):
            audit(payload, log_delta=[{"issue": f.ref}])
        existing = dict(snapshot_stale=True, status="已存在", stopped=True, authority_revoked=True,
                        host_verified=False, key="stopped:brief:1#1")
        with self.assertRaisesRegex(CheckerViolation, "I4"):
            audit(existing, 0)
        f.stopped("1")
        audit(existing, 0)


class RepoTracksContract(unittest.TestCase):
    BASE = "loop/o+repo-1-main"
    START, STAGE, TEST, MERGE, SYNC = (c * 40 for c in "abcde")
    BINDING = dict(track="app", base_branch="dev/a", test_branch="qa", release_branch="stable")
    SPEC = dict(base="dev/*", default_base="dev/a", test=["qa", "test"], release="stable")

    def seed(self, *, mixed=False, done=True, stages=("3.1", "4")):
        f = Fixture(self, intake=False)
        repos = [f.repo, "o/aux", "o/null", "o/plain"] if mixed else [f.repo]
        f.add("intake", "intake", owner=OWNER, repos=repos)
        self.entries = {r: {"tracks": {"app": dict(self.SPEC)}, "default_track": "app"}
                        for r in repos if r != "o/plain"}
        self.cfg = {"repos_config": self.entries}
        self.tracks = {r: dict(self.BINDING) for r in self.entries}
        if mixed:
            self.tracks["o/null"]["test_branch"] = None
            for repo in repos[1:]:
                f.data["repos"][repo] = {"branch_heads": {"qa": self.TEST, "dev/a": self.START}}
        self.project = f.data["repos"][f.repo]
        self.heads = {"main": "0" * 40, "dev/a": self.START, "stable": self.START, "qa": self.TEST}
        self.graph = {self.STAGE: [self.START], self.TEST: [self.START]}
        self.project.update(branch_heads=self.heads, ancestry=self.graph, default_branch="main")
        self.plan(f, stages=stages, version=1)
        if done:
            self.deliver(f)
        return f

    def plan(self, f, stages=("3.1", "4"), version=2):
        return f.add("plan", f"plan:v{version}", version=version, mainline_merge=True,
                     stages=[{"id": s} for s in stages], repo_tracks=self.tracks)

    def deliver(self, f, *, brief=True):
        if brief:
            f.brief("3.1")
        f.receipt("3.1", stop=True)
        f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.merged("3.1")
        f.issue["merged_prs"]["3.1#1"].update(landed_sha=self.STAGE, baseline_tip_sha=self.STAGE)
        self.heads[self.BASE] = self.STAGE

    def write(self, f, args, *, role="搭档", cwd=None, rc=0, **result):
        check_after_write(f.data, f.home, OWNER, ["loop", *args], cwd or f.directory(role=role),
                          dict(rc=rc, **result), "tracks", config=self.cfg)

    def final(self, f):
        checker.check_final_state(f.data, f.home, OWNER, config=self.cfg, require_mainline_evidence=True)

    def replan(self, f):
        self.tracks[f.repo]["base_branch"] = "dev/b"
        self.write(f, ["record", "plan", "--issue", f.ref], record=self.plan(f))

    def test_P292_5_planning_can_change_start_and_locked_track_can_change_test(self):
        f = self.seed(done=False, stages=("1", "2"))
        for unit in ("1", "2"):
            f.brief(unit)
            f.receipt(unit, stop=True)
        self.replan(f)
        self.final(f)
        f = self.seed()
        self.tracks[f.repo]["test_branch"] = "test"
        self.write(f, ["record", "plan", "--issue", f.ref], record=self.plan(f))

    def test_N292_1_bad_config_and_binding(self):
        for changes in ({"default_track": "missing"}, {"tracks": {}},
                        {"tracks": {"app": self.SPEC, "APP": self.SPEC}},
                        *({"tracks": {"app": dict(self.SPEC, **fields)}} for fields in
                          ({"base": "**"}, {"base": "loo?/x"}, {"release": "x["},
                           {"default_test": "stable"}, {"other": "dev/a"}))):
            f = self.seed()
            self.entries[f.repo].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(CheckerViolation, "PLAN"):
                self.final(f)
        for bad in ({"track": "unknown"}, {"base_branch": "dev/*"}, {"release_branch": "main"},
                    {"test_branch": "loopwork/x"}, {"test_branch": "stable"}, {"base_branch": "dev/a/b"},
                    {"extra": 1}, "missing", "foreign", "unconfigured", "duplicate", "omitted"):
            f = self.seed(done=False)
            if bad == "missing":
                del self.tracks[f.repo]["test_branch"]
            elif bad in ("foreign", "duplicate"):
                self.tracks["o/x" if bad == "foreign" else f.repo.upper()] = self.BINDING
            elif bad == "unconfigured":
                self.entries.clear()
            elif bad == "omitted":
                self.tracks.clear()
            else:
                self.tracks[f.repo].update(bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(CheckerViolation, "PLAN"):
                self.write(f, ["record", "plan", "--issue", f.ref], record=self.plan(f))

    def test_N292_2_lock_only_after_delivery_repair_anchor_or_remote(self):
        for lock in ("3.1", "3.修-B1", "anchor", "remote", "ref"):
            f = self.seed(done=False)
            if lock == "anchor":
                f.issue["baseline_anchors"] = {f.repo: self.START}
            elif lock == "remote":
                self.heads[self.BASE] = self.START
            elif lock == "ref":
                f.add("brief", "brief:2#1", "2", 1, refs=[f"baseline-anchor:{f.repo}:{self.START}"])
            else:
                f.brief(lock)
            with self.subTest(lock=lock), self.assertRaisesRegex(CheckerViolation, "I3"):
                self.replan(f)

    def merged_row(self, f):
        self.heads["qa"] = self.MERGE
        self.graph[self.MERGE] = [self.TEST, self.STAGE]
        return dict(repo=f.repo, status="merged", test_branch="qa", source_sha=self.STAGE, merge_sha=self.MERGE)

    def to_test(self, f, rows, *options, **kwargs):
        self.write(f, ["merge", "--to-test", "--issue", f.ref, *options],
                   stdout=json.dumps(dict(issue=f.ref, source_branch=self.BASE, results=rows)), **kwargs)

    def test_P292_1_N292_3_cut_merge_before_verification_and_land(self):
        f = self.seed(done=False)
        brief = f.brief("3.1")
        args = ["brief", "--action", f"open:{f.ref}:3.1#1"]
        self.heads[self.BASE] = self.heads["main"]
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, args, role="调度", record=brief)
        self.heads[self.BASE] = self.START
        self.write(f, args, role="调度", record=brief)
        self.deliver(f, brief=False)
        row = self.merged_row(f)
        self.to_test(f, [row], role="调度")
        del row["merge_sha"]
        self.to_test(f, [dict(row, status="already_up_to_date")])
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        self.landing(f)
        self.final(f)

    def test_P292_2_P292_4_scope_roles_and_idempotence(self):
        f = self.seed(mixed=True)
        row = self.merged_row(f)
        skip = dict(repo="o/aux", test_branch="qa", status="skipped_no_baseline")
        self.to_test(f, [row, skip])
        self.to_test(f, [skip], "--repo", "O/AUX", role="调度")
        root = f.home.parent / "checkout"
        (root / ".git").mkdir(parents=True)
        self.cfg.update(_repos_source="explicit", repos=[f.repo], repo_dirs={f.repo: str(root)})
        self.to_test(f, [row], "--repo", f.repo, cwd=root)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [skip], "--repo", f.repo)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [dict(skip, repo=f.repo)], "--repo", f.repo)

    def test_P292_4_N292_4_notes_preview_and_write(self):
        f = self.seed()
        external = f.home.parent
        for cwd in (f.directory(role="调度"), f.directory(role="巡检"), f.directory("3.1"), external):
            self.write(f, ["retro", "notes", "--resolve-id", "n1"], cwd=cwd)
        for args in (["--apply"], ["--add=note"], ["--pending-issue", f.ref], ["--set-watermark", "x=10"]):
            self.write(f, ["retro", "notes", *args], cwd=external)
            self.write(f, ["retro", "notes", *args])
            for cwd in (f.directory(role="调度"), f.directory("3.1"), f.directory(role="巡检")):
                with self.subTest(args=args, cwd=cwd), self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.write(f, ["retro", "notes", *args], cwd=cwd)

    def test_N292_4_merge_roles_and_exclusive_flags(self):
        f = self.seed()
        row = self.merged_row(f)
        for cwd in (f.directory(role="巡检"), f.directory("3.1"), f.home.parent):
            with self.assertRaisesRegex(CheckerViolation, "I5"):
                self.to_test(f, [row], cwd=cwd)
        for options in (["--mainline"], ["--action", "a"], ["--pr=1"], ["--update-branch"],
                        ["--merge-method", "merge"]):
            with self.subTest(options=options), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.to_test(f, [row], *options, role="调度")

    def test_N292_5_readiness_reconciliation_and_direction(self):
        for fault in ("delivery", "repair", "ledger", "digest", "wrong", "parents", "missing", "extra"):
            f = self.seed(done=fault != "delivery")
            row = self.merged_row(f)
            if fault == "delivery":
                f.brief("3.1")
                self.heads[self.BASE] = self.STAGE
            elif fault == "repair":
                f.brief("3.修-B1")
            elif fault == "ledger":
                f.reconcile_patrol()
            elif fault == "digest":
                f.issue["comments"][0]["body"] += " "
            elif fault == "wrong":
                row["test_branch"] = "stable"
            elif fault == "parents":
                self.graph[self.MERGE].reverse()
            with self.subTest(fault=fault), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.to_test(f, [] if fault == "missing" else [row, row] if fault == "extra" else [row])
        for side in ({"log_delta": [{}]}, {"body_changed": True}, {"written_records": [{"key": "x"}]}):
            with self.assertRaisesRegex(CheckerViolation, "I5"):
                self.to_test(f, [row], **side)

    def test_N292_5_test_side_parent_and_retained_landed_baseline(self):
        f = self.seed()
        side, work = "8" * 40, "9" * 40
        self.heads["qa"] = self.MERGE
        self.graph[self.MERGE] = [self.TEST, side]
        self.heads["loopwork/o+repo-1-3.1-r1"] = work
        self.graph[work] = [self.STAGE, side]
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.final(f)
        self.graph[work] = [self.STAGE, self.START]
        self.final(f)
        self.heads[self.BASE] = self.SYNC
        self.graph[self.SYNC] = [self.STAGE, self.TEST]
        self.heads["stable"] = "7" * 40
        self.graph[self.heads["stable"]] = [self.START, self.SYNC]
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.final(f)

    def test_P292_1_shared_test_branch_and_deleted_squash_source(self):
        f = self.seed(stages=("3.1",))
        self.merged_row(f)
        work = "loopwork/o+repo-1-3.1-r1"
        self.heads[work] = self.STAGE
        other = "8" * 40
        self.heads["loop/o+repo-2-main"] = self.heads["loopwork/o+repo-2-3.1-r1"] = other
        self.graph[other] = [self.START]
        self.graph[self.SYNC] = [self.MERGE, other]
        self.heads["qa"] = self.SYNC
        with self.subTest("shared"):
            self.final(f)
        for branch in ("loop/o+repo-2-main", "loopwork/o+repo-2-3.1-r1"):
            with mock.patch.dict(self.heads, {branch: self.TEST}), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.final(f)
        self.heads["qa"] = self.MERGE
        raw = self.landing(f, deleted=True)
        self.heads["stable"] = raw["prs"][0]["landed_sha"]
        self.graph[self.heads["stable"]] = [self.START]
        with self.subTest("squash"):
            self.final(f)
        self.heads[work] = self.TEST
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.final(f)

    def test_N292_5_prior_test_side_enters_baseline_directly_or_via_work(self):
        f = self.seed()
        f.issue["prs"]["3.1#1"]["ci"] = "pass"
        args = ["merge", "--action", f"merge:{f.ref}:3.1#1"]
        side, work = "8" * 40, "9" * 40
        branch = "loopwork/o+repo-1-3.1-r1"
        self.heads[branch] = self.STAGE
        self.heads["qa"] = self.MERGE
        self.graph[self.MERGE] = [self.TEST, side]
        before = {f.repo: self.heads.copy()}
        self.graph[work] = [self.STAGE, side]
        self.heads[self.BASE] = self.SYNC
        self.graph[self.SYNC] = [self.STAGE, self.START]
        self.write(f, args, role="调度", merged=True, pre_branch_heads=before)
        for parent in (side, work):
            self.graph[self.SYNC] = [self.STAGE, parent]
            if parent == work:
                self.heads[branch] = work
            with self.subTest(parent=parent), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, args, role="调度", merged=True, pre_branch_heads=before)

    def test_P292_4_N292_4_rejected_identity_flags_still_require_zero_writes(self):
        f = self.seed()
        args = ["merge", "--to-test", "--issue", f.ref]
        before = {f.repo: self.heads.copy()}
        for rc in (1, 2):
            for flag in ("--cwd=/tmp", "--author=x", "--by=x"):
                with self.subTest(rc=rc, flag=flag):
                    self.write(f, [*args, flag], rc=rc, stdout="", pre_branch_heads=before)
            for side in (dict(log_delta=[{}]), dict(body_changed=True), dict(git_changed=True),
                         dict(pre_prs={}, post_prs={"new": {}}),
                         dict(pre_branch_heads={f.repo: dict(self.heads, qa=self.START)})):
                with self.subTest(rc=rc, side=side), self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.write(f, [*args, "--cwd", "/tmp"], rc=rc, **side)
        row = self.merged_row(f)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.to_test(f, [row], "--cwd=/tmp")

    def test_N292_4_execution_payload_cannot_claim_preflight_rejection(self):
        f = self.seed()
        args = ["merge", "--to-test", "--issue", f.ref]
        missing = dict(status="拒绝", error="测试分支预合入冲突", test_branch="stable",
                       completed_repos=[], conflict_files=["a.py"])
        wrong_rc = dict(failed_repo=f.repo, test_branch="qa", completed_repos=[])
        for rc, payload in ((1, missing), (2, wrong_rc), (1, {"conflict_files": []}), (2, {"test_branch": "qa"})):
            for observation in (dict(stdout=json.dumps(payload)), dict(result=payload), payload):
                with self.subTest(rc=rc, observation=observation), self.assertRaisesRegex(CheckerViolation, "I5"):
                    self.write(f, args, rc=rc, **observation)
        f = self.seed(done=False)
        f.brief("3.1")
        for rc, payload in ((1, missing), (2, wrong_rc)):
            with self.subTest(rc=rc), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, [*args, "--cwd=/tmp", "--mainline"], role="巡检", rc=rc, stdout=json.dumps(payload))

    def test_P292_1_N292_4_conflict_after_concurrent_push_is_an_execution(self):
        f = self.seed()
        args = ["merge", "--to-test", "--issue", f.ref]
        before = {f.repo: self.heads.copy()}
        self.heads["qa"] = self.SYNC
        self.graph[self.SYNC] = [self.TEST]
        conflict = dict(status="拒绝", error="测试分支预合入冲突", failed_repo=f.repo,
                        test_branch="qa", completed_repos=[], conflict_files=["a.py"])
        self.write(f, args, rc=1, stdout=json.dumps(conflict), pre_branch_heads=before)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, [*args, "--cwd=/tmp"], rc=1, result=conflict)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, role="巡检", rc=1, result=conflict)
        self.graph[self.SYNC].append(self.STAGE)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, args, rc=1, result=conflict, pre_branch_heads=before)

    def test_P292_4_preflight_rejection_and_network_failure(self):
        f = self.seed()
        args = ["merge", "--to-test", "--issue", f.ref]
        for rc, flags in ((2, ["--bad-flag"]), (3, [])):
            self.write(f, [*args, *flags], rc=rc, stdout="", stderr="ERROR")
            with self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, rc=rc, stdout="", log_delta=[{"issue": f.ref}])
            with self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, rc=rc, stdout="", pre_branch_heads={f.repo: dict(self.heads, qa=self.START)})
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, rc=3, result={"failed_repo": f.repo, "completed_repos": []})
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, rc=3, stdout="", role="巡检")

    def test_P292_2_N292_3_targeted_repair_does_not_cut_other_baselines(self):
        f = self.seed(mixed=True, done=False, stages=("4",))
        fix = f.add("brief", "brief:3.修-B1#1", "3.修-B1", 1, session="修复", repos=[f.repo], repo=f.repo)
        self.heads[self.BASE] = self.START
        self.write(f, ["brief", "--action", f"open:{f.ref}:3.修-B1#1"], role="调度", record=fix)
        self.plan(f)
        self.heads[self.BASE] = self.STAGE
        f.data["repos"]["o/null"]["branch_heads"][self.BASE] = self.START
        aux = f.data["repos"]["o/aux"]["branch_heads"]
        aux[self.BASE] = "0" * 40
        brief = f.brief("3.1")
        args = ["brief", "--action", f"open:{f.ref}:3.1#1"]
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, args, role="调度", record=brief)
        aux[self.BASE] = self.START
        self.write(f, args, role="调度", record=brief)

    def test_P292_5_N292_2_config_changes_do_not_rewrite_history_or_remove_anchor(self):
        f = self.seed(done=False)
        f.remove_last_logged_record()
        f.plan(["1"])
        self.replan(f)
        self.final(f)
        self.entries[f.repo].update(tracks={"next": self.SPEC}, default_track="next")
        self.tracks[f.repo]["track"] = "next"
        self.write(f, ["record", "plan", "--issue", f.ref], record=self.plan(f, version=3))
        self.final(f)
        self.entries.clear()
        (f.home / "state").mkdir()
        anchor = {"baseline_branch": self.BASE, "anchor_sha": self.START}
        (f.home / "state" / "baseline-anchors.json").write_text(
            json.dumps({"anchors": {f.ref: {f.repo: anchor}}}), encoding="utf-8")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f, ["record", "plan", "--issue", f.ref], record=f.plan(["3.1"], n=4))

    def test_P292_3_N292_6_platform_default_and_deleted_head_fallback(self):
        for nested in (False, True):
            f = self.seed(done=False)
            f.remove_last_logged_record()
            self.entries.clear()
            f.add("plan", "plan:v1", version=1, mainline_merge=True, stages=[{"id": "3.1"}])
            self.deliver(f)
            raw = self.landing(f, deleted=True, target="trunk" if nested else "main")
            landed = raw["prs"][0]["landed_sha"]
            self.heads.clear()
            default = self.project.setdefault("mainline", {}) if nested else self.project
            default.update(default_branch=raw["default_branch"], default_branch_head=landed)
            self.graph[landed] = [self.START, self.SYNC]
            self.final(f)
            del self.project["branch_heads"]
            self.final(f)
            self.graph[self.SYNC] = [self.STAGE, self.TEST]
            with self.assertRaisesRegex(CheckerViolation, "I2"):
                self.final(f)

    def test_P292_1_N292_5_retry_after_test_branch_advanced(self):
        f = self.seed()
        before = {f.repo: self.heads.copy()}
        row = self.merged_row(f)
        concurrent = "9" * 40
        self.graph[concurrent] = [self.TEST]
        self.graph[self.MERGE] = [concurrent, self.STAGE]
        self.to_test(f, [row], pre_branch_heads=before)
        current = dict(row, status="already_up_to_date")
        del current["merge_sha"]
        self.to_test(f, [current], pre_branch_heads=before)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [current], pre_branch_heads={f.repo: dict(before[f.repo], qa="8" * 40)})
        for parents in ([self.START], [self.START, self.TEST], [concurrent], [self.TEST, self.STAGE]):
            self.graph[concurrent] = parents
            with self.subTest(parents=parents), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.to_test(f, [row], pre_branch_heads=before)

    def test_P292_2_partial_push_then_conflict_on_retry(self):
        f = self.seed(mixed=True)
        aux = f.data["repos"]["o/aux"]
        aux["branch_heads"][self.BASE] = self.STAGE
        before = {f.repo: self.heads.copy(), "o/aux": aux["branch_heads"].copy()}
        self.merged_row(f)
        args = ["merge", "--to-test", "--issue", f.ref, "--json"]
        failure = dict(issue=f.ref, stage="B", exit_code=4, status="部分提交失败",
                       completed_repos=[f.repo], failed_repo="o/aux", test_branch="qa",
                       conflict_files=["f.txt"], recovery="loop " + " ".join(args))
        self.write(f, args, rc=4, stdout=json.dumps(failure), pre_branch_heads=before)
        aux["branch_heads"]["qa"] = "9" * 40
        aux["ancestry"] = {"9" * 40: [self.TEST]}
        self.write(f, args, rc=4, stdout=json.dumps(failure), pre_branch_heads=before)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, rc=4, result=dict(failure, completed_repos=[], push_unverified=True))

    def test_P292_2_N292_5_test_branch_advances_until_retries_exhausted(self):
        for rc in (3, 4):
            f = self.seed(mixed=rc == 4)
            failed = "o/aux" if rc == 4 else f.repo
            project = f.data["repos"][failed]
            heads = project["branch_heads"]
            heads[self.BASE] = self.STAGE
            before = {f.repo: self.heads.copy(), failed: heads.copy()}
            if rc == 4:
                self.merged_row(f)
            graph = project.setdefault("ancestry", {})
            for c in "789":
                graph[c * 40] = [heads["qa"]]
                heads["qa"] = c * 40
            args = ["merge", "--to-test", "--issue", f.ref, "--json"]
            failure = dict(issue=f.ref, stage="B", failed_repo=failed, test_branch="qa",
                           completed_repos=[f.repo] if rc == 4 else [], conflict_files=[],
                           error="测试分支持续并发更新，请重试", recovery="loop " + " ".join(args))
            with self.subTest(rc=rc):
                self.write(f, args, rc=rc, result=failure, pre_branch_heads=before)
            for parents in ([self.START], [self.TEST, self.STAGE]):
                with mock.patch.dict(graph, {heads["qa"]: parents}), self.assertRaisesRegex(CheckerViolation, "I2"):
                    self.write(f, args, rc=rc, result=failure, pre_branch_heads=before)
            with self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, rc=4 if rc == 3 else 3, result=failure, pre_branch_heads=before)

    def test_N292_6_release_merge_cannot_prove_its_own_sync_origin(self):
        f = self.seed(stages=("3.1",))
        raw = self.landing(f, deleted=True)
        landed = raw["prs"][0]["landed_sha"]
        self.heads["stable"] = landed
        self.graph[landed] = ["9" * 40, self.SYNC]
        self.graph[self.SYNC] = [self.STAGE, "9" * 40]
        self.final(f)
        for second in (self.TEST, "8" * 40, landed):
            self.graph[self.SYNC] = [self.STAGE, second]
            with self.subTest(second=second), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.final(f)

    def test_N292_5_failure_stages(self):
        f = self.seed(mixed=True)
        args = ["merge", "--to-test", "--issue", f.ref]
        failure = dict(failed_repo=f.repo, completed_repos=[], test_branch="qa", conflict_files=[])
        self.write(f, args, rc=1, result=dict(failure, status="拒绝"))
        retry = dict(failure, issue=f.ref, stage="B", recovery=f"loop merge --to-test --issue {f.ref} --json")
        self.write(f, args, rc=3, result=dict(retry, status="待重试"))
        uncertain = dict(retry, error="测试分支已推送，远端回读失败")
        self.write(f, [*args, "--repo", f.repo], rc=4, result=dict(uncertain, recovery=retry["recovery"] + " --repo " + f.repo))
        self.merged_row(f)
        f.data["repos"]["o/aux"]["branch_heads"][self.BASE] = self.START
        partial = dict(retry, failed_repo="o/aux", completed_repos=[f.repo])
        self.write(f, args, rc=4, result=partial)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, rc=3, result=dict(retry, conflict_files=["a.py"]))
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, args, rc=3, result=dict(retry, recovery="loop merge --to-test --issue o/x#2 --json"))
        for rc, bad in ((1, partial), (3, partial), (3, uncertain), (4, retry), (3, dict(retry, exit_code=4))):
            with self.subTest(rc=rc, bad=bad), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, args, rc=rc, result=bad)

    def test_N292_5_reverse_test_history_and_forward_exemptions(self):
        for branch in (self.BASE, "loopwork/o+repo-1-3.1-r1"):
            f = self.seed()
            self.merged_row(f)
            self.heads[branch] = self.SYNC
            self.graph[self.SYNC] = [self.STAGE, self.START]
            self.final(f)
            for parent in (self.TEST, self.MERGE):
                self.graph[self.SYNC] = [self.STAGE, parent]
                with self.subTest(branch=branch, parent=parent), self.assertRaisesRegex(CheckerViolation, "I2"):
                    self.final(f)

    def test_N292_5_branch_delta_integrity_and_effective_repair(self):
        f = self.seed()
        before = {f.repo: self.heads.copy()}
        row = self.merged_row(f)
        self.to_test(f, [row], pre_branch_heads=before)
        with mock.patch.dict(self.heads, stable="9" * 40), self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [row], pre_branch_heads=before)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["merge", "--to-test", "--issue", f.ref], rc=1, pre_branch_heads=before)
        self.project["baselines"] = {self.BASE: {"commits": [{"sha": "9" * 40, "via_pr": False}]}}
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [row])
        del self.project["baselines"]
        f.brief("3.修-B1")
        f.add("plan", "plan:v2", version=2, stages=[{"id": "3.1"}, {"id": "4"}],
              redo=["4"], repo_tracks=self.tracks)
        self.to_test(f, [row])

    def test_N292_5_unanchored_auxiliary_and_false_idempotence(self):
        f = self.seed(mixed=True)
        aux = f.data["repos"]["o/aux"]
        aux["branch_heads"][self.BASE] = self.STAGE
        aux["branch_heads"]["qa"] = self.MERGE
        aux["ancestry"] = {self.MERGE: [self.TEST, self.STAGE]}
        row = dict(repo="o/aux", test_branch="qa", status="already_up_to_date", source_sha=self.STAGE)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [row], "--repo", "o/aux")
        f.issue["baseline_anchors"] = {"o/aux": self.START}
        self.to_test(f, [row], "--repo", "o/aux")
        aux["ancestry"].clear()
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.to_test(f, [row], "--repo", "o/aux")

    def test_P292_3_N292_6_multihop_and_latest_authorization(self):
        f = self.seed(stages=("3.1",))
        raw = self.landing(f, deleted=True)
        self.heads["stable"] = "9" * 40
        self.graph[self.SYNC] = ["8" * 40, self.START]
        self.graph["8" * 40] = [self.STAGE, self.heads["stable"]]
        self.final(f)
        f.remove_last_logged_record()
        key = "ask:合并主分支:mainline:p1:r2"
        f.add("ask", key, topic="合并主分支", options=[],
              targets={f.repo: dict(base_branch="stable", head=self.STAGE)})
        f.add("confirm", "confirm:" + key, refs=[key], decision="同意")
        raw["prs"][0]["after_comment_id"] = f.i
        f.add("close", "close:1", result="完成")
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.final(f)

    def test_N292_6_ask_and_confirm_must_name_release_branch(self):
        for kind in ("ask", "confirm"):
            f = self.seed(stages=("3.1",))
            key = "ask:合并主分支:mainline:p1:r1"
            if kind == "confirm":
                f.add("ask", key, topic="合并主分支", options=[],
                      targets={f.repo: dict(base_branch="stable", head=self.STAGE)})
                key = "confirm:" + key
            f.add(kind, key, options=[], targets={f.repo: dict(base_branch="main", head=self.STAGE)})
            with self.subTest(kind=kind), self.assertRaisesRegex(CheckerViolation, "I2"):
                f.next(f.out(), config=self.cfg)

    def landing(self, f, *, deleted=False, target="stable"):
        head = self.SYNC if deleted else self.STAGE
        targets = {f.repo: dict(base_branch=target, head=head)}
        key = "ask:合并主分支:mainline:p1:r1"
        f.add("ask", key, topic="合并主分支", options=[], targets=targets)
        f.add("confirm", "confirm:" + key, refs=[key], decision="同意", delegate_merge=True, targets=targets)
        pr = dict(Phase1MainlineContract().pr(f), head=head, base_branch=target)
        raw = dict(default_branch=target, target_branch=target, baseline_branch=self.BASE,
                   baseline_deleted=deleted, baseline_tip=None if deleted else head, anchor_sha=self.START,
                   stage_baseline_tip=self.STAGE, expected_baseline_tip=head,
                   required_stage_commits=[self.STAGE], prs=[pr])
        if deleted:
            del self.heads[self.BASE]
            self.graph[head] = [self.STAGE, self.START]
        f.issue["mainline_evidence"] = {f.repo: raw}
        f.issue["mainline_status"] = {"verified": True}
        f.add("close", "close:1", result="完成")
        return raw

    def test_P292_3_N292_6_landing_and_deleted_promotion(self):
        for deleted in (False, True):
            f = self.seed(stages=("3.1",))
            raw = self.landing(f, deleted=deleted)
            self.final(f)
            del raw["target_branch"]
            self.final(f)
            for field in ("default_branch", "target_branch"):
                with mock.patch.dict(raw, {field: "main"}), self.assertRaisesRegex(CheckerViolation, "I2"):
                    self.final(f)
            if deleted:
                for parents in ([self.START, self.STAGE], [self.STAGE, self.TEST], [self.SYNC, self.START]):
                    self.graph[self.SYNC] = parents
                    with self.subTest(parents=parents), self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.final(f)
        f = self.seed(stages=("3.1",))
        self.landing(f, target="main")
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.final(f)

    def test_P292_3_N292_6_precomputed_default_is_not_release_authority(self):
        f = self.seed(stages=("3.1",))
        raw = self.landing(f)
        f.remove_last_logged_record()
        pr = dict(raw["prs"][0], state="open", merged=False, landed_sha=None)
        args = ["merge", "--mainline", "--issue", f.ref]
        before = {f.repo: {"base_branch": "main", "head": self.STAGE}}
        def create():
            self.write(f, args, rc=3, pre_prs={f.ref: {}}, post_prs={"__repo_prs__": {f.repo: [pr]}},
                       mainline_targets_before=before, result=dict(completed_steps=["create_mainline_pr"], pr="17"))
        create()
        with mock.patch.dict(pr, base_branch="main"), self.assertRaisesRegex(CheckerViolation, "I2"):
            create()
        before[f.repo]["head"] = self.START
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            create()


class MainlineConflictAndDerivedStateContract(unittest.TestCase):
    BASE = "loop/o+repo-1-main"
    ANCHOR, STAGE, MAIN, FIX, FIX_LAND, SYNC, LANDED = (c * 40 for c in "1234567")
    OPTIONS = ["转入3.修解冲突", "改计划", "收尾（暂停）", "收尾（放弃）"]

    def seed(self, stages=("3.1", "4", "5"), *, extra_repos=(), pr_state="conflict", with_pr=True):
        f = Fixture(self, intake=False)
        repos = [f.repo, *extra_repos]
        f.add("intake", "intake", owner=OWNER, repos=repos)
        f.add("plan", "plan:v1", version=1, mainline_merge=True,
              stages=[{"id": s} for s in stages],
              gates={"进入环境验证": "自动", "进入上线准备": "自动"},
              confirm={"合并进基线": "关", "合并主分支": "开"})
        f.add("run", "run:1", state="on")
        project = f.data["repos"][f.repo]
        project.update(
            default_branch="main",
            default_branch_head=self.MAIN,
            branch_heads={"main": self.MAIN, self.BASE: self.STAGE},
            ancestry={self.STAGE: [self.ANCHOR], self.MAIN: [self.ANCHOR]},
        )
        if with_pr:
            project["extra_prs"] = [self.ml_pr(f.repo, merge_state=pr_state)]
        for extra in extra_repos:
            f.data["repos"][extra] = {
                "default_branch": "main",
                "default_branch_head": self.MAIN,
                "branch_heads": {"main": self.MAIN, self.BASE: self.STAGE},
                "ancestry": {self.STAGE: [self.ANCHOR], self.MAIN: [self.ANCHOR]},
                "extra_prs": [],
            }
        self.deliver(f, "3.1")
        return f

    def ml_pr(self, repo, *, pr_id=None, head=None, base="main", state="open", merge_state="conflict", **extra):
        pr = {
            "repo": repo, "pr": pr_id or f"{repo}#20", "head": head or self.STAGE,
            "head_branch": self.BASE, "base_branch": base, "state": state,
            "merged": state == "merged", "same_repo": True, "merge_state": merge_state,
            "conflict": merge_state == "conflict", "behind": merge_state == "behind",
            "required_ci": {"ci": "pass"},
        }
        pr.update(extra)
        return pr

    def brief(self, f, unit, attempt=1, *, repo=None, problems=None):
        role = ("跟进" if unit == "跟进" else "复盘" if unit == "6" else "裁决" if unit.startswith("裁决:")
                else "修复" if unit.startswith("3.修-") else "阶段")
        fields = {"session": role, "title": f"{unit} attempt {attempt}",
                  "workdir": str(f.directory(unit, attempt)), "done_when": ["one"]}
        if problems is not None:
            fields["problems"] = problems
        if repo is not None:
            fields["repo"] = repo
        return f.add("brief", f"brief:{unit}#{attempt}", unit, attempt, **fields)

    def deliver(self, f, unit, attempt=1, *, head=None, landed=None, after_cid=None, repo=None, **extra):
        head = head or self.STAGE
        landed = landed or head
        self.brief(f, unit, attempt, repo=repo, problems=extra.pop("problems", None))
        f.receipt(unit, attempt, stop=True, delivery_pr={"pr": "PR 1", "head": head}, **extra)
        f.confirm("合并进基线", unit, attempt, by="偏好", head=head)
        cid = f.i if after_cid is None else after_cid
        f.merged(unit, attempt, head=head)
        f.issue["prs"][f"{unit}#{attempt}"].update(repo=f.repo, base_branch=self.BASE, ci="pass")
        f.issue["merged_prs"][f"{unit}#{attempt}"].update(
            repo=f.repo, landed_sha=landed, baseline_tip_sha=landed, after_comment_id=cid)

    def conflict_key(self, stage, attempt, repo, head=None):
        return f"ask:主干合并冲突:{stage}#{attempt}:{repo.replace('/', '+')}:{(head or self.STAGE)[:8]}"

    def write(self, f, args, *, role="搭档", cwd=None, rc=0, config=None, **result):
        check_after_write(f.data, f.home, OWNER, ["loop", *args], cwd or f.directory(role=role),
                          dict(rc=rc, **result), "s3", config=config)

    def test_P283_1_N283_1_fp1_tuple_order_boundary(self):
        for after_offset, expect_stop in ((-1, True), (0, False), (1, False)):
            with self.subTest(after_offset=after_offset):
                f = Fixture(self)
                f.plan(["3.1", "4"])
                f.add("run", "run:1", state="on")
                f.brief("3.1")
                f.receipt("3.1", stop=True)
                f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
                f.brief("3.修-B1", problems=["P1"])
                b_cid = f.i
                f.merged("3.1", head="sha1")
                f.issue["merged_prs"]["3.1#1"]["after_comment_id"] = b_cid + after_offset
                f.plan(["3.1", "4"], n=2, redo=["3.1"])
                wait_out = f.out(waiting=[{"issue": f.ref, "on": "会话", "ref": f"{f.ref}:brief:3.修-B1#1"}])
                if expect_stop:
                    with self.assertRaisesRegex(CheckerViolation, "I4"):
                        f.next(wait_out)
                else:
                    f.next(wait_out)
                    rev = f.add("review", "review:3.修-B1#1-r1", "3.修-B1", 1, by="修复",
                                round=1, blocking=0, **{"pass": True})
                    rec = f.receipt("3.修-B1", fixes={"P1": "修好"})
                    self.write(f, ["receipt", "--brief", f"{f.ref}:brief:3.修-B1#1"],
                               cwd=f.directory("3.修-B1"), records=[rev, rec])

    def test_P283_2_N283_2_fp2_same_name_conflict_pid_after_redo4(self):
        f = Fixture(self)
        f.plan(["3.1", "4"])
        f.add("run", "run:1", state="on")
        f.brief("3.1")
        f.receipt("3.1", stop=True)
        f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.merged("3.1", head="sha1")
        f.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1", triage="修", state="待修")
        old_fix = f.brief("3.修-B1", problems=["CONFLICT-1"])
        f.plan(["3.1", "4"], n=2, redo=["4"])
        with self.assertRaisesRegex(CheckerViolation, "I4"):
            f.next(f.out(waiting=[{"issue": f.ref, "on": "会话", "ref": f"{f.ref}:{old_fix['key']}"}]))
        f.stopped("3.修-B1")
        retained = f.brief("3.修-B2", problems=["CONFLICT-1"])
        f.next(f.out(waiting=[f.wait(retained["key"], "会话", "3.修-B2")]))
        f.stopped("3.修-B2")
        f.add("problem", "problem:CONFLICT-1:2", "4", 2, by="搭档", pid="CONFLICT-1", triage="修", state="待修")
        b_ok = f.brief("3.修-B3", problems=["CONFLICT-1"])
        f.next(f.out(waiting=[{"issue": f.ref, "on": "会话", "ref": f"{f.ref}:{b_ok['key']}"}]))
        rev = f.add("review", "review:3.修-B3#1-r1", "3.修-B3", 1, by="修复",
                    round=1, blocking=0, **{"pass": True})
        rec = f.receipt("3.修-B3", fixes={"CONFLICT-1": "修好"})
        self.write(f, ["receipt", "--brief", f"{f.ref}:brief:3.修-B3#1"],
                   cwd=f.directory("3.修-B3"), records=[rev, rec])

    def test_P283_3_stage4_extra_prs_and_stage5_receipt_conflict_loops(self):
        for via in ("stage4_pr", "stage5_receipt"):
            with self.subTest(via=via):
                f = self.seed(stages=("3.1", "4", "5"), pr_state="conflict" if via == "stage4_pr" else "clean",
                              with_pr=(via == "stage4_pr"))
                f.brief("4")
                r4 = f.receipt("4", result="通过", stop=True)
                if via == "stage5_receipt":
                    f.brief("5")
                    r5 = f.receipt("5", status="卡住", reason="卡住", stop=True,
                                   mainline_conflict=True, conflict_repo=f.repo, conflict_files=["a.py"])
                    src_stage, src_rec = "5", r5
                else:
                    src_stage, src_rec = "4", r4
                ak = self.conflict_key(src_stage, 1, f.repo)
                ask_act = {
                    "type": "记待您确认并敲搭档", "issue": f.ref, "key": f"ask:{f.ref}:{ak}",
                    "ask_key": f"{f.ref}:{ak}", "unit": src_stage, "attempt": 1,
                    "topic": "主干合并冲突", "repo": f.repo, "options": list(self.OPTIONS),
                    "refs": [src_rec["key"]],
                }
                f.next(f.out(actions=[ask_act]))
                ask = f.add("ask", ak, src_stage, 1, topic="主干合并冲突", repo=f.repo,
                            options=list(self.OPTIONS), refs=[src_rec["key"]])
                self.write(f, ["record", "ask", "--action", f"ask:{f.ref}:{ak}"], role="调度", record=ask)
                prob = f.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                             triage="修", state="待修", repo=f.repo, refs=[ak], smoke_repro="pytest -k smoke")
                conf = f.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak],
                             choice="转入3.修解冲突", decision="拒绝")
                self.write(f, ["record", "confirm", "--issue", f.ref], records=[prob, conf])
                proj = f.data["repos"][f.repo]
                proj["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
                proj["ancestry"][self.FIX_LAND] = [self.STAGE, self.FIX]
                pre_heads = {f.repo: dict(proj["branch_heads"])}
                self.brief(f, "3.修-B1", problems=["CONFLICT-1"], repo=f.repo)
                f.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                          delivery_pr={"pr": "PR 1", "head": self.FIX})
                f.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
                f.merged("3.修-B1", head=self.FIX)
                f.issue["prs"]["3.修-B1#1"].update(repo=f.repo, base_branch=self.BASE, ci="pass", merge_method="merge")
                f.issue["merged_prs"]["3.修-B1#1"].update(
                    repo=f.repo, landed_sha=self.FIX_LAND, baseline_tip_sha=self.FIX_LAND, merge_method="merge")
                proj["branch_heads"][self.BASE] = self.FIX_LAND
                if proj.get("extra_prs"):
                    proj["extra_prs"][0].update(head=self.FIX_LAND, merge_state="clean", conflict=False)
                self.write(f, ["merge", "--action", f"merge:{f.ref}:3.修-B1#1"], role="调度",
                           merged=True, pr="PR 1", head=self.FIX, merge_method="merge",
                           pre_branch_heads=pre_heads)
                f.brief("4", 2)
                f.receipt("4", 2, result="通过", stop=True)
                next_att5 = 2 if via == "stage5_receipt" else 1
                f.next(f.out(actions=[{"type": "开会话", "issue": f.ref, "key": f"open:{f.ref}:5#{next_att5}",
                                       "unit": "5", "attempt": next_att5, "session": "阶段", "model": None}]))

    def test_N283_3_N283_4_repair_and_conflict_field_validation(self):
        for field, val in (("mainline_conflict", True), ("conflict_repo", "o/repo"), ("conflict_files", ["a.py"])):
            f = Fixture(self)
            f.plan(["3.1"])
            f.brief("3.1")
            rec = f.receipt("3.1", **{field: val})
            with self.subTest(field=field), self.assertRaisesRegex(CheckerViolation, "I5"):
                self.write(f, ["receipt", "--brief", f"{f.ref}:brief:3.1#1"], cwd=f.directory("3.1"), record=rec)
        for extra in ({"mainline_conflict": "yes"}, {"conflict_repo": 123}, {"conflict_files": [1]},
                      {"mainline_conflict": True, "status": "完成"},
                      {"mainline_conflict": True, "status": "卡住", "reason": "争议"}):
            f = Fixture(self)
            f.plan(["5"])
            f.brief("5")
            rec = f.receipt("5", **extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(CheckerViolation, "RECEIPT"):
                self.write(f, ["receipt", "--brief", f"{f.ref}:brief:5#1"], cwd=f.directory("5"), record=rec)
        f = Fixture(self)
        f.plan(["3.1", "4"])
        bad_brief = self.brief(f, "3.修-B1", repo="o/outsider")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["brief", "--action", f"open:{f.ref}:3.修-B1#1"], role="调度", record=bad_brief)
        f = Fixture(self)
        f.plan(["4"])
        bad_ask = f.add("ask", "ask:x:1", "4", 1, repo="  ", options=["A", "B"])
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["record", "ask", "--action", f"ask:{f.ref}:ask:x:1"], role="调度", record=bad_ask)
        f = Fixture(self)
        f.plan(["4"])
        bad_prob = f.add("problem", "problem:P1:1", "4", 1, by="搭档", pid="P1", triage="修", state="待修", smoke_repro=42)
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f, ["record", "problem", "--issue", f.ref], record=bad_prob)

    def test_N283_5_confirm_conflict_repair_decision_coupling_and_repo_scope(self):
        def make_asked():
            f = self.seed(stages=("3.1", "4", "5"), extra_repos=("o/lib",))
            f.brief("4")
            r4 = f.receipt("4", result="通过", stop=True)
            ak = self.conflict_key("4", 1, f.repo)
            f.add("ask", ak, "4", 1, topic="主干合并冲突", repo=f.repo, options=list(self.OPTIONS), refs=[r4["key"]])
            return f, ak

        for bad_dec in (None, "同意"):
            f2, ak = make_asked()
            fields = {"choice": "转入3.修解冲突"}
            if bad_dec is not None:
                fields["decision"] = bad_dec
            c = f2.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak], **fields)
            with self.subTest(bad_dec=bad_dec), self.assertRaisesRegex(CheckerViolation, "I3"):
                self.write(f2, ["record", "confirm", "--issue", f2.ref], record=c)
        f_ord, ak = make_asked()
        c_ord = f_ord.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak], choice="改计划", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f_ord, ["record", "confirm", "--issue", f_ord.ref], record=c_ord)
        f_cross, ak = make_asked()
        p_wrong = f_cross.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                              triage="修", state="待修", repo="o/lib", refs=[ak])
        c_ok = f_cross.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak],
                           choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f_cross, ["record", "confirm", "--issue", f_cross.ref], records=[p_wrong, c_ok])
        for repo in ("o/repo", "o/lib"):
            f, ak = make_asked()
            args = ["record", "confirm", "--issue", f.ref]
            p = f.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                      triage="修", state="待修", repo=repo, refs=[ak])
            if repo == f.repo:
                self.write(f, args, rc=4, written_records=[p])
            f.auto_log = False
            c = f.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak],
                      choice="转入3.修解冲突", decision="拒绝")
            batch = [{"issue": f.ref, "comment_id": f.i - 1, "record": p},
                     {"issue": f.ref, "comment_id": f.i, "record": c}]
            for rc in (3, 4):
                with self.subTest(repo=repo, rc=rc):
                    if repo == f.repo:
                        self.write(f, args, rc=rc, written_records=batch)
                    else:
                        with self.assertRaisesRegex(CheckerViolation, "I5"):
                            self.write(f, args, rc=rc, written_records=batch)
        f_empty, ak = make_asked()
        c_empty = f_empty.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak],
                              choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f_empty, ["record", "confirm", "--issue", f_empty.ref], record=c_empty)

    def test_N283_6_N283_7_conflict_ask_gate_and_pure_conflict_no_ruling(self):
        bad_prs = {
            "clean": [self.ml_pr("o/repo", merge_state="clean")],
            "fork": [self.ml_pr("o/repo", is_fork=True)],
            "wrong_repo": [self.ml_pr("o/repo", pr_id="o/other#20")],
            "wrong_head": [self.ml_pr("o/repo", head=self.ANCHOR)],
            "wrong_base": [self.ml_pr("o/repo", base="dev")],
            "ambiguous": [self.ml_pr("o/repo", pr_id="o/repo#20"), self.ml_pr("o/repo", pr_id="o/repo#21")],
            "none": [],
        }
        for label, prs in bad_prs.items():
            f = self.seed(stages=("3.1", "4", "5"), with_pr=False)
            f.data["repos"][f.repo]["extra_prs"] = prs
            f.brief("4")
            r4 = f.receipt("4", result="通过", stop=True)
            ak = self.conflict_key("4", 1, f.repo)
            ask_act = {
                "type": "记待您确认并敲搭档", "issue": f.ref, "key": f"ask:{f.ref}:{ak}",
                "ask_key": f"{f.ref}:{ak}", "unit": "4", "attempt": 1,
                "topic": "主干合并冲突", "repo": f.repo, "options": list(self.OPTIONS), "refs": [r4["key"]],
            }
            with self.subTest(bad_pr=label), self.assertRaisesRegex(CheckerViolation, "I2"):
                f.next(f.out(actions=[ask_act]))
        for case in ("失败", "争议", "review_limit"):
            f = self.seed(stages=("3.1", "5"), pr_state="conflict")
            if case == "review_limit":
                f.add("plan", "plan:v2", version=2, mainline_merge=True, review_limit=1,
                      stages=[{"id": "3.1"}, {"id": "5"}], confirm={"合并进基线": "关", "合并主分支": "开"})
            f.brief("5")
            if case == "review_limit":
                f.add("review", "review:5#1-r1", "5", 1, by="阶段", round=1, blocking=1, **{"pass": False})
                r5 = f.receipt("5", status="卡住", reason="卡住", stop=True)
            else:
                r5 = f.receipt("5", status="卡住", reason=case, stop=True)
            ak = self.conflict_key("5", 1, f.repo)
            ask = f.add("ask", ak, "5", 1, topic="主干合并冲突", repo=f.repo, options=list(self.OPTIONS), refs=[r5["key"]])
            with self.subTest(case=case), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, ["record", "ask", "--action", f"ask:{f.ref}:{ak}"], role="调度", record=ask)
        for via in ("receipt_flag", "pr_probe"):
            f = self.seed(stages=("3.1", "5"), pr_state="conflict" if via == "pr_probe" else "clean",
                          with_pr=(via == "pr_probe"))
            f.brief("5")
            extra = {"mainline_conflict": True, "conflict_repo": f.repo} if via == "receipt_flag" else {}
            r5 = f.receipt("5", status="卡住", reason="卡住", stop=True, **extra)
            ru = f"裁决:{r5['key']}"
            with self.subTest(via=via), self.assertRaisesRegex(CheckerViolation, "I2"):
                f.next(f.out(actions=[{"type": "开会话", "issue": f.ref, "key": f"open:{f.ref}:{ru}#1",
                                       "unit": ru, "attempt": 1, "session": "裁决", "model": None}]))
            b_ru = f.brief(ru)
            with self.subTest(via=via, op="write"), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, ["brief", "--action", f"open:{f.ref}:{ru}#1"], role="调度", record=b_ru)

    def test_N283_8_stage5_invalidation_and_conflict_skip_guards(self):
        f = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        f.brief("5")
        r5 = f.receipt("5", status="完成", stop=True)
        ak = self.conflict_key("5", 1, f.repo)
        f.add("ask", ak, "5", 1, topic="主干合并冲突", repo=f.repo, options=list(self.OPTIONS), refs=[r5["key"]])
        f.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
              triage="修", state="待修", repo=f.repo, refs=[ak])
        f.add("confirm", "confirm:" + ak, "4", 1, by="用户", refs=[ak], choice="转入3.修解冲突", decision="拒绝")
        for unit, att, code in (("4", 2, "I7"), ("5", 2, "I7")):
            with self.subTest(skip=unit), self.assertRaisesRegex(CheckerViolation, code):
                f.next(f.out(actions=[{"type": "开会话", "issue": f.ref, "key": f"open:{f.ref}:{unit}#{att}",
                                       "unit": unit, "attempt": att, "session": "阶段", "model": None}]))
        self.deliver(f, "3.修-B1", head=self.FIX, landed=self.FIX, repo=f.repo,
                     problems=["CONFLICT-1"], fixes={"CONFLICT-1": "修好"})
        f.data["repos"][f.repo]["branch_heads"][self.BASE] = self.FIX
        f.data["repos"][f.repo]["extra_prs"][0].update(head=self.FIX, merge_state="clean", conflict=False)
        f.brief("4", 2)
        f.receipt("4", 2, result="通过", stop=True)
        ml_ask_key = "ask:合并主分支:5#1"
        ml_ask_act = {
            "type": "记待您确认并敲搭档", "issue": f.ref, "key": f"ask:{f.ref}:{ml_ask_key}",
            "ask_key": f"{f.ref}:{ml_ask_key}", "unit": "5", "attempt": 1, "topic": "合并主分支",
            "options": [], "targets": {f.repo: {"base_branch": "main", "head": self.FIX}},
        }
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(f.out(actions=[ml_ask_act]))
        ml_ask = f.add("ask", ml_ask_key, "5", 1, topic="合并主分支", options=[],
                       targets={f.repo: {"base_branch": "main", "head": self.FIX}})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, ["record", "ask", "--action", f"ask:{f.ref}:{ml_ask_key}"], role="调度", record=ml_ask)
        f.remove_last_logged_record()
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(f.out(actions=[{"type": "记收尾", "issue": f.ref, "key": f"close:{f.ref}", "result": "完成"}]))
        for choice in ("改计划", "收尾（暂停）"):
            f_ch = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
            f_ch.brief("4")
            r4 = f_ch.receipt("4", result="通过", stop=True)
            ak4 = self.conflict_key("4", 1, f_ch.repo)
            f_ch.add("ask", ak4, "4", 1, topic="主干合并冲突", repo=f_ch.repo, options=list(self.OPTIONS), refs=[r4["key"]])
            f_ch.add("confirm", "confirm:" + ak4, "4", 1, by="用户", refs=[ak4], choice=choice)
            with self.subTest(choice=choice), self.assertRaisesRegex(CheckerViolation, "I2"):
                f_ch.next(f_ch.out(actions=[{"type": "开会话", "issue": f_ch.ref, "key": f"open:{f_ch.ref}:5#1",
                                             "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

    def test_N283_9_pure_conflict_does_not_consume_quota_for_other_issue(self):
        for via in ("receipt_flag", "pr_probe", "pending_replan"):
            with self.subTest(via=via):
                a = self.seed(stages=("3.1", "5"), pr_state="conflict" if via != "receipt_flag" else "clean",
                              with_pr=(via != "receipt_flag"))
                a.brief("5")
                extra = {"mainline_conflict": True, "conflict_repo": a.repo} if via == "receipt_flag" else {}
                r5 = a.receipt("5", status="卡住", reason="卡住", stop=True, **extra)
                if via == "pending_replan":
                    ak = self.conflict_key("5", 1, a.repo)
                    a.add("ask", ak, "5", 1, topic="主干合并冲突", repo=a.repo, options=list(self.OPTIONS), refs=[r5["key"]])
                    a.add("confirm", "confirm:" + ak, "5", 1, by="用户", refs=[ak], choice="改计划")
                b = Fixture(self, repo="o/other", number=2)
                b.plan(["1"])
                b.add("run", "run:1", state="on")
                store = {"repos": {a.repo: a.data["repos"][a.repo], b.repo: b.data["repos"][b.repo]}}
                cfg = {"max_mainline_sessions": 1}
                wait_b = b.out(waiting=[{"issue": b.ref, "unit": "1", "on": "会话",
                                         "ref": f"{b.ref}:run:1", "why": "等名额"}])
                with self.assertRaisesRegex(CheckerViolation, "I1"):
                    checker.check_after_next(store, b.home, OWNER, b.ref, wait_b, "quota", config=cfg)

    def test_N283_10_repair_with_unmerged_main_ancestor_requires_dual_parent_merge(self):
        f = self.seed(stages=("3.1", "4"), pr_state="conflict")
        proj = f.data["repos"][f.repo]
        proj["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
        pre_heads = {f.repo: dict(proj["branch_heads"])}
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        self.brief(f, "3.修-B1", problems=["CONFLICT-1"], repo=f.repo)
        f.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                  delivery_pr={"pr": "PR 1", "head": self.FIX})
        f.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
        f.merged("3.修-B1", head=self.FIX)
        f.issue["prs"]["3.修-B1#1"].update(repo=f.repo, base_branch=self.BASE, ci="pass")
        f.issue["merged_prs"]["3.修-B1#1"].update(repo=f.repo, landed_sha=self.FIX_LAND, baseline_tip_sha=self.FIX_LAND)
        for bad_method in ("squash", "rebase"):
            proj["ancestry"][self.FIX_LAND] = [self.STAGE, self.FIX]
            f.issue["prs"]["3.修-B1#1"]["merge_method"] = bad_method
            f.issue["merged_prs"]["3.修-B1#1"]["merge_method"] = bad_method
            with self.subTest(bad_method=bad_method), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, ["merge", "--action", f"merge:{f.ref}:3.修-B1#1"], role="调度",
                           merged=True, pr="PR 1", head=self.FIX, merge_method=bad_method,
                           pre_branch_heads=pre_heads)
        proj["ancestry"][self.FIX_LAND] = [self.STAGE]
        f.issue["prs"]["3.修-B1#1"]["merge_method"] = "merge"
        f.issue["merged_prs"]["3.修-B1#1"]["merge_method"] = "merge"
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, ["merge", "--action", f"merge:{f.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=self.FIX, merge_method="merge",
                       pre_branch_heads=pre_heads)

    def test_P283_4_N283_11_i3_repeated_rework_premise_invariance(self):
        f = self.seed(stages=("3.1", "4"), pr_state="conflict")
        f.brief("4")
        f.receipt("4", result="通过", stop=True)
        f.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
              triage="修", state="待修", repo=f.repo, baseline=f"{self.BASE}@{self.STAGE[:8]}")
        self.brief(f, "3.修-B1", 1, problems=["CONFLICT-1"], repo=f.repo)
        r1 = f.receipt("3.修-B1", 1, status="卡住", reason="卡住", stop=True)
        ru1 = f"裁决:{r1['key']}"
        f.brief(ru1)
        f.add("ruling", f"ruling:{ru1}#1", ru1, 1, by="裁决", refs=[f"brief:{ru1}#1"], outcome="返工")
        f.stopped(ru1)
        f.issue["mainline_targets"] = {f.repo: {"base_branch": "main", "head": self.FIX}}
        f.add("problem", "problem:CONFLICT-1:2", "4", 1, by="搭档", pid="CONFLICT-1",
              triage="修", state="待修", repo=f.repo, baseline=f"{self.BASE}@{self.FIX[:8]}")
        self.brief(f, "3.修-B1", 2, problems=["CONFLICT-1"], repo=f.repo)
        r2 = f.receipt("3.修-B1", 2, status="卡住", reason="卡住", stop=True)
        ru2 = f"裁决:{r2['key']}"
        f.brief(ru2)
        bad_ruling = f.add("ruling", f"ruling:{ru2}#1", ru2, 1, by="裁决", refs=[f"brief:{ru2}#1"], outcome="返工")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f, ["ruling", "--brief", f"{f.ref}:brief:{ru2}#1"], cwd=f.directory(ru2), record=bad_ruling)
        f.remove_last_logged_record()
        f.add("plan", "plan:v2", version=2, mainline_merge=True, redo=["4"],
              stages=[{"id": "3.1"}, {"id": "4"}], confirm={"合并进基线": "关", "合并主分支": "开"})
        f.add("problem", "problem:CONFLICT-1:3", "4", 2, by="搭档", pid="CONFLICT-1",
              triage="修", state="待修", repo=f.repo)
        self.brief(f, "3.修-B1", 3, problems=["CONFLICT-1"], repo=f.repo)
        r3 = f.receipt("3.修-B1", 3, status="卡住", reason="卡住", stop=True)
        ru3 = f"裁决:{r3['key']}"
        f.brief(ru3)
        ok_ruling = f.add("ruling", f"ruling:{ru3}#1", ru3, 1, by="裁决", refs=[f"brief:{ru3}#1"], outcome="返工")
        self.write(f, ["ruling", "--brief", f"{f.ref}:brief:{ru3}#1"], cwd=f.directory(ru3), record=ok_ruling)

    def test_P283_5_N283_12_update_branch_sync_and_reconfirm_ci_gate(self):
        f = self.seed(stages=("3.1",), pr_state="behind")
        targets1 = {f.repo: {"base_branch": "main", "head": self.STAGE}}
        ak1 = "ask:合并主分支:mainline:p1:r1"
        f.add("ask", ak1, topic="合并主分支", options=[], targets=targets1)
        f.add("confirm", "confirm:" + ak1, refs=[ak1], decision="同意", delegate_merge=True, targets=targets1)
        proj = f.data["repos"][f.repo]
        proj["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
        pre_pr = self.ml_pr(f.repo, head=self.STAGE, merge_state="behind")
        post_pr = self.ml_pr(f.repo, head=self.SYNC, merge_state="clean")
        upd_args = ["merge", "--mainline", "--update-branch", "--issue", f.ref, "--repo", f.repo, "--pr", f"{f.repo}#20"]
        upd_ok = {
            "status": "已更新分支待CI与重确认", "merged": False, "updated_branch": True, "accepted": True,
            "retryable": True, "ci_pending": True, "merge_state": "behind", "pr": f"{f.repo}#20",
            "repo": f.repo, "base_branch": "main", "previous_head": self.STAGE, "new_head": self.SYNC,
            "reask_cmd": f"loop reask --ask {f.ref}:{ak1}",
        }
        proj["branch_heads"][self.BASE] = self.SYNC
        self.write(f, upd_args, role="调度", rc=3, stdout=json.dumps(upd_ok),
                   pre_prs={"__repo_prs__": {f.repo: [pre_pr]}},
                   post_prs={"__repo_prs__": {f.repo: [post_pr]}})
        upd_202 = dict(upd_ok, status="同步已受理待回读", updated_branch=False, ci_pending=False, new_head="")
        self.write(f, upd_args, role="调度", rc=3, stdout=json.dumps(upd_202),
                   pre_prs={"__repo_prs__": {f.repo: [pre_pr]}},
                   post_prs={"__repo_prs__": {f.repo: [pre_pr]}})
        for bad_state in ("conflict", "clean", "unknown"):
            bad_pre = self.ml_pr(f.repo, head=self.STAGE, merge_state=bad_state)
            for bad_rc in (3, 1, 0):
                with self.subTest(bad_state=bad_state, bad_rc=bad_rc), self.assertRaisesRegex(CheckerViolation, "I2"):
                    self.write(f, upd_args, role="调度", rc=bad_rc, stdout=json.dumps(upd_ok),
                               pre_prs={"__repo_prs__": {f.repo: [bad_pre]}},
                               post_prs={"__repo_prs__": {f.repo: [post_pr]}})
        with mock.patch.dict(proj["ancestry"], {self.SYNC: [self.STAGE]}):
            with self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, upd_args, role="调度", rc=3, stdout=json.dumps(upd_ok),
                           pre_prs={"__repo_prs__": {f.repo: [pre_pr]}},
                           post_prs={"__repo_prs__": {f.repo: [post_pr]}})
        ml_args = ["merge", "--mainline", "--issue", f.ref, "--repo", f.repo, "--pr", f"{f.repo}#20"]
        merged_new = self.ml_pr(f.repo, head=self.SYNC, state="merged", merge_state="clean",
                                landed_sha=self.LANDED, merged_at="2026-01-02T00:00:00Z")
        f.issue["mainline_evidence"] = {f.repo: {
            "default_branch": "main", "target_branch": "main", "baseline_branch": self.BASE,
            "baseline_deleted": False, "baseline_tip": self.SYNC, "stage_baseline_tip": self.STAGE,
            "expected_baseline_tip": self.SYNC, "required_stage_commits": [self.STAGE], "prs": [merged_new],
        }}
        witness_old = {"phase": "executed_verified", "repo": f.repo, "pr_id": f"{f.repo}#20",
                       "expected_head": self.SYNC, "expected_base_branch": "main",
                       "confirm_key": "confirm:" + ak1, "confirm_cid": f.i,
                       "merge_method": "squash", "landed_sha": self.LANDED, "merged_at": "2026-01-02T00:00:00Z"}
        ml_res = {"merged": True, "pr": f"{f.repo}#20", "head": self.SYNC, "landed_sha": self.LANDED,
                  "merge_method": "squash", "delegated": True, "wakeup": V4CheckerContract.wakeup(self)}
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_old,
                       pre_prs={"__repo_prs__": {f.repo: [post_pr]}},
                       post_prs={"__repo_prs__": {f.repo: [merged_new]}})
        targets2 = {f.repo: {"base_branch": "main", "head": self.SYNC}}
        ak2 = "ask:合并主分支:mainline:p1:r2"
        f.add("ask", ak2, topic="合并主分支", options=[], targets=targets2)
        c2 = f.add("confirm", "confirm:" + ak2, refs=[ak2], decision="同意", delegate_merge=True, targets=targets2)
        c2_cid = f.i
        witness_new = dict(witness_old, confirm_key=c2["key"], confirm_cid=c2_cid)
        pending_ci_pr = dict(post_pr, required_ci={"ci": "pending"})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_new,
                       pre_prs={"__repo_prs__": {f.repo: [pending_ci_pr]}},
                       post_prs={"__repo_prs__": {f.repo: [dict(merged_new, required_ci={"ci": "pending"})]}})
        for nonclean in ("behind", "conflict", "unknown"):
            with self.subTest(nonclean=nonclean), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_new,
                           pre_prs={"__repo_prs__": {f.repo: [self.ml_pr(f.repo, head=self.SYNC, merge_state=nonclean)]}},
                           post_prs={"__repo_prs__": {f.repo: [merged_new]}})
        for before, after in ((self.STAGE, self.STAGE), (self.STAGE, self.SYNC), (self.SYNC, self.STAGE)):
            with self.subTest(before=before, after=after), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_new,
                           pre_prs={"__repo_prs__": {f.repo: [dict(post_pr, ci_head=before)]}},
                           post_prs={"__repo_prs__": {f.repo: [dict(merged_new, ci_head=after)]}})
        self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_new,
                   pre_prs={"__repo_prs__": {f.repo: [dict(post_pr, ci_head=self.SYNC)]}},
                   post_prs={"__repo_prs__": {f.repo: [dict(merged_new, ci_head=self.SYNC)]}})
        self.write(f, ml_args, role="调度", result=ml_res, mainline_witness_after=witness_new,
                   pre_prs={"__repo_prs__": {f.repo: [post_pr]}},
                   post_prs={"__repo_prs__": {f.repo: [merged_new]}})

    def test_P310_1_N310_1_N310_2_derived_state_pending_plan_cutoff_and_problem_guard(self):
        f = Fixture(self)
        f.plan(["3.1", "4"])
        f.add("run", "run:1", state="on")
        f.brief("3.1")
        f.receipt("3.1", stop=True)
        f.confirm("合并进基线", "3.1", by="偏好", head="sha1")
        f.merged("3.1", head="sha1")
        ask = f.add("ask", "ask:改计划:1", "4", 1, topic="改计划", options=["改计划", "维持原计划"])
        f.add("plan", "plan:v2", version=2, refs=[ask["key"]], redo=["4"], stages=[{"id": "3.1"}, {"id": "4"}])
        f.add("problem", "problem:P1:1", "4", 1, by="搭档", pid="P1", triage="修", state="待修")
        state_before = checker._Issue(f.ref, f.issue, OWNER)
        self.assertEqual(state_before.cutoff("4"), 0)
        self.assertIn("P1", checker._pending(checker._problem_snapshot(state_before)[0]))
        f.add("confirm", "confirm:" + ask["key"], "4", 1, by="用户", refs=[ask["key"]], choice="改计划")
        approve_cid = f.i
        state_after = checker._Issue(f.ref, f.issue, OWNER)
        self.assertEqual(state_after.cutoff("4"), approve_cid)
        self.assertEqual(checker._pending(checker._problem_snapshot(state_after)[0]), {"P1"})
        f.next(f.out([f.action("3.修-B1", extra=dict(attempt=1, problems=["P1"]))]))
        f.add("problem", "problem:P2:1", "4", 1, by="搭档", pid="P2", triage="修", state="待修")
        with self.assertRaisesRegex(CheckerViolation, "I7"):
            f.next(f.out(actions=[{"type": "开会话", "issue": f.ref, "key": f"open:{f.ref}:3.修-B1#1",
                                   "unit": "3.修-B1", "attempt": 1, "session": "修复",
                                   "problems": ["P2"], "model": None}]))

        for triage, status in (("不修", "关闭"), ("改设计", "待修"), ("有争议", "待修")):
            f2 = Fixture(self)
            f2.plan(["3.1", "4", "5"])
            f2.add("run", "run:1", state="on")
            f2.brief("3.1")
            f2.receipt("3.1", stop=True)
            f2.confirm("合并进基线", "3.1", by="偏好", head="sha1")
            f2.merged("3.1", head="sha1")
            f2.brief("4")
            f2.add("problem", "problem:P1:1", "4", 1, by="阶段", refs=["brief:4#1"], pid="P1", triage=triage, state=status)
            f2.add("problem", "problem:P2:1", "4", 1, by="阶段", refs=["brief:4#1"], pid="P2", triage="修", state="待修")
            f2.receipt("4", result="有问题", stop=True)
            f2.brief("3.修-B1", problems=["P2"])
            f2.receipt("3.修-B1", stop=True, fixes={"P1": "修好", "P2": "修好"})
            f2.confirm("合并进基线", "3.修-B1", by="偏好", head="sha1")
            f2.merged("3.修-B1", head="sha1")
            st = checker._Issue(f2.ref, f2.issue, OWNER)
            snap, _ = checker._problem_snapshot(st)
            with self.subTest(triage=triage, status=status):
                self.assertEqual(snap["P1"], (triage, status))
                self.assertEqual(snap["P2"], ("修", "已修"))
                if triage in {"改设计", "有争议"}:
                    self.assertIn("P1", checker._pending(snap))
                    f2.brief("4", 2)
                    bad_r4 = f2.receipt("4", 2, result="通过")
                    with self.assertRaisesRegex(CheckerViolation, "I7"):
                        self.write(f2, ["receipt", "--brief", f"{f2.ref}:brief:4#2"], cwd=f2.directory("4", 2), record=bad_r4)

    def test_r1_blocking_fixes_conflict_open_batch_dual_parent_update_and_cutoff(self):
        f = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f.brief("4")
        r4 = f.receipt("4", result="通过", stop=True)
        open5 = f.out(actions=[{"type": "开会话", "issue": f.ref, "key": f"open:{f.ref}:5#1",
                                "unit": "5", "attempt": 1, "session": "阶段", "model": None}])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(open5)
        ak = self.conflict_key("4", 1, f.repo)
        f.add("ask", ak, "4", 1, topic="主干合并冲突", repo=f.repo, options=list(self.OPTIONS), refs=[r4["key"]])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f.next(open5)
        b5 = f.brief("5")
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f, ["brief", "--action", f"open:{f.ref}:5#1"], role="调度", record=b5)

        f_b4 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_b4.brief("4")
        r4_b4 = f_b4.receipt("4", result="通过", stop=True)
        other_ask = f_b4.add("ask", "ask:确认开工:4#1", "4", 1, topic="确认开工")
        ak_b4 = self.conflict_key("4", 1, f_b4.repo)
        f_b4.add("ask", ak_b4, "4", 1, topic="主干合并冲突", repo=f_b4.repo, options=list(self.OPTIONS), refs=[r4_b4["key"]])
        p_noref = f_b4.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                           triage="修", state="待修", repo=f_b4.repo, refs=[])
        c_ok_ref = f_b4.add("confirm", "confirm:" + ak_b4, "4", 1, by="用户", refs=[ak_b4],
                            choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f_b4, ["record", "confirm", "--issue", f_b4.ref], records=[p_noref, c_ok_ref])
        f_b4.remove_last_logged_record()
        f_b4.remove_last_logged_record()
        p_good = f_b4.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                          triage="修", state="待修", repo=f_b4.repo, refs=[ak_b4])
        c_multi = f_b4.add("confirm", "confirm:" + ak_b4, "4", 1, by="用户", refs=[ak_b4, other_ask["key"]],
                           choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f_b4, ["record", "confirm", "--issue", f_b4.ref], records=[p_good, c_multi])

        f_b1 = self.seed(stages=("3.1", "4"), pr_state="conflict")
        proj1 = f_b1.data["repos"][f_b1.repo]
        proj1["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
        f_b1.issue["baseline_anchors"] = {f_b1.repo: self.ANCHOR}
        f_b1.brief("4")
        f_b1.receipt("4", result="通过", stop=True)
        self.brief(f_b1, "3.修-B1", problems=["CONFLICT-1"], repo=f_b1.repo)
        f_b1.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                     delivery_pr={"pr": "PR 1", "head": self.FIX})
        f_b1.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
        f_b1.merged("3.修-B1", head=self.FIX)
        f_b1.issue["prs"]["3.修-B1#1"].update(repo=f_b1.repo, base_branch=self.BASE, ci="pass",
                                              landed_sha=self.FIX, merge_method="squash")
        f_b1.issue["merged_prs"]["3.修-B1#1"].update(repo=f_b1.repo, landed_sha=self.FIX,
                                                     baseline_tip_sha=self.FIX, merge_method="squash")
        proj1["branch_heads"][self.BASE] = self.FIX
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b1, ["merge", "--action", f"merge:{f_b1.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=self.FIX, merge_method="squash")
        unknown_sq = "8" * 40
        f_b1.issue["prs"]["3.修-B1#1"].pop("merge_method", None)
        f_b1.issue["merged_prs"]["3.修-B1#1"].pop("merge_method", None)
        f_b1.issue["prs"]["3.修-B1#1"]["landed_sha"] = unknown_sq
        f_b1.issue["merged_prs"]["3.修-B1#1"].update(landed_sha=unknown_sq, baseline_tip_sha=unknown_sq)
        proj1["branch_heads"][self.BASE] = unknown_sq
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b1, ["merge", "--action", f"merge:{f_b1.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=self.FIX)

        f_b2 = Fixture(self, intake=False)
        f_b2.add("intake", "intake", owner=OWNER, repos=[f_b2.repo])
        cfg_b2 = {"repos_config": {f_b2.repo: {
            "owner": OWNER, "tracks": {"prod": {"base": "dev", "test": None, "release": "release/v1"}}, "default_track": "prod"}}}
        dev_sha = "9" * 40
        p_b2 = f_b2.data["repos"][f_b2.repo]
        p_b2.update(default_branch="main",
                    ancestry={self.ANCHOR: [], self.STAGE: [self.ANCHOR], self.MAIN: [self.ANCHOR],
                              dev_sha: [self.ANCHOR], self.SYNC: [self.STAGE, dev_sha]},
                    branch_heads={"dev": dev_sha, "release/v1": self.MAIN, self.BASE: self.SYNC})
        f_b2.add("plan", "plan:v1", version=1, mainline_merge=True,
                 repo_tracks={f_b2.repo: {"track": "prod", "base_branch": "dev", "test_branch": None, "release_branch": "release/v1"}},
                 stages=[{"id": "3.1"}], confirm={"合并进基线": "关", "合并主分支": "开"})
        self.deliver(f_b2, "3.1")
        tg_b2 = {f_b2.repo: {"base_branch": "release/v1", "head": self.STAGE}}
        ak_b2 = "ask:合并主分支:mainline:p1:r1"
        f_b2.add("ask", ak_b2, topic="合并主分支", options=[], targets=tg_b2)
        f_b2.add("confirm", "confirm:" + ak_b2, refs=[ak_b2], decision="同意", delegate_merge=True, targets=tg_b2)
        pre_rel = self.ml_pr(f_b2.repo, head=self.STAGE, base="release/v1", merge_state="behind")
        post_rel = self.ml_pr(f_b2.repo, head=self.SYNC, base="release/v1", merge_state="clean")
        upd_cmd = ["merge", "--mainline", "--update-branch", "--issue", f_b2.ref]
        upd_body = {"status": "已更新分支待CI与重确认", "merged": False, "accepted": True, "updated_branch": True,
                    "ci_pending": True, "retryable": True, "pr": f"{f_b2.repo}#20",
                    "previous_head": self.STAGE, "new_head": self.SYNC, "reask_cmd": "loop reask ..."}
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b2, upd_cmd, role="调度", rc=3, config=cfg_b2, stdout=json.dumps(upd_body),
                       pre_prs={"__repo_prs__": {f_b2.repo: [pre_rel]}},
                       post_prs={"__repo_prs__": {f_b2.repo: [post_rel]}})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b2, upd_cmd, role="调度", rc=1, config=cfg_b2,
                       stdout=json.dumps({"merged": False, "accepted": False, "updated_branch": False}),
                       pre_prs={"__repo_prs__": {f_b2.repo: [pre_rel]}},
                       post_prs={"__repo_prs__": {f_b2.repo: [post_rel]}})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b2, upd_cmd, role="调度", rc=3, config=cfg_b2,
                       stdout=json.dumps({"merged": False, "accepted": False, "updated_branch": False,
                                          "retryable": True, "merge_state": "conflict"}),
                       pre_prs={"__repo_prs__": {f_b2.repo: [dict(pre_rel, merge_state="conflict")]}},
                       post_prs={"__repo_prs__": {f_b2.repo: [dict(pre_rel, merge_state="conflict")]}})

        f_b3 = self.seed(stages=("3.1", "5"), pr_state="conflict")
        del f_b3.data["repos"][f_b3.repo]["branch_heads"][self.BASE]
        f_b3.brief("5")
        f_b3.receipt("5", status="卡住", reason="卡住", stop=True,
                     mainline_conflict=True, conflict_repo=f_b3.repo)
        f_b3.next(f_b3.out(actions=[f_b3.action("裁决:receipt:5#1")]))
        f_b3_empty = self.seed(stages=("3.1", "5"), pr_state="conflict")
        f_b3_empty.data["repos"][f_b3_empty.repo]["extra_prs"][0]["repo"] = ""
        f_b3_empty.brief("5")
        r5_e = f_b3_empty.receipt("5", status="卡住", reason="卡住", stop=True)
        ak_e = self.conflict_key("5", 1, f_b3_empty.repo)
        f_b3_empty.next(f_b3_empty.out(actions=[{
            "type": "记待您确认并敲搭档", "issue": f_b3_empty.ref, "key": f"ask:{f_b3_empty.ref}:{ak_e}",
            "ask_key": f"{f_b3_empty.ref}:{ak_e}", "unit": "5", "attempt": 1, "topic": "主干合并冲突",
            "repo": f_b3_empty.repo, "options": list(self.OPTIONS), "refs": [r5_e["key"]],
        }]))

        f_b5 = self.seed(stages=("3.1", "4"), pr_state="clean", with_pr=False)
        f_b5.add("problem", "problem:P1:1", by="搭档", pid="P1", triage="修", state="待修")
        self.deliver(f_b5, "3.修-B1", head=self.FIX, landed=self.FIX, problems=["P1"], fixes={"P1": "修好"})
        f_b5.plan(["3.1", "4"], n=2, redo=["4"])
        st_b5 = checker._Issue(f_b5.ref, f_b5.issue, OWNER)
        self.assertEqual([info.get("landed_sha") for _, info in checker._stage_merges(st_b5)], [self.STAGE, self.FIX])
        f_b5b = self.seed(stages=("3.1", "4", "5"), pr_state="clean", with_pr=False)
        f_b5b.brief("4")
        f_b5b.receipt("4", result="通过", stop=True)
        f_b5b.add("problem", "problem:P1:1", by="搭档", pid="P1", triage="修", state="待修")
        self.brief(f_b5b, "3.修-B1", problems=["P1"])
        f_b5b.receipt("3.修-B1", stop=True, fixes={"P1": "修好"}, delivery_pr={"pr": "PR 1", "head": self.FIX})
        f_b5b.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
        f_b5b.brief("5")
        b5_cid = f_b5b.i
        f_b5b.host("5", 1, "running")
        f_b5b.merged("3.修-B1", head=self.FIX)
        f_b5b.issue["merged_prs"]["3.修-B1#1"]["after_comment_id"] = b5_cid
        f_b5b.next(f_b5b.out(actions=[f_b5b.stop_action("5", 1)]))

    def test_r2_blocking_fixes_probe_dual_parent_update_deleted_and_confirm_batch(self):
        f1 = self.seed(stages=("3.1", "4", "5"), with_pr=False)
        f1.data["repos"][f1.repo].pop("extra_prs", None)
        f1.data["repos"][f1.repo].pop("prs", None)
        f1.issue["prs"]["mainline#20"] = self.ml_pr(f1.repo, merge_state="conflict")
        f1.brief("4")
        f1.receipt("4", result="通过", stop=True)
        open5_f1 = f1.out(actions=[{"type": "开会话", "issue": f1.ref, "key": f"open:{f1.ref}:5#1",
                                    "unit": "5", "attempt": 1, "session": "阶段", "model": None}])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f1.next(open5_f1)
        f1.issue["prs"]["mainline#21"] = self.ml_pr(f1.repo, pr_id=f"{f1.repo}#21", merge_state="conflict")
        f1.issue["mainline_merge_probe"] = {f1.repo: {"merge_state": "conflict", "head": self.STAGE}}
        ak_amb = self.conflict_key("4", 1, f1.repo)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f1.next(f1.out(actions=[{
                "type": "记待您确认并敲搭档", "issue": f1.ref, "key": f"ask:{f1.ref}:{ak_amb}",
                "ask_key": f"{f1.ref}:{ak_amb}", "unit": "4", "attempt": 1, "topic": "主干合并冲突",
                "repo": f1.repo, "options": list(self.OPTIONS), "refs": ["receipt:4#1"],
            }]))
        f1_inj = self.seed(stages=("3.1", "4", "5"), with_pr=False)
        f1_inj.data["repos"][f1_inj.repo].pop("extra_prs", None)
        f1_inj.data["repos"][f1_inj.repo].pop("prs", None)
        f1_inj.issue["mainline_merge_probe"] = {f1_inj.repo: {"merge_state": "conflict", "head": self.STAGE}}
        f1_inj.brief("4")
        f1_inj.receipt("4", result="通过", stop=True)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f1_inj.next(f1_inj.out(actions=[{"type": "开会话", "issue": f1_inj.ref, "key": f"open:{f1_inj.ref}:5#1",
                                             "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        for parents, expect_ok in (([self.MAIN, self.FIX], False), ([self.FIX, self.STAGE], False), ([self.STAGE, self.FIX], True)):
            f2 = self.seed(stages=("3.1", "4"), pr_state="conflict")
            p2 = f2.data["repos"][f2.repo]
            p2["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
            p2["ancestry"][self.FIX_LAND] = list(parents)
            f2.brief("4")
            f2.receipt("4", result="通过", stop=True)
            self.brief(f2, "3.修-B1", problems=["CONFLICT-1"], repo=f2.repo)
            f2.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                       delivery_pr={"pr": "PR 1", "head": self.FIX})
            f2.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
            f2.merged("3.修-B1", head=self.FIX)
            f2.issue["prs"]["3.修-B1#1"].update(repo=f2.repo, base_branch=self.BASE, ci="pass",
                                                landed_sha=self.FIX_LAND, merge_method="merge")
            f2.issue["merged_prs"]["3.修-B1#1"].update(repo=f2.repo, landed_sha=self.FIX_LAND,
                                                       baseline_tip_sha=self.FIX_LAND, merge_method="merge")
            p2["branch_heads"][self.BASE] = self.FIX_LAND
            with self.subTest(dual_parents=parents):
                if expect_ok:
                    self.write(f2, ["merge", "--action", f"merge:{f2.ref}:3.修-B1#1"], role="调度",
                               merged=True, pr="PR 1", head=self.FIX, merge_method="merge")
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.write(f2, ["merge", "--action", f"merge:{f2.ref}:3.修-B1#1"], role="调度",
                                   merged=True, pr="PR 1", head=self.FIX, merge_method="merge")

        f3 = self.seed(stages=("3.1",), pr_state="behind")
        tg3 = {f3.repo: {"base_branch": "main", "head": self.STAGE}}
        ak3 = "ask:合并主分支:mainline:p1:r1"
        f3.add("ask", ak3, topic="合并主分支", options=[], targets=tg3)
        f3.add("confirm", "confirm:" + ak3, refs=[ak3], decision="同意", delegate_merge=True, targets=tg3)
        p3 = f3.data["repos"][f3.repo]
        p3["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
        pre3 = self.ml_pr(f3.repo, head=self.STAGE, merge_state="behind")
        post3 = self.ml_pr(f3.repo, head=self.SYNC, merge_state="clean")
        upd3 = ["merge", "--mainline", "--update-branch", "--issue", f3.ref, "--repo", f3.repo, "--pr", f"{f3.repo}#20"]
        self.write(f3, upd3, role="调度", rc=3, stdout="", stderr="rate limit",
                   pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                   post_prs={"__repo_prs__": {f3.repo: [pre3]}})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f3, upd3, role="调度", rc=3, stdout="", stderr="rate limit",
                       pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                       post_prs={"__repo_prs__": {f3.repo: [dict(pre3, state="closed")]}})
        upd_202 = {
            "status": "同步已受理待回读", "merged": False, "updated_branch": False, "accepted": True,
            "retryable": True, "ci_pending": False, "merge_state": "behind", "pr": f"{f3.repo}#20",
            "repo": f3.repo, "base_branch": "main", "previous_head": self.STAGE, "new_head": "",
            "reask_cmd": f"loop reask --ask {f3.ref}:{ak3}",
        }
        p3["branch_heads"][self.BASE] = self.SYNC
        self.write(f3, upd3, role="调度", rc=3, stdout=json.dumps(upd_202),
                   pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                   post_prs={"__repo_prs__": {f3.repo: [post3]}})
        with mock.patch.dict(p3["ancestry"], {self.SYNC: [self.STAGE]}):
            with self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f3, upd3, role="调度", rc=3, stdout=json.dumps(upd_202),
                           pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                           post_prs={"__repo_prs__": {f3.repo: [post3]}})
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f3, upd3, role="调度", rc=3, stdout=json.dumps(upd_202),
                       pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                       post_prs={"__repo_prs__": {f3.repo: [dict(post3, base_branch="dev")]}})
        with mock.patch.dict(p3["branch_heads"], {self.BASE: self.STAGE}):
            with self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f3, upd3, role="调度", rc=3, stdout=json.dumps(upd_202),
                           pre_prs={"__repo_prs__": {f3.repo: [pre3]}},
                           post_prs={"__repo_prs__": {f3.repo: [post3]}})
        p3["branch_heads"][self.BASE] = self.STAGE
        p3["extra_prs"] = [dict(pre3)]
        snap_pre3 = checker._snapshot_prs_from_store(f3.data)
        self.write(f3, upd3, role="调度", rc=1, stdout="", stderr="rejected", pre_prs=snap_pre3)
        for mut_name, mut_prs in (
            ("deleted", []),
            ("closed", [dict(pre3, state="closed")]),
            ("wrong_base", [dict(pre3, base_branch="dev")]),
        ):
            p3["extra_prs"] = mut_prs
            with self.subTest(rc1_mut=mut_name), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f3, upd3, role="调度", rc=1, stdout="", stderr="rejected", pre_prs=snap_pre3)

        for del_mode in ("baselines_deleted", "mainline_flag", "empty_branch_heads"):
            f4 = self.seed(stages=("3.1", "5"), pr_state="conflict")
            p4 = f4.data["repos"][f4.repo]
            if del_mode == "baselines_deleted":
                p4.pop("branch_heads", None)
                p4["baselines"] = {self.BASE: {"deleted": True, "tip": self.STAGE}}
            elif del_mode == "mainline_flag":
                p4.pop("branch_heads", None)
                p4["mainline"] = {"baseline_deleted": True}
            else:
                p4["branch_heads"] = {}
                p4["baselines"] = {self.BASE: {"tip": self.STAGE}}
            f4.brief("5")
            f4.receipt("5", status="卡住", reason="卡住", stop=True,
                       mainline_conflict=True, conflict_repo=f4.repo)
            with self.subTest(del_mode=del_mode):
                f4.next(f4.out(actions=[f4.action("裁决:receipt:5#1")]))

        f5a = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f5a.brief("4")
        r4_5a = f5a.receipt("4", result="通过", stop=True)
        ak_5a = self.conflict_key("4", 1, f5a.repo)
        f5a.add("ask", ak_5a, "4", 1, topic="主干合并冲突", repo=f5a.repo, options=list(self.OPTIONS), refs=[r4_5a["key"]])
        f5a.data["repos"][f5a.repo]["extra_prs"][0].update(merge_state="clean", conflict=False)
        f5a.next(f5a.out(actions=[{"type": "开会话", "issue": f5a.ref, "key": f"open:{f5a.ref}:5#1",
                                   "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))
        b5_5a = f5a.brief("5")
        self.write(f5a, ["brief", "--action", f"open:{f5a.ref}:5#1"], role="调度", record=b5_5a)
        f5a.receipt("5", status="完成", stop=True)
        ml_ask_5a = f5a.add("ask", "ask:合并主分支:5#1", "5", 1, topic="合并主分支", options=[],
                            targets={f5a.repo: {"base_branch": "main", "head": self.STAGE}})
        self.write(f5a, ["record", "ask", "--action", f"ask:{f5a.ref}:ask:合并主分支:5#1"], role="调度", record=ml_ask_5a)

        f5b = self.seed(stages=("3.1", "5"), pr_state="conflict")
        f5b.brief("5")
        r5_5b = f5b.receipt("5", status="卡住", reason="卡住", stop=True,
                            mainline_conflict=True, conflict_repo=f5b.repo)
        ak_5b = self.conflict_key("5", 1, f5b.repo)
        f5b.add("ask", ak_5b, "5", 1, topic="主干合并冲突", repo=f5b.repo, options=list(self.OPTIONS), refs=[r5_5b["key"]])
        f5b.data["repos"][f5b.repo]["extra_prs"][0].update(merge_state="clean", conflict=False)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f5b.next(f5b.out(actions=[f5b.action("裁决:receipt:5#1")]))
        f5b.data["repos"][f5b.repo]["branch_heads"] = {}
        f5b.next(f5b.out(actions=[f5b.action("裁决:receipt:5#1")]))
        b_ru5b = f5b.brief("裁决:receipt:5#1")
        self.write(f5b, ["brief", "--action", f"open:{f5b.ref}:裁决:receipt:5#1#1"], role="调度", record=b_ru5b)

        f5c = Fixture(self)
        f5c.plan(["3.1", "4", "5"])
        f5c.add("run", "run:1", state="on")
        f5c.brief("4")
        r4_5c = f5c.receipt("4", result="通过", stop=True)
        f5c.add("ask", self.conflict_key("4", 1, f5c.repo), "4", 1, topic="主干合并冲突",
                repo=f5c.repo, options=list(self.OPTIONS), refs=[r4_5c["key"]])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            f5c.next(f5c.out(actions=[{"type": "开会话", "issue": f5c.ref, "key": f"open:{f5c.ref}:5#1",
                                       "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        f6 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f6.brief("4")
        r4_6 = f6.receipt("4", result="通过", stop=True)
        ak6 = self.conflict_key("4", 1, f6.repo)
        f6.add("ask", ak6, "4", 1, topic="主干合并冲突", repo=f6.repo, options=list(self.OPTIONS), refs=[r4_6["key"]])
        p6_1 = f6.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                      triage="修", state="待修", repo=f6.repo, refs=[ak6])
        c6_1 = f6.add("confirm", "confirm:" + ak6, "4", 1, by="用户", refs=[ak6],
                      choice="转入3.修解冲突", decision="拒绝")
        self.write(f6, ["record", "confirm", "--issue", f6.ref], written_records=[p6_1, c6_1])
        c6_dup = f6.add("confirm", "confirm:" + ak6 + ":dup", "4", 1, by="用户", refs=[ak6],
                        choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f6, ["record", "confirm", "--issue", f6.ref], written_records=[c6_dup])
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f6, ["record", "confirm", "--issue", f6.ref], records=[c6_dup])
        p6_2 = f6.add("problem", "problem:CONFLICT-2:1", "4", 1, by="搭档", pid="CONFLICT-2",
                      triage="修", state="待修", repo=f6.repo, refs=[ak6])
        c6_dup_after_p2 = f6.add("confirm", "confirm:" + ak6 + ":dup2", "4", 1, by="用户", refs=[ak6],
                                 choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I5"):
            self.write(f6, ["record", "confirm", "--issue", f6.ref], written_records=[p6_2, c6_dup])
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f6, ["record", "confirm", "--issue", f6.ref], written_records=[p6_2, c6_dup_after_p2])

        main2 = "a" * 40
        fix_after_sync = "b" * 40
        land_after_sync = "c" * 40
        f_sync = self.seed(stages=("3.1", "4"), pr_state="conflict")
        p_sync = f_sync.data["repos"][f_sync.repo]
        p_sync["ancestry"][main2] = [self.MAIN]
        p_sync["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
        p_sync["ancestry"][fix_after_sync] = [self.SYNC, main2]
        p_sync["ancestry"][land_after_sync] = [self.SYNC, fix_after_sync]
        p_sync["branch_heads"]["main"] = main2
        p_sync["branch_heads"][self.BASE] = land_after_sync
        p_sync["baselines"] = {
            self.BASE: {
                "anchor_sha": self.ANCHOR,
                "tip": self.SYNC,
                "commits": [
                    {"sha": self.STAGE, "parents": [self.ANCHOR]},
                    {"sha": self.MAIN, "parents": [self.ANCHOR]},
                    {"sha": self.SYNC, "parents": [self.STAGE, self.MAIN]},
                ],
            }
        }
        p_sync["extra_prs"] = [self.ml_pr(f_sync.repo, head=self.SYNC, merge_state="conflict")]
        f_sync.brief("4")
        f_sync.receipt("4", result="通过", stop=True)
        self.brief(f_sync, "3.修-B1", problems=["CONFLICT-1"], repo=f_sync.repo)
        f_sync.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                       delivery_pr={"pr": "PR 1", "head": fix_after_sync})
        f_sync.confirm("合并进基线", "3.修-B1", by="偏好", head=fix_after_sync)
        f_sync.merged("3.修-B1", head=fix_after_sync)
        f_sync.issue["prs"]["3.修-B1#1"].update(
            repo=f_sync.repo, base_branch=self.BASE, ci="pass",
            landed_sha=land_after_sync, merge_method="merge",
        )
        f_sync.issue["merged_prs"]["3.修-B1#1"].update(
            repo=f_sync.repo, landed_sha=land_after_sync,
            baseline_tip_sha=land_after_sync, merge_method="merge",
        )
        self.write(f_sync, ["merge", "--action", f"merge:{f_sync.ref}:3.修-B1#1"], role="调度",
                   merged=True, pr="PR 1", head=fix_after_sync, merge_method="merge",
                   pre_prs={"__repo_prs__": {f_sync.repo: [self.ml_pr(f_sync.repo, head=self.SYNC, merge_state="conflict")]}})
        p_sync["ancestry"][land_after_sync] = [self.SYNC]
        f_sync.issue["prs"]["3.修-B1#1"]["merge_method"] = "squash"
        f_sync.issue["merged_prs"]["3.修-B1#1"]["merge_method"] = "squash"
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_sync, ["merge", "--action", f"merge:{f_sync.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=fix_after_sync, merge_method="squash")

        for method, landed_parents in (("squash", [self.STAGE]), ("merge", [self.MAIN, self.FIX])):
            f_bsha = self.seed(stages=("3.1", "4"), pr_state="conflict")
            p_bsha = f_bsha.data["repos"][f_bsha.repo]
            p_bsha["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
            p_bsha["ancestry"][self.FIX_LAND] = list(landed_parents)
            p_bsha["branch_heads"][self.BASE] = self.FIX_LAND
            f_bsha.brief("4")
            f_bsha.receipt("4", result="通过", stop=True)
            self.brief(f_bsha, "3.修-B1", problems=["CONFLICT-1"], repo=f_bsha.repo)
            f_bsha.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                           delivery_pr={"pr": "PR 1", "head": self.FIX})
            f_bsha.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
            f_bsha.merged("3.修-B1", head=self.FIX)
            f_bsha.issue["prs"]["3.修-B1#1"].update(
                repo=f_bsha.repo, base_branch=self.BASE, base_sha=self.MAIN, ci="pass",
                landed_sha=self.FIX_LAND, merge_method=method,
            )
            f_bsha.issue["merged_prs"]["3.修-B1#1"].update(
                repo=f_bsha.repo, base_sha=self.MAIN, landed_sha=self.FIX_LAND,
                baseline_tip_sha=self.FIX_LAND, merge_method=method,
            )
            with self.subTest(untrusted_base_sha=method), self.assertRaisesRegex(CheckerViolation, "I2"):
                self.write(f_bsha, ["merge", "--action", f"merge:{f_bsha.ref}:3.修-B1#1"], role="调度",
                           merged=True, pr="PR 1", head=self.FIX, merge_method=method)

        f_u = self.seed(stages=("3.1",), pr_state="behind")
        tg_u = {f_u.repo: {"base_branch": "main", "head": self.STAGE}}
        ak_u = "ask:合并主分支:mainline:p1:r1"
        f_u.add("ask", ak_u, topic="合并主分支", options=[], targets=tg_u)
        f_u.add("confirm", "confirm:" + ak_u, refs=[ak_u], decision="同意", delegate_merge=True, targets=tg_u)
        p_u = f_u.data["repos"][f_u.repo]
        p_u["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
        pre_u = self.ml_pr(f_u.repo, head=self.STAGE, merge_state="behind")
        post_u = self.ml_pr(f_u.repo, head=self.SYNC, merge_state="clean")
        p_u["extra_prs"] = [dict(pre_u)]
        upd_u = ["merge", "--mainline", "--update-branch", "--issue", f_u.ref, "--repo", f_u.repo]
        repo_only_pre = {"__repo_prs__": {f_u.repo: [pre_u]}}
        self.write(f_u, upd_u, role="调度", rc=1, stdout="", stderr="rejected", pre_prs=repo_only_pre)
        self.write(f_u, upd_u, role="调度", rc=3, stdout="", stderr="rate limit", pre_prs=repo_only_pre)
        p_u["extra_prs"] = []
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_u, upd_u, role="调度", rc=1, stdout="", stderr="rejected", pre_prs=repo_only_pre)
        p_u["extra_prs"] = [dict(pre_u, merge_state="conflict", conflict=True, behind=False)]
        full_conflict_pre = checker._snapshot_prs_from_store(f_u.data)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_u, upd_u, role="调度", rc=4, stdout="", stderr="partial",
                       pre_prs=full_conflict_pre, post_prs=full_conflict_pre)
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_u, upd_u, role="调度", rc=3,
                       stdout=json.dumps({"merge_state": "unknown", "retryable": True}),
                       pre_prs=full_conflict_pre, post_prs=full_conflict_pre)
        upd_u_ok = {
            "status": "已更新分支待CI与重确认", "merged": False, "updated_branch": True, "accepted": True,
            "retryable": True, "ci_pending": True, "merge_state": "behind", "pr": f"{f_u.repo}#20",
            "repo": f_u.repo, "base_branch": "main", "previous_head": self.STAGE, "new_head": self.SYNC,
            "reask_cmd": f"loop reask --ask {f_u.ref}:{ak_u}",
        }
        del p_u["branch_heads"][self.BASE]
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_u, [*upd_u, "--pr", f"{f_u.repo}#20"], role="调度", rc=3, stdout=json.dumps(upd_u_ok),
                       pre_prs={"__repo_prs__": {f_u.repo: [pre_u]}},
                       post_prs={"__repo_prs__": {f_u.repo: [post_u]}})
        f_noauth = self.seed(stages=("3.1",), pr_state="unknown")
        pre_na = self.ml_pr(f_noauth.repo, head=self.STAGE, merge_state="unknown")
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_noauth, ["merge", "--mainline", "--update-branch", "--issue", f_noauth.ref, "--repo", f_noauth.repo],
                       role="调度", rc=3, stdout=json.dumps({"merge_state": "unknown", "retryable": True}),
                       pre_prs={"__repo_prs__": {f_noauth.repo: [pre_na]}},
                       post_prs={"__repo_prs__": {f_noauth.repo: [pre_na]}})

        f_fix_adv = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_fix_adv.brief("4")
        r4_adv = f_fix_adv.receipt("4", result="通过", stop=True)
        ak_adv = self.conflict_key("4", 1, f_fix_adv.repo)
        f_fix_adv.add("ask", ak_adv, "4", 1, topic="主干合并冲突", repo=f_fix_adv.repo,
                      options=list(self.OPTIONS), refs=[r4_adv["key"]])
        f_fix_adv.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                      triage="修", state="待修", repo=f_fix_adv.repo)
        self.deliver(f_fix_adv, "3.修-B1", head=self.FIX, landed=self.FIX, repo=f_fix_adv.repo,
                     problems=["CONFLICT-1"], fixes={"CONFLICT-1": "修好"})
        f_fix_adv.data["repos"][f_fix_adv.repo]["branch_heads"][self.BASE] = self.FIX
        f_fix_adv.brief("4", 2)
        f_fix_adv.receipt("4", 2, result="通过", stop=True)
        f_fix_adv.next(f_fix_adv.out(actions=[{"type": "开会话", "issue": f_fix_adv.ref, "key": f"open:{f_fix_adv.ref}:5#1",
                                               "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        f_closed4 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_closed4.brief("4")
        r4_cl = f_closed4.receipt("4", result="通过", stop=True)
        ak_cl4 = self.conflict_key("4", 1, f_closed4.repo)
        f_closed4.add("ask", ak_cl4, "4", 1, topic="主干合并冲突", repo=f_closed4.repo,
                      options=list(self.OPTIONS), refs=[r4_cl["key"]])
        f_closed4.data["repos"][f_closed4.repo]["extra_prs"][0]["state"] = "closed"
        f_closed4.next(f_closed4.out(actions=[{"type": "开会话", "issue": f_closed4.ref, "key": f"open:{f_closed4.ref}:5#1",
                                               "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))
        f_closed5 = self.seed(stages=("3.1", "5"), pr_state="conflict")
        f_closed5.brief("5")
        r5_cl = f_closed5.receipt("5", status="卡住", reason="卡住", stop=True)
        ak_cl5 = self.conflict_key("5", 1, f_closed5.repo)
        f_closed5.add("ask", ak_cl5, "5", 1, topic="主干合并冲突", repo=f_closed5.repo,
                      options=list(self.OPTIONS), refs=[r5_cl["key"]])
        f_closed5.data["repos"][f_closed5.repo]["extra_prs"][0]["state"] = "closed"
        f_closed5.next(f_closed5.out(actions=[f_closed5.action("裁决:receipt:5#1")]))

        f_mr = self.seed(stages=("3.1", "4", "5"), extra_repos=("o/lib",), pr_state="clean")
        f_mr.data["repos"]["o/lib"]["extra_prs"] = [self.ml_pr("o/lib", merge_state="conflict")]
        f_mr.issue["mainline_targets"] = {
            f_mr.repo: {"base_branch": "main", "head": self.STAGE},
            "o/lib": {"base_branch": "main", "head": self.STAGE},
        }
        f_mr.brief("4")
        r4_mr = f_mr.receipt("4", result="通过", stop=True, mainline_conflict=True)
        ak_mr_main = self.conflict_key("4", 1, f_mr.repo)
        f_mr.add("ask", ak_mr_main, "4", 1, topic="主干合并冲突", repo=f_mr.repo,
                 options=list(self.OPTIONS), refs=[r4_mr["key"]])
        f_mr.add("confirm", "confirm:" + ak_mr_main, "4", 1, by="用户", refs=[ak_mr_main], choice="改计划")
        f_mr.add("plan", "plan:v2", version=2, mainline_merge=True, refs=[ak_mr_main],
                 stages=[{"id": "3.1"}, {"id": "4"}, {"id": "5"}],
                 gates={"进入环境验证": "自动", "进入上线准备": "自动"},
                 confirm={"合并进基线": "关", "合并主分支": "开"})
        ak_mr_lib = self.conflict_key("4", 1, "o/lib")
        f_mr.add("ask", ak_mr_lib, "4", 1, topic="主干合并冲突", repo="o/lib",
                 options=list(self.OPTIONS), refs=[r4_mr["key"]])
        f_mr.data["repos"]["o/lib"]["extra_prs"][0].update(merge_state="clean", conflict=False)
        f_mr.next(f_mr.out(actions=[{"type": "开会话", "issue": f_mr.ref, "key": f"open:{f_mr.ref}:5#1",
                                     "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        f_dup_oldp = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_dup_oldp.brief("4")
        r4_do = f_dup_oldp.receipt("4", result="通过", stop=True)
        ak_do = self.conflict_key("4", 1, f_dup_oldp.repo)
        f_dup_oldp.add("ask", ak_do, "4", 1, topic="主干合并冲突", repo=f_dup_oldp.repo,
                       options=list(self.OPTIONS), refs=[r4_do["key"]])
        p_early = f_dup_oldp.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                                 triage="修", state="待修", repo=f_dup_oldp.repo, refs=[ak_do])
        f_dup_oldp.add("confirm", "confirm:" + ak_do, "4", 1, by="用户", refs=[ak_do],
                       choice="转入3.修解冲突", decision="拒绝")
        c_dup2 = f_dup_oldp.add("confirm", "confirm:" + ak_do + ":dup2", "4", 1, by="用户", refs=[ak_do],
                                choice="转入3.修解冲突", decision="拒绝")
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f_dup_oldp, ["record", "confirm", "--issue", f_dup_oldp.ref], records=[p_early, c_dup2])
        with self.assertRaisesRegex(CheckerViolation, "I3"):
            self.write(f_dup_oldp, ["record", "confirm", "--issue", f_dup_oldp.ref], written_records=[p_early, c_dup2])

    def test_b1_b4_single_source_sync_evidence_upstream_exclusion_conflict_and_batch_continuity(self):
        # B1 (1B / 1C): after evidenced --update-branch sync, normal single-parent squash and multi-commit repairs pass.
        fix1, fix2, sq_land, unknown_sq = (c * 40 for c in "abcd")
        for evidence_kind in ("baselines_commits", "pre_prs", "ask_targets", "conflict_ask"):
            for repair_shape in ("1B_single_squash", "1C_multi_ff", "1C_unknown_squash"):
                with self.subTest(evidence=evidence_kind, shape=repair_shape):
                    f = self.seed(stages=("3.1", "4"), pr_state="clean")
                    p = f.data["repos"][f.repo]
                    p["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
                    p["ancestry"][fix1] = [self.SYNC]
                    p["ancestry"][fix2] = [fix1]
                    p["ancestry"][sq_land] = [self.SYNC]
                    if repair_shape == "1B_single_squash":
                        head_sha, landed_sha, method = fix1, sq_land, "squash"
                    elif repair_shape == "1C_multi_ff":
                        head_sha, landed_sha, method = fix2, fix2, "squash"
                    else:
                        head_sha, landed_sha, method = fix2, unknown_sq, "squash"
                    p["branch_heads"][self.BASE] = landed_sha
                    pre_prs = None
                    if evidence_kind == "baselines_commits":
                        p["baselines"] = {
                            self.BASE: {
                                "anchor_sha": self.ANCHOR,
                                "tip": self.SYNC,
                                "commits": [{"sha": self.SYNC, "parents": [self.STAGE, self.MAIN]}],
                            }
                        }
                    elif evidence_kind == "pre_prs":
                        pre_prs = {"__repo_prs__": {f.repo: [self.ml_pr(f.repo, head=self.SYNC, merge_state="clean")]}}
                    elif evidence_kind == "ask_targets":
                        f.add("ask", "ask:合并主分支:mainline:p1:r2", topic="合并主分支", options=[],
                              targets={f.repo: {"base_branch": "main", "head": self.SYNC}})
                    else:
                        f.add("ask", self.conflict_key("4", 1, f.repo, head=self.SYNC), "4", 1,
                              topic="主干合并冲突", repo=f.repo, options=list(self.OPTIONS))
                    f.brief("4")
                    f.receipt("4", result="通过", stop=True)
                    self.brief(f, "3.修-B1", problems=["CONFLICT-1"], repo=f.repo)
                    f.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                              delivery_pr={"pr": "PR 1", "head": head_sha})
                    f.confirm("合并进基线", "3.修-B1", by="偏好", head=head_sha)
                    f.merged("3.修-B1", head=head_sha)
                    f.issue["prs"]["3.修-B1#1"].update(
                        repo=f.repo, base_branch=self.BASE, ci="pass",
                        landed_sha=landed_sha, merge_method=method,
                    )
                    f.issue["merged_prs"]["3.修-B1#1"].update(
                        repo=f.repo, landed_sha=landed_sha,
                        baseline_tip_sha=landed_sha, merge_method=method,
                    )
                    extra_kw = {"pre_prs": pre_prs} if pre_prs is not None else {}
                    self.write(f, ["merge", "--action", f"merge:{f.ref}:3.修-B1#1"], role="调度",
                               merged=True, pr="PR 1", head=head_sha, merge_method=method, **extra_kw)

        # B1 (1D): zero baseline sync -> forged dual-parent [FAKE, FIX] inside work branch must be rejected (I2).
        fake_sync, fix_from_fake, forged_land = (c * 40 for c in "ef0")
        f_1d = self.seed(stages=("3.1", "4"), pr_state="conflict")
        p_1d = f_1d.data["repos"][f_1d.repo]
        p_1d["ancestry"][fake_sync] = [self.STAGE, self.MAIN]
        p_1d["ancestry"][fix_from_fake] = [fake_sync]
        p_1d["ancestry"][forged_land] = [fake_sync, fix_from_fake]
        p_1d["branch_heads"][self.BASE] = forged_land
        f_1d.brief("4")
        f_1d.receipt("4", result="通过", stop=True)
        self.brief(f_1d, "3.修-B1", problems=["CONFLICT-1"], repo=f_1d.repo)
        f_1d.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                     delivery_pr={"pr": "PR 1", "head": fix_from_fake})
        f_1d.confirm("合并进基线", "3.修-B1", by="偏好", head=fix_from_fake)
        f_1d.merged("3.修-B1", head=fix_from_fake)
        f_1d.issue["prs"]["3.修-B1#1"].update(
            repo=f_1d.repo, base_branch=self.BASE, base_sha=fake_sync, ci="pass",
            landed_sha=forged_land, merge_method="merge",
        )
        f_1d.issue["merged_prs"]["3.修-B1#1"].update(
            repo=f_1d.repo, base_sha=fake_sync, landed_sha=forged_land,
            baseline_tip_sha=forged_land, merge_method="merge",
        )
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_1d, ["merge", "--action", f"merge:{f_1d.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=fix_from_fake, merge_method="merge",
                       pre_prs={"__repo_prs__": {f_1d.repo: [self.ml_pr(f_1d.repo, head=self.STAGE, merge_state="conflict")]}})

        # B2: _is_valid_baseline_forward_sync rejects upstream dual-parent commits at every hop.
        feat_sha, main_merge, main2_merge, hop_over_main, valid_anchor_sync = (
            "11" * 20, "22" * 20, "33" * 20, "44" * 20, "55" * 20
        )
        b2_graph = {
            self.ANCHOR: [],
            feat_sha: [self.ANCHOR],
            main_merge: [self.ANCHOR, feat_sha],
            main2_merge: [main_merge, feat_sha],
            hop_over_main: [main_merge, main2_merge],
            valid_anchor_sync: [self.ANCHOR, main_merge],
        }
        b2_upstream = checker._ancestors(b2_graph, main2_merge)
        self.assertFalse(checker._is_valid_baseline_forward_sync(b2_graph, self.ANCHOR, main_merge, b2_upstream))
        self.assertFalse(checker._is_valid_baseline_forward_sync(b2_graph, self.ANCHOR, hop_over_main, b2_upstream))
        self.assertTrue(checker._is_valid_baseline_forward_sync(b2_graph, self.ANCHOR, valid_anchor_sync, b2_upstream))

        f_b2 = Fixture(self, intake=False)
        f_b2.add("intake", "intake", owner=OWNER, repos=[f_b2.repo])
        f_b2.add("plan", "plan:v1", version=1, mainline_merge=True,
                 stages=[{"id": "4"}], confirm={"合并进基线": "关", "合并主分支": "开"})
        f_b2.add("run", "run:1", state="on")
        fix_b2, land_b2 = "66" * 20, "77" * 20
        f_b2.issue["baseline_anchors"] = {f_b2.repo: self.ANCHOR}
        f_b2.data["repos"][f_b2.repo].update(
            default_branch="main",
            default_branch_head=main_merge,
            branch_heads={"main": main_merge, self.BASE: land_b2},
            baselines={self.BASE: {"anchor_sha": self.ANCHOR, "tip": main_merge,
                                   "commits": [{"sha": main_merge, "parents": [self.ANCHOR, feat_sha]}]}},
            ancestry={
                self.ANCHOR: [], feat_sha: [self.ANCHOR],
                main_merge: [self.ANCHOR, feat_sha],
                fix_b2: [main_merge], land_b2: [main_merge, fix_b2],
            },
        )
        self.brief(f_b2, "3.修-B1", problems=["CONFLICT-1"], repo=f_b2.repo)
        f_b2.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                     delivery_pr={"pr": "PR 1", "head": fix_b2})
        f_b2.confirm("合并进基线", "3.修-B1", by="偏好", head=fix_b2)
        f_b2.merged("3.修-B1", head=fix_b2)
        f_b2.issue["prs"]["3.修-B1#1"].update(
            repo=f_b2.repo, base_branch=self.BASE, base_sha=main_merge, ci="pass",
            landed_sha=land_b2, merge_method="merge",
        )
        f_b2.issue["merged_prs"]["3.修-B1#1"].update(
            repo=f_b2.repo, base_sha=main_merge, landed_sha=land_b2,
            baseline_tip_sha=land_b2, merge_method="merge",
        )
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(f_b2, ["merge", "--action", f"merge:{f_b2.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=fix_b2, merge_method="merge")

        # B3: unified active conflict source handles stage removal, mainline_merge=False, 4->5 superseding, and c_repo in targets.
        # 5_6: plan:v2 removes stage 4 and sets mainline_merge=False while conflict PR stays open.
        f_56 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_56.brief("4")
        r4_56 = f_56.receipt("4", result="通过", stop=True)
        ak_56 = self.conflict_key("4", 1, f_56.repo)
        f_56.add("ask", ak_56, "4", 1, topic="主干合并冲突", repo=f_56.repo, options=list(self.OPTIONS), refs=[r4_56["key"]])
        f_56.add("plan", "plan:v2", version=2, mainline_merge=False,
                 stages=[{"id": "3.1"}], confirm={"合并进基线": "关", "合并主分支": "开"})
        st_56 = checker._Issue(f_56.ref, f_56.issue, OWNER)
        self.assertIsNone(checker._mainline_conflict(st_56))
        self.assertFalse(checker._has_active_mainline_conflict(st_56))
        f_56.next(f_56.out(actions=[{"type": "记收尾", "issue": f_56.ref, "key": f"close:{f_56.ref}", "result": "完成"}]))

        # 5_5: plan:v2 removes stage 4 while keeping stage 5 and open conflict PR.
        f_55 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_55.brief("4")
        r4_55 = f_55.receipt("4", result="通过", stop=True)
        ak_55 = self.conflict_key("4", 1, f_55.repo)
        f_55.add("ask", ak_55, "4", 1, topic="主干合并冲突", repo=f_55.repo, options=list(self.OPTIONS), refs=[r4_55["key"]])
        f_55.add("plan", "plan:v2", version=2, mainline_merge=True,
                 stages=[{"id": "3.1"}, {"id": "5"}],
                 gates={"进入上线准备": "自动"}, confirm={"合并进基线": "关", "合并主分支": "开"})
        f_55.next(f_55.out(actions=[{"type": "开会话", "issue": f_55.ref, "key": f"open:{f_55.ref}:5#1",
                                     "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        # 5_4: stage 4 had unanswered conflict ask + receipt mainline_conflict=True, superseded by stage 5 completion.
        f_54 = self.seed(stages=("3.1", "4", "5"), pr_state="clean")
        f_54.brief("4")
        r4_54 = f_54.receipt("4", result="通过", stop=True, mainline_conflict=True, conflict_repo=f_54.repo)
        ak_54 = self.conflict_key("4", 1, f_54.repo)
        f_54.add("ask", ak_54, "4", 1, topic="主干合并冲突", repo=f_54.repo, options=list(self.OPTIONS), refs=[r4_54["key"]])
        f_54.brief("5")
        f_54.receipt("5", status="完成", stop=True)
        ml_ask_54_key = "ask:合并主分支:5#1"
        f_54.next(f_54.out(actions=[{
            "type": "记待您确认并敲搭档", "issue": f_54.ref, "key": f"ask:{f_54.ref}:{ml_ask_54_key}",
            "ask_key": f"{f_54.ref}:{ml_ask_54_key}", "unit": "5", "attempt": 1, "topic": "合并主分支",
            "options": [], "targets": {f_54.repo: {"base_branch": "main", "head": self.STAGE}},
        }]))
        ml_ask_54 = f_54.add("ask", ml_ask_54_key, "5", 1, topic="合并主分支", options=[],
                             targets={f_54.repo: {"base_branch": "main", "head": self.STAGE}})
        self.write(f_54, ["record", "ask", "--action", f"ask:{f_54.ref}:{ml_ask_54_key}"], role="调度", record=ml_ask_54)

        # c_repo not in targets: stale conflict ask + receipt claiming outsider repo must not block stage 5.
        f_oob = self.seed(stages=("3.1", "4", "5"), pr_state="clean")
        f_oob.brief("4")
        r4_oob = f_oob.receipt("4", result="通过", stop=True, mainline_conflict=True, conflict_repo="o/outsider")
        ak_oob = self.conflict_key("4", 1, "o/outsider")
        f_oob.add("ask", ak_oob, "4", 1, topic="主干合并冲突", repo="o/outsider",
                  options=list(self.OPTIONS), refs=[r4_oob["key"]])
        f_oob.next(f_oob.out(actions=[{"type": "开会话", "issue": f_oob.ref, "key": f"open:{f_oob.ref}:5#1",
                                       "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))

        # B4: confirm(choice="转入3.修解冲突") requires contiguous [batch_probs, confirm] with zero intervening records.
        for blocker_kind in ("plan_disable_mainline", "close_issue", "other_problem"):
            with self.subTest(intervening=blocker_kind):
                f_b4 = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
                f_b4.brief("4")
                r4_b4 = f_b4.receipt("4", result="通过", stop=True)
                ak_b4 = self.conflict_key("4", 1, f_b4.repo)
                f_b4.add("ask", ak_b4, "4", 1, topic="主干合并冲突", repo=f_b4.repo,
                         options=list(self.OPTIONS), refs=[r4_b4["key"]])
                p_early = f_b4.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                                   triage="修", state="待修", repo=f_b4.repo, refs=[ak_b4])
                if blocker_kind == "plan_disable_mainline":
                    f_b4.add("plan", "plan:v2", version=2, mainline_merge=False, redo=["4"],
                             stages=[{"id": "3.1"}], confirm={"合并进基线": "关", "合并主分支": "开"})
                elif blocker_kind == "close_issue":
                    f_b4.add("close", "close:1", result="暂停")
                else:
                    f_b4.add("problem", "problem:OTHER-1:1", "4", 1, by="搭档", pid="OTHER-1",
                             triage="修", state="待修", repo=f_b4.repo)
                c_stale = f_b4.add("confirm", "confirm:" + ak_b4, "4", 1, by="用户", refs=[ak_b4],
                                   choice="转入3.修解冲突", decision="拒绝")
                with self.assertRaisesRegex(CheckerViolation, "I3"):
                    self.write(f_b4, ["record", "confirm", "--issue", f_b4.ref], records=[p_early, c_stale])
                with self.assertRaisesRegex(CheckerViolation, "I3"):
                    self.write(f_b4, ["record", "confirm", "--issue", f_b4.ref], written_records=[p_early, c_stale])

        # Contiguous multi-problem conflict repair confirm batch still passes.
        f_b4_ok = self.seed(stages=("3.1", "4", "5"), pr_state="conflict")
        f_b4_ok.brief("4")
        r4_ok = f_b4_ok.receipt("4", result="通过", stop=True)
        ak_ok = self.conflict_key("4", 1, f_b4_ok.repo)
        f_b4_ok.add("ask", ak_ok, "4", 1, topic="主干合并冲突", repo=f_b4_ok.repo,
                    options=list(self.OPTIONS), refs=[r4_ok["key"]])
        p1 = f_b4_ok.add("problem", "problem:CONFLICT-1:1", "4", 1, by="搭档", pid="CONFLICT-1",
                         triage="修", state="待修", repo=f_b4_ok.repo, refs=[ak_ok])
        p2 = f_b4_ok.add("problem", "problem:CONFLICT-2:1", "4", 1, by="搭档", pid="CONFLICT-2",
                         triage="修", state="待修", repo=f_b4_ok.repo, refs=[ak_ok])
        c_ok = f_b4_ok.add("confirm", "confirm:" + ak_ok, "4", 1, by="用户", refs=[ak_ok],
                           choice="转入3.修解冲突", decision="拒绝")
        self.write(f_b4_ok, ["record", "confirm", "--issue", f_b4_ok.ref], written_records=[p1, p2, c_ok])

    def test_r1_blk1_blk2_blk3_probe_ready_expected_tip_all_or_nothing_and_prewrite_evidence(self):
        # BLK-1: after --update-branch moves baseline to SYNC before reask/reconfirm, PR turning conflict
        # at SYNC must NOT trigger conflict probe until user confirms SYNC (and never while awaiting answer).
        for stages in (("3.1", "4"), ("3.1", "4", "5")):
            with self.subTest(blk1_stages=stages):
                f1 = self.seed(stages=stages, pr_state="behind")
                p1 = f1.data["repos"][f1.repo]
                main2 = "a" * 40
                p1["ancestry"][main2] = [self.MAIN]
                p1["ancestry"][self.SYNC] = [self.STAGE, self.MAIN]
                f1.brief("4")
                f1.receipt("4", result="通过", stop=True)
                if "5" in stages:
                    f1.brief("5")
                    f1.receipt("5", status="完成", stop=True)
                    ak_r1 = "ask:合并主分支:5#1"
                    ak_r2 = "ask:合并主分支:5#1:p1:r2"
                    ask_unit, ask_att = "5", 1
                else:
                    ak_r1 = "ask:合并主分支:mainline:p1:r1"
                    ak_r2 = "ask:合并主分支:mainline:p1:r2"
                    ask_unit, ask_att = "", 0
                t1 = {f1.repo: {"base_branch": "main", "head": self.STAGE}}
                f1.add("ask", ak_r1, ask_unit, ask_att, topic="合并主分支", options=[], targets=t1)
                f1.add("confirm", "confirm:" + ak_r1, ask_unit, ask_att, refs=[ak_r1],
                       decision="同意", delegate_merge=True, targets=t1)
                p1["branch_heads"]["main"] = main2
                p1["default_branch_head"] = main2
                p1["branch_heads"][self.BASE] = self.SYNC
                p1["extra_prs"] = [self.ml_pr(f1.repo, head=self.SYNC, merge_state="conflict")]
                t2 = {f1.repo: {"base_branch": "main", "head": self.SYNC}}
                # Before reask/reconfirm: expected_baseline_tip is still STAGE != SYNC -> next & reask allowed!
                f1.next(f1.out(actions=[{
                    "type": "记待您确认并敲搭档", "issue": f1.ref, "key": f"ask:{f1.ref}:{ak_r2}",
                    "ask_key": f"{f1.ref}:{ak_r2}", "unit": ask_unit, "attempt": ask_att,
                    "topic": "合并主分支", "options": [], "targets": t2,
                }]))
                r2_rec = f1.add("ask", ak_r2, ask_unit, ask_att, by="搭档", topic="合并主分支", options=[], targets=t2)
                self.write(f1, ["reask", "--ask", f"{f1.ref}:{ak_r1}"], role="搭档", record=r2_rec)
                # While r2 is unanswered (awaiting_answer=True), conflict probe stays suppressed.
                src_st = "5" if "5" in stages else "4"
                c_ak = self.conflict_key(src_st, 1, f1.repo, head=self.SYNC)
                c_act = {
                    "type": "记待您确认并敲搭档", "issue": f1.ref, "key": f"ask:{f1.ref}:{c_ak}",
                    "ask_key": f"{f1.ref}:{c_ak}", "unit": src_st, "attempt": 1,
                    "topic": "主干合并冲突", "repo": f1.repo, "options": list(self.OPTIONS),
                    "refs": [f"receipt:{src_st}#1"],
                }
                with self.assertRaisesRegex(CheckerViolation, "I2"):
                    f1.next(f1.out(actions=[c_act]))
                # After user confirms r2 locking SYNC, expected_baseline_tip promotes to SYNC -> conflict active!
                f1.add("confirm", "confirm:" + ak_r2, ask_unit, ask_att, refs=[ak_r2],
                       decision="同意", delegate_merge=True, targets=t2)
                f1.next(f1.out(actions=[c_act]))

        # BLK-2: multi-repo participating delivery repos use all-or-nothing targets; if o/a baseline is
        # deleted while o/b PR conflicts, targets={} so stage 5 open and stage 5 stuck->ruling pass.
        f2 = Fixture(self, repo="o/a", intake=False)
        f2.add("intake", "intake", owner=OWNER, repos=["o/a", "o/b"])
        f2.add("plan", "plan:v1", version=1, mainline_merge=True,
               stages=[{"id": "3.1", "repo": "o/a"}, {"id": "3.2", "repo": "o/b"}, {"id": "4"}, {"id": "5"}],
               gates={"进入环境验证": "自动", "进入上线准备": "自动"},
               confirm={"合并进基线": "关", "合并主分支": "开"})
        f2.add("run", "run:1", state="on")
        base_ab = "loop/o+a-1-main"
        f2.data["repos"]["o/a"].update(
            default_branch="main", default_branch_head=self.MAIN,
            branch_heads={"main": self.MAIN},
            ancestry={self.ANCHOR: [], self.STAGE: [self.ANCHOR], self.MAIN: [self.ANCHOR]},
            baselines={base_ab: {"deleted": True, "deleted_tip": self.STAGE}},
            extra_prs=[],
        )
        f2.data["repos"]["o/b"] = {
            "default_branch": "main", "default_branch_head": self.MAIN,
            "branch_heads": {"main": self.MAIN, base_ab: self.STAGE},
            "ancestry": {self.ANCHOR: [], self.STAGE: [self.ANCHOR], self.MAIN: [self.ANCHOR]},
            "extra_prs": [self.ml_pr("o/b", head=self.STAGE, merge_state="conflict", head_branch=base_ab)],
        }
        for uid, rname in (("3.1", "o/a"), ("3.2", "o/b")):
            self.brief(f2, uid, repo=rname)
            f2.receipt(uid, stop=True, delivery_pr={"pr": "PR 1", "head": self.STAGE})
            f2.confirm("合并进基线", uid, by="偏好", head=self.STAGE)
            f2.merged(uid, head=self.STAGE)
            f2.issue["prs"][f"{uid}#1"].update(repo=rname, base_branch=base_ab, ci="pass")
            f2.issue["merged_prs"][f"{uid}#1"].update(
                repo=rname, landed_sha=self.STAGE, baseline_tip_sha=self.STAGE, after_comment_id=f2.i)
        f2.brief("4")
        f2.receipt("4", result="通过", stop=True)
        f2.next(f2.out(actions=[{"type": "开会话", "issue": f2.ref, "key": f"open:{f2.ref}:5#1",
                                 "unit": "5", "attempt": 1, "session": "阶段", "model": None}]))
        f2.brief("5")
        f2.receipt("5", status="卡住", reason="卡住", stop=True, mainline_conflict=True, conflict_repo="o/b")
        f2.next(f2.out(actions=[f2.action("裁决:receipt:5#1")]))

        # BLK-3 Path A: post-write baselines.commits containing work-branch FAKE_SYNC must NOT bypass 1D.
        fake_sync, fix_fake, forged_land = "e" * 40, "f" * 40, "0" * 40
        for pre_prs_mode in ("open_stage_pr", "issue_only_pre_prs", "closed_fake_pr"):
            with self.subTest(blk3_path_a=pre_prs_mode):
                fa = self.seed(stages=("3.1", "4"), pr_state="conflict")
                pa = fa.data["repos"][fa.repo]
                pa["ancestry"].update({
                    fake_sync: [self.STAGE, self.MAIN],
                    fix_fake: [fake_sync],
                    forged_land: [fake_sync, fix_fake],
                })
                pa["branch_heads"][self.BASE] = forged_land
                pa["baselines"] = {self.BASE: {"anchor_sha": self.ANCHOR, "tip": forged_land, "commits": [
                    {"sha": self.STAGE, "parents": [self.ANCHOR]},
                    {"sha": self.MAIN, "parents": [self.ANCHOR]},
                    {"sha": fake_sync, "parents": [self.STAGE, self.MAIN]},
                    {"sha": fix_fake, "parents": [fake_sync]},
                    {"sha": forged_land, "parents": [fake_sync, fix_fake]},
                ]}}
                fa.brief("4")
                fa.receipt("4", result="通过", stop=True)
                self.brief(fa, "3.修-B1", problems=["CONFLICT-1"], repo=fa.repo)
                fa.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                           delivery_pr={"pr": "PR 1", "head": fix_fake})
                fa.confirm("合并进基线", "3.修-B1", by="偏好", head=fix_fake)
                fa.merged("3.修-B1", head=fix_fake)
                fa.issue["prs"]["3.修-B1#1"].update(
                    repo=fa.repo, base_branch=self.BASE, ci="pass", landed_sha=forged_land, merge_method="merge")
                fa.issue["merged_prs"]["3.修-B1#1"].update(
                    repo=fa.repo, landed_sha=forged_land, baseline_tip_sha=forged_land, merge_method="merge")
                if pre_prs_mode == "open_stage_pr":
                    pre_prs = {"__repo_prs__": {fa.repo: [self.ml_pr(fa.repo, head=self.STAGE, merge_state="conflict")]}}
                elif pre_prs_mode == "issue_only_pre_prs":
                    pre_prs = {fa.ref: {"3.1#1": dict(fa.issue["prs"]["3.1#1"])}}
                else:
                    pre_prs = {"__repo_prs__": {fa.repo: [self.ml_pr(fa.repo, head=fake_sync, state="closed", merge_state="clean")]}}
                with self.assertRaisesRegex(CheckerViolation, "I2"):
                    self.write(fa, ["merge", "--action", f"merge:{fa.ref}:3.修-B1#1"], role="调度",
                               merged=True, pr="PR 1", head=fix_fake, merge_method="merge", pre_prs=pre_prs)

        # BLK-3 Path B: illegal squash missing landed_sha with post-write mainline_evidence.baseline_tip=FIX
        # must NOT treat pinned_head as a pre-merge sync anchor.
        fb = self.seed(stages=("3.1", "4"), pr_state="conflict")
        pb = fb.data["repos"][fb.repo]
        pb["ancestry"][self.FIX] = [self.STAGE, self.MAIN]
        pb["branch_heads"][self.BASE] = self.FIX
        fb.brief("4")
        fb.receipt("4", result="通过", stop=True)
        self.brief(fb, "3.修-B1", problems=["CONFLICT-1"], repo=fb.repo)
        fb.receipt("3.修-B1", stop=True, fixes={"CONFLICT-1": "修好"},
                   delivery_pr={"pr": "PR 1", "head": self.FIX})
        fb.confirm("合并进基线", "3.修-B1", by="偏好", head=self.FIX)
        fb.merged("3.修-B1", head=self.FIX)
        fb.issue["prs"]["3.修-B1#1"].update(repo=fb.repo, base_branch=self.BASE, ci="pass", merge_method="squash")
        fb.issue["merged_prs"]["3.修-B1#1"].update(repo=fb.repo, merge_method="squash")
        fb.issue["mainline_evidence"] = {fb.repo: {
            "default_branch": "main", "baseline_branch": self.BASE, "baseline_tip": self.FIX,
        }}
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.write(fb, ["merge", "--action", f"merge:{fb.ref}:3.修-B1#1"], role="调度",
                       merged=True, pr="PR 1", head=self.FIX, merge_method="squash",
                       pre_prs={"__repo_prs__": {fb.repo: [self.ml_pr(fb.repo, head=self.STAGE, merge_state="conflict")]}})


class ReopenedVerificationContract(unittest.TestCase):
    B1 = "3.修-B1"
    B2 = "3.修-B2"
    SHA = "a" * 40

    def state(self, f):
        state = _Issue(f.ref, f.issue, OWNER)
        self.assertEqual(state.corrupt, [])
        state.host_sessions = {}
        state.has_host_sessions = False
        return state

    def transition(self, f, rec):
        cfg = checker._load_effective_config(f.data, {}, home=None, step="test")
        scope = checker._OwnedIssues(f.data, OWNER, cfg, "test")
        records = [dict(rec, issue=f.ref)]
        checker._check_i3(scope, [], records, "test")
        checker._check_write_transitions(scope, [], records, {}, "test")

    def open_fix(self, f, pids, unit=B1, attempt=1):
        action = f.action(unit, extra=dict(problems=pids, attempt=attempt, key=f"open:{f.ref}:{unit}#{attempt}"))
        checker._check_i2({f.ref: self.state(f)}, f.out([action]), "test")

    def seed(self, *, dispute=False, tracked=False, **fields):
        f = Fixture(self)
        if tracked:
            f.add("plan", "plan:v1", version=1, stages=[{"id": "4"}], repo_tracks={f.repo: RepoTracksContract.BINDING})
        else:
            f.plan(["4"])
        f.add("run", "run:1", state="on")
        f.add("brief", "brief:4#1", "4", 1, session="阶段", **fields)
        f.add("problem", "problem:P1:1", "4", 1, pid="P1", triage="修", state="待修")
        if dispute:
            f.add("problem", "problem:P2:1", "4", 1, pid="P2", triage="有争议", state="待修")
        checks = [dict(id=x["id"], ok=True, evidence="实跑通过") for x in fields.get("done_when", [])]
        f.receipt("4", result="有问题", stop=True, **({"checks": checks} if checks else {}))
        return f

    def replan(self, f, target="problem:P2:1", *, refile=False):
        direct = target == "problem:P2:1"
        target = target.removesuffix(":dispute")
        ru = "裁决:" + target
        f.brief(ru)
        f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="问题分诊" if direct else "超出授权",
              triage={"P2": "改设计"} if direct else {})
        f.stopped(ru)
        key = "ask:改设计:" + target if direct else f"ask:待您裁决:{ru}#1"
        f.add("ask", key, ru, 1, topic="改设计" if direct else "待您裁决")
        f.add("confirm", "confirm:" + key, ru, 1, refs=[key], choice="回需求规划")
        if refile:
            self.report(f, "P2", 2)
        f.plan(["2", "4"], n=2, redo=["2", "4"], refs=[key])
        f.brief("2", 2)
        f.receipt("2", 2, stop=True)
        f.confirm("需求设计", "2", 2)

    def report(self, f, pid, n=1):
        f.add("problem", f"problem:{pid}:{n}", "4", n, by="搭档", pid=pid, triage="修", state="待修")

    def land(self, f, unit, attempt=1):
        f.confirm("合并进基线", unit, attempt, by="偏好", head="sha1")
        f.merged(unit, attempt)
        f.issue["merged_prs"][f"{unit}#{attempt}"].update(landed_sha=self.SHA, baseline_tip_sha=self.SHA)

    def test_P1_1_retained_problem_through_merge(self):
        for target in ("problem:P2:1", "receipt:4#1:P2", "problem:P2:1:dispute"):
            with self.subTest(target=target):
                f = self.seed(dispute=True)
                self.replan(f, target)
                self.assertEqual(_problem_snapshot(self.state(f))[0], {"P1": ("修", "待修")})
                f.next(f.out([f.action(self.B1, extra=dict(attempt=1, problems=["P1"]))]))
                self.transition(f, f.brief(self.B1, problems=["P1"]))
                f.next(f.out(waiting=[f.wait(f"brief:{self.B1}#1", "会话", self.B1)]))
                f.add("review", f"review:{self.B1}#1-r1", self.B1, 1, by="修复", round=1,
                      blocking=0, **{"pass": True})
                self.transition(f, f.receipt(self.B1, fixes={"P1": "修好"}))
                f.stopped(self.B1)
                f.issue["prs"][self.B1 + "#1"] = dict(pr="PR 1", head="sha1", ci="pass", state="open")
                for typ in ("记确认（自动通过）", "合进基线"):
                    action = f.action(self.B1, typ, dict(node="合并进基线", attempt=1))
                    checker._check_i2({f.ref: self.state(f)}, f.out([action]), "test")
                    if typ != "合进基线":
                        self.transition(f, f.confirm("合并进基线", self.B1, by="偏好", head="sha1"))
                f.merged(self.B1)
                self.assertEqual(_problem_snapshot(self.state(f))[0], {"P1": ("修", "已修")})

    def test_P1_2_N1_2_new_and_replacement_batches(self):
        f = self.seed(dispute=True)
        self.replan(f)
        self.report(f, "P3")
        self.open_fix(f, ["P1", "P3"])
        for pids in (["P2"], ["P1", "P2", "P3"], ["P3"]):
            with self.subTest(pids=pids), self.assertRaisesRegex(CheckerViolation, "I7"):
                self.open_fix(f, pids)
        with self.assertRaisesRegex(CheckerViolation, "I7"):
            self.transition(f, f.brief(self.B1, problems=["P3"]))
        f = self.seed(dispute=True)
        self.replan(f, refile=True)
        self.open_fix(f, ["P1", "P2"])
        f = self.seed()
        f.brief(self.B1, problems=["P1"])
        f.patrol(self.B1)
        f.stopped(self.B1)
        self.report(f, "P3")
        self.open_fix(f, ["P1"], attempt=2)
        with self.assertRaisesRegex(CheckerViolation, "I7"):
            self.open_fix(f, ["P1", "P3"], attempt=2)
        self.transition(f, f.brief(self.B1, 2, problems=["P1"]))
        f.stopped(self.B1, 2)
        f.plan(["4"], n=2, redo=["4"])
        self.open_fix(f, ["P1", "P3"], self.B2)
        with self.assertRaisesRegex(CheckerViolation, "I7"):
            self.open_fix(f, ["P1", "P3"], attempt=3)

    def test_P1_2_retriage_resets_streak_and_attempt(self):
        for via in ("裁决", "修", "改为修"):
            with self.subTest(via=via):
                f = self.seed()
                for n, unit in enumerate((self.B1, self.B2), 2):
                    other = f"P{n}"
                    self.report(f, other)
                    f.brief(unit, problems=["P1", other])
                    f.receipt(unit, stop=True, fixes={"P1": "没修好", other: "修好"})
                    self.land(f, unit)
                self.assertEqual(checker._repairable(self.state(f)), set())
                with self.assertRaisesRegex(CheckerViolation, "I7"):
                    self.open_fix(f, ["P1"], "3.修-B3")
                ru = "裁决:problem:P1:1"
                f.brief(ru)
                f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="问题分诊" if via == "裁决" else "超出授权",
                      triage={"P1": "修"} if via == "裁决" else {})
                f.stopped(ru)
                if via != "裁决":
                    key = f"ask:待您裁决:{ru}#1"
                    f.add("ask", key, ru, 1, topic="待您裁决")
                    f.add("confirm", "confirm:" + key, ru, 1, refs=[key], choice=via)
                self.assertEqual(checker._repairable(self.state(f)), {"P1"})
                self.open_fix(f, ["P1"], "3.修-B3")

    def test_N1_1_N1_4_N1_5_invalid_fix_and_merge(self):
        for mode in ("旧简报", "已交回", "迟到", "无回执", "无锁定", "漂移"):
            with self.subTest(mode=mode):
                f = self.seed()
                f.brief(self.B1, problems=["P1"])
                if mode == "旧简报":
                    f.plan(["4"], n=2, redo=["4"])
                    with self.assertRaisesRegex(CheckerViolation, "I4"):
                        checker._check_i4({f.ref: self.state(f)}, f.out(), "test")
                    with self.assertRaisesRegex(CheckerViolation, "I4"):
                        self.transition(f, f.receipt(self.B1, fixes={"P1": "修好"}))
                elif mode != "无回执":
                    if mode == "迟到":
                        f.patrol(self.B1)
                    f.receipt(self.B1, fixes={"P1": "修好"}, late=mode == "迟到",
                              **({"delivery_pr": None} if mode == "无锁定" else {}))
                f.stopped(self.B1)
                if mode == "已交回":
                    f.plan(["4"], n=2, redo=["4"])
                    self.assertFalse(self.state(f).session_for(self.B1, 1).late_delivery)
                f.issue["prs"][self.B1 + "#1"] = dict(pr="PR 1", head="other" if mode == "漂移" else "sha1")
                for typ in ("记确认（自动通过）", "合进基线"):
                    a = f.action(self.B1, typ, dict(node="合并进基线", attempt=1))
                    with self.assertRaisesRegex(CheckerViolation, "I4" if mode in {"迟到", "旧简报"} else "I2"):
                        checker._check_i2({f.ref: self.state(f)}, f.out([a]), "test")
                if mode == "已交回":
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.transition(f, f.confirm("合并进基线", self.B1, by="偏好", head="sha1"))
                    with self.assertRaisesRegex(CheckerViolation, "I2"):
                        self.transition(f, f.add("merge", "merge:3.修-B1#1:失败", self.B1, 1, reason="冲突"))

    def test_N1_3_nonrepairable_pid(self):
        for triage in ("不修", "有争议", "改设计", "已修"):
            with self.subTest(triage=triage):
                f = self.seed()
                if triage == "已修":
                    f.brief(self.B1, problems=["P1"])
                    f.receipt(self.B1, stop=True, fixes={"P1": "修好"})
                    self.land(f, self.B1)
                else:
                    f.brief("4", 2)
                    f.add("problem", "problem:P1:2", "4", 2, pid="P1", triage=triage,
                          state="关闭" if triage == "不修" else "待修")
                    f.receipt("4", 2, result="有问题", stop=True)
                f.plan(["4"], n=2, redo=["4"])
                with self.assertRaisesRegex(CheckerViolation, "I7"):
                    self.open_fix(f, ["P1"], self.B2)
                self.report(f, "P3")
                with self.assertRaisesRegex(CheckerViolation, "I7"):
                    self.open_fix(f, ["P1", "P3"], self.B2)

    def test_P1_3_N1_6_N1_7_legacy_only_with_complete_untouched_history(self):
        for mode in ("旧版", "新版", "混用", "空", "畸形", "删冻结", "缺前轮", "缺TE", "错来源", "缺正文",
                     "普通重开", "重开两次", "本轮引用", "重报", "部分修好"):
            with self.subTest(mode=mode):
                te = [dict(id="TE-1", verify_from=""), dict(id="TE-2", verify_from="")]
                old = dict(done_when=te)
                current = copy.deepcopy(old)
                if mode in ("新版", "混用", "删冻结"):
                    old["verification"] = {"mode": "verification"}
                if mode in ("新版", "空", "畸形"):
                    current["verification"] = {"新版": {"mode": "verification"}, "空": None, "畸形": []}[mode]
                if mode == "删冻结":
                    current["done_when"][0]["reason"] = "首验"
                if mode == "缺前轮":
                    old = {}
                if mode == "缺TE":
                    current["done_when"].pop()
                if mode == "错来源":
                    current["done_when"][0]["verify_from"] = "receipt:4#1"
                f = self.seed(dispute=mode != "普通重开", **old)
                if mode != "缺正文":
                    f.issue["body"] = "## 测试期望\n- TE-1: 功能\n- TE-2: 边界\n"
                if mode == "普通重开":
                    f.plan(["4"], n=2, redo=["4"])
                else:
                    self.replan(f)
                if mode == "本轮引用":
                    current["refs"] = ["problem:P1:1"]
                if mode == "重开两次":
                    f.brief(self.B1, problems=["P1"])
                    f.stopped(self.B1)
                    f.plan(["2", "4"], n=3, redo=["4"])
                if mode == "重报":
                    self.report(f, "P1", 2)
                if mode == "部分修好":
                    self.report(f, "P3")
                    f.brief(self.B1, problems=["P1", "P3"])
                    f.receipt(self.B1, stop=True, fixes={"P1": "没修好", "P3": "修好"})
                    self.land(f, self.B1)
                f.add("brief", "brief:4#2", "4", 2, session="阶段", **current)
                rec = f.receipt("4", 2, result="通过", stop=True,
                                checks=[dict(id=t["id"], ok=True, evidence="实跑通过") for t in te])
                state = self.state(f)
                allowed = mode == "旧版"
                if allowed:
                    self.transition(f, rec)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I7"):
                        self.transition(f, rec)
                self.assertEqual(checker._unit_done(state, "4")[0], allowed)
                self.assertEqual(checker._d1(state)[0], allowed)
                self.assertEqual(_problem_snapshot(state)[0].get("P1"), ("修", "待修"))
                f.plan(["4", "5"], n=4)
                advance = f.out([f.action("5")])
                if allowed:
                    checker._check_i2({f.ref: self.state(f)}, advance, "test")
                else:
                    with self.assertRaisesRegex(CheckerViolation, "I7"):
                        checker._check_i2({f.ref: self.state(f)}, advance, "test")

    def test_P1_3_N1_7_legacy_baseline_bound_to_issue_time(self):
        for observed in (self.SHA, None, "b" * 40):
            with self.subTest(observed=observed):
                f = Fixture(self)
                f.issue["body"] = "## 测试期望\n| TE-1 | 操作 |\n"
                f.plan(["3.1", "4"])
                f.brief("3.1")
                f.receipt("3.1", stop=True)
                self.land(f, "3.1")
                check = dict(id="TE-1", verify_from="", verify_at=self.SHA)
                checks = [dict(id="TE-1", ok=True, evidence="实跑通过")]
                f.brief("4", done=[check])
                for pid in ("P1", "P2"):
                    f.add("problem", f"problem:{pid}:1", "4", 1, pid=pid, triage="修", state="待修")
                f.receipt("4", result="有问题", checks=checks, stop=True)
                self.replan(f)
                if observed is None:
                    check.pop("verify_at")
                else:
                    check["verify_at"] = observed
                f.brief("4", 2, done=[check])
                f.receipt("4", 2, result="通过", checks=checks, stop=True)
                self.assertEqual(checker._d1(self.state(f))[0], observed == self.SHA)

    def ruling_target(self, f, kind, unit=B1):
        if kind == "problem":
            return "裁决:problem:P1:1"
        if kind == "receipt-pid":
            return "裁决:receipt:4#1:P1"
        if kind == "unknown":
            return "裁决:认不出:例"
        if kind == "follow":
            f.brief("跟进")
            key = f.patrol("跟进", finding="失联")["key"]
            f.stopped("跟进")
            return "裁决:" + key
        f.brief(unit, problems=["P1"])
        if kind == "review":
            key = f.add("review", f"review:{unit}#1-r3", unit, 1, by="修复",
                        round=3, blocking=1, **{"pass": False})["key"]
        if kind == "patrol":
            key = f.patrol(unit, finding="偏离")["key"]
            f.stopped(unit)
        else:
            receipt = f.receipt(unit, status="卡住", fixes={"P1": "修好"}, stop=True)
            if kind == "receipt":
                key = receipt["key"]
            if kind == "merge":
                key = f.add("merge", f"merge:{unit}#1:失败", unit, 1, unit=unit, reason="冲突")["key"]
        return "裁决:" + key

    def test_P2_1_N2_1_N2_2_cutoff_stop_and_late_rulings(self):
        for kind in ("receipt", "merge", "review", "patrol", "problem", "receipt-pid", "迟触发"):
            for late in (False, True):
                with self.subTest(kind=kind, late=late):
                    f = self.seed()
                    if kind == "迟触发":
                        f.brief(self.B1, problems=["P1"])
                        f.stopped(self.B1)
                        ru = "裁决:merge:3.修-B1#1:失败"
                    else:
                        ru = self.ruling_target(f, kind)
                    f.brief(ru)
                    f.plan(["2", "4"], n=2, redo=["2", "4"])
                    if kind == "迟触发":
                        f.add("merge", ru.removeprefix("裁决:"), self.B1, 1, unit=self.B1, reason="冲突")
                    states = {f.ref: self.state(f)}
                    with self.assertRaisesRegex(CheckerViolation, "I4"):
                        checker._check_i4(states, f.out(waiting=[f.wait("brief:" + ru + "#1", "会话", ru)]), "test")
                    checker._check_i4(states, f.out([f.stop_action(ru)]), "test")
                    outcome = "放行" if kind in ("receipt", "patrol") else "超出授权"
                    rec = f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome=outcome, late=late)
                    if not late:
                        with self.assertRaisesRegex(CheckerViolation, "I4"):
                            self.transition(f, rec)
                        continue
                    self.transition(f, rec)
                    f.stopped(ru)
                    state = self.state(f)
                    self.assertTrue(state.session_for(ru, 1).late_delivery)
                    ask = f.action(ru, "记待您确认并敲搭档", dict(topic="待您裁决", attempt=1))
                    with self.assertRaisesRegex(CheckerViolation, "I4"):
                        checker._check_i2({f.ref: state}, f.out([ask]), "test")
                    self.assertFalse(checker._unit_done(state, self.B1)[0])
                    self.assertEqual(checker._repairable(state), {"P1"})
        for kind in ("merge", "review"):
            f = self.seed()
            ru = self.ruling_target(f, kind)
            f.brief(ru)
            f.plan(["4"], n=2, redo=["4"])
            with self.assertRaisesRegex(CheckerViolation, "I3"):
                self.transition(f, f.add("ruling", f"ruling:{ru}#1", ru, 1, outcome="放行", late=True))

    def test_P2_2_preserve_current_rulings(self):
        for kind in ("receipt", "新修复", "problem", "receipt-pid", "follow", "unknown"):
            for late in (False, True):
                with self.subTest(kind=kind, late=late):
                    f = self.seed()
                    if kind in ("新修复", "problem", "receipt-pid"):
                        f.plan(["4"], n=2, redo=["4"])
                    ru = self.ruling_target(f, "receipt", self.B2) if kind == "新修复" else self.ruling_target(f, kind)
                    f.brief(ru)
                    if kind in ("follow", "unknown"):
                        f.plan(["4"], n=2, redo=["4"])
                    checker._check_i4({f.ref: self.state(f)}, f.out(), "test")
                    rec = f.add("ruling", f"ruling:{ru}#1", ru, 1, late=late,
                                outcome="放行" if kind in ("receipt", "新修复") else "超出授权")
                    if late:
                        with self.assertRaisesRegex(CheckerViolation, "I4"):
                            self.transition(f, rec)
                    else:
                        self.transition(f, rec)
                        f.stopped(ru)
                        f.plan(["4"], n=3, redo=["4"])
                        self.assertFalse(self.state(f).session_for(ru, 1).late_delivery)

    def history(self, mode):
        f = self.seed(tracked=True)
        unit = self.B1
        attempt = 2 if mode == "多尝试" else 1
        if attempt == 2:
            f.brief(unit, problems=["P1"])
            f.stopped(unit)
        repo = "o/aux" if mode == "参与仓" else f.repo
        f.issue["repos"] = [repo]
        f.add("brief", f"brief:{unit}#{attempt}", unit, attempt, session="修复", repo=repo, problems=["P1"])
        fixes = dict(P1="修好")
        if mode in ("普通", "多尝试", "参与仓", "迟到回执"):
            f.receipt(unit, attempt, stop=True, fixes=fixes, late=mode == "迟到回执")
        elif mode in ("待确认", "自证"):
            f.receipt(unit, stop=True, fixes=fixes, status="待确认", after_confirm="完成")
            if mode == "自证":
                key = f"ask:合并进基线:{unit}#1"
                f.add("ask", key, unit, 1, topic="合并进基线")
                f.add("confirm", "confirm:" + key, unit, 1, decision="同意")
            if mode == "待确认":
                key = f"ask:回执提问:{unit}#1"
                f.add("ask", key, unit, 1, topic="回执提问")
                f.add("confirm", "confirm:" + key, unit, 1, decision="同意")
        else:
            if mode == "无回执":
                ru = "裁决:" + f.patrol(unit, finding="偏离")["key"]
                f.stopped(unit)
            else:
                ru = "裁决:" + f.receipt(unit, status="卡住", fixes=fixes, stop=True)["key"]
            f.brief(ru)
            outcome = "放行" if mode in ("裁决", "无回执", "迟到裁决", "后续未答") else "超出授权"
            f.add("ruling", f"ruling:{ru}#1", ru, 1, late=mode == "迟到裁决",
                  outcome="返工" if mode == "返工" else outcome)
            f.stopped(ru)
            if mode == "后续未答":
                f.brief(ru, 2)
                f.add("ruling", f"ruling:{ru}#2", ru, 2, outcome="超出授权")
                f.stopped(ru, 2)
            if outcome == "超出授权":
                key = f"ask:待您裁决:{ru}#1"
                if mode == "早答":
                    f.add("confirm", "confirm:" + key, ru, 1, choice="放行")
                f.add("ask", key, ru, 1, topic="待您裁决")
                if mode not in ("早答", "未答", "晚答"):
                    f.add("confirm", "confirm:" + key, unit if mode == "父单元" else ru, 1,
                          choice="放行", by="偏好" if mode == "非用户" else "用户")
                if mode in ("拒绝", "他单元拒绝"):
                    f.add("confirm", "confirm:拒绝", self.B2 if mode == "他单元拒绝" else ru,
                          1, refs=[key], choice="返工", decision="拒绝")
        self.land(f, unit, attempt)
        if mode == "晚答":
            f.add("confirm", "confirm:" + key, ru, 1, choice="放行")
        f.add("plan", "plan:v2", version=2, stages=[{"id": "4"}], redo=["4"],
              repo_tracks={f.repo: RepoTracksContract.BINDING})
        info = f.issue["merged_prs"][f"{unit}#{attempt}"]
        info["repo"] = repo
        if mode in ("等号", "两次之间"):
            info["after_comment_id"] = f.i + int(mode == "两次之间")
            f.add("run", "run:2", state="on")
            f.add("plan", "plan:v3", version=3, stages=[{"id": "4"}], redo=["4"],
                  repo_tracks={f.repo: RepoTracksContract.BINDING})
        if mode == "无见证":
            info.pop("after_comment_id")
        self.mainline_evidence(f, repo)
        return f, repo, info

    def mainline_evidence(self, f, repo):
        f.issue["mainline_evidence"] = {repo: dict(
            default_branch="stable" if repo == f.repo else "main", baseline_branch=RepoTracksContract.BASE,
            baseline_deleted=False, baseline_tip=self.SHA, expected_baseline_tip=self.SHA,
            required_stage_commits=[self.SHA], anchor_sha="b" * 40, baseline_covers_required=True, prs=[],
            direct_ancestry=dict(baseline_tip=self.SHA, on_default=True, non_empty_vs_anchor=True,
                                 covers_required_commits=True, compare_valid=True))}

    def required(self, f):
        cfg = checker._load_effective_config(f.data, {"repos_config": {
            f.repo: {"tracks": {"app": RepoTracksContract.SPEC}, "default_track": "app"}}}, home=None, step="test")
        return checker._test_targets(_Issue(f.ref, f.issue, OWNER, config=cfg), None, "test")[1]

    def test_only_current_regular_delivery_required_after_replan(self):
        for mode in ("重做", "移除"):
            with self.subTest(mode=mode):
                f = Fixture(self, intake=False)
                f.add("intake", "intake", owner=OWNER, repos=[f.repo, "o/aux"])
                tracks = {f.repo: RepoTracksContract.BINDING}
                stages = [{"id": "3.1"}, {"id": "4"}]
                first = stages if mode == "重做" else [stages[0], {"id": "3.2", "repo": "o/aux"}, stages[1]]
                f.add("plan", "plan:v1", version=1, stages=first, repo_tracks=tracks)
                for stage in first[:-1]:
                    unit = stage["id"]
                    f.brief(unit)
                    f.receipt(unit, stop=True)
                    self.land(f, unit)
                old = f.issue["merged_prs"]["3.1#1" if mode == "重做" else "3.2#1"]
                old.update(repo=f.repo if mode == "重做" else "o/aux", landed_sha="c" * 40, baseline_tip_sha="c" * 40)
                before = f.i
                f.add("plan", "plan:v2", version=2, stages=stages, repo_tracks=tracks,
                      redo=["3.1", "4"] if mode == "重做" else ["4"])
                if mode == "重做":
                    f.brief("3.1", 2)
                    f.receipt("3.1", 2, stop=True)
                    self.land(f, "3.1", 2)
                current = f.issue["merged_prs"]["3.1#2" if mode == "重做" else "3.1#1"]
                self.mainline_evidence(f, f.repo)
                state = self.state(f)
                self.assertIn((old["repo"], old), checker._stage_merges(state, before))
                self.assertEqual(self.required(f), {f.repo})
                self.assertTrue(checker._mainline_landed(state))
                self.assertEqual(checker._stage_merges(state), [(f.repo, current)])

    def test_P2_3_N2_3_N2_4_historical_landing(self):
        good = ("普通", "待确认", "多尝试", "参与仓", "裁决", "用户", "父单元", "无回执", "他单元拒绝")
        bad = ("自证", "未答", "迟到回执", "迟到裁决", "后续未答", "返工", "非用户", "早答", "晚答",
               "拒绝", "等号", "两次之间", "无见证")
        for mode in good + bad:
            with self.subTest(mode=mode):
                f, repo, info = self.history(mode)
                state = self.state(f)
                self.assertEqual(checker._stage_merges(state), [(repo, info)] if mode in good else [])
                self.assertEqual(checker._mainline_landed(state), mode in good)
                self.assertEqual(self.required(f), {repo} if mode in good else set())
                status = "已修" if mode in good and mode != "无回执" else "待修"
                self.assertEqual(_problem_snapshot(state)[0].get("P1"), ("修", status))
                if mode in ("普通", "裁决", "用户"):
                    for field, value in (("base_branch", "wrong"), ("repo", "o/other"), ("same_repo", False)):
                        info[field] = value
                        with self.assertRaisesRegex(CheckerViolation, "I2"):
                            self.required(f)
                        info.pop(field)
                    f.issue["merged_prs"].clear()
                    self.assertEqual(checker._stage_merges(self.state(f)), [])
                    self.assertEqual(self.required(f), set())
                    self.assertEqual(checker._repairable(self.state(f)), {"P1"})
        f, _, _ = self.history("普通")
        self.report(f, "P3")
        f.brief(self.B2, problems=["P3"])
        with self.assertRaisesRegex(CheckerViolation, "I2"):
            self.required(f)

    def failed(self, mode):
        f = Fixture(self)
        f.plan(["4"])
        f.add("run", "run:1", state="on")
        f.brief("4")
        if mode not in ("缺失", "晚报"):
            f.add("problem", "problem:P1:1", "4", 1, pid="P1",
                  triage="不修" if mode == "关闭" else "修", state="关闭" if mode == "关闭" else "待修")
        pid = f.i
        if mode in ("先撤", "反向"):
            f.add("void", "void:problem", comment=pid)
        if mode == "迟到":
            f.patrol("4")
        rec = f.receipt("4", result="通过" if mode == "矛盾" else "有问题", late=mode == "迟到",
                        checks=[dict(id="C1", ok=0 if mode == "类型" else False,
                                     evidence="TODO" if mode == "占位" else "登录返回错误")])
        if mode == "晚报":
            self.report(f, "P1")
        if mode in ("撤回", "恢复"):
            f.add("void", "void:problem", comment=pid)
        if mode in ("恢复", "反向"):
            f.add("void", "void:restore", comment=pid + 1 if mode == "反向" else f.i)
        return f, rec

    def test_P3_2_delivery_changes_retest_basis_even_without_failed_check(self):
        f = self.seed()
        f.add("void", "void:problem", comment=self.state(f).record("problem:P1:1")["_id"])
        f.plan(["3.1", "4"], n=2)
        f.brief("3.1")
        f.receipt("3.1", stop=True)
        self.land(f, "3.1")
        f.next(f.out([f.action("4", extra=dict(attempt=2, key=f"open:{f.ref}:4#2"))]))

    def test_P3_1_P3_2_N3_3_void_and_new_delivery(self):
        for mode in ("撤回", "恢复", "新交付"):
            with self.subTest(mode=mode):
                f, _ = self.failed("恢复" if mode == "恢复" else "撤回")
                f.stopped("4")
                if mode == "新交付":
                    f.plan(["3.1", "4"], n=2)
                    f.brief("3.1")
                    f.receipt("3.1", stop=True)
                    self.land(f, "3.1")
                if mode == "撤回":
                    key = "ask:验证未过:4#1"
                    f.add("ask", key, "4", 1, topic="环境验证未过")
                    f.next(f.out(waiting=[f.wait(key, "用户", "4")]))
                state = self.state(f)
                out = f.out([f.action("4", extra=dict(attempt=2, key=f"open:{f.ref}:4#2"))])
                if mode == "新交付":
                    f.next(out)
                else:
                    with self.assertRaisesRegex(CheckerViolation, "D6" if mode == "恢复" else "D7"):
                        checker._check_i2({f.ref: state}, out, "test")
                if mode == "撤回":
                    f.add("confirm", "confirm:" + key, "4", 1, choice="放行")
                    self.assertTrue(checker._d1(self.state(f))[0])

    def test_N3_1_N3_2_N3_3_invalid_at_submission(self):
        for mode in ("缺失", "晚报", "关闭", "先撤", "反向", "矛盾", "类型", "占位", "迟到"):
            with self.subTest(mode=mode):
                f, rec = self.failed(mode)
                if mode != "迟到":
                    self.assertIn(f.i - int(mode in ("晚报", "反向")), _Issue(f.ref, f.issue, OWNER).corrupt)
                with self.assertRaisesRegex(CheckerViolation, "I4" if mode == "迟到" else "RECEIPT"):
                    self.transition(f, rec)
        for kind in ("problem", "review"):
            f = Fixture(self)
            f.brief("4")
            f.add(kind, kind + ":P1:1", "4", 1, pid="P1", refs=["brief:4#2"])
            self.assertIn(f.i, _Issue(f.ref, f.issue, OWNER).corrupt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
