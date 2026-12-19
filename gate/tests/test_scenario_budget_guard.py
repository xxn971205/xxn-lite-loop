"""Fast Gate CI anti-bloat hard guards for black-box scenarios & runtime budgets (Checkup 2 §5)."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIOS_DIR = REPO_ROOT / "gate" / "scenarios"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.cli_worker import RotatingCliWorker  # noqa: E402
from gate.scenarios import run_scenarios, shard_runner  # noqa: E402

MAX_TOTAL_SCENARIOS = 198
MAX_CORE_SCENARIOS = 58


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
    shard = filename == "shard_runner.py"
    bad: list[str] = []
    for node in ast.walk(tree):
        if shard and isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            if any(name.split(".")[0] == "xxn_lite_loop" or name == "gate.cli_worker" for name in modules):
                bad.append(f"{filename}:{node.lineno} product import in shard launcher")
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
        if shard and isinstance(func, ast.Attribute) and func.attr in {"main", "system", "popen"}:
            bad.append(f"{filename}:{node.lineno} unexpected {func.attr} call in shard launcher")
        is_subproc = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in subprocess_aliases
            and func.attr in _SUBPROCESS_EXEC_FUNCS
        )
        if not is_subproc:
            continue
        first_arg = node.args[0] if node.args else None
        if shard:
            prefix = [ast.unparse(arg) for arg in first_arg.elts[:4]] if isinstance(first_arg, ast.List) else []
            if func.attr != "Popen" or prefix != ["sys.executable", "'-B'", "'-m'", "'gate.scenarios.run_scenarios'"]:
                bad.append(f"{filename}:{node.lineno} expected run_scenarios shard")
            continue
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


class TestScenarioBudgetGuard(unittest.TestCase):
    def test_shard_launcher_only_starts_scenario_runner(self) -> None:
        launcher = SCENARIOS_DIR / "shard_runner.py"
        self.assertEqual(find_untracked_cli_subprocesses(launcher.read_text(encoding="utf-8"), launcher.name), [])
        for source in (
            'subprocess.run(["loop", "help"])',
            'xxn_lite_loop.cli.main(["help"])',
            'os.system("loop help")',
            'subprocess.Popen([sys.executable, "-B", "-m", "xxn_lite_loop"])',
            'from xxn_lite_loop.cli import main as run; run([])',
            'import xxn_lite_loop.loop as cli; cli.main([])',
        ):
            self.assertTrue(find_untracked_cli_subprocesses(source, launcher.name))

    def test_shard_jobs_and_registration_order(self) -> None:
        for value in ("0", "9", "bad"):
            with mock.patch.dict(os.environ, LOOP_SCENARIO_JOBS=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as err:
                    run_scenarios.main(["S13"])
                self.assertEqual(err.exception.code, 2)
        with mock.patch.dict(os.environ, LOOP_SCENARIO_JOBS="bad"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(run_scenarios.main(["--jobs", "2", "REQ7-HELP-2", "S13"]), 0)
        log = out.getvalue()
        self.assertLess(log.index("[PASS] S13:"), log.index("[PASS] REQ7-HELP-2:"))
        self.assertIn("Summary: 2/2 PASS", log)
        from gate.scenarios.r5_scenarios import R5_SCENARIOS
        self.assertIn(f"R5 {len(R5_SCENARIOS)}", log)

    def test_four_core_shards_balance_heavy_scenarios(self) -> None:
        heavy = {
            "R4-Task1-windows-paths-and-encoding", "R5-S1", "REQ6-S1", "R5-S2",
            "REQ6-S4", "V3-B2", "REQ5-CFG-3", "S4", "V4-MAINLINE-1",
            "REQ6-S5", "REQ5-FOLLOW-2", "S2",
        }
        costs = shard_runner._CORE_MS
        self.assertEqual(heavy - costs.keys(), set())
        self.assertEqual(len(costs), 22)
        self.assertTrue(costs.keys() <= run_scenarios.CORE_SCENARIO_IDS)
        for sid, cost in costs.items():
            self.assertGreaterEqual(cost, 1500, sid)
        ids = sorted(run_scenarios.CORE_SCENARIO_IDS)
        weights = {sid: costs.get(sid, 350) for sid in ids}
        plans = shard_runner.plan_buckets(ids, 4, weights=weights)
        loads = [plan.estimated_weight for plan in plans]
        self.assertEqual(len(loads), 4)
        self.assertLess(max(loads) - min(loads), min(1000, min(loads) * 0.05))

    def test_parallel_budget_scale_and_limits(self) -> None:
        with mock.patch.dict(os.environ, LOOP_SCENARIO_BUDGET_SCALE=""):
            for platform, single, parallel in (("posix", 1.0, 2.5), ("nt", 4.0, 4.0)):
                with mock.patch.object(run_scenarios.os, "name", platform):
                    one = run_scenarios.resolve_budget_scale(shard_count=1)
                    many = run_scenarios.resolve_budget_scale(shard_count=4)
                    cold = run_scenarios.resolve_budget_scale(shard_count=4, cold_spawn=True)
                self.assertEqual((one, many, cold), (single, parallel, parallel * 3))
        for sid, calls, hard in (("S1", 90, 20000), ("V3-STATUS-1", 124, 30000), ("V3-B3-1", 112, 30000)):
            self.assertEqual(run_scenarios.resolve_scenario_limits(sid, budget_scale=2.5), (calls, 3750, hard, 2.5))

    def test_invalid_budget_scale_fails_before_launch(self) -> None:
        for raw in ("0", "-1", "bad", "nan", "inf", "-inf"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, LOOP_SCENARIO_BUDGET_SCALE=raw):
                with self.assertRaises(ValueError):
                    run_scenarios.resolve_budget_scale()
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                    run_scenarios.main(["--jobs", "2", "S1", "S13"])
                self.assertEqual(err.exception.code, 2)

    def test_shard_children_receive_final_scale_without_rounding(self) -> None:
        def launch(argv, **kwargs):
            scales.append(kwargs["env"].get("LOOP_SCENARIO_BUDGET_SCALE"))
            path = Path(argv[argv.index("--shard-result") + 1])
            path.write_text(json.dumps([{"sid": argv[-1], "status": "PASS"}]))
            return mock.Mock(**{"wait.return_value": 0})

        for raw, expected in (("", "12.0" if os.name == "nt" else "7.5"), ("1.234567891", "1.234567891")):
            scales = []
            with (
                self.subTest(raw=raw),
                mock.patch.dict(os.environ, LOOP_SCENARIO_BUDGET_SCALE=raw),
                mock.patch.object(shard_runner.subprocess, "Popen", side_effect=launch),
                mock.patch.object(shard_runner, "_create_windows_job_for_process", return_value=None),
                mock.patch.object(shard_runner, "terminate_process_tree"),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(run_scenarios.main(["--cold-spawn", "--jobs", "4", "S1", "S13"]), 0)
                self.assertEqual(scales, [expected, expected])

    def test_shard_protocol_rejects_missing_duplicate_or_failed_results(self) -> None:
        ids = ["S1", "S13"]
        for rc, status in ((0, None), (0, "duplicate"), (1, "PASS"), (1, "FAIL")):
            def launch(argv, **kwargs):
                path = Path(argv[argv.index("--shard-result") + 1])
                if status:
                    row = {"sid": argv[-1], "status": "PASS" if status == "duplicate" else status}
                    path.write_text(json.dumps([row, row] if status == "duplicate" else [row]))
                return mock.Mock(**{"wait.return_value": rc})

            with (
                self.subTest(rc=rc, status=status),
                mock.patch.object(shard_runner.subprocess, "Popen", side_effect=launch),
                mock.patch.object(shard_runner, "_create_windows_job_for_process", return_value=None),
                mock.patch.object(shard_runner, "terminate_process_tree"),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(run_scenarios.main(["--jobs", "2", *ids]), 1)

    def test_empty_assertion_reports_source(self) -> None:
        def broken(h):
            raise AssertionError()

        out = io.StringIO()
        with mock.patch.object(run_scenarios, "build_all_scenarios", return_value=[("broken", "test", broken)]), redirect_stdout(out):
            self.assertEqual(run_scenarios.main([]), 1)
        self.assertRegex(out.getvalue(), r"test_scenario_budget_guard.py:\d+.*raise AssertionError")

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

    def test_core_and_non_core_scenarios_are_exact_disjoint_complement_and_mutually_exclusive(self) -> None:
        all_scenarios = run_scenarios.build_all_scenarios()
        core_scenarios = run_scenarios.select_scenarios(all_scenarios, core=True)
        non_core_scenarios = run_scenarios.select_scenarios(all_scenarios, non_core=True)

        core_ids = [sid for sid, _, _ in core_scenarios]
        non_core_ids = [sid for sid, _, _ in non_core_scenarios]
        all_ids = [sid for sid, _, _ in all_scenarios]

        self.assertTrue(core_ids)
        self.assertTrue(non_core_ids)
        self.assertEqual(set(core_ids) & set(non_core_ids), set(), "core and non-core scenarios must be disjoint")
        self.assertEqual(set(core_ids) | set(non_core_ids), set(all_ids), "core U non-core must cover all scenarios")
        self.assertEqual(len(core_ids) + len(non_core_ids), len(all_ids))
        self.assertEqual(len(core_ids), len(run_scenarios.CORE_SCENARIO_IDS))

        # Preserve exact registration order inside each subset.
        order_index = {sid: idx for idx, sid in enumerate(all_ids)}
        self.assertEqual(core_ids, sorted(core_ids, key=order_index.__getitem__))
        self.assertEqual(non_core_ids, sorted(non_core_ids, key=order_index.__getitem__))

        # Functions remain unique across the union.
        union_fns = [fn for _, _, fn in core_scenarios] + [fn for _, _, fn in non_core_scenarios]
        self.assertEqual(len(union_fns), len(set(union_fns)))

        with self.assertRaises(ValueError):
            run_scenarios.select_scenarios(all_scenarios, core=True, non_core=True)

        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            run_scenarios.main(["--core", "--non-core"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())

    def test_zero_alias_shell_scenarios(self) -> None:
        shells: list[str] = []

        for py in sorted(SCENARIOS_DIR.glob("*_scenarios.py")):
            src = py.read_text(encoding="utf-8")
            shells.extend(find_alias_shell_scenarios(src, py.name))

        self.assertEqual(shells, [], f"1-line alias shell scenarios forbidden: {shells}")

    def test_guard_catches_forged_alias_shell_and_runtime_budget_violations(self) -> None:
        """Self-proof: forged alias shells, >90 CLI calls, and hard-fuse wall-clock MUST fail."""
        forged_shell = (
            "def scenario_fake_alias(h):\n"
            "    '''alias'''\n"
            "    scenario_real_one(h)\n"
        )
        self.assertEqual(len(find_alias_shell_scenarios(forged_shell, "forged_scenarios.py")), 1)

        # Track A: deterministic CLI call hard ceiling (> 90 fails)
        self.assertIsNone(run_scenarios.check_scenario_runtime_budget("S1", cli_calls=90, elapsed_ms=100.0, budget_scale=1.0))
        with self.assertRaises(run_scenarios.ScenarioBudgetError):
            run_scenarios.check_scenario_runtime_budget("S1", cli_calls=91, elapsed_ms=100.0, budget_scale=1.0)
        ids = {sid for sid, _, _ in run_scenarios.build_all_scenarios()}
        self.assertNotIn("R5-Patch-P1", ids)
        self.assertEqual(set(run_scenarios.LEGACY_CLI_CALL_CEILINGS), {"V3-STATUS-1", "V3-B3-1"})
        for sid in ("R5-Patch-P1a", "R5-Patch-P1b", "R5-Patch-P1c"):
            self.assertIn(sid, ids - run_scenarios.CORE_SCENARIO_IDS)
            with self.assertRaises(run_scenarios.ScenarioBudgetError):
                run_scenarios.check_scenario_runtime_budget(sid, cli_calls=91, elapsed_ms=100, budget_scale=1)
            with self.assertRaises(run_scenarios.ScenarioBudgetError):
                run_scenarios.check_scenario_runtime_budget(sid, cli_calls=90, elapsed_ms=8001, budget_scale=1)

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
            limit_ms = 2000.0 if os.name == "nt" else 1500.0
            for force_thread in modes:
                for label, blocker_fn in (
                    ("sleep", lambda _h: time.sleep(3.0)),
                    (
                        "subproc",
                        lambda _h: subprocess.run(
                            [sys.executable, "-c", "import time; time.sleep(3.0)"],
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
                        limit_ms,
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
        child_sleep = 2.2 if is_win else 1.0
        hard_fuse_ms = 350.0 if is_win else 180.0
        post_wait = 2.3 if is_win else 1.1
        max_elapsed = 1.8 if is_win else 0.85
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
