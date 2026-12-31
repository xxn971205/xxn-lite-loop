"""Isolated external host example. No live group or user configuration."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gate.cli_worker import scrub_hermetic_env
from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop import commands_session, follow, forge_factory, loop
from xxn_lite_loop.action_recheck import fold_issue_for_command
from xxn_lite_loop.write_log import file_lock
from gate.tests.test_follow_media_v32 import SAMPLE_PNG, _image_msg_resp, _make_fetch_args
from xxn_lite_loop.config_schema import validate_preferences_mapping
from xxn_lite_loop.design_validate import ValidationError
from xxn_lite_loop.host_sessions import FileHostSessionStore
from gate.scenarios.run_scenarios import Harness, OWNER, fold_issue, ROLE_PARTNER, ROLE_SCHED, _plan_md, _run_md


class ExternalFollow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = Harness(Path(tmp.name))
        self.preferences = self.h.loop_home / "preferences.yaml"
        self.tasks = {}
        self.reads = self.h.dir / "reads"
        self.reader = self.h.dir / "reader.py"
        self.sender = self.h.dir / "sender.py"
        self.sender.write_text(
            """import json, pathlib, sys
with pathlib.Path("sent").open("a") as log:
    log.write(json.dumps(json.load(sys.stdin)) + "\\n")
print(json.dumps({"message_id":"om_sent"}))
""",
            encoding="utf-8",
        )
        self.reader.write_text(
            r"""import json, os, pathlib, sys
req = json.load(sys.stdin)
with pathlib.Path(__file__).with_name('reads').open('a') as log:
    log.write('x')
if mode := os.environ.get('XXN_LOOP_TEST_CLOCK_MODE'):
    with pathlib.Path(__file__).with_name(mode + '.poll').open('a') as log:
        log.write('x')
if req['operation'] == 'get_message':
    img = dict(message_id=req['message_id'], chat_id='oc_test_1', msg_type='image',
               body={'content': json.dumps({'image_key': 'img_demo'})})
    print(json.dumps({'data': {'items': [img]}}))
elif req['operation'] == 'download_resource':
    pathlib.Path(req['output_path']).write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\rIHDR' + b'\x00' * 24)
    print(json.dumps({'ok':True,'data':{'saved_path':req['output']}}))
else:
    page = pathlib.Path(os.environ.get('XXN_LOOP_TEST_CLOCK_PAGE', 'page'))
    print(json.dumps({'data': {'items': json.loads(page.read_text(encoding='utf-8'))}}))
""",
            encoding="utf-8",
        )

    def create(self, group="A"):
        h = self.h
        issue = h.new_issue("外部托管" + group, with_design_record=True)
        h.record(
            "plan",
            issue,
            _plan_md(1, [("3.1", "交付")], confirm={"确认开工": "关"}, follow_group=group, retro=False),
            cwd_role=ROLE_PARTNER,
        )
        h.record("run", issue, _run_md("on"), cwd_role=ROLE_PARTNER)
        return issue

    def toggle(self, issue, action="开始", group="A", ok=True, **fields):
        data = dict(action=action, group=group, body="跟进", **fields)
        return self.h.record(
            "follow", issue, json.dumps(data, ensure_ascii=False), cwd_role=ROLE_PARTNER, expect_ok=ok
        ).stdout

    def dispatch(self, issue, mode="external"):
        (action,) = [
            a for a in self.h.next(issue)["actions"] if a.get("unit") == "跟进" and a["type"] == "开会话"
        ]
        self.assertEqual(action["follow_mode"], mode)
        brief = json.loads(self.h.cli("brief", "--action", action["key"], "--json", cwd_role=ROLE_SCHED).stdout)
        self.assertNotIn("workdir", brief)
        self.assertEqual(brief["follow_mode"], mode)
        return brief

    def cli_env(self):
        h = self.h
        return dict(
            scrub_hermetic_env(os.environ),
            XXN_LOOP_HOME=str(h.loop_home),
            PYTHONUTF8="1",
            PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
            XXN_LOOP_FOLLOW_TRANSPORT_CMD=f'"{sys.executable}" "{self.sender}"',
            XXN_LOOP_FOLLOW_LARK_READ_CMD=f'"{sys.executable}" "{self.reader}"',
        )

    def invoke(self, root, *args):
        h = self.h
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "xxn_lite_loop.loop",
                "--forge",
                "fake",
                "--store",
                str(h.store),
                "--config",
                str(h.config),
                *args,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.cli_env(),
        )

    def call(self, root, *args, ok=True):
        result = self.invoke(root, *args)
        self.assertEqual(result.returncode, 0 if ok else 1, (args, result.stderr, result.stdout))
        return result.stdout

    def workdir(self, key):
        issue, attempt = key.split(":brief:跟进#")
        repo = issue.split("#")[0].replace("/", "+")
        root = (
            self.h.loop_home / "work" / issue.replace("/", "+").replace("#", "-") / ("跟进#" + attempt) / repo
        )
        root.mkdir(parents=True, exist_ok=True)
        where = json.loads(self.call(root, "where", "--issue", issue, "--json"))
        self.assertEqual((where["issue"], where["role"], where["attempt"]), (issue, "跟进", int(attempt)))
        return root

    def receive(self, brief):
        key = brief["fq_key"]
        issue = key.split(":brief:")[0]
        if issue in self.tasks:
            self.assertEqual(self.tasks[issue][0], key)
            return self.tasks[issue][1:]
        root = self.workdir(key)
        claim = json.loads(self.call(root, "claim", "--brief", key, "--json"))["fq_claim_id"]
        self.tasks[issue] = (key, root, claim)
        return root, claim

    def test_clocked_delivery_and_stop(self):
        from gate.tests.follow_clock import clock_host

        issue = self.create()
        for pending in (True, False):
            self.toggle(issue, mode="external")
            brief = self.dispatch(issue)
            key = brief["fq_key"]
            with clock_host(self.h, self.cli_env(), brief) as host:
                self.assertEqual(host.actions(issue), [])
                self.assertIsNone(host.store.get_session(key))
                if not pending:
                    self.assertIsNone(host.request(op="deliver", brief=brief, drop_reply=True))
                    host.store.refresh()
                    running = host.store.get_session(key)
                    self.assertEqual((running["follow_mode"], running["active_background_tasks"]), ("external", 1))
                    claim = running["fq_claim_id"]
                    self.assertEqual(host.request(op="deliver", brief=brief)["claim"], claim)
                    self.assertEqual(host.actions(issue), [])
                    page = [
                        dict(message_id=f"om_{n}", create_time=str(1700000000000 + n), msg_type="text",
                             sender={"sender_type": "user", "id": "ou_1"}, body={"content": f"订单{n}失败"})
                        for n in (1, 2)
                    ]
                    (self.h.dir / "messages.json").write_text(json.dumps(page), encoding="utf-8")
                    early = host.request(op="advance", minutes=14)
                    self.assertEqual(early["counts"]["external"], [1, 0, 0])
                    self.assertFalse(self.reads.exists())
                    tick = host.request(op="advance", minutes=1)
                    self.assertEqual(tick["counts"], {"external": [1, 1, 1], "native": [0, 0, 0]})
                    self.assertEqual(self.reads.read_text(), "x")
                    records = fold_issue(self.h.issue_data(issue), OWNER).follows
                    self.assertEqual([r["msg_id"] for r in records if r["action"] == "新承诺"], ["om_1", "om_2"])
                    self.assertEqual([r["cursor"] for r in records if r["action"] == "摘要"], ["1700000000002:om_2"])
                    print("lost reply, replay, timer/poll/analysis", tick["counts"])

                self.toggle(issue, "停")
                self.toggle(issue, mode="native", ok=False)
                (action,) = host.actions(issue)
                self.assertEqual((action["type"], action["brief_key"]), ("结束会话", key))
                result = host.stop(action["key"])
                self.assertTrue(result["stopped"] and result["host_verified"])
                self.assertFalse(result["claim_release_required"])
                self.assertEqual(host.process.wait(timeout=5), 0)
                session = host.store.get_session(key)
                self.assertEqual(session["state"], "exited")
                self.assertFalse(session["background_active"])
                self.assertEqual(session["active_background_tasks"], 0)
                self.h.set_host_session(key, **session)
                self.assertEqual(host.actions(issue), [])
                if pending:
                    self.call(self.workdir(key), "claim", "--brief", key, ok=False)
                    self.assertFalse(self.reads.exists())
                else:
                    self.assertEqual([c["fq_claim_id"] for c in result["released_claims"]], [claim])
                print("unknown delivery cancelled" if pending else "timer reclaimed", key, "no reopen")

    def test_competing_claims(self):
        i = self.create()
        self.toggle(i, mode="external")
        b = self.dispatch(i)
        root = self.workdir(b["fq_key"])
        self.call(self.h.outside_dir, "claim", "--brief", b["fq_key"], ok=False)
        self.call(root, "follow", "poll", "--issue", i, ok=False)
        self.assertFalse(self.reads.exists())

        def claim():
            return self.invoke(root, "claim", "--brief", b["fq_key"], "--json")

        with ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(claim) for _ in range(2)]
            results = sorted((j.result() for j in jobs), key=lambda p: p.returncode)
        self.assertEqual([p.returncode for p in results], [0, 1])
        self.assertIn("--resume-claim", results[1].stderr)
        self.assertEqual(json.loads(results[0].stdout)["seq"], 1)

    def test_personal_selection_only(self):
        for scope, mode in [("repo", "external"), ("repo", "native"), ("personal", "other")]:
            with self.subTest(scope=scope, mode=mode), self.assertRaisesRegex(ValidationError, "follow.mode"):
                validate_preferences_mapping({"follow": {"mode": mode}}, scope=scope)

    def test_selection_and_replay(self):
        i = self.create()
        self.toggle(i, mode="invalid", ok=False)
        self.preferences.write_text("follow:\n  mode: external\n")
        first = self.toggle(i)
        self.assertEqual(first.split()[0], self.toggle(i).split()[0])
        self.toggle(i, mode="native", ok=False)
        b = self.dispatch(i)
        self.preferences.unlink()
        replay = json.loads(
            self.h.cli("brief", "--issue", i, "--stage", "跟进", "--json", cwd_role=ROLE_SCHED).stdout
        )
        self.assertEqual(replay["follow_mode"], "external")
        self.assertEqual(replay["brief"], b["brief"])
        self.h.cli(
            "brief", "--issue", i, "--stage", "跟进", "--attempt", "2", cwd_role=ROLE_SCHED, expect_ok=False
        )
        self.toggle(i, "停", mode="external", ok=False)

    def test_delivery_and_revocation(self):
        i = self.create()
        self.toggle(i, mode="external")
        b = self.dispatch(i)
        root, claim = self.receive(b)
        self.assertEqual(self.receive(b), (root, claim))
        self.call(root, "claim", "--brief", b["fq_key"], ok=False)
        self.call(root, "claim", "--resume-claim", claim, "--json")
        cfg = json.loads(self.call(root, "config", "show", "--repo-dir", str(self.h.dir), "--json"))
        hours = cfg["effective"]["follow"]
        self.assertTrue(hours["workdays_only"])
        self.assertEqual(hours["work_hours"], "09:00-20:00")
        self.assertIn("拉取间隔：15分钟", b["brief"])
        poll = ["follow", "poll", "--issue", i, "--json"]
        page = [
            dict(
                message_id="om_" + str(n),
                create_time=str(1700000000000 + n),
                msg_type="text",
                sender={"sender_type": "user", "id": "ou_1"},
                body={"content": "order"},
            )
            for n in [2, 1]
        ]
        (root / "page").write_text(json.dumps(page))
        for args in [[], ["--claim", claim.split(":", 1)[1]], ["--claim", claim, "--group", "B"]]:
            self.call(root, *poll, *args, ok=False)
        result = json.loads(self.call(root, *poll, "--claim", claim))
        self.assertEqual(len(result["messages"]), 2)

        def put(ok=True, **fields):
            item = dict(action="新承诺", group="A", body="排查")
            item.update(fields)
            f = self.h.write_md("item", json.dumps(item, ensure_ascii=False))
            return self.call(root, "record", "follow", "--issue", i, "--file", str(f), "--claim", claim, ok=ok)

        put(False, action="开始")
        put(False, action="停")
        put(False, msg_id="wrong", group="B")
        put(False)
        for message in result["messages"]:
            mid = message["message_id"]
            params = dict(msg_id=mid, priority="high", commitment="待确认")
            self.assertIn("新记", put(**params))
            self.assertIn("已存在", put(**params))
        put(action="摘要", cursor=result["latest_cursor"], items=["升级两项"])
        state = json.loads(self.call(root, "follow", "cursor", "--issue", i, "--json"))
        inbox = [state["high_priority_bell_text"]]
        self.assertIn(i, inbox[0])
        self.assertEqual(state["effective_cursor"], result["latest_cursor"])
        self.toggle(i, "停")
        self.toggle(i, mode="native", ok=False)
        self.call(root, *poll, "--claim", claim, ok=False)
        put(False, msg_id="late")
        self.assertEqual(self.reads.read_text(), "x")
        state = json.loads(self.call(root, "follow", "cursor", "--issue", i, "--json"))
        self.assertEqual(len(state["pending_high_priority_commitments"]), 2)
        self.stop(i, {b["fq_key"]: dict(state="exited")})
        put(False, action="摘要", cursor="1700000000003:om_3", items=["迟到"])
        put(False, msg_id="late")

    def test_stop_during_media_read(self):
        (self.h.loop_home / "group-aliases.yaml").write_text("aliases:\n  A: oc_test_1\n", encoding="utf-8")
        for revoke_on in ("get_message", "download_resource"):
            with self.subTest(revoke_on=revoke_on):
                i = self.create()
                self.toggle(i, mode="external")
                root, claim = self.receive(self.dispatch(i))
                calls = []
                args = _make_fetch_args(i)
                args.claim = claim

                def transport(request):
                    op = request["operation"]
                    calls.append(op)
                    if op == revoke_on:
                        self.toggle(i, "停")
                    if op == "get_message":
                        return _image_msg_resp("oc_test_1", args.message_id, args.file_key)
                    Path(request["output_path"]).write_bytes(SAMPLE_PNG)
                    return {"ok": True, "data": {"saved_path": request["output"]}}

                with (
                    patch.dict(os.environ, XXN_LOOP_HOME=str(self.h.loop_home)),
                    contextlib.chdir(root),
                    self.assertRaisesRegex(ValidationError, "已停跟"),
                ):
                    follow.cmd_follow(
                        args,
                        self.h.forge,
                        json.loads(self.h.config.read_text(encoding="utf-8")),
                        file_lock_fn=file_lock,
                        fold_issue_fn=fold_issue_for_command,
                        read_transport_fn=transport,
                    )
                self.assertEqual(
                    calls, ["get_message"] if revoke_on == "get_message" else ["get_message", revoke_on]
                )
                self.assertFalse(list((self.h.loop_home / "cache").rglob("*.png")))

    def stop(self, issue, sessions, rc=0, trusted=True, stop_fail=False):
        (action,) = [
            a for a in self.h.next(issue)["actions"] if a["type"] == "结束会话" and a["unit"] == "跟进"
        ]
        path = self.h.dir / "snapshot.json"
        calls = []

        def terminate(key):
            calls.append(key)
            path.write_text(
                json.dumps(
                    dict(
                        v=1,
                        trusted=trusted,
                        updated_at=datetime.now(timezone.utc).isoformat(),
                        sessions=sessions,
                    )
                ),
                encoding="utf-8",
            )
            return True

        host = FileHostSessionStore(path, terminate_callback=terminate)
        build = forge_factory.build_cli_runtime

        def runtime(*args, **kwargs):
            return replace(build(*args, **kwargs), host_store=host)

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(forge_factory, "build_cli_runtime", runtime),
            patch.object(commands_session, "_STOP_RECHECK_SECONDS", 0),
            patch.dict(os.environ, XXN_LOOP_HOME=str(self.h.loop_home)),
            contextlib.chdir(self.h.loop_home / "roles" / "调度"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = loop.main(
                [
                    "--store",
                    str(self.h.store),
                    "--config",
                    str(self.h.config),
                    "stop",
                    "--action",
                    action["key"],
                ]
            )
        self.assertEqual(code, rc, (out.getvalue(), err.getvalue()))
        self.assertEqual(calls, [action["brief_key"]] * (2 if stop_fail else 1))
        if stop_fail:
            result = json.loads(out.getvalue())
            self.assertTrue(result["stop_fail"])
            self.assertFalse(result["stopped"])
            return result["bell_key"]
        if not rc:
            self.h.forge.reload()
            self.h.forge.set_session(action["brief_key"], **sessions[action["brief_key"]])
        self.assertEqual(json.loads(out.getvalue())["stopped"], rc == 0)

    def test_stop_and_return_to_native(self):
        i = self.create()
        self.toggle(i, mode="external")
        b = self.dispatch(i)
        root, claim = self.receive(b)
        mark = "1700000000000:om_test"
        self.call(
            root,
            "follow",
            "cursor",
            "--issue",
            i,
            "--group",
            "A",
            "--expected-cursor",
            "",
            "--save-poll-cursor",
            mark,
            "--claim",
            claim,
        )
        self.toggle(i, "停")
        self.call(root, "claim", "--resume-claim", claim, ok=False)
        self.stop(i, {}, rc=3)
        self.stop(i, {}, rc=3, trusted=False)
        bell = self.stop(i, {b["fq_key"]: dict(state="exited", active_background_tasks=1)}, stop_fail=True)
        self.assertFalse(any(a["type"] == "结束会话" for a in self.h.next(i)["actions"]))
        self.h.set_host_session(b["fq_key"], state="exited", active_background_tasks=0)
        comment = fold_issue(self.h.issue_data(i), OWNER).comment_id_by_key[bell]
        self.h.cli(
            "void",
            "--issue",
            i,
            "--comment",
            str(comment),
            "--reason",
            "已核实退出并清空后台",
            cwd_role=ROLE_PARTNER,
        )
        self.toggle(i, mode="native", ok=False)
        self.stop(i, {b["fq_key"]: dict(state="exited", background_active=False, active_background_tasks=0)})
        self.tasks.pop(i)
        self.preferences.write_text("follow:\n  mode: external\n")
        self.toggle(i, mode="native")
        new, native_claim = self.receive(self.dispatch(i, "native"))
        self.call(root, "follow", "poll", "--issue", i, "--claim", claim, ok=False)
        self.call(root, "follow", "poll", "--issue", i, ok=False)
        (new / "page").write_text("[]")
        self.call(new, "follow", "poll", "--issue", i, "--json", "--claim", native_claim)
        self.assertEqual(self.reads.read_text(), "x")
        self.assertEqual(
            json.loads(self.call(new, "follow", "cursor", "--issue", i, "--json"))["effective_cursor"], mark
        )

    def test_late_delivery(self):
        i = self.create()
        self.toggle(i, mode="external")
        b = self.dispatch(i)
        self.toggle(i, "停")
        root = self.workdir(b["fq_key"])
        self.call(root, "claim", "--brief", b["fq_key"], ok=False)
        self.stop(i, {b["fq_key"]: dict(state="exited")})
        self.toggle(i)
        self.dispatch(i, "native")

    def test_controlled_tools_and_revocation(self):
        (self.h.loop_home / "group-aliases.yaml").write_text("aliases:\n  A: oc_test_1\n")
        i = self.create()
        j = self.create("B")
        self.toggle(i, mode="external")
        self.toggle(j, group="B", mode="external")
        root, claim = self.receive(self.dispatch(i))
        other, wrong = self.receive(self.dispatch(j))
        self.assertEqual(claim.split(":", 1)[1], wrong.split(":", 1)[1])
        self.assertEqual(self.h.guard("git commit -m bad", real_cwd=root).returncode, 2)
        reply = self.h.write_md(
            "reply", "【外部托管A】12月7日下午：已初步定位原因，待负责人确认处理方式后回复。"
        )
        tools = [
            ["send", "--file", str(reply), "--scenario", "defect-triage", "--group", "A"],
            ["fetch-media", "--message-id", "om_screenshot", "--file-key", "img_demo"],
            ["poll", "--save-empty-cursor"],
            ["poll"],
            ["cursor", "--group", "A", "--expected-cursor", "", "--save-poll-cursor", "1700000000000:om_chat"],
        ]

        def deny():
            for args in tools:
                self.call(root, "follow", *args, "--issue", i, "--claim", claim, ok=False)

        for args in tools:
            self.call(root, "follow", *args, "--issue", i, "--claim", wrong, ok=False)
            self.call(other, "follow", *args, "--issue", i, "--claim", claim, ok=False)
        self.assertFalse(self.reads.exists() or (root / "sent").exists())
        self.assertFalse((other / "sent").exists())
        for args in tools[:2]:
            self.call(root, "follow", *args, "--issue", i, "--claim", claim)
        self.h.record("run", i, _run_md("off"), cwd_role=ROLE_PARTNER)
        deny()
        self.h.record("run", i, _run_md("on"), cwd_role=ROLE_PARTNER)
        self.h.forge.reload()
        self.h.forge.update_issue(i, state="closed")
        deny()
        self.assertEqual(len((root / "sent").read_text().splitlines()), 1)
        self.assertEqual(self.reads.read_text(), "xx")
