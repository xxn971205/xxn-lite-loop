#!/usr/bin/env python3
"""Bounded, CLI-only exploration of the R5 prototype against its independent checker."""

import argparse
import atexit
from collections import Counter, deque
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import queue
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate.checker import indep_checker as checker
from gate.checker.indep_checker import CheckerViolation, check_after_next, check_after_write
from xxn_lite_loop.store import FakeForge


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass

REPO = "xiet0104/demo"
OWNER = "xiet0104"
ISSUE = f"{REPO}#1"
BLOCK = re.compile(r"<!--\s*loop:v1\s*(.*?)-->", re.S)
UNIT_NAMES = {"1": "需求承接", "2": "需求规划", "3.1": "交付一", "3.2": "交付二",
              "4": "环境验证", "5": "上线准备"}
METHOD_PRIORITY = "规则优先级（四层）：Loop 规范 > 工程规范 > 随包方法论 > 提示词。"
GLOBAL_RULES = "全局个人规则若与 Loop 规范或工程规范冲突，一律以 Loop 规范和工程规范为准"
DESIGN = """# Bounded demo

## 需求目标
验证两阶段交付。

## 范围
### 做
- 交付检查与环境复测。
### 不做
- 生产部署。

## 验收标准
- AC-1: 第一阶段输出可用。
- AC-2: 第二阶段输出可用。

## 测试期望
- TE-1: 场景：第一阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-1。
- TE-2: 场景：第二阶段。步骤：运行检查。期望：通过。测试环境，关联 AC-2。

## 阶段拆分
- S-1: 3.1。任务：提交第一阶段。完成判定：检查通过。仓库：xiet0104/demo。
- S-2: 3.2。任务：提交第二阶段。完成判定：检查通过。仓库：xiet0104/demo。

## 涉及仓库
- 主仓库：xiet0104/demo
"""


def plan(retro, *, version=1, redo=(), stages=UNIT_NAMES, tier=None, review_limit=1):
    names = ("承接", "需求设计", "确认开工", "合并主分支")
    return {
        "version": version,
        "stages": [{"id": unit, "name": UNIT_NAMES[unit], "task": "运行验收",
                    "done_when": [{"id": "C1", "text": "证据齐全"}]} for unit in stages],
        "gates": {f"进入{n}": "停" for n in ("阶段交付", "环境验证", "上线准备")},
        "confirm": {**dict.fromkeys(names, "开"), "合并进基线": "开" if retro else "关"},
        "retro": retro, "prod_verify": False, "review_limit": review_limit,
        "follow_group": "demo-group", "redo": list(redo),
        **({"tier": tier} if tier is not None else {}),
    }


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_records(issue, *, first_id=0):
    for comment in issue["comments"]:
        if comment["id"] < first_id:
            continue
        block = BLOCK.search(comment["body"])
        if block:
            yield comment["id"], json.loads(block[1])


def local(ref, issue=ISSUE):
    return ref.removeprefix(f"{issue}:")


def design_hashes(record):
    return tuple(record.get(field, record.get("hash")) for field in ("design_hash", "te_hash"))


def canonical(forge, home, issue_ref, *, global_order=False):
    """Fold the comment protocol plus observable forge state, preserving order."""
    issue = forge.get_issue(issue_ref)
    rows = list(read_records(issue))
    voided = {r["comment"] for _, r in rows if r["kind"] == "void"}
    active = [(cid, r) for cid, r in rows
              if cid not in voided and r["kind"] not in {"void", "ledger"}]
    ordinal = {cid: index for index, (cid, _) in enumerate(active, 1)}

    # External-close bell keys depend on closure identity. Keep its equality
    # relation to the platform's current close, while dropping wall-clock values.
    prefix = f"external-close:{issue_ref}:"
    closures = {issue["closed_at"]: "current-close"} if issue["closed_at"] else {}
    for _, record in active:
        value = record.get("for", "")
        if value.startswith(prefix):
            closures.setdefault(value[len(prefix):], f"old-close-{len(closures)}")

    home_str = str(home)
    home_posix = Path(home).as_posix()

    def normalize(value):
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()
                    if k not in {"at", "url", "created_at", "updated_at", "merged_at"}}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, str):
            value = value.replace(home_str, "$LOOP_HOME")
            if home_posix != home_str:
                value = value.replace(home_posix, "$LOOP_HOME")
            if prefix in value:
                start, _, stamp = value.partition(prefix)
                return start + prefix + closures.get(stamp, stamp)
            return re.sub(r"https://fake\.git/[^\s]+#issuecomment-(\d+)",
                          lambda m: f"comment:{ordinal.get(int(m[1]), 'inactive')}", value)
        return value

    merged = {}
    for key, pr in issue["merged_prs"].items():
        merged[key] = {**pr, "after_comment_id":
                       sum(cid <= pr["after_comment_id"] for cid in ordinal)}
    state = [issue["state"], sorted(issue["labels"]), issue["assignees"], issue["body"],
             [(cid, r) if global_order else r for cid, r in active], issue["prs"], merged]
    return sha256(dump(normalize(state)).encode()).hexdigest()


@dataclass(frozen=True)
class Event:
    name: str
    argv: tuple = ()
    fields: dict | None = None
    cwd: str = "roles/搭档"
    forge: tuple = ()
    reject: bool = False
    expect: str | None = None
    issue: str = ISSUE


def record(name, kind, fields, *extra, cwd="roles/搭档", issue=ISSUE):
    return Event(name, ("record", kind, "--issue", issue, *extra), fields, cwd, issue=issue)


class Deadline(Exception):
    pass


class StateLimit(Exception):
    pass


class ModelError(Exception):
    pass


class LiveFailure(Exception):
    pass


CLI_WORKER_SCRIPT = ROOT / "gate" / "cli_worker.py"
DEFAULT_CLI_WORKER_MAX_CALLS = 200
_COLD_SPAWN_ENV = "LOOP_GATE_COLD_SPAWN"
_MAX_CALLS_ENV = "LOOP_CLI_WORKER_MAX_CALLS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _is_cold_spawn_enabled(cli_flag=False, *, env=None):
    if cli_flag:
        return True
    source_env = os.environ if env is None else env
    raw = source_env.get(_COLD_SPAWN_ENV)
    return bool(raw is not None and raw.strip().lower() in _TRUTHY_ENV_VALUES)


def _resolve_cli_worker_max_calls(max_calls=None, *, env=None):
    if max_calls is not None:
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError(f"max_calls 必须为正整数，收到: {max_calls!r}")
        return max_calls
    source_env = os.environ if env is None else env
    raw = source_env.get(_MAX_CALLS_ENV)
    if raw is not None and raw.strip() != "":
        try:
            parsed = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{_MAX_CALLS_ENV} 必须为正整数，收到: {raw!r}") from exc
        if parsed < 1:
            raise ValueError(f"{_MAX_CALLS_ENV} 必须为正整数，收到: {raw!r}")
        return parsed
    return DEFAULT_CLI_WORKER_MAX_CALLS


def _worker_stdout_reader(stream, resp_queue):
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            resp_queue.put(line)
    except (OSError, ValueError):
        pass
    finally:
        resp_queue.put(None)


def _worker_stderr_drainer(stream, chunks, lock):
    try:
        while True:
            data = stream.read(4096)
            if not data:
                break
            with lock:
                chunks.append(data)
    except (OSError, ValueError):
        pass


def _write_worker_frame_with_deadline(stdin_stream, data, deadline):
    if deadline is None:
        stdin_stream.write(data)
        stdin_stream.flush()
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("request write exceeded timeout budget")
    err_box = []

    def _do_write():
        try:
            stdin_stream.write(data)
            stdin_stream.flush()
        except BaseException as exc:
            err_box.append(exc)

    writer = threading.Thread(target=_do_write, daemon=True)
    writer.start()
    writer.join(timeout=remaining)
    if writer.is_alive():
        return writer
    if err_box:
        raise err_box[0]
    return None


class _ExploreCliWorker:
    """Stdlib-only rotating CLI worker client for explore.py (keeps boundary clean)."""

    def __init__(self, *, max_calls=None, cold_spawn=None, entrypoint=None, env=None):
        self.cold_spawn = _is_cold_spawn_enabled(False, env=env) if cold_spawn is None else bool(cold_spawn)
        self.max_calls = (
            DEFAULT_CLI_WORKER_MAX_CALLS
            if (self.cold_spawn and max_calls is None)
            else _resolve_cli_worker_max_calls(max_calls, env=env)
        )
        self.entrypoint = entrypoint
        self._lock = threading.Lock()
        self._proc = None
        self._resp_queue = None
        self._stderr_chunks = []
        self._stderr_lock = threading.Lock()
        self._reader = None
        self._drainer = None
        self._call_count = 0
        self._req_seq = 0
        self._owner_pid = None
        self.last_pid = None

    def _detach(self):
        self._proc = None
        self._resp_queue = None
        self._stderr_chunks = []
        self._reader = None
        self._drainer = None
        self._call_count = 0
        self._owner_pid = None

    def _terminate_locked(self, *, graceful, writer_thread=None, wait_before_kill=0.0):
        proc = self._proc
        if proc is None:
            return None, ""
        if self._owner_pid != os.getpid():
            self._detach()
            return None, ""
        reader, drainer = self._reader, self._drainer
        chunks, chunks_lock = self._stderr_chunks, self._stderr_lock
        self._detach()

        if graceful and proc.poll() is None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.write(b'{"cmd":"shutdown"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        else:
            if wait_before_kill > 0 and proc.poll() is None:
                try:
                    proc.wait(timeout=wait_before_kill)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            proc.wait()

        if writer_thread is not None:
            writer_thread.join(timeout=1.0)
        if reader is not None:
            reader.join(timeout=1.0)
        if drainer is not None:
            drainer.join(timeout=1.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        with chunks_lock:
            stderr_text = b"".join(chunks).decode("utf-8", errors="replace")
        return proc.returncode, stderr_text

    def _ensure_started_locked(self):
        if self._proc is not None:
            if self._owner_pid != os.getpid():
                self._detach()
            elif self._proc.poll() is not None:
                self._terminate_locked(graceful=False)
        if self._proc is not None:
            return
        cmd = [sys.executable, "-B", str(CLI_WORKER_SCRIPT)]
        if self.entrypoint:
            cmd.extend(["--entrypoint", self.entrypoint])
        worker_env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=worker_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        resp_queue = queue.Queue()
        stderr_chunks = []
        stderr_lock = threading.Lock()
        reader = threading.Thread(target=_worker_stdout_reader, args=(proc.stdout, resp_queue), daemon=True)
        drainer = threading.Thread(
            target=_worker_stderr_drainer, args=(proc.stderr, stderr_chunks, stderr_lock), daemon=True
        )
        reader.start()
        drainer.start()
        self._proc = proc
        self._resp_queue = resp_queue
        self._stderr_chunks = stderr_chunks
        self._stderr_lock = stderr_lock
        self._reader = reader
        self._drainer = drainer
        self._call_count = 0
        self._owner_pid = os.getpid()

    def run(self, argv, *, cwd, env, timeout=None):
        str_argv = [str(a) for a in argv]
        if self.cold_spawn:
            self.last_pid = None
            if self.entrypoint:
                cmd = [sys.executable, "-B", str(CLI_WORKER_SCRIPT), "--oneshot", "--entrypoint", self.entrypoint, "--", *str_argv]
            else:
                cmd = [sys.executable, "-B", "-m", "xxn_lite_loop", *str_argv]
            return subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )

        display_cmd = [sys.executable, "-B", "-m", "xxn_lite_loop", *str_argv]
        raw_cwd = os.fspath(cwd)
        req_cwd = raw_cwd if os.path.isabs(raw_cwd) else os.path.join(os.getcwd(), raw_cwd)
        req_env = {str(k): str(v) for k, v in env.items()}
        deadline = (monotonic() + timeout) if timeout is not None else None

        if self._owner_pid is not None and self._owner_pid != os.getpid():
            self._detach()
            self._lock = threading.Lock()

        with self._lock:
            self._ensure_started_locked()
            self._req_seq += 1
            req_id = self._req_seq
            req_bytes = (
                json.dumps(
                    {"id": req_id, "argv": str_argv, "cwd": req_cwd, "env": req_env, "stdin": ""},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            worker_pid = self._proc.pid
            try:
                timed_out_writer = _write_worker_frame_with_deadline(self._proc.stdin, req_bytes, deadline)
            except TimeoutError as exc:
                self._terminate_locked(graceful=False)
                self.last_pid = worker_pid
                raise subprocess.TimeoutExpired(cmd=display_cmd, timeout=0.0 if timeout is None else timeout) from exc
            except (BrokenPipeError, OSError):
                if self._call_count > 0:
                    self._terminate_locked(graceful=False)
                    self._ensure_started_locked()
                    worker_pid = self._proc.pid
                    try:
                        timed_out_writer = _write_worker_frame_with_deadline(self._proc.stdin, req_bytes, deadline)
                    except TimeoutError as exc:
                        self._terminate_locked(graceful=False)
                        self.last_pid = worker_pid
                        raise subprocess.TimeoutExpired(cmd=display_cmd, timeout=0.0 if timeout is None else timeout) from exc
                else:
                    rc, stderr_text = self._terminate_locked(graceful=False, wait_before_kill=1.0)
                    self.last_pid = worker_pid
                    if rc is not None and rc != 0:
                        return subprocess.CompletedProcess(display_cmd, rc, stdout="", stderr=stderr_text)
                    raise RuntimeError(f"CLI worker (pid={worker_pid}) died before accepting request: {stderr_text!r}")

            if timed_out_writer is not None:
                self._terminate_locked(graceful=False, writer_thread=timed_out_writer)
                self.last_pid = worker_pid
                raise subprocess.TimeoutExpired(cmd=display_cmd, timeout=0.0 if timeout is None else timeout)

            wait_timeout = None
            if deadline is not None:
                wait_timeout = deadline - monotonic()
                if wait_timeout <= 0:
                    self._terminate_locked(graceful=False)
                    self.last_pid = worker_pid
                    raise subprocess.TimeoutExpired(cmd=display_cmd, timeout=0.0 if timeout is None else timeout)

            try:
                raw_resp = self._resp_queue.get(timeout=wait_timeout)
            except queue.Empty as exc:
                self._terminate_locked(graceful=False)
                self.last_pid = worker_pid
                raise subprocess.TimeoutExpired(cmd=display_cmd, timeout=0.0 if timeout is None else timeout) from exc

            if raw_resp is None:
                rc, stderr_text = self._terminate_locked(graceful=False, wait_before_kill=1.0)
                self.last_pid = worker_pid
                if rc is not None and rc != 0:
                    return subprocess.CompletedProcess(display_cmd, rc, stdout="", stderr=stderr_text)
                raise RuntimeError(f"CLI worker (pid={worker_pid}) exited with code 0 without response: {stderr_text!r}")

            try:
                resp = json.loads(raw_resp.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._terminate_locked(graceful=False)
                raise RuntimeError(f"Corrupted protocol frame from CLI worker: {raw_resp!r}") from exc
            if resp.get("id") != req_id:
                self._terminate_locked(graceful=False)
                raise RuntimeError(f"Protocol id mismatch: expected {req_id}, got {resp.get('id')!r}")

            self.last_pid = int(resp.get("pid", worker_pid))
            self._call_count += 1
            if self._call_count >= self.max_calls:
                self._terminate_locked(graceful=True)

            if "os_error" in resp:
                err_obj = resp["os_error"]
                raise OSError(err_obj.get("errno"), err_obj.get("strerror", "OS error"), err_obj.get("filename"))

            return subprocess.CompletedProcess(
                display_cmd,
                int(resp["rc"]),
                stdout=str(resp.get("stdout", "")),
                stderr=str(resp.get("stderr", "")),
            )

    def close(self):
        if self._owner_pid is not None and self._owner_pid != os.getpid():
            self._detach()
            self._lock = threading.Lock()
            return
        with self._lock:
            self._terminate_locked(graceful=True)


_PROCESS_CLI_WORKER = None
_PROCESS_CLI_WORKER_PID = None
_PROCESS_CLI_WORKER_CONFIG = None
_PROCESS_ATEXIT_PID = None


def _close_process_cli_worker():
    global _PROCESS_CLI_WORKER, _PROCESS_CLI_WORKER_PID, _PROCESS_CLI_WORKER_CONFIG
    worker = _PROCESS_CLI_WORKER
    owner_pid = _PROCESS_CLI_WORKER_PID
    if worker is not None and owner_pid == os.getpid():
        _PROCESS_CLI_WORKER = None
        _PROCESS_CLI_WORKER_PID = None
        _PROCESS_CLI_WORKER_CONFIG = None
        worker.close()


def _get_process_cli_worker(*, cold_spawn=False, max_calls=None):
    global _PROCESS_CLI_WORKER, _PROCESS_CLI_WORKER_PID, _PROCESS_CLI_WORKER_CONFIG, _PROCESS_ATEXIT_PID
    cur_pid = os.getpid()
    eff_max = (
        DEFAULT_CLI_WORKER_MAX_CALLS
        if (bool(cold_spawn) and max_calls is None)
        else _resolve_cli_worker_max_calls(max_calls)
    )
    desired_cfg = (bool(cold_spawn), eff_max)
    if (
        _PROCESS_CLI_WORKER is not None
        and _PROCESS_CLI_WORKER_PID == cur_pid
        and _PROCESS_CLI_WORKER_CONFIG == desired_cfg
    ):
        return _PROCESS_CLI_WORKER
    if _PROCESS_CLI_WORKER is not None and _PROCESS_CLI_WORKER_PID == cur_pid:
        _PROCESS_CLI_WORKER.close()
    _PROCESS_CLI_WORKER = _ExploreCliWorker(max_calls=eff_max, cold_spawn=bool(cold_spawn))
    _PROCESS_CLI_WORKER_PID = cur_pid
    _PROCESS_CLI_WORKER_CONFIG = desired_cfg
    if _PROCESS_ATEXIT_PID != cur_pid:
        atexit.register(_close_process_cli_worker)
        _PROCESS_ATEXIT_PID = cur_pid
    return _PROCESS_CLI_WORKER


class World:
    def __init__(self, path, deadline, capacity=None, *, cold_spawn=False, cli_worker=None):
        self.path = path
        self.issues = (ISSUE,) if capacity is None else (ISSUE, f"{REPO}#2")
        self.config = {"owner": OWNER, "repos": [REPO]}
        if capacity is not None:
            self.config["max_mainline_sessions"] = capacity
        self.home = path / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.forge = FakeForge(path / "forge.json")
        self.log = self.home / "write-log.jsonl"
        (path / "design.md").write_text(DESIGN, encoding="utf-8")
        (path / "late-design.md").write_text(DESIGN.replace("验证两阶段交付。", "验证两阶段交付与结果日志。"), encoding="utf-8")
        (path / "new-expectations.md").write_text(DESIGN.replace("期望：通过。", "期望：通过并记录结果。"),
                                                    encoding="utf-8")
        (path / "config.json").write_text(dump({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")
        if capacity is not None:
            (self.home / "preferences.yaml").write_text(
                f"concurrency:\n  max_mainline_sessions: {capacity}\n",
                encoding="utf-8",
            )
        self.deadline = deadline
        self.stats = Counter()
        self.alerts = []
        self.late_deliveries = set()
        self._cold_spawn = bool(cold_spawn)
        self._cli_worker = cli_worker

    def issue_rows(self):
        return self.forge.data["repos"].get(REPO, {}).get("issues", {}).values()

    def call(self, argv, step, cwd="roles/调度", *, reject=False, expect=None, stopping=()):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise Deadline
        directory = self.home / cwd
        directory.mkdir(parents=True, exist_ok=True)
        before = self.forge.data["next_comment_id"]
        bodies = {row["number"]: row["body"] for row in self.issue_rows()}
        sessions = dict(self.forge.data["sessions"])
        log_size = self.log.stat().st_size if self.log.exists() else 0
        command = argv[0]
        merged_before = ({row["number"]: set(row["merged_prs"]) for row in self.issue_rows()}
                         if command == "merge" else {})
        try:
            worker = self._cli_worker or _get_process_cli_worker(cold_spawn=self._cold_spawn)
            result = worker.run(
                ["--store", str(self.forge.path), "--config", str(self.path / "config.json"), *argv],
                cwd=directory,
                env={
                    **os.environ,
                    "XXN_LOOP_HOME": str(self.home),
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                timeout=min(15, remaining),
            )
        except subprocess.TimeoutExpired as exc:
            if monotonic() >= self.deadline:
                raise Deadline from exc
            raise ModelError(f"CLI 15 秒超时 {argv}") from exc
        self.forge.reload()
        comments = [c for row in self.issue_rows() for c in row["comments"] if c["id"] >= before]
        written = [rec for row in self.issue_rows() for _, rec in read_records(row, first_id=before)
                   if rec["kind"] != "ledger"]
        body_changed = bodies != {row["number"]: row["body"] for row in self.issue_rows()}
        self.stats["check:write"] += 1
        self.audit(check_after_write, self.forge, self.home, OWNER, ["loop", *argv], directory,
                   {"rc": result.returncode, "stdout": result.stdout, "records": written,
                    "body_changed": body_changed}, step, config=self.config)
        if result.returncode:
            self.stats["rejected"] += 1
            if comments or body_changed or (self.log.exists() and self.log.stat().st_size != log_size):
                self.flag("R5-S1-原子写入", step, "拒收后仍新增评论、变更正文或写入日志")
            if reject:
                if result.stderr.startswith("usage:"):
                    raise ModelError(f"{step} 测试参数无效：{result.stderr.strip()}")
                self.stats[f"拒收/{step}"] += 1
            else:
                message = result.stderr.strip() or result.stdout.strip()
                raise ModelError(f"{step} CLI {argv} 返回 {result.returncode}：{message}")
        elif reject:
            self.flag("R5-拒收", step, "契约要求拒收，CLI 返回 0")
        if command in {"next", "status"}:
            if comments or body_changed:
                self.flag("只读", step, "查询新增评论或改了正文")
            output = json.loads(result.stdout)
            if command == "next":
                issue = argv[-1] if "--issue" in argv else None
                self.stats["check:next"] += 1
                self.audit(check_after_next, self.forge, self.home, OWNER, issue, output, step,
                           config=self.config)
                self.check_physical_host(step, output)
            else:
                self.stats["status"] += 1
            return output

        if command in {"receipt", "ruling"} and not result.returncode:
            brief = argv[argv.index("--brief") + 1]
            prior = sessions.get(brief, {})
            if prior.get("state") == "running":
                if (self.forge.get_session(brief) or {}).get("state") == "running":
                    self.stats["宿主/交回后保持运行"] += 1
                else:
                    self.flag("R5-H5", step, f"{brief} 交回后宿主自动退出")
            if brief in stopping or expect == "late" or any(r.get("kind") == command and r.get("late") is True for r in written):
                self.late_deliveries.add(brief)
                self.stats[f"证实/停止动作先于交回/{brief.split(':brief:', 1)[1]}"] += 1
                if body_changed or [r["kind"] for r in written] != [command] or len(comments) != 1:
                    self.flag("R5-H4", step, f"{brief} 迟到交回应只留痕，实际写入 {[r['kind'] for r in written]}")
        if expect == "bind-old-pr" and not result.returncode:
            old = argv[argv.index("--refs") + 1]
            rows = {r["key"]: r for _, r in read_records(self.forge.get_issue(ISSUE))}
            records = [r for r in written if r["kind"] == "confirm"]
            if len(records) != 1 or any(records[0].get(field) != rows[old].get(field) for field in ("pr", "head")):
                self.flag("R5-R6", step, "旧提问答复未绑定旧 PR 标识与 head")
            else:
                self.stats["证实/R5-R6 答复绑定旧提问"] += 1
        if (expect and expect.startswith("split:") and not result.returncode
                and (command not in {"receipt", "ruling"} or brief not in self.late_deliveries)):
            expected = expect.removeprefix("split:").split(",")
            if [r["kind"] for r in written] != expected:
                self.flag("R5-S1", step, f"期望按 {expected} 拆包，实得 {[r['kind'] for r in written]}")
            else:
                self.stats[f"证实/回执拆包/{'+'.join(expected)}"] += 1
        if expect == "新记":
            payload = json.loads(result.stdout)
            actual = payload.get("status")
            self.stats[f"{step}/{actual}"] += 1
            if actual != expect or not any(r["kind"] == "stopped" for r in written):
                self.flag("R5-H4", step, f"期望 {expect}，实际 {payload}")
        if expect == "PR 状态被改":
            payload = json.loads(result.stdout)
            self.stats[f"{step}/{payload.get('reason')}"] += 1
            if (payload.get("merged") is not False or payload.get("reason") != expect
                    or [r["kind"] for r in written] != ["merge"]):
                self.flag("R5-R6", step, f"期望拒绝合并并记录 {expect}，实际 {payload}")
        if expect in {"拒并", "已存在"}:
            raw = result.stdout.strip()
            payload = json.loads(raw) if raw.startswith("{") else {}
            unchanged = not comments and not body_changed and (
                (self.log.stat().st_size if self.log.exists() else 0) == log_size
            )
            if expect == "拒并":
                ok = payload.get("merged") is False and not any(r["kind"] == "merge" for r in written)
            else:
                status = payload.get("status") or raw.rsplit("\t", 1)[-1]
                ok = result.returncode == 0 and status == "已存在" and unchanged
            if ok:
                self.stats[f"证实/{step}/{expect}"] += 1
            else:
                self.flag("P-1" if expect == "拒并" else "P-5", step,
                          f"期望 {expect}，响应 {raw!r}，新增评论 {len(comments)}")
        if command == "patrol" and not written:
            self.stats["巡检/未写发现"] += 1
        self.check_physical_host(step, merged_before=merged_before)
        self.check_written_briefs(step, comments, written)
        return written

    def audit(self, checker, *args, **kwargs):
        try:
            checker(*args, **kwargs)
        except CheckerViolation as exc:
            self.alerts.append(exc)
            self.stats[f"独立检查告警/{exc.code}"] += 1

    def flag(self, code, step, detail):
        self.alerts.append(CheckerViolation(code, step, detail))
        self.stats[f"补充检查告警/{code}"] += 1

    def check_written_briefs(self, step, comments, written):
        if not any(r["kind"] == "brief" for r in written):
            return
        for comment in comments:
            block = BLOCK.search(comment["body"])
            if not block:
                continue
            brief = json.loads(block[1])
            if brief["kind"] != "brief" or brief["stage"] != "3.1":
                continue
            body = comment["body"]
            if METHOD_PRIORITY not in body or GLOBAL_RULES not in body or not all(
                phrase in body for phrase in ("common.md", "Loop 硬协议不可覆盖", "默认内环实践自动让位")
            ):
                self.flag("P-7", step, f"{brief['key']} 简报缺少四层规则、硬协议与内环让位边界或全局规则让位声明")
            else:
                self.stats["证实/P-7 简报规则优先级"] += 1

    def check_delivery_use(self, step, issue, active, merged, new_merges, actions):
        design = None
        bindings = {}
        for record in active.values():
            if record["kind"] == "design":
                design = design_hashes(record)
            elif record["kind"] == "brief" and record["stage"].startswith("3."):
                bindings[record["key"].removeprefix("brief:")] = design

        targets = set(new_merges)
        for action in actions:
            unit, attempt = action.get("unit"), action.get("attempt")
            if unit is None or attempt is None:
                continue
            target = f"{unit}#{attempt}"
            if action["type"] == "合进基线" or action.get("topic") in {"合并进基线", "合并主分支", "回执提问"}:
                targets.add(target)
            if action["type"] == "开会话" and unit.startswith("裁决:receipt:"):
                targets.add(unit.removeprefix("裁决:receipt:").split(":")[0])
        for target in targets:
            if f"{issue}:brief:{target}" in self.late_deliveries:
                self.flag("P-1-迟到交回", step, f"{issue}:{target} 的迟到交回生成了确认、裁决或合并")
            bound = bindings.get(target)
            if bound and bound != design and (target in new_merges or target not in merged):
                self.flag("P-1-设计版本", step, f"{issue}:{target} 按旧设计开工，仍准备或执行合并")

    def check_physical_host(self, step, output=None, *, merged_before=None):
        running = {key for key, row in self.forge.data["sessions"].items() if row["state"] == "running"}
        capacity = self.config.get("max_mainline_sessions")
        if capacity is not None and sum(":brief:跟进#" not in key for key in running) > capacity:
            self.flag("R5-R10", step, f"宿主主线会话超过名额 {capacity}")
        for row in self.issue_rows():
            issue = f"{REPO}#{row['number']}"
            records = list(read_records(row))
            voided = {r["comment"] for _, r in records if r["kind"] == "void"}
            active = {r["key"]: r for cid, r in records if cid not in voided}
            hosts = {local(key, issue) for key in running if key.startswith(issue + ":")}
            main = {key for key in hosts if not key.startswith("brief:跟进#")}
            scheduled = {key for key, rec in active.items() if rec["kind"] == "brief"
                         and rec["stage"] != "跟进" and "stopped:" + key not in active}
            delivered = {key for key in scheduled
                         if key.replace("brief:", "receipt:", 1) in active
                         or key.replace("brief:", "ruling:", 1) in active}
            contradiction = {key for key in hosts if key not in active or "stopped:" + key in active}
            if len(main) > 1:
                self.flag("宿主-I8", step, f"{issue} 宿主同时有主线会话 {sorted(main)}")
            if (hosts or scheduled) and "loop:已结束" in row["labels"]:
                self.flag("宿主-I4", step, f"{issue} 仍有未停妥会话 {sorted(hosts | scheduled)}，已贴结束")
            if any(target in main | scheduled for target in
                   ("brief:" + key for key in row["merged_prs"])):
                self.flag("R5-H2", step, f"{issue} 已合基线的会话尚未停妥")
            actions = [a for a in output["actions"] if a["issue"] == issue] if output is not None else []
            if actions or merged_before:
                merged = row["merged_prs"].keys()
                new_merges = merged - merged_before[row["number"]] if row["number"] in (merged_before or {}) else set()
                self.check_delivery_use(step, issue, active, merged, new_merges, actions)
            if output is None:
                continue
            waits = [w for w in output["waiting"] if w["issue"] == issue]
            for action in actions:
                kind = action["type"]
                if (main or scheduled) and kind == "开会话" and action.get("unit") != "跟进":
                    self.flag("宿主-I8", step, f"{issue} 主线尚未停妥，已给出 {action['key']}")
                if (delivered or contradiction) and (
                    kind in {"合进基线", "记待您确认并敲搭档", "记确认（自动通过）", "记收尾", "收尾步骤"}
                    or kind == "开会话" and action.get("unit") != "跟进"
                ):
                    self.flag("R5-S2" if contradiction else "R5-H2", step,
                              f"{issue} 会话状态待处理 {sorted(delivered | contradiction)}，已给出 {action['key']}")
                if action.get("topic") == "合并进基线" and kind in {"记待您确认并敲搭档", "记确认（自动通过）"}:
                    target = f"{action['unit']}#{action['attempt']}"
                    pr = self.forge.get_pr(issue, target)
                    if pr:
                        tok = sha256(str(pr["pr"]).encode()).hexdigest()[:8]
                        prefix = "ask:" if kind == "记待您确认并敲搭档" else "confirm:自动:"
                        expected = f"{prefix}合并进基线:{target}:{tok}:{str(pr['head'])[:8]}"
                        if action["key"].split(f":{issue}:", 1)[-1] != expected:
                            self.flag("R5-R6", step, f"期望确认键 {expected}，实际 {action['key']}")
            if contradiction and not (
                any("host-contradict:" in a["key"] for a in actions)
                or any(w["on"] == "搭档" and "host-contradict:" in w["ref"] for w in waits)
            ):
                self.flag("R5-S2", step, f"{issue} 宿主与 Git 矛盾时未敲搭档")

    def patch_forge(self, patch, issue):
        event, target, *args = patch
        if event == "pr":
            pr = self.forge.get_pr(issue, target)
            if pr is None:
                suffix = sha256(target.encode()).hexdigest()
                self.forge.set_pr(issue, target, pr_id=f"PR-{target}", head=suffix,
                                  required_ci={"test": "pass"})
        elif event == "head":
            self.forge.update_pr_head(issue, target, "b" * 40)
        elif event in {"conflict", "replace-pr", "repair-pr"}:
            pr = self.forge.get_pr(issue, target)
            self.forge.set_pr(issue, target, pr_id=f"replacement-{pr['pr']}" if event == "replace-pr" else pr["pr"],
                              head=pr["head"], required_ci=pr["required_ci"], conflict=event == "conflict")
        elif event == "issue":
            self.forge.update_issue(issue, state=target, closed_at=args[0] if args else None)
        elif event == "drop-session":
            self.forge.data["sessions"].pop(f"{issue}:{target}", None)
            self.forge.save()
        elif event == "session":
            self.forge.set_session(f"{issue}:{target}", **args[0])
        else:
            raise ModelError(f"未知模拟平台动作 {patch!r}")

    def apply(self, event, *, stopping=()):
        if event.forge:
            self.patch_forge(event.forge, event.issue)
        if event.argv:
            argv = list(event.argv)
            if event.fields is not None:
                payload = self.path / "input.md"
                header = "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in event.fields.items())
                payload.write_text(f"---\n{header}---\n{event.name}\n", encoding="utf-8")
                argv += ["--file", str(payload)]
            written = self.call(argv, event.name, event.cwd, reject=event.reject, expect=event.expect,
                                stopping=stopping)
            for rec in written:
                self.stats[f"record:{rec['kind']}"] += 1
                if rec["kind"] == "brief" and rec["stage"] in {"4", "5", "6", "3.修-B1", "3.修-B2"}:
                    self.stats[f"brief-unit:{rec['stage']}"] += 1
                if rec["kind"] == "brief" and re.search(r"^裁决:receipt:3\.修-B\d+#\d+:P2$", rec["stage"]):
                    self.stats["brief-unit:P2两批未修转裁决"] += 1
                if rec["kind"] == "merge":
                    self.stats[f"merge-failure:{rec['reason']}"] += 1
                if rec["kind"] == "patrol":
                    self.stats[f"patrol-finding:{rec['finding']}"] += 1
                if rec["kind"] == "bell" and rec["key"].startswith("bell:stop-fail:"):
                    self.stats["bell:stop-fail"] += 1
        self.stats[event.name] += 1

    def key(self):
        issues = [canonical(self.forge, self.home, issue, global_order=len(self.issues) > 1)
                  for issue in self.issues]
        sessions = {key: {k: v for k, v in row.items() if k not in {"created_at", "updated_at", "at"}}
                    for key, row in self.forge.data["sessions"].items()}
        return sha256(dump([self.config, issues, sessions, sorted(self.late_deliveries)]).encode()).hexdigest()

    def snapshot(self):
        return self.forge.path.read_bytes(), self.log.read_bytes(), frozenset(self.late_deliveries)

    def restore(self, snapshot):
        self.forge.path.write_bytes(snapshot[0])
        self.log.write_bytes(snapshot[1])
        self.late_deliveries = set(snapshot[2])
        self.forge.reload()

    def observe(self, step):
        if len(self.issues) == 1:
            return Position(self, self.call(["next", "--issue", ISSUE], step))
        output = self.call(["next"], step)
        return MultiPosition(self, output)


class Position:
    def __init__(self, world, output, issue=ISSUE):
        self.world = world
        self.ref = issue
        self.output = {**output, **{key: [row for row in output[key] if row["issue"] == issue]
                                    for key in ("actions", "waiting")}}
        self.issue = world.forge.get_issue(issue)
        self.key = world.key()
        self.snapshot = world.snapshot()
        self.ended = "loop:已结束" in self.issue["labels"]
        rows = list(read_records(self.issue))
        voided = {r["comment"] for _, r in rows if r["kind"] == "void"}
        self.records = {r["key"]: (cid, r) for cid, r in rows if cid not in voided}
        self.actions = [self.action(a) for a in self.output["actions"]]

    def action(self, action):
        command = action.get("record")
        if not command:
            raise ModelError(f"动作没有公开命令 {action!r}")
        argv = tuple(shlex.split(command))[1:]
        return Event(f"调度/{action['type']}", argv, cwd="roles/调度", issue=action["issue"])

    def stopping(self):
        targets = {event.argv[-1].removeprefix(f"stop:{self.ref}:")
                   for event in self.actions if event.argv[0] == "stop"}
        # An executed but failed stop remains in force while next waits for repair.
        prefix = f"bell:stop-fail:{self.ref}:"
        targets.update(key.removeprefix(prefix) for key in self.records if key.startswith(prefix))
        for target in targets:
            key = f"brief:{target}"
            if all(k not in self.records for k in (f"receipt:{target}", f"ruling:{target}", f"stopped:{key}")):
                yield f"{self.ref}:{key}"

    def local(self, ref):
        return local(ref, self.ref)

    def get(self, key):
        return self.records.get(self.local(key), (0, {}))[1]

    def waiting(self, actor):
        return [(self.local(w["ref"]), self.get(w["ref"])) for w in self.output["waiting"]
                if w["on"] == actor and w.get("why") != "等名额"]

    def workdir(self, key):
        brief = self.get(key)
        workdir = brief.get("workdir")
        if workdir is None:
            main_slug = self.issue["repo"].replace("/", "+")
            unit_seg = str(brief["stage"]).replace(":", "+")
            part_slug = REPO.replace("/", "+")
            return f"work/{main_slug}-{self.issue['number']}/{unit_seg}#{brief['attempt']}/{part_slug}"
        if isinstance(workdir, list):
            workdir = workdir[0]
        if isinstance(workdir, dict):
            workdir = workdir[REPO]
        return str(Path(workdir).resolve().relative_to(self.world.home.resolve()))

    def session(self, key, name, command, fields, *extra, forge=()):
        brief = self.get(key)
        if command == "record":
            argv = ("record", extra[0], "--issue", self.ref, "--stage", brief["stage"],
                    "--attempt", str(brief["attempt"]), "--refs", key)
        else:
            argv = (command, "--brief", f"{self.ref}:{key}", *extra)
        return Event(name, argv, fields, self.workdir(key), forge, issue=self.ref)

    def receipt(self, key, status="完成", *, result="通过", fix="all", confirm=None, missing=False, problems=(), reviews=None, design=None, design_file=False):
        brief = self.get(key)
        unit = brief["stage"]
        checks = [{"id": c["id"] if isinstance(c, dict) else f"C{i}",
                   "ok": status != "卡住", "evidence": "模拟验收"}
                  for i, c in enumerate(brief["done_when"], 1)]
        fields = {"status": status, "checks": checks, "outputs": []}
        name = f"会话/回执/{status}"
        if status == "卡住":
            fields["reason"] = "卡住"
        if confirm:
            name += f"/{confirm}"
            fields.update(question="选择验收口径", options=["采用甲", "采用乙"], after_confirm=confirm)
        if unit == "4" and status != "卡住":
            fields["result"] = result
            name += f"/{result}"
        if unit.startswith("3.修-"):
            pids = [p["pid"] if isinstance(p, dict) else p for p in brief["problems"]]
            fields["fixes"] = {p: "没修好" if fix == "partial" and p == "P2" else "修好" for p in pids}
            name += "/部分修好" if fix == "partial" else "/全修好"
        if problems:
            fields["problems"] = list(problems)
        is_completing = status == "完成" or (status == "待确认" and confirm == "完成")
        if reviews is None:
            eff_reviews = (
                [{"round": 1, "pass": True, "blocking": 0, "summary": "默认独立实证验收通过"}]
                if (unit.startswith("3.") and is_completing)
                else []
            )
        else:
            eff_reviews = list(reviews)
        if eff_reviews:
            fields["reviews"] = eff_reviews
        if design is not None:
            fields["design"] = {"body": design, "origin": "模拟会话更新"}
        extra = ("--design-file", str(self.world.path / "design.md")) if design_file else ()
        delivery = unit.startswith("3.") and status != "卡住"
        pr = ("pr", key.removeprefix("brief:")) if delivery and not missing else ()
        event = self.session(key, name + ("/无PR" if missing else ""), "receipt", fields, *extra, forge=pr)
        kinds = (["design"] if design is not None or design_file else [])
        kinds.extend(["review"] * len(eff_reviews) + ["problem"] * len(problems))
        return replace(event, expect="split:" + ",".join([*kinds, "receipt"])) if kinds else event

    def answer(self, ask, value, **fields):
        row = self.get(ask)
        field = "choice" if row.get("options") else "decision"
        return record(f"答复/{row['topic']}/{value}", "confirm", {field: value, **fields},
                      "--refs", ask, issue=self.ref)

    def ruling(self, key, outcome, pid=None, triage=None):
        fields = {"outcome": outcome, "instructions": "按回执记录推进"}
        if pid:
            fields["triage"] = {pid: triage}
        return self.session(key, f"会话/裁决/{outcome}" + (f"/{triage}" if pid else ""),
                            "ruling", fields)

    def patrol(self, key, finding):
        return record(f"巡检/{finding}", "patrol",
                      {"finding": finding, "target": key, "evidence": "模拟宿主巡检"},
                      cwd="roles/巡检", issue=self.ref)

    def live_briefs(self):
        # next's explicit session waits are the normal source. With an action
        # pending, an existing host session can still return before it is stopped.
        return [key for key, (_, row) in self.records.items()
                if row["kind"] == "brief" and self.host(key).get("state") == "running"
                and all(prefix + key.removeprefix("brief:") not in self.records
                        for prefix in ("receipt:", "ruling:"))
                and "stopped:" + key not in self.records]

    def host(self, key):
        return self.world.forge.get_session(f"{self.ref}:{key}") or {}

    def crash_patrol(self):
        for key, row in self.waiting("巡检"):
            if row.get("kind") == "brief":
                return Event("巡检/查宿主", ("patrol", "--issue", self.ref, "--ignore-grace"), cwd="roles/巡检",
                             issue=self.ref)
        return None

    def host_exits(self):
        for key, (_, row) in self.records.items():
            if row["kind"] != "brief" or self.host(key).get("state") != "running":
                continue
            suffix = key.removeprefix("brief:")
            if f"receipt:{suffix}" in self.records or f"ruling:{suffix}" in self.records:
                yield Event("宿主/自然退出", forge=("session", key, {"state": "exited",
                            "exit_reason": "normal_exit"}), issue=self.ref)

    def late_writes(self):
        for event in self.host_exits():
            key = event.forge[1]
            unit = self.get(key)["stage"]
            ask = {"topic": "待您裁决", "recommendation": "返工"}
            yield replace(self.session(key, "晚到写入/ask", "ask", ask), reject=True)
            if unit.startswith("裁决:"):
                original = self.get(key.replace("brief:", "ruling:", 1))
                yield replace(self.ruling(key, original["outcome"]), name="晚到写入/ruling", reject=True)
                yield replace(self.session(key, "晚到写入/record ask", "record", ask, "ask"), reject=True)
                continue
            yield replace(self.receipt(key), name="晚到写入/receipt", forge=(), reject=True)
            if unit.startswith("3."):
                yield replace(self.session(key, "晚到写入/review", "record",
                                      {"round": 1, "pass": False, "blocking": 1}, "review"), reject=True)
            if unit == "4":
                yield replace(self.session(key, "晚到写入/problem", "problem", problem("P1")), reject=True)
                yield replace(self.session(key, "晚到写入/record problem", "record", problem("P1"),
                                      "problem"), reject=True)
            if unit in {"1", "2"}:
                yield Event("晚到写入/design", ("design", "--issue", self.ref, "--stage", unit,
                            "--file", str(self.world.path / "late-design.md")), cwd=self.workdir(key),
                            reject=True, issue=self.ref)

    def early_close(self):
        return Event("搭档/提前按完成收尾",
                     ("close", "--issue", self.ref, "--result", "完成", "--reason", "模拟搭档提前结单"),
                     reject=True, issue=self.ref)

    def close(self):
        return Event("平台/外部关单", forge=("issue", "closed", "2026-12-05T10:00:00+08:00"), issue=self.ref)

    def design(self, filename="late-design.md"):
        return Event("搭档/重记设计", ("design", "--issue", self.ref, "--file",
                     str(self.world.path / filename)), issue=self.ref)

    def partner_races(self, focus):
        # Inject each partner change once, only around the old live attempt.
        live = self.live_briefs()
        delivery = "brief:3.1#1"
        if focus == "design-race" and delivery in live and not self.get("design:v2"):
            yield self.design()
        if focus == "problem-race" and "brief:5#1" in live and not self.get("problem:P1:1"):
            yield record("搭档/代记问题", "problem", problem("P1"), issue=self.ref)
        if focus in {"pause-design", "pause-patrol", "route-race"} and self.get(delivery) and not self.get("stopped:" + delivery):
            if not any(r["kind"] == "run" and r["state"] == "off" for _, r in self.records.values()):
                yield record("搭档/停工", "run", {"state": "off"}, issue=self.ref)
            if focus == "route-race" and not self.get("plan:v2"):
                yield record("搭档/新路线省略档位", "plan", plan(False, version=2), issue=self.ref)

    def recovery(self, retro):
        # Legal responses are driven by the public waiting ref and reason.
        choices = []
        for key, row in self.waiting("搭档"):
            kind = row.get("kind")
            if key.startswith(("bell:stop-fail:", "bell:host-contradict:", "host-contradict:")):
                brief = self.local(row["refs"][0])
                if self.host(brief).get("state") == "running":
                    choices.append(Event("搭档/修好宿主", forge=("session", brief,
                                         {"stop_fail": False, "state": "exited"}), issue=self.ref))
                else:
                    choices.append(Event("搭档/作废停止失败门铃",
                                         ("void", "--issue", self.ref, "--comment",
                                          str(self.records[key][0]), "--reason", "宿主已修复"), issue=self.ref))
            elif self.issue["state"] == "closed" and (key == "intake" or "external-close:" in key):
                choices += [
                    Event("搭档/重开外部关单", forge=("issue", "open"), issue=self.ref),
                    Event("搭档/补收尾", ("close", "--issue", self.ref, "--result", "暂停",
                                       "--reason", "用户确认外部关闭"), issue=self.ref),
                ]
            elif key.startswith("ask:入口:"):
                choices.append(Event("搭档/重问入口", ("reask", "--ask", f"{self.ref}:{key}"), issue=self.ref))
            elif kind == "confirm":
                ask = self.local(row.get("refs", [""])[0])
                choice = row.get("choice")
                if ask.startswith("ask:入口:") and row.get("decision") == "拒绝":
                    choices.append(Event("搭档/重问入口", ("reask", "--ask", f"{self.ref}:{ask}"), issue=self.ref))
                elif choice in {"回需求规划", "改计划", "按裁决改计划"}:
                    redo = ("2", "4") if choice == "回需求规划" else ()
                    stages = UNIT_NAMES if redo else tuple(u for u in UNIT_NAMES if u != "3.2")
                    choices.append(record(f"搭档/新路线/{'redo 2,4' if redo else '删 3.2'}",
                                          "plan", plan(retro, version=1 + max(r["version"] for _, r in self.records.values()
                                                                      if r["kind"] == "plan"),
                                                       redo=redo, stages=stages),
                                          "--refs", ask, issue=self.ref))
            elif kind in {"intake", "run"}:
                choices.append(record("搭档/开工", "run", {"state": "on"}, issue=self.ref))
        return choices

    def repeated_ruling(self, stage, attempt):
        if not stage or not attempt or attempt < 2:
            return False
        state = checker._Issue(self.ref, self.issue, self.issue["assignee"])
        previous = 0
        for session in state.sessions:
            if session.role != "裁决" or not session.delivery or session.late_delivery:
                continue
            kind, target = checker._trigger(state, session.unit)
            if kind not in ("unit", "merge"):
                continue
            unit, number = checker._target_attempt(state, target)
            if unit == stage and number < attempt:
                previous = max(previous, session.delivery["_id"])
        if not previous:
            return False

        def signature(until):
            plan, tier = state.effective_plan_tier(until)
            plan = plan or {}
            return (tier, plan.get("stages") or [], plan.get("gates") or {}, plan.get("confirm") or {},
                    plan.get("review_limit"), plan.get("prod_verify", False), plan.get("mainline_merge", False))

        redo_stage = "4" if stage.startswith("3.修-B") else stage
        for row in state.records:
            if row["_id"] <= previous or row["kind"] not in ("plan", "confirm"):
                continue
            plan = state.effective_plan(row["_id"])
            if plan and redo_stage in plan.get("redo", []) and plan is not state.effective_plan(previous):
                return False
        if signature(previous) != signature(None):
            return False

        def baseline(until):
            designs, confirmed = checker._design_state(state, until)
            if confirmed:
                return confirmed.get("需求设计"), confirmed.get("测试期望")
            if stage == "2" and designs:
                return design_hashes(designs[-1])
            return None

        current = baseline(None)
        return current is None or current == baseline(previous)

    def rulings(self, key):
        unit = self.get(key)["stage"]
        trigger = unit.removeprefix("裁决:")
        if trigger.startswith("认不出"):
            return [self.ruling(key, "超出授权")]
        row = self.get(trigger)
        target = self.get(row.get("target", ""))
        stage = target.get("stage") or row.get("stage")
        if trigger.startswith("problem:") or re.search(r":P[12]$", trigger):
            pid = trigger.split(":")[1] if trigger.startswith("problem:") else trigger.rsplit(":", 1)[1]
            return [self.ruling(key, "问题分诊", pid, triage)
                    for triage in ("修", "不修", "改设计")] + [self.ruling(key, "超出授权")]
        attempt = target.get("attempt") or row.get("attempt")
        locked = stage and any(r["kind"] == "review" and r["stage"] == stage
                               and r["attempt"] == attempt and
                               r["round"] == 1 and r["pass"] is False
                               for _, r in self.records.values())
        if trigger.startswith("review:") or stage == "5":
            outcomes = ("超出授权",)
        elif locked:
            outcomes = ("返工", "超出授权") if (type(attempt) is int and attempt == 1) else ("超出授权",)
        elif stage == "跟进":
            outcomes = ("重开跟进", "超出授权")
        elif trigger.startswith("merge:"):
            outcomes = ("返工", "改计划", "超出授权")
        else:
            outcomes = ("返工", "放行", "改计划", "超出授权")
        if "返工" in outcomes and self.repeated_ruling(stage, attempt):
            outcomes = tuple(value for value in outcomes if value != "返工")
        return [self.ruling(key, outcome) for outcome in outcomes]

    def answers(self):
        return [self.answer(key, value) for key, row in self.waiting("用户")
                for value in (row.get("options") or ["同意", "拒绝"])]

    def environment(self, key):
        rows = sorted(self.records.values())
        cutoff = max((cid for cid, r in rows if r["kind"] == "plan" and "4" in r.get("redo", [])),
                     default=0)
        problems = {}
        for cid, row in rows:
            if cid <= cutoff:
                continue
            kind = row["kind"]
            if kind == "problem":
                problems[row["pid"]] = row.copy()
            elif kind == "receipt" and row.get("fixes") and f"{row['stage']}#{row['attempt']}" in self.issue["merged_prs"]:
                for pid, result in row["fixes"].items():
                    if pid in problems and result == "修好":
                        problems[pid]["state"] = "已修"
            elif kind == "ruling" and row["outcome"] == "问题分诊":
                for pid, triage in row.get("triage", {}).items():
                    if pid in problems:
                        problems[pid]["triage"] = triage
            elif kind == "confirm" and row.get("choice") in {"修", "不修", "改设计", "改为修", "改为不修"}:
                ask = self.get(row["refs"][0])
                candidates = [pid for pid in problems if re.search(rf"(?<!\w){pid}(?!\w)", ask["key"])]
                if len(candidates) == 1:
                    problems[candidates[0]]["triage"] = row["choice"].removeprefix("改为")
        pending = any(r["state"] != "关闭" and (r["triage"] in {"有争议", "改设计"} or
                      r["triage"] == "修" and r["state"] == "待修") for r in problems.values())
        return self.receipt(key, result="有问题" if pending else "通过")

    def work(self):
        for key in self.live_briefs():
            unit = self.get(key)["stage"]
            if unit.startswith("裁决:"):
                yield self.rulings(key)
            elif unit == "4":
                yield [self.environment(key)]
            elif unit != "跟进":
                yield [self.receipt(key)]

    def progress(self, retro):
        """A fixed, cooperative response policy used after fault injection stops."""
        if self.ended:
            return None
        recovery = self.recovery(retro)
        if self.actions:
            event = self.actions[0]
            if event.argv[0] == "merge":
                target = event.argv[-1].split(f":{self.ref}:", 1)[1]
                pr = self.world.forge.get_pr(self.ref, target)
                if pr and pr["conflict"]:
                    return Event("平台/修好PR冲突", forge=("repair-pr", target), issue=self.ref)
            return event
        if recovery:
            return recovery[0]
        for key, row in self.waiting("用户"):
            options = row.get("options")
            if not options:
                return self.answer(key, "同意")
            preferences = ("不修", "放行", "按原计划返工", "返工", "停跟", "收尾（暂停）")
            return self.answer(key, next((v for v in preferences if v in options), options[0]))
        patrol = self.crash_patrol()
        if patrol:
            return patrol
        for outcomes in self.work():
            return next((ev for ev in outcomes if ev.name.endswith("/不修")), outcomes[0])
        return None

    def reactions(self, retro, focus):
        if self.ended:
            return []
        events = self.actions + self.recovery(retro) + self.answers()
        if focus in {"design-race", "problem-race", "pause-design", "pause-patrol", "route-race"}:
            events += list(self.partner_races(focus))
        if focus in {"host-order", "late-write"}:
            events += list(self.host_exits())
        if focus == "late-write":
            events += list(self.late_writes())
        if focus == "early-close" and not any(r["kind"] in {"receipt", "close"}
                                             for _, r in self.records.values()):
            events.append(self.early_close())
        if self.issue["state"] == "open" and focus in {"race", "host", "follow"}:
            if not any(r["kind"] == "close" or r["key"].startswith("bell:external-close:")
                       for _, r in self.records.values()):
                events.append(self.close())
        runs = [r["state"] for _, r in self.records.values() if r["kind"] == "run"]
        follows = [r["action"] for _, r in self.records.values()
                   if r["kind"] == "follow" and r["action"] in {"开始", "停"}]
        if len(runs) < 2 and runs and runs[-1] == "on" and focus in {"race", "host", "follow"}:
            events.append(record("搭档/停工", "run", {"state": "off"}, issue=self.ref))
        if focus in {"race", "host", "follow"} and not follows:
            events.append(record("搭档/开始跟进", "follow", {"action": "开始", "group": "demo-group"},
                                 issue=self.ref))
        if follows and follows[-1] == "开始":
            events.append(record("搭档/停止跟进", "follow", {"action": "停", "group": "demo-group"},
                                 issue=self.ref))

        for event in self.actions:
            arg = event.argv[-1]
            if arg.startswith(f"stop:{self.ref}:") and focus in {"race", "host", "follow"}:
                key = "brief:" + arg.split(f"{self.ref}:", 1)[1]
                if self.host(key).get("state") == "running" and not self.host(key).get("stop_fail"):
                    events.append(Event("平台/宿主结束失败注入",
                                        forge=("session", key, {"stop_fail": True}), issue=self.ref))
            if arg.startswith(f"merge:{self.ref}:") and focus in {"merge", "race"}:
                key = arg.split(f"{self.ref}:", 1)[1]
                pr = self.world.forge.get_pr(self.ref, key)
                if pr and pr["state"] == "open":
                    if not pr["conflict"]:
                        events.append(Event("平台/PR冲突", forge=("conflict", key), issue=self.ref))
                    if pr["head"] != "b" * 40:
                        events.append(Event("平台/确认后换head", forge=("head", key), issue=self.ref))
                    if not pr["pr"].startswith("replacement-"):
                        events.append(Event("平台/确认后同head换PR", forge=("replace-pr", key), issue=self.ref))

        for outcomes in self.work():
            events.extend(outcomes)
        if focus in {"design-race", "pause-design", "pause-patrol"} and f"{self.ref}:brief:3.1#1" in self.stopping():
            events = [replace(event, fields={**event.fields,
                              "reviews": [{"round": 1, "pass": True, "blocking": 0}]})
                      if event.argv[:3] == ("receipt", "--brief", f"{self.ref}:brief:3.1#1") else event
                      for event in events]
        for key in self.live_briefs():
            brief = self.get(key)
            unit = brief["stage"]
            if unit.startswith("裁决:"):
                continue
            findings = [r["finding"] for _, r in self.records.values()
                        if r["kind"] == "patrol" and self.local(r.get("target", "")) == key]
            if focus == "host-boot" and not findings:
                events.extend([
                    Event("宿主/漏开删除会话", forge=("drop-session", key), issue=self.ref),
                    Event("宿主/开会话失败", forge=("session", key, {"state": "exited",
                           "exit_reason": "simulated_launch_failure"}), issue=self.ref),
                ])
            if focus in {"host", "follow", "race"} and not findings:
                events.append(Event("平台/会话崩溃", forge=("session", key, {"state": "exited",
                                     "exit_reason": "simulated_crash"}), issue=self.ref))
                events.append(self.patrol(key, "上下文过长"))
            if focus in {"host", "follow", "race"} and findings.count("偏离") < 2:
                events.append(self.patrol(key, "偏离"))
            if unit == "跟进":
                if focus == "follow":
                    for action in ("摘要", "新承诺"):
                        if not any(r["kind"] == "follow" and r["action"] == action
                                   for _, r in self.records.values()):
                            events.append(record(f"跟进/{action}", "follow",
                                                 {"action": action, "group": "demo-group"},
                                                 cwd=self.workdir(key), issue=self.ref))
                continue
            if unit == "4":
                if focus == "problem" and brief["attempt"] == 1:
                    for pids in (("P1",), ("P2",), ("P1", "P2"), ("P2", "P1")):
                        problems = [problem(pid, "修" if pid == "P1" else "有争议") for pid in pids]
                        events.append(self.receipt(key, result="有问题", problems=problems))
                continue
            if unit.startswith("3.") and focus in {"host", "race", "review"} and unit == "3.1":
                reviews = [{
                    "round": 1,
                    "pass": False,
                    "blocking": 1,
                    "blocking_items": [{
                        "anchor": "AC-1",
                        "trigger_surface": "public_cli_or_api",
                        "scope_origin": "r1_initial" if brief["attempt"] == 1 else "r1_unfixed",
                    }],
                }]
                events.append(replace(self.receipt(key, "卡住", reviews=reviews),
                                      name="会话/评审超限"))
                if focus == "review":
                    events.append(replace(self.receipt(key, reviews=reviews), forge=(),
                                          name="会话/评审超限试交完成", reject=True))
            if unit.startswith("3.修-") and focus == "problem":
                problems = [p["pid"] if isinstance(p, dict) else p for p in brief["problems"]]
                if "P2" in problems and len(problems) >= 2:
                    events.append(self.receipt(key, fix="partial"))
            if focus in {"receipt", "race", "merge", "retro"}:
                events.append(self.receipt(key, "卡住"))
                for confirm in ("继续", "完成"):
                    events.append(self.receipt(key, "待确认", confirm=confirm))
                if unit.startswith("3."):
                    events.append(self.receipt(key, missing=True))
        patrol = self.crash_patrol()
        if patrol:
            events.append(patrol)
        return events


def problem(pid, triage="修", state="待修"):
    return {"pid": pid, "triage": triage, "state": state, "baseline": "c" * 40, "repro": f"复现 {pid}"}


class MultiPosition:
    def __init__(self, world, output):
        self.world = world
        self.output = output
        self.positions = [Position(world, output, ref) for ref in world.issues]
        self.actions = [self.positions[0].action(a) for a in output["actions"]]
        self.ended = all(p.ended for p in self.positions)
        first = self.positions[0]
        self.key, self.snapshot = first.key, first.snapshot
        self.records = {f"{p.ref}:{key}": value for p in self.positions for key, value in p.records.items()}

    def waiting(self, actor):
        return [wait for p in self.positions for wait in p.waiting(actor)]

    def stopping(self):
        for position in self.positions:
            yield from position.stopping()

    def reactions(self, retro, focus):
        extra = [event for p in self.positions for event in p.reactions(retro, focus)
                 if event not in p.actions]
        return self.actions + extra

    def progress(self, retro):
        if self.actions:
            return next(p.progress(retro) for p in self.positions if p.ref == self.actions[0].issue)
        return next(
            (event for p in self.positions if (event := p.progress(retro)) is not None), None)


@dataclass(frozen=True)
class Campaign:
    name: str
    retro: bool
    focus: str
    prefix: tuple = ()
    depth: int = 2
    cap: int = 45
    rollout_cap: int = 250
    capacity: int | None = None
    stages: tuple = tuple(UNIT_NAMES)
    tier: str | None = None
    review_limit: int = 1
    witness: str | None = None


class Search:
    def __init__(self, world, campaign):
        self.world = world
        self.campaign = campaign
        self.nodes = {}
        self.transitions = {}
        self.recovery_edges = {}
        self.verified = set()
        self.failed = set()
        self.findings = []
        self.edges = set()
        self.max_depth = 0
        self.cut = Counter()
        self.setup = []
        self.seed_position = None

    def remember(self, position):
        if position.key not in self.nodes:
            if len(self.nodes) >= self.campaign.rollout_cap:
                raise StateLimit
            self.nodes[position.key] = position
        return self.nodes[position.key]

    def evidence(self, key, event, error):
        finding_type = ("安全性" if isinstance(error, CheckerViolation)
                        else "活性" if isinstance(error, LiveFailure) else "检查器")
        self.findings.append((finding_type, str(error), key, event))
        self.world.stats[f"finding:{finding_type}"] += 1

    def shortest_evidence(self):
        if not self.findings:
            return []
        parents = {}
        if self.seed_position is not None:
            start = self.seed_position.key
            parents[start] = (None, None)
            queue = deque([start])
            while queue:
                key = queue.popleft()
                for target, event in self.transitions.get(key, ()):
                    if target not in parents:
                        parents[target] = (key, event)
                        queue.append(target)
        result = []
        for kind, message, key, trigger in self.findings:
            trail = [trigger] if trigger else []
            while key is not None:
                key, event = parents[key]
                if event:
                    trail.append(event)
            result.append((kind, message, self.setup + list(reversed(trail))))
        return result

    def move(self, parent, event):
        try:
            self.world.restore(parent.snapshot)
            self.world.apply(event, stopping=set(parent.stopping()))
            self.world.stats["steps"] += 1
            position = self.world.observe(event.name)
        except ModelError as exc:
            self.evidence(parent.key, event, exc)
            return None
        finally:
            for alert in self.world.alerts:
                self.evidence(parent.key, event, alert)
            self.world.alerts.clear()
        position = self.remember(position)
        self.edges.add((parent.key, event.name, position.key))
        self.transitions.setdefault(parent.key, []).append((position.key, event))
        return position

    def seed(self):
        setup = []
        for issue in self.world.issues:
            setup.extend([
                Event("搭档/登记", ("new", "--repo", REPO, "--title", f"Bounded demo {issue[-1]}",
                                    "--file", str(self.world.path / "design.md")), issue=issue),
                Event("搭档/记设计", ("design", "--issue", issue, "--file",
                                     str(self.world.path / "design.md")), issue=issue),
                record("搭档/初始路线", "plan",
                       plan(self.campaign.retro, stages=self.campaign.stages, tier=self.campaign.tier,
                            review_limit=self.campaign.review_limit), issue=issue),
            ])
        # The reverse order tests FIFO against issue-number ordering.
        setup.extend(record("搭档/开工", "run", {"state": "on"}, issue=issue)
                     for issue in reversed(self.world.issues))
        for event in setup:
            self.setup.append(event)
            self.world.apply(event)
        position = self.remember(self.world.observe("初始路线"))
        self.seed_position = position
        for alert in self.world.alerts:
            self.evidence(position.key, None, alert)
        self.world.alerts.clear()
        for selector in self.campaign.prefix:
            for _ in range(90):
                self.world.restore(position.snapshot)
                try:
                    event = select(position, selector, self.campaign.retro)
                except ModelError as exc:
                    self.evidence(position.key, None, exc)
                    return position
                if event:
                    break
                step = position.progress(self.campaign.retro)
                if step is None:
                    self.evidence(position.key, None, ModelError(f"检查点 {selector} 不可达，停在 {position.output}"))
                    return None
                position = self.move(position, step)
                if position is None:
                    return None
            else:
                raise ModelError(f"检查点超出前缀深度 {selector}")
            if event.name != "@":
                position = self.move(position, event)
                if position is None:
                    return None
        self.world.restore(position.snapshot)
        status = self.world.call(["status", "--issue", ISSUE], "检查点 status")
        if status[0]["issue"] != ISSUE:
            raise ModelError(f"status 返回错误需求 {status!r}")
        self.world.stats[f"checkpoint:{status[0]['current_stage']}"] += 1
        return position

    def bfs(self, seed):
        queue = deque([(seed, 0)])
        admitted = {seed.key}
        local_steps = {}
        while queue:
            position, depth = queue.popleft()
            self.max_depth = max(self.max_depth, depth)
            if position.ended:
                continue
            if depth == self.campaign.depth:
                self.cut["深度"] += 1
                continue
            if len(admitted) >= self.campaign.cap:
                self.cut["状态数"] += 1
                continue
            self.world.restore(position.snapshot)
            events = position.reactions(self.campaign.retro, self.campaign.focus)
            events = list({(e.name, e.argv, dump(e.fields), dump(e.forge)): e for e in events}.values())
            if len(position.actions) > 1:
                self.world.stats["多调度动作并存"] += 1
            for event in events:
                if len(admitted) >= self.campaign.cap:
                    self.cut["状态数"] += 1
                    break
                target = self.move(position, event)
                if target is not None and event in position.actions:
                    local_steps[position.key, event.argv[-1]] = target.key
                if target is not None and target.key not in admitted:
                    admitted.add(target.key)
                    queue.append((target, depth + 1))
        for source in admitted:
            opts = [event.argv[-1] for event in self.nodes[source].actions]
            for first in opts:
                for second in opts:
                    middle = local_steps.get((source, first))
                    if first != second and (middle, second) in local_steps:
                        self.world.stats["同批调度顺序已执行"] += 1
                        self.world.stats[f"调度顺序/{first.split(':', 1)[0]}→{second.split(':', 1)[0]}"] += 1
        return admitted

    def verify(self, admitted):
        # Memoize cooperative continuations. A full path from every BFS node
        # witnesses reachability, including waits encountered on that path.
        # Check the original checkpoint first, then alternate paths in
        # deterministic order. Newly reached suffix states share this witness.
        for start in sorted(admitted, key=lambda key: len(self.nodes[key].records)):
            path = {}
            key = start
            for _ in range(144):
                if key in self.verified or key in self.failed:
                    break
                position = self.nodes[key]
                if position.ended:
                    self.verified.add(key)
                    break
                if key in path:
                    cycle = list(path.values())[list(path).index(key):]
                    commands = [shlex.join(event.argv) if event.argv else event.name for event in cycle]
                    self.evidence(key, None, LiveFailure(f"无故障推进重复同一规范化状态，循环命令 {commands}"))
                    self.failed.add(key)
                    break
                self.world.restore(position.snapshot)
                event = position.progress(self.campaign.retro)
                if event is None:
                    status = self.world.call(["status", "--issue", ISSUE], "阻塞状态")
                    self.evidence(key, None, LiveFailure(f"无合法推进动作 {position.output}，台账 {status}"))
                    self.failed.add(key)
                    break
                path[key] = event
                if key in self.recovery_edges:
                    key = self.recovery_edges[key]
                    continue
                target = self.move(position, event)
                if target is None:
                    self.failed.add(key)
                    break
                self.recovery_edges[key] = target.key
                if not position.actions and any(position.waiting(actor) for actor in ("用户", "搭档")):
                    self.world.stats["由用户或搭档等待恢复"] += 1
                key = target.key
            else:
                self.cut["推演步数"] += 1
                continue
            if key in self.verified:
                self.verified.update(path)
            elif key in self.failed:
                self.failed.update(path)

    def verify_race_paths(self):
        witness = self.campaign.witness
        if witness is None or self.findings or self.cut["推演步数"]:
            return
        old = "3.1#1" if witness.startswith("design") else "5#1"
        paths = set()
        for key in self.verified:
            position = self.nodes[key]
            if not position.ended:
                continue
            if old == "3.1#1" and not position.get("design:v2"):
                continue
            if old == "5#1" and not position.get("problem:P1:1"):
                continue
            records = position.records
            merged = position.issue["merged_prs"]
            late = f"{ISSUE}:brief:{old}" in position.snapshot[2]
            receipt = f"receipt:{old}" in records
            stopped = records.get(f"stopped:brief:{old}", (0, {}))[0]
            new = f"{old.split('#')[0]}#2"
            reopened = records.get(f"brief:{new}", (0, {}))[0]
            ok = 0 < stopped < reopened
            if old == "3.1#1":
                first, second = (position.issue["prs"].get(attempt, {}) for attempt in (old, new))
                design_id, updated = records["design:v2"]
                prior_hashes = design_hashes(position.get("design:v1"))
                changed_topics = (
                    {"需求设计"}
                    if prior_hashes != design_hashes(updated)
                    else set()
                )
                reapproved = {
                    r["topic"] for cid, r in records.values()
                    if design_id < cid < reopened and r["kind"] == "ask"
                    and "design:v2" in r["key"] and any(
                        cid < reply_id < reopened and reply["kind"] == "confirm" and reply.get("decision") == "同意"
                        and r["key"] in [position.local(ref) for ref in reply.get("refs", [])]
                        for reply_id, reply in records.values()
                    )
                }
                ok = (ok and old not in merged and new in merged
                      and bool(changed_topics) and changed_topics <= reapproved
                      and first.get("pr") is not None and first.get("pr") == second.get("pr")
                      and position.get(f"brief:{old}")["branch"].endswith("-r1")
                      and position.get(f"brief:{old}")["branch"] == position.get(f"brief:{new}")["branch"])
            else:
                repair = merged.get("3.修-B1#1", {}).get("after_comment_id", 0)
                ask = records.get("ask:合并主分支:5#2", (0, {}))[0]
                ok = (ok and stopped < repair < reopened < ask and "ask:合并主分支:5#1" not in records)
                if "4" in self.campaign.stages:
                    retest, row = records.get("receipt:4#2", (0, {}))
                    ok = ok and repair < retest < reopened and row.get("result") == "通过"
                else:
                    ok = ok and "brief:4#1" not in records
            if not ok:
                self.evidence(key, None, CheckerViolation("P-1/2", "检查收尾",
                              f"{old} 停妥、修复/重审、重开及确认/合并的证据不符"))
            else:
                path = "迟到后先停" if late else "已正常交回并停妥" if receipt else "先停且未交回"
                paths.add(path)
        expected = ({"已正常交回并停妥"} if witness == "design-stopped"
                    else {"先停且未交回", "迟到后先停"})
        if missing := expected - paths:
            self.evidence(self.seed_position.key, None, ModelError(f"缺少验证至收尾的竞态顺序：{sorted(missing)}"))
        for path in paths:
            self.world.stats[f"证实/{witness}/{path}"] += 1

    def verify_pause_paths(self):
        focus = self.campaign.focus
        if focus not in {"pause-design", "pause-patrol"} or self.findings:
            return
        paths = set()
        for key in self.verified:
            position = self.nodes[key]
            if not position.ended or f"{ISSUE}:brief:3.1#1" not in position.snapshot[2]:
                continue
            records = position.records
            stopped = records["stopped:brief:3.1#1"][0]
            receipt = records["receipt:3.1#1"][0]
            off = next((cid for cid, r in records.values() if r["kind"] == "run" and r["state"] == "off"), 0)
            resumed = any(cid > stopped and r["kind"] == "run" and r["state"] == "on"
                          for cid, r in records.values())
            if 0 < off < stopped and receipt < stopped and resumed:
                paths.add("停工后抢交" if off < receipt else "抢交后停工")
        if len(paths) != 2:
            self.evidence(self.seed_position.key, None, ModelError(f"停工、抢交、强制结束、复工的收尾路径不完整：{paths}"))
        for path in paths:
            self.world.stats[f"证实/{focus}/{path}"] += 1

    def run(self):
        admitted = set()
        try:
            seed = self.seed()
            if seed is not None:
                admitted = self.bfs(seed)
                self.verify(set(self.nodes))
                self.verify_race_paths()
                self.verify_pause_paths()
        except Deadline:
            self.cut["时间"] += 1
        except StateLimit:
            self.cut["总状态数"] += 1
        except (CheckerViolation, LiveFailure, ModelError) as exc:
            self.evidence(None, None, exc)
        return {
            "name": self.campaign.name,
            "stats": self.world.stats,
            "states": set(self.nodes),
            "admitted": admitted,
            "edges": self.edges,
            "verified": self.verified,
            "failed": self.failed,
            "depth": self.max_depth,
            "cut": dict(self.cut),
            "findings": self.shortest_evidence(),
        }


def select(position, selector, retro):
    """Prefix selectors operate on the same public events used by the BFS."""
    kind, *args = selector.split("|")
    if kind == "fifo":
        issue, queued = (f"{REPO}#{n}" for n in args[:2])
        opened = [a for a in position.output["actions"] if a["type"] == "开会话"]
        waits = [w for w in position.output["waiting"] if w.get("why") == "等名额"]
        if [a["issue"] for a in opened] != [issue] or not any(w["issue"] == queued for w in waits):
            raise ModelError(f"FIFO 期望 {issue} 先开，{queued} 排队，实际 {position.output}")
        filtered = position.world.call(["next", "--issue", queued], "R5-R10 单需求名额")
        if any(a["type"] == "开会话" for a in filtered["actions"]) or not any(
            w.get("why") == "等名额" for w in filtered["waiting"]
        ):
            raise ModelError(f"带 --issue 的 next 未保留全局排队 {filtered}")
        position.world.stats["证实/R5-R10 全局及单需求 FIFO"] += 1
        return Event("@")
    if kind == "capacity":
        queued = f"{REPO}#{args[0]}"
        if not any(w["issue"] == queued and w.get("why") == "等名额" for w in position.output["waiting"]):
            raise ModelError(f"期望 {queued} 等名额，实际 {position.output}")
        position.world.stats["证实/R5-R10 占用中排队"] += 1
        return Event("@")
    if kind == "act-issue":
        return next((a for a in position.actions if a.issue == f"{REPO}#{args[0]}"
                     and a.name == f"调度/{args[1]}"), None)
    briefs = position.live_briefs() if isinstance(position, Position) else []
    if kind == "at":
        return Event("@") if any(position.get(k)["stage"] == args[0] and
                                 (len(args) == 1 or position.get(k)["attempt"] == int(args[1]))
                                 for k in briefs) else None
    if kind == "waiting":
        return Event("@") if any(row.get("topic") == args[0] for _, row in position.waiting("用户")) else None
    if kind in {"action", "act"}:
        match = next((a for a in position.actions if a.name == f"调度/{args[0]}"
                      and (len(args) == 1 or args[1] in a.argv[-1])), None)
        return Event("@") if kind == "action" and match else match
    if kind == "event":
        all_events = position.reactions(retro, args[0])
        return next((e for e in all_events if e.name == args[1]
                     and (len(args) == 2 or args[2] in dump([e.argv, e.forge, e.fields]))), None)
    if kind == "patrol-match":
        brief = next((key for key in briefs if args[0] in position.get(key)["stage"]), None)
        return position.patrol(brief, args[1]) if brief else None
    if kind == "late-receipt":
        key = f"brief:{args[0]}"
        if key not in briefs:
            return None
        extra = {"reviews": [{"round": 1, "pass": True, "blocking": 0}]} if args[0].startswith("3.") else {"design": DESIGN}
        return replace(position.receipt(key, **extra), name="会话/迟到回执", expect="late")
    if kind == "stale-stop":
        return Event("调度/执行旧停止动作", ("stop", "--action", f"stop:{ISSUE}:{args[0]}"),
                     cwd="roles/调度", expect="新记")
    if kind == "replace-before-answer":
        return Event("平台/答复前同head换PR", forge=("replace-pr", args[0]))
    if kind == "answer-old-pr":
        asks = [r for _, r in position.records.values() if r.get("topic") == "合并进基线"
                and r["kind"] == "ask" and r["stage"] == args[0] and r["attempt"] == int(args[1])]
        if not asks:
            return None
        return replace(position.answer(asks[0]["key"], "同意"), name="答复/合并进基线/同意旧提问",
                       expect="bind-old-pr")
    if kind == "stale-merge":
        return Event("调度/执行旧合并动作", ("merge", "--action", f"merge:{ISSUE}:{args[0]}"),
                     cwd="roles/调度", expect="PR 状态被改")
    if kind == "design-stale-merge":
        return Event("调度/尝试合入旧设计 PR", ("merge", "--action", f"merge:{ISSUE}:3.1#1"),
                     cwd="roles/调度", expect="拒并")
    if kind == "early-close":
        return position.early_close()
    if kind == "late-write":
        return next((e for e in position.late_writes() if e.name.endswith("/" + args[0])), None)
    if kind in {"fail", "fix", "no-pr", "deliver"}:
        key = next((k for k in briefs if position.get(k)["stage"] == args[0]), None)
        if key:
            if kind == "deliver":
                return position.receipt(key, design=DESIGN if len(args) > 1 and args[1] == "design" else None,
                                        design_file=len(args) > 1 and args[1] == "design-file")
            return position.receipt(key, "卡住" if kind == "fail" else "完成",
                                    fix="partial" if kind == "fix" else "all", missing=kind == "no-pr")
        return None
    if kind == "fail-env-pass":
        key = next((k for k in briefs if position.get(k)["stage"] == "4"), None)
        if key:
            return replace(position.receipt(key), name="会话/遗留待修试交通过", reject=True)
        return None
    if kind == "env":
        key = next((k for k in briefs if position.get(k)["stage"] == "4"), None)
        if key:
            problems = [problem(pid, triage) for pid, triage in zip(args[::2], args[1::2])]
            return position.receipt(key, result="有问题", problems=problems)
        return None
    if kind == "void-problem":
        row = next(((cid, r) for cid, r in position.records.values()
                    if r["kind"] == "problem" and r["pid"] == args[0]), None)
        return Event("搭档/作废错误问题记录", ("void", "--issue", ISSUE, "--comment", str(row[0]),
                     "--reason", "用户确认该问题记录有误")) if row else None
    if kind == "ruling-overreach":
        key = next((key for key in briefs if position.get(key)["stage"].startswith("裁决:")), None)
        return replace(position.ruling(key, "放行"), name="会话/被锁尝试试裁决放行", reject=True) if key else None
    if kind in {"ruling", "late-ruling"}:
        event = next((ev for k in briefs if position.get(k)["stage"].startswith("裁决:")
                      for ev in position.rulings(k) if ev.name == f"会话/裁决/{args[0]}"), None)
        return replace(event, name="会话/迟到裁决", expect="late") if event and kind == "late-ruling" else event
    if kind == "revive":
        key = f"brief:{args[0]}"
        if position.get("stopped:" + key):
            return Event("宿主/停妥后复活", forge=("session", key, {"state": "running", "exit_reason": None}))
        return None
    if kind == "answer":
        topic, value, *modifiers = args
        for key, row in position.waiting("用户"):
            if row["topic"] == topic:
                fields = {}
                if "reset" in modifiers:
                    fields["reset"] = True
                if "problems" in modifiers:
                    fields["problems"] = [problem("P1")]
                if "keep-pr" in modifiers:
                    fields["answer"] = "不要推倒重来，请在原 PR 修正"
                if "old-pr" in modifiers:
                    fields["pr"] = "PR-incorrect"
                return replace(position.answer(key, value, **fields), reject="old-pr" in modifiers)
        return None
    if kind == "replay-problem-answer":
        return replace(position.answer("ask:合并主分支:5#1", "拒绝", problems=[problem("P1")]), expect="已存在")
    if kind == "tier":
        key = f"brief:{args[0]}"
        if not position.get(key):
            return None
        body = next(c["body"] for c in position.issue["comments"] if c["id"] == position.records[key][0])
        if not position.get("plan:v2") or not re.search(rf"档位：{args[1]}(?:[（。\n]|$)", body):
            raise ModelError(f"P-3 省略档位后 {key} 未继续按 {args[1]} 开工")
        position.world.stats[f"证实/P-3 {key} 继承{args[1]}"] += 1
        return Event("@")
    if kind == "route":
        version = int(args[0])
        fields = plan(retro, version=version, tier="定型" if args[1] == "降档" else None,
                      review_limit=int(args[1]) if args[1].isdigit() else 1)
        return replace(record(f"搭档/新路线/{args[1]}", "plan", fields), reject=args[1] == "降档")
    if kind == "reviews":
        if "brief:3.1#1" not in briefs:
            return None
        count, status, outcome = args
        count = int(count)
        reviews = [
            {
                "round": i,
                "pass": i == count and outcome == "通过",
                "blocking": int(i != count or outcome != "通过"),
                **(
                    {
                        "blocking_items": [
                            {
                                "anchor": "AC-1",
                                "trigger_surface": "public_cli_or_api",
                                "scope_origin": "r1_initial" if i == 1 else "r1_unfixed",
                            }
                        ]
                    }
                    if (i != count or outcome != "通过")
                    else {}
                ),
            }
            for i in range(1, count + 1)
        ]
        event = position.receipt("brief:3.1#1", status, reviews=reviews,
                                 confirm="完成" if status == "待确认" else None)
        return replace(event, name=f"会话/回执/{status}/{count}轮{outcome}",
                       reject=outcome == "未过" and status != "卡住")
    if kind == "merged":
        if args[0] not in position.issue["merged_prs"]:
            return None
        position.world.stats[f"证实/合进基线/{args[0]}"] += 1
        return Event("@")
    if kind == "open-pr":
        return Event("平台/打开原 PR", forge=("pr", args[0]))
    if kind == "design":
        return position.design(*args)
    if kind == "bad-replan":
        for key, row in position.waiting("搭档"):
            if row.get("choice") == "回需求规划":
                ask = position.local(row["refs"][0])
                stages = tuple(unit for unit in UNIT_NAMES if unit != "2")
                return replace(record("搭档/回规划路线缺阶段2", "plan",
                                      plan(retro, version=2, redo=("2", "4"), stages=stages),
                                      "--refs", ask), reject=True)
        return None
    if kind == "raise-review-limit":
        route = plan(retro, version=2)
        route["review_limit"] = 2
        return record("搭档/提高评审轮数", "plan", route)
    if kind == "redo":
        return record("搭档/路线 redo 3.1", "plan", plan(retro, version=2, redo=("3.1",)))
    if kind == "lineage":
        key = "brief:3.1#2"
        new = position.get(key)
        if not new:
            return None
        new_pr = position.world.forge.get_pr(ISSUE, "3.1#2")
        old_pr = position.world.forge.get_pr(ISSUE, "3.1#1")
        branch = f"loopwork/{REPO.replace('/', '+')}-1-3.1-r{args[0]}"
        first = position.get("brief:3.1#1")
        original = f"loopwork/{REPO.replace('/', '+')}-1-3.1-r1"
        if first.get("branch") != original or new.get("branch") != branch or not old_pr or (args[0] == "1" and new_pr != old_pr
                                                        or args[0] == "2" and new_pr is not None):
            raise ModelError(f"R5-R8 期望 {branch}，旧 PR {old_pr}，实得分支 {new.get('branch')}、PR {new_pr}")
        position.world.stats[f"证实/R5-R8 血统 r{args[0]}"] += 1
        return Event("@")
    if kind == "expect-action":
        expected, *forbidden = args
        keys = [a.argv[-1] for a in position.actions]
        if not any(expected in key for key in keys) or any(
            bad in key for bad in forbidden for key in keys
        ):
            raise ModelError(f"期望动作 {expected}，禁止 {forbidden}，实得 {keys}")
        position.world.stats[f"证实/{expected}"] += 1
        return Event("@")
    raise ModelError(f"未知检查点选择器 {selector}")


def campaigns(quick):
    if quick:
        return [
            Campaign("quick-自动合并", False, "plain", ("at|3.1",), 1, 6, 80),
            Campaign("quick-人工确认与复盘", True, "retro", ("at|6",), 1, 6, 110),
        ]
    problem = ("env|P1|修|P2|有争议",)
    batch = (*problem, "ruling|问题分诊/修")
    follow = ("event|follow|搭档/开始跟进", "at|跟进")
    crash = ("event|host|平台/会话崩溃", "event|host|巡检/查宿主")
    merge = ("event|merge|平台/PR冲突", "act|合进基线")
    return [
        Campaign("承接和规划", False, "plain", ("at|1",), 3, 18),
        Campaign("规划双确认顺序", False, "plain",
                 ("deliver|1|design", "deliver|2|design-file", "act|结束会话"), 2, 16),
        Campaign("入口答复与重问", True, "plain", ("waiting|确认开工",), 3, 15),
        Campaign("交付回执与复盘关", False, "receipt", ("at|3.1",), 3, 14, 450),
        Campaign("回执提问各选项", False, "plain",
                 ("at|3.1", "event|receipt|会话/回执/待确认/继续", "waiting|回执提问"), 1, 6),
        Campaign("回执转裁决", False, "receipt", ("fail|3.2",), 3, 18),
        Campaign("改计划各答复", False, "plain", ("fail|3.1", "ruling|改计划", "waiting|改计划"), 1, 8),
        Campaign("待您裁决各答复", False, "plain", ("fail|3.1", "ruling|超出授权"), 3, 18),
        Campaign("人工合并确认与换头", True, "merge", ("waiting|合并进基线",), 2, 12, 450),
        Campaign("连续合并失败", False, "merge", ("at|3.1", *merge, "act|合进基线"), 2, 10, 400),
        Campaign("找不到PR", False, "merge", ("no-pr|3.1",), 2, 15),
        Campaign("双会话停启与外部关单", False, "race", (*follow, "at|3.1"), 2, 8, 980),
        Campaign("外部关单停止阶段与跟进", False, "plain",
                 (*follow, "at|3.1", "event|host|平台/外部关单"), 2, 10, 400),
        Campaign("宿主停止失败与作废恢复", False, "host",
                 (*follow, "at|3.1", "event|host|平台/外部关单",
                  "event|host|平台/宿主结束失败注入", "act|结束会话"), 2, 7, 560),
        Campaign("外部关单重开或补收尾", True, "plain",
                 ("at|3.1", "event|host|平台/外部关单", "act|结束会话",
                  "act|记门铃并敲门铃"), 2, 12),
        Campaign("上下文过长停止后重开", False, "plain",
                 ("at|3.1", "event|host|巡检/上下文过长|3.1"), 2, 12),
        Campaign("偏离和跟进裁决", False, "follow",
                 (*follow, "event|follow|巡检/偏离|跟进", "act|记门铃并敲门铃",
                  "event|follow|巡检/偏离|跟进"), 2, 6, 950),
        Campaign("跟进裁决的两个用户选项", False, "plain",
                 (*follow, "event|follow|巡检/偏离|跟进", "act|记门铃并敲门铃",
                  "event|follow|巡检/偏离|跟进", "ruling|超出授权", "waiting|待您裁决"), 2, 6, 460),
        Campaign("跟进写摘要和新承诺", False, "plain",
                 (*follow, "event|follow|跟进/摘要", "event|follow|跟进/新承诺"), 0, 1, 200),
        Campaign("跟进裁决双停跟", False, "plain",
                 (*follow, "patrol-match|跟进|偏离", "act|记门铃并敲门铃", "patrol-match|跟进|偏离",
                  "ruling|超出授权", "waiting|待您裁决", "event|plain|搭档/停止跟进",
                  "answer|待您裁决|停跟"), 0, 1, 400),
        Campaign("评审锁死", False, "review",
                 ("at|3.1", "event|review|会话/评审超限试交完成", "event|review|会话/评审超限",
                  "raise-review-limit", "ruling-overreach"), 2, 12, 500),
        Campaign("评审锁死后停工与偏离", False, "plain",
                 ("at|3.1", "patrol-match|3.1|偏离", "event|review|会话/评审超限",
                  "event|host|搭档/停工", "expect-action|stop:|patrol-warn:",
                  "act|结束会话"), 1, 8),
        Campaign("停工不掩盖跟进强制停", False, "plain",
                 (*follow, "patrol-match|跟进|偏离", "act|记门铃并敲门铃", "patrol-match|跟进|偏离",
                  "event|follow|搭档/停工", "expect-action|stop:", "act|结束会话"), 0, 1, 420),
        Campaign("连续失联", False, "host", ("at|3.1", *crash, *crash), 2, 9, 670),
        Campaign("问题写入顺序", False, "problem", ("at|4",), 3, 15),
        Campaign("争议裁决与问题选项", False, "problem", problem, 3, 16, 340),
        Campaign("改设计与重做", False, "problem", (*problem, "ruling|问题分诊/改设计"), 3, 14),
        Campaign("R5-R2 回规划路线缺阶段拒收", False, "plain",
                 (*problem, "ruling|问题分诊/改设计", "answer|改设计|回需求规划",
                  "bad-replan"), 1, 8),
        Campaign("全修好与部分修好", False, "problem", (*batch, "at|3.修-B1"), 3, 15),
        Campaign("连续两批没有修好P2", False, "problem",
                 (*batch, "fix|3.修-B1", "fail-env-pass", "env|P3|修", "fix|3.修-B2", "at|4"), 2, 18),
        Campaign("验证未过的各答复", False, "problem",
                 ("env|P1|修", "void-problem|P1", "waiting|环境验证未过"), 2, 14),
        Campaign("上线卡住交给用户", True, "retro", ("fail|5", "ruling|超出授权"), 2, 18),
        Campaign("收尾后开启复盘", True, "retro", ("at|6",), 2, 14),
    ]


def host_campaigns():
    context31 = ("at|3.1", "event|host|巡检/上下文过长|3.1")
    return [
        Campaign("H1-回执在Git而宿主仍运行", False, "host-order",
                 ("at|1", "event|plain|会话/回执/完成"), 4, 16),
        Campaign("H1-裁决落账后开下一会话", False, "host-order",
                 ("fail|3.1", "ruling|返工", "late-write|ask", "late-write|record ask", "late-write|ruling"), 3, 12),
        Campaign("H1-回执在Git时合基线", False, "host-order",
                 ("at|3.1", "event|plain|会话/回执/完成"), 3, 12),
        Campaign("H1-回执在Git时收尾", False, "host-order",
                 ("at|5", "event|plain|会话/回执/完成", "act|记待您确认并敲搭档",
                  "event|plain|答复/合并主分支/同意", "act|记收尾", "act|收尾步骤"), 2, 12),
        Campaign("H2-简报已记宿主漏开", False, "host-boot", ("at|1",), 3, 16),
        Campaign("H3-宿主结束失败", False, "host",
                 (*context31, "event|host|平台/宿主结束失败注入|3.1", "act|结束会话"), 3, 12, 500),
        Campaign("H4-停止动作与回执交错", False, "host-order",
                 (*context31, "action|结束会话", "late-receipt|3.1#1", "stale-stop|3.1#1",
                   "expect-action|open:xiet0104/demo#1:3.1#2|merge:"), 3, 12),
        Campaign("H4-停止动作与裁决交错", False, "host-order",
                 ("fail|3.1", "patrol-match|裁决:|上下文过长", "action|结束会话", "late-ruling|返工",
                  "stale-stop|裁决:receipt:3.1#1#1"), 1, 6, 350),
        Campaign("H4-停止失败后迟到回执", False, "plain",
                 (*context31, "event|host|平台/宿主结束失败注入|3.1", "act|结束会话",
                  "late-receipt|3.1#1"), 2, 10, 240),
        Campaign("H4-二次偏离后迟到回执", False, "plain",
                 ("at|3.1", "patrol-match|3.1|偏离", "act|记门铃并敲门铃",
                  "patrol-match|3.1|偏离", "action|结束会话", "late-receipt|3.1#1",
                  "stale-stop|3.1#1", "expect-action|裁决:patrol:|merge:"), 1, 8, 170),
        Campaign("H5-交回后补写review", False, "late-write",
                 ("at|3.1", "event|plain|会话/回执/完成", "late-write|receipt", "late-write|review"), 2, 10),
        Campaign("H5-交回后补写problem", False, "late-write",
                 ("at|4", "event|plain|会话/回执/完成/通过", "late-write|problem", "late-write|record problem"), 2, 10),
        Campaign("H5-交回后补写design", False, "late-write",
                 ("at|2", "event|plain|会话/回执/完成", "late-write|design"), 2, 12),
        Campaign("H6-未完成时搭档直接关单", False, "early-close",
                 ("early-close",), 4, 9),
        Campaign("H6-有会话在跑时搭档直接关单", False, "early-close",
                 ("at|1", "early-close"), 2, 10),
        Campaign("S2-停妥后宿主矛盾", False, "plain", ("revive|1#1",), 3, 12),
        Campaign("R5-R6 同head换PR再执行旧合并", True, "plain",
                 ("event|merge|平台/确认后同head换PR|3.1#1", "stale-merge|3.1#1"), 2, 12),
        Campaign("R5-R6 自动同head换PR", False, "plain",
                 ("event|merge|平台/确认后同head换PR|3.1#1", "stale-merge|3.1#1"), 2, 12),
        Campaign("R5-R6 答复绑定旧提问", True, "plain",
                 ("waiting|合并进基线", "replace-before-answer|3.1#1", "answer-old-pr|3.1|1"), 1, 8),
        Campaign("R5-R6 显式错 PR 拒收", True, "plain",
                 ("answer|合并进基线|同意|old-pr",), 1, 8),
        Campaign("R5-R8 接着改", True, "plain",
                 ("answer|合并进基线|拒绝", "lineage|1"), 2, 12),
        Campaign("R5-R8 推倒重来", True, "plain",
                 ("answer|合并进基线|拒绝|reset", "lineage|2"), 2, 12),
        Campaign("P-4 否定句沿用原 PR", True, "plain",
                 ("answer|合并进基线|拒绝|keep-pr", "lineage|1"), 1, 6),
        Campaign("R5-R8 redo 切新分支", True, "plain",
                 ("waiting|合并进基线", "redo", "lineage|2"), 1, 8),
        Campaign("R5-R9 上线拒绝走修复", False, "plain",
                 ("answer|合并主分支|拒绝|problems",
                  "expect-action|3.修-B1#1|:5#2", "at|3.修-B1", "at|4|2", "at|5|2",
                  "waiting|合并主分支"), 1, 6),
        Campaign("R5-R10 双需求并发名额", False, "plain",
                 ("fifo|2|1", "act-issue|2|开会话", "capacity|1", "act-issue|2|结束会话",
                  "act-issue|1|开会话"), 0, 1, 650, capacity=1),
    ]


def patch_campaigns(quick):
    design = Campaign("P-1 在跑改设计与抢交", False, "design-race",
                      ("at|3.1", "open-pr|3.1#1"), 2, 9, 220, witness="design-race")
    acceptance = Campaign("P-1、2 阶段5在跑有阶段4", False, "problem-race",
                          ("at|5",), 2, 9, 230, witness="problem-with-4")
    if quick:
        return [design, acceptance]
    stopped = ("at|3.1", "deliver|3.1", "act|结束会话|3.1#1")
    return [
        design, acceptance,
        Campaign("P-1、2 阶段5在跑无阶段4", False, "problem-race", ("at|5",), 2, 9, 210,
                 stages=tuple(unit for unit in UNIT_NAMES if unit != "4"), witness="problem-without-4"),
        Campaign("P-1 停妥但未发合并提问", True, "plain",
                 (*stopped, "design"), 0, 1, 180, witness="design-stopped"),
        Campaign("P-1 已提问未确认时改测试期望", True, "plain",
                 (*stopped, "waiting|合并进基线", "design|new-expectations.md"), 0, 1, 180,
                 witness="design-stopped"),
        Campaign("P-1 已拿合并动作但未执行", True, "plain",
                 (*stopped, "answer|合并进基线|同意", "action|合进基线", "design",
                  "design-stale-merge", "answer|需求设计|同意", "design-stale-merge"),
                 0, 1, 190, witness="design-stopped"),
        Campaign("P-1 停工、改设计与抢交", False, "pause-design",
                 ("at|3.1", "open-pr|3.1#1", "design"), 2, 12, 270),
        Campaign("P-1 停工、巡检与抢交", False, "pause-patrol",
                 ("at|3.1", "patrol-match|3.1|上下文过长"), 2, 12, 260),
        Campaign("P-3 在跑记路线与停工", False, "route-race", ("at|3.1",), 2, 9, 310, tier="实证"),
        Campaign("P-3 省略档位并拒绝显式降档", False, "plain",
                 ("at|3.1", "route|2|降档", "route|2|省略档位", "route|3|降档", "tier|3.2#1|实证"),
                 0, 1, 140, tier="实证"),
        Campaign("P-5 附问题的拒绝确认重放", False, "plain",
                 ("answer|合并主分支|拒绝|problems", "at|5|2", "replay-problem-answer",
                  "deliver|5", "act|结束会话|5#2", "expect-action|合并主分支:5#2|修-B2"),
                 0, 1, 180),
        Campaign("P-6 已交回后调低评审上限", False, "plain",
                 ("at|3.1", "reviews|2|完成|通过", "act|结束会话|3.1#1", "route|2|1",
                  "merged|3.1#1"), 0, 1, 140, review_limit=3),
        Campaign("P-6 卡住附超限完整评审历史", False, "plain",
                 ("at|3.1", "reviews|3|完成|未过", "reviews|3|待确认|未过", "reviews|3|卡住|未过",
                  "route|2|5", "act|结束会话|3.1#1", "expect-action|open:xiet0104/demo#1:裁决:receipt:3.1#1#1",
                  "ruling-overreach", "ruling|超出授权"), 0, 1, 140, review_limit=2),
    ]


def run_campaign(job):
    _configure_utf8_stdio()
    if len(job) == 3:
        root, campaign, deadline = job
        cold_spawn = _is_cold_spawn_enabled(False)
    else:
        root, campaign, deadline, cold_spawn = job
    path = Path(root).resolve() / campaign.name
    path.mkdir()
    started = monotonic()
    result = Search(World(path, deadline, campaign.capacity, cold_spawn=cold_spawn), campaign).run()
    result["seconds"] = monotonic() - started
    if os.environ.get("LOOP_EXPLORE_PROGRESS"):
        first = sorted(result["findings"], key=lambda finding: len(finding[2]))[:3]
        print(dump({"checkpoint": campaign.name, "seconds": round(result["seconds"], 2),
                    "states": len(result["states"]), "findings": [[kind, msg[:850]] for kind, msg, _ in first]}),
              file=sys.stderr, flush=True)
    return result


def show_result(results, elapsed, limits):
    stats = Counter()
    states, admitted, verified, failed, edges = set(), set(), set(), set(), set()
    findings = []
    for result in results:
        stats.update(result["stats"])
        states.update(result["states"])
        admitted.update(result["admitted"])
        verified.update(result["verified"])
        failed.update(result["failed"])
        edges.update(result["edges"])
        findings.extend((result["name"], *f) for f in result["findings"])
    print(dump({
        "limits": limits, "seconds": round(elapsed, 2), "states": len(states),
        "bfs_states": len(admitted), "logical_edges": len(edges),
        "bfs_reached_end": len(admitted & (verified - failed)),
        "bfs_failed": len(admitted & failed),
        "bfs_unverified": len(admitted - verified - failed),
        "reached_end": len(verified - failed), "liveness_failed": len(failed),
        "unverified": len(states - verified - failed),
        "counts": stats,
        "campaigns": [
            {k: r[k] for k in ("name", "depth", "cut", "seconds")} |
            {"bfs": len(r["admitted"]), "states": len(r["states"]),
             "reached_end": len(r["verified"] & r["admitted"])} for r in results
        ],
    }), flush=True)
    shortest = {}
    for name, kind, error, trail in sorted(findings, key=lambda f: len(f[3])):
        # Keep different counterexamples that have different failure diagnostics.
        if error.startswith("宿主-I8"):
            identity = name, "宿主-I8", "已启动" if "同时有主线" in error else "拟启动"
        else:
            identity = kind, error
        if identity in shortest:
            continue
        shortest[identity] = len(trail)
        if len(shortest) <= 60:
            print(dump({"campaign": name, "kind": kind, "error": error,
                        "trail": [ev.name + (" " + shlex.join(ev.argv) if ev.argv else "")
                                  + (" 字段 " + dump(ev.fields) if ev.fields is not None else "")
                                  + (" 平台 " + dump(ev.forge) if ev.forge else "") for ev in trail]}))
    return bool(findings or any(r["states"] - r["verified"] for r in results))


CI_MAX_EXHAUSTIVE_JOBS = 15
LOCAL_MAX_EXHAUSTIVE_JOBS = 4


def default_exhaustive_jobs(
    env: Mapping[str, str] | None = None,
    cpu_count: int | None = None,
) -> int:
    source_env = os.environ if env is None else env
    raw_cpus = os.cpu_count() if cpu_count is None else cpu_count
    cores = max(1, raw_cpus or 1)
    ci_cap = min(CI_MAX_EXHAUSTIVE_JOBS, cores)

    raw_jobs = source_env.get("LOOP_EXHAUSTIVE_JOBS")
    if raw_jobs is not None and raw_jobs.strip() != "":
        try:
            parsed = int(raw_jobs.strip())
        except ValueError as exc:
            raise ValueError(f"LOOP_EXHAUSTIVE_JOBS 必须为正整数，收到: {raw_jobs!r}") from exc
        if parsed < 1:
            raise ValueError(f"LOOP_EXHAUSTIVE_JOBS 必须为正整数，收到: {raw_jobs!r}")
        return min(parsed, ci_cap)

    is_ci = any(
        (source_env.get(key) or "").strip().lower() in _TRUTHY_ENV_VALUES
        for key in ("CI", "GITHUB_ACTIONS")
    )
    if is_ci:
        return ci_cap

    return min(LOCAL_MAX_EXHAUSTIVE_JOBS, max(1, cores // 2))


def main(argv=None):
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="shallow R5 smoke checkpoints")
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="worker processes (default: LOOP_EXHAUSTIVE_JOBS, CI up to 15, or local <= 4)",
    )
    parser.add_argument("--seconds", type=int, help="wall clock budget")
    parser.add_argument("--campaign", action="append", help="run only named checkpoints")
    parser.add_argument(
        "--cold-spawn",
        action="store_true",
        help="disable rotating CLI worker and spawn a fresh subprocess per CLI call",
    )
    suites = parser.add_mutually_exclusive_group()
    suites.add_argument("--baseline-host", action="store_true", help="only the baseline scenarios with the R5 host")
    suites.add_argument("--host-races", action="store_true", help="only the independent host/Git race suite")
    args = parser.parse_args(argv)
    if args.jobs is None:
        try:
            resolved_jobs = default_exhaustive_jobs()
        except ValueError as exc:
            parser.error(str(exc))
    else:
        resolved_jobs = args.jobs
    cold_spawn = _is_cold_spawn_enabled(args.cold_spawn)
    if not cold_spawn:
        try:
            _resolve_cli_worker_max_calls()
        except ValueError as exc:
            parser.error(str(exc))
    all_specs = [] if args.host_races else campaigns(args.quick)
    if not args.baseline_host and (not args.quick or args.host_races):
        all_specs += host_campaigns()
    if not args.baseline_host:
        all_specs += patch_campaigns(args.quick)
    specs = [c for c in all_specs if not args.campaign or c.name in args.campaign]
    if not specs or resolved_jobs < 1 or (args.seconds is not None and args.seconds < 1):
        parser.error("no campaigns or invalid budget")
    seconds = args.seconds or (60 if args.quick else 240)
    start = monotonic()
    with TemporaryDirectory(prefix="loop-r5-bfs-") as root:
        ordered = specs if resolved_jobs == 1 else sorted(specs, key=lambda spec: spec.rollout_cap, reverse=True)
        jobs = [(root, spec, start + seconds, cold_spawn) for spec in ordered]
        if resolved_jobs == 1:
            try:
                results = [run_campaign(job) for job in jobs]
            finally:
                _close_process_cli_worker()
        else:
            with ProcessPoolExecutor(max_workers=min(resolved_jobs, len(specs))) as pool:
                results = list(pool.map(run_campaign, jobs))
    limits = {"seconds": seconds, "local_bfs_states_sum": sum(c.cap for c in specs),
              "jobs": min(resolved_jobs, len(specs)), "max_local_depth": max(c.depth for c in specs),
              "total_state_cap": sum(c.rollout_cap for c in specs), "rollout_steps": 144}
    failed = show_result(results, monotonic() - start, limits)
    return int(failed or any(set(result["cut"]) & {"时间", "总状态数", "推演步数"} for result in results))


if __name__ == "__main__":
    sys.exit(main())
