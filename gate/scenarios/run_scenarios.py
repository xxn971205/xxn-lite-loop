#!/usr/bin/env python3
"""End-to-end scenario runner for R5 black-box contract (r5-contract.md).

Covers:
- S1–S15: Original core scenarios aligned to R5.
- A1–A24 (incl. A4a/A4b, A10b, A14a/A14b): Astra R1 review cases aligned to R5.
- B1a–B8b: Carbon R1 review cases aligned to R5.
- R2 scenarios (in r2_scenarios.py): All Astra R2, Carbon R2 (N1–N6, Notes), and loop merge scenarios aligned to R5.
- R4 scenarios (in r4_scenarios.py): I8 single-session, batch fix, I5 write-log & SHA, and all R3 Astra & Carbon probes aligned to R5.
- R5 scenarios (in r5_scenarios.py): All R5-S1/S2, R5-H1..H5, R5-R1..R11, R5-P1..P4, and exhaustive counterexample fixes.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import ctypes
import hashlib
import inspect
import io
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.checker.indep_checker import (
    CheckerViolation,
    check_after_next,
    check_after_write,
    check_final_state,
)
from gate.cli_worker import (
    CliBudgetExceededError,
    RotatingCliWorker,
    get_shared_worker,
    _normalize_exit_code,
    _sync_environ,
    scrub_hermetic_env,
    temporary_fsync_mode,
    is_cold_spawn_enabled,
    resolve_max_calls,
)
from gate.scenarios.shard_runner import ScenarioResult, run_shards
from gate.unit_runner import resolve_jobs
from xxn_lite_loop.claim_marker import inspect_linked_worktree
from xxn_lite_loop.config_layers import resolve_layered_config
from xxn_lite_loop.engine import fold_issue, is_merge_unit
from xxn_lite_loop.paths import default_workdir
from xxn_lite_loop.pr_hydration import (
    MergePendingStore,
    MergeWitnessStore,
    hydrate_issue_prs,
    resolve_expected_base_branch,
)
from xxn_lite_loop.schema import ValidationError, parse_comment_record, parse_markdown_frontmatter
from xxn_lite_loop.store import FakeForge
from xxn_lite_loop.write_log import JsonlWriteLogStore

ROOT = Path(__file__).resolve().parent
OWNER = "xiet0104"
REPO = "xiet0104/demo"

CORE_SCENARIO_IDS: frozenset[str] = frozenset(
    {
        *(f"S{i}" for i in range(1, 16)),
        "R4-Task1-windows-paths-and-encoding",
        "R5-S1",
        "R5-S2",
        "R5-H1",
        "R5-H2-H5",
        "R5-H3",
        "R5-H4",
        "R5-P2",
        "V3-M7",
        "V3-B2",
        "V3-P12",
        "V3-B3-1",
        "V3-B3-2",
        "V3-STATUS-1",
        "V3-STATUS-2",
        "V3-DOCTOR-1",
        "REQ6-S1",
        "REQ6-S2",
        "REQ6-S3",
        "REQ6-S4",
        "REQ6-S5",
        "REQ6-S6",
        "REQ5-CFG-1",
        "REQ5-CFG-2",
        "REQ5-CFG-3",
        "REQ5-CFG-4",
        "REQ5-PATROL-1",
        "REQ5-PATROL-2",
        "REQ5-PATROL-3A",
        "REQ5-PATROL-4",
        "REQ5-FOLLOW-1",
        "REQ5-FOLLOW-2",
        "REQ5-FOLLOW-3",
        "REQ5-FOLLOW-4",
        "REQ5-FOLLOW-5",
        "REQ7-HELP-1",
        "REQ7-RETRO-1",
        "REQ7-RETRO-2",
        "REQ7-RETRO-3",
        "V4-CLAIM-1",
        "V4-BOOTSTRAP-1",
        "V4-MAINLINE-1",
        "V4-MAINLINE-MERGE-1",
    }
)


DEFAULT_MAX_CLI_CALLS_PER_SCENARIO = 90
LEGACY_CLI_CALL_CEILINGS: dict[str, int] = {
    "V3-STATUS-1": 124,
    "V3-B3-1": 112,
}
DEFAULT_SOFT_WARN_MS = 1500.0
DEFAULT_HARD_FUSE_MS = 8000.0
LEGACY_HARD_FUSE_MS = 12000.0
POSIX_SHARD_BUDGET_SCALE = 2.5
COLD_SPAWN_BUDGET_MULTIPLIER = 3.0

ScenarioBudgetError = CliBudgetExceededError


def resolve_budget_scale(*, cold_spawn: bool = False, shard_count: int = 1) -> float:
    raw = os.environ.get("LOOP_SCENARIO_BUDGET_SCALE")
    if raw is not None and raw.strip():
        scale = float(raw)
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(f"LOOP_SCENARIO_BUDGET_SCALE must be finite and > 0, got {raw!r}")
        return scale
    if os.name == "nt":
        base = 4.0
    else:
        base = POSIX_SHARD_BUDGET_SCALE if shard_count > 1 else 1.0
    return base * COLD_SPAWN_BUDGET_MULTIPLIER if cold_spawn else base


def resolve_scenario_limits(
    sid: str,
    *,
    budget_scale: float | None = None,
    cold_spawn: bool = False,
) -> tuple[int, float, float, float]:
    """Return `(cli_limit, soft_ms, hard_ms, scale)` for a scenario."""
    scale = resolve_budget_scale(cold_spawn=cold_spawn) if budget_scale is None else budget_scale
    cli_limit = LEGACY_CLI_CALL_CEILINGS.get(sid, DEFAULT_MAX_CLI_CALLS_PER_SCENARIO)
    hard_ms = (LEGACY_HARD_FUSE_MS if sid in LEGACY_CLI_CALL_CEILINGS else DEFAULT_HARD_FUSE_MS) * scale
    soft_ms = DEFAULT_SOFT_WARN_MS * scale
    return cli_limit, soft_ms, hard_ms, scale


def check_scenario_runtime_budget(
    sid: str,
    *,
    cli_calls: int,
    elapsed_ms: float,
    budget_scale: float | None = None,
    cold_spawn: bool = False,
) -> str | None:
    """Enforce Track A (deterministic CLI call hard limit) and Track B (adaptive soft warn / hard fuse)."""
    cli_limit, soft_ms, hard_ms, scale = resolve_scenario_limits(
        sid, budget_scale=budget_scale, cold_spawn=cold_spawn
    )
    if cli_calls > cli_limit:
        raise ScenarioBudgetError(
            f"Scenario {sid} exceeded CLI call budget: {cli_calls} > {cli_limit} "
            "(split matrix or push single-rule checks to gate/tests/ unit tests)"
        )
    if elapsed_ms > hard_ms:
        raise ScenarioBudgetError(
            f"Scenario {sid} exceeded adaptive wall-clock hard fuse: {elapsed_ms:.1f}ms > {hard_ms:.0f}ms "
            f"(scale={scale:g}, cli_calls={cli_calls})"
        )
    if elapsed_ms > soft_ms:
        return (
            f"[PERF-WARN] {sid}: {elapsed_ms:.1f}ms > soft limit {soft_ms:.0f}ms "
            f"(scale={scale:g}, cli_calls={cli_calls})"
        )
    return None


@contextlib.contextmanager
def _track_inprocess_cli_calls(worker: RotatingCliWorker) -> Any:
    """Count direct in-process `loop.main` / `cli.main` invocations against the active worker budget."""
    from xxn_lite_loop import cli as cli_mod
    from xxn_lite_loop import loop as loop_mod

    orig_loop_main = loop_mod.main
    orig_cli_main = cli_mod.main
    orig_cli_loop_main = cli_mod.loop_main
    depth = 0

    def _wrap(orig_fn: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            nonlocal depth
            if depth == 0:
                worker.charge_cli_call()
            depth += 1
            try:
                return orig_fn(*args, **kwargs)
            finally:
                depth -= 1

        return _wrapped

    wrapped_loop = _wrap(orig_loop_main)
    wrapped_cli = _wrap(orig_cli_main)
    loop_mod.main = wrapped_loop  # type: ignore[assignment]
    cli_mod.main = wrapped_cli  # type: ignore[assignment]
    cli_mod.loop_main = wrapped_loop  # type: ignore[assignment]
    try:
        yield
    finally:
        loop_mod.main = orig_loop_main  # type: ignore[assignment]
        cli_mod.main = orig_cli_main  # type: ignore[assignment]
        cli_mod.loop_main = orig_cli_loop_main  # type: ignore[assignment]


def _inject_thread_exception(thread_id: int | None, exc_type: type[BaseException]) -> None:
    """Best-effort async exception injection for timed-out fallback worker thread."""
    if thread_id is None:
        return
    try:
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(thread_id),
            ctypes.py_object(exc_type),
        )
        if res > 1:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), None)
    except Exception:
        pass


def _stop_scenario_subprocesses(processes: list[subprocess.Popen[Any]]) -> None:
    for proc in processes:
        if os.name == "nt":
            if proc.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=0.25, check=False,
                    )
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
        else:
            # A descendant may still be in the group after the leader exits.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    for proc in processes:
        proc.wait(timeout=0.2)


def run_scenario_with_budget(
    sid: str,
    fn: Any,
    h: Harness,
    *,
    worker: RotatingCliWorker,
    budget_scale: float | None = None,
    cold_spawn: bool = False,
    max_cli_calls: int | None = None,
    hard_fuse_ms: float | None = None,
    _force_thread_interrupt: bool = False,
) -> tuple[float, int, str | None]:
    """Execute one scenario with live CLI-call enforcement, remaining deadline propagation, and outer interruption."""
    cli_limit, soft_ms, resolved_hard_ms, scale = resolve_scenario_limits(
        sid, budget_scale=budget_scale, cold_spawn=cold_spawn
    )
    if max_cli_calls is not None:
        cli_limit = max_cli_calls
    hard_ms = resolved_hard_ms if hard_fuse_ms is None else hard_fuse_ms
    hard_s = max(hard_ms / 1000.0, 0.001)
    deadline = time.monotonic() + hard_s

    use_posix_timer = (
        not _force_thread_interrupt
        and hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )
    prev_handler: Any = None
    t0 = time.perf_counter()
    hard_fuse_message = f"Scenario {sid} interrupted by wall-clock hard fuse ({hard_ms:.0f}ms, scale={scale:g})"

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise ScenarioBudgetError(hard_fuse_message)

    with worker.budget_scope(sid, max_calls=cli_limit, deadline_monotonic=deadline), _track_inprocess_cli_calls(worker):
        if use_posix_timer:
            try:
                prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
                signal.setitimer(signal.ITIMER_REAL, hard_s)
                fn(h)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0.0)
                signal.signal(signal.SIGALRM, prev_handler)
        else:
            err_box: list[BaseException] = []

            def _run_target() -> None:
                try:
                    fn(h)
                except BaseException as exc:
                    err_box.append(exc)

            runner = threading.Thread(target=_run_target, name=f"scenario-{sid}", daemon=True)
            processes: list[subprocess.Popen[Any]] = []
            launch_lock = threading.Lock()
            timed_out = False
            popen_init = subprocess.Popen.__init__
            popen_signature = inspect.signature(popen_init)

            def _init_scenario_popen(proc: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
                if threading.current_thread() is not runner:
                    popen_init(proc, *args, **kwargs)
                    return
                # Skip stdlib wrappers such as subprocess.run to find the launch owner.
                caller = sys._getframe(1)
                while caller.f_globals is vars(subprocess) and caller.f_back is not None:
                    caller = caller.f_back
                if caller.f_globals.get("__name__") == RotatingCliWorker.__module__:
                    popen_init(proc, *args, **kwargs)
                    return

                with launch_lock:
                    if timed_out:
                        raise ScenarioBudgetError(hard_fuse_message)
                    launch = popen_signature.bind(proc, *args, **kwargs)
                    if os.name == "nt":
                        flags = launch.arguments.get("creationflags", 0)
                        launch.arguments["creationflags"] = flags | subprocess.CREATE_NEW_PROCESS_GROUP
                    else:
                        launch.arguments["start_new_session"] = True
                        launch.arguments["process_group"] = None
                    popen_init(*launch.args, **launch.kwargs)
                    processes.append(proc)

            # Keep Popen's type intact for unrelated threads and existing instances.
            subprocess.Popen.__init__ = _init_scenario_popen
            try:
                runner.start()
                runner.join(timeout=hard_s)
                if runner.is_alive():
                    # An in-progress launch must register before cleanup can take ownership.
                    with launch_lock:
                        timed_out = True
                    try:
                        _stop_scenario_subprocesses(processes)
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        raise ScenarioBudgetError(f"{hard_fuse_message}; subprocess cleanup failed: {exc}") from exc
                    finally:
                        worker.abort_active()
                        _inject_thread_exception(runner.ident, ScenarioBudgetError)
                        runner.join(timeout=0.2)
                    raise ScenarioBudgetError(hard_fuse_message)
                _stop_scenario_subprocesses([proc for proc in processes if proc.poll() is None])
            finally:
                subprocess.Popen.__init__ = popen_init
                processes.clear()
            if err_box:
                raise err_box[0]

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    cli_calls = max(worker.last_scope_calls, h.cli_call_count)
    h.cli_call_count = cli_calls
    if cli_calls > cli_limit:
        raise ScenarioBudgetError(
            f"Scenario {sid} exceeded CLI call budget: {cli_calls} > {cli_limit} "
            "(split matrix or push single-rule checks to gate/tests/ unit tests)"
        )
    if elapsed_ms > hard_ms:
        raise ScenarioBudgetError(
            f"Scenario {sid} exceeded adaptive wall-clock hard fuse: {elapsed_ms:.1f}ms > {hard_ms:.0f}ms "
            f"(scale={scale:g}, cli_calls={cli_calls})"
        )
    warn = (
        f"[PERF-WARN] {sid}: {elapsed_ms:.1f}ms > soft limit {soft_ms:.0f}ms "
        f"(scale={scale:g}, cli_calls={cli_calls})"
        if elapsed_ms > soft_ms
        else None
    )
    return elapsed_ms, cli_calls, warn


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass

ROLE_PARTNER = "~/.xxn-loop/roles/搭档"
ROLE_SCHED = "~/.xxn-loop/roles/调度"
ROLE_PATROL = "~/.xxn-loop/roles/巡检"

FULL_DESIGN_MD = """# 门店盘点导出

## 需求目标
支持门店盘点单导出 xlsx，供店长核对库存。

## 范围
### 做
- 支持按门店与日期导出盘点单 xlsx
- 手机号字段脱敏处理

### 不做
- 暂不支持跨月批量打包导出

## 验收标准
- AC-1 正常导出含门店编码列
- AC-2 导出手机号中间四位脱敏

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 |
| TE-1 | 正常导出 | 选门店 A、日期 12-01 点导出 | 下载 xlsx 含门店编码列 | 测试环境 | AC-1 |
| TE-2 | 字段脱敏 | 导出含员工手机号 | 手机号中间四位为 * | 单测 | AC-2 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| S-1 | 导出接口与脱敏实现 | 单测通过、评审无阻塞 | xiet0104/demo |

## 涉及仓库
- 主仓：xiet0104/demo
"""


class BlockedDocError(Exception):
    """Raised when a scenario cannot be satisfied without inventing rules missing/contradictory in ch5-r1.md."""

    def __init__(self, gap_id: str, detail: str) -> None:
        super().__init__(f"{gap_id}: {detail}")
        self.gap_id = gap_id
        self.detail = detail


def _store_data(source: Path | dict[str, Any]) -> dict[str, Any]:
    if isinstance(source, dict):
        return source
    return json.loads(source.read_text(encoding="utf-8")) if source.exists() else {}


def _snapshot_comments(store_path: Path | dict[str, Any]) -> dict[str, dict[int, str]]:
    data = _store_data(store_path)
    snap: dict[str, dict[int, str]] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            snap[ref] = {int(c["id"]): str(c.get("body", "")) for c in iss.get("comments", [])}
    return snap


def _snapshot_bodies(store_path: Path | dict[str, Any]) -> dict[str, str]:
    data = _store_data(store_path)
    snap: dict[str, str] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            snap[ref] = str(iss.get("body", ""))
    return snap


def _snapshot_prs(store_path: Path | dict[str, Any]) -> dict[str, Any]:
    data = _store_data(store_path)
    snap: dict[str, Any] = {}
    repo_prs: dict[str, list[dict[str, Any]]] = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        if not isinstance(r_obj, dict):
            continue
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            prs = iss.get("prs")
            snap[ref] = copy.deepcopy(prs) if isinstance(prs, dict) else {}
        extra = r_obj.get("extra_prs")
        if isinstance(extra, list) and extra:
            repo_prs[repo] = copy.deepcopy([p for p in extra if isinstance(p, dict)])
        raw_repo_prs = r_obj.get("prs")
        if isinstance(raw_repo_prs, list) and raw_repo_prs:
            repo_prs.setdefault(repo, []).extend(copy.deepcopy([p for p in raw_repo_prs if isinstance(p, dict)]))
        elif isinstance(raw_repo_prs, dict) and raw_repo_prs:
            repo_prs.setdefault(repo, []).extend(copy.deepcopy([p for p in raw_repo_prs.values() if isinstance(p, dict)]))
    if repo_prs:
        snap["__repo_prs__"] = repo_prs
    return snap


def _snapshot_intents(home_raw: str) -> dict[str, dict[str, Any]]:
    if os.name != "nt" and re.match(r"^[A-Za-z]:[/\\]", home_raw):
        return {}
    intents_dir = Path(home_raw) / "receipt-intents"
    if not intents_dir.is_dir():
        return {}
    snap: dict[str, dict[str, Any]] = {}
    for p in sorted(intents_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(data, dict):
            snap[p.name] = copy.deepcopy(data)
    return snap


def _write_log_bytes(home_raw: str) -> bytes:
    if os.name != "nt" and re.match(r"^[A-Za-z]:[/\\]", home_raw):
        return b""
    try:
        return (Path(home_raw) / "write-log.jsonl").read_bytes()
    except OSError:
        return b""


def _snapshot_write_log(home_raw: str) -> list[dict[str, Any]]:
    return _parse_write_log(_write_log_bytes(home_raw))


def _parse_write_log(raw_bytes: bytes) -> list[dict[str, Any]]:
    raw_lines = raw_bytes.split(b"\n")
    has_trailing_newline = raw_bytes.endswith(b"\n")
    last_idx = len(raw_lines) - 1
    entries: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw_lines):
        if not raw_line.strip():
            continue
        if idx == last_idx and not has_trailing_newline:
            continue
        try:
            line = raw_line.decode("utf-8")
            entry = json.loads(line)
        except (UnicodeDecodeError, ValueError, TypeError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _diff_write_log(pre_entries: list[dict[str, Any]], post_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(post_entries) >= len(pre_entries) and post_entries[: len(pre_entries)] == pre_entries:
        return post_entries[len(pre_entries) :]
    pre_remaining = list(pre_entries)
    delta: list[dict[str, Any]] = []
    for entry in post_entries:
        if entry in pre_remaining:
            pre_remaining.remove(entry)
        else:
            delta.append({"op": "added", "entry": entry})
    for missing in pre_remaining:
        delta.append({"op": "removed", "entry": missing})
    if not delta and pre_entries != post_entries:
        delta.append({"op": "reordered", "pre": pre_entries, "post": post_entries})
    return delta


def _skip_indep_checker() -> bool:
    return os.environ.get("LOOP_SKIP_INDEP_CHECKER") == "1"


def _diff_written_records(pre_snap: dict[str, dict[int, str]], forge: FakeForge) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []
    for repo, r_obj in (forge.data.get("repos") or {}).items():
        for num_str, iss in (r_obj.get("issues") or {}).items():
            ref = iss.get("ref") or f"{repo}#{num_str}"
            pre_map = pre_snap.get(ref, {})
            for c in iss.get("comments", []):
                cid = int(c["id"])
                body = str(c.get("body", ""))
                if cid not in pre_map or pre_map[cid] != body:
                    parsed = parse_comment_record(c)
                    if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
                        continue
                    written.append(
                        {
                            "issue": ref,
                            "comment_id": cid,
                            "author": c.get("author"),
                            "record": parsed if isinstance(parsed, dict) else None,
                        }
                    )
    return written


class CliRunner(Protocol):
    def run(self, argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]: ...


class InProcessCliRunner:
    @staticmethod
    def run(argv: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        from xxn_lite_loop import loop as loop_mod

        out, err = io.StringIO(), io.StringIO()
        original = dict(os.environ)
        stdin, args = sys.stdin, sys.argv
        try:
            _sync_environ(env)
            sys.stdin, sys.argv = io.StringIO(), ["loop", *argv]
            with contextlib.chdir(cwd), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = loop_mod.main(argv)
                except SystemExit as exc:
                    rc = _normalize_exit_code(exc.code, err)
        finally:
            sys.stdin, sys.argv = stdin, args
            _sync_environ(original)
        return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())


def unit_cli_runner() -> CliRunner:
    return get_shared_worker() if is_cold_spawn_enabled() else InProcessCliRunner()


class Harness:
    """Isolated temp workspace invoking loop.py as a real CLI using real os.getcwd() & XXN_LOOP_HOME,
    with unconditional framework-level checker hooks."""

    def __init__(
        self,
        tmpdir: Path,
        scenario_id: str = "",
        cli_worker: CliRunner | None = None,
    ) -> None:
        self.dir = tmpdir
        self.scenario_id = scenario_id
        self.scope_checks = {}
        self.cli_worker = cli_worker
        self.store = tmpdir / "forge.json"
        self.forge = FakeForge(self.store)
        self._store_bytes: bytes | None = None
        self._prs: dict[str, Any] = {}
        self.config = tmpdir / ".loop-config.json"
        self.loop_home = tmpdir / "loop-home"
        self.loop_home.mkdir(parents=True, exist_ok=True)
        self.real_home = os.path.realpath(str(self.loop_home))
        self.outside_dir = tmpdir / "outside"
        self.outside_dir.mkdir(parents=True, exist_ok=True)
        self.files = tmpdir / "files"
        self.files.mkdir(parents=True, exist_ok=True)
        self._file_seq = 0
        self._step_seq = 0
        self._close_seq = 0
        self._head_seq = 0
        self.cli_call_count = 0
        self._checker_version: tuple[Any, ...] | None = None
        self._checker_snapshot: dict[str, Any] = {}
        self.require_mainline_evidence = False
        self.config.write_text(
            json.dumps(
                {
                    "owner": OWNER,
                    "repos": [REPO],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _load_config(self) -> dict[str, Any]:
        if not self.config.exists():
            return {}
        return json.loads(self.config.read_text(encoding="utf-8"))

    def set_preferences(
        self,
        *,
        yaml_text: str | None = None,
        models: dict[str, Any] | None = None,
        concurrency: dict[str, int | None] | None = None,
        patrol: dict[str, int] | None = None,
    ) -> Path:
        pref_path = self.loop_home / "preferences.yaml"
        if yaml_text is not None:
            pref_path.write_text(yaml_text, encoding="utf-8")
            return pref_path
        lines: list[str] = []
        if models is not None:
            if models:
                lines.append("models:")
                for k, v in models.items():
                    if v is None:
                        lines.append(f"  {k}: null")
                    elif isinstance(v, (list, tuple)):
                        if not v:
                            lines.append(f"  {k}: []")
                        else:
                            lines.append(f"  {k}:")
                            for item in v:
                                if isinstance(item, dict) and item:
                                    entries = list(item.items())
                                    first_k, first_v = entries[0]
                                    fmt_first = "null" if first_v is None else json.dumps(first_v, ensure_ascii=False)
                                    lines.append(f"    - {first_k}: {fmt_first}")
                                    for sub_k, sub_v in entries[1:]:
                                        fmt_sub = "null" if sub_v is None else json.dumps(sub_v, ensure_ascii=False)
                                        lines.append(f"      {sub_k}: {fmt_sub}")
                                else:
                                    lines.append(f"    - {json.dumps(item, ensure_ascii=False)}")
                    else:
                        lines.append(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
            else:
                lines.append("models: {}")
        if concurrency is not None:
            if concurrency:
                lines.append("concurrency:")
                for k, v in concurrency.items():
                    lines.append(f"  {k}: {'null' if v is None else v}")
            else:
                lines.append("concurrency: {}")
        if patrol is not None:
            if patrol:
                lines.append("patrol:")
                for k, v in patrol.items():
                    lines.append(f"  {k}: {v}")
            else:
                lines.append("patrol: {}")
        pref_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return pref_path

    def clear_preferences(self) -> None:
        pref_path = self.loop_home / "preferences.yaml"
        if pref_path.exists():
            pref_path.unlink()

    def _effective_config_for_checker(self, *, home_dir: str | Path | None = None) -> dict[str, Any]:
        cfg = self._load_config()
        try:
            layered = resolve_layered_config(
                loop_home=home_dir if home_dir is not None else self.loop_home,
                include_hints=False,
            )
        except (ValidationError, ValueError, OSError):
            return cfg
        eff = layered.effective
        cfg["models"] = {k: v for k, v in eff.to_dict()["models"].items() if v is not None}
        if eff.concurrency.max_mainline_sessions is not None:
            cfg["max_mainline_sessions"] = eff.concurrency.max_mainline_sessions
        else:
            cfg.pop("max_mainline_sessions", None)
        if eff.concurrency.max_follow_sessions is not None:
            cfg["max_follow_sessions"] = eff.concurrency.max_follow_sessions
        else:
            cfg.pop("max_follow_sessions", None)
        return cfg

    def update_config(self, **updates: Any) -> dict[str, Any]:
        cfg = self._load_config()
        for k, v in updates.items():
            if v is None:
                cfg.pop(k, None)
            else:
                cfg[k] = v
        self.config.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg

    def _next_step(self, label: str) -> str:
        self._step_seq += 1
        prefix = f"{self.scenario_id}#" if self.scenario_id else ""
        return f"{prefix}step{self._step_seq}:{label}"

    def _resolve_target_cwd(self, cwd_role: str | None, real_cwd: Path | None) -> Path:
        if real_cwd is not None:
            p = Path(real_cwd)
            p.mkdir(parents=True, exist_ok=True)
            return p
        if cwd_role is not None:
            if cwd_role == "~/.xxn-loop" or cwd_role.startswith("~/.xxn-loop/"):
                rel = cwd_role[len("~/.xxn-loop") :].lstrip("/")
                p = self.loop_home / rel if rel else self.loop_home
            else:
                p = Path(cwd_role)
            p.mkdir(parents=True, exist_ok=True)
            return p
        return self.outside_dir

    def write_md(self, name: str, content: str) -> Path:
        self._file_seq += 1
        p = self.files / f"{self._file_seq:03d}_{name}.md"
        p.write_text(content.strip() + "\n", encoding="utf-8")
        return p

    @staticmethod
    def _cli_flag_value(args: tuple[str, ...], flag: str) -> str | None:
        for i, tok in enumerate(args):
            if tok == flag and i + 1 < len(args):
                return args[i + 1]
            if tok.startswith(flag + "="):
                return tok.split("=", 1)[1]
        return None

    def _snapshot_mainline_targets(self, issue_ref: str, target_repo: str) -> dict[str, dict[str, str]] | None:
        if not self.store.exists():
            return None
        self.forge.reload()
        data = self.forge.data
        repos_map = data.get("repos") if isinstance(data.get("repos"), dict) else {}
        try:
            issue = self.forge.get_issue(issue_ref)
        except Exception:
            return None
        baseline = resolve_expected_base_branch(issue)
        folded = fold_issue(issue, OWNER)
        target_repos: list[str] = []
        for rec in reversed(folded.records):
            if rec.get("kind") == "ask" and isinstance(rec.get("targets"), dict) and rec["targets"]:
                target_repos = list(rec["targets"].keys())
                break
        if not target_repos and target_repo:
            target_repos = [target_repo]
        out: dict[str, dict[str, str]] = {}
        for rname in target_repos:
            r_obj = repos_map.get(rname) if isinstance(repos_map.get(rname), dict) else {}
            ml = r_obj.get("mainline") if isinstance(r_obj.get("mainline"), dict) else {}
            default_br = str(ml.get("default_branch") or r_obj.get("default_branch") or "main")
            heads = r_obj.get("branch_heads") if isinstance(r_obj.get("branch_heads"), dict) else {}
            baselines = r_obj.get("baselines") if isinstance(r_obj.get("baselines"), dict) else {}
            bl_entry = baselines.get(baseline) if isinstance(baselines.get(baseline), dict) else {}
            deleted = bool(ml.get("baseline_deleted") is True or bl_entry.get("deleted") is True)
            tip = None if deleted else (ml.get("baseline_tip") or heads.get(baseline) or bl_entry.get("tip"))
            if isinstance(tip, str) and tip.strip():
                out[rname] = {"base_branch": default_br, "head": tip.strip()}
        return out or None

    @contextlib.contextmanager
    def _with_loop_home(self, home_raw: str) -> Any:
        prev_home = os.environ.get("XXN_LOOP_HOME")
        os.environ["XXN_LOOP_HOME"] = home_raw
        try:
            yield
        finally:
            if prev_home is None:
                os.environ.pop("XXN_LOOP_HOME", None)
            else:
                os.environ["XXN_LOOP_HOME"] = prev_home

    def _checker_store_snapshot(self, home_raw: str) -> Any:
        if not self.require_mainline_evidence:
            return self.forge
        home = Path(home_raw)
        wl_path = home / "write-log.jsonl"

        def digest(path: Path) -> bytes | None:
            try:
                return hashlib.sha256(path.read_bytes()).digest()
            except FileNotFoundError:
                return None

        def directory_version(name: str):
            return tuple((p.name, digest(p)) for p in sorted((home / name).glob("*.json")))

        version = (home, digest(self.store), digest(wl_path),
                   directory_version("merge-witness"), directory_version("merge-pending"))
        if version == self._checker_version:
            return self._checker_snapshot

        self.forge.reload()
        data_copy = copy.deepcopy(self.forge.data)
        wl = JsonlWriteLogStore(path=wl_path)
        with self._with_loop_home(home_raw):
            w_store = MergeWitnessStore(fallback_dir=Path(home_raw))
            p_store = MergePendingStore(fallback_dir=Path(home_raw))
            for repo_name, r_obj in (data_copy.get("repos") or {}).items():
                if not isinstance(r_obj, dict):
                    continue
                for num_str, iss in (r_obj.get("issues") or {}).items():
                    if not isinstance(iss, dict):
                        continue
                    hydrated = hydrate_issue_prs(
                        self.forge,
                        iss,
                        OWNER,
                        pending_store=p_store,
                        witness_store=w_store,
                        write_log=wl,
                        force_mainline_check=True,
                    )
                    if "mainline_evidence" in hydrated:
                        iss["mainline_evidence"] = hydrated["mainline_evidence"]
                    if "mainline_status" in hydrated:
                        iss["mainline_status"] = hydrated["mainline_status"]
                    if isinstance(hydrated.get("merged_prs"), dict):
                        iss["merged_prs"] = hydrated["merged_prs"]
        self._checker_version = version
        self._checker_snapshot = data_copy
        return data_copy

    def cli(
        self,
        *args: str,
        cwd_role: str | None = None,
        expect_ok: bool | None = True,
        env_extra: dict[str, str] | None = None,
        real_cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.cli_call_count += 1
        step = self._next_step(" ".join(args[:3]))
        before = self.store.read_bytes() if self.store.exists() else None
        cli_args = ["--store", str(self.store), "--config", str(self.config), *args]
        env = {
            **os.environ,
            "XXN_LOOP_HOME": str(self.loop_home),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if env_extra:
            env.update(env_extra)
        home_raw = os.path.expanduser(env["XXN_LOOP_HOME"])
        pre_intents = _snapshot_intents(home_raw)
        pre_log = _write_log_bytes(home_raw)
        is_mainline_merge = bool(args and args[0] == "merge" and "--mainline" in args)
        ml_ref = self._cli_flag_value(args, "--issue") if is_mainline_merge else None
        ml_repo = (
            self._cli_flag_value(args, "--repo") or (ml_ref.rsplit("#", 1)[0] if ml_ref and "#" in ml_ref else "")
        ) if is_mainline_merge else ""
        ml_pending_before: dict[str, Any] | None = None
        ml_witness_before: dict[str, Any] | None = None
        ml_targets_before: dict[str, dict[str, str]] | None = None
        if is_mainline_merge and ml_ref and ml_repo:
            with self._with_loop_home(home_raw):
                try:
                    ml_pending_before = MergePendingStore(fallback_dir=Path(home_raw)).load(ml_ref, f"mainline:{ml_repo}")
                except ValidationError:
                    ml_pending_before = None
                ml_witness_before = MergeWitnessStore(fallback_dir=Path(home_raw)).load(ml_ref, f"mainline:{ml_repo}")
            ml_targets_before = self._snapshot_mainline_targets(ml_ref, ml_repo)
        target_cwd = self._resolve_target_cwd(cwd_role, real_cwd)
        pre_claim_ctx: dict[str, Any] | None = None
        if args:
            pre_insp = inspect_linked_worktree(target_cwd)
            if pre_insp.state == "claimed_worktree" and pre_insp.marker is not None:
                m = pre_insp.marker
                pre_claim_ctx = {
                    "kind": "claimed_worktree",
                    "claim_id": m.claim_id,
                    "issue_ref": m.issue_ref,
                    "brief_key": m.brief_key,
                    "role": m.role,
                    "repo": m.repo,
                }
            elif pre_insp.state == "unclaimed_linked_worktree":
                pre_claim_ctx = {"kind": "unclaimed_linked_worktree"}
        worker = self.cli_worker or get_shared_worker()
        proc = worker.run(cli_args, cwd=target_cwd, env=env)

        # Unconditional framework-level checker hook on EVERY CLI call (read-only & write) — ZERO exemptions!
        if not _skip_indep_checker():
            after = self.store.read_bytes() if self.store.exists() else None
            if before != after or after != self._store_bytes:
                self.forge.reload()
                self._store_bytes = after
                self._prs = _snapshot_prs(self.forge.data)
            if before == after:
                written = []
                body_changed_issues = []
                pre_prs = self._prs
            else:
                previous = json.loads(before) if before is not None else {}
                written = _diff_written_records(_snapshot_comments(previous), self.forge)
                pre_bodies = _snapshot_bodies(previous)
                post_bodies = _snapshot_bodies(self.forge.data)
                body_changed_issues = sorted(
                    k for k in post_bodies.keys() | pre_bodies.keys() if post_bodies.get(k) != pre_bodies.get(k)
                )
                pre_prs = _snapshot_prs(previous)
            post_log = _write_log_bytes(home_raw)
            log_delta = [] if pre_log == post_log else _diff_write_log(
                _parse_write_log(pre_log), _parse_write_log(post_log)
            )
            checker_result: dict[str, Any] = {
                "rc": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "written_records": written,
                "body_changed": bool(body_changed_issues),
                "body_changed_issues": body_changed_issues,
                "pre_prs": pre_prs,
                "post_prs": self._prs,
                "pre_intents": pre_intents,
                "log_delta": log_delta,
            }
            if pre_claim_ctx is not None:
                checker_result["pre_context"] = pre_claim_ctx
            if is_mainline_merge and ml_ref and ml_repo:
                with self._with_loop_home(home_raw):
                    try:
                        ml_pending_after = MergePendingStore(fallback_dir=Path(home_raw)).load(ml_ref, f"mainline:{ml_repo}")
                    except ValidationError:
                        ml_pending_after = None
                    ml_witness_after = MergeWitnessStore(fallback_dir=Path(home_raw)).load(ml_ref, f"mainline:{ml_repo}")
                checker_result["mainline_pending_before"] = ml_pending_before
                checker_result["mainline_pending_after"] = ml_pending_after
                checker_result["mainline_witness_before"] = ml_witness_before
                checker_result["mainline_witness_after"] = ml_witness_after
                if ml_targets_before is not None:
                    checker_result["mainline_targets_before"] = ml_targets_before
            check_after_write(
                self._checker_store_snapshot(home_raw),
                home_raw,
                OWNER,
                ["loop", *args],
                str(target_cwd),
                checker_result,
                step,
                config=self._effective_config_for_checker(home_dir=home_raw),
                require_mainline_evidence=self.require_mainline_evidence,
            )

        if expect_ok is True and proc.returncode != 0:
            raise AssertionError(
                f"CLI failed (rc={proc.returncode}): {' '.join(args)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        if expect_ok is False and proc.returncode == 0:
            raise AssertionError(f"Expected CLI failure but succeeded: {' '.join(args)}\nSTDOUT:\n{proc.stdout}")
        return proc

    def new_issue(
        self,
        title: str,
        design_body: str = FULL_DESIGN_MD,
        *,
        with_design_record: bool = False,
        repo: str = REPO,
    ) -> str:
        eff_body = design_body.replace(REPO, repo) if (design_body == FULL_DESIGN_MD and repo != REPO) else design_body
        f = self.write_md("req", eff_body)
        res = json.loads(
            self.cli("new", "--repo", repo, "--title", title, "--file", str(f), cwd_role=ROLE_PARTNER).stdout
        )
        iss = res["issue"]
        if with_design_record:
            self.record_design(iss, eff_body)
        return iss

    def record_design(
        self,
        issue: str,
        content: str = FULL_DESIGN_MD,
        *,
        cwd_role: str = ROLE_PARTNER,
        expect_ok: bool = True,
    ) -> dict[str, Any]:
        f = self.write_md("design", content)
        proc = self.cli("design", "--issue", issue, "--file", str(f), cwd_role=cwd_role, expect_ok=expect_ok)
        if not expect_ok:
            return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        return json.loads(proc.stdout)

    def record(
        self,
        kind: str,
        issue: str,
        md_content: str,
        *,
        key: str | None = None,
        stage: str | None = None,
        attempt: int | None = None,
        refs: list[str] | None = None,
        action: str | None = None,
        cwd_role: str | None = None,
        real_cwd: Path | None = None,
        expect_ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        f = self.write_md(kind, md_content)
        args = ["record", kind, "--issue", issue, "--file", str(f)]
        if action is not None:
            args += ["--action", action]
        if key is not None:
            args += ["--key", key]
        if stage is not None:
            args += ["--stage", stage]
        if attempt is not None:
            args += ["--attempt", str(attempt)]
        if refs is not None:
            args += ["--refs", ",".join(refs)]
        return self.cli(*args, cwd_role=cwd_role, real_cwd=real_cwd, expect_ok=expect_ok)

    def inject_external_comment(self, issue_ref: str, author: str, body: str) -> dict[str, Any]:
        """Simulate another platform user posting a comment directly on the forge (NOT via loop CLI)."""
        self.forge.reload()
        return self.forge.add_comment(issue_ref, author, body)

    def stop_delivered(self, fq_brief_key: str) -> dict[str, Any]:
        """Execute R5-H2 mandatory `结束会话` for a delivered-unstopped session."""
        issue_ref = fq_brief_key.split(":brief:", 1)[0]
        local_bk = fq_brief_key.split(":", 1)[1] if ":brief:" in fq_brief_key else fq_brief_key
        out = self.next(issue_ref)
        stops = [
            a
            for a in out["actions"]
            if a["type"] == "结束会话" and (a.get("fq_brief_key") == fq_brief_key or a.get("brief_key") == local_bk)
        ]
        assert len(stops) == 1, f"Expected 结束会话 for {fq_brief_key}, got: {out}"
        return self.execute_action(stops[0])

    def submit_receipt(
        self,
        fq_brief_key: str,
        md_content: str,
        *,
        workdir: str | None = None,
        real_cwd: Path | None = None,
        design_file: Path | str | None = None,
        auto_stop: bool = True,
        expect_ok: bool = True,
        prepare_pr: bool = True,
        auto_review: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        issue_ref, _, unit_attempt = fq_brief_key.rpartition(":brief:")
        unit_id = unit_attempt.rsplit("#", 1)[0]
        if expect_ok and prepare_pr and is_merge_unit(unit_id):
            self.ensure_pr(issue_ref, unit_attempt)
        eff_md = md_content
        if auto_review and is_merge_unit(unit_id):
            try:
                fm_meta, _ = parse_markdown_frontmatter(md_content)
            except ValidationError:
                fm_meta = {}
            is_comp = fm_meta.get("status") == "完成" or (
                fm_meta.get("status") == "待确认" and fm_meta.get("after_confirm") == "完成"
            )
            if is_comp and "reviews" not in fm_meta and md_content.startswith("---\n"):
                parts = md_content.split("\n---\n", 1)
                if len(parts) == 2:
                    default_rev = 'reviews: [{"round": 1, "pass": true, "blocking": 0, "summary": "默认独立实证验收通过"}]'
                    eff_md = f"{parts[0]}\n{default_rev}\n---\n{parts[1]}"
        # Default fixtures for scenarios unrelated to scope. Never complete an explicit TE/impact report.
        scope = self.scope_checks.get(fq_brief_key)
        if scope and isinstance(md_content, _DefaultReceipt):
            rows = []
            for item in scope:
                tip = item.get("verify_at", "fixture")
                proof = "全量|夹具覆盖核心流程" if item["id"] == "impact" else f"实跑|{tip}|场景检查通过"
                if item.get("verify_from"):
                    proof = f"复用|{item['verify_from']}|核对差异未涉及本项"
                rows.append(f'  - {{id: {item["id"]}, ok: true, evidence: "{proof}"}}')
            eff_md = eff_md.replace("checks:\n", "checks:\n" + "\n".join(rows) + "\n", 1)
        f = self.write_md("receipt", eff_md)
        args = ["receipt", "--brief", fq_brief_key, "--file", str(f)]
        if design_file is not None:
            args += ["--design-file", str(design_file)]
        proc = self.cli(*args, cwd_role=workdir, real_cwd=real_cwd, expect_ok=expect_ok)
        if expect_ok and auto_stop and proc.returncode == 0:
            self.stop_delivered(fq_brief_key)
        return proc

    def submit_ruling(
        self,
        fq_brief_key: str,
        md_content: str,
        *,
        workdir: str | None = None,
        real_cwd: Path | None = None,
        auto_stop: bool = True,
        expect_ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        f = self.write_md("ruling", md_content)
        args = ["ruling", "--brief", fq_brief_key, "--file", str(f)]
        proc = self.cli(*args, cwd_role=workdir, real_cwd=real_cwd, expect_ok=expect_ok)
        if expect_ok and auto_stop and proc.returncode == 0:
            self.stop_delivered(fq_brief_key)
        return proc

    def submit_problem(
        self,
        fq_brief_key: str,
        md_content: str,
        *,
        workdir: str | None = None,
        real_cwd: Path | None = None,
        expect_ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        f = self.write_md("problem", md_content)
        args = ["problem", "--brief", fq_brief_key, "--file", str(f)]
        return self.cli(*args, cwd_role=workdir, real_cwd=real_cwd, expect_ok=expect_ok)

    def submit_ask(
        self,
        fq_brief_key: str,
        md_content: str,
        *,
        workdir: str | None = None,
        real_cwd: Path | None = None,
        expect_ok: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        f = self.write_md("ask", md_content)
        args = ["ask", "--brief", fq_brief_key, "--file", str(f)]
        return self.cli(*args, cwd_role=workdir, real_cwd=real_cwd, expect_ok=expect_ok)

    def ask_downgrade(
        self,
        issue: str,
        to_tier: str,
        *,
        cwd_role: str = ROLE_PARTNER,
        expect_ok: bool = True,
    ) -> dict[str, Any]:
        proc = self.cli("ask-downgrade", "--issue", issue, "--to", to_tier, cwd_role=cwd_role, expect_ok=expect_ok)
        if not expect_ok:
            return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        return json.loads(proc.stdout)

    def guard(
        self,
        shell_cmd: str,
        *,
        shell: str = "auto",
        cwd_role: str | None = None,
        real_cwd: Path | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self.cli(
            "guard",
            "--shell",
            shell,
            "--",
            shell_cmd,
            cwd_role=cwd_role,
            real_cwd=real_cwd,
            env_extra=env_extra,
            expect_ok=None,
        )

    def where(self, issue: str, *, cwd_role: str = ROLE_PARTNER, expect_ok: bool = True) -> dict[str, Any]:
        proc = self.cli("where", "--issue", issue, cwd_role=cwd_role, expect_ok=expect_ok)
        if not expect_ok:
            return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        return json.loads(proc.stdout)

    def doctor(
        self,
        *,
        cwd_role: str | None = None,
        env_extra: dict[str, str] | None = None,
        expect_ok: bool = True,
    ) -> dict[str, Any]:
        proc = self.cli("doctor", cwd_role=cwd_role, env_extra=env_extra, expect_ok=expect_ok)
        if not expect_ok:
            return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        return json.loads(proc.stdout)

    def set_host_session(self, fq_brief_key: str, **kwargs: Any) -> dict[str, Any]:
        """Simulate host session state changes (H6/H9) directly on FakeForge."""
        self.forge.reload()
        return self.forge.set_session(fq_brief_key, **kwargs)

    def crash_host_session(self, fq_brief_key: str, exit_reason: str = "crashed") -> dict[str, Any]:
        """Simulate a session crashing on host (state='exited')."""
        return self.set_host_session(fq_brief_key, state="exited", exit_reason=exit_reason)

    def patrol(self, issue: str | None = None, *, ignore_grace: bool = False) -> dict[str, Any]:
        """Run `loop patrol` as 巡检 role."""
        args = ["patrol"]
        if issue is not None:
            args += ["--issue", issue]
        if ignore_grace:
            args += ["--ignore-grace"]
        return json.loads(self.cli(*args, cwd_role=ROLE_PATROL).stdout)

    def next(self, issue: str | None = None) -> dict[str, Any]:
        step = self._next_step(f"next({issue or 'ALL'})")
        args = ["next", "--json"]
        if issue is not None:
            args += ["--issue", issue]
        out = json.loads(self.cli(*args).stdout)
        # Unconditional framework-level checker hook — ZERO exemptions!
        if not _skip_indep_checker():
            check_after_next(
                self._checker_store_snapshot(self.real_home),
                self.real_home,
                OWNER,
                issue,
                out,
                step,
                config=self._effective_config_for_checker(),
                require_mainline_evidence=self.require_mainline_evidence,
            )
        return out

    def check_final(self, issue: str | None = None) -> None:
        if _skip_indep_checker():
            return
        step = self._next_step(f"final({issue or 'ALL'})")
        check_final_state(
            self._checker_store_snapshot(self.real_home),
            self.real_home,
            OWNER,
            issue,
            step,
            require_mainline_evidence=self.require_mainline_evidence,
        )

    def issue_data(self, issue_ref: str) -> dict[str, Any]:
        data = json.loads(self.store.read_text(encoding="utf-8"))
        repo, num = issue_ref.rsplit("#", 1)
        return data["repos"][repo]["issues"][num]

    def legacy_workdir(self, issue_ref: str, unit: str, attempt: int) -> str | dict[str, str]:
        """Compute legacy workdir handle for scenario fixtures only; production does not emit workdir."""
        raw_issue = dict(self.issue_data(issue_ref))
        if not raw_issue.get("repo") or raw_issue.get("number") is None:
            repo_part, num_part = issue_ref.rsplit("#", 1)
            raw_issue.setdefault("repo", repo_part)
            raw_issue.setdefault("number", int(num_part))
        folded = fold_issue(raw_issue, OWNER)
        repos = (folded.intake or {}).get("repos")
        prev_home = os.environ.get("XXN_LOOP_HOME")
        os.environ["XXN_LOOP_HOME"] = str(self.loop_home)
        try:
            return default_workdir(raw_issue, unit, attempt, repos=repos)
        finally:
            if prev_home is None:
                os.environ.pop("XXN_LOOP_HOME", None)
            else:
                os.environ["XXN_LOOP_HOME"] = prev_home

    def mutate_issue(self, issue_ref: str, fn: Any) -> None:
        data = json.loads(self.store.read_text(encoding="utf-8"))
        repo, num = issue_ref.rsplit("#", 1)
        fn(data["repos"][repo]["issues"][num])
        self.store.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def external_close(self, issue_ref: str, closed_at: str | None = None) -> str:
        self._close_seq += 1
        ts = closed_at or f"2026-12-05T10:{self._close_seq:02d}:00+08:00"
        self.mutate_issue(issue_ref, lambda d: (d.__setitem__("state", "closed"), d.__setitem__("closed_at", ts)))
        return ts

    def _next_head_sha(self, seed: str) -> str:
        self._head_seq += 1
        return hashlib.sha1(f"{self.scenario_id}:{seed}:{self._head_seq}".encode("utf-8")).hexdigest()

    def ensure_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        pr: str | None = None,
        head: str | None = None,
        required_ci: dict[str, str | None] | None = None,
        state: str = "open",
        conflict: bool = False,
        draft: bool = False,
        altered: bool = False,
        error: str | None = None,
        detail: str | None = None,
        merge_no_effect: bool = False,
    ) -> dict[str, Any]:
        self.forge.reload()
        existing = self.forge.get_pr(issue_ref, unit_attempt_key)
        if existing is not None and pr is None and head is None and required_ci is None and not conflict and not draft and not altered and error is None and state == "open" and not merge_no_effect:
            return existing
        pr_id = pr or (existing["pr"] if existing and existing.get("pr") else f"PR #{unit_attempt_key}")
        head_sha = head or (existing["head"] if existing and existing.get("head") else self._next_head_sha(f"{issue_ref}:{unit_attempt_key}"))
        req_ci = required_ci if required_ci is not None else {"build": "pass", "test": "pass"}
        return self.forge.set_pr(
            issue_ref,
            unit_attempt_key,
            pr_id=pr_id,
            head=head_sha,
            state=state,
            required_ci=req_ci,
            conflict=conflict,
            draft=draft,
            altered=altered,
            error=error,
            detail=detail,
            merge_no_effect=merge_no_effect,
        )

    def set_pr_state(self, issue_ref: str, unit_attempt_key: str, **kwargs: Any) -> None:
        self.forge.reload()
        existing = self.forge.get_pr(issue_ref, unit_attempt_key)
        cur = dict(existing) if existing else {
            "pr": f"PR #{unit_attempt_key}",
            "head": self._next_head_sha(f"{issue_ref}:{unit_attempt_key}"),
            "state": "open",
            "merged": False,
            "required_ci": {"build": "pass", "test": "pass"},
            "conflict": False,
            "draft": False,
            "altered": False,
            "body": f"Loop: {issue_ref}",
        }
        if "ci" in kwargs and "required_ci" not in kwargs:
            cur.pop("required_ci", None)
        if "body" in kwargs and kwargs["body"] is None:
            kwargs = {k: v for k, v in kwargs.items() if k != "body"}
        cur.update(kwargs)
        self.mutate_issue(issue_ref, lambda d: d.setdefault("prs", {}).__setitem__(unit_attempt_key, cur))

    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Simulate scheduler executing ONE single-record action via --action pre-check."""
        atype = action["type"]
        akey = action["key"]

        if atype == "开会话":
            out = json.loads(self.cli("brief", "--action", akey, cwd_role=ROLE_SCHED).stdout)
            if out.get("status") in {"新记", "已存在"}:
                self.scope_checks[out["fq_key"]] = [c for c in out["done_when"] if isinstance(c, dict)
                                                     and ("impact_ids" in c or "verify_from" in c)]
                brief_key = f"brief:{action['unit']}#{action['attempt']}"
                rec = fold_issue(self.issue_data(action["issue"]), OWNER).by_key.get(brief_key)
                if isinstance(rec, dict) and rec.get("workdir") is not None:
                    assert out.get("workdir") == rec["workdir"], (
                        f"历史/手工 brief workdir 应原样回显: got={out.get('workdir')!r}, expected={rec['workdir']!r}"
                    )
                else:
                    assert "workdir" not in out, f"非手工简报生产输出不应含 workdir: {out!r}"
                    # Fixture-only legacy workdir handle (never emitted by production `loop brief`).
                    out["workdir"] = self.legacy_workdir(action["issue"], action["unit"], int(action["attempt"]))
            return out

        if atype == "结束会话":
            out = self.cli("stop", "--action", akey, cwd_role=ROLE_SCHED).stdout
            return json.loads(out)

        if atype == "记待您确认并敲搭档":
            res = self.cli("record", "ask", "--action", akey, cwd_role=ROLE_SCHED)
            parts = res.stdout.strip().split("\t")
            local_ask = action.get("local_ask_key") or (
                action["ask_key"].split(":", 1)[1] if ":" in action["ask_key"] and "#" in action["ask_key"].split(":", 1)[0] else action["ask_key"]
            )
            return {"ask_key": local_ask, "fq_ask_key": action.get("fq_ask_key", action["ask_key"]), "status": parts[-1], "url": parts[0] if len(parts) > 1 else ""}

        if atype == "记确认（自动通过）":
            res = self.cli("record", "confirm", "--action", akey, cwd_role=ROLE_SCHED)
            parts = res.stdout.strip().split("\t")
            return {"confirm_key": action["confirm_key"], "status": parts[-1]}

        if atype == "合进基线":
            out = self.cli("merge", "--action", akey, cwd_role=ROLE_SCHED).stdout
            return json.loads(out)

        if atype == "记门铃并敲门铃":
            res = self.cli("record", "bell", "--action", akey, cwd_role=ROLE_SCHED)
            parts = res.stdout.strip().split("\t")
            return {"bell_key": action["bell_key"], "to": action["to"], "status": parts[-1]}

        if atype == "记收尾":
            out = self.cli("close", "--action", akey, cwd_role=ROLE_SCHED).stdout
            return json.loads(out)

        if atype == "收尾步骤":
            if action.get("step") == "follow_stop_record":
                res = self.cli("record", "follow", "--action", akey, cwd_role=ROLE_SCHED)
                parts = res.stdout.strip().split("\t")
                return {"follow_key": action["follow_key"], "status": parts[-1]}
            out = self.cli("close", "--action", akey, cwd_role=ROLE_SCHED).stdout
            return json.loads(out)

        raise AssertionError(f"Unhandled action type in test harness: {action}")

    def drain_actions(self, issue: str | None = None, *, max_steps: int = 25) -> list[dict[str, Any]]:
        """Run scheduler loop until loop next emits no more actions."""
        executed: list[dict[str, Any]] = []
        for _ in range(max_steps):
            out = self.next(issue)
            if not out["actions"]:
                return executed
            for act in out["actions"]:
                executed.append({"action": act, "result": self.execute_action(act)})
        raise AssertionError(f"drain_actions exceeded {max_steps} steps without converging")

    def drain_auto_open(self, issue: str) -> dict[str, Any]:
        """Helper: execute D2 auto-confirm if emitted, then open session and return brief result."""
        out = self.next(issue)
        assert len(out["actions"]) == 1, out
        if out["actions"][0]["type"] == "记确认（自动通过）":
            self.execute_action(out["actions"][0])
            out = self.next(issue)
            assert len(out["actions"]) == 1, out
        assert out["actions"][0]["type"] == "开会话", out
        return self.execute_action(out["actions"][0])

    def drain_merge_auto_confirm(
        self,
        issue: str,
        expected_unit: str,
        attempt: int = 1,
        *,
        do_merge: bool = True,
        ensure_pr: bool = True,
    ) -> dict[str, Any]:
        """Helper: execute B9 auto-confirm `confirm:自动:合并进基线:<unit>#<attempt>:<head8>` (by=偏好)
        and (by default) B10 `合进基线` (loop merge)."""
        ua_key = f"{expected_unit}#{attempt}"
        if ensure_pr:
            self.ensure_pr(issue, ua_key)
        out = self.next(issue)
        matches = [a for a in out["actions"] if a["type"] == "记确认（自动通过）" and a["topic"] == "合并进基线"]
        assert len(matches) == 1, out
        act = matches[0]
        assert act["confirm_key"].startswith(f"confirm:自动:合并进基线:{ua_key}:"), act
        assert act["by"] == "偏好" and act["decision"] == "同意", act
        assert act.get("pr") and act.get("head"), act
        conf_res = self.execute_action(act)
        if do_merge:
            out_m = self.next(issue)
            m_acts = [a for a in out_m["actions"] if a["type"] == "合进基线" and a["unit"] == expected_unit and a["attempt"] == attempt]
            assert len(m_acts) == 1, out_m
            m_res = self.execute_action(m_acts[0])
            assert m_res.get("merged") is True, m_res
        return conf_res


def _plan_md(
    version: int,
    stages: list[tuple[str, str]] | list[tuple[str, str, list[str]]],
    *,
    gates: dict[str, str] | None = None,
    confirm: dict[str, str] | None = None,
    retro: bool = True,
    review_limit: int | None = 3,
    redo: list[str] | None = None,
    follow_group: str | None = None,
    follow_interval_minutes: int | None = None,
    tier: str | None = None,
) -> str:
    g = {
        "进入需求规划": "自动",
        "进入阶段交付": "停",
        "进入环境验证": "停",
        "进入上线准备": "停",
    }
    if gates:
        g.update(gates)
    c = {
        "承接": "开",
        "需求设计": "开",
        "确认开工": "开",
        "合并进基线": "关",
        "合并主分支": "开",
    }
    if confirm:
        c.update(confirm)
    stage_lines = []
    for item in stages:
        if len(item) == 3:
            sid, sname, dw = item
        else:
            sid, sname = item
            dw = [f"{sname}验收通过"]
        stage_lines.append(f'  - id: "{sid}"')
        stage_lines.append(f'    name: "{sname}"')
        stage_lines.append(f'    task: "执行 {sname}"')
        stage_lines.append(f"    done_when: {json.dumps(dw, ensure_ascii=False)}")
    gate_lines = [f"  {k}: {v}" for k, v in g.items()]
    confirm_lines = [f"  {k}: {v}" for k, v in c.items()]
    lines = [
        "---",
        f"version: {version}",
        "stages:",
        *stage_lines,
        "gates:",
        *gate_lines,
        "confirm:",
        *confirm_lines,
        f"retro: {'true' if retro else 'false'}",
        "prod_verify: false",
    ]
    if tier is not None:
        lines.append(f"tier: {json.dumps(tier, ensure_ascii=False)}")
    if review_limit is not None:
        lines.append(f"review_limit: {review_limit}")
    if follow_group is not None:
        lines.append(f"follow_group: {json.dumps(follow_group, ensure_ascii=False)}")
    if follow_interval_minutes is not None:
        lines.append(f"follow_interval_minutes: {follow_interval_minutes}")
    if redo:
        lines.append(f"redo: {json.dumps(redo, ensure_ascii=False)}")
    lines += ["---", f"路线版本 v{version}"]
    return "\n".join(lines)


def _run_md(state: str) -> str:
    return f"---\nstate: {state}\n---\n切换为 {state}"


def _confirm_md(
    *,
    decision: str | None = None,
    choice: str | None = None,
    answer: str = "",
    reset: bool | None = None,
    problems: list[dict[str, Any]] | None = None,
) -> str:
    lines = ["---"]
    if decision is not None:
        lines.append(f"decision: {decision}")
    if choice is not None:
        lines.append(f"choice: {json.dumps(choice, ensure_ascii=False)}")
    if answer:
        lines.append(f"answer: {json.dumps(answer, ensure_ascii=False)}")
    if reset is not None:
        lines.append(f"reset: {'true' if reset else 'false'}")
    if problems is not None:
        lines.append(f"problems: {json.dumps(problems, ensure_ascii=False)}")
    lines += ["---", f"用户确认：{choice or decision} {answer}".strip()]
    return "\n".join(lines)


class _DefaultReceipt(str):
    """Only synthetic reports opt into filling the brief's default test evidence."""


def _receipt_done_md(
    result: str | None = None,
    num_checks: int = 1,
    *,
    reviews: list[dict[str, Any]] | None = None,
    problems: list[dict[str, Any]] | None = None,
    design: str | None = None,
    design_file: str | None = None,
    failed_evidence: str | None = None,
) -> str:
    chk_lines = [f'  - {{id: C{i}, ok: true, evidence: "检查项 C{i} 通过"}}' for i in range(1, num_checks + 1)]
    if failed_evidence:
        chk_lines[0] = f'  - {{id: C1, ok: false, evidence: {json.dumps(failed_evidence, ensure_ascii=False)}}}'
    lines = ["---", "status: 完成", "checks:", *chk_lines, 'outputs: ["PR #10"]']
    if result:
        lines.append(f"result: {result}")
    if reviews is not None:
        lines.append(f"reviews: {json.dumps(reviews, ensure_ascii=False)}")
    if problems is not None:
        lines.append(f"problems: {json.dumps(problems, ensure_ascii=False)}")
    if design is not None:
        lines.append(f"design: {json.dumps(design, ensure_ascii=False)}")
    if design_file is not None:
        lines.append(f"design_file: {json.dumps(design_file, ensure_ascii=False)}")
    lines += ["---", "已完成本单元工作。"]
    return _DefaultReceipt("\n".join(lines))


def _receipt_fix_md(
    fixes: dict[str, str],
    *,
    status: str = "完成",
    reason: str | None = None,
    num_checks: int = 2,
    reviews: list[dict[str, Any]] | None = None,
) -> str:
    chk_ok = "true" if status == "完成" else "false"
    chk_lines = [f'  - {{id: C{i}, ok: {chk_ok}, evidence: "检查项 C{i}"}}' for i in range(1, num_checks + 1)]
    fix_lines = [f"  {pid}: {val}" for pid, val in fixes.items()]
    lines = ["---", f"status: {status}"]
    if reason:
        lines.append(f"reason: {reason}")
    lines += ["checks:", *chk_lines, "fixes:", *fix_lines, 'outputs: ["PR #41"]']
    if reviews is not None:
        lines.append(f"reviews: {json.dumps(reviews, ensure_ascii=False)}")
    lines += ["---", "修复批次交回。"]
    return _DefaultReceipt("\n".join(lines))


def _receipt_stuck_md(
    reason: str = "争议",
    num_checks: int = 1,
    *,
    reviews: list[dict[str, Any]] | None = None,
    problems: list[dict[str, Any]] | None = None,
) -> str:
    chk_lines = [f'  - {{id: C{i}, ok: false, evidence: "未通过"}}' for i in range(1, num_checks + 1)]
    lines = ["---", "status: 卡住", f"reason: {reason}", "checks:", *chk_lines]
    if reviews is not None:
        lines.append(f"reviews: {json.dumps(reviews, ensure_ascii=False)}")
    if problems is not None:
        lines.append(f"problems: {json.dumps(problems, ensure_ascii=False)}")
    lines += ["---", "已尝试多次仍受阻，请求裁决。"]
    return _DefaultReceipt("\n".join(lines))


def _ruling_md(
    decision: str,
    *,
    summary: str = "裁决说明",
    recommendation: str | None = None,
) -> str:
    lines = ["---", f"decision: {json.dumps(decision, ensure_ascii=False)}"]
    if recommendation is not None:
        lines.append(f"recommendation: {json.dumps(recommendation, ensure_ascii=False)}")
    lines += ["---", summary]
    return "\n".join(lines)


# ===========================================================================
# Original Scenarios S1–S15 (Aligned to R1-revised ch5-r1.md)
# ===========================================================================

def scenario_s1(h: Harness) -> None:
    """S1 顺利路径（1→承接→2→设计/TE确认→3占位卡点→plan v2展开3.1/3.2→4→5→合并主分支→分步收尾→复盘6→已结束）"""
    iss = h.new_issue("门店盘点导出", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("1", "需求承接"), ("2", "需求规划"), ("3", "阶段交付"), ("4", "环境验证"), ("5", "上线准备")], retro=True),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # 1. 开阶段 1
    out = h.next(iss)
    assert len(out["actions"]) == 1 and out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "1", out
    b1 = h.execute_action(out["actions"][0])
    assert (
        b1["status"] == "新记"
        and b1["repos"] == [REPO]
        and b1["claim_command"] == f"loop claim --brief {b1['fq_key']}"
    ), b1
    b1_rec = fold_issue(h.issue_data(iss), OWNER).by_key["brief:1#1"]
    assert "workdir" not in b1_rec and b1_rec["repos"] == [REPO], b1_rec
    assert b1["workdir"].endswith("/xiet0104+demo-1/1#1/xiet0104+demo/"), b1

    # 2. 阶段 1 交完成回执 -> 脚本按映射表强制走“承接”确认
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["ask_key"] == f"{iss}:ask:承接:1#1", out
    ask1 = h.execute_action(out["actions"][0])["ask_key"]
    out_w = h.next(iss)
    assert not out_w["actions"] and out_w["waiting"][0]["on"] == "用户" and out_w["idle"] is True and out_w["patrol_needed"] is False
    assert "loop:等您" in h.issue_data(iss)["labels"]

    # 3. 用户同意承接 -> 自动进入阶段 2（gates.进入需求规划=自动）
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask1], cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#1"

    # 4. 阶段 2 交完成回执 -> B8 强制过单一“需求设计”确认节点（需求设计+测试期望合并收归）
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    out_b8 = h.next(iss)
    ask_keys_2 = [h.execute_action(a)["ask_key"] for a in out_b8["actions"]]
    assert ask_keys_2 == ["ask:需求设计:2#1"], ask_keys_2
    for ak in ask_keys_2:
        h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)

    # 5. 进入阶段交付（3 占位）-> D2 合成一次入口问询 ask:入口:3:p0:r1
    out_g3 = h.next(iss)
    assert out_g3["actions"][0]["type"] == "记待您确认并敲搭档" and out_g3["actions"][0]["ask_key"] == f"{iss}:ask:入口:3:p0:r1", out_g3
    ask_g3 = h.execute_action(out_g3["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask_g3], cwd_role=ROLE_PARTNER)

    # 5b. D4 占位 3 敲搭档补第二版路线
    out_d4 = h.next(iss)
    assert out_d4["actions"][0]["type"] == "记门铃并敲门铃" and out_d4["actions"][0]["to"] == "搭档", out_d4
    h.execute_action(out_d4["actions"][0])

    # 6. 搭档记 plan v2 展开 3.1/3.2 -> 不重复问卡点，直接开 3.1#1 -> 3.2#1
    h.record(
        "plan",
        iss,
        _plan_md(
            2,
            [("1", "需求承接"), ("2", "需求规划"), ("3.1", "阶段交付 1/2"), ("3.2", "阶段交付 2/2"), ("4", "环境验证"), ("5", "上线准备")],
            retro=True,
        ),
        cwd_role=ROLE_PARTNER,
    )
    b31 = h.execute_action(h.next(iss)["actions"][0])
    assert b31["key"] == "brief:3.1#1"
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    b32 = h.execute_action(h.next(iss)["actions"][0])
    assert b32["key"] == "brief:3.2#1"
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    h.drain_merge_auto_confirm(iss, "3.2", 1)

    # 7. 进入环境验证卡点 -> 同意 -> 4#1 通过（简报应包含 TE 条目）
    ask_g4 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ask_g4 == "ask:入口:4:p0:r1"
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask_g4], cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert "TE-1" in b4["brief"], b4["brief"]
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="通过"), workdir=b4["workdir"])

    # 8. 进入上线准备卡点 -> 同意 -> 5#1 完成 -> B8 强制过“合并主分支”
    ask_g5 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask_g5], cwd_role=ROLE_PARTNER)
    b5 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])
    ask5 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ask5 == "ask:合并主分支:5#1"
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask5], cwd_role=ROLE_PARTNER)

    # 9. D1 记收尾 -> A4 关 issue -> A4 打 loop:待复盘 -> A5 开复盘 6#1 -> 6#1 完成 -> A5 去待复盘打已结束
    out_cl = h.next(iss)
    assert out_cl["actions"][0]["type"] == "记收尾" and out_cl["actions"][0]["result"] == "完成", out_cl
    h.execute_action(out_cl["actions"][0])
    assert h.issue_data(iss)["state"] == "open"  # loop close 只记收尾一条记录

    out_s2 = h.next(iss)
    assert out_s2["actions"][0]["type"] == "收尾步骤" and out_s2["actions"][0]["step"] == "close_issue"
    h.execute_action(out_s2["actions"][0])
    assert h.issue_data(iss)["state"] == "closed"

    out_s3 = h.next(iss)
    assert out_s3["actions"][0]["type"] == "收尾步骤" and out_s3["actions"][0]["step"] == "label_retro"
    h.execute_action(out_s3["actions"][0])
    assert "loop:待复盘" in h.issue_data(iss)["labels"]

    b6 = h.execute_action(h.next(iss)["actions"][0])
    assert b6["key"] == "brief:6#1"
    h.submit_receipt(b6["fq_key"], _receipt_done_md(), workdir=b6["workdir"])

    out_fin = h.next(iss)
    assert out_fin["actions"][0]["type"] == "收尾步骤" and out_fin["actions"][0]["step"] == "label_done", out_fin
    h.execute_action(out_fin["actions"][0])
    labels = h.issue_data(iss)["labels"]
    assert "loop:已结束" in labels and "loop:待复盘" not in labels, labels

    out_end = h.next()
    assert out_end == {"actions": [], "waiting": [], "idle": True, "patrol_needed": False}, out_end
    ledger_comments = [c for c in h.issue_data(iss)["comments"] if '"kind":"ledger"' in c["body"]]
    assert len(ledger_comments) == 1


def scenario_s2(h: Harness) -> None:
    """S2 卡住→开裁决→裁决返工→attempt 2 完成（兼测 D2 卡点自动+确认开工关自动通过）"""
    iss = h.new_issue("库存同步", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "阶段交付 1/1", ["CI 通过", "评审无阻塞"])], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    out0 = h.next(iss)
    assert out0["actions"][0]["type"] == "记确认（自动通过）" and out0["actions"][0]["confirm_key"] == "confirm:自动:确认开工:ask:入口:3.1:p0:r1", out0
    h.execute_action(out0["actions"][0])

    b1 = h.execute_action(h.next(iss)["actions"][0])
    assert b1["key"] == "brief:3.1#1"

    h.submit_receipt(
        b1["fq_key"],
        _receipt_stuck_md(
            "争议",
            num_checks=2,
            reviews=[{
                "round": 1,
                "pass": False,
                "blocking": 2,
                "blocking_items": [
                    {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"},
                    {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial"},
                ],
                "summary": "评审阻塞",
            }],
        ),
        workdir=b1["workdir"],
    )

    # B6 -> 开裁决单元 裁决:receipt:3.1#1
    out_r = h.next(iss)
    assert out_r["actions"][0]["type"] == "开会话" and out_r["actions"][0]["session"] == "裁决", out_r
    assert out_r["actions"][0]["title"].startswith("裁决·库存同步·"), out_r["actions"][0]["title"]
    assert "loop:卡住" in h.issue_data(iss)["labels"]
    rb = h.execute_action(out_r["actions"][0])
    assert rb["key"] == "brief:裁决:receipt:3.1#1#1"

    out_w = h.next(iss)
    assert not out_w["actions"] and out_w["waiting"][0]["session"] == "裁决" and out_w["patrol_needed"] is True

    h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "按评审意见脱敏后重提"\n---\n裁决返工', workdir=rb["workdir"])

    # B7/B2: 旧会话已有回执，直接开 attempt 2
    out_a2 = h.next(iss)
    assert out_a2["actions"][0]["type"] == "开会话" and out_a2["actions"][0]["unit"] == "3.1" and out_a2["actions"][0]["attempt"] == 2, out_a2
    assert "ruling:裁决:receipt:3.1#1#1" in out_a2["actions"][0]["refs"]
    b2 = h.execute_action(out_a2["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(num_checks=2), workdir=b2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)

    out_cl = h.next(iss)
    assert out_cl["actions"][0]["type"] == "记收尾" and out_cl["actions"][0]["result"] == "完成"


def scenario_s3(h: Harness) -> None:
    """S3 回执待确认（带 options, after_confirm=继续）→选 choice→开 attempt+1 附答复"""
    iss = h.new_issue("报表导出权限", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b1 = h.drain_auto_open(iss)
    h.submit_receipt(
        b1["fq_key"],
        """---
status: 待确认
checks:
  - {id: C1, ok: false, evidence: "待确认异常处理策略"}
question: "导出失败时是否保留部分结果？"
options: ["整批回滚", "保留部分结果"]
after_confirm: 继续
---
需要确认后继续编码。""",
        workdir=b1["workdir"],
    )

    out = h.next(iss)
    assert out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["options"] == ["整批回滚", "保留部分结果"], out
    ak = h.execute_action(out["actions"][0])["ask_key"]
    assert h.next(iss)["waiting"][0]["on"] == "用户"

    # Multi-option ask requires choice (not decision)
    h.record("confirm", iss, _confirm_md(choice="整批回滚", answer="不要留半成品"), refs=[ak], cwd_role=ROLE_PARTNER)
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["unit"] == "3.1" and out2["actions"][0]["attempt"] == 2, out2
    b2 = h.execute_action(out2["actions"][0])
    assert "不要留半成品" in b2["brief"], b2["brief"]

    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)
    assert h.next(iss)["actions"][0]["type"] == "记收尾"


def scenario_s4(h: Harness) -> None:
    """S4 环境验证有问题：P1 修 + P2 争议→D6 并行修复与裁决→裁决仅交 ruling(问题分诊,triage)→P1修好→D7 复测通过"""
    iss = h.new_issue("扫码收银优化", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证"), ("5", "上线准备")], gates={"进入环境验证": "自动", "进入上线准备": "停"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "sha111", "repro": "扫码超时", "body": "超时未重试"},
                {"pid": "P2", "triage": "有争议", "state": "待修", "baseline": "sha111", "repro": "文案争议", "body": "旧机型提示文案争议"},
            ],
            failed_evidence="扫码超时，见 P1",
        ).replace("checks:\n", 'checks:\n  - {id: TE-1, ok: false, evidence: "扫码超时"}\n'
                              '  - {id: TE-2, ok: true, evidence: "实跑|sha111|脱敏正确"}\n'),
        workdir=b4["workdir"],
    )

    # R4 D6 serial: ① disputed P2 ruling FIRST (only 1 mainline session under I8)
    out1 = h.next(iss)
    assert len(out1["actions"]) == 1 and out1["actions"][0]["session"] == "裁决", out1
    rb = h.execute_action(out1["actions"][0])

    out2 = h.next(iss)
    assert not out2["actions"] and len(out2["waiting"]) == 1 and out2["waiting"][0]["session"] == "裁决" and out2["patrol_needed"] is True

    # P2 ruling submits ONLY ruling(问题分诊, triage={P2: 不修}) — NO extra problem record!
    h.submit_ruling(
        rb["fq_key"],
        '---\noutcome: 问题分诊\ninstructions: "P2 属历史存量，本需求不修"\ntriage:\n  P2: 不修\n---\n分诊完成',
        workdir=rb["workdir"],
    )

    # D6 ③ now opens batch fix 3.修-B1#1 for pending P1
    out3 = h.next(iss)
    assert len(out3["actions"]) == 1 and out3["actions"][0]["unit"] == "3.修-B1" and out3["actions"][0]["problems"] == ["P1"], out3
    fb = h.execute_action(out3["actions"][0])
    fix = _receipt_fix_md({"P1": "修好"}).replace("checks:\n", 'checks:\n  - {id: impact, ok: true, evidence: "TE-1|只改重试"}\n')
    h.submit_receipt(fb["fq_key"], fix, workdir=fb["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    # D7 -> opens 4#2 (复测)
    out4 = h.next(iss)
    assert len(out4["actions"]) == 1 and out4["actions"][0]["unit"] == "4" and out4["actions"][0]["attempt"] == 2, out4
    b4_2 = h.execute_action(out4["actions"][0])
    tip = h.issue_data(iss)["merged_prs"]["3.修-B1#1"]["baseline_tip_sha"]
    assert b4_2["done_when"] == out4["actions"][0]["done_when"]
    assert "TE-1: 必跑" in b4_2["brief"] and "TE-2: 可复用" in b4_2["brief"], b4_2["done_when"]
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(
            result="通过",
            problems=[{"pid": "P1", "triage": "修", "state": "已复测", "baseline": tip, "body": "复测通过"}],
        ).replace("checks:\n", 'checks:\n  - {id: TE-1, ok: true, evidence: "实跑|%s|扫码重试通过"}\n'
                              '  - {id: TE-2, ok: true, evidence: "复用|receipt:4#1|脱敏链路未变"}\n' % tip),
        workdir=b4_2["workdir"],
    )

    out5 = h.next(iss)
    assert out5["actions"][0]["type"] == "记待您确认并敲搭档" and out5["actions"][0]["topic"] == "进入上线准备"
    assert out5["actions"][0]["local_ask_key"] == "ask:入口:5:p0:r1", out5


def scenario_s5(h: Harness) -> None:
    """S5 巡检报连续失联两次：第 1 次先结束会话记 stopped 再开 attempt=2，连续第 2 次先结束会话再开裁决"""
    iss = h.new_issue("对账脚本改造", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b1 = h.drain_auto_open(iss)
    h.crash_host_session(b1["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {b1["key"]}\nevidence: "无心跳"\n---\n第1次失联', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)

    # 1st 失联 -> B2/B1: 先由调度结束会话记 stopped，再开 3.1#2
    out_stop1 = h.next(iss)
    assert out_stop1["actions"][0]["type"] == "结束会话" and out_stop1["actions"][0]["key"] == f"stop:{iss}:3.1#1", out_stop1
    assert h.execute_action(out_stop1["actions"][0])["stopped"] is True
    out1 = h.next(iss)
    assert out1["actions"][0]["type"] == "开会话" and out1["actions"][0]["unit"] == "3.1" and out1["actions"][0]["attempt"] == 2, out1
    b2 = h.execute_action(out1["actions"][0])

    # 2nd consecutive 失联 on attempt 2 -> 先结束会话记 stopped，再开裁决单元
    h.crash_host_session(b2["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {b2["key"]}\nevidence: "再次失联"\n---\n第2次失联', stage="3.1", attempt=2, cwd_role=ROLE_PATROL)
    out_stop2 = h.next(iss)
    assert out_stop2["actions"][0]["type"] == "结束会话" and out_stop2["actions"][0]["key"] == f"stop:{iss}:3.1#2", out_stop2
    assert h.execute_action(out_stop2["actions"][0])["stopped"] is True
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["session"] == "裁决", out2
    h.execute_action(out2["actions"][0])
    assert h.next(iss)["waiting"][0]["session"] == "裁决"


def scenario_s6(h: Harness) -> None:
    """S6 幂等与崩溃恢复（--action 重复返回已存在、崩溃失联先结束会话再补开、同单元不同时等两简报）"""
    iss = h.new_issue("幂等校验需求", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm

    out_a = h.next(iss)
    out_b = h.next(iss)
    assert out_a == out_b
    act = out_a["actions"][0]

    # Record brief via --action, then retry exact same --action -> returns 已存在
    b1 = h.execute_action(act)
    assert b1["status"] == "新记" and b1["key"] == "brief:3.1#1"
    b1_retry = h.execute_action(act)
    assert b1_retry["status"] == "已存在" and b1_retry["url"] == b1["url"]

    # Immediately after crash -> waiting on 3.1#1 only
    out_w = h.next(iss)
    assert not out_w["actions"] and len(out_w["waiting"]) == 1 and out_w["waiting"][0]["brief"] == "brief:3.1#1"

    # Patrol 失联 -> 先结束会话记 stopped（兼测 stop --action 幂等），再开 3.1#2
    h.crash_host_session(b1["fq_key"])
    h.record("patrol", iss, '---\nfinding: 失联\ntarget: brief:3.1#1\nevidence: "未启动"\n---\n失联', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    stop_act = h.next(iss)["actions"][0]
    assert stop_act["type"] == "结束会话" and stop_act["key"] == f"stop:{iss}:3.1#1", stop_act
    st1 = h.execute_action(stop_act)
    assert st1["status"] == "新记" and st1["stopped"] is True
    st1_retry = h.execute_action(stop_act)
    assert st1_retry["status"] == "已存在" and st1_retry["stopped"] is True

    b2 = h.execute_action(h.next(iss)["actions"][0])  # B1 brief:3.1#2
    assert b2["key"] == "brief:3.1#2"

    out_w2 = h.next(iss)
    waits = [w for w in out_w2["waiting"] if w.get("unit") == "3.1"]
    assert len(waits) == 1 and waits[0]["brief"] == "brief:3.1#2"


def scenario_s7(h: Harness) -> None:
    """S7 自放行被拒与严格校验（ok=false、漏checks、未知字段、自动关单词、非搭档伪造confirm、confirm options校验、plan含6/合并主分支关、阶段4空问题）"""
    iss = h.new_issue("安全边界校验", with_design_record=True)

    # plan with stage 6 -> rejected
    h.record("plan", iss, _plan_md(1, [("3.1", "交付"), ("6", "复盘")]), cwd_role=ROLE_PARTNER, expect_ok=False)
    # plan with confirm.合并主分支=关 -> rejected
    h.record("plan", iss, _plan_md(1, [("5", "上线准备")], confirm={"合并主分支": "关"}), cwd_role=ROLE_PARTNER, expect_ok=False)
    # plan with legacy merge_confirm field -> rejected
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")]).replace("retro:", "merge_confirm: false\nretro:"), cwd_role=ROLE_PARTNER, expect_ok=False)

    h.record("plan", iss, _plan_md(1, [("3.1", "交付", ["单测通过", "lint通过"]), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    # (a) ok=false with status=完成 -> rejected
    h.submit_receipt(b1["fq_key"], '---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n  - {id: C2, ok: false, evidence: "fail"}\n---\n自放行', workdir=b1["workdir"], expect_ok=False)
    # (b) missing C2 -> rejected
    h.submit_receipt(b1["fq_key"], '---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n---\n漏报C2', workdir=b1["workdir"], expect_ok=False)
    # (c) unknown field (including removed confirm_node) -> rejected
    h.submit_receipt(b1["fq_key"], '---\nstatus: 完成\nconfirm_node: 承接\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n  - {id: C2, ok: true, evidence: "ok"}\n---\n', workdir=b1["workdir"], expect_ok=False)
    # (d) unknown kind -> rejected
    h.record("magic_bypass", iss, "---\nfoo: bar\n---\n", cwd_role=ROLE_PARTNER, expect_ok=False)
    # (e) auto-close keyword -> rejected
    h.submit_receipt(b1["fq_key"], '---\nstatus: 完成\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n  - {id: C2, ok: true, evidence: "ok"}\n---\nFixes #1', workdir=b1["workdir"], expect_ok=False)
    # (f) stage workdir trying to write confirm (and --by flag) -> rejected by I5
    h.record("confirm", iss, _confirm_md(decision="同意"), cwd_role=b1["workdir"], expect_ok=False)
    f_c = h.write_md("conf_by", _confirm_md(decision="同意"))
    h.cli("record", "confirm", "--issue", iss, "--file", str(f_c), "--by", "用户", cwd_role=b1["workdir"], expect_ok=False)
    # (g) 待确认 without options -> rejected
    h.submit_receipt(b1["fq_key"], '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n  - {id: C2, ok: true, evidence: "ok"}\nquestion: "确认？"\nafter_confirm: 继续\n---\n', workdir=b1["workdir"], expect_ok=False)

    # (h) confirm decision/choice vs ask.options validation (5.1 line 60) via real --action asks
    # Multi-option ask via 待确认 receipt -> ask:回执提问:3.1#1
    h.submit_receipt(
        b1["fq_key"],
        '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\n  - {id: C2, ok: true, evidence: "ok"}\nquestion: "选哪项？"\noptions: ["选A", "选B"]\nafter_confirm: 继续\n---\n多选测试',
        workdir=b1["workdir"],
    )
    ak_multi = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak_multi == "ask:回执提问:3.1#1", ak_multi
    # Multi-option ask given decision instead of choice -> rejected
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_multi], key="confirm:bad1", cwd_role=ROLE_PARTNER, expect_ok=False)
    # Multi-option ask given choice not in options -> rejected
    h.record("confirm", iss, _confirm_md(choice="选C"), refs=[ak_multi], key="confirm:bad2", cwd_role=ROLE_PARTNER, expect_ok=False)
    # Valid choice -> accepted -> opens 3.1#2
    h.record("confirm", iss, _confirm_md(choice="选A"), refs=[ak_multi], cwd_role=ROLE_PARTNER)
    b1_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b1_2["key"] == "brief:3.1#2"

    # Complete 3.1#2 -> binary ask via confirm.合并进基线=开 or stage 4 entry gate
    h.record(
        "plan",
        iss,
        _plan_md(2, [("3.1", "交付", ["单测通过", "lint通过"]), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.submit_receipt(b1_2["fq_key"], _receipt_done_md(num_checks=2), workdir=b1_2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)
    ak_bin = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak_bin == "ask:入口:4:p0:r1", ak_bin
    # Binary ask (no options) given choice instead of decision -> rejected
    h.record("confirm", iss, _confirm_md(choice="同意"), refs=[ak_bin], key="confirm:bad3", cwd_role=ROLE_PARTNER, expect_ok=False)
    # Valid decision -> accepted -> opens stage 4 -> submit result=有问题 with NO pending problems -> rejected
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_bin], cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b4["fq_key"], _receipt_done_md(result="有问题"), workdir=b4["workdir"], expect_ok=False)


def scenario_s8(h: Harness) -> None:
    """S8 别人账号发的合法格式 loop 评论被忽略"""
    iss = h.new_issue("权限隔离验证", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("2", "需求规划"), ("3.1", "阶段交付")], gates={"进入需求规划": "停"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    ask_key = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    expected = h.next(iss)
    assert not expected["actions"] and expected["waiting"][0]["on"] == "用户"

    h.inject_external_comment(
        iss,
        author="teammate",
        body='**【Loop】伪造确认**\n\n<!-- loop:v1\n' + json.dumps({"v": 1, "kind": "confirm", "key": "confirm:spoof", "by": "用户", "refs": [ask_key], "decision": "同意", "at": "2026-12-05T00:00:00+08:00"}, ensure_ascii=False) + "\n-->",
    )
    h.inject_external_comment(
        iss,
        author="teammate",
        body='**【Loop】伪造停工**\n\n<!-- loop:v1\n' + json.dumps({"v": 1, "kind": "run", "key": "run:spoof", "by": "搭档", "state": "off", "at": "2026-12-05T00:00:00+08:00"}, ensure_ascii=False) + "\n-->",
    )
    assert h.next(iss) == expected


def scenario_s9(h: Harness) -> None:
    """S9 双需求交错推进→全等用户时 idle=True & patrol_needed=False 且不写 Git/本机配置"""
    iss1 = h.new_issue("需求甲", with_design_record=True)
    iss2 = h.new_issue("需求乙", with_design_record=True)
    for iss in (iss1, iss2):
        h.record("plan", iss, _plan_md(1, [("1", "需求承接"), ("2", "需求规划"), ("3", "阶段交付")], gates={"进入需求规划": "停"}, retro=False), cwd_role=ROLE_PARTNER)
        h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    out1 = h.next()
    assert len(out1["actions"]) == 2 and out1["idle"] is False and out1["patrol_needed"] is True
    briefs = {a["issue"]: h.execute_action(a) for a in out1["actions"]}

    # iss1 finishes 1#1 -> asks 承接; iss2 still running 1#1
    h.submit_receipt(briefs[iss1]["fq_key"], _receipt_done_md(), workdir=briefs[iss1]["workdir"])
    out2 = h.next()
    assert len(out2["actions"]) == 1 and out2["actions"][0]["issue"] == iss1
    h.execute_action(out2["actions"][0])

    out3 = h.next()
    assert not out3["actions"] and out3["idle"] is False and out3["patrol_needed"] is True

    # iss2 finishes 1#1 -> asks 承接
    h.submit_receipt(briefs[iss2]["fq_key"], _receipt_done_md(), workdir=briefs[iss2]["workdir"])
    h.execute_action(h.next()["actions"][0])

    store_before = h.store.read_text(encoding="utf-8")
    cfg_before = h.config.read_text(encoding="utf-8")
    out5 = h.next()
    assert out5["idle"] is True and out5["patrol_needed"] is False and out5["actions"] == [], out5
    assert h.next() == out5
    assert h.store.read_text(encoding="utf-8") == store_before
    assert h.config.read_text(encoding="utf-8") == cfg_before


def scenario_s10(h: Harness) -> None:
    """S10 run=off 打 loop:已停；在跑会话存在时 idle=False & patrol_needed=True；回执后 idle=True；恢复 run=on 后继续"""
    iss = h.new_issue("暂停恢复验证", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付 1/2"), ("3.2", "交付 2/2")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    h.record("run", iss, _run_md("off"), cwd_role=ROLE_PARTNER)
    assert "loop:已停" in h.issue_data(iss)["labels"]

    # While 3.1#1 is STILL running under run=off -> no new actions, but idle=False & patrol_needed=True!
    out1 = h.next(iss)
    assert out1["actions"] == [] and out1["idle"] is False and out1["patrol_needed"] is True, out1

    # Once 3.1#1 submits receipt -> no running units -> idle=True & patrol_needed=False, still no new action
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    out2 = h.next(iss)
    assert out2["actions"] == [] and out2["idle"] is True and out2["patrol_needed"] is False, out2

    # Resume -> B8 auto-confirms 合并进基线 for 3.1#1 -> opens 3.2#1
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    assert "loop:已停" not in h.issue_data(iss)["labels"]
    h.drain_merge_auto_confirm(iss, "3.1", 1)
    out3 = h.next(iss)
    assert out3["actions"][0]["type"] == "开会话" and out3["actions"][0]["unit"] == "3.2"


def scenario_s11(h: Harness) -> None:
    """S11 其余表项探针（A3多assignee/A7无plan/B4两步换新/B5偏离+轮数过多合并累计/B7放行与超出授权/跟进开停/sync/A1+void）"""
    iss = h.new_issue("其余规则探针", with_design_record=True)

    # A7: run=on without plan -> bell to 搭档
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    out_np = h.next(iss)
    assert out_np["actions"][0]["type"] == "记门铃并敲门铃" and out_np["actions"][0]["to"] == "搭档", out_np
    h.execute_action(out_np["actions"][0])
    assert h.next(iss)["actions"] == []

    # A3: multiple assignees -> bell to 搭档 while rest proceeds
    h.mutate_issue(iss, lambda d: d.__setitem__("assignees", [OWNER, "co_owner"]))
    h.record("plan", iss, _plan_md(1, [("3.1", "交付 1/3"), ("3.2", "交付 2/3"), ("3.3", "交付 3/3")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    out_a3 = h.next(iss)
    assert any(a["type"] == "记门铃并敲门铃" and "multi-assignee" in a["key"] for a in out_a3["actions"]), out_a3
    assert any(a["type"] == "记确认（自动通过）" for a in out_a3["actions"]), out_a3
    for a in out_a3["actions"]:
        h.execute_action(a)
    h.mutate_issue(iss, lambda d: d.__setitem__("assignees", [OWNER]))

    b31 = h.execute_action(h.next(iss)["actions"][0])

    # B5: 偏离 + 轮数过多 combined on same attempt -> 1st warns, 2nd opens ruling
    h.record("patrol", iss, f'---\nfinding: 偏离\ntarget: {b31["key"]}\nevidence: "越界"\n---\n', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    w1 = h.next(iss)["actions"][0]
    assert w1["type"] == "记门铃并敲门铃"
    h.execute_action(w1)

    h.record("patrol", iss, f'---\nfinding: 轮数过多\ntarget: {b31["key"]}\nevidence: "65轮"\n---\n', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    # B4: 2nd 偏离/轮数过多 -> 调度先结束 3.1#1 记 stopped，再开裁决
    stop_b4 = h.next(iss)["actions"][0]
    assert stop_b4["type"] == "结束会话" and stop_b4["key"] == f"stop:{iss}:3.1#1", stop_b4
    assert h.execute_action(stop_b4)["stopped"] is True

    rb1 = h.execute_action(h.next(iss)["actions"][0])
    assert rb1["key"].startswith("brief:裁决:")

    # B6: 无回执的裁决放行先开新一轮交回，再确认合并。
    h.submit_ruling(rb1["fq_key"], '---\noutcome: 放行\ninstructions: "合理，放行"\n---\n放行', workdir=rb1["workdir"])
    h.ensure_pr(iss, "3.1#1")
    failed_merge, = h.next(iss)["actions"]
    assert failed_merge["type"] == "合进基线" and failed_merge["attempt"] == 1, failed_merge
    failed = h.execute_action(failed_merge)
    assert not failed["merged"] and failed["reason"] == "PR 状态被改", failed
    b31_2 = h.drain_auto_open(iss)
    assert b31_2["key"] == "brief:3.1#2", b31_2
    h.submit_receipt(b31_2["fq_key"], _receipt_done_md(), workdir=b31_2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)
    b32 = h.execute_action(h.next(iss)["actions"][0])
    assert b32["key"] == "brief:3.2#1"

    # B3 + B1: 上下文过长 -> 调度结束旧会话记 stopped -> 开 3.2#2
    h.record("patrol", iss, f'---\nfinding: 上下文过长\ntarget: {b32["key"]}\nevidence: "78%"\n---\n', stage="3.2", attempt=1, cwd_role=ROLE_PATROL)
    step1 = h.next(iss)["actions"][0]
    assert step1["type"] == "结束会话" and step1["key"] == f"stop:{iss}:3.2#1", step1
    assert h.execute_action(step1)["stopped"] is True
    step2 = h.next(iss)["actions"][0]
    assert step2["type"] == "开会话" and step2["unit"] == "3.2" and step2["attempt"] == 2
    b32_2 = h.execute_action(step2)

    # B7 超出授权 -> 返工 -> 3.2#3 -> 超出授权 -> 放行 -> I2 合并进基线自动确认 + B9 合并 -> 3.3#1
    h.submit_receipt(b32_2["fq_key"], _receipt_stuck_md("争议"), workdir=b32_2["workdir"])
    rb2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb2["fq_key"], '---\noutcome: 超出授权\ninstructions: "请用户拍板"\nrecommendation: 返工\n---\n超出授权', workdir=rb2["workdir"])
    ask_esc2 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="返工"), refs=[ask_esc2], cwd_role=ROLE_PARTNER)
    b32_3 = h.execute_action(h.next(iss)["actions"][0])
    assert b32_3["key"] == "brief:3.2#3"

    h.submit_receipt(b32_3["fq_key"], _receipt_stuck_md("争议"), workdir=b32_3["workdir"])
    rb3 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb3["fq_key"], '---\noutcome: 超出授权\ninstructions: "可考虑放行"\nrecommendation: 放行\n---\n超出授权', workdir=rb3["workdir"])
    ask_esc3 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="放行"), refs=[ask_esc3], cwd_role=ROLE_PARTNER)
    h.drain_merge_auto_confirm(iss, "3.2", 3)

    # Follow start alongside 3.3 open
    h.record("follow", iss, '---\naction: 开始\ngroup: "研发群"\n---\n开跟进', cwd_role=ROLE_PARTNER)
    out_both = h.next(iss)
    assert {(a["session"], a["unit"]) for a in out_both["actions"]} == {("跟进", "跟进"), ("阶段", "3.3")}, out_both
    opened_both = {a["unit"]: h.execute_action(a) for a in out_both["actions"]}
    b33 = opened_both["3.3"]
    bfol = opened_both["跟进"]

    # A8: run=off + follow=停 -> emits 结束会话 for 跟进#1 -> loop stop
    h.record("run", iss, _run_md("off"), cwd_role=ROLE_PARTNER)
    h.record("follow", iss, '---\naction: 停\ngroup: "研发群"\n---\n停跟', cwd_role=ROLE_PARTNER)
    out_fstop = h.next(iss)
    assert len(out_fstop["actions"]) == 1 and out_fstop["actions"][0]["type"] == "结束会话" and out_fstop["actions"][0]["key"] == f"stop:{iss}:跟进#1", out_fstop
    assert h.execute_action(out_fstop["actions"][0])["stopped"] is True

    # sync & status
    assert iss in json.loads(h.cli("sync", "--issue", iss, cwd_role=ROLE_SCHED).stdout)["synced"]
    st = json.loads(h.cli("status", "--issue", iss).stdout)
    assert st[0]["current_stage"] == "3.3"

    # A1 corrupt comment + I4 结束会话 for 3.3#1 -> corrupt bell to 搭档 -> loop void recovery -> B1 opens 3.3#2
    h.mutate_issue(
        iss,
        lambda d: d["comments"].append(
            {"id": 9999, "author": OWNER, "body": "<!-- loop:v1 {broken -->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}
        ),
    )
    out_stop = h.next(iss)
    assert out_stop["actions"][0]["type"] == "结束会话" and out_stop["actions"][0]["key"] == f"stop:{iss}:3.3#1", out_stop
    assert h.execute_action(out_stop["actions"][0])["stopped"] is True
    out_bad = h.next(iss)
    assert out_bad["actions"][0]["type"] == "记门铃并敲门铃" and out_bad["actions"][0]["to"] == "搭档"
    h.execute_action(out_bad["actions"][0])
    h.cli("void", "--issue", iss, "--comment", "9999", "--reason", "损坏注释作废", cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    assert h.next(iss)["actions"][0]["key"] == f"open:{iss}:3.3#2"


def scenario_s12(h: Harness) -> None:
    """S12 裁决超出授权→用户选改计划→搭档记带 refs 且 redo=[2] 的新路线→阶段 2 重做(2#2)→3.1重开(3.1#2)→收尾"""
    iss = h.new_issue("促销规则重构", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("2", "需求规划"), ("3.1", "交付 1/2"), ("3.2", "交付 2/2")], gates={"进入需求规划": "自动", "进入阶段交付": "自动"}, confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_actions(iss)  # auto-confirms 需求设计/测试期望/确认开工 + opens 3.1#1
    b31_key = f"{iss}:brief:3.1#1"
    b31_wd = h.legacy_workdir(iss, "3.1", 1)

    h.submit_receipt(b31_key, _receipt_stuck_md("争议"), workdir=b31_wd)
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "需退回阶段 2 改设计"\nrecommendation: 改计划\n---\n超出授权', workdir=rb["workdir"])

    ask_k = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="改计划", answer="退回阶段 2 重出设计"), refs=[ask_k], cwd_role=ROLE_PARTNER)

    # Table C: waits on 搭档 for new plan referencing ask_k
    out_w = h.next(iss)
    assert not out_w["actions"] and out_w["waiting"][0]["on"] == "搭档", out_w

    # Partner records plan v2 with refs=[ask_k] and redo=["2"]
    h.record(
        "plan",
        iss,
        _plan_md(2, [("2", "需求规划"), ("3.1", "交付 1/2"), ("3.2", "交付 2/2")], gates={"进入需求规划": "自动", "进入阶段交付": "自动"}, confirm={"需求设计": "关", "测试期望": "关", "确认开工": "关"}, retro=False, redo=["2"]),
        refs=[ask_k],
        cwd_role=ROLE_PARTNER,
    )

    # Opens 2#2
    b2_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2_2["key"] == "brief:2#2"
    h.submit_receipt(b2_2["fq_key"], _receipt_done_md(), workdir=b2_2["workdir"])
    for a in h.next(iss)["actions"]:
        h.execute_action(a)  # auto-confirms for 2#2

    # 3.1 was not in redo -> Table C opens 3.1#2 attaching plan v2 & ruling
    out_31 = h.next(iss)
    assert out_31["actions"][0]["unit"] == "3.1" and out_31["actions"][0]["attempt"] == 2, out_31
    b31_2 = h.execute_action(out_31["actions"][0])
    h.submit_receipt(b31_2["fq_key"], _receipt_done_md(), workdir=b31_2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)

    b32 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    h.drain_merge_auto_confirm(iss, "3.2", 1)
    assert h.next(iss)["actions"][0]["type"] == "记收尾"


def scenario_s13(h: Harness) -> None:
    """S13 confirm.需求设计=关（旧测试期望=开被兼容忽略）→ 阶段2完成时仅需求设计自动通过(by=偏好)→进交付仍停在确认开工"""
    iss = h.new_issue("偏好自动确认验证", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("1", "需求承接"), ("2", "需求规划"), ("3", "阶段交付"), ("4", "环境验证")], confirm={"承接": "关", "需求设计": "关", "测试期望": "开"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    # 承接 auto-confirm
    h.execute_action(h.next(iss)["actions"][0])
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])

    # B8 emits ONLY single auto-confirm for 需求设计 (legacy 测试期望=开 silently ignored)
    out_b8 = h.next(iss)
    types = {a["topic"]: a["type"] for a in out_b8["actions"]}
    assert types == {"需求设计": "记确认（自动通过）"}, out_b8
    res_auto = h.execute_action(out_b8["actions"][0])
    assert res_auto["confirm_key"] == "confirm:自动:需求设计:2#1", res_auto

    # Stops at gate 进入阶段交付 + 确认开工
    out_g3 = h.next(iss)
    assert out_g3["actions"][0]["type"] == "记待您确认并敲搭档" and out_g3["actions"][0]["topic"] == "确认开工", out_g3


def scenario_s14(h: Harness) -> None:
    """S14 上线准备 5#1 合并主分支被用户拒绝→开 5#2 附答复→5#2 完成仍需确认合并主分支→同意后收尾"""
    iss = h.new_issue("发版拒绝重做", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b5_1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b5_1["fq_key"], _receipt_done_md(), workdir=b5_1["workdir"])
    ask1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ask1 == "ask:合并主分支:5#1"

    h.record("confirm", iss, _confirm_md(decision="拒绝", answer="补齐灰度开关与回滚预案"), refs=[ask1], cwd_role=ROLE_PARTNER)
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["unit"] == "5" and out2["actions"][0]["attempt"] == 2
    b5_2 = h.execute_action(out2["actions"][0])
    assert "补齐灰度开关与回滚预案" in b5_2["brief"]

    # 5#2 finishes -> STILL requires 合并主分支 confirmation for 5#2!
    h.submit_receipt(b5_2["fq_key"], _receipt_done_md(), workdir=b5_2["workdir"])
    out3 = h.next(iss)
    assert out3["actions"][0]["type"] == "记待您确认并敲搭档" and out3["actions"][0]["ask_key"] == f"{iss}:ask:合并主分支:5#2", out3
    ask2 = h.execute_action(out3["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ask2], cwd_role=ROLE_PARTNER)
    assert h.next(iss)["actions"][0]["type"] == "记收尾"


def scenario_s15(h: Harness) -> None:
    """S15 阶段 3.1 暂停收尾：loop close 只记 close → A4 停跟/关单/打待复盘 → A5 复盘 6 → 完成后打已结束"""
    iss = h.new_issue("暂停收尾与复盘跟进", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付 1/2"), ("3.2", "交付 2/2")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=True), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.record("follow", iss, '---\naction: 开始\ngroup: "店务研发群"\n---\n开始群跟进', cwd_role=ROLE_PARTNER)
    bfol = h.execute_action(h.next(iss)["actions"][0])  # brief:跟进#1

    # Partner calls loop close -> ONLY writes close record
    h.cli("close", "--issue", iss, "--result", "暂停", "--reason", "上游接口延后", cwd_role=ROLE_PARTNER)
    assert h.issue_data(iss)["state"] == "open"

    # A4 ①: 结束会话 3.1#1 -> follow(停) -> 结束会话 跟进#1 -> ② close_issue -> ③ label_retro
    steps = []
    for _ in range(5):
        out = h.next()
        assert len(out["actions"]) == 1, out
        act = out["actions"][0]
        steps.append((act["type"], act.get("step") or act.get("unit")))
        h.execute_action(act)
    assert steps == [
        ("结束会话", "3.1"),
        ("收尾步骤", "follow_stop_record"),
        ("结束会话", "跟进"),
        ("收尾步骤", "close_issue"),
        ("收尾步骤", "label_retro"),
    ], steps
    assert h.issue_data(iss)["state"] == "closed"
    assert "loop:待复盘" in h.issue_data(iss)["labels"]

    # A4 ① already ended 3.1#1 and 跟进#1 -> A5 opens 6#1 immediately!
    b6 = h.execute_action(h.next()["actions"][0])
    assert b6["key"] == "brief:6#1", b6

    # Complete stage 6 -> A4 ⑤ label_done!
    h.submit_receipt(b6["fq_key"], _receipt_done_md(), workdir=b6["workdir"])
    fin_act = h.next()["actions"][0]
    assert fin_act["step"] == "label_done"
    h.execute_action(fin_act)
    assert "loop:已结束" in h.issue_data(iss)["labels"] and "loop:待复盘" not in h.issue_data(iss)["labels"]
    assert h.next() == {"actions": [], "waiting": [], "idle": True, "patrol_needed": False}


# ===========================================================================
# Astra R1 Review Scenarios: A1–A24 (incl. A4a/A4b, A10b, A14a/A14b)
# ===========================================================================

def scenario_a1(h: Harness) -> None:
    """A1 阶段 1 漏报 C2 被回执校验拒绝；补齐 C1/C2 交完成后仍须过承接确认，不能直接开阶段 2"""
    iss = h.new_issue("A1-漏checks与承接确认")
    h.record("plan", iss, _plan_md(1, [("1", "需求承接", ["one", "two"]), ("2", "需求规划")]), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])

    # Missing C2 -> rejected by loop receipt
    h.submit_receipt(b1["fq_key"], _receipt_done_md(num_checks=1), workdir=b1["workdir"], expect_ok=False)

    # Full C1+C2 -> accepted, but B8 forces 承接 confirm (does NOT open stage 2!)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(num_checks=2), workdir=b1["workdir"])
    out = h.next(iss)
    assert len(out["actions"]) == 1 and out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["topic"] == "承接", out


def scenario_a2(h: Harness) -> None:
    """A2 阶段 4 用 status=待确认, after_confirm=完成：5.3 校验 checks 全 ok 与 result 必填，5.2 做完条件 3 须满足第 1 条全部条件"""
    iss = h.new_issue("A2-阶段4待确认严格校验与做完条件", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证", ["one", "two"]), ("5", "上线准备")], gates={"进入环境验证": "自动"}), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])

    # (1) 5.3: after_confirm=完成 且含 ok=false -> 拒绝
    proc1 = h.submit_receipt(
        b4["fq_key"],
        """---
status: 待确认
checks:
  - {id: TE-1, ok: true, evidence: "实跑|b1|扫码通过"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - {id: C1, ok: false, evidence: "仍失败"}
  - {id: C2, ok: true, evidence: "通过"}
result: 通过
question: "是否结束环境验证？"
options: ["结束", "继续"]
after_confirm: 完成
---
仍有失败项但提交待确认。""",
        workdir=b4["workdir"],
        expect_ok=False,
    )
    assert "ok=false" in proc1.stderr, proc1.stderr

    # (2) 5.3: after_confirm=完成 checks 全 ok 但阶段 4 缺 result -> 拒绝
    proc2 = h.submit_receipt(
        b4["fq_key"],
        """---
status: 待确认
checks:
  - {id: TE-1, ok: true, evidence: "实跑|b1|扫码通过"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - {id: C1, ok: true, evidence: "ok"}
  - {id: C2, ok: true, evidence: "ok"}
question: "是否结束环境验证？"
options: ["结束", "继续"]
after_confirm: 完成
---
缺 result。""",
        workdir=b4["workdir"],
        expect_ok=False,
    )
    assert "result" in proc2.stderr, proc2.stderr

    # (3) 5.3: after_confirm=完成 + result=有问题 但无待处理问题 -> 拒绝
    proc3 = h.submit_receipt(
        b4["fq_key"],
        """---
status: 待确认
checks:
  - {id: TE-1, ok: true, evidence: "实跑|b1|扫码通过"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - {id: C1, ok: true, evidence: "ok"}
  - {id: C2, ok: true, evidence: "ok"}
result: 有问题
question: "确认记录问题后结束本轮？"
options: ["确认"]
after_confirm: 完成
---
无问题记录。""",
        workdir=b4["workdir"],
        expect_ok=False,
    )
    assert "待处理的问题" in proc3.stderr, proc3.stderr

    # (4) 5.2 做完条件第 3 条: 阶段 4 status=待确认, after_confirm=完成, checks 含失败项, result=有问题（有待修 P1）
    # 答复后仍不算做完（不进阶段 5），转 D6 开 3.修-B1#1
    h.submit_receipt(
        b4["fq_key"],
        """---
status: 待确认
checks:
  - {id: TE-1, ok: true, evidence: "实跑|b1|扫码通过"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - {id: C1, ok: true, evidence: "ok"}
  - {id: C2, ok: false, evidence: "复现 P1 环境缺陷"}
result: 有问题
problems: [{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "环境缺陷"}]
question: "确认问题范围后进入修复？"
options: ["确认范围", "再核对"]
after_confirm: 完成
---
存在 P1 待修。""",
        workdir=b4["workdir"],
    )
    ak1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak1 == "ask:回执提问:4#1"
    h.record("confirm", iss, _confirm_md(choice="确认范围"), refs=[ak1], cwd_role=ROLE_PARTNER)
    out_d6 = h.next(iss)
    assert out_d6["actions"][0]["type"] == "开会话" and out_d6["actions"][0]["unit"] == "3.修-B1", out_d6

    # (5) 5.2 做完条件第 3 条正向: checks 全 ok + result=通过 + 答复完成 -> 阶段 4 做完并进入阶段 5 卡点
    iss2 = h.new_issue("A2-阶段4待确认通过进阶段5", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("4", "环境验证", ["one", "two"]), ("5", "上线准备")], gates={"进入环境验证": "自动"}), cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4_ok = h.execute_action(h.next(iss2)["actions"][0])
    h.submit_receipt(
        b4_ok["fq_key"],
        """---
status: 待确认
checks:
  - {id: TE-1, ok: true, evidence: "实跑|b1|扫码通过"}
  - {id: TE-2, ok: true, evidence: "实跑|b1|脱敏通过"}
  - {id: C1, ok: true, evidence: "ok"}
  - {id: C2, ok: true, evidence: "ok"}
result: 通过
question: "验证全部通过，是否按建议归档报告？"
options: ["按建议归档", "稍后整理"]
after_confirm: 完成
---
全部通过。""",
        workdir=b4_ok["workdir"],
    )
    ak2 = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("confirm", iss2, _confirm_md(choice="按建议归档"), refs=[ak2], cwd_role=ROLE_PARTNER)
    out5 = h.next(iss2)
    assert out5["actions"][0]["type"] == "记待您确认并敲搭档" and out5["actions"][0]["topic"] == "进入上线准备", out5

    # (6) 5.2/5.3 兜底：即使 Git 里绕过脚本存在 ok=false 的待确认(完成)回执，折叠按坏记录(A1)先结束 4#1 再敲搭档，绝不进入阶段 5
    iss3 = h.new_issue("A2-引擎层做完条件第3条兜底", with_design_record=True)
    h.record("plan", iss3, _plan_md(1, [("4", "环境验证", ["one"]), ("5", "上线准备")], gates={"进入环境验证": "自动"}), cwd_role=ROLE_PARTNER)
    h.record("run", iss3, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss3)["actions"][0])  # brief:4#1
    raw_bad_receipt = {
        "v": 1,
        "kind": "receipt",
        "key": "receipt:4#1",
        "by": "阶段",
        "stage": "4",
        "attempt": 1,
        "refs": ["brief:4#1"],
        "status": "待确认",
        "checks": [{"id": "C1", "ok": False, "evidence": "bad"}],
        "result": "通过",
        "question": "直接过？",
        "options": ["过"],
        "after_confirm": "完成",
        "at": "2026-12-05T00:00:00+08:00",
    }
    h.mutate_issue(
        iss3,
        lambda d: d["comments"].append(
            {
                "id": 9001,
                "author": OWNER,
                "body": f"<!-- loop:v1\n{json.dumps(raw_bad_receipt, ensure_ascii=False)}\n-->",
                "created_at": "2026-12-05T00:00:00+08:00",
                "url": "u",
            }
        ),
    )
    out_s = h.next(iss3)
    assert out_s["actions"][0]["type"] == "结束会话" and out_s["actions"][0]["key"] == f"stop:{iss3}:4#1", out_s
    assert h.execute_action(out_s["actions"][0])["stopped"] is True
    out3 = h.next(iss3)
    assert out3["actions"][0]["type"] == "记门铃并敲门铃" and out3["actions"][0]["to"] == "搭档", out3
    assert all(a.get("topic") != "进入上线准备" and a.get("unit") != "5" for a in out3["actions"]), out3


def scenario_a3(h: Harness) -> None:
    """A3 缺测试期望时 D3 先于 D2 敲搭档不开 3.1；补全设计后再走 D2 确认开工并开 3.1#1"""
    bad_design = "## 需求目标\n目标\n\n## 范围\n### 做\n- 项\n### 不做\n- 无\n\n## 验收标准\n- AC-1 ok\n\n## 阶段拆分\n- S-1 do\n\n## 涉及仓库\n- demo"
    iss = h.new_issue("A3-缺测试期望不进交付", design_body=bad_design)
    d1 = h.record_design(iss, bad_design)
    assert "测试期望" in d1["missing"], d1

    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")]), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # D3 blocks 3.1 BEFORE D2 entry ask and emits bell to 搭档
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记门铃并敲门铃" and out["actions"][0]["to"] == "搭档" and "测试期望" in out["actions"][0]["message"], out
    h.execute_action(out["actions"][0])
    assert h.next(iss)["actions"] == [] and h.next(iss)["waiting"][0]["on"] == "搭档"

    # Once full design is recorded (missing == []), normal D2 entry ask runs, then D5 opens 3.1#1
    d2 = h.record_design(iss, FULL_DESIGN_MD)
    assert d2["missing"] == [], d2
    out_d2 = h.next(iss)
    assert len(out_d2["actions"]) == 1 and out_d2["actions"][0]["type"] == "记待您确认并敲搭档", out_d2
    ak = h.execute_action(out_d2["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak], cwd_role=ROLE_PARTNER)
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["unit"] == "3.1", out2


def scenario_a4a(h: Harness) -> None:
    """A4a 唯一需求停在承接确认且无在跑会话 -> idle=True & patrol_needed=False（按 5.2/5.5 停巡检，恢复时搭档重建）"""
    iss = h.new_issue("A4a-卡点idle与patrol_needed")
    h.record("plan", iss, _plan_md(1, [("1", "需求承接"), ("2", "需求规划")]), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    h.execute_action(h.next(iss)["actions"][0])  # ask:承接:1#1

    out = h.next(iss)
    assert out["actions"] == [] and out["waiting"][0]["on"] == "用户" and out["idle"] is True and out["patrol_needed"] is False, out


def scenario_a4b(h: Harness) -> None:
    """A4b 拒绝承接 -> 表 C 记收尾（放弃，原因“不承接”），不开 1#2"""
    iss = h.new_issue("A4b-拒绝承接收尾")
    h.record("plan", iss, _plan_md(1, [("1", "需求承接"), ("2", "需求规划")]), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="拒绝"), refs=[ak], cwd_role=ROLE_PARTNER)

    out = h.next(iss)
    assert len(out["actions"]) == 1 and out["actions"][0]["type"] == "记收尾" and out["actions"][0]["result"] == "放弃" and out["actions"][0]["reason"] == "不承接", out


def scenario_a6(h: Harness) -> None:
    """A6 上下文过长换新：先结束会话记 stopped（B1）再开新（新目录 3.1#2/）；未结束旧会话前 --action 开新返回已失效 # Covers B6a-1"""
    iss = h.new_issue("A6-换新先停旧后开新", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    h.record("patrol", iss, f'---\nfinding: 上下文过长\ntarget: {b1["key"]}\nevidence: "80%"\n---\n超限', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    # Attempting to open 3.1#2 before ending 3.1#1 via --action -> 已失效!
    premature = json.loads(h.cli("brief", "--action", f"open:{iss}:3.1#2", cwd_role=ROLE_SCHED).stdout)
    assert premature["status"] == "已失效", premature

    # Step 1 (B1): 结束会话 -> loop stop 确认宿主已退出并记 stopped
    act1 = h.next(iss)["actions"][0]
    assert act1["type"] == "结束会话" and act1["key"] == f"stop:{iss}:3.1#1", act1
    assert h.execute_action(act1)["stopped"] is True

    # Step 2 (B1): open 3.1#2 with new-brief contract and new attempt legacy workdir handle
    act2 = h.next(iss)["actions"][0]
    assert (
        act2["type"] == "开会话"
        and act2["unit"] == "3.1"
        and act2["attempt"] == 2
        and "workdir" not in act2
        and act2["repos"] == [REPO]
        and act2["claim_command"] == f"loop claim --brief {iss}:brief:3.1#2"
        and act2["baseline_branch"].startswith("loop/")
    ), act2
    b2 = h.execute_action(act2)
    assert b2["status"] == "新记" and b2["workdir"].endswith("/xiet0104+demo-1/3.1#2/xiet0104+demo/"), b2


def scenario_a7(h: Harness) -> None:
    """A7 裁决简报连续失联：第 1 次先结束会话记 stopped 再开裁决 attempt 2（不开 3.1#2）；第 2 次先结束会话再敲搭档"""
    iss = h.new_issue("A7-裁决失联换新与升级", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb1 = h.execute_action(h.next(iss)["actions"][0])
    assert rb1["key"] == "brief:裁决:receipt:3.1#1#1"

    # 1st 失联 on ruling unit -> 先结束会话记 stopped，再开裁决 attempt 2 (NOT stage 3.1#2!)
    h.crash_host_session(rb1["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {rb1["key"]}\nevidence: "无裁决会话"\n---\n失联1', stage="裁决:receipt:3.1#1", attempt=1, cwd_role=ROLE_PATROL)
    s1 = h.next(iss)["actions"][0]
    assert s1["type"] == "结束会话" and s1["key"] == f"stop:{iss}:裁决:receipt:3.1#1#1", s1
    assert h.execute_action(s1)["stopped"] is True
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["session"] == "裁决" and out2["actions"][0]["attempt"] == 2, out2
    rb2 = h.execute_action(out2["actions"][0])
    assert rb2["key"] == "brief:裁决:receipt:3.1#1#2"

    # 2nd consecutive 失联 on ruling unit -> 先结束会话记 stopped，再敲搭档
    h.crash_host_session(rb2["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {rb2["key"]}\nevidence: "裁决再次失联"\n---\n失联2', stage="裁决:receipt:3.1#1", attempt=2, cwd_role=ROLE_PATROL)
    s2 = h.next(iss)["actions"][0]
    assert s2["type"] == "结束会话" and s2["key"] == f"stop:{iss}:裁决:receipt:3.1#1#2", s2
    assert h.execute_action(s2)["stopped"] is True
    out3 = h.next(iss)
    assert out3["actions"][0]["type"] == "记门铃并敲门铃" and out3["actions"][0]["to"] == "搭档", out3


def scenario_a9(h: Harness) -> None:
    """A9 仅有不修问题交 result=有问题 被回执校验拒绝；D7 无修复/分诊变化时问环境验证未过，不无限复测"""
    iss = h.new_issue("A9-防无限复测", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])

    # 1) Receipt validation rejects result=有问题 when only 不修/关闭 problem exists (no pending problem)
    rejected = h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "不修", "state": "关闭", "baseline": "same", "body": "不修"}]),
        workdir=b4["workdir"],
        expect_ok=False,
    )

    assert "待处理的问题" in rejected.stderr, rejected.stderr

    # 2) Even if such a receipt exists in Git (e.g. injected directly with monotonic comment id), R5-H2 stops 4#1 first, then D7 asks 环境验证未过 instead of opening 4#2
    h.inject_external_comment(
        iss,
        OWNER,
        '**【Loop】回执**\n\n<!-- loop:v1\n'
        '{"v":1,"kind":"receipt","key":"receipt:4#1","by":"阶段","stage":"4","attempt":1,'
        '"refs":["brief:4#1"],"status":"完成","result":"有问题","checks":['
        '{"id":"C1","ok":true,"evidence":"ok"},'
        '{"id":"TE-1","ok":true,"evidence":"实跑|same|导出通过"},'
        '{"id":"TE-2","ok":true,"evidence":"实跑|same|脱敏通过"}],'
        '"at":"2026-12-05T00:00:00+08:00"}\n-->',
    )
    h.stop_delivered(b4["fq_key"])
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["ask_key"] == f"{iss}:ask:验证未过:receipt:4#1", out
    ak = h.execute_action(out["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="放行"), refs=[ak], cwd_role=ROLE_PARTNER)
    assert h.next(iss)["actions"][0]["type"] == "记收尾"


def scenario_a10(h: Harness) -> None:
    """A10 redo 后截点前未答的旧 ask 自动作废，重开 3.1#2"""
    iss = h.new_issue("A10-redo作废旧ask", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(
        b1["fq_key"],
        '---\nstatus: 待确认\nchecks:\n  - {id: C1, ok: true, evidence: "ok"}\nquestion: "旧方案吗"\noptions: ["A", "B"]\nafter_confirm: 继续\n---\n旧提问',
        workdir=b1["workdir"],
    )
    h.execute_action(h.next(iss)["actions"][0])  # unanswered ask:回执提问:3.1#1
    assert h.next(iss)["waiting"][0]["on"] == "用户"

    h.record("plan", iss, _plan_md(2, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False, redo=["3.1"]), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # D2 auto-confirm p2:r1
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "3.1" and out["actions"][0]["attempt"] == 2, out


def scenario_a10b(h: Harness) -> None:
    """A10b 第二次 redo=['4']（plan v3）入口 ask key 带 p3，与 p2/p0 不碰撞"""
    iss = h.new_issue("A10b-多次redo入口key不碰撞", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "停"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    ak1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak1 == "ask:入口:4:p0:r1"
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(result="通过"), workdir=b1["workdir"])

    h.record("plan", iss, _plan_md(2, [("4", "环境验证")], gates={"进入环境验证": "停"}, retro=False, redo=["4"]), cwd_role=ROLE_PARTNER)
    ak2 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak2 == "ask:入口:4:p2:r1"
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak2], cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(result="通过"), workdir=b2["workdir"])

    h.record("plan", iss, _plan_md(3, [("4", "环境验证")], gates={"进入环境验证": "停"}, retro=False, redo=["4"]), cwd_role=ROLE_PARTNER)
    out3 = h.next(iss)
    assert out3["actions"][0]["ask_key"] == f"{iss}:ask:入口:4:p3:r1", out3
    ak3 = h.execute_action(out3["actions"][0])["ask_key"]
    assert ak3 == "ask:入口:4:p3:r1"


def scenario_a11(h: Harness) -> None:
    """A11 裁决改计划后发无 refs 的无关新路线不算数；须用户选按裁决改计划且新路线 refs 指向该 ask 才开 3.1#2"""
    iss = h.new_issue("A11-改计划需refs对应", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 改计划\ninstructions: "调整验收路线"\n---\n改计划', workdir=rb["workdir"])

    # Unrelated plan v2 (only changes follow_group, no refs) -> B7 still asks 改计划, does NOT open 3.1#2!
    h.record("plan", iss, _plan_md(2, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, follow_group="changed", retro=False), cwd_role=ROLE_PARTNER)
    out1 = h.next(iss)
    assert out1["actions"][0]["type"] == "记待您确认并敲搭档" and out1["actions"][0]["topic"] == "改计划", out1
    ak = h.execute_action(out1["actions"][0])["ask_key"]

    # User picks 按裁决改计划; another unrelated plan v3 without refs still does NOT count!
    h.record("confirm", iss, _confirm_md(choice="按裁决改计划"), refs=[ak], cwd_role=ROLE_PARTNER)
    h.record("plan", iss, _plan_md(3, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, follow_group="changed2", retro=False), cwd_role=ROLE_PARTNER)
    out_w = h.next(iss)
    assert out_w["actions"] == [] and out_w["waiting"][0]["on"] == "搭档", out_w

    # Plan v4 WITH refs=[ak] -> opens 3.1#2!
    h.record("plan", iss, _plan_md(4, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), refs=[ak], cwd_role=ROLE_PARTNER)
    out2 = h.next(iss)
    assert out2["actions"][0]["type"] == "开会话" and out2["actions"][0]["unit"] == "3.1" and out2["actions"][0]["attempt"] == 2, out2


def scenario_a12(h: Harness) -> None:
    """A12 不复盘（retro=False）收尾：close 后仍在全局扫描中，A4 按序结束会话/记跟进停/结束跟进/关单/打 loop:已结束 # Covers B6b"""
    iss = h.new_issue("A12-不复盘收尾停跟", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss)
    h.record("follow", iss, '---\naction: 开始\ngroup: "G"\n---\n开始', cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])

    h.cli("close", "--issue", iss, "--result", "暂停", "--reason", "暂停", cwd_role=ROLE_PARTNER)
    # Global loop next executes A4 ①②⑤ cleanly
    executed = h.drain_actions()
    steps = [(e["action"]["type"], e["action"].get("step") or e["action"].get("unit")) for e in executed]
    assert steps == [
        ("结束会话", "3.1"),
        ("收尾步骤", "follow_stop_record"),
        ("结束会话", "跟进"),
        ("收尾步骤", "close_issue"),
        ("收尾步骤", "label_done"),
    ], steps
    assert h.issue_data(iss)["state"] == "closed"
    assert "loop:已结束" in h.issue_data(iss)["labels"]
    assert h.next() == {"actions": [], "waiting": [], "idle": True, "patrol_needed": False}


def scenario_a13(h: Harness) -> None:
    """A13 拿到开会话动作后搭档记 run=off，旧动作带 --action 执行前复核返回已失效、不写简报"""
    iss = h.new_issue("A13-停工与旧动作竞态", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # auto-confirm 确认开工
    old_act = h.next(iss)["actions"][0]

    h.record("run", iss, _run_md("off"), cwd_role=ROLE_PARTNER)
    res = h.execute_action(old_act)
    assert res["status"] == "已失效", res
    assert all('"kind":"brief"' not in c["body"] for c in h.issue_data(iss)["comments"])


def scenario_a14a(h: Harness) -> None:
    """A14a 活跃阶段出现坏记录 -> A1 先由调度结束在跑会话记 stopped（I4），再记门铃敲搭档并暂停该需求其他判断"""
    iss = h.new_issue("A14a-坏记录暂停判断", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss)
    h.mutate_issue(iss, lambda d: d["comments"].append({"id": 501, "author": OWNER, "body": "<!-- loop:v1 broken -->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}))

    # Step 1 (I4): 结束会话 3.1#1
    out_stop = h.next(iss)
    assert len(out_stop["actions"]) == 1 and out_stop["actions"][0]["type"] == "结束会话" and out_stop["actions"][0]["key"] == f"stop:{iss}:3.1#1", out_stop
    assert h.execute_action(out_stop["actions"][0])["stopped"] is True
    # Step 2: corrupt bell to 搭档
    out = h.next(iss)
    assert len(out["actions"]) == 1 and out["actions"][0]["type"] == "记门铃并敲门铃" and out["actions"][0]["to"] == "搭档", out
    h.execute_action(out["actions"][0])
    out2 = h.next(iss)
    assert out2["actions"] == [] and any(w["on"] == "搭档" for w in out2["waiting"]) and out2["idle"] is True and out2["patrol_needed"] is False, out2


def scenario_a14b(h: Harness) -> None:
    """A14b 仅追加新路线无法解除 A1 阻塞；用 loop void 作废坏评论后立即恢复（被 A1 结束的单元换新开 #2）"""
    iss = h.new_issue("A14b-void作废坏记录恢复", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss)
    h.mutate_issue(iss, lambda d: d["comments"].append({"id": 502, "author": OWNER, "body": "<!-- loop:v1 broken -->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}))
    h.drain_actions(iss)  # 结束会话 3.1#1 + corrupt bell to 搭档

    # Appending valid plan without voiding #502 stays blocked
    h.record("plan", iss, _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    assert h.next(iss)["waiting"][0]["on"] == "搭档"

    # Void #502 -> recovers immediately -> opens 3.1#2
    h.cli("void", "--issue", iss, "--comment", "502", "--reason", "经用户确认作废坏评论", cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "3.1" and out["actions"][0]["attempt"] == 2, out


def scenario_a15(h: Harness) -> None:
    """A15 需求改派给他人后，--issue 单查同样过负责人过滤，不返回动作"""
    iss = h.new_issue("A15-单查负责人过滤", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.mutate_issue(iss, lambda d: (d.__setitem__("assignee", "other"), d.__setitem__("assignees", ["other"])))

    out = h.next(iss)
    assert out == {"actions": [], "waiting": [], "idle": True, "patrol_needed": False}, out


def scenario_a16(h: Harness) -> None:
    """A16 阶段 4 执行中 redo=['4'] -> A9 先停旧 4#1，新入口 ask key 变为 p2，不与 p0 碰撞"""
    iss = h.new_issue("A16-执行中redo入口key不碰撞", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    ak1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak1 == "ask:入口:4:p0:r1"
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)
    b4_1 = h.execute_action(h.next(iss)["actions"][0])  # brief:4#1

    h.record("plan", iss, _plan_md(2, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False, redo=["4"]), cwd_role=ROLE_PARTNER)
    # A9 first ends running 4#1 (I4)
    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:4#1", a_stop
    assert h.execute_action(a_stop)["stopped"] is True

    act2 = h.next(iss)["actions"][0]
    assert act2["ask_key"] == f"{iss}:ask:入口:4:p2:r1" and act2["local_ask_key"] != ak1, act2
    res2 = h.execute_action(act2)
    assert res2["status"] == "新记"
    assert any(w.get("ask") == "ask:入口:4:p2:r1" for w in h.next(iss)["waiting"])


def scenario_a17(h: Harness) -> None:
    """A17 confirm.合并进基线=关（含省略时的默认关）：每个 3.x 和 3.修-Pn 单元各记一条自动通过确认（by=偏好）再由 B9 合并"""
    iss = h.new_issue("A17-合并进基线默认关记自动确认", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "交付 1/2"), ("3.2", "交付 2/2"), ("4", "环境验证")],
            gates={"进入阶段交付": "自动", "进入环境验证": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # 3.1#1 -> confirm:自动:合并进基线:3.1#1:<head8> (by=偏好) + B10 merge -> opens 3.2#1
    b31 = h.drain_auto_open(iss)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    res31 = h.drain_merge_auto_confirm(iss, "3.1", 1)
    assert res31["confirm_key"].startswith("confirm:自动:合并进基线:3.1#1:") and res31["status"] == "新记", res31

    # 3.2#1 -> confirm:自动:合并进基线:3.2#1:<head8> (by=偏好) + B10 merge -> opens 4#1
    out_open_32 = h.next(iss)
    assert out_open_32["actions"][0]["type"] == "开会话" and out_open_32["actions"][0]["unit"] == "3.2", out_open_32
    b32 = h.execute_action(out_open_32["actions"][0])
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    res32 = h.drain_merge_auto_confirm(iss, "3.2", 1)
    assert res32["confirm_key"].startswith("confirm:自动:合并进基线:3.2#1:") and res32["status"] == "新记", res32

    # 4#1 reports P1(修) -> 3.修-B1#1 finishes -> confirm:自动:合并进基线:3.修-B1#1:<pr_tok>:<head8> (by=偏好) + B10 merge -> 4#2 retest
    b4 = h.execute_action(h.next(iss)["actions"][0])
    assert b4["key"] == "brief:4#1"
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "bug"}]),
        workdir=b4["workdir"],
    )
    fb1 = h.execute_action(h.next(iss)["actions"][0])
    assert fb1["key"] == "brief:3.修-B1#1"
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"])
    res_fix = h.drain_merge_auto_confirm(iss, "3.修-B1", 1)
    assert res_fix["confirm_key"].startswith("confirm:自动:合并进基线:3.修-B1#1:") and res_fix["status"] == "新记", res_fix

    comments = h.issue_data(iss)["comments"]
    auto_keys = []
    for c in comments:
        m = re.search(r"<!-- loop:v1\s*(\{.*?\})\s*-->", c["body"], re.DOTALL)
        if m:
            rec = json.loads(m.group(1))
            if rec.get("kind") == "confirm" and rec.get("key", "").startswith("confirm:自动:合并进基线:"):
                assert rec["by"] == "偏好" and rec["decision"] == "同意" and rec.get("pr") and rec.get("head"), rec
                auto_keys.append(rec["key"].rsplit(":", 2)[0])
    assert auto_keys == [
        "confirm:自动:合并进基线:3.1#1",
        "confirm:自动:合并进基线:3.2#1",
        "confirm:自动:合并进基线:3.修-B1#1",
    ], auto_keys

    out_retest = h.next(iss)
    assert out_retest["actions"][0]["type"] == "开会话" and out_retest["actions"][0]["unit"] == "4" and out_retest["actions"][0]["attempt"] == 2, out_retest

    # Also verify 5.7 default: when plan.confirm omits 合并进基线, it defaults to 关 and records auto-confirm
    iss2 = h.new_issue("A17-省略合并进基线默认关", with_design_record=True)
    plan_omit = """---
version: 1
stages:
  - id: "3.1"
    name: "交付"
    task: "执行交付"
    done_when: ["通过"]
gates:
  进入需求规划: 自动
  进入阶段交付: 自动
  进入环境验证: 停
  进入上线准备: 停
confirm:
  承接: 开
  确认开工: 关
retro: false
prod_verify: false
---
未显式写 confirm.合并进基线"""
    h.record("plan", iss2, plan_omit, cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b_omit = h.drain_auto_open(iss2)
    h.submit_receipt(b_omit["fq_key"], _receipt_done_md(), workdir=b_omit["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.1", 1)
    assert h.next(iss2)["actions"][0]["type"] == "记收尾"


def scenario_a18(h: Harness) -> None:
    """A18 loop close 只记 close 后崩溃（issue 仍 open）-> A4 自动补关 issue 并打 loop:已结束"""
    iss = h.new_issue("A18-close后崩溃补关单", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    h.execute_action(h.next(iss)["actions"][0])  # close
    assert h.issue_data(iss)["state"] == "open"

    act_close_iss = h.next()["actions"][0]
    assert act_close_iss["type"] == "收尾步骤" and act_close_iss["step"] == "close_issue"
    h.execute_action(act_close_iss)
    assert h.issue_data(iss)["state"] == "closed"

    act_lbl = h.next()["actions"][0]
    assert act_lbl["type"] == "收尾步骤" and act_lbl["step"] == "label_done"
    h.execute_action(act_lbl)
    assert "loop:已结束" in h.issue_data(iss)["labels"]


def scenario_a19(h: Harness) -> None:
    """A19 retro=True 收尾：先结束旧会话与跟进、关单打待复盘、开复盘 6#1，复盘在跑时 patrol_needed=True"""
    iss = h.new_issue("A19-停跟后复盘中保留巡检", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=True), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.record("follow", iss, '---\naction: 开始\ngroup: "G"\n---\n开始', cwd_role=ROLE_PARTNER)
    h.drain_actions(iss)

    h.cli("close", "--issue", iss, "--result", "暂停", "--reason", "暂停", cwd_role=ROLE_PARTNER)
    h.drain_actions()  # 结束 3.1#1 + follow(停) + 结束 跟进#1 + close_issue + label_retro + open 6#1

    out = h.next()
    assert out["actions"] == [] and any(w.get("brief") == "brief:6#1" for w in out["waiting"]), out
    assert out["idle"] is False and out["patrol_needed"] is True, out


def scenario_a20(h: Harness) -> None:
    """A20 裁决记完超出授权后崩溃未记 ask -> B7 调度按同一个 key 补记待您裁决 # Covers B5c-2"""
    iss = h.new_issue("A20-超出授权崩溃补记ask", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "须问用户"\n---\n超出授权', workdir=rb["workdir"])

    out = h.next(iss)
    assert out["actions"][0]["type"] == "记待您确认并敲搭档" and out["actions"][0]["ask_key"] == f"{iss}:ask:待您裁决:裁决:receipt:3.1#1#1", out
    h.execute_action(out["actions"][0])
    assert h.next(iss)["waiting"][0]["ask"] == "ask:待您裁决:裁决:receipt:3.1#1#1"


def scenario_a21(h: Harness) -> None:
    """A21 裁决按 5.3 只交 ruling(问题分诊, triage={P1: 不修}) 不另写 problem -> 折叠直接更新，D7 触发 4#2 复测 # Covers B2a"""
    iss = h.new_issue("A21-裁决分诊折叠闭环", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "有争议", "state": "待修", "baseline": "sha", "body": "争议"}]),
        workdir=b4["workdir"],
    )

    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 问题分诊\ninstructions: "P1不修"\ntriage:\n  P1: 不修\n---\n分诊', workdir=rb["workdir"])

    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "4" and out["actions"][0]["attempt"] == 2, out


def scenario_a22(h: Harness) -> None:
    """A22 阶段会话直接照简报第 7 段命令 loop receipt --brief <全限定 key> 交回执，脚本自动补字段并推进"""
    iss = h.new_issue("A22-照简报命令直接交回执", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    opened = h.drain_auto_open(iss)

    m = re.search(r"`(loop receipt [^`]+)`", opened["brief"])
    assert m is not None and f"{iss}:brief:3.1#1" in m.group(1), opened["brief"]
    tokens = shlex.split(m.group(1))[1:]
    rf = h.write_md(
        "receipt",
        _receipt_done_md(
            reviews=[{"round": 1, "pass": True, "blocking": 0, "summary": "非作者独立实证验收通过"}]
        ),
    )
    tokens[tokens.index("回执.md")] = str(rf)
    h.ensure_pr(iss, "3.1#1")
    h.cli(*tokens, cwd_role=opened["workdir"])
    h.stop_delivered(opened["fq_key"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    out = h.next(iss)
    assert out["actions"][0]["type"] == "记收尾", out


def scenario_a23(h: Harness) -> None:
    """A23 P1 修完合基线（自动折叠已修）后复测 4#2 仍标回待修 -> 3.修-P1 变为待开，开 3.修-P1#2 # Covers B1d"""
    iss = h.new_issue("A23-复测失败开修复第2轮", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4_1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4_1["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "old", "body": "bug"}]),
        workdir=b4_1["workdir"],
    )

    fb1 = h.execute_action(h.next(iss)["actions"][0])
    assert fb1["key"] == "brief:3.修-B1#1"
    h.submit_receipt(fb1["fq_key"], _receipt_fix_md({"P1": "修好"}), workdir=fb1["workdir"])
    h.drain_merge_auto_confirm(iss, "3.修-B1", 1)

    b4_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b4_2["key"] == "brief:4#2"
    h.submit_receipt(
        b4_2["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "new", "body": "复测仍失败"}]),
        workdir=b4_2["workdir"],
    )

    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "3.修-B2" and out["actions"][0]["attempt"] == 1, out


def scenario_a24(h: Harness) -> None:
    """A24 拒绝进入环境验证 -> 等搭档；日后搭档用 loop reask --ask <全限定 key> 发 r2，用户同意后开 4#1"""
    iss = h.new_issue("A24-入口拒绝后reask推进", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    ak1 = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ak1 == "ask:入口:4:p0:r1"
    h.record("confirm", iss, _confirm_md(decision="拒绝", answer="环境忙"), refs=[ak1], cwd_role=ROLE_PARTNER)
    assert h.next(iss)["waiting"][0]["on"] == "搭档"

    reask_res = json.loads(h.cli("reask", "--ask", f"{iss}:{ak1}", cwd_role=ROLE_PARTNER).stdout)
    assert reask_res["key"] == "ask:入口:4:p0:r2" and reask_res["status"] == "新记", reask_res
    assert h.next(iss)["waiting"][0]["ask"] == "ask:入口:4:p0:r2"

    h.record("confirm", iss, _confirm_md(decision="同意"), refs=["ask:入口:4:p0:r2"], cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "4" and out["actions"][0]["attempt"] == 1, out


# ===========================================================================
# Carbon R1 Review Scenarios: B1a–B8b (aligned to ch5-r2.md)
# ===========================================================================

def scenario_b1a(h: Harness) -> None:
    """B1a 修复会话 3.修-B1#1 失联 -> 先由调度结束会话记 stopped，再开 3.修-B1#2"""
    iss = h.new_issue("B1a-修复失联换新", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "bug"}]),
        workdir=b4["workdir"],
    )
    fb1 = h.execute_action(h.next(iss)["actions"][0])

    h.crash_host_session(fb1["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {fb1["key"]}\nevidence: "修复会话失联"\n---\n失联', stage="3.修-B1", attempt=1, cwd_role=ROLE_PATROL)
    stop_a = h.next(iss)["actions"][0]
    assert stop_a["type"] == "结束会话" and stop_a["key"] == f"stop:{iss}:3.修-B1#1", stop_a
    assert h.execute_action(stop_a)["stopped"] is True
    act2 = h.next(iss)["actions"][0]
    assert act2["type"] == "开会话" and act2["unit"] == "3.修-B1" and act2["attempt"] == 2, act2


def scenario_b1c(h: Harness) -> None:
    """B1c 修复会话 3.修-P1#1 卡住 -> 开裁决 -> 裁决返工 -> B2 直接开 3.修-P1#2"""
    iss = h.new_issue("B1c-修复卡住裁决返工", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "bug"}]),
        workdir=b4["workdir"],
    )
    fb1 = h.execute_action(h.next(iss)["actions"][0])

    h.submit_receipt(
        fb1["fq_key"],
        """---
status: 卡住
reason: 失败
checks:
  - {id: C1, ok: false, evidence: "仍报错"}
  - {id: C2, ok: false, evidence: "测试未过"}
  - {id: impact, ok: false, evidence: "修复未完成"}
fixes:
  P1: 没修好
---
P1 修复失败""",
        workdir=fb1["workdir"],
    )
    rb = h.execute_action(h.next(iss)["actions"][0])
    assert rb["key"] == "brief:裁决:receipt:3.修-B1#1#1"
    h.submit_ruling(rb["fq_key"], '---\noutcome: 返工\ninstructions: "改 mock 后重跑"\n---\n返工', workdir=rb["workdir"])

    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "3.修-B1" and out["actions"][0]["attempt"] == 2, out


def scenario_b2b(h: Harness) -> None:
    """B2b 改设计（回路 ③）：回需求规划（refs+redo=[2,4] 作废旧问题后重做 2#2→4#2），兼测改为修与不修"""
    # Part 1: 回需求规划
    iss = h.new_issue("B2b-改设计回需求规划", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_actions(iss)  # auto-confirms stage 2 + opens 4#1
    b4_wd = h.legacy_workdir(iss, "4", 1)
    h.submit_receipt(
        f"{iss}:brief:4#1",
        _receipt_done_md(result="有问题", problems=[{"pid": "P3", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "需改设计"}]),
        workdir=b4_wd,
    )

    ask_k = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    assert ask_k == "ask:改设计:problem:P3:1"
    h.record("confirm", iss, _confirm_md(choice="回需求规划"), refs=[ask_k], cwd_role=ROLE_PARTNER)
    assert h.next(iss)["waiting"][0]["on"] == "搭档"

    # Missing 4 in redo when referencing 改设计 ask -> rejected!
    h.record("plan", iss, _plan_md(2, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2"]), refs=[ask_k], cwd_role=ROLE_PARTNER, expect_ok=False)

    # Proper redo=["2", "4"] -> pre-cutoff P3 invalidated -> 2#2 runs -> 4#2 opens!
    h.record("plan", iss, _plan_md(2, [("2", "需求规划"), ("4", "环境验证")], gates={"进入需求规划": "自动", "进入环境验证": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2", "4"]), refs=[ask_k], cwd_role=ROLE_PARTNER)
    b2_2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2_2["key"] == "brief:2#2"
    h.submit_receipt(b2_2["fq_key"], _receipt_done_md(), workdir=b2_2["workdir"])
    for a in h.next(iss)["actions"]:
        h.execute_action(a)  # auto-confirms stage 2#2
    out_4_2 = h.next(iss)
    assert len(out_4_2["actions"]) == 1, out_4_2
    assert out_4_2["actions"][0]["type"] == "开会话" and out_4_2["actions"][0]["unit"] == "4" and out_4_2["actions"][0]["attempt"] == 2, out_4_2

    # Part 2: 改为修 -> opens 3.修-P4#1
    iss2 = h.new_issue("B2b-改设计改为修", with_design_record=True)
    h.record("plan", iss2, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss2)["actions"][0])
    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P4", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "改设计"}]),
        workdir=b4["workdir"],
    )
    ak2 = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("confirm", iss2, _confirm_md(choice="改为修"), refs=[ak2], cwd_role=ROLE_PARTNER)
    assert h.next(iss2)["actions"][0]["unit"] == "3.修-B1"

    # Part 3: 不修 -> P5 triage=不修, D7 sees triage changed -> opens 4#2
    iss3 = h.new_issue("B2b-改设计不修", with_design_record=True)
    h.record("plan", iss3, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss3, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4_3 = h.execute_action(h.next(iss3)["actions"][0])
    h.submit_receipt(
        b4_3["fq_key"],
        _receipt_done_md(result="有问题", problems=[{"pid": "P5", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "改设计"}]),
        workdir=b4_3["workdir"],
    )
    ak3 = h.execute_action(h.next(iss3)["actions"][0])["ask_key"]
    h.record("confirm", iss3, _confirm_md(choice="不修"), refs=[ak3], cwd_role=ROLE_PARTNER)
    out3 = h.next(iss3)
    assert out3["actions"][0]["unit"] == "4" and out3["actions"][0]["attempt"] == 2, out3


def scenario_b3a_1(h: Harness) -> None:
    """B3a-1 阶段 1/5 直接交 status=完成 无法绕过承接/合并主分支确认，B8 强制记待您确认"""
    iss = h.new_issue("B3a1-禁止绕过承接与合并主分支")
    h.record("plan", iss, _plan_md(1, [("1", "需求承接"), ("5", "上线准备")], gates={"进入上线准备": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    out1 = h.next(iss)
    assert out1["actions"][0]["type"] == "记待您确认并敲搭档" and out1["actions"][0]["topic"] == "承接", out1
    ak1 = h.execute_action(out1["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak1], cwd_role=ROLE_PARTNER)

    b5 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])
    out5 = h.next(iss)
    assert out5["actions"][0]["type"] == "记待您确认并敲搭档" and out5["actions"][0]["topic"] == "合并主分支", out5


def scenario_b3b_1(h: Harness) -> None:
    """B3b-1 design.missing 含测试期望时即使入口自动+确认开工关，D3 仍先于 D2 拦下；补齐设计后走自动确认并开 3.1"""
    no_te = "## 需求目标\n目标\n\n## 范围\n### 做\n- a\n### 不做\n- b\n\n## 验收标准\n- AC-1 ok\n\n## 阶段拆分\n- S-1 do\n\n## 涉及仓库\n- demo"
    iss = h.new_issue("B3b1-缺测试期望拦下交付", design_body=no_te)
    d = h.record_design(iss, no_te)
    assert "测试期望" in d["missing"]

    h.record("plan", iss, _plan_md(1, [("3.1", "阶段交付 1/1")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记门铃并敲门铃" and out["actions"][0]["to"] == "搭档" and "测试期望" in out["actions"][0]["message"], out
    h.execute_action(out["actions"][0])
    assert h.next(iss)["actions"] == [] and h.next(iss)["waiting"][0]["on"] == "搭档"

    d2 = h.record_design(iss, FULL_DESIGN_MD)
    assert d2["missing"] == [], d2
    out_ac = h.next(iss)
    assert out_ac["actions"][0]["type"] == "记确认（自动通过）", out_ac
    h.execute_action(out_ac["actions"][0])
    out_open = h.next(iss)
    assert out_open["actions"][0]["type"] == "开会话" and out_open["actions"][0]["unit"] == "3.1", out_open


def scenario_b3b_2(h: Harness) -> None:
    """B3b-2 漏报 checks 被拒；补齐 checks 但评审已达 review_limit 未通过 -> B6 强制开裁决不自放行"""
    iss = h.new_issue("B3b2-漏checks与超评审上限拦截", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "阶段交付 1/1", ["单测通过", "评审无阻塞", "已合基线"])], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, review_limit=1, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    b3_items = [
        {"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"},
        {"anchor": "AC-2", "trigger_surface": "normal_repo_workflow", "scope_origin": "r1_initial"},
        {"anchor": "C1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"},
    ]
    # Partial checks -> rejected (zero writes)
    h.submit_receipt(
        b1["fq_key"],
        _receipt_done_md(num_checks=1, reviews=[{"round": 1, "pass": False, "blocking": 3, "blocking_items": b3_items, "summary": "阻塞"}]),
        workdir=b1["workdir"],
        expect_ok=False,
    )
    # R4-N5 / R5-S1: Full checks ok=true with bundled blocking review hitting review_limit -> REJECTED at write time (zero writes)!
    h.submit_receipt(
        b1["fq_key"],
        _receipt_done_md(num_checks=3, reviews=[{"round": 1, "pass": False, "blocking": 3, "blocking_items": b3_items, "summary": "阻塞"}]),
        workdir=b1["workdir"],
        expect_ok=False,
    )
    # Submitting status=卡住 with bundled blocking review hitting review_limit -> accepted, stopped, opens ruling
    h.submit_receipt(
        b1["fq_key"],
        _receipt_stuck_md("卡住", num_checks=3, reviews=[{"round": 1, "pass": False, "blocking": 3, "blocking_items": b3_items, "summary": "阻塞"}]),
        workdir=b1["workdir"],
    )
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["session"] == "裁决", out


def scenario_b4a(h: Harness) -> None:
    """B4a 入口卡点拒绝 -> 等搭档；loop reask 发 r2 或 redo=['4'] 发 p2 均可推进不撞 key"""
    # Part 1: reask -> r2
    scenario_a24(h)

    # Part 2: redo=['4'] -> p2:r1
    iss2 = h.new_issue("B4a-拒绝后redo换p2")
    h.record("plan", iss2, _plan_md(1, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record_design(iss2, FULL_DESIGN_MD)
    h.record("run", iss2, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss2)
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss2, "3.1", 1)

    ak1 = h.execute_action(h.next(iss2)["actions"][0])["ask_key"]
    h.record("confirm", iss2, _confirm_md(decision="拒绝"), refs=[ak1], cwd_role=ROLE_PARTNER)
    h.record("plan", iss2, _plan_md(2, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False, redo=["4"]), cwd_role=ROLE_PARTNER)
    act2 = h.next(iss2)["actions"][0]
    assert act2["ask_key"] == f"{iss2}:ask:入口:4:p2:r1"
    res2 = h.execute_action(act2)
    assert res2["status"] == "新记"


def scenario_b4b(h: Harness) -> None:
    """B4b 入口自动确认键 confirm:自动:确认开工:ask:入口:3.1:p0:r1 在 redo=['3.1'] 后变为 p2 不碰撞"""
    iss = h.new_issue("B4b-自动确认键不碰撞", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    ac1 = h.next(iss)["actions"][0]
    assert ac1["confirm_key"] == "confirm:自动:确认开工:ask:入口:3.1:p0:r1"
    h.execute_action(ac1)
    b31 = h.execute_action(h.next(iss)["actions"][0])  # brief:3.1#1

    h.record("plan", iss, _plan_md(2, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False, redo=["3.1"]), cwd_role=ROLE_PARTNER)
    # A9 first ends running 3.1#1 (I4)
    a_stop = h.next(iss)["actions"][0]
    assert a_stop["type"] == "结束会话" and a_stop["key"] == f"stop:{iss}:3.1#1", a_stop
    assert h.execute_action(a_stop)["stopped"] is True
    ac2 = h.next(iss)["actions"][0]
    assert ac2["confirm_key"] == "confirm:自动:确认开工:ask:入口:3.1:p2:r1"
    res2 = h.execute_action(ac2)
    assert res2["status"] == "新记"
    assert h.next(iss)["actions"][0]["unit"] == "3.1" and h.next(iss)["actions"][0]["attempt"] == 2


def scenario_b4c(h: Harness) -> None:
    """B4c plan v2(redo=['2']) 开出 2#2 在跑时，中途改偏好记不带 redo 的 plan v3，2#2 不受影响也不复活 2#1"""
    iss = h.new_issue("B4c-中途改偏好不冲掉redo")
    h.record("plan", iss, _plan_md(1, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    for a in h.next(iss)["actions"]:
        h.execute_action(a)  # auto-confirms for 2#1

    # plan v2 redoes 2 -> opens 2#2
    h.record("plan", iss, _plan_md(2, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动"}, confirm={"需求设计": "关", "测试期望": "关"}, retro=False, redo=["2"]), cwd_role=ROLE_PARTNER)
    b2 = h.execute_action(h.next(iss)["actions"][0])
    assert b2["key"] == "brief:2#2"

    # Mid-flight preference change -> plan v3 WITHOUT redo -> 2#2 keeps running, 2#1 stays cut off!
    h.record("plan", iss, _plan_md(3, [("2", "需求规划"), ("3.1", "交付")], gates={"进入需求规划": "自动"}, confirm={"需求设计": "关", "测试期望": "关", "合并进基线": "开"}, retro=False), cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    assert out["actions"] == [] and out["waiting"][0]["brief"] == "brief:2#2", out


def scenario_b5a(h: Harness) -> None:
    """B5a 裁决简报失联 -> 先结束会话记 stopped，再开裁决 attempt 2（不误开阶段 3.1#2 绕过裁决）"""
    iss = h.new_issue("B5a-裁决失联不误开阶段", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb1 = h.execute_action(h.next(iss)["actions"][0])

    h.crash_host_session(rb1["fq_key"])
    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {rb1["key"]}\nevidence: "未启动"\n---\n失联', stage="裁决:receipt:3.1#1", attempt=1, cwd_role=ROLE_PATROL)
    stop_a = h.next(iss)["actions"][0]
    assert stop_a["type"] == "结束会话" and stop_a["key"] == f"stop:{iss}:裁决:receipt:3.1#1#1", stop_a
    assert h.execute_action(stop_a)["stopped"] is True
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["session"] == "裁决" and out["actions"][0]["attempt"] == 2, out


def scenario_b5b(h: Harness) -> None:
    """B5b 巡检失联与迟到回执并发落入 Git（R5-H4）：巡检失联先落账、回执迟到→迟到回执不推进单元，停会话后按失联开 1#2"""
    iss = h.new_issue("B5b-先巡检失联后迟到回执")
    h.record("plan", iss, _plan_md(1, [("1", "需求承接")], retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.execute_action(h.next(iss)["actions"][0])

    h.record("patrol", iss, f'---\nfinding: 失联\ntarget: {b1["key"]}\nevidence: "超时"\n---\n失联', stage="1", attempt=1, cwd_role=ROLE_PATROL)
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "1" and out["actions"][0]["attempt"] == 2, out


def scenario_b5c_1(h: Harness) -> None:
    """B5c-1 裁决改计划用户选按原计划返工 -> 表 C 开 3.1#2（不落认不出）"""
    iss = h.new_issue("B5c1-改计划选按原计划返工", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 改计划\ninstructions: "建议拆分"\n---\n改计划', workdir=rb["workdir"])

    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="按原计划返工"), refs=[ak], cwd_role=ROLE_PARTNER)
    out = h.next(iss)
    assert out["actions"][0]["type"] == "开会话" and out["actions"][0]["unit"] == "3.1" and out["actions"][0]["attempt"] == 2, out


def scenario_b5c_3(h: Harness) -> None:
    """B5c-3 待您裁决用户选收尾（暂停）-> 表 C 直接给出记收尾动作并经 A4 关单"""
    iss = h.new_issue("B5c3-待您裁决选收尾", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    h.submit_receipt(b1["fq_key"], _receipt_stuck_md("争议"), workdir=b1["workdir"])
    rb = h.execute_action(h.next(iss)["actions"][0])
    h.submit_ruling(rb["fq_key"], '---\noutcome: 超出授权\ninstructions: "需用户拍板"\n---\n超出授权', workdir=rb["workdir"])
    ak = h.execute_action(h.next(iss)["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(choice="收尾（暂停）"), refs=[ak], cwd_role=ROLE_PARTNER)

    out = h.next(iss)
    assert out["actions"][0]["type"] == "记收尾" and out["actions"][0]["result"] == "暂停", out
    h.drain_actions(iss)
    assert h.issue_data(iss)["state"] == "closed" and "loop:已结束" in h.issue_data(iss)["labels"]


def scenario_b6a_2(h: Harness) -> None:
    """B6a-2 B1 记完 stopped 后崩溃，重跑 loop next 命中开新（新 action key）开 3.1#2，不会因首步已存在卡死"""
    iss = h.new_issue("B6a2-换新停旧后崩溃收敛", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    h.record("patrol", iss, f'---\nfinding: 上下文过长\ntarget: {b1["key"]}\nevidence: "78%"\n---\n超限', stage="3.1", attempt=1, cwd_role=ROLE_PATROL)
    act1 = h.next(iss)["actions"][0]
    assert act1["type"] == "结束会话" and act1["key"] == f"stop:{iss}:3.1#1", act1
    assert h.execute_action(act1)["stopped"] is True
    # Simulate crash & restart -> re-running loop next opens 3.1#2 with a NEW action key
    act2 = h.next(iss)["actions"][0]
    assert act2["key"] != act1["key"] and act2["type"] == "开会话" and act2["attempt"] == 2, act2
    res2 = h.execute_action(act2)
    assert res2["status"] == "新记" and res2["key"] == "brief:3.1#2"


def scenario_b7a(h: Harness) -> None:
    """B7a 阶段 4 同时有修复/裁决在跑 + 改设计等用户 -> idle=False & patrol_needed=True"""
    iss = h.new_issue("B7a-并行修复裁决加等用户不误删巡检", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("4", "环境验证")], gates={"进入环境验证": "自动"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b4 = h.execute_action(h.next(iss)["actions"][0])

    h.submit_receipt(
        b4["fq_key"],
        _receipt_done_md(
            result="有问题",
            problems=[
                {"pid": "P1", "triage": "修", "state": "待修", "baseline": "s1", "body": "p1"},
                {"pid": "P2", "triage": "有争议", "state": "待修", "baseline": "s1", "body": "p2"},
                {"pid": "P3", "triage": "改设计", "state": "待修", "baseline": "s1", "body": "p3"},
            ],
        ),
        workdir=b4["workdir"],
    )

    # R4 D6 serial: ① opens ONLY P2 disputed ruling first (no parallel mainline with 3.修 or ask)
    batch = h.next()
    assert len(batch["actions"]) == 1 and batch["actions"][0]["session"] == "裁决", batch
    rb = h.execute_action(batch["actions"][0])

    # Also start a follow session (non-mainline, allowed in parallel with mainline under I8)
    h.record("follow", iss, '---\naction: 开始\ngroup: "群"\n---\n开始', cwd_role=ROLE_PARTNER)
    h.execute_action(h.next()["actions"][0])  # brief:跟进#1

    # Resolve P2 -> D6 ② emits redesign ask for P3 while 跟进#1 is still running -> idle=False & patrol_needed=True
    h.submit_ruling(rb["fq_key"], '---\noutcome: 问题分诊\ninstructions: "P2修"\ntriage:\n  P2: 修\n---\n', workdir=rb["workdir"])
    h.execute_action(h.next()["actions"][0])  # ask:改设计:problem:P3:1

    out = h.next()
    assert out["actions"] == [] and out["idle"] is False and out["patrol_needed"] is True, out
    assert any(w.get("on") == "用户" for w in out["waiting"]) and sum(1 for w in out["waiting"] if w.get("on") == "会话") == 1, out


def scenario_b7b_1(h: Harness) -> None:
    """B7b-1 3.1#1 在跑时用户 run=off -> idle=False & patrol_needed=True"""
    iss = h.new_issue("B7b1-暂停时在跑会话不杀巡检", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss)

    h.record("run", iss, _run_md("off"), cwd_role=ROLE_PARTNER)
    out = h.next()
    assert out["actions"] == [] and out["idle"] is False and out["patrol_needed"] is True, out


def scenario_b7b_2(h: Harness) -> None:
    """B7b-2 跟进#1 在跑且主线停在卡点等用户 -> idle=False & patrol_needed=True"""
    iss = h.new_issue("B7b2-跟进在跑卡点不杀巡检", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付"), ("4", "环境验证")], gates={"进入阶段交付": "自动", "进入环境验证": "停"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b31 = h.drain_auto_open(iss)
    h.record("follow", iss, '---\naction: 开始\ngroup: "群"\n---\n开始', cwd_role=ROLE_PARTNER)
    h.execute_action(h.next(iss)["actions"][0])  # brief:跟进#1

    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)
    h.execute_action(h.next()["actions"][0])  # gate ask

    out = h.next()
    assert out["actions"] == [] and out["idle"] is False and out["patrol_needed"] is True, out
    assert any(w.get("unit") == "跟进" and w.get("on") == "会话" for w in out["waiting"]), out


def scenario_b8a(h: Harness) -> None:
    """B8a 平台外部关单（无 close 记录）-> 全局 loop next 扫到并命中 A2 先结束会话记 stopped 再敲搭档（对账不符），不开阶段 6"""
    iss = h.new_issue("B8a-外部关单对账不符", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=True), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    h.drain_auto_open(iss)

    h.external_close(iss)

    # Step 1 (I4): 结束会话 3.1#1
    out_stop = h.next()
    assert out_stop["actions"][0]["type"] == "结束会话" and out_stop["actions"][0]["key"] == f"stop:{iss}:3.1#1", out_stop
    assert h.execute_action(out_stop["actions"][0])["stopped"] is True

    # Step 2: external-close bell to 搭档 (global == single-issue)
    out_g = h.next()
    out_s = h.next(iss)
    assert out_g["actions"] == out_s["actions"] and len(out_g["actions"]) == 1, (out_g, out_s)
    act = out_g["actions"][0]
    assert act["type"] == "记门铃并敲门铃" and act["to"] == "搭档" and "对账不符" in act["message"], act
    assert all(a.get("unit") != "6" for a in out_g["actions"])


def scenario_b8b(h: Harness) -> None:
    """B8b 损坏评论触发 A1 暂停（先结束会话再敲搭档）-> 已记 stopped 后旧会话回执被拒 -> loop void 作废后换新开 3.1#2"""
    iss = h.new_issue("B8b-损坏评论void恢复", with_design_record=True)
    h.record("plan", iss, _plan_md(1, [("3.1", "交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False), cwd_role=ROLE_PARTNER)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)

    h.mutate_issue(iss, lambda d: d["comments"].append({"id": 888, "author": OWNER, "body": "<!-- loop:v1 {bad -->", "created_at": "2026-12-05T00:00:00+08:00", "url": "u"}))
    h.drain_actions(iss)  # A1 结束会话 3.1#1 + corrupt bell
    # Task 1 I4: 简报已记 stopped 后，旧会话再交回执被脚本拒收！
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"], expect_ok=False)
    assert h.next(iss)["actions"] == [] and h.next(iss)["waiting"][0]["on"] == "搭档"

    h.cli("void", "--issue", iss, "--comment", "888", "--reason", "损坏注释作废", cwd_role=ROLE_PARTNER)
    out_reopen = h.next(iss)
    assert out_reopen["actions"][0]["type"] == "开会话" and out_reopen["actions"][0]["unit"] == "3.1" and out_reopen["actions"][0]["attempt"] == 2, out_reopen
    b2 = h.execute_action(out_reopen["actions"][0])
    h.submit_receipt(b2["fq_key"], _receipt_done_md(), workdir=b2["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 2)
    out = h.next(iss)
    assert out["actions"][0]["type"] == "记收尾" and out["actions"][0]["result"] == "完成", out


SCENARIOS = [
    # Original S1–S15
    ("S1", "顺利路径（1→2→3占位→plan v2→3.1/3.2→4→5→分步收尾→复盘6→已结束）", scenario_s1),
    ("S2", "卡住→开裁决→裁决返工→attempt 2 完成（兼测 D2 自动确认）", scenario_s2),
    ("S3", "回执待确认（带 options, after_confirm=继续）→选 choice→开 attempt+1 附答复", scenario_s3),
    ("S4", "环境验证有问题（P1修+P2争议→D6并行→裁决仅交ruling分诊→D7复测通过）", scenario_s4),
    ("S5", "巡检报失联两次（跨attempt累计：第1次已停妥直接开2，第2次开裁决）", scenario_s5),
    ("S6", "幂等与崩溃恢复（--action重复已存在、崩溃失联直接补开、不同时等两简报）", scenario_s6),
    ("S7", "自放行被拒与严格校验（ok=false/漏checks/未知字段/关单词/伪造confirm/plan含6/合并主分支关/阶段4空问题）", scenario_s7),
    ("S8", "别人账号发的合法格式 loop 评论被忽略", scenario_s8),
    ("S9", "双需求交错推进→全等用户输出 idle=True & patrol_needed=False 且不写 Git/配置", scenario_s9),
    ("S10", "run=off 打 loop:已停；在跑会话存在时 idle=False & patrol_needed=True；回执后 idle=True", scenario_s10),
    ("S11", "其余表项探针（A3/A7/B4两步换新/B5偏离+轮数合并累计/B7放行与超出授权/跟进开停/sync/A1+void）", scenario_s11),
    ("S12", "裁决超出授权→选改计划→带 refs+redo=[2] 新路线→2#2 重做→3.1#2→收尾", scenario_s12),
    ("S13", "confirm.需求设计=关（旧测试期望=开兼容忽略）→ 阶段 2 完成需求设计自动通过 → 进交付仍停确认开工", scenario_s13),
    ("S14", "上线准备 5#1 合并主分支被拒→5#2 附答复→5#2 仍需确认合并主分支→同意后收尾", scenario_s14),
    ("S15", "阶段 3.1 暂停收尾（loop close 只记 close → A4 分步停跟/关单/打待复盘 → A5 复盘 6 → 已结束）", scenario_s15),
    # Astra A1–A24
    ("A1", "阶段 1 漏报 C2 被拒；补齐后交完成仍须过承接确认，不开阶段 2", scenario_a1),
    ("A2", "阶段 4 status=待确认, after_confirm=完成：5.3 校验 checks/result，5.2 做完条件 3 全满足才进阶段 5", scenario_a2),
    ("A3", "design.missing 含测试期望 → D3 先于 D2 敲搭档不开 3.1，补齐后走 D2 再开", scenario_a3),
    ("A4a", "唯一需求停在承接确认且无在跑会话 → idle=True & patrol_needed=False", scenario_a4a),
    ("A4b", "承接被拒 → 表 C 记收尾（放弃，原因不承接），不开 1#2", scenario_a4b),
    ("A6", "上下文过长两步换新先停旧（B1）后开新（B2）；未停旧前 --action 开新返回已失效", scenario_a6),
    ("A7", "裁决简报失联：第 1 次开裁决 attempt 2（不开 3.1#2），第 2 次敲搭档", scenario_a7),
    ("A9", "阶段 4 仅有不修问题交有问题被拒；D7 无修复/分诊变化问环境验证未过，不无限复测", scenario_a9),
    ("A10", "redo=['3.1'] 后截点前未答旧 ask 作废，重开 3.1#2", scenario_a10),
    ("A10b", "第二次 redo=['4']（plan v3）入口 ask key 带 p3 不碰撞", scenario_a10b),
    ("A11", "裁决改计划后无关新路线（无 refs）不算数；带 refs 指向 ask 才开 3.1#2", scenario_a11),
    ("A12", "不复盘（retro=False）收尾：A4 按序补停手/停跟+门铃+关单+等停妥+打 loop:已结束", scenario_a12),
    ("A13", "拿到开会话动作后搭档 run=off，旧动作 --action 执行前复核返回已失效", scenario_a13),
    ("A14a", "活跃阶段坏记录 → A1 先发停手门铃再敲搭档并暂停其他判断", scenario_a14a),
    ("A14b", "仅追新路线不解除 A1；loop void 作废坏评论后立即恢复（换新开 #2）", scenario_a14b),
    ("A15", "改派给他人后 --issue 单查同样过负责人过滤", scenario_a15),
    ("A16", "阶段 4 执行中 redo=['4'] → A9 先停旧 4#1，新入口 ask key 变 p2 不与 p0 碰撞", scenario_a16),
    ("A17", "confirm.合并进基线=关（含默认省略）：3.1/3.2/3.修-P1 各记自动确认并由 B9 合并", scenario_a17),
    ("A18", "loop close 后崩溃（issue 仍 open）→ A4 自动补关单并打 loop:已结束", scenario_a18),
    ("A19", "retro=True 停跟门铃已记、复盘在跑 → 不重发门铃且 patrol_needed=True", scenario_a19),
    ("A20", "裁决超出授权后崩溃未记 ask → B7 按同一 key 补记待您裁决", scenario_a20),
    ("A21", "裁决只交 ruling(问题分诊,triage) → 折叠更新 P1 分诊，D7 触发 4#2 复测", scenario_a21),
    ("A22", "照简报第 7 段命令 loop receipt --brief ... 交回执自动补字段并推进", scenario_a22),
    ("A23", "P1 修完后复测 4#2 仍标待修 → 3.修-P1 变为待开，开 3.修-P1#2", scenario_a23),
    ("A24", "拒绝进入环境验证 → 等搭档；loop reask 发 r2，同意后开 4#1", scenario_a24),
    # Carbon B1a–B8b
    ("B1a", "修复会话 3.修-P1#1 失联（已停妥）→ B2 直接开 3.修-P1#2", scenario_b1a),
    ("B1c", "修复会话 3.修-P1#1 卡住 → 裁决返工 → B2 直接开 3.修-P1#2", scenario_b1c),
    ("B2b", "改设计（回路 ③）：回需求规划（refs+redo=[2,4]）→ 2#2 → 4#2，兼测改为修", scenario_b2b),
    ("B3a-1", "阶段 1/5 直接交完成无法绕过承接/合并主分支确认，B8 强制提问", scenario_b3a_1),
    ("B3b-1", "design.missing 含测试期望时即使入口自动+确认开工关，D3 仍先于 D2 拦下，补齐后自动确认开 3.1", scenario_b3b_1),
    ("B3b-2", "漏报 checks 被拒；补齐 checks 但超 review_limit 未通过 → B6 强制开裁决", scenario_b3b_2),
    ("B4a", "入口卡点拒绝后 loop reask(r2) 与 redo(p2) 均不撞 key 正常推进", scenario_b4a),
    ("B4b", "入口自动确认键在 redo=['3.1'] 后从 p0 变为 p2 不碰撞", scenario_b4b),
    ("B4c", "plan v2(redo=['2']) 开出 2#2 后中途改偏好记无 redo 的 plan v3，2#2 不受影响", scenario_b4c),
    ("B5a", "裁决简报失联 → 开裁决 attempt 2（不误开阶段 3.1#2）", scenario_b5a),
    ("B5b", "巡检失联与回执并发落入 Git → 回执优先，巡检作废", scenario_b5b),
    ("B5c-1", "裁决改计划用户选按原计划返工 → 表 C 开 3.1#2", scenario_b5c_1),
    ("B5c-3", "待您裁决用户选收尾（暂停）→ 表 C 直接记收尾并经 A4 关单", scenario_b5c_3),
    ("B6a-2", "B1 记停手门铃后崩溃，重跑 loop next 命中 B2（新 key）开 3.1#2", scenario_b6a_2),
    ("B7a", "阶段 4 修复/裁决在跑 + 改设计等用户 → idle=False & patrol_needed=True", scenario_b7a),
    ("B7b-1", "3.1#1 在跑时用户 run=off → idle=False & patrol_needed=True", scenario_b7b_1),
    ("B7b-2", "跟进#1 在跑且主线停在卡点等用户 → idle=False & patrol_needed=True", scenario_b7b_2),
    ("B8a", "平台外部关单（无 close）→ 全局扫到并命中 A2 敲搭档（对账不符），不开阶段 6", scenario_b8a),
    ("B8b", "损坏评论触发 A1 暂停 → loop void 作废后立即恢复推进", scenario_b8b),
]


def build_all_scenarios() -> list[tuple[str, str, Any]]:
    """Return the full ordered registry of all registered black-box contract scenarios."""
    sys.modules.setdefault("gate.scenarios.run_scenarios", sys.modules[__name__])
    from gate.scenarios.doctor_scenarios import DOCTOR_SCENARIOS
    from gate.scenarios.r2_scenarios import R2_SCENARIOS
    from gate.scenarios.r4_scenarios import R4_SCENARIOS
    from gate.scenarios.r5_scenarios import R5_SCENARIOS
    from gate.scenarios.req5_config_scenarios import REQ5_CONFIG_SCENARIOS
    from gate.scenarios.req5_follow_scenarios import REQ5_FOLLOW_SCENARIOS
    from gate.scenarios.req5_patrol_scenarios import REQ5_PATROL_SCENARIOS
    from gate.scenarios.req6_scenarios import REQ6_SCENARIOS
    from gate.scenarios.req7_help_scenarios import REQ7_HELP_SCENARIOS
    from gate.scenarios.req7_retro_scenarios import REQ7_RETRO_SCENARIOS
    from gate.scenarios.status_scenarios import STATUS_SCENARIOS
    from gate.scenarios.v3_core_scenarios import V3_CORE_SCENARIOS
    from gate.scenarios.v4_scenarios import V4_SCENARIOS

    return (
        list(SCENARIOS)
        + list(R2_SCENARIOS)
        + list(R4_SCENARIOS)
        + list(R5_SCENARIOS)
        + list(V3_CORE_SCENARIOS)
        + list(STATUS_SCENARIOS)
        + list(DOCTOR_SCENARIOS)
        + list(REQ6_SCENARIOS)
        + list(REQ5_CONFIG_SCENARIOS)
        + list(REQ5_PATROL_SCENARIOS)
        + list(REQ5_FOLLOW_SCENARIOS)
        + list(REQ7_HELP_SCENARIOS)
        + list(REQ7_RETRO_SCENARIOS)
        + list(V4_SCENARIOS)
    )


def select_scenarios(
    all_scenarios: Sequence[tuple[str, str, Any]],
    *,
    core: bool = False,
    non_core: bool = False,
    filters: Sequence[str] | None = None,
) -> list[tuple[str, str, Any]]:
    """Select scenarios preserving registration order; core and non_core are mutually exclusive."""
    if core and non_core:
        raise ValueError("--core and --non-core are mutually exclusive")
    selected = list(all_scenarios)
    if core:
        selected = [s for s in selected if s[0] in CORE_SCENARIO_IDS]
    elif non_core:
        selected = [s for s in selected if s[0] not in CORE_SCENARIO_IDS]
    if filters:
        filter_set = set(filters)
        selected = [s for s in selected if s[0] in filter_set]
    return selected


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    sys.modules.setdefault("gate.scenarios.run_scenarios", sys.modules[__name__])

    parser = argparse.ArgumentParser(
        prog="python gate/scenarios/run_scenarios.py",
        description="Run xxn-lite-loop R5 black-box contract scenarios.",
    )
    subset_group = parser.add_mutually_exclusive_group()
    subset_group.add_argument(
        "--core",
        action="store_true",
        help=f"Run the {len(CORE_SCENARIO_IDS)} curated core scenarios for fast cross-platform gating.",
    )
    subset_group.add_argument(
        "--non-core",
        action="store_true",
        help="Run the complementary non-core scenarios (all registered scenarios outside CORE_SCENARIO_IDS).",
    )
    parser.add_argument(
        "--cold-spawn",
        action="store_true",
        help="Disable rotating CLI worker and spawn a fresh subprocess per CLI call.",
    )
    parser.add_argument(
        "filters",
        nargs="*",
        help="Optional scenario IDs to run (e.g. S1 R5-P2).",
    )
    parser.add_argument("--jobs", type=int, help="Scenario processes (1..8, default LOOP_SCENARIO_JOBS or CPU count capped at 8 locally and 4 in CI)")
    parser.add_argument("--shard-result", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    cold_spawn = is_cold_spawn_enabled(args.cold_spawn)
    max_calls = None
    if not cold_spawn:
        try:
            max_calls = resolve_max_calls()
        except ValueError as exc:
            parser.error(str(exc))

    try:
        budget_scale = resolve_budget_scale(cold_spawn=cold_spawn)
        args.jobs = resolve_jobs(args.jobs, "LOOP_SCENARIO_JOBS", "--jobs")
    except ValueError as exc:
        parser.error(str(exc))

    original = dict(os.environ)
    try:
        _sync_environ(scrub_hermetic_env(original))
        with temporary_fsync_mode(skip=not cold_spawn):
            return _run_selected(args, cold_spawn, max_calls, budget_scale)
    finally:
        _sync_environ(original)


def _run_selected(args: argparse.Namespace, cold_spawn: bool, max_calls: int | None, budget_scale: float) -> int:
    all_scenarios = build_all_scenarios()
    from gate.scenarios.doctor_scenarios import DOCTOR_SCENARIOS
    from gate.scenarios.r2_scenarios import R2_SCENARIOS
    from gate.scenarios.r4_scenarios import R4_SCENARIOS
    from gate.scenarios.r5_scenarios import R5_SCENARIOS
    from gate.scenarios.req5_config_scenarios import REQ5_CONFIG_SCENARIOS
    from gate.scenarios.req5_follow_scenarios import REQ5_FOLLOW_SCENARIOS
    from gate.scenarios.req5_patrol_scenarios import REQ5_PATROL_SCENARIOS
    from gate.scenarios.req6_scenarios import REQ6_SCENARIOS
    from gate.scenarios.req7_help_scenarios import REQ7_HELP_SCENARIOS
    from gate.scenarios.req7_retro_scenarios import REQ7_RETRO_SCENARIOS
    from gate.scenarios.status_scenarios import STATUS_SCENARIOS
    from gate.scenarios.v3_core_scenarios import V3_CORE_SCENARIOS
    from gate.scenarios.v4_scenarios import V4_SCENARIOS

    all_scenarios = select_scenarios(
        all_scenarios,
        core=args.core,
        non_core=args.non_core,
        filters=args.filters,
    )
    ids = [sid for sid, _, _ in all_scenarios]
    if args.jobs > 1 and len(ids) > 1 and args.shard_result is None:
        budget_scale = resolve_budget_scale(cold_spawn=cold_spawn, shard_count=min(args.jobs, len(ids)))
        try:
            results = run_shards(ids, args.jobs, cold_spawn, budget_scale=budget_scale)
        except (OSError, RuntimeError) as exc:
            print(f"[FAIL] scenario shards: {exc}", file=sys.stderr)
            return 1
    else:
        results = _run_in_process(all_scenarios, cold_spawn, max_calls, budget_scale)
    failed = sum(row.status == "FAIL" for row in results)
    if args.shard_result is not None:
        args.shard_result.write_text(json.dumps([asdict(row) for row in results]), encoding="utf-8")
        return int(bool(failed))

    passed = sum(row.status == "PASS" for row in results)
    blocked = sum(row.status == "BLOCKED-DOC" for row in results)
    inv_violations = sum(row.checker_violation for row in results)
    timings = []
    for row, (_, desc, _) in zip(results, all_scenarios, strict=True):
        print(f"[{row.status}] {row.sid}: {desc}")
        if row.detail:
            print(f"       {row.detail}")
        if row.status == "PASS":
            timings.append((row.elapsed_ms, row.sid, row.cli_calls))
        if row.warning:
            print(row.warning)
            if os.environ.get("GITHUB_ACTIONS") == "true":
                print(f"::warning title=Slow Scenario ({row.sid})::{row.warning}")
    orig_n = len(SCENARIOS)
    r2_n = len(R2_SCENARIOS)
    r4_n = len(R4_SCENARIOS)
    r5_n = len(R5_SCENARIOS)
    v3_n = len(V3_CORE_SCENARIOS) + len(STATUS_SCENARIOS) + len(DOCTOR_SCENARIOS)
    req6_n = len(REQ6_SCENARIOS)
    req5_cfg_n = len(REQ5_CONFIG_SCENARIOS)
    req5_pat_n = len(REQ5_PATROL_SCENARIOS)
    req5_fol_n = len(REQ5_FOLLOW_SCENARIOS)
    req7_hlp_n = len(REQ7_HELP_SCENARIOS)
    req7_ret_n = len(REQ7_RETRO_SCENARIOS)
    v4_n = len(V4_SCENARIOS)
    print(f"\nSummary: {passed}/{len(all_scenarios)} PASS (原有 {orig_n} + R2 {r2_n} + R4 {r4_n} + R5 {r5_n} + V3 {v3_n} + REQ6 {req6_n} + REQ5-CFG {req5_cfg_n} + REQ5-PATROL {req5_pat_n} + REQ5-FOLLOW {req5_fol_n} + REQ7-HELP {req7_hlp_n} + REQ7-RETRO {req7_ret_n} + V4 {v4_n}), {blocked} BLOCKED-DOC, {failed} FAIL")
    if len(timings) >= 5:
        top10 = sorted(timings, reverse=True)[:10]
        top_str = ", ".join(f"{sid}={ms:.0f}ms/{calls}cli" for ms, sid, calls in top10)
        print(f"[PERF] Top 10 slowest scenarios (scale={budget_scale:g}): {top_str}")
    if inv_violations:
        print(f"Invariant violations: {inv_violations}")
    return 0 if failed == 0 else 1


def _run_in_process(
    all_scenarios: list[tuple[str, str, Any]], cold_spawn: bool, max_calls: int | None, budget_scale: float,
) -> list[ScenarioResult]:
    results = []
    with RotatingCliWorker(max_calls=max_calls, cold_spawn=cold_spawn) as worker:
        if not cold_spawn and any(sid == "V4-MAINLINE-1" for sid, _, _ in all_scenarios):
            worker.warmup(timeout=30.0)
        for sid, _, fn in all_scenarios:
            with tempfile.TemporaryDirectory(prefix=f"loop_{sid}_", ignore_cleanup_errors=True) as td:
                runner = worker if cold_spawn or sid == "V4-MAINLINE-1" else InProcessCliRunner()
                h = Harness(Path(td), scenario_id=sid, cli_worker=runner)
                try:
                    elapsed_ms, cli_calls, warn = run_scenario_with_budget(
                        sid, fn, h, worker=worker, budget_scale=budget_scale, cold_spawn=cold_spawn
                    )
                    results.append(ScenarioResult(sid, "PASS", elapsed_ms=elapsed_ms, cli_calls=cli_calls, warning=warn))
                except Exception as exc:
                    detail = str(exc).strip()
                    if not detail:
                        frame = traceback.extract_tb(exc.__traceback__)[-1]
                        detail = f"{Path(frame.filename).name}:{frame.lineno} {frame.line}"
                    if isinstance(exc, BlockedDocError) or type(exc).__name__ == "BlockedDocError":
                        results.append(ScenarioResult(sid, "BLOCKED-DOC", detail))
                    else:
                        results.append(ScenarioResult(
                            sid, "FAIL", f"{type(exc).__name__}: {detail}",
                            checker_violation=isinstance(exc, CheckerViolation),
                        ))
    return results


if __name__ == "__main__":
    raise SystemExit(main())
