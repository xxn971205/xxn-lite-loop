#!/usr/bin/env python3
"""Cross-platform parallel unit test runner for xxn-lite-loop (pure stdlib)."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.cli_worker import is_cold_spawn_enabled, scrub_hermetic_env, temporary_fsync_mode

DEFAULT_TESTS_DIR = REPO_ROOT / "gate" / "tests"

# Durability, file locking, installation and process isolation keep real flushes.
FSYNC_REAL_MODULES = frozenset({
    "test_write_log", "test_write_log_cache_and_r1_regressions", "test_file_locks",
    "test_reconcile", "test_installer_and_update_check", "test_self_host_upgrade",
    "test_packaging_and_installers", "test_cli_worker", "test_unit_runner",
    "test_gate_local_and_jobs", "test_hooks_e2e", "test_hooks_powershell_e2e",
    "test_hooks_protocol_e2e", "test_hooks_fastpath_bench", "test_scenario_budget_guard",
    "test_command_split_and_commit_stages", "test_pr_create", "test_receipt_resume",
    "test_follow_v3", "test_init_and_config_template", "test_external_first_order",
    "test_host_sessions_and_baseline_reconcile", "test_patrol_v3", "test_http_etag_cache",
    "test_cold_machine_takeover",
})

MIN_UNIT_JOBS = 1
CI_DEFAULT_MAX_UNIT_JOBS = 4
LOCAL_DEFAULT_MAX_UNIT_JOBS = 8
MAX_UNIT_JOBS = 8
DEFAULT_BUCKET_TIMEOUT_SECONDS = 600.0

# Scheduling hints for wall-clock microbenchmark modules that must execute in an
# exclusive serial tail bucket after all parallel worker buckets have exited.
SERIAL_MODULES: tuple[str, ...] = ("test_control_plane_read_perf_and_retry", "test_hooks_fastpath_bench")

# Measured local seconds. Unregistered files still run with the median weight.
MODULE_WEIGHT_SECONDS: dict[str, float] = {
    "test_mainline_behind_conflict_loop": 35.875,
    "test_hooks_e2e": 33.537,
    "test_hooks_protocol_e2e": 24.105,
    "test_cli_worker": 20.756,
    "test_health_gate": 12.271,
    "test_record_schema_hardening": 8.872,
    "test_init_and_config_template": 17.703,
    "test_cold_machine_takeover": 8.323,
    "test_replan_and_rework": 2.447,
    "test_delivery_handoff": 8.452,
    "test_verification_history": 9.4,
    "test_verification_protocol": 10.0,
    "test_claim_and_unit_auth": 7.206,
    "test_status_json": 0.761,
    "test_self_host_upgrade": 10.338,
    "test_scenario_budget_guard": 5.289,
    "test_command_split_and_commit_stages": 5.105,
    "test_brief_protocol_decoupling": 4.723,
    "test_pr_create": 4.657,
    "test_unit_runner": 4.473,
    "test_worktree_gc": 10.330,
    "test_stop_snapshot_and_paused_closure": 1.340,
    "test_follow_v3": 2.398,
    "test_external_follow": 8.0,
    "test_d4_ade_reconcile_and_stop_release": 9.084,
    "test_retro_redact_and_apply": 3.783,
    "test_phase3_r5": 0.994,
    "test_d5_wakeup_and_bootstrap": 0.727,
    "test_reconcile": 3.519,
    "test_claim_marker_and_session_context": 3.372,
    "test_registered_main_checkout_and_role_table": 3.148,
    "test_mainline_pending_recovery_and_stoploss_close": 2.520,
    "test_external_first_order": 1.393,
    "test_scaffold_and_boundary": 2.348,
    "test_pre_merge_combo_probe": 2.190,
    "test_installer_and_update_check": 1.944,
    "test_per_repo_owner_e2e": 1.934,
    "test_packaging_and_installers": 1.923,
    "test_pr_hydration_edges_and_contract": 1.781,
    "test_receipt_resume": 1.719,
    "test_req6_templates_and_design": 1.513,
    "test_reconcile_regressions": 1.512,
    "test_guard_matrix": 1.464,
    "test_gate_local_and_jobs": 1.429,
    "test_write_log": 1.291,
    "test_loop_help": 1.284,
    "test_brief_no_workdir_contract": 1.274,
    "test_skills_catalog_and_methods": 1.148,
    "test_pr2d_acceptance_hardening": 1.129,
    "test_atomic_merge_and_hydration": 0.944,
    "test_retro_notes": 0.869,
    "test_review_blocking_items_and_curated_51": 0.756,
    "test_brief_legacy_workdir_auth": 0.730,
    "test_forge_http": 0.722,
    "test_host_sessions_and_baseline_reconcile": 0.714,
    "test_baseline_forward_sync_and_deleted_landing": 0.693,
    "test_pr4b_self_discovery_and_help_4states": 0.630,
    "test_self_discovery_public_entry": 0.606,
    "test_onboarding_docs": 0.582,
    "test_remote_path_sanitization": 0.575,
    "test_outbound_redact": 0.20,
    "test_write_log_cache_and_r1_regressions": 0.521,
    "test_mainline_merge": 5.576,
    "test_config_layers": 0.488,
    "test_public_surface_parity": 0.488,
    "test_anti_rot_inventories": 0.477,
    "test_desktop_capabilities": 0.1,
    "test_desktop_config": 0.3,
    "test_desktop_apply": 0.5,
    "test_desktop_issue": 0.1,
    "test_desktop_observe": 0.1,
    "test_desktop_retro": 0.1,
    "test_desktop_repos": 0.4,
    "test_telemetry_containment_and_scientific_retro": 0.447,
    "test_mainline_landing_gate": 0.397,
    "test_receipt_reviews_and_hydration": 0.375,
    "test_forge_github": 0.316,
    "test_retro_cli_and_guard": 0.313,
    "test_forge_merge_anti_drift": 0.312,
    "test_phase5_fast_lane_and_close": 0.306,
    "test_patrol_zero_token_and_guardrails": 0.287,
    "test_stage2_single_switch_and_i3_rework": 0.286,
    "test_brief_replay_full_body": 0.281,
    "test_issue_and_pr_ownership": 0.278,
    "test_baseline_branch_creation": 0.261,
    "test_patrol_perf_and_d2": 0.247,
    "test_forge_gitlab": 0.236,
    "test_portable_protocol": 0.233,
    "test_forge_contract": 0.231,
    "test_pr_hydration_receipt_ruling": 0.217,
    "test_repo_dot_loop": 1.243,
    "test_repo_dot_loop_boundary": 0.661,
    "test_repo_scope_and_patrol_isolation": 0.3,
    "test_two_tier_concurrency": 0.3,
    "test_offline_repos": 0.198,
    "test_patrol_v3": 0.189,
    "test_drill_identity_scope": 0.167,
    "test_follow_media_v32": 0.159,
    "test_i5_paths": 0.146,
    "test_forge_cli_wiring": 0.146,
    "test_body_hash_canonical": 0.145,
    "test_repo_bootstrap_and_retirement": 0.143,
    "test_http_etag_cache": 0.085,
    "test_follow_poll_and_send_v32": 0.084,
    "test_retro_metrics_and_report": 0.072,
    "test_single_issue_isolation_and_early_checks": 0.071,
    "test_doctor_host_yaml": 0.040,
    "test_pr3_cli_friction_and_migrated_checks": 0.033,
    "test_multi_repo_forge_delegation": 0.012,
    "test_onboarding_entry": 0.011,
    "test_gitlab_probe": 0.009,
    "test_hooks_powershell_e2e": 0.004,
    "test_fs_fixtures": 0.003,
}

WINDOWS_REMAINING_MODULE_SCALE = 5.47
WINDOWS_MODULE_WEIGHT_OVERRIDES = {
    "test_mainline_behind_conflict_loop": 125.000,
    # Estimates after switching ordinary CLI calls in init, follow and req6 to in-process.
    "test_init_and_config_template": 68.0,
    "test_cli_worker": 66.640,
    "test_hooks_powershell_e2e": 62.855,
    "test_atomic_merge_and_hydration": 53.338,
    "test_worktree_gc": 50.656,
    "test_health_gate": 43.246,
    "test_delivery_handoff": 40.973,
    "test_d4_ade_reconcile_and_stop_release": 37.450,
    "test_cold_machine_takeover": 35.807,
    "test_self_host_upgrade": 30.280,
    "test_record_schema_hardening": 29.700,
    "test_claim_and_unit_auth": 29.023,
    "test_packaging_and_installers": 27.883,
    "test_brief_legacy_workdir_auth": 26.605,
    "test_mainline_merge": 21.821,
    "test_receipt_resume": 21.341,
    "test_hooks_protocol_e2e": 20.355,
    "test_follow_v3": 16.0,
    "test_req6_templates_and_design": 10.0,
    "test_guard_matrix": 18.644,
    "test_d5_wakeup_and_bootstrap": 18.463,
    "test_scenario_budget_guard": 16.493,
    "test_hooks_e2e": 0.283,
}


def default_module_weights(*, is_windows: bool | None = None) -> dict[str, float]:
    windows = os.name == "nt" if is_windows is None else is_windows
    if windows:
        scaled = {k: v * WINDOWS_REMAINING_MODULE_SCALE for k, v in MODULE_WEIGHT_SECONDS.items()}
        return scaled | WINDOWS_MODULE_WEIGHT_OVERRIDES
    if shutil.which("pwsh"):
        return MODULE_WEIGHT_SECONDS | {"test_hooks_powershell_e2e": 35.0}
    return MODULE_WEIGHT_SECONDS.copy()


@dataclass(frozen=True)
class BucketPlan:
    index: int
    modules: tuple[str, ...]
    estimated_weight: float
    pending: tuple[str, ...] = ()


@dataclass(frozen=True)
class BucketResult:
    bucket_index: int
    modules: tuple[str, ...]
    discovered: tuple[str, ...]
    started: tuple[str, ...]
    stopped: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]
    expected_failures: tuple[str, ...]
    unexpected_successes: tuple[str, ...]
    failures: tuple[dict[str, str], ...]
    errors: tuple[dict[str, str], ...]
    loader_errors: tuple[str, ...]
    failed_tests: tuple[str, ...]
    tests_run: int
    elapsed_s: float
    returncode: int
    log_text: str
    protocol_errors: tuple[str, ...] = ()
    module_seconds: tuple[tuple[str, float], ...] = ()

    @property
    def passed(self) -> bool:
        return not self.integrity_errors()

    def integrity_errors(self) -> list[str]:
        errs: list[str] = list(self.protocol_errors)
        if self.returncode != 0:
            errs.append(f"bucket {self.bucket_index}: worker exited with code {self.returncode}")
        if self.loader_errors:
            errs.append(f"bucket {self.bucket_index}: loader errors ({len(self.loader_errors)})")
        if self.failed_tests:
            errs.append(
                f"bucket {self.bucket_index}: _FailedTest / load failure detected: {list(self.failed_tests)}"
            )
        if self.failures:
            errs.append(f"bucket {self.bucket_index}: test failures ({len(self.failures)})")
        if self.errors:
            errs.append(f"bucket {self.bucket_index}: test/fixture errors ({len(self.errors)})")
        if self.unexpected_successes:
            errs.append(
                f"bucket {self.bucket_index}: unexpected successes ({len(self.unexpected_successes)})"
            )
        discovered_counts = Counter(self.discovered)
        started_counts = Counter(self.started)
        stopped_counts = Counter(self.stopped)
        if discovered_counts != started_counts:
            missing = sorted((discovered_counts - started_counts).elements())
            extra = sorted((started_counts - discovered_counts).elements())
            errs.append(
                f"bucket {self.bucket_index}: discovered != started (missing={missing[:5]}, extra={extra[:5]})"
            )
        if started_counts != stopped_counts:
            missing = sorted((started_counts - stopped_counts).elements())
            extra = sorted((stopped_counts - started_counts).elements())
            errs.append(
                f"bucket {self.bucket_index}: started != stopped (missing={missing[:5]}, extra={extra[:5]})"
            )
        if self.tests_run != len(self.discovered):
            errs.append(
                f"bucket {self.bucket_index}: testsRun={self.tests_run} != discovered={len(self.discovered)}"
            )
        return errs


@dataclass(frozen=True)
class UnitRunSummary:
    jobs: int
    passed: bool
    elapsed_s: float
    modules: tuple[str, ...]
    discovered: tuple[str, ...]
    started: tuple[str, ...]
    stopped: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]
    total_failures: int
    total_errors: int
    integrity_errors: tuple[str, ...]
    buckets: tuple[BucketResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "jobs": self.jobs,
            "passed": self.passed,
            "elapsed_s": round(self.elapsed_s, 4),
            "modules": list(self.modules),
            "discovered_count": len(self.discovered),
            "started_count": len(self.started),
            "stopped_count": len(self.stopped),
            "skipped_count": len(self.skipped),
            "total_failures": self.total_failures,
            "total_errors": self.total_errors,
            "discovered": list(self.discovered),
            "started": list(self.started),
            "stopped": list(self.stopped),
            "skipped": [[tid, reason] for tid, reason in self.skipped],
            "integrity_errors": list(self.integrity_errors),
            "buckets": [
                {
                    "bucket_index": b.bucket_index,
                    "modules": list(b.modules),
                    "discovered_count": len(b.discovered),
                    "tests_run": b.tests_run,
                    "skipped_count": len(b.skipped),
                    "failures_count": len(b.failures),
                    "errors_count": len(b.errors),
                    "elapsed_s": round(b.elapsed_s, 4),
                    "returncode": b.returncode,
                    "passed": b.passed,
                    "integrity_errors": b.integrity_errors(),
                }
                for b in self.buckets
            ],
        }


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(AttributeError, OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def resolve_unit_jobs(
    cli_jobs: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cpu_count: int | None = None,
) -> int:
    return resolve_jobs(cli_jobs, "LOOP_UNIT_JOBS", "--unit-jobs", env=env, cpu_count=cpu_count)


def resolve_jobs(
    cli_jobs: int | None,
    env_key: str,
    flag: str,
    *,
    env: Mapping[str, str] | None = None,
    cpu_count: int | None = None,
) -> int:
    source = os.environ if env is None else env
    raw = source.get(env_key, "").strip()
    if cli_jobs is None and not raw:
        ci = any(source.get(k, "").strip().lower() in {"1", "true", "yes", "on"} for k in ("CI", "GITHUB_ACTIONS"))
        limit = CI_DEFAULT_MAX_UNIT_JOBS if ci else LOCAL_DEFAULT_MAX_UNIT_JOBS
        detected = os.cpu_count() if cpu_count is None else cpu_count
        return min(limit, max(MIN_UNIT_JOBS, detected or 1))

    label = flag if cli_jobs is not None else env_key
    value = cli_jobs if cli_jobs is not None else raw
    error = f"{label} must be an integer in {MIN_UNIT_JOBS}..{MAX_UNIT_JOBS}, got: {value!r}"
    try:
        jobs = cli_jobs if cli_jobs is not None else int(raw)
    except ValueError as exc:
        raise ValueError(error) from exc
    if type(jobs) is not int or not MIN_UNIT_JOBS <= jobs <= MAX_UNIT_JOBS:
        raise ValueError(error)
    return jobs


def discover_test_modules(tests_dir: Path = DEFAULT_TESTS_DIR, pattern: str = "test_*.py") -> list[str]:
    """Scan tests_dir for all test_*.py files in deterministic sorted order."""
    target = Path(tests_dir)
    if not target.is_dir():
        raise FileNotFoundError(f"tests directory does not exist: {target}")
    modules = sorted(path.stem for path in target.glob(pattern) if path.is_file())
    if not modules:
        raise ValueError(f"no test modules matching {pattern!r} found in {target}")
    if len(modules) != len(set(modules)):
        raise ValueError(f"duplicate test module names discovered in {target}")
    return modules


def _module_costs(modules: Sequence[str], weights: Mapping[str, float]) -> dict[str, float]:
    positive = [float(v) for v in weights.values() if v > 0.0]
    fallback = statistics.median(positive) if positive else 1.0
    return {m: float(weights.get(m, fallback)) for m in modules}


def weight_drift_warnings(
    elapsed: Mapping[str, float], weights: Mapping[str, float], first_wave: set[str], bucket_wall: float,
) -> list[str]:
    ranked = sorted(elapsed, key=lambda m: (-elapsed[m], m))
    costs = _module_costs(ranked, weights)
    total, estimated = sum(elapsed.values()), sum(costs.values())
    if total <= 0 or estimated <= 0:
        return []
    warnings = []
    for index, name in enumerate(ranked):
        seconds = elapsed[name]
        ratio = seconds * estimated / (total * max(costs[name], 1e-6 * estimated))
        late = index < len(first_wave) and name not in first_wave and seconds >= 0.15 * bucket_wall
        if (seconds >= 15 and ratio >= 3) or late:
            warnings.append(f"[WEIGHT-DRIFT-WARN] {name} elapsed={seconds:.2f}s "
                            f"share_ratio={ratio:.2f} first_wave={name in first_wave}")
    return warnings


def plan_buckets(
    modules: Sequence[str],
    jobs: int,
    *,
    weights: Mapping[str, float] | None = None,
    dynamic: bool = False,
) -> list[BucketPlan]:
    """Static LPT for scenario shards, or longest-first dispatch for parallel unit workers."""
    if not modules:
        raise ValueError("cannot plan buckets for an empty module list")
    if len(modules) != len(set(modules)):
        raise ValueError("duplicate modules in plan_buckets input")
    if isinstance(jobs, bool) or not isinstance(jobs, int) or not (MIN_UNIT_JOBS <= jobs <= MAX_UNIT_JOBS):
        raise ValueError(f"jobs must be an integer in {MIN_UNIT_JOBS}..{MAX_UNIT_JOBS}, got: {jobs!r}")

    weight_map = default_module_weights() if weights is None else weights
    costs = _module_costs(modules, weight_map)
    bucket_count = min(jobs, len(modules))
    if bucket_count == 1:
        ordered = tuple(sorted(modules))
        total_w = sum(costs.values())
        return [BucketPlan(index=0, modules=ordered, estimated_weight=total_w)]

    ranked = sorted(modules, key=lambda m: (-costs[m], m))
    if dynamic:
        pending = tuple(ranked[jobs:])
        return [BucketPlan(i, (m,), costs[m], pending) for i, m in enumerate(ranked[:jobs])]

    bucket_loads = [0.0 for _ in range(bucket_count)]
    bucket_mods: list[list[str]] = [[] for _ in range(bucket_count)]
    for mod in ranked:
        weight = costs[mod]
        target_idx = min(range(bucket_count), key=lambda i: (bucket_loads[i], i))
        bucket_mods[target_idx].append(mod)
        bucket_loads[target_idx] += weight

    plans: list[BucketPlan] = []
    for idx in range(bucket_count):
        # Preserve alphabetical discovery order inside each bucket.
        mods_in_order = tuple(sorted(bucket_mods[idx]))
        plans.append(BucketPlan(index=idx, modules=mods_in_order, estimated_weight=bucket_loads[idx]))
    return plans


def _probe_uv_dir(args: Sequence[str], base_env: Mapping[str, str]) -> str | None:
    uv_bin = shutil.which("uv", path=base_env.get("PATH"))
    if not uv_bin:
        return None
    try:
        proc = subprocess.run(
            [uv_bin, *args],
            env=dict(base_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def resolve_uv_cache_dir(base_env: Mapping[str, str]) -> str | None:
    """Resolve parent UV cache directory BEFORE overriding HOME/USERPROFILE."""
    explicit = base_env.get("UV_CACHE_DIR", "").strip()
    if explicit:
        return explicit
    probed = _probe_uv_dir(("cache", "dir"), base_env)
    if probed:
        return probed

    if os.name == "nt":
        local_app_data = base_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return str(Path(local_app_data) / "uv" / "cache")
        user_profile = base_env.get("USERPROFILE", "").strip()
        if user_profile:
            return str(Path(user_profile) / "AppData" / "Local" / "uv" / "cache")
        return None

    xdg_cache = base_env.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return str(Path(xdg_cache) / "uv")
    home = base_env.get("HOME", "").strip()
    if not home:
        return None
    home_path = Path(home)
    if sys.platform == "darwin":
        candidates = (home_path / "Library" / "Caches" / "uv", home_path / ".cache" / "uv")
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        return str(candidates[0])
    return str(home_path / ".cache" / "uv")


def resolve_uv_python_install_dir(base_env: Mapping[str, str]) -> str | None:
    """Resolve parent UV managed Python directory BEFORE overriding HOME/USERPROFILE."""
    explicit = base_env.get("UV_PYTHON_INSTALL_DIR", "").strip()
    if explicit:
        return explicit
    probed = _probe_uv_dir(("python", "dir"), base_env)
    if probed:
        return probed

    if os.name == "nt":
        local_app_data = base_env.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return str(Path(local_app_data) / "uv" / "python")
        user_profile = base_env.get("USERPROFILE", "").strip()
        if user_profile:
            return str(Path(user_profile) / "AppData" / "Local" / "uv" / "python")
        return None

    xdg_data = base_env.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return str(Path(xdg_data) / "uv" / "python")
    home = base_env.get("HOME", "").strip()
    if not home:
        return None
    return str(Path(home) / ".local" / "share" / "uv" / "python")


def build_worker_env(
    base_env: Mapping[str, str],
    bucket_root: Path,
    *,
    repo_root: Path = REPO_ROOT,
    tests_dir: Path = DEFAULT_TESTS_DIR,
    cold_spawn: bool = False,
    uv_cache_dir: str | None = None,
    uv_python_install_dir: str | None = None,
) -> dict[str, str]:
    """Construct an isolated per-bucket subprocess environment while preserving OS and UV essentials."""
    env = scrub_hermetic_env(base_env)
    if "GIT_CONFIG_COUNT" not in env:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsync", GIT_CONFIG_VALUE_0="none")

    bucket_home = bucket_root / "home"
    bucket_tmp = bucket_root / "tmp"
    bucket_home.mkdir(parents=True, exist_ok=True)
    bucket_tmp.mkdir(parents=True, exist_ok=True)

    if uv_cache_dir:
        env["UV_CACHE_DIR"] = uv_cache_dir
    if uv_python_install_dir:
        env["UV_PYTHON_INSTALL_DIR"] = uv_python_install_dir

    env["HOME"] = str(bucket_home)
    env["USERPROFILE"] = str(bucket_home)
    env["XXN_LOOP_HOME"] = str(bucket_home / ".xxn-loop")
    env["TMPDIR"] = str(bucket_tmp)
    env["TEMP"] = str(bucket_tmp)
    env["TMP"] = str(bucket_tmp)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if cold_spawn:
        env["LOOP_GATE_COLD_SPAWN"] = "1"

    required_paths = [str(repo_root), str(repo_root / "src"), str(tests_dir)]
    existing_py_path = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    seen: set[str] = set()
    for entry in [*required_paths, *existing_py_path]:
        if entry not in seen:
            seen.add(entry)
            merged.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(merged)
    return env


_WIN32_JOB_OBJECT_BASIC_ACCOUNTING_INFO = 1
_WIN32_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_WIN32_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _Win32JobBasicAccountingInfo(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


class _Win32JobBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _Win32IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _Win32JobExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _Win32JobBasicLimitInfo),
        ("IoInfo", _Win32IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win32_kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.QueryInformationJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _create_windows_job_for_process(proc: subprocess.Popen[Any]) -> int | None:
    """Attach a Windows worker subprocess to a dedicated Win32 Job Object so descendants are tracked."""
    if os.name != "nt":
        return None
    proc_handle = getattr(proc, "_handle", None)
    if not proc_handle:
        return None
    try:
        kernel32 = _win32_kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _Win32JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _WIN32_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(
            job,
            _WIN32_JOB_OBJECT_EXTENDED_LIMIT_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc_handle))):
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except (AttributeError, OSError, ValueError):
        return None


def _win32_job_active_processes(kernel32: Any, job_handle: int) -> int | None:
    info = _Win32JobBasicAccountingInfo()
    returned = ctypes.c_uint32(0)
    ok = kernel32.QueryInformationJobObject(
        ctypes.c_void_p(job_handle),
        _WIN32_JOB_OBJECT_BASIC_ACCOUNTING_INFO,
        ctypes.byref(info),
        ctypes.sizeof(info),
        ctypes.byref(returned),
    )
    if not ok:
        return None
    return int(info.ActiveProcesses)


def _reap_windows_job_object(job_handle: int, *, force_terminate: bool) -> None:
    """Terminate any lingering descendants in a Windows Job Object, wait until empty, then close handle."""
    kernel32 = _win32_kernel32()
    try:
        active = _win32_job_active_processes(kernel32, job_handle)
        if force_terminate or active is None or active > 0:
            kernel32.TerminateJobObject(ctypes.c_void_p(job_handle), 1)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                remaining = _win32_job_active_processes(kernel32, job_handle)
                if remaining == 0:
                    break
                time.sleep(0.02)
    finally:
        with contextlib.suppress(OSError, ValueError):
            kernel32.CloseHandle(ctypes.c_void_p(job_handle))


def _reap_exited_process_group(pgid: int, *, grace_s: float = 0.25) -> None:
    """Ensure no lingering same-pgrp descendants remain after a POSIX worker leader exits."""
    if os.name == "nt":
        return
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    if grace_s > 0:
        grace_deadline = time.monotonic() + min(grace_s, 0.25)
        while time.monotonic() < grace_deadline:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.01)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.02)


def terminate_process_tree(
    proc: subprocess.Popen[Any],
    *,
    grace_s: float = 1.0,
    job_handle: int | None = None,
) -> None:
    """Reap a worker process and its entire descendant tree on POSIX or Windows."""
    if os.name == "nt":
        still_alive = proc.poll() is None
        if job_handle is not None:
            with contextlib.suppress(AttributeError, OSError, ValueError):
                _reap_windows_job_object(job_handle, force_terminate=still_alive)
        if still_alive:
            if proc.poll() is None:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        check=False,
                    )
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
        return

    if proc.poll() is not None:
        _reap_exited_process_group(proc.pid, grace_s=min(grace_s, 0.25))
        return

    # Leader is still unreaped, so its PID/PGID cannot be recycled before proc.wait().
    # Always follow SIGTERM with SIGKILL on the process group so descendants that ignore
    # SIGTERM cannot survive after the leader exits.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    if grace_s > 0:
        time.sleep(min(grace_s, 0.25))
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5.0)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.02)


def _cleanup_directory(path: Path) -> None:
    for attempt in range(5):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt == 4:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(0.05 * (2**attempt))


def _iter_leaf_tests(suite: unittest.TestSuite | unittest.TestCase) -> list[unittest.TestCase]:
    leaves: list[unittest.TestCase] = []
    if isinstance(suite, unittest.TestSuite):
        for item in suite:
            leaves.extend(_iter_leaf_tests(item))
    else:
        leaves.append(suite)
    return leaves


def _is_loader_failed_test(test: object) -> bool:
    cls = type(test)
    if cls.__name__ in {"_FailedTest", "ModuleImportFailure"}:
        return True
    if cls.__module__ == "unittest.loader":
        return True
    test_id = test.id() if hasattr(test, "id") and callable(test.id) else ""
    return isinstance(test_id, str) and test_id.startswith("unittest.loader.")


class RecordingTestResult(unittest.TextTestResult):
    """TextTestResult subclass that records exact test lifecycle, skips, subTests, and fixture errors."""

    def __init__(self, stream: Any, descriptions: bool, verbosity: int) -> None:
        super().__init__(stream, descriptions, verbosity)
        self.started_ids: list[str] = []
        self.stopped_ids: list[str] = []
        self.skipped_records: list[list[str]] = []
        self.expected_failure_ids: list[str] = []
        self.unexpected_success_ids: list[str] = []
        self.failure_records: list[dict[str, str]] = []
        self.error_records: list[dict[str, str]] = []

    def startTest(self, test: unittest.TestCase) -> None:
        self.started_ids.append(test.id())
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        self.stopped_ids.append(test.id())
        super().stopTest(test)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        self.skipped_records.append([test.id(), str(reason)])
        super().addSkip(test, reason)

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addFailure(test, err)
        self.failure_records.append(
            {
                "test_id": test.id(),
                "kind": "failure",
                "detail": self._exc_info_to_string(err, test),
            }
        )

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        super().addError(test, err)
        is_holder = type(test).__name__ == "_ErrorHolder" or not isinstance(test, unittest.TestCase)
        test_id = test.id() if hasattr(test, "id") and callable(test.id) else str(test)
        self.error_records.append(
            {
                "test_id": str(test_id),
                "kind": "error_holder" if is_holder else "error",
                "detail": self._exc_info_to_string(err, test),
            }
        )

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            is_failure = issubclass(err[0], test.failureException)
            record = {
                "test_id": subtest.id(),
                "kind": "subtest_failure" if is_failure else "subtest_error",
                "detail": self._exc_info_to_string(err, test),
            }
            if is_failure:
                self.failure_records.append(record)
            else:
                self.error_records.append(record)

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addExpectedFailure(test, err)
        self.expected_failure_ids.append(test.id())

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self.unexpected_success_ids.append(test.id())


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def _take_pending(bucket_root: Path, pending: Sequence[str]) -> Iterator[str]:
    """Claim by exclusive directory creation, then record ownership before loading tests."""
    for index, module in enumerate(pending):
        marker = bucket_root.parent / f"pending_{index}"
        try:
            marker.mkdir()
        except FileExistsError:
            continue
        (bucket_root / marker.name).touch(exist_ok=False)
        yield module


def run_worker_plan(plan_file: Path) -> int:
    """Run assigned and claimed modules and emit exact JSON results."""
    _configure_utf8_stdio()
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    bucket_index = int(plan["bucket_index"])
    tests_dir = Path(plan["tests_dir"]).resolve()
    repo_root = Path(plan["repo_root"]).resolve()
    modules: list[str] = []
    result_file = Path(plan["result_file"]).resolve()

    for entry in (str(repo_root), str(repo_root / "src"), str(tests_dir)):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    start = time.perf_counter()
    loader = unittest.TestLoader()
    loader_errors: list[str] = []
    failed_tests: list[str] = []
    discovered_ids: list[str] = []

    runner = unittest.TextTestRunner(
        stream=sys.stdout,
        verbosity=2,
        resultclass=RecordingTestResult,
    )
    # A separate top-level run closes all fixtures before the next module is imported.
    results: list[RecordingTestResult] = []
    pending = _take_pending(plan_file.parent, plan.get("pending", ()))
    module_seconds = {}
    for name in chain(plan["modules"], pending):
        modules.append(name)
        t0 = time.perf_counter()
        real = name in FSYNC_REAL_MODULES or name.startswith(("test_write_log", "test_file_locks"))
        with temporary_fsync_mode(skip=not real and not is_cold_spawn_enabled()):
            try:
                suite = loader.loadTestsFromName(name)
            except BaseException as exc:
                loader_errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            for leaf in _iter_leaf_tests(suite):
                if _is_loader_failed_test(leaf):
                    failed_tests.append(leaf.id())
                else:
                    discovered_ids.append(leaf.id())
            result = runner.run(suite)
        assert isinstance(result, RecordingTestResult)
        results.append(result)
        module_seconds[name] = time.perf_counter() - t0
        print(f"[unit module] {name} elapsed={module_seconds[name]:.3f}s", flush=True)

    loader_errors.extend(loader.errors)
    elapsed_s = time.perf_counter() - start

    payload = {
        "bucket_index": bucket_index,
        "modules": modules,
        "discovered": discovered_ids,
        "started": [item for r in results for item in r.started_ids],
        "stopped": [item for r in results for item in r.stopped_ids],
        "skipped": [item for r in results for item in r.skipped_records],
        "expected_failures": [item for r in results for item in r.expected_failure_ids],
        "unexpected_successes": [item for r in results for item in r.unexpected_success_ids],
        "failures": [item for r in results for item in r.failure_records],
        "errors": [item for r in results for item in r.error_records],
        "loader_errors": loader_errors,
        "failed_tests": failed_tests,
        "tests_run": sum(r.testsRun for r in results),
        "elapsed_s": elapsed_s,
        "module_seconds": module_seconds,
    }
    _write_json_atomic(result_file, payload)

    ok = (
        all(r.wasSuccessful() for r in results)
        and not loader_errors
        and not failed_tests
        and not payload["failures"]
        and not payload["errors"]
        and not payload["unexpected_successes"]
        and Counter(discovered_ids) == Counter(payload["started"]) == Counter(payload["stopped"])
        and payload["tests_run"] == len(discovered_ids)
    )
    return 0 if ok else 1


def _parse_bucket_result(
    plan: BucketPlan,
    result_file: Path,
    log_file: Path,
    returncode: int,
    wall_elapsed_s: float,
    extra_protocol_errors: Sequence[str] = (),
) -> BucketResult:
    log_text = ""
    if log_file.is_file():
        with contextlib.suppress(OSError):
            log_text = log_file.read_text(encoding="utf-8", errors="replace")

    claimed = tuple(m for i, m in enumerate(plan.pending) if (result_file.parent / f"pending_{i}").exists())
    modules = plan.modules + claimed
    protocol_errors = list(extra_protocol_errors)
    if not result_file.is_file():
        protocol_errors.append(f"bucket {plan.index}: missing worker result JSON ({result_file.name})")
        return BucketResult(
            bucket_index=plan.index,
            modules=modules,
            discovered=(),
            started=(),
            stopped=(),
            skipped=(),
            expected_failures=(),
            unexpected_successes=(),
            failures=(),
            errors=(),
            loader_errors=(),
            failed_tests=(),
            tests_run=0,
            elapsed_s=wall_elapsed_s,
            returncode=returncode,
            log_text=log_text,
            protocol_errors=tuple(protocol_errors),
        )

    try:
        data = json.loads(result_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("result payload is not a JSON object")
    except (OSError, ValueError) as exc:
        protocol_errors.append(f"bucket {plan.index}: malformed worker result JSON: {exc}")
        return BucketResult(
            bucket_index=plan.index,
            modules=modules,
            discovered=(),
            started=(),
            stopped=(),
            skipped=(),
            expected_failures=(),
            unexpected_successes=(),
            failures=(),
            errors=(),
            loader_errors=(),
            failed_tests=(),
            tests_run=0,
            elapsed_s=wall_elapsed_s,
            returncode=returncode,
            log_text=log_text,
            protocol_errors=tuple(protocol_errors),
        )

    if data.get("bucket_index") != plan.index or tuple(data.get("modules", ())) != modules:
        protocol_errors.append(
            f"bucket {plan.index}: worker result modules/index mismatch "
            f"(got index={data.get('bucket_index')}, modules={data.get('modules')})"
        )

    return BucketResult(
        bucket_index=plan.index,
        modules=modules,
        discovered=tuple(str(x) for x in data.get("discovered", ())),
        started=tuple(str(x) for x in data.get("started", ())),
        stopped=tuple(str(x) for x in data.get("stopped", ())),
        skipped=tuple((str(item[0]), str(item[1])) for item in data.get("skipped", ())),
        expected_failures=tuple(str(x) for x in data.get("expected_failures", ())),
        unexpected_successes=tuple(str(x) for x in data.get("unexpected_successes", ())),
        failures=tuple(dict(item) for item in data.get("failures", ())),
        errors=tuple(dict(item) for item in data.get("errors", ())),
        loader_errors=tuple(str(x) for x in data.get("loader_errors", ())),
        failed_tests=tuple(str(x) for x in data.get("failed_tests", ())),
        tests_run=int(data.get("tests_run", 0)),
        elapsed_s=float(data.get("elapsed_s", wall_elapsed_s)),
        module_seconds=tuple(data.get("module_seconds", {}).items()),
        returncode=returncode,
        log_text=log_text,
        protocol_errors=tuple(protocol_errors),
    )


def verify_run_integrity(
    expected_modules: Sequence[str],
    buckets: Sequence[BucketResult],
) -> list[str]:
    """Validate global completeness across all buckets with zero tolerance for silent drops or duplicates."""
    errors: list[str] = []
    if not buckets:
        return ["no bucket results recorded"]

    seen_modules: list[str] = []
    all_discovered: list[str] = []
    all_started: list[str] = []
    all_stopped: list[str] = []

    for bucket in buckets:
        seen_modules.extend(bucket.modules)
        all_discovered.extend(bucket.discovered)
        all_started.extend(bucket.started)
        all_stopped.extend(bucket.stopped)
        errors.extend(bucket.integrity_errors())

    if Counter(seen_modules) != Counter(expected_modules):
        missing = sorted((Counter(expected_modules) - Counter(seen_modules)).elements())
        extra = sorted((Counter(seen_modules) - Counter(expected_modules)).elements())
        errors.append(f"module coverage mismatch (missing={missing}, extra={extra})")

    if not all_discovered:
        errors.append("zero unit tests discovered across all buckets")

    dup_discovered = [tid for tid, count in Counter(all_discovered).items() if count > 1]
    if dup_discovered:
        errors.append(f"duplicate test IDs reported across buckets: {sorted(dup_discovered)[:5]}")

    if Counter(all_discovered) != Counter(all_started) or Counter(all_started) != Counter(all_stopped):
        errors.append("aggregate discovered/started/stopped counters do not match")

    return errors


def _resolve_bucket_timeout(timeout_s: float | None, env: Mapping[str, str]) -> float:
    if timeout_s is not None:
        if timeout_s <= 0:
            raise ValueError(f"bucket timeout must be positive, got: {timeout_s!r}")
        return float(timeout_s)
    raw = env.get("LOOP_UNIT_BUCKET_TIMEOUT")
    if raw is not None and raw.strip() != "":
        try:
            parsed = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f"LOOP_UNIT_BUCKET_TIMEOUT must be a positive number, got: {raw!r}") from exc
        if parsed <= 0:
            raise ValueError(f"LOOP_UNIT_BUCKET_TIMEOUT must be a positive number, got: {raw!r}")
        return parsed
    return DEFAULT_BUCKET_TIMEOUT_SECONDS


def _execute_phase_plans(
    phase_plans: Sequence[BucketPlan],
    *,
    run_root: Path,
    env_source: Mapping[str, str],
    resolved_repo_root: Path,
    resolved_tests_dir: Path,
    cold_spawn: bool,
    uv_cache_dir: str | None,
    uv_python_install_dir: str | None,
    timeout_s: float,
    results_by_index: dict[int, BucketResult],
) -> None:
    """Launch all buckets in one phase, wait/reap every worker tree before returning."""
    active: list[tuple[BucketPlan, subprocess.Popen[Any], Path, Path, Any, float, list[int | None]]] = []
    try:
        for plan in phase_plans:
            bucket_root = run_root / f"bucket_{plan.index}"
            bucket_root.mkdir(parents=True, exist_ok=True)
            plan_file = bucket_root / "plan.json"
            result_file = bucket_root / "result.json"
            log_file = bucket_root / "worker.log"

            _write_json_atomic(
                plan_file,
                {
                    "bucket_index": plan.index,
                    "tests_dir": str(resolved_tests_dir),
                    "repo_root": str(resolved_repo_root),
                    "modules": list(plan.modules),
                    "pending": plan.pending,
                    "result_file": str(result_file),
                },
            )
            worker_env = build_worker_env(
                env_source,
                bucket_root,
                repo_root=resolved_repo_root,
                tests_dir=resolved_tests_dir,
                cold_spawn=cold_spawn,
                uv_cache_dir=uv_cache_dir,
                uv_python_install_dir=uv_python_install_dir,
            )
            cmd = [
                sys.executable,
                "-B",
                "-m",
                "gate.unit_runner",
                "--worker-plan",
                str(plan_file),
            ]
            popen_kwargs: dict[str, Any] = {
                "cwd": str(resolved_repo_root),
                "env": worker_env,
                "stdin": subprocess.DEVNULL,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True

            log_handle = log_file.open("w", encoding="utf-8", errors="replace")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    **popen_kwargs,
                )
            except BaseException:
                log_handle.close()
                raise
            job_slot: list[int | None] = [_create_windows_job_for_process(proc)]
            active.append((plan, proc, result_file, log_file, log_handle, time.perf_counter(), job_slot))

        remaining = list(active)
        while remaining:
            still_running: list[tuple[BucketPlan, subprocess.Popen[Any], Path, Path, Any, float, list[int | None]]] = []
            for entry in remaining:
                plan, proc, result_file, log_file, log_handle, started_at, job_slot = entry
                rc = proc.poll()
                now = time.perf_counter()
                if rc is not None:
                    job_handle = job_slot[0]
                    job_slot[0] = None
                    terminate_process_tree(proc, job_handle=job_handle)
                    log_handle.close()
                    results_by_index[plan.index] = _parse_bucket_result(
                        plan,
                        result_file,
                        log_file,
                        rc,
                        now - started_at,
                    )
                elif now - started_at >= timeout_s:
                    job_handle = job_slot[0]
                    job_slot[0] = None
                    terminate_process_tree(proc, job_handle=job_handle)
                    log_handle.close()
                    final_rc = proc.returncode if proc.returncode is not None else -1
                    results_by_index[plan.index] = _parse_bucket_result(
                        plan,
                        result_file,
                        log_file,
                        final_rc,
                        now - started_at,
                        extra_protocol_errors=(
                            f"bucket {plan.index}: timed out after {timeout_s:.1f}s (process tree reaped)",
                        ),
                    )
                else:
                    still_running.append(entry)
            remaining = still_running
            if remaining:
                time.sleep(0.05)
    finally:
        for _plan, proc, _result_file, _log_file, log_handle, _started_at, job_slot in active:
            job_handle = job_slot[0]
            job_slot[0] = None
            if proc.poll() is None or job_handle is not None:
                with contextlib.suppress(BaseException):
                    terminate_process_tree(proc, job_handle=job_handle)
            with contextlib.suppress(BaseException):
                log_handle.close()


def run_unit_suite(
    *,
    jobs: int | None = None,
    tests_dir: Path = DEFAULT_TESTS_DIR,
    repo_root: Path = REPO_ROOT,
    cold_spawn: bool = False,
    bucket_timeout_s: float | None = None,
    weights: Mapping[str, float] | None = None,
    base_env: Mapping[str, str] | None = None,
    modules: Sequence[str] | None = None,
    serial_modules: Sequence[str] | None = None,
    replay_logs: bool = True,
    stream: Any = None,
    err_stream: Any = None,
) -> UnitRunSummary:
    """Discover, partition, execute, verify, and clean up the unit test suite."""
    env_source = os.environ if base_env is None else base_env
    effective_jobs = resolve_unit_jobs(jobs, env=env_source)
    timeout_s = _resolve_bucket_timeout(bucket_timeout_s, env_source)
    out = sys.stdout if stream is None else stream
    err_out = (sys.stderr if stream is None else stream) if err_stream is None else err_stream

    resolved_tests_dir = Path(tests_dir).resolve()
    resolved_repo_root = Path(repo_root).resolve()
    target_modules = list(modules) if modules is not None else discover_test_modules(resolved_tests_dir)
    if not target_modules:
        raise ValueError("cannot plan buckets for an empty module list")
    if len(target_modules) != len(set(target_modules)):
        raise ValueError("duplicate modules in run_unit_suite input")

    serial_set = set(SERIAL_MODULES if serial_modules is None else serial_modules)
    hit_serial_modules = sorted(m for m in target_modules if m in serial_set)
    parallel_modules = [m for m in target_modules if m not in serial_set]

    has_serial_tail = False
    if effective_jobs == 1 or not parallel_modules:
        plans = plan_buckets(target_modules, 1, weights=weights)
        phases: list[list[BucketPlan]] = [plans]
        parallel_bucket_count = 1
    elif not hit_serial_modules:
        plans = plan_buckets(parallel_modules, effective_jobs, weights=weights, dynamic=True)
        phases = [plans]
        parallel_bucket_count = len(plans)
    else:
        parallel_plans = plan_buckets(parallel_modules, effective_jobs, weights=weights, dynamic=True)
        serial_template = plan_buckets(hit_serial_modules, 1, weights=weights)[0]
        serial_plan = BucketPlan(
            index=len(parallel_plans),
            modules=serial_template.modules,
            estimated_weight=serial_template.estimated_weight,
        )
        plans = [*parallel_plans, serial_plan]
        phases = [parallel_plans, [serial_plan]]
        has_serial_tail = True
        parallel_bucket_count = len(parallel_plans)

    # Resolve parent UV caches BEFORE overriding per-bucket HOME/USERPROFILE.
    uv_cache_dir = resolve_uv_cache_dir(env_source)
    uv_python_install_dir = resolve_uv_python_install_dir(env_source)

    run_root = Path(tempfile.mkdtemp(prefix="loop_unit_runner_"))
    start_all = time.perf_counter()
    results_by_index: dict[int, BucketResult] = {}

    try:
        for phase_plans in phases:
            _execute_phase_plans(
                phase_plans,
                run_root=run_root,
                env_source=env_source,
                resolved_repo_root=resolved_repo_root,
                resolved_tests_dir=resolved_tests_dir,
                cold_spawn=cold_spawn,
                uv_cache_dir=uv_cache_dir,
                uv_python_install_dir=uv_python_install_dir,
                timeout_s=timeout_s,
                results_by_index=results_by_index,
            )
    finally:
        _cleanup_directory(run_root)

    ordered_buckets = tuple(results_by_index[p.index] for p in plans)
    elapsed_all = time.perf_counter() - start_all
    integrity_errors = verify_run_integrity(target_modules, ordered_buckets)

    all_discovered = tuple(tid for b in ordered_buckets for tid in b.discovered)
    all_started = tuple(tid for b in ordered_buckets for tid in b.started)
    all_stopped = tuple(tid for b in ordered_buckets for tid in b.stopped)
    all_skipped = tuple(item for b in ordered_buckets for item in b.skipped)
    total_failures = sum(len(b.failures) for b in ordered_buckets)
    total_errors = sum(len(b.errors) + len(b.loader_errors) + len(b.failed_tests) for b in ordered_buckets)

    summary = UnitRunSummary(
        jobs=effective_jobs,
        passed=not integrity_errors,
        elapsed_s=elapsed_all,
        modules=tuple(target_modules),
        discovered=all_discovered,
        started=all_started,
        stopped=all_stopped,
        skipped=all_skipped,
        total_failures=total_failures,
        total_errors=total_errors,
        integrity_errors=tuple(integrity_errors),
        buckets=ordered_buckets,
    )

    if replay_logs:
        for bucket in ordered_buckets:
            print(
                f"--- [unit bucket {bucket.bucket_index}/{len(ordered_buckets)}] "
                f"{len(bucket.modules)} module(s), {bucket.tests_run} test(s), "
                f"{len(bucket.skipped)} skipped, {bucket.elapsed_s:.2f}s ---",
                file=out,
                flush=True,
            )
            if bucket.log_text:
                out.write(bucket.log_text)
                if not bucket.log_text.endswith("\n"):
                    out.write("\n")
                out.flush()

    if len(ordered_buckets) == 1:
        mode_label = "serial"
    elif has_serial_tail:
        mode_label = f"parallel({parallel_bucket_count} buckets + 1 serial)"
    else:
        mode_label = f"parallel({len(ordered_buckets)} buckets)"
    print(
        f"[unit-runner] mode={mode_label} jobs={effective_jobs} "
        f"modules={len(target_modules)} discovered={len(all_discovered)} "
        f"run={len(all_started)} skipped={len(all_skipped)} "
        f"failures={total_failures} errors={total_errors} elapsed={elapsed_all:.2f}s",
        file=out,
        flush=True,
    )
    for bucket in ordered_buckets:
        status = "PASS" if bucket.passed else "FAIL"
        print(
            f"  bucket {bucket.bucket_index}: {status}  "
            f"modules={len(bucket.modules):2d}  tests={bucket.tests_run:3d}  "
            f"skipped={len(bucket.skipped):2d}  elapsed={bucket.elapsed_s:6.2f}s",
            file=out,
            flush=True,
        )
    if parallel_bucket_count > 1:
        parallel = ordered_buckets[:parallel_bucket_count]
        for warning in weight_drift_warnings(
            dict(chain.from_iterable(b.module_seconds for b in parallel)),
            default_module_weights() if weights is None else weights,
            {b.modules[0] for b in parallel if b.modules},
            max(b.elapsed_s for b in parallel),
        ):
            print(warning, file=out, flush=True)
    if integrity_errors:
        print("[unit-runner] INTEGRITY / EXECUTION ERRORS:", file=err_out, flush=True)
        for err in integrity_errors:
            print(f"  ERROR: {err}", file=err_out, flush=True)

    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gate.unit_runner",
        description="Cross-platform file-bucketed unit test runner for xxn-lite-loop.",
    )
    parser.add_argument(
        "--jobs",
        "--unit-jobs",
        dest="unit_jobs",
        type=int,
        default=None,
        help=f"Worker process count ({MIN_UNIT_JOBS}..{MAX_UNIT_JOBS}; default: LOOP_UNIT_JOBS or CPU count capped at 8 locally and 4 in CI)",
    )
    parser.add_argument(
        "--tests-dir",
        type=Path,
        default=DEFAULT_TESTS_DIR,
        help="Directory containing test_*.py modules (default: gate/tests)",
    )
    parser.add_argument(
        "--cold-spawn",
        action="store_true",
        help="Set LOOP_GATE_COLD_SPAWN=1 in worker environments",
    )
    parser.add_argument(
        "--bucket-timeout",
        type=float,
        default=None,
        help=f"Per-bucket timeout in seconds (default: LOOP_UNIT_BUCKET_TIMEOUT or {int(DEFAULT_BUCKET_TIMEOUT_SECONDS)})",
    )
    parser.add_argument(
        "--summary-json",
        type=Path,
        default=None,
        help="Optional path to write full JSON summary (discovered/started/stopped/skipped/buckets)",
    )
    parser.add_argument(
        "--quiet-logs",
        action="store_true",
        help="Suppress per-bucket verbose log replay when all buckets pass",
    )
    parser.add_argument(
        "--worker-plan",
        type=Path,
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.worker_plan is not None:
        return run_worker_plan(args.worker_plan)

    try:
        effective_jobs = resolve_unit_jobs(args.unit_jobs)
        _resolve_bucket_timeout(args.bucket_timeout, os.environ)
    except ValueError as exc:
        parser.error(str(exc))

    summary = run_unit_suite(
        jobs=effective_jobs,
        tests_dir=args.tests_dir,
        cold_spawn=args.cold_spawn,
        bucket_timeout_s=args.bucket_timeout,
        replay_logs=not args.quiet_logs,
    )
    if args.quiet_logs and not summary.passed:
        for bucket in summary.buckets:
            if not bucket.passed and bucket.log_text:
                sys.stdout.write(bucket.log_text)
                if not bucket.log_text.endswith("\n"):
                    sys.stdout.write("\n")
        sys.stdout.flush()

    if args.summary_json is not None:
        args.summary_json.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(args.summary_json, summary.to_dict())

    return 0 if summary.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
