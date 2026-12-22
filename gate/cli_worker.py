#!/usr/bin/env python3
"""Rotating persistent black-box CLI worker (pure stdlib, macOS & Windows).

This module NEVER imports `xxn_lite_loop` at module top level so test runners
and scenario harnesses stay strictly decoupled from CLI implementation code.
The target entrypoint is lazily imported only inside `serve()` when executed
as a standalone worker subprocess.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import importlib
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SCRIPT = Path(__file__).resolve()
DEFAULT_ENTRYPOINT = "xxn_lite_loop.cli:main"
DEFAULT_MAX_CALLS = 200
COLD_SPAWN_ENV = "LOOP_GATE_COLD_SPAWN"
MAX_CALLS_ENV = "LOOP_CLI_WORKER_MAX_CALLS"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_GRACEFUL_SHUTDOWN_TIMEOUT_S = 2.0
HERMETIC_EXACT_ENV_KEYS = frozenset({"LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "LOOP_CWD"})
HERMETIC_ENV_PREFIX = "XXN_LOOP_"


@contextlib.contextmanager
def temporary_fsync_mode(*, skip: bool) -> Iterator[None]:
    """Scope the temporary-file shortcut to one module, scenario run or worker request."""
    original = os.fsync
    previous = os.environ.get("LOOP_TEST_NO_FSYNC")
    try:
        if skip:
            os.fsync = lambda fd: None
            os.environ["LOOP_TEST_NO_FSYNC"] = "1"
        else:
            os.environ.pop("LOOP_TEST_NO_FSYNC", None)
        yield
    finally:
        os.fsync = original
        if previous is None:
            os.environ.pop("LOOP_TEST_NO_FSYNC", None)
        else:
            os.environ["LOOP_TEST_NO_FSYNC"] = previous


def scrub_hermetic_env(env: Mapping[str, str]) -> dict[str, str]:
    return {
        k: v for k, v in env.items()
        if not k.upper().startswith(HERMETIC_ENV_PREFIX) and k.upper() not in HERMETIC_EXACT_ENV_KEYS
    }


class CliBudgetExceededError(AssertionError):
    """Raised when a scenario exceeds its CLI-call or wall-clock budget."""


def is_cold_spawn_enabled(
    cli_flag: bool = False,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if cold subprocess spawning is requested via flag or env."""
    if cli_flag:
        return True
    source_env = os.environ if env is None else env
    raw = source_env.get(COLD_SPAWN_ENV)
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def resolve_max_calls(
    max_calls: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve the per-worker call rotation threshold (default: 200)."""
    if max_calls is not None:
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError(f"max_calls must be a positive integer, got: {max_calls!r}")
        return max_calls

    source_env = os.environ if env is None else env
    raw = source_env.get(MAX_CALLS_ENV)
    if raw is not None and raw.strip() != "":
        try:
            parsed = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{MAX_CALLS_ENV} must be a positive integer, got: {raw!r}") from exc
        if parsed < 1:
            raise ValueError(f"{MAX_CALLS_ENV} must be a positive integer, got: {raw!r}")
        return parsed
    return DEFAULT_MAX_CALLS


def _sync_environ(
    target_env: Mapping[str, str],
    *,
    environ: Any = None,
    is_windows: bool | None = None,
) -> None:
    """Synchronize process environment in-place, handling Windows case-insensitivity."""
    env_map = os.environ if environ is None else environ
    windows_mode = (os.name == "nt") if is_windows is None else is_windows

    if windows_mode:
        desired_by_upper: dict[str, tuple[str, str]] = {}
        for k, v in target_env.items():
            key_str = str(k)
            desired_by_upper[key_str.upper()] = (key_str, str(v))

        for existing_key in list(env_map.keys()):
            upper = existing_key.upper()
            target_pair = desired_by_upper.get(upper)
            if target_pair is None:
                env_map.pop(existing_key, None)
            elif env_map is not os.environ and existing_key != target_pair[0]:
                env_map.pop(existing_key, None)

        for key_str, val_str in desired_by_upper.values():
            if env_map.get(key_str) != val_str:
                env_map[key_str] = val_str
        return

    desired = {str(k): str(v) for k, v in target_env.items()}
    for existing_key in list(env_map.keys()):
        if existing_key not in desired:
            env_map.pop(existing_key, None)
    for key_str, val_str in desired.items():
        if env_map.get(key_str) != val_str:
            env_map[key_str] = val_str


def _load_entrypoint(spec: str) -> Callable[[list[str]], Any]:
    """Lazily import `<module>:<attr>` inside the worker subprocess."""
    if ":" not in spec:
        raise ValueError(f"Invalid entrypoint spec (expected module:attr): {spec!r}")
    mod_name, attr_path = spec.split(":", 1)
    if not mod_name or not attr_path:
        raise ValueError(f"Invalid entrypoint spec (expected module:attr): {spec!r}")

    repo_root_str = str(REPO_ROOT)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)

    obj: Any = importlib.import_module(mod_name)
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    if not callable(obj):
        raise TypeError(f"Entrypoint {spec!r} is not callable")
    return obj


def _normalize_exit_code(value: Any, err_stream: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    err_stream.write(f"{value}\n")
    return 1


def _write_protocol_frame(proto_out: io.BufferedWriter, payload: dict[str, Any]) -> None:
    line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    proto_out.write(line)
    proto_out.flush()


def serve(entrypoint_spec: str = DEFAULT_ENTRYPOINT) -> int:
    """Run the NDJSON worker loop with protocol fds physically isolated from stdio."""
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.set_inheritable(proto_in_fd, False)
    os.set_inheritable(proto_out_fd, False)
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(proto_in_fd, os.O_BINARY)  # type: ignore[attr-defined]
        msvcrt.setmode(proto_out_fd, os.O_BINARY)  # type: ignore[attr-defined]

    devnull_r = os.open(os.devnull, os.O_RDONLY)
    devnull_w = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_r, 0)
        os.dup2(devnull_w, 1)
    finally:
        os.close(devnull_r)
        os.close(devnull_w)

    safe_base_cwd = os.getcwd()
    base_env = dict(os.environ)
    base_argv = list(sys.argv)
    orig_stdin = sys.stdin
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr
    pid = os.getpid()

    entrypoint = _load_entrypoint(entrypoint_spec)

    with os.fdopen(proto_in_fd, "rb") as proto_in, os.fdopen(proto_out_fd, "wb") as proto_out:
        while True:
            raw_line = proto_in.readline()
            if not raw_line:
                break
            if not raw_line.strip():
                continue

            req = json.loads(raw_line.decode("utf-8"))
            if req.get("cmd") == "shutdown":
                break
            if req.get("cmd") == "ping":
                _write_protocol_frame(proto_out, {"id": req.get("id", 0), "pong": True, "pid": pid})
                continue

            req_id = req["id"]
            req_argv = [str(a) for a in req.get("argv", ())]
            req_cwd = req.get("cwd")
            req_env = req.get("env")
            req_stdin = str(req.get("stdin", ""))

            in_buf = io.StringIO(req_stdin)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            os_err_payload: dict[str, Any] | None = None
            rc = 0

            try:
                if req_env is not None:
                    _sync_environ(req_env)
                if req_cwd is not None:
                    try:
                        os.chdir(req_cwd)
                    except OSError as exc:
                        filename = exc.filename
                        if filename is not None and not isinstance(filename, str):
                            filename = os.fsdecode(filename) if isinstance(filename, bytes) else str(filename)
                        os_err_payload = {
                            "errno": exc.errno,
                            "strerror": exc.strerror or str(exc),
                            "filename": filename,
                        }

                if os_err_payload is None:
                    sys.argv = ["loop", *req_argv]
                    sys.stdin = in_buf
                    sys.stdout = out_buf
                    sys.stderr = err_buf
                    try:
                        # A persistent process can serve both ordinary and durability tests.
                        with temporary_fsync_mode(skip=os.getenv("LOOP_TEST_NO_FSYNC") == "1"):
                            ret = entrypoint(list(req_argv))
                        rc = _normalize_exit_code(ret, err_buf)
                    except SystemExit as exc:
                        rc = _normalize_exit_code(exc.code, err_buf)
                    except Exception:
                        traceback.print_exc(file=err_buf)
                        rc = 1
            finally:
                sys.stdin = orig_stdin
                sys.stdout = orig_stdout
                sys.stderr = orig_stderr
                sys.argv = list(base_argv)
                try:
                    os.chdir(safe_base_cwd)
                except OSError:
                    pass
                _sync_environ(base_env)

            if os_err_payload is not None:
                _write_protocol_frame(proto_out, {"id": req_id, "os_error": os_err_payload, "pid": pid})
            else:
                _write_protocol_frame(
                    proto_out,
                    {
                        "id": req_id,
                        "rc": rc,
                        "stdout": out_buf.getvalue(),
                        "stderr": err_buf.getvalue(),
                        "pid": pid,
                    },
                )

    return 0


def _stdout_reader_loop(stream: Any, resp_queue: queue.Queue[bytes | None]) -> None:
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


def _stderr_drainer_loop(stream: Any, chunks: list[bytes], lock: threading.Lock) -> None:
    try:
        while True:
            data = stream.read(4096)
            if not data:
                break
            with lock:
                chunks.append(data)
    except (OSError, ValueError):
        pass


def _write_frame_with_deadline(
    stdin_stream: Any,
    data: bytes,
    deadline: float | None,
) -> threading.Thread | None:
    """Write a protocol frame within `deadline`, returning an active writer thread if timed out."""
    if deadline is None:
        stdin_stream.write(data)
        stdin_stream.flush()
        return None

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("request write exceeded timeout budget")

    err_box: list[BaseException] = []

    def _do_write() -> None:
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


class RotatingCliWorker:
    """Client managing a rotating persistent CLI worker subprocess."""

    def __init__(
        self,
        *,
        max_calls: int | None = None,
        cold_spawn: bool | None = None,
        entrypoint: str = DEFAULT_ENTRYPOINT,
        python_executable: str | None = None,
        worker_cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.cold_spawn = is_cold_spawn_enabled(False, env=env) if cold_spawn is None else bool(cold_spawn)
        self.max_calls = (
            DEFAULT_MAX_CALLS
            if (self.cold_spawn and max_calls is None)
            else resolve_max_calls(max_calls, env=env)
        )
        self.entrypoint = entrypoint
        self.python_executable = python_executable or sys.executable
        self.worker_cwd = str(REPO_ROOT if worker_cwd is None else Path(worker_cwd))

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._resp_queue: queue.Queue[bytes | None] | None = None
        self._stderr_chunks: list[bytes] = []
        self._stderr_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._call_count = 0
        self._req_seq = 0
        self._owner_pid: int | None = None
        self.last_pid: int | None = None
        self.total_runs: int = 0
        self._scope_label: str = ""
        self._scope_max_calls: int | None = None
        self._scope_deadline: float | None = None
        self._scope_calls: int = 0
        self.last_scope_calls: int = 0

        self_ref = weakref.ref(self)

        def _cleanup(ref: weakref.ReferenceType[RotatingCliWorker] = self_ref) -> None:
            inst = ref()
            if inst is not None:
                inst.close()

        atexit.register(_cleanup)

    def __enter__(self) -> RotatingCliWorker:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextlib.contextmanager
    def budget_scope(
        self,
        label: str,
        *,
        max_calls: int | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any:
        prev = (self._scope_label, self._scope_max_calls, self._scope_deadline, self._scope_calls)
        self._scope_label = label
        self._scope_max_calls = max_calls
        self._scope_deadline = deadline_monotonic
        self._scope_calls = 0
        self.last_scope_calls = 0
        try:
            yield self
        finally:
            self.last_scope_calls = self._scope_calls
            self._scope_label, self._scope_max_calls, self._scope_deadline, self._scope_calls = prev

    def warmup(self, *, timeout: float = 30.0) -> None:
        """Pre-start the persistent worker and wait until its entrypoint is loaded, without consuming max_calls quota."""
        if self.cold_spawn:
            return
        if self._owner_pid is not None and self._owner_pid != os.getpid():
            self._detach_inherited_state()
            self._lock = threading.Lock()
        deadline = time.monotonic() + timeout
        with self._lock:
            self._ensure_started_locked()
            assert self._proc is not None and self._resp_queue is not None and self._proc.stdin is not None
            self._req_seq += 1
            req_id = self._req_seq
            req_bytes = (
                json.dumps({"id": req_id, "cmd": "ping"}, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            worker_pid = self._proc.pid
            in_flight = True
            try:
                try:
                    timed_out_writer = _write_frame_with_deadline(self._proc.stdin, req_bytes, deadline)
                except TimeoutError as exc:
                    self._terminate_worker_locked(graceful=False)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(cmd=[self.python_executable, str(WORKER_SCRIPT)], timeout=timeout) from exc
                if timed_out_writer is not None:
                    self._terminate_worker_locked(graceful=False, writer_thread=timed_out_writer)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(cmd=[self.python_executable, str(WORKER_SCRIPT)], timeout=timeout)
                wait_timeout = deadline - time.monotonic()
                if wait_timeout <= 0:
                    self._terminate_worker_locked(graceful=False)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(cmd=[self.python_executable, str(WORKER_SCRIPT)], timeout=timeout)
                try:
                    raw_resp = self._resp_queue.get(timeout=wait_timeout)
                except queue.Empty as exc:
                    self._terminate_worker_locked(graceful=False)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(cmd=[self.python_executable, str(WORKER_SCRIPT)], timeout=timeout) from exc
                in_flight = False
            except BaseException:
                if in_flight:
                    self._terminate_worker_locked(graceful=False)
                raise
            if raw_resp is None:
                _, stderr_text = self._terminate_worker_locked(graceful=False, wait_before_kill=1.0)
                raise RuntimeError(f"CLI worker (pid={worker_pid}) terminated during warmup: {stderr_text!r}")
            resp = json.loads(raw_resp.decode("utf-8"))
            if resp.get("id") != req_id or not resp.get("pong"):
                self._terminate_worker_locked(graceful=False)
                raise RuntimeError(f"Unexpected warmup response from CLI worker: {resp!r}")
            self.last_pid = int(resp.get("pid", worker_pid))

    def abort_active(self) -> None:
        """Best-effort kill of an in-flight worker process (used by cross-platform hard-fuse watchdog)."""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def charge_cli_call(self) -> tuple[str, float | None]:
        """Account one CLI invocation (worker or in-process) against active budget scope; return `(label, remaining_s)`."""
        self.total_runs += 1
        scope_label = self._scope_label
        scope_max = self._scope_max_calls
        scope_deadline = self._scope_deadline
        if scope_label or scope_max is not None or scope_deadline is not None:
            self._scope_calls += 1
            self.last_scope_calls = self._scope_calls
            if scope_max is not None and self._scope_calls > scope_max:
                raise CliBudgetExceededError(
                    f"Scenario {scope_label} exceeded CLI call budget: {self._scope_calls} > {scope_max} "
                    "(split matrix or push single-rule checks to gate/tests/ unit tests)"
                )
        if scope_deadline is not None:
            remaining = scope_deadline - time.monotonic()
            if remaining <= 0:
                raise CliBudgetExceededError(
                    f"Scenario {scope_label} exceeded wall-clock hard fuse before CLI call #{self._scope_calls}"
                )
            return scope_label, remaining
        return scope_label, None

    def _detach_inherited_state(self) -> None:
        self._proc = None
        self._resp_queue = None
        self._stderr_chunks = []
        self._reader_thread = None
        self._stderr_thread = None
        self._call_count = 0
        self._owner_pid = None

    def _terminate_worker_locked(
        self,
        *,
        graceful: bool,
        writer_thread: threading.Thread | None = None,
        wait_before_kill: float = 0.0,
    ) -> tuple[int | None, str]:
        proc = self._proc
        if proc is None:
            return None, ""
        if self._owner_pid != os.getpid():
            self._detach_inherited_state()
            return None, ""

        reader_thread = self._reader_thread
        stderr_thread = self._stderr_thread
        stderr_chunks = self._stderr_chunks
        stderr_lock = self._stderr_lock

        self._proc = None
        self._resp_queue = None
        self._stderr_chunks = []
        self._reader_thread = None
        self._stderr_thread = None
        self._call_count = 0
        self._owner_pid = None

        if graceful and proc.poll() is None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.write(b'{"cmd":"shutdown"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                proc.wait(timeout=_GRACEFUL_SHUTDOWN_TIMEOUT_S)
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
        if reader_thread is not None:
            reader_thread.join(timeout=1.0)
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)

        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

        with stderr_lock:
            stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        return proc.returncode, stderr_text

    def _ensure_started_locked(self) -> None:
        if self._proc is not None:
            if self._owner_pid != os.getpid():
                self._detach_inherited_state()
            elif self._proc.poll() is not None:
                self._terminate_worker_locked(graceful=False)

        if self._proc is not None:
            return

        cmd = [self.python_executable, "-B", str(WORKER_SCRIPT)]
        if self.entrypoint != DEFAULT_ENTRYPOINT:
            cmd.extend(["--entrypoint", self.entrypoint])

        worker_env = scrub_hermetic_env(os.environ)
        worker_env["PYTHONUTF8"] = "1"
        worker_env["PYTHONIOENCODING"] = "utf-8"
        worker_env["PYTHONDONTWRITEBYTECODE"] = "1"

        proc = subprocess.Popen(
            cmd,
            cwd=self.worker_cwd,
            env=worker_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        resp_queue: queue.Queue[bytes | None] = queue.Queue()
        stderr_chunks: list[bytes] = []
        stderr_lock = threading.Lock()

        reader = threading.Thread(
            target=_stdout_reader_loop,
            args=(proc.stdout, resp_queue),
            daemon=True,
        )
        drainer = threading.Thread(
            target=_stderr_drainer_loop,
            args=(proc.stderr, stderr_chunks, stderr_lock),
            daemon=True,
        )
        reader.start()
        drainer.start()

        self._proc = proc
        self._resp_queue = resp_queue
        self._stderr_chunks = stderr_chunks
        self._stderr_lock = stderr_lock
        self._reader_thread = reader
        self._stderr_thread = drainer
        self._call_count = 0
        self._owner_pid = os.getpid()

    def _run_cold_spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None,
        env: Mapping[str, str] | None,
        stdin: str,
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        str_argv = [str(a) for a in argv]
        if self.entrypoint == DEFAULT_ENTRYPOINT:
            cmd = [self.python_executable, "-B", "-m", "xxn_lite_loop", *str_argv]
        else:
            cmd = [
                self.python_executable,
                "-B",
                str(WORKER_SCRIPT),
                "--oneshot",
                "--entrypoint",
                self.entrypoint,
                "--",
                *str_argv,
            ]
        run_env = scrub_hermetic_env(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
        run_env.setdefault("PYTHONUTF8", "1")
        run_env.setdefault("PYTHONIOENCODING", "utf-8")
        run_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        self.last_pid = None
        return subprocess.run(
            cmd,
            cwd=os.fspath(cwd) if cwd is not None else None,
            env=run_env,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        stdin: str = "",
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        scope_label, remaining = self.charge_cli_call()
        eff_timeout = timeout
        budget_clamped = False
        if remaining is not None:
            if eff_timeout is None or remaining < eff_timeout:
                eff_timeout = remaining
                budget_clamped = True

        if self.cold_spawn:
            try:
                return self._run_cold_spawn(argv, cwd=cwd, env=env, stdin=stdin, timeout=eff_timeout)
            except subprocess.TimeoutExpired as exc:
                if budget_clamped:
                    raise CliBudgetExceededError(
                        f"Scenario {scope_label} aborted by wall-clock hard fuse during cold CLI call #{self._scope_calls}"
                    ) from exc
                raise

        str_argv = [str(a) for a in argv]
        display_cmd = [self.python_executable, "-m", "xxn_lite_loop", *str_argv]
        if cwd is None:
            req_cwd = os.getcwd()
        else:
            raw_cwd = os.fspath(cwd)
            req_cwd = raw_cwd if os.path.isabs(raw_cwd) else os.path.join(os.getcwd(), raw_cwd)
        req_env = scrub_hermetic_env(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
        deadline = (time.monotonic() + eff_timeout) if eff_timeout is not None else None

        if self._owner_pid is not None and self._owner_pid != os.getpid():
            self._detach_inherited_state()
            self._lock = threading.Lock()

        try:
            return self._run_persistent(
                str_argv=str_argv,
                display_cmd=display_cmd,
                req_cwd=req_cwd,
                req_env=req_env,
                stdin=stdin,
                timeout=eff_timeout,
                deadline=deadline,
            )
        except subprocess.TimeoutExpired as exc:
            if budget_clamped:
                raise CliBudgetExceededError(
                    f"Scenario {scope_label} aborted by wall-clock hard fuse during CLI call #{self._scope_calls}"
                ) from exc
            raise

    def _run_persistent(
        self,
        *,
        str_argv: list[str],
        display_cmd: list[str],
        req_cwd: str,
        req_env: dict[str, str],
        stdin: str,
        timeout: float | None,
        deadline: float | None,
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            self._ensure_started_locked()
            assert self._proc is not None and self._resp_queue is not None and self._proc.stdin is not None

            self._req_seq += 1
            req_id = self._req_seq
            req_bytes = (
                json.dumps(
                    {
                        "id": req_id,
                        "argv": str_argv,
                        "cwd": req_cwd,
                        "env": req_env,
                        "stdin": stdin,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")

            worker_pid = self._proc.pid
            in_flight = False
            try:
                in_flight = True
                try:
                    timed_out_writer = _write_frame_with_deadline(self._proc.stdin, req_bytes, deadline)
                except TimeoutError as exc:
                    self._terminate_worker_locked(graceful=False)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(
                        cmd=display_cmd,
                        timeout=0.0 if timeout is None else timeout,
                    ) from exc
                except (BrokenPipeError, OSError):
                    if self._call_count > 0:
                        self._terminate_worker_locked(graceful=False)
                        self._ensure_started_locked()
                        assert self._proc is not None and self._resp_queue is not None and self._proc.stdin is not None
                        worker_pid = self._proc.pid
                        try:
                            timed_out_writer = _write_frame_with_deadline(self._proc.stdin, req_bytes, deadline)
                        except TimeoutError as exc:
                            self._terminate_worker_locked(graceful=False)
                            self.last_pid = worker_pid
                            in_flight = False
                            raise subprocess.TimeoutExpired(
                                cmd=display_cmd,
                                timeout=0.0 if timeout is None else timeout,
                            ) from exc
                    else:
                        rc, stderr_text = self._terminate_worker_locked(graceful=False, wait_before_kill=1.0)
                        self.last_pid = worker_pid
                        in_flight = False
                        if rc is not None and rc != 0:
                            return subprocess.CompletedProcess(display_cmd, rc, stdout="", stderr=stderr_text)
                        raise RuntimeError(
                            f"CLI worker (pid={worker_pid}) terminated before accepting request: {stderr_text!r}"
                        )

                if timed_out_writer is not None:
                    self._terminate_worker_locked(graceful=False, writer_thread=timed_out_writer)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(
                        cmd=display_cmd,
                        timeout=0.0 if timeout is None else timeout,
                    )

                wait_timeout: float | None = None
                if deadline is not None:
                    wait_timeout = deadline - time.monotonic()
                    if wait_timeout <= 0:
                        self._terminate_worker_locked(graceful=False)
                        self.last_pid = worker_pid
                        in_flight = False
                        raise subprocess.TimeoutExpired(
                            cmd=display_cmd,
                            timeout=0.0 if timeout is None else timeout,
                        )

                try:
                    raw_resp = self._resp_queue.get(timeout=wait_timeout)
                except queue.Empty as exc:
                    self._terminate_worker_locked(graceful=False)
                    self.last_pid = worker_pid
                    in_flight = False
                    raise subprocess.TimeoutExpired(
                        cmd=display_cmd,
                        timeout=0.0 if timeout is None else timeout,
                    ) from exc

                in_flight = False
            except BaseException:
                if in_flight:
                    self._terminate_worker_locked(graceful=False)
                raise

            if raw_resp is None:
                rc, stderr_text = self._terminate_worker_locked(graceful=False, wait_before_kill=1.0)
                self.last_pid = worker_pid
                if rc is not None and rc != 0:
                    return subprocess.CompletedProcess(display_cmd, rc, stdout="", stderr=stderr_text)
                raise RuntimeError(
                    f"CLI worker (pid={worker_pid}) exited cleanly (rc=0) without a response frame. stderr={stderr_text!r}"
                )

            try:
                resp = json.loads(raw_resp.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._terminate_worker_locked(graceful=False)
                raise RuntimeError(f"Corrupted protocol frame from CLI worker: {raw_resp!r}") from exc

            if resp.get("id") != req_id:
                self._terminate_worker_locked(graceful=False)
                raise RuntimeError(f"Protocol response id mismatch: expected {req_id}, got {resp.get('id')!r}")

            self.last_pid = int(resp.get("pid", worker_pid))
            self._call_count += 1
            if self._call_count >= self.max_calls:
                self._terminate_worker_locked(graceful=True)

            if "os_error" in resp:
                err_obj = resp["os_error"]
                raise OSError(
                    err_obj.get("errno"),
                    err_obj.get("strerror", "OS error"),
                    err_obj.get("filename"),
                )

            return subprocess.CompletedProcess(
                display_cmd,
                int(resp["rc"]),
                stdout=str(resp.get("stdout", "")),
                stderr=str(resp.get("stderr", "")),
            )

    def close(self) -> None:
        if self._owner_pid is not None and self._owner_pid != os.getpid():
            self._detach_inherited_state()
            self._lock = threading.Lock()
            return
        with self._lock:
            self._terminate_worker_locked(graceful=True)


_SHARED_LOCK = threading.Lock()
_SHARED_WORKER: RotatingCliWorker | None = None
_SHARED_WORKER_PID: int | None = None
_SHARED_WORKER_CONFIG: tuple[bool, int] | None = None


def get_shared_worker(
    *,
    max_calls: int | None = None,
    cold_spawn: bool | None = None,
) -> RotatingCliWorker:
    """Return a process-local shared RotatingCliWorker matching current env/config."""
    global _SHARED_WORKER, _SHARED_WORKER_PID, _SHARED_WORKER_CONFIG
    eff_cold = is_cold_spawn_enabled(False) if cold_spawn is None else bool(cold_spawn)
    eff_max = DEFAULT_MAX_CALLS if (eff_cold and max_calls is None) else resolve_max_calls(max_calls)
    cur_pid = os.getpid()
    desired_cfg = (eff_cold, eff_max)

    with _SHARED_LOCK:
        if (
            _SHARED_WORKER is not None
            and _SHARED_WORKER_PID == cur_pid
            and _SHARED_WORKER_CONFIG == desired_cfg
        ):
            return _SHARED_WORKER
        if _SHARED_WORKER is not None and _SHARED_WORKER_PID == cur_pid:
            _SHARED_WORKER.close()
        _SHARED_WORKER = RotatingCliWorker(max_calls=eff_max, cold_spawn=eff_cold)
        _SHARED_WORKER_PID = cur_pid
        _SHARED_WORKER_CONFIG = desired_cfg
        return _SHARED_WORKER


def close_shared_worker() -> None:
    """Close and clear the process-local shared RotatingCliWorker if present."""
    global _SHARED_WORKER, _SHARED_WORKER_PID, _SHARED_WORKER_CONFIG
    cur_pid = os.getpid()
    with _SHARED_LOCK:
        worker = _SHARED_WORKER
        owner_pid = _SHARED_WORKER_PID
        _SHARED_WORKER = None
        _SHARED_WORKER_PID = None
        _SHARED_WORKER_CONFIG = None
    if worker is not None and owner_pid == cur_pid:
        worker.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Persistent rotating CLI worker server")
    parser.add_argument(
        "--entrypoint",
        default=DEFAULT_ENTRYPOINT,
        help="Target callable in module:attr format (default: xxn_lite_loop.cli:main)",
    )
    parser.add_argument(
        "--oneshot",
        action="store_true",
        help="Run entrypoint once directly and exit (for cold-spawn testing)",
    )
    parser.add_argument("oneshot_argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    if args.oneshot:
        rest = list(args.oneshot_argv)
        if rest and rest[0] == "--":
            rest = rest[1:]
        entrypoint = _load_entrypoint(args.entrypoint)
        sys.argv = ["loop", *rest]
        try:
            ret = entrypoint(rest)
            return _normalize_exit_code(ret, sys.stderr)
        except SystemExit as exc:
            return _normalize_exit_code(exc.code, sys.stderr)

    return serve(args.entrypoint)


if __name__ == "__main__":
    raise SystemExit(main())
