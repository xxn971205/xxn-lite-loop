"""Fast Gate CI anti-bloat hard guards for black-box scenarios & runtime budgets (Checkup 2 §5)."""

from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIOS_DIR = REPO_ROOT / "gate" / "scenarios"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.cli_worker import RotatingCliWorker  # noqa: E402
from gate.scenarios import run_scenarios  # noqa: E402

MAX_TOTAL_SCENARIOS = 198
MAX_CORE_SCENARIOS = 58
DEFAULT_SCENARIO_MAX_LINES = 220

# Frozen one-way ratchet for pre-existing composite scenarios > 220 lines (exact baseline lengths: zero growth allowed).
# No new entries may be added; existing entries may only shrink (and must be removed once <= 220).
LEGACY_SCENARIO_LINE_CEILINGS: dict[str, int] = {
    "req5_config_scenarios.py:scenario_req5_cfg_3_five_tiers_baselines_and_hints": 388,
    "v3_core_scenarios.py:scenario_v3_p12_new_lineage_closes_obsolete_open_prs": 360,
    "r4_scenarios.py:scenario_r4_task1_windows_paths_and_encoding": 357,
    "v3_core_scenarios.py:scenario_v3_b3_1_receipt_resume_faults_and_inflight_coop": 348,
    "req7_retro_scenarios.py:scenario_req7_retro_1": 328,
    "req7_retro_scenarios.py:scenario_req7_retro_2": 323,
    "r5_scenarios.py:scenario_r5_patch_p1_late_delivery_and_design_invalidation": 284,
    "status_scenarios.py:scenario_v3_status_1_full_lifecycle": 238,
    "req5_config_scenarios.py:scenario_req5_cfg_1_zero_config_and_rule_isolation": 228,
}


_ALLOWED_RAW_SUBPROCESS_BINS: frozenset[str] = frozenset({"git", "cmd"})
_SUBPROCESS_EXEC_FUNCS: frozenset[str] = frozenset({"run", "Popen", "call", "check_call", "check_output"})


def find_untracked_cli_subprocesses(source: str, filename: str) -> list[str]:
    """AST guard: forbid scenario modules from bypassing RotatingCliWorker or in-process CLI call tracking."""
    tree = ast.parse(source, filename=filename)
    allowed_bins = _ALLOWED_RAW_SUBPROCESS_BINS
    if filename == "run_scenarios.py":
        allowed_bins = allowed_bins | {"taskkill"}  # Windows hard-fuse cleanup in the harness.
    subprocess_aliases = {"subprocess"}
    subprocess_aliases.update(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "subprocess"
    )
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = {alias.name for alias in node.names}
            if mod == "subprocess" and (names & _SUBPROCESS_EXEC_FUNCS):
                bad.append(f"{filename}:{node.lineno} from subprocess import {sorted(names & _SUBPROCESS_EXEC_FUNCS)}")
            if mod in {"xxn_lite_loop.loop", "xxn_lite_loop.cli"} and "main" in names:
                bad.append(f"{filename}:{node.lineno} direct import of {mod}.main bypasses module-level CLI call tracking")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_subproc = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in subprocess_aliases
            and func.attr in _SUBPROCESS_EXEC_FUNCS
        )
        if not is_subproc:
            continue
        first_arg = node.args[0] if node.args else None
        bin_name: str | None = None
        if isinstance(first_arg, (ast.List, ast.Tuple)) and first_arg.elts:
            head = first_arg.elts[0]
            if isinstance(head, ast.Constant) and isinstance(head.value, str):
                bin_name = head.value
        if bin_name not in allowed_bins:
            bad.append(f"{filename}:{node.lineno} subprocess.{func.attr}({bin_name!r})")
    return bad


def find_alias_shell_scenarios(source: str, filename: str) -> list[str]:
    """Detect 1-line alias shell `def scenario_*` functions that merely forward to another `scenario_*`."""
    tree = ast.parse(source, filename=filename)
    shells: list[str] = []
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("scenario_")):
            continue
        stmts = list(node.body)
        if (
            stmts
            and isinstance(stmts[0], ast.Expr)
            and isinstance(stmts[0].value, ast.Constant)
            and isinstance(stmts[0].value.value, str)
        ):
            stmts = stmts[1:]
        if len(stmts) != 1:
            continue
        only = stmts[0]
        call = (
            only.value
            if isinstance(only, (ast.Expr, ast.Return)) and isinstance(only.value, ast.Call)
            else None
        )
        if call is not None and isinstance(call.func, ast.Name) and call.func.id.startswith("scenario_"):
            shells.append(f"{filename}:{node.lineno} {node.name} -> {call.func.id}")
    return shells


def find_oversized_scenarios(
    source: str,
    filename: str,
    *,
    max_lines: int = DEFAULT_SCENARIO_MAX_LINES,
    legacy_ceilings: dict[str, int] | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Return `(violations, observed_lines_by_key)` for all top-level `def scenario_*` functions."""
    ceilings = LEGACY_SCENARIO_LINE_CEILINGS if legacy_ceilings is None else legacy_ceilings
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    observed: dict[str, int] = {}
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("scenario_")):
            continue
        end_line = node.end_lineno or node.lineno
        length = end_line - node.lineno + 1
        key = f"{filename}:{node.name}"
        observed[key] = length
        limit = ceilings.get(key, max_lines)
        if length > limit:
            violations.append(f"{key} has {length} lines (limit <= {limit})")
    return violations, observed


class TestScenarioBudgetGuard(unittest.TestCase):
    def test_unique_ids_unique_functions_core_integrity_and_totals(self) -> None:
        all_scenarios = run_scenarios.build_all_scenarios()
        ids = [sid for sid, _, _ in all_scenarios]
        fns = [fn for _, _, fn in all_scenarios]

        self.assertEqual(len(ids), len(set(ids)), "Duplicate scenario IDs detected")
        self.assertEqual(len(fns), len(set(fns)), "Duplicate scenario function registrations detected")
        self.assertLessEqual(
            len(all_scenarios),
            MAX_TOTAL_SCENARIOS,
            f"Total scenarios {len(all_scenarios)} exceeded hard ceiling {MAX_TOTAL_SCENARIOS}",
        )
        self.assertTrue(
            run_scenarios.CORE_SCENARIO_IDS.issubset(set(ids)),
            f"Dangling CORE_SCENARIO_IDS: {sorted(run_scenarios.CORE_SCENARIO_IDS - set(ids))}",
        )
        self.assertLessEqual(
            len(run_scenarios.CORE_SCENARIO_IDS),
            MAX_CORE_SCENARIOS,
            f"CORE_SCENARIO_IDS size {len(run_scenarios.CORE_SCENARIO_IDS)} exceeded ceiling {MAX_CORE_SCENARIOS}",
        )

    def test_zero_alias_shell_scenarios_and_single_scenario_line_ratchet(self) -> None:
        shells: list[str] = []
        oversized: list[str] = []
        all_observed: dict[str, int] = {}

        for py in sorted(SCENARIOS_DIR.glob("*_scenarios.py")):
            src = py.read_text(encoding="utf-8")
            shells.extend(find_alias_shell_scenarios(src, py.name))
            viols, obs = find_oversized_scenarios(src, py.name)
            oversized.extend(viols)
            all_observed.update(obs)

        self.assertEqual(shells, [], f"1-line alias shell scenarios forbidden: {shells}")
        self.assertEqual(oversized, [], f"Oversized scenario functions detected: {oversized}")

        # One-way ratchet on LEGACY_SCENARIO_LINE_CEILINGS: no stale entries and no <=220L entries kept
        stale = sorted(set(LEGACY_SCENARIO_LINE_CEILINGS) - set(all_observed))
        self.assertEqual(stale, [], f"Stale entries in LEGACY_SCENARIO_LINE_CEILINGS: {stale}")
        for key in sorted(LEGACY_SCENARIO_LINE_CEILINGS):
            self.assertGreater(
                all_observed[key],
                DEFAULT_SCENARIO_MAX_LINES,
                f"{key} shrank to {all_observed[key]} <= {DEFAULT_SCENARIO_MAX_LINES}; remove it from LEGACY_SCENARIO_LINE_CEILINGS",
            )

    def test_guard_catches_forged_alias_shell_oversized_scenario_and_runtime_budget_violations(self) -> None:
        """Self-proof: forged alias shells, >220L scenarios, >90 CLI calls, and hard-fuse wall-clock MUST fail."""
        forged_shell = (
            "def scenario_fake_alias(h):\n"
            "    '''alias'''\n"
            "    scenario_real_one(h)\n"
        )
        self.assertEqual(len(find_alias_shell_scenarios(forged_shell, "forged_scenarios.py")), 1)

        forged_long = "def scenario_too_big(h):\n" + ("    x = 1\n" * 225)
        viols, _ = find_oversized_scenarios(forged_long, "forged_scenarios.py")
        self.assertEqual(len(viols), 1)

        # Frozen legacy scenario cannot grow by even +1 line
        forged_legacy_growth = (
            "def scenario_req5_cfg_3_five_tiers_baselines_and_hints(h):\n" + ("    x = 1\n" * 388)
        )
        viols_leg, _ = find_oversized_scenarios(forged_legacy_growth, "req5_config_scenarios.py")
        self.assertEqual(len(viols_leg), 1)

        # Track A: deterministic CLI call hard ceiling (> 90 fails; legacy R5-Patch-P1 frozen at 189)
        self.assertIsNone(run_scenarios.check_scenario_runtime_budget("S1", cli_calls=90, elapsed_ms=100.0, budget_scale=1.0))
        with self.assertRaises(run_scenarios.ScenarioBudgetError):
            run_scenarios.check_scenario_runtime_budget("S1", cli_calls=91, elapsed_ms=100.0, budget_scale=1.0)
        self.assertIsNone(
            run_scenarios.check_scenario_runtime_budget("R5-Patch-P1", cli_calls=189, elapsed_ms=100.0, budget_scale=1.0)
        )
        with self.assertRaises(run_scenarios.ScenarioBudgetError):
            run_scenarios.check_scenario_runtime_budget("R5-Patch-P1", cli_calls=190, elapsed_ms=100.0, budget_scale=1.0)

        # Track B: adaptive soft warning vs hard fuse (POSIX 1.0x vs Windows 3.0x + cold-spawn 3.0x multiplier)
        warn_posix = run_scenarios.check_scenario_runtime_budget("S1", cli_calls=10, elapsed_ms=1600.0, budget_scale=1.0)
        self.assertIsNotNone(warn_posix)
        self.assertIsNone(
            run_scenarios.check_scenario_runtime_budget("S1", cli_calls=10, elapsed_ms=4000.0, budget_scale=3.0)
        )
        with self.assertRaises(run_scenarios.ScenarioBudgetError):
            run_scenarios.check_scenario_runtime_budget("S1", cli_calls=10, elapsed_ms=8001.0, budget_scale=1.0)
        # At 3.0x Windows/cold-spawn scale, 8001ms is below 24000ms hard fuse (only soft warn)
        warn_win = run_scenarios.check_scenario_runtime_budget("S1", cli_calls=10, elapsed_ms=8001.0, budget_scale=3.0)
        self.assertIsNotNone(warn_win)
        with self.assertRaises(run_scenarios.ScenarioBudgetError):
            run_scenarios.check_scenario_runtime_budget("S1", cli_calls=10, elapsed_ms=24001.0, budget_scale=3.0)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOP_SCENARIO_BUDGET_SCALE", None)
            base_scale = 4.0 if os.name == "nt" else 1.0
            self.assertEqual(run_scenarios.resolve_budget_scale(cold_spawn=False), base_scale)
            self.assertEqual(
                run_scenarios.resolve_budget_scale(cold_spawn=True),
                base_scale * run_scenarios.COLD_SPAWN_BUDGET_MULTIPLIER,
            )
        with mock.patch.dict(os.environ, {"LOOP_SCENARIO_BUDGET_SCALE": "2.5"}):
            self.assertEqual(run_scenarios.resolve_budget_scale(cold_spawn=True), 2.5)

    def test_live_runner_enforces_worker_cli_call_ceiling_and_real_hard_fuse_interruption(self) -> None:
        """Self-proof on the real runner: worker + in-process CLI calls count toward budget and hung scenarios abort promptly on POSIX & Windows."""
        # AST audit: no scenario module may spawn non-allowlisted raw subprocesses bypassing RotatingCliWorker
        untracked: list[str] = []
        for py in sorted(SCENARIOS_DIR.glob("*_scenarios.py")):
            untracked.extend(find_untracked_cli_subprocesses(py.read_text(encoding="utf-8"), py.name))
        self.assertEqual(untracked, [], f"Untracked subprocess CLI calls detected: {untracked}")
        self.assertEqual(
            len(find_untracked_cli_subprocesses('subprocess.run([sys.executable, "-m", "xxn_lite_loop"])', "bad.py")),
            1,
        )
        self.assertEqual(
            find_untracked_cli_subprocesses(
                'import subprocess as sp\nsp.run([sys.executable, "-m", "xxn_lite_loop"])', "bad.py"
            ),
            ["bad.py:2 subprocess.run(None)"],
        )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, RotatingCliWorker() as worker:
            h = run_scenarios.Harness(Path(td), scenario_id="FORGED-BUDGET", cli_worker=worker)

            # 1) Direct worker.run() calls (bypassing h.cli) MUST be counted and rejected on call #91
            def _direct_worker_91_calls(_h: run_scenarios.Harness) -> None:
                for _ in range(91):
                    worker.run(["--help"], cwd=Path(td))

            with self.assertRaises(run_scenarios.ScenarioBudgetError) as ctx_calls:
                run_scenarios.run_scenario_with_budget(
                    "FORGED-91", _direct_worker_91_calls, h, worker=worker, budget_scale=1.0
                )
            self.assertIn("91 > 90", str(ctx_calls.exception))
            self.assertEqual(worker.last_scope_calls, 91)

            # 2) Direct in-process loop.main() / cli.main() calls MUST ALSO be counted & enforced
            from xxn_lite_loop import cli as cli_mod
            from xxn_lite_loop import loop as loop_mod

            def _inprocess_cli_calls(_h: run_scenarios.Harness) -> None:
                with redirect_stdout(io.StringIO()):
                    try:
                        loop_mod.main(["--help"])
                    except SystemExit:
                        pass
                    try:
                        cli_mod.main(["--help"])
                    except SystemExit:
                        pass

            with self.assertRaises(run_scenarios.ScenarioBudgetError) as ctx_inproc:
                run_scenarios.run_scenario_with_budget(
                    "FORGED-INPROC", _inprocess_cli_calls, h, worker=worker, budget_scale=1.0, max_cli_calls=1
                )
            self.assertIn("2 > 1", str(ctx_inproc.exception))

            # 3) Real REQ7-RETRO-2 (14 worker calls + 1 in-process loop_cli.main) MUST count 15 and fail at cap=14
            from gate.scenarios.req7_retro_scenarios import scenario_req7_retro_2

            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td_r2:
                h_r2 = run_scenarios.Harness(Path(td_r2), scenario_id="REQ7-RETRO-2", cli_worker=worker)
                _, r2_calls, _ = run_scenarios.run_scenario_with_budget(
                    "REQ7-RETRO-2", scenario_req7_retro_2, h_r2, worker=worker, budget_scale=None
                )
                self.assertEqual(r2_calls, 15, f"REQ7-RETRO-2 must count all 15 CLI calls (incl. in-process main), got {r2_calls}")
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td_r2_cap:
                h_r2_cap = run_scenarios.Harness(Path(td_r2_cap), scenario_id="REQ7-RETRO-2", cli_worker=worker)
                with self.assertRaises(run_scenarios.ScenarioBudgetError) as ctx_r2:
                    run_scenarios.run_scenario_with_budget(
                        "REQ7-RETRO-2", scenario_req7_retro_2, h_r2_cap, worker=worker, budget_scale=None, max_cli_calls=14
                    )
                self.assertIn("15 > 14", str(ctx_r2.exception))

            # 4) Outer hard-fuse interruption on BOTH default path AND non-POSIX (Windows) thread-fallback path
            # Covers BOTH pure-Python sleep AND independent subprocess.run blocking — NO platform skip!
            modes = [False, True] if os.name != "nt" else [False]
            for force_thread in modes:
                for label, blocker_fn in (
                    ("sleep", lambda _h: time.sleep(1.5)),
                    (
                        "subproc",
                        lambda _h: subprocess.run(
                            [sys.executable, "-c", "import time; time.sleep(1.5)"],
                            check=False,
                        ),
                    ),
                ):
                    t0 = time.perf_counter()
                    with self.assertRaises(run_scenarios.ScenarioBudgetError):
                        run_scenarios.run_scenario_with_budget(
                            f"FORGED-HANG-{label}",
                            blocker_fn,
                            h,
                            worker=worker,
                            budget_scale=1.0,
                            hard_fuse_ms=80.0,
                            _force_thread_interrupt=force_thread,
                        )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertLess(
                        elapsed_ms,
                        700.0,
                        f"Hung scenario ({label}, force_thread={force_thread}) was not interrupted promptly ({elapsed_ms:.1f}ms)",
                    )

    def test_worker_warmup_does_not_consume_rotation_or_budget_quota(self) -> None:
        """PR #70 R1 Blocker #3: warmup() pre-loads worker without consuming max_calls or total_runs."""
        with RotatingCliWorker(max_calls=1, cold_spawn=False) as worker:
            worker.warmup(timeout=30.0)
            pid_after_warmup = worker.last_pid
            self.assertIsNotNone(pid_after_warmup)
            self.assertEqual(worker.total_runs, 0)
            self.assertEqual(worker._call_count, 0)
            # First real CLI call MUST reuse the exact warmed PID (not respawn!)
            proc = worker.run(["--help"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(worker.last_pid, pid_after_warmup)
            self.assertEqual(worker.total_runs, 1)

        # Cold-spawn warmup is a strict no-op
        with RotatingCliWorker(cold_spawn=True) as cold_worker:
            cold_worker.warmup(timeout=5.0)
            self.assertEqual(cold_worker.total_runs, 0)
            self.assertIsNone(cold_worker.last_pid)

    def test_hard_fuse_prevents_subprocess_from_recreating_cleaned_workspace(self) -> None:
        is_win = os.name == "nt"
        child_sleep = 1.6 if is_win else 0.50
        hard_fuse_ms = 350.0 if is_win else 160.0
        post_wait = 1.7 if is_win else 0.60
        max_elapsed = 1.3 if is_win else 0.40
        write_later = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "if sys.argv[2]:\n"
            "    Path(sys.argv[2]).touch()\n"
            f"time.sleep({child_sleep})\n"
            "marker = Path(sys.argv[1])\n"
            "marker.parent.mkdir(parents=True, exist_ok=True)\n"
            "marker.write_text('late write', encoding='utf-8')\n"
        )
        run_writer = (
            "import subprocess, sys\n"
            "with subprocess.Popen(sys.argv[1:]) as child:\n"
            "    child.wait()\n"
        )
        for force_thread in (False, True):
            with (
                self.subTest(force_thread=force_thread),
                tempfile.TemporaryDirectory() as outer,
                RotatingCliWorker() as worker,
            ):
                started = Path(outer) / "started"
                with tempfile.TemporaryDirectory(dir=outer) as td:
                    workspace = Path(td)
                    marker = workspace / ".git" / "HEAD"
                    h = run_scenarios.Harness(workspace, scenario_id="FORGED-DELAYED-WRITE", cli_worker=worker)
                    # Grandchild itself touches `started` so the assertion proves the grandchild writer actually started.
                    command = [sys.executable, "-c", write_later, str(marker), str(started)]
                    if force_thread:
                        command = [sys.executable, "-c", run_writer, *command]

                    def _block_on_writer(_h: run_scenarios.Harness) -> None:
                        subprocess.run(command, check=True)

                    popen_init = subprocess.Popen.__init__
                    t0 = time.perf_counter()
                    with self.assertRaises(run_scenarios.ScenarioBudgetError):
                        run_scenarios.run_scenario_with_budget(
                            "FORGED-DELAYED-WRITE",
                            _block_on_writer,
                            h,
                            worker=worker,
                            hard_fuse_ms=hard_fuse_ms,
                            _force_thread_interrupt=force_thread,
                        )
                    elapsed = time.perf_counter() - t0
                time.sleep(post_wait)
                self.assertTrue(started.is_file(), "The timed-out process must have launched the delayed write")
                self.assertFalse(marker.exists(), "The timed-out process wrote after workspace cleanup")
                self.assertFalse(workspace.exists(), "The timed-out process recreated the workspace")
                self.assertLess(elapsed, max_elapsed, f"Hard fuse took {elapsed * 1000:.1f}ms (limit {max_elapsed * 1000:.0f}ms)")
                self.assertIs(subprocess.Popen.__init__, popen_init)


if __name__ == "__main__":
    unittest.main()
