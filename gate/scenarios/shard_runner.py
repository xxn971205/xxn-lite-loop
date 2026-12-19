"""Run isolated scenario shards and collect results in registration order."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from gate.unit_runner import (
    REPO_ROOT,
    _create_windows_job_for_process,
    build_worker_env,
    plan_buckets,
    terminate_process_tree,
)

# Approximate core scenario costs in ms. Unmeasured scenarios share the fallback.
_CORE_MS = {
    "V3-STATUS-1": 7235, "S1": 5899, "S11": 5230, "V3-P12": 4466,
    "V3-B3-1": 4069, "REQ5-CFG-1": 3920, "V3-B3-2": 3315,
    "R4-Task1-windows-paths-and-encoding": 3063, "R5-S1": 3007, "REQ6-S1": 2729,
    "S12": 2694, "V3-M7": 2430, "V3-B2": 2175, "R5-S2": 2100,
    "REQ6-S4": 2031, "REQ5-CFG-3": 1866, "S4": 1766, "V4-MAINLINE-1": 1740,
    "REQ6-S5": 1642, "REQ5-FOLLOW-2": 1637, "V4-CLAIM-1": 1567, "S2": 1501,
}


@dataclass(frozen=True)
class ScenarioResult:
    sid: str
    status: str
    detail: str = ""
    elapsed_ms: float = 0
    cli_calls: int = 0
    warning: str | None = None
    checker_violation: bool = False


def read_results(path: Path, expected: tuple[str, ...]) -> list[ScenarioResult]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    results = [ScenarioResult(**row) for row in rows]
    if sorted(r.sid for r in results) != sorted(expected):
        raise ValueError(f"missing or unexpected scenario results for {expected}")
    if any(r.status not in {"PASS", "BLOCKED-DOC", "FAIL"} for r in results):
        raise ValueError(f"invalid scenario status for {expected}")
    return results


def run_shards(
    ids: list[str], jobs: int, cold_spawn: bool, *, budget_scale: float | None = None,
) -> list[ScenarioResult]:
    weights = {sid: _CORE_MS.get(sid, 350) for sid in ids}
    plans = plan_buckets(ids, jobs, weights=weights)
    by_id = {}
    with tempfile.TemporaryDirectory(prefix="loop_shards_") as root, ExitStack() as stack:
        active = []
        for plan in plans:
            folder = Path(root) / str(plan.index)
            env = build_worker_env(os.environ, folder, cold_spawn=cold_spawn)
            if budget_scale is not None:
                env["LOOP_SCENARIO_BUDGET_SCALE"] = repr(budget_scale)
            result = folder / "results.json"
            log = folder / "output.log"
            stream = stack.enter_context(log.open("wb"))
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "gate.scenarios.run_scenarios",
                 "--shard-result", str(result), "--jobs", "1", *plan.modules],
                cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL,
                stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            stack.callback(terminate_process_tree, proc, job_handle=_create_windows_job_for_process(proc))
            active.append((plan, proc, result, log))

        for plan, proc, result, log in active:
            rc = proc.wait()
            try:
                rows = read_results(result, plan.modules)
            except (OSError, ValueError, TypeError) as exc:
                output = log.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(f"shard {plan.index} exited {rc}: {exc}\n{output}") from exc
            if rc and not any(row.status == "FAIL" for row in rows):
                raise RuntimeError(f"shard {plan.index} exited {rc}: {log.read_text(encoding='utf-8', errors='replace')}")
            by_id.update((row.sid, row) for row in rows)
    return [by_id[sid] for sid in ids]
