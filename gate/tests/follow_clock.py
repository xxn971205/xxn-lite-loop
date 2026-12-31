"""Offline follow host with a virtual job clock and real snapshot timestamps."""

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import re
import sched
import subprocess
import sys


def request(port, **message):
    with Client(("127.0.0.1", port)) as conn:
        conn.send_bytes(json.dumps(message).encode())
        if not conn.poll(30):
            raise TimeoutError(message["op"])
        try:
            return json.loads(conn.recv_bytes())
        except EOFError:
            if not message.get("drop_reply"):
                raise


class ClockHost:
    def __init__(self, harness, process):
        from xxn_lite_loop.host_sessions import FileHostSessionStore

        self.h = harness
        self.process = process
        self.port = int(process.stdout.readline())
        self.store = FileHostSessionStore(
            harness.dir / "sessions.json", terminate_cmd=[sys.executable, __file__, "terminate", str(self.port)]
        )

    def request(self, **message):
        return request(self.port, **message)

    def run(self, command, *argv):
        from unittest.mock import patch
        from xxn_lite_loop import forge_factory, loop

        h = self.h
        out = io.StringIO()
        with (
            contextlib.chdir(h.loop_home / "roles" / "调度"),
            patch.dict(os.environ, XXN_LOOP_HOME=str(h.loop_home)),
            contextlib.redirect_stdout(out),
        ):
            args = loop.build_parser().parse_args([
                "--forge", "fake", "--store", str(h.store), "--config", str(h.config), *argv, "--json",
            ])
            runtime = forge_factory.build_cli_runtime(args)
            rc = command(args, runtime.forge, runtime.config, write_log=runtime.write_log, host_store=self.store)
        if rc:
            raise AssertionError((argv, rc, out.getvalue()))
        return json.loads(out.getvalue())

    def actions(self, issue):
        from xxn_lite_loop.commands_query import cmd_next

        self.store.refresh()
        result = self.run(cmd_next, "next", "--issue", issue)
        return [a for a in result["actions"] if a.get("unit") == "跟进"]

    def stop(self, key):
        from xxn_lite_loop.commands_session import cmd_stop

        return self.run(cmd_stop, "stop", "--action", key)


@contextlib.contextmanager
def clock_host(h, env, brief):
    env = dict(env, LOOP_STORE=str(h.store), LOOP_CONFIG=str(h.config), XXN_LOOP_TEST_CLOCK_PAGE=str(h.dir / "messages.json"))
    with subprocess.Popen(
        [sys.executable, __file__], env=env, cwd=h.dir, text=True, encoding="utf-8",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as process:
        try:
            process.stdin.write(json.dumps(brief) + "\n")
            process.stdin.close()
            yield ClockHost(h, process)
        finally:
            if process.poll() is None:
                process.kill()


class Worker:
    def __init__(self, brief):
        self.key = brief["fq_key"]
        self.mode = brief["follow_mode"]
        self.claim = None
        self.minutes = 0
        self.timer = sched.scheduler(lambda: self.minutes, lambda _: None)
        self.issue, attempt = self.key.split(":brief:跟进#")
        repo = self.issue.split("#")[0].replace("/", "+")
        home = Path(os.environ["XXN_LOOP_HOME"])
        self.root = home / "work" / self.issue.replace("/", "+").replace("#", "-") / ("跟进#" + attempt) / repo
        self.attempt = int(attempt)
        header = brief["brief"].splitlines()[0]
        self.group, period = re.search(r" \| 群：([^|]+) \|.*拉取间隔：(\d+)分钟", header).groups()
        self.period = int(period)
        self.snapshot({})

    def snapshot(self, sessions):
        data = dict(v=1, trusted=True, updated_at=datetime.now(timezone.utc).isoformat(), sessions=sessions)
        Path("sessions.json").write_text(json.dumps(data), encoding="utf-8")

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "xxn_lite_loop.loop", "--forge", "fake", *args, "--json"],
            cwd=self.root, text=True, encoding="utf-8", capture_output=True, timeout=15,
        )
        if result.returncode:
            raise RuntimeError((args, result.stderr, result.stdout))
        return json.loads(result.stdout)

    def deliver(self, brief):
        if brief["fq_key"] != self.key:
            raise ValueError("different brief")
        if self.claim:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        where = self.cli("where", "--issue", self.issue)
        if (where["issue"], where["role"], where["attempt"]) != (self.issue, "跟进", self.attempt):
            raise ValueError(where)
        self.hours = self.cli("config", "show", "--repo-dir", str(Path.cwd()))["effective"]["follow"]
        self.claim = self.cli("claim", "--brief", self.key)["fq_claim_id"]
        os.environ["XXN_LOOP_TEST_CLOCK_MODE"] = self.mode
        self.timer.enter(self.period, 1, self.tick, (self.mode,))
        self.snapshot({self.key: dict(state="running", follow_mode=self.mode, fq_claim_id=self.claim,
                                     background_active=True, active_background_tasks=len(self.timer.queue))})

    def record(self, **fields):
        path = self.root / "item.json"
        path.write_text(json.dumps(dict(group=self.group, body="隔离排查", **fields)), encoding="utf-8")
        self.cli("record", "follow", "--issue", self.issue, "--claim", self.claim, "--file", str(path))

    def analyze(self, page):
        items = [m for m in page["messages"] if "失败" in m["content"]]
        with Path(self.mode + ".analysis").open("a", encoding="utf-8") as log:
            print(json.dumps([m["message_id"] for m in items]), file=log)
        for message in items:
            self.record(action="新承诺", msg_id=message["message_id"], priority="high", commitment=message["content"])
        if items:
            self.record(action="摘要", cursor=page["latest_cursor"], items=[m["content"] for m in items])

    def tick(self, mode):
        now = datetime(2026, 12, 7, 9) + timedelta(minutes=self.minutes)
        start, end = self.hours["work_hours"].split("-")
        if start <= now.strftime("%H:%M") < end and (not self.hours["workdays_only"] or now.weekday() < 5):
            page = self.cli("follow", "poll", "--issue", self.issue, "--claim", self.claim, "--group", self.group)
            if page["messages"]:
                self.analyze(page)
        self.timer.enter(self.period, 1, self.tick, (mode,))

    def counts(self, mode):
        poll, analysis = Path(mode + ".poll"), Path(mode + ".analysis")
        return [
            sum(event.argument == (mode,) for event in self.timer.queue),
            poll.stat().st_size if poll.exists() else 0,
            len(analysis.read_text(encoding="utf-8").splitlines()) if analysis.exists() else 0,
        ]

    def handle(self, message):
        op = message["op"]
        if op == "deliver":
            self.deliver(message["brief"])
        elif op == "advance":
            target = self.minutes + message["minutes"]
            while self.timer.queue and self.timer.queue[0].time <= target:
                self.minutes = self.timer.queue[0].time
                self.timer.run(blocking=False)
            self.minutes = target
        elif op == "terminate" and message["v"] == 1 and message["brief_key"] == self.key:
            for event in self.timer.queue:
                self.timer.cancel(event)
            self.snapshot({self.key: dict(state="exited", background_active=False,
                                         active_background_tasks=len(self.timer.queue))})
        else:
            raise ValueError(op)
        return dict(claim=self.claim, counts={mode: self.counts(mode) for mode in ("external", "native")})


def serve():
    worker = Worker(json.load(sys.stdin))
    with Listener(("127.0.0.1", 0)) as listener:
        print(listener.address[1], flush=True)
        while True:
            with listener.accept() as conn:
                message = json.loads(conn.recv_bytes())
                result = worker.handle(message)
                if not message.get("drop_reply"):
                    conn.send_bytes(json.dumps(result).encode())
                if message["op"] == "terminate":
                    return


if __name__ == "__main__":
    if sys.argv[1:]:
        request(int(sys.argv[2]), **json.load(sys.stdin))
    else:
        serve()
