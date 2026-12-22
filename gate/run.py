#!/usr/bin/env python3
"""Cross-platform gate runner for xxn-lite-loop (pure stdlib, macOS & Windows)."""

from __future__ import annotations

import argparse
import ast
import errno
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

if os.name == "nt":  # pragma: no cover - Windows-only import
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.cli_worker import scrub_hermetic_env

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
    "noncore-scenarios",
    "scenarios",
    "exhaustive",
)

PROFILES: dict[str, tuple[str, ...]] = {
    "fast": ("boundary", "unit", "checker", "core-scenarios"),
    "local": ("boundary", "unit", "checker", "scenarios"),
    "full": ("boundary", "unit", "checker", "scenarios", "exhaustive"),
}

EXHAUSTIVE_DEFAULT_SECONDS = 1500
LOCK_TARGET_ENV = "LOOP_GATE_LOCK_TARGET"
HELD_LOCK_ENV = "_LOOP_GATE_HELD_LOCK"
LOCK_FILE_PREFIX = "xxn-lite-loop-gate-"
_WINDOWS_LOCK_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class LaneResult:
    lane: str
    passed: bool
    elapsed_s: float
    detail: str = ""


@dataclass(frozen=True)
class WorktreeLock:
    target: str
    lock_hash: str
    lock_path: Path
    reentrant: bool


def _resolve_lock_target(
    target: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if target is not None:
        return Path(target)
    source_env = os.environ if env is None else env
    raw_target = source_env.get(LOCK_TARGET_ENV)
    if raw_target is not None and raw_target.strip() != "":
        return Path(raw_target.strip())
    return REPO_ROOT


def _darwin_canonical_path(real_path: str) -> str:
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    if f_getpath is None:
        return real_path
    probe = Path(real_path)
    tail: list[str] = []
    while True:
        try:
            fd = os.open(os.fspath(probe), os.O_RDONLY)
        except OSError:
            parent = probe.parent
            if parent == probe:
                return real_path
            tail.append(probe.name)
            probe = parent
            continue
        try:
            raw = fcntl.fcntl(fd, f_getpath, b"\x00" * 1024).split(b"\x00", 1)[0]
            canonical = os.fsdecode(raw)
        except OSError:
            return real_path
        finally:
            os.close(fd)
        if not canonical:
            return real_path
        if tail:
            return os.fspath(Path(canonical).joinpath(*reversed(tail)))
        return canonical


def _canonical_worktree_path(target: Path) -> str:
    real = os.path.realpath(os.fspath(target))
    if os.name != "nt" and sys.platform == "darwin":
        real = _darwin_canonical_path(real)
    return os.path.normcase(real)


def _worktree_lock_hash(canonical_path: str) -> str:
    return hashlib.sha256(canonical_path.encode("utf-8")).hexdigest()[:16]


def _worktree_lock_path(lock_hash: str) -> Path:
    return Path(tempfile.gettempdir()) / f"{LOCK_FILE_PREFIX}{lock_hash}.lock"


def _acquire_os_lock(
    fd: int,
    *,
    lock_path: Path,
    poll_interval: float = _WINDOWS_LOCK_POLL_SECONDS,
) -> None:
    if os.name != "nt":
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if not isinstance(exc, BlockingIOError) and exc.errno not in (
                errno.EACCES,
                errno.EAGAIN,
                getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
            ):
                raise
        print(f"=== [gate] waiting for worktree lock: {lock_path} ===", file=sys.stderr, flush=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return

    waited = False
    sleep_s = max(0.005, float(poll_interval))
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return
        except OSError as exc:
            if exc.errno not in (errno.EDEADLK, errno.EACCES, errno.EAGAIN):
                raise
            if not waited:
                waited = True
                print(
                    f"=== [gate] waiting for worktree lock: {lock_path} ===",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(sleep_s)


def _release_os_lock(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]


@contextmanager
def _worktree_gate_lock(
    target: Path | None = None,
    *,
    poll_interval: float = _WINDOWS_LOCK_POLL_SECONDS,
) -> Iterator[WorktreeLock]:
    resolved_target = _resolve_lock_target(target)
    canonical = _canonical_worktree_path(resolved_target)
    lock_hash = _worktree_lock_hash(canonical)
    lock_path = _worktree_lock_path(lock_hash)

    if os.environ.get(HELD_LOCK_ENV) == lock_hash:
        yield WorktreeLock(
            target=canonical,
            lock_hash=lock_hash,
            lock_path=lock_path,
            reentrant=True,
        )
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd: int | None = None
    locked = False
    prev_held: str | None = None
    env_updated = False
    try:
        fd = os.open(str(lock_path), open_flags, 0o666)
        _acquire_os_lock(fd, lock_path=lock_path, poll_interval=poll_interval)
        locked = True
        prev_held = os.environ.get(HELD_LOCK_ENV)
        os.environ[HELD_LOCK_ENV] = lock_hash
        env_updated = True
        yield WorktreeLock(
            target=canonical,
            lock_hash=lock_hash,
            lock_path=lock_path,
            reentrant=False,
        )
    finally:
        if env_updated:
            if prev_held is None:
                os.environ.pop(HELD_LOCK_ENV, None)
            else:
                os.environ[HELD_LOCK_ENV] = prev_held
        if locked and fd is not None:
            try:
                _release_os_lock(fd)
            finally:
                os.close(fd)
        elif fd is not None:
            os.close(fd)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _subprocess_env(*, cold_spawn: bool = False) -> dict[str, str]:
    env = scrub_hermetic_env(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if cold_spawn:
        env["LOOP_GATE_COLD_SPAWN"] = "1"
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


def check_src_checker_cochange(changed_paths: Iterable[str]) -> list[str]:
    has_src = has_checker = False
    for path in changed_paths:
        has_src |= path.startswith("src/")
        has_checker |= path.startswith("gate/checker/")
        if has_src and has_checker:
            return ["违反 AGENTS.md §2 同变更隔离要求，请将 src/ 与 gate/checker/ 拆为独立变更"]
    return []


def _changed_paths(base_sha: str | None, head_sha: str) -> Iterator[str]:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=REPO_ROOT).decode("utf-8", "surrogateescape")

    if base_sha is None:
        status = git("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
        yield from (entry[3:] for entry in status.split("\0") if entry)
        if git("rev-parse", "--is-shallow-repository").strip() == "true":
            return
        merge_base = subprocess.run(
            ["git", "merge-base", "refs/remotes/origin/main", "HEAD"],
            cwd=REPO_ROOT, capture_output=True,
        )
        if merge_base.returncode:
            return
        base_sha = merge_base.stdout.decode("ascii").strip()

    diff = git("diff", "--no-renames", "--name-only", "-z", base_sha, head_sha, "--")
    yield from diff.split("\0")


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


def _is_allowed_exhaustive_module(module_name: str) -> bool:
    if module_name == "xxn_lite_loop.store" or module_name.startswith("xxn_lite_loop.store."):
        return True
    if module_name == "gate.checker" or module_name.startswith("gate.checker."):
        return True
    root = module_name.split(".", 1)[0]
    if root in {"xxn_lite_loop", "gate"}:
        return False
    return root in STDLIB_ALLOWED


def check_exhaustive_boundary(exhaustive_script: Path) -> list[str]:
    """Validate that gate/exhaustive/explore.py imports only stdlib, gate.checker, and xxn_lite_loop.store."""
    script_path = Path(exhaustive_script)
    errors: list[str] = []

    if not script_path.is_file():
        return [f"缺少有界穷举脚本: {script_path}"]

    label = script_path.name
    try:
        source = script_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(script_path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return [f"{label}: 无法解析 Python 源码: {exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_exhaustive_module(alias.name):
                    errors.append(
                        f"{label}:{node.lineno}: 穷举器禁止导入非白名单模块 '{alias.name}'（仅允许标准库、gate.checker 与 xxn_lite_loop.store）"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                errors.append(f"{label}:{node.lineno}: 穷举器禁止相对导入")
                continue
            mod = node.module or ""
            if mod == "xxn_lite_loop":
                for alias in node.names:
                    if alias.name != "store":
                        errors.append(
                            f"{label}:{node.lineno}: 穷举器禁止从 xxn_lite_loop 导入 '{alias.name}'（仅允许 store）"
                        )
            elif mod == "gate":
                for alias in node.names:
                    if alias.name != "checker":
                        errors.append(
                            f"{label}:{node.lineno}: 穷举器禁止从 gate 导入 '{alias.name}'（仅允许 checker）"
                        )
            elif mod:
                if not _is_allowed_exhaustive_module(mod):
                    errors.append(
                        f"{label}:{node.lineno}: 穷举器禁止导入非白名单模块 '{mod}'（仅允许标准库、gate.checker 与 xxn_lite_loop.store）"
                    )
            else:
                for alias in node.names:
                    if not _is_allowed_exhaustive_module(alias.name):
                        errors.append(
                            f"{label}:{node.lineno}: 穷举器禁止导入非白名单模块 '{alias.name}'（仅允许标准库、gate.checker 与 xxn_lite_loop.store）"
                        )

    return errors


def _resolve_exhaustive_seconds(cli_seconds: int | None) -> int:
    if cli_seconds is not None:
        if cli_seconds < 1:
            raise ValueError(f"--exhaustive-seconds 必须为正整数，收到: {cli_seconds}")
        return cli_seconds
    raw_env = os.environ.get("LOOP_EXHAUSTIVE_SECONDS")
    if raw_env is not None and raw_env.strip() != "":
        try:
            parsed = int(raw_env.strip())
        except ValueError as exc:
            raise ValueError(f"LOOP_EXHAUSTIVE_SECONDS 必须为正整数，收到: {raw_env!r}") from exc
        if parsed < 1:
            raise ValueError(f"LOOP_EXHAUSTIVE_SECONDS 必须为正整数，收到: {raw_env!r}")
        return parsed
    return EXHAUSTIVE_DEFAULT_SECONDS


def _resolve_exhaustive_jobs(
    cli_jobs: int | None,
    *,
    env: Mapping[str, str] | None = None,
    check_env: bool = True,
) -> int | None:
    if cli_jobs is not None:
        if cli_jobs < 1:
            raise ValueError(f"--exhaustive-jobs 必须为正整数，收到: {cli_jobs}")
        return cli_jobs
    if not check_env:
        return None
    source_env = os.environ if env is None else env
    raw_env = source_env.get("LOOP_EXHAUSTIVE_JOBS")
    if raw_env is not None and raw_env.strip() != "":
        try:
            parsed = int(raw_env.strip())
        except ValueError as exc:
            raise ValueError(f"LOOP_EXHAUSTIVE_JOBS 必须为正整数，收到: {raw_env!r}") from exc
        if parsed < 1:
            raise ValueError(f"LOOP_EXHAUSTIVE_JOBS 必须为正整数，收到: {raw_env!r}")
        return None
    return None


def _resolve_unit_jobs(
    cli_jobs: int | None,
    *,
    env: Mapping[str, str] | None = None,
    check_env: bool = True,
) -> int | None:
    from gate.unit_runner import resolve_unit_jobs

    if cli_jobs is not None:
        return resolve_unit_jobs(cli_jobs, env=env)
    if not check_env:
        return None
    return resolve_unit_jobs(None, env=env)


def _run_subprocess(cmd: list[str], *, cold_spawn: bool = False) -> tuple[bool, str]:
    env = _subprocess_env(cold_spawn=True) if cold_spawn else _subprocess_env()
    proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False)
    if proc.returncode != 0:
        return False, f"exit code {proc.returncode}"
    return True, "ok"


def _run_lane(
    lane: str,
    *,
    exhaustive_seconds: int = EXHAUSTIVE_DEFAULT_SECONDS,
    exhaustive_jobs: int | None = None,
    unit_jobs: int | None = None,
    cold_spawn: bool = False,
    base_sha: str | None = None,
    head_sha: str = "HEAD",
) -> LaneResult:
    print(f"=== [gate] lane: {lane} ===", flush=True)
    start = time.perf_counter()

    if lane == "boundary":
        errors = check_checker_boundary(CHECKER_DIR) + check_exhaustive_boundary(EXHAUSTIVE_SCRIPT)
        try:
            errors.extend(check_src_checker_cochange(_changed_paths(base_sha, head_sha)))
        except (OSError, subprocess.CalledProcessError) as exc:
            errors.append(f"无法读取同变更隔离检查所需的 Git 路径清单: {exc}")
        elapsed = time.perf_counter() - start
        if errors:
            for err in errors:
                print(f"  ERROR: {err}", file=sys.stderr)
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail=f"{len(errors)} violation(s)")
        print("  boundary check passed (gate/checker/ & gate/exhaustive/ isolated).", flush=True)
        return LaneResult(lane=lane, passed=True, elapsed_s=elapsed, detail="isolated")

    if lane == "unit":
        effective_unit_jobs = _resolve_unit_jobs(unit_jobs, check_env=True)
        assert effective_unit_jobs is not None
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "gate.unit_runner",
            "--jobs",
            str(effective_unit_jobs),
        ]
        if cold_spawn:
            cmd.append("--cold-spawn")
        ok, detail = _run_subprocess(cmd, cold_spawn=cold_spawn)
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "checker":
        failures = []
        for name in ("test_counterexamples.py",):
            script = CHECKER_DIR / name
            if not script.is_file():
                failures.append(f"missing {name}")
                continue
            ok, detail = _run_subprocess([sys.executable, str(script)], cold_spawn=cold_spawn)
            if not ok:
                failures.append(f"{name}: {detail}")
        return LaneResult(lane, not failures, time.perf_counter() - start, "\n".join(failures))

    if lane == "core-scenarios":
        if not SCENARIOS_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'core-scenarios' 尚未接入（等待 PR 2 添加 {SCENARIOS_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        cmd = [sys.executable, str(SCENARIOS_SCRIPT), "--core"]
        if cold_spawn:
            cmd.append("--cold-spawn")
        ok, detail = _run_subprocess(cmd, cold_spawn=cold_spawn)
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "noncore-scenarios":
        if not SCENARIOS_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'noncore-scenarios' 尚未接入（等待 PR 2 添加 {SCENARIOS_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        cmd = [sys.executable, str(SCENARIOS_SCRIPT), "--non-core"]
        if cold_spawn:
            cmd.append("--cold-spawn")
        ok, detail = _run_subprocess(cmd, cold_spawn=cold_spawn)
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "scenarios":
        if not SCENARIOS_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'scenarios' 尚未接入（等待 PR 2 添加 {SCENARIOS_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        cmd = [sys.executable, str(SCENARIOS_SCRIPT)]
        if cold_spawn:
            cmd.append("--cold-spawn")
        ok, detail = _run_subprocess(cmd, cold_spawn=cold_spawn)
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    if lane == "exhaustive":
        if not EXHAUSTIVE_SCRIPT.is_file():
            elapsed = time.perf_counter() - start
            print(
                f"  ERROR: lane 'exhaustive' 尚未接入（等待 PR 2 添加 {EXHAUSTIVE_SCRIPT.relative_to(REPO_ROOT).as_posix()}）",
                file=sys.stderr,
            )
            return LaneResult(lane=lane, passed=False, elapsed_s=elapsed, detail="not wired (PR 2)")
        cmd = [sys.executable, str(EXHAUSTIVE_SCRIPT), "--seconds", str(exhaustive_seconds)]
        if exhaustive_jobs is not None:
            cmd.extend(["--jobs", str(exhaustive_jobs)])
        if cold_spawn:
            cmd.append("--cold-spawn")
        ok, detail = _run_subprocess(cmd, cold_spawn=cold_spawn)
        return LaneResult(lane=lane, passed=ok, elapsed_s=time.perf_counter() - start, detail=detail)

    return LaneResult(lane=lane, passed=False, elapsed_s=time.perf_counter() - start, detail=f"unknown lane: {lane}")


def _emit_fast_health_observe(total_s: float) -> None:
    """Emit offline non-blocking health observation at the tail of `fast` (never changes exit code)."""
    try:
        from gate.health_gate import observe_health

        _, _, line = observe_health(repo_root=REPO_ROOT, fast_seconds=total_s)
        print(line, flush=True)
    except Exception as exc:
        print(f"WARNING: health-check observe failed: {exc}", file=sys.stderr, flush=True)


def _print_summary(results: list[LaneResult]) -> float:
    total_s = sum(r.elapsed_s for r in results)
    all_passed = all(r.passed for r in results)
    print("\n=== [gate] summary ===", flush=True)
    for res in results:
        status = "PASS" if res.passed else "FAIL"
        suffix = f" ({res.detail})" if res.detail else ""
        print(f"  {status:4s}  {res.lane:<16s}  {res.elapsed_s:6.2f}s{suffix}", flush=True)
    verdict = "PASS" if all_passed else "FAIL"
    print(f"OVERALL: {verdict} ({len(results)} lane(s), {total_s:.2f}s)", flush=True)
    return total_s


def _git_revision(value: str) -> str:
    if not value.strip() or value.startswith("-"):
        raise argparse.ArgumentTypeError("expected a non-empty Git revision that does not start with '-'")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gate/run.py",
        description="Unified gate runner for xxn-lite-loop",
    )
    parser.add_argument(
        "profile",
        nargs="?",
        choices=tuple(PROFILES.keys()),
        help="Gate profile to run (fast, local, or full)",
    )
    parser.add_argument(
        "--lane",
        action="append",
        choices=LANES,
        help="Run one or more gate lanes in order (repeatable)",
    )
    parser.add_argument("--base-sha", type=_git_revision, help="Compare committed paths from this base instead of local changes")
    parser.add_argument("--head-sha", type=_git_revision, help="Commit to compare against --base-sha (default: HEAD)")
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_lanes",
        help="List available profiles and lanes",
    )
    parser.add_argument(
        "--exhaustive-seconds",
        type=int,
        default=None,
        help=f"Wall-clock budget in seconds for the exhaustive lane (default: LOOP_EXHAUSTIVE_SECONDS or {EXHAUSTIVE_DEFAULT_SECONDS})",
    )
    parser.add_argument(
        "--exhaustive-jobs",
        type=int,
        default=None,
        help="Worker process count for the exhaustive lane (default: LOOP_EXHAUSTIVE_JOBS, CI up to 15, or local <= 4)",
    )
    parser.add_argument(
        "--unit-jobs",
        type=int,
        default=None,
        help="Worker process count for the unit lane (1..8; default: LOOP_UNIT_JOBS or CPU count capped at 8 locally and 4 in CI)",
    )
    parser.add_argument(
        "--cold-spawn",
        action="store_true",
        help="Disable rotating CLI worker and spawn a fresh subprocess per CLI call",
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
        parser.error("specify a profile (fast|local|full), --lane <name>, or --list")

    target_lanes = tuple(dict.fromkeys(args.lane)) if args.lane else PROFILES[args.profile]
    if args.head_sha and not args.base_sha:
        parser.error("--head-sha requires --base-sha")
    if args.base_sha and "boundary" not in target_lanes:
        parser.error("--base-sha requires the boundary lane")
    try:
        exhaustive_seconds = _resolve_exhaustive_seconds(args.exhaustive_seconds)
        exhaustive_jobs = _resolve_exhaustive_jobs(
            args.exhaustive_jobs,
            check_env="exhaustive" in target_lanes,
        )
        unit_jobs = _resolve_unit_jobs(
            args.unit_jobs,
            check_env="unit" in target_lanes,
        )
    except ValueError as exc:
        parser.error(str(exc))

    lane_kwargs: dict[str, object] = {
        "exhaustive_seconds": exhaustive_seconds,
        "exhaustive_jobs": exhaustive_jobs,
    }
    if args.unit_jobs is not None:
        lane_kwargs["unit_jobs"] = unit_jobs
    if args.cold_spawn:
        lane_kwargs["cold_spawn"] = True
    if args.base_sha:
        lane_kwargs.update(base_sha=args.base_sha, head_sha=args.head_sha or "HEAD")
    with _worktree_gate_lock():
        results = [_run_lane(lane, **lane_kwargs) for lane in target_lanes]
        total_s = _print_summary(results)
        if args.profile == "fast":
            _emit_fast_health_observe(total_s)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
