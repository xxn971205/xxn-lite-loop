"""Fast Gate CI anti-bloat hard guards for black-box scenarios & runtime budgets (Checkup 2 §5)."""

from __future__ import annotations

import ast
import os
import sys
import tempfile
import time
import unittest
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
            base_scale = 3.0 if os.name == "nt" else 1.0
            self.assertEqual(run_scenarios.resolve_budget_scale(cold_spawn=False), base_scale)
            self.assertEqual(
                run_scenarios.resolve_budget_scale(cold_spawn=True),
                base_scale * run_scenarios.COLD_SPAWN_BUDGET_MULTIPLIER,
            )
        with mock.patch.dict(os.environ, {"LOOP_SCENARIO_BUDGET_SCALE": "2.5"}):
            self.assertEqual(run_scenarios.resolve_budget_scale(cold_spawn=True), 2.5)

    def test_live_runner_enforces_worker_cli_call_ceiling_and_real_hard_fuse_interruption(self) -> None:
        """Self-proof on the real runner: direct worker.run() calls count toward budget and hung scenarios abort promptly."""
        # No scenario module may bypass RotatingCliWorker by invoking `xxn_lite_loop` via subprocess.run
        for py in sorted(SCENARIOS_DIR.glob("*_scenarios.py")):
            src = py.read_text(encoding="utf-8")
            self.assertNotIn(
                '"-m", "xxn_lite_loop"',
                src,
                f"{py.name} must execute CLI via RotatingCliWorker instead of raw subprocess.run",
            )

        with tempfile.TemporaryDirectory() as td, RotatingCliWorker() as worker:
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

            # 2) Outer interruption: a hung scenario with 80ms hard fuse MUST be interrupted well before sleeping 2s
            if os.name != "nt":
                t0 = time.perf_counter()
                with self.assertRaises(run_scenarios.ScenarioBudgetError):
                    run_scenarios.run_scenario_with_budget(
                        "FORGED-HANG",
                        lambda _h: time.sleep(2.0),
                        h,
                        worker=worker,
                        budget_scale=1.0,
                        hard_fuse_ms=80.0,
                    )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 800.0, f"Hung scenario was not interrupted promptly ({elapsed_ms:.1f}ms)")


if __name__ == "__main__":
    unittest.main()
