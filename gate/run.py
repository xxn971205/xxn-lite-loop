#!/usr/bin/env python3
"""Cross-platform gate runner for xxn-lite-loop (pure stdlib, macOS & Windows)."""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_DIR = REPO_ROOT / "gate" / "checker"
SCENARIOS_SCRIPT = REPO_ROOT / "gate" / "scenarios" / "run_scenarios.py"
EXHAUSTIVE_SCRIPT = REPO_ROOT / "gate" / "exhaustive" / "explore.py"

FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {"xxn_lite_loop", "engine", "loop", "schema", "store"}
)
REQUIRED_CHECKER_FILES: tuple[str, ...] = (
    "indep_checker.py",
    "test_counterexamples.py",
)
STDLIB_ALLOWED: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}
CHECKER_ALLOWED_BY_RELPATH: dict[str, frozenset[str]] = {
    "indep_checker.py": STDLIB_ALLOWED,
    "test_counterexamples.py": STDLIB_ALLOWED | {"indep_checker"},
}

LANES: tuple[str, ...] = (
    "boundary",
    "unit",
    "checker",
    "core-scenarios",
    "scenarios",
    "exhaustive",
)

PROFILES: dict[str, tuple[str, ...]] = {
    "fast": ("boundary", "unit", "checker"),
    "full": ("boundary", "unit", "checker", "scenarios", "exhaustive"),
}


@dataclass(frozen=True)
class LaneResult:
    lane: str
    passed: bool
    elapsed_s: float
    detail: str = ""


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _check_import_target(
    rel_path: str,
    lineno: int,
    root_module: str,
    allowed: frozenset[str] | None,
    errors: list[str],
) -> None:
    if root_module in FORBIDDEN_IMPORTS:
        errors.append(
            f"{rel_path}:{lineno}: 禁止导入被测实现模块 '{root_module}'"
        )
        return
    if allowed is not None and root_module not in allowed:
        errors.append(
            f"{rel_path}:{lineno}: 禁止导入非白名单模块 '{root_module}'"
        )


def check_checker_boundary(checker_dir: Path) -> list[str]:
    """Validate that gate/checker/ stays strictly isolated from xxn_lite_loop."""
    target_dir = Path(checker_dir)
    errors: list[str] = []

    if not target_dir.is_dir():
        return [f"checker 目录不存在: {target_dir}"]

    for req_name in REQUIRED_CHECKER_FILES:
        if not (target_dir / req_name).is_file():
            errors.append(f"缺少必需的独立检查器文件: {req_name}")

    py_files = sorted(target_dir.rglob("*.py"))
    for py_file in py_files:
        rel_path = py_file.relative_to(target_dir).as_posix()
        allowed = CHECKER_ALLOWED_BY_RELPATH.get(rel_path, STDLIB_ALLOWED)
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            errors.append(f"{rel_path}: 无法解析 Python 源码: {exc}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    _check_import_target(rel_path, node.lineno, root, allowed, errors)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    forbidden_hit = False
                    if node.module:
                        root = node.module.split(".", 1)[0]
                        if root in FORBIDDEN_IMPORTS:
                            errors.append(
                                f"{rel_path}:{node.lineno}: 禁止相对导入被测实现模块 '{root}'"
                            )
                            forbidden_hit = True
                    for alias in node.names:
                        alias_root = alias.name.split(".", 1)[0]
                        if alias_root in FORBIDDEN_IMPORTS:
                            errors.append(
                                f"{rel_path}:{node.lineno}: 禁止相对导入被测实现模块 '{alias_root}'"
                            )
                            forbidden_hit = True
                    if allowed is not None and not forbidden_hit:
                        errors.append(
                            f"{rel_path}:{node.lineno}: 独立检查器禁止相对导入"
                        )
                    continue

                if node.module:
                    root = node.module.split(".", 1)[0]
                    _check_import_target(rel_path, node.lineno, root, allowed, errors)
                else:
                    for alias in node.names:
                        root = alias.name.split(".", 1)[0]
                        _check_import_target(rel_path, node.lineno, root, allowed, errors)

    return errors


def _run_subprocess(cmd: list[str]) -> tuple[bool, str]:
    proc = subprocess.run(cmd, cwd=REPO_ROOT, env=_subprocess_env(), check=False)
    if proc.returncode != 0:
        return False, f"exit code {proc.returncode}"
    return True, "ok"


def _run_lane(lane: str) -> LaneResult:
    print(f"=== [gate] lane: {lane} ===", flush=True)
    start = time.perf_counter()

    if lane == "boundary":
        errors = check_checker_boundary(CHECKER_DIR)
        elapsed = time.perf_counter() - start
        if errors:
            for err in errors:
                print(f"  ERROR: {err}", file=sys.stderr)
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail=f"{len(errors)} violation(s)")
        print("  boundary check passed (gate/checker/ isolated).", flush=True)
        return LaneResult(lane=lane, passed=True, elapsed_s=elapsed, detail="isolated")

    if lane == "unit":
        ok, detail = _run_subprocess(
            [sys.executable, "-m", "unittest", "discover", "-s", "gate/tests", "-p", "test_*.py", "-v"]
        )
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "checker":
        script = CHECKER_DIR / "test_counterexamples.py"
        if not script.is_file():
            elapsed = time.perf_counter() - start
            print(f"  ERROR: 缺少独立检查器反例测试文件: {script}", file=sys.stderr)
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="missing test_counterexamples.py")
        ok, detail = _run_subprocess([sys.executable, str(script)])
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "core-scenarios":
        if not SCENARIOS_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'core-scenarios' 尚未接入（等待 PR 2 添加 {SCENARIOS_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        ok, detail = _run_subprocess([sys.executable, str(SCENARIOS_SCRIPT), "--core"])
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "scenarios":
        if not SCENARIOS_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'scenarios' 尚未接入（等待 PR 2 添加 {SCENARIOS_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        ok, detail = _run_subprocess([sys.executable, str(SCENARIOS_SCRIPT)])
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "exhaustive":
        if not EXHAUSTIVE_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'exhaustive' 尚未接入（等待 PR 2 添加 {EXHAUSTIVE_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        ok, detail = _run_subprocess([sys.executable, str(EXHAUSTIVE_SCRIPT)])
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    return LaneResult(lane=lane, passed=False, elapsed_s=time.perf_counter() - start, detail=f"unknown lane: {lane}")


def _print_summary(results: list[LaneResult]) -> None:
    total_s = sum(r.elapsed_s for r in results)
    all_passed = all(r.passed for r in results)
    print("\n=== [gate] summary ===", flush=True)
    for res in results:
        status = "PASS" if res.passed else "FAIL"
        suffix = f" ({res.detail})" if res.detail else ""
        print(f"  {status:4s}  {res.lane:<16s}  {res.elapsed_s:6.2f}s{suffix}", flush=True)
    verdict = "PASS" if all_passed else "FAIL"
    print(f"OVERALL: {verdict} ({len(results)} lane(s), {total_s:.2f}s)", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gate/run.py",
        description="Unified gate runner for xxn-lite-loop",
    )
    parser.add_argument(
        "profile",
        nargs="?",
        choices=tuple(PROFILES.keys()),
        help="Gate profile to run (fast or full)",
    )
    parser.add_argument(
        "--lane",
        choices=LANES,
        help="Run a single gate lane",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_lanes",
        help="List available profiles and lanes",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_lanes:
        print("Profiles:")
        for name, lanes in PROFILES.items():
            print(f"  {name:<8s} -> {', '.join(lanes)}")
        print("Lanes:")
        for lane in LANES:
            print(f"  {lane}")
        return 0

    if args.profile and args.lane:
        parser.error("cannot specify both a profile and --lane")
    if not args.profile and not args.lane:
        parser.error("specify a profile (fast|full), --lane <name>, or --list")

    target_lanes = (args.lane,) if args.lane else PROFILES[args.profile]
    results = [_run_lane(lane) for lane in target_lanes]
    _print_summary(results)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
