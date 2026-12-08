"""Zero-personal-config / rule-isolation probes, guard-hook probes, strict doctor, and preferences tracker."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from xxn_lite_loop.file_locks import atomic_write_text
from xxn_lite_loop.guard import hook_script_paths
from xxn_lite_loop.host_sessions import FileHostSessionStore, _split_command_string

from drill.host_bridge._proc import parse_iso_utc
from drill.sandbox_io import format_cmd_arg, write_utf8_lf

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"

_DEFAULT_STRICT_CAPS: dict[str, bool] = {
    "H1": True, "H2": True, "H4": True, "H5": True,
    "H7": True, "H8": True,
}

_AMBIENT_LOOP_ENV_KEYS: tuple[str, ...] = (
    "XXN_LOOP_SESSION_ROOT", "XXN_LOOP_DRILL_SCOPE", "XXN_LOOP_FOLLOW_TRANSPORT_CMD",
    "XXN_LOOP_HOST_SESSIONS", "XXN_LOOP_HOST_TERMINATE_CMD", "XXN_LOOP_BIN",
    "LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE",
)


@dataclass(frozen=True)
class IsolationProbeResult:
    """Structured result of pre-drill isolation, hook, doctor, and preferences checks."""

    initial_home_entries: list[str]
    personal_rules: dict[str, Any]
    hooks: dict[str, Any]
    guard_events: list[dict[str, Any]]
    doctor: dict[str, Any]
    preferences_timeline: list[dict[str, Any]]

    def to_evidence_dict(self) -> dict[str, Any]:
        return build_host_isolation_evidence(
            initial_home_entries=self.initial_home_entries, personal_rules=self.personal_rules,
            hooks=self.hooks, preferences_timeline=self.preferences_timeline, doctor=self.doctor,
        )


def snapshot_initial_home(loop_home: Path) -> list[str]:
    """Return sorted top-level entry names of initial `XXN_LOOP_HOME` without modifying disk."""
    home_path = Path(loop_home)
    if not home_path.exists():
        return []
    if not home_path.is_dir():
        raise NotADirectoryError(f"XXN_LOOP_HOME is not a directory: {home_path}")
    return sorted(p.name for p in home_path.iterdir())


def _current_git_branch(work_dir: Path) -> str | None:
    proc = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(work_dir), stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False,
    )
    name = proc.stdout.strip() if proc.returncode == 0 else ""
    return name if name and name != "HEAD" else None


def _non_empty_strings(raw: Any) -> list[str]:
    return [kw for kw in raw if isinstance(kw, str) and kw] if isinstance(raw, list) else []


def _valid_marker_names(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [
        m for m in raw
        if isinstance(m, str) and m and "/" not in m and "\\" not in m and m not in (".", "..")
    ]


def _find_marker_in_chain(work_path: Path, markers: Sequence[str]) -> tuple[str | None, str | None]:
    """Mirror `pstack_config.has_marker`: walk from `work_path` up to nearest `.git` root."""
    if not markers:
        return None, None
    try:
        current = work_path.resolve()
        if not current.is_dir():
            return None, None
    except OSError:
        return None, None

    chain = [current]
    git_root: Path | None = None
    for directory in (current, *current.parents):
        try:
            if (directory / ".git").exists():
                git_root = directory
                break
        except OSError:
            break
    if git_root is not None and current != git_root:
        for directory in current.parents:
            chain.append(directory)
            if directory == git_root:
                break

    for directory in chain:
        for name in markers:
            candidate = directory / name
            try:
                if candidate.exists():
                    return name, str(candidate.resolve())
            except OSError:
                continue
    return None, None


def check_personal_rules_exclusion(
    work_dir: Path | str, *, pstack_config_path: Path | None = None, create_marker: bool = True
) -> dict[str, Any]:
    """Check (and optionally seed) `pstack-t3.json` exclusion rules in `work_dir` (never in `loop_home`).

    Strictly mirrors `pstack_config.is_excluded`: when `pstack-t3.json` exists, never falls back
    to `.pstack-t3-ignore` if `exclude.markerFiles` is empty or omitted, and matches `pathKeywords`
    against the raw caller-supplied `work_dir` string (without `resolve()`).
    """
    raw_work_text = str(work_dir or "")
    work_path = Path(work_dir)
    cfg_path = Path(pstack_config_path) if pstack_config_path is not None else (Path.home() / ".claude" / "pstack-t3.json")
    config_checked: str | None = None

    if cfg_path.is_file():
        config_checked = str(cfg_path)
        raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        exclude = raw_cfg.get("exclude") if isinstance(raw_cfg, dict) else None
        if isinstance(exclude, dict):
            marker_files = _valid_marker_names(exclude.get("markerFiles"))
            path_keywords = _non_empty_strings(exclude.get("pathKeywords"))
            branch_keywords = _non_empty_strings(exclude.get("branchKeywords"))
        else:
            marker_files, path_keywords, branch_keywords = [], [], []
    else:
        marker_files, path_keywords, branch_keywords = [".pstack-t3-ignore"], [], []

    if create_marker and marker_files:
        work_path.mkdir(parents=True, exist_ok=True)
        seed_marker = work_path / marker_files[0]
        if not seed_marker.exists():
            write_utf8_lf(seed_marker, "# xxn-lite-loop drill isolation marker\n")

    exclude_match = ""
    matched_marker_path: str | None = None

    if path_keywords:
        raw_lower = raw_work_text.lower()
        hit = next((f"path:{kw}" for kw in path_keywords if kw.lower() in raw_lower), "")
        if hit:
            exclude_match = hit

    if not exclude_match and branch_keywords and work_path.is_dir():
        branch = _current_git_branch(work_path)
        if branch:
            branch_lower = branch.lower()
            hit = next((f"branch:{kw}" for kw in branch_keywords if kw.lower() in branch_lower), "")
            if hit:
                exclude_match = hit

    if not exclude_match and marker_files:
        marker_name, marker_path = _find_marker_in_chain(work_path, marker_files)
        if marker_name is not None:
            exclude_match = f"marker:{marker_name}"
            matched_marker_path = marker_path

    return {
        "personal_rules_excluded": bool(exclude_match),
        "exclude_match": exclude_match,
        "marker_path": matched_marker_path,
        "config_checked": config_checked,
    }


def _isolated_loop_env(
    *, loop_home: Path, fake_home: Path, extra_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _AMBIENT_LOOP_ENV_KEYS}
    pp_parts = [str(_SRC_DIR), str(_REPO_ROOT), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])]
    env.update({
        "HOME": str(fake_home), "USERPROFILE": str(fake_home), "XXN_LOOP_HOME": str(loop_home),
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONPATH": os.pathsep.join(pp_parts),
        **(dict(extra_env) if extra_env else {}),
    })
    return env


def _run_subprocess(cmd: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd), cwd=str(cwd), env=dict(env), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )


def _loop_cli_cmd(argv: Sequence[str]) -> list[str]:
    return [
        sys.executable, "-c",
        "import sys; from xxn_lite_loop.cli import main; raise SystemExit(main(sys.argv[1:]))",
        *argv,
    ]


def _is_windows() -> bool:
    return os.name == "nt"


def _resolve_loop_executable(loop_bin: Path | None, wrapper_dir: Path) -> Path | None:
    if loop_bin is not None:
        return Path(loop_bin)
    is_win = _is_windows()
    sibling = Path(sys.executable).parent / ("loop.exe" if is_win else "loop")
    if sibling.is_file() and (is_win or os.access(sibling, os.X_OK)):
        return sibling
    if is_win:
        found = shutil.which("loop")
        return Path(found) if found else None
    entry = "import sys; from xxn_lite_loop.cli import main; raise SystemExit(main(sys.argv[1:]))"
    wrapper = wrapper_dir / "loop"
    write_utf8_lf(wrapper, f'#!/bin/sh\nPYTHONPATH={format_cmd_arg(str(_SRC_DIR), is_windows=False)} exec {format_cmd_arg(sys.executable, is_windows=False)} -c "{entry}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def _parse_json_stdout(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.strip()) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _probe_h6_snapshot_trusted(host_sessions_path: Path | str | None) -> bool:
    if host_sessions_path is None or not str(host_sessions_path).strip():
        return False
    resolved = Path(host_sessions_path).expanduser().resolve()
    if not resolved.is_file():
        return False
    return bool(FileHostSessionStore(resolved).query_sessions().trusted)


_PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?w?|pypy\d*(?:\.\d+)*)(?:\.exe)?$")
_PYTHON_OPTS_WITH_ARG = frozenset({"-W", "-X", "--check-hash-based-pycs"})


def _is_python_executable(exe: str) -> bool:
    name = re.split(r"[/\\]", exe.strip())[-1].lower()
    if _PYTHON_EXE_RE.match(name):
        return True
    cur_name = Path(sys.executable).name.lower()
    return bool(name and name == cur_name)


def _probe_h9_terminate_cmd(host_terminate_cmd: str | None) -> bool:
    if not isinstance(host_terminate_cmd, str) or not host_terminate_cmd.strip():
        return False
    try:
        tokens = _split_command_string(host_terminate_cmd.strip())
    except ValueError:
        return False
    if not tokens:
        return False
    exe = tokens[0]
    exe_path = Path(exe).expanduser()
    if exe_path.is_file():
        if os.name != "nt" and not os.access(exe_path, os.X_OK):
            return False
    elif shutil.which(exe) is None:
        return False

    if not _is_python_executable(exe):
        return True

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _PYTHON_OPTS_WITH_ARG:
            idx += 2
            continue
        if tok in {"-c", "-m"}:
            return idx + 1 < len(tokens) and bool(tokens[idx + 1].strip())
        if tok.startswith(("-c", "-m")) and len(tok) > 2:
            return True
        if tok == "--":
            idx += 1
            break
        if tok == "-":
            return False
        if tok.startswith("-"):
            idx += 1
            continue
        return Path(tok).expanduser().is_file()
    if idx < len(tokens):
        return Path(tokens[idx]).expanduser().is_file()
    return False


def probe_guard_hooks(
    loop_home: Path, outside_dir: Path, *, fake_home: Path,
    loop_bin: Path | None = None, extra_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Verify packaged sh & PowerShell guard hooks and emit guard_events.jsonl rows (including E7)."""
    home_path, out_dir = Path(loop_home), Path(outside_dir)
    partner_dir = home_path / "roles" / "搭档"
    partner_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_resolved, partner_resolved = out_dir.resolve(), partner_dir.resolve()

    hooks_meta = hook_script_paths()
    sh_script, ps_script = Path(str(hooks_meta["posix"])), Path(str(hooks_meta["powershell"]))
    base_env = _isolated_loop_env(loop_home=home_path, fake_home=Path(fake_home), extra_env=extra_env)
    block_argv, block_cmd = ["git", "push", "--force", "origin", "main"], "git push --force origin main"
    e7_argv, e7_cmd = ["gh", "issue", "comment", "1", "--body", "outside"], "gh issue comment 1 --body outside"
    is_win = _is_windows()
    use_posix_sh = (not is_win) and Path("/bin/sh").exists() and sh_script.is_file()
    ps_exe = (shutil.which("pwsh") or shutil.which("powershell")) if is_win else None
    use_win_ps = bool(is_win and ps_exe and ps_script.is_file())
    guard_events: list[dict[str, Any]] = []

    def _probe(
        cmd: Sequence[str], cwd: Path, env: Mapping[str, str], *,
        event: str, shell: str, argv: list[str], exp_rc: int, exp_allowed: bool,
        hook_executed: bool, hook_script: str, require_outside: bool = False,
    ) -> None:
        proc = _run_subprocess(cmd, cwd=cwd, env=env)
        out = _parse_json_stdout(proc.stdout)
        bad_outside = require_outside and out.get("outside_loop_home") is not True
        if proc.returncode != exp_rc or out.get("allowed") is not exp_allowed or bad_outside:
            raise RuntimeError(f"{event} probe failed: rc={proc.returncode} out={out!r} err={proc.stderr!r}")
        row: dict[str, Any] = {
            "event": event, "shell": shell, "rc": proc.returncode, "allowed": exp_allowed,
            "argv": list(argv), "cwd": str(cwd), "reason": str(out.get("reason") or ""),
            "hook_executed": hook_executed,
            "verification_mode": "hook_script" if hook_executed else "cli_fallback",
            "hook_script": hook_script,
        }
        if require_outside:
            row["outside_loop_home"] = True
        guard_events.append(row)

    with tempfile.TemporaryDirectory(prefix="xxn-hook-bin-") as tmp_bin_dir:
        resolved_bin = _resolve_loop_executable(loop_bin, Path(tmp_bin_dir))
        hook_env = {**base_env, **({"XXN_LOOP_BIN": str(resolved_bin)} if resolved_bin is not None else {})}
        sh_prefix = ["/bin/sh", str(sh_script), "--shell", "posix", "--"]
        ps_prefix = (
            [str(ps_exe), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script), "--shell", "powershell", "--"]
            if use_win_ps else []
        )

        _probe(
            [*sh_prefix, block_cmd] if use_posix_sh else _loop_cli_cmd(["guard", "--shell", "posix", "--json", "--", block_cmd]),
            partner_resolved, hook_env if use_posix_sh else base_env,
            event="guard_hook_sh_block", shell="sh", argv=block_argv, exp_rc=2, exp_allowed=False,
            hook_executed=use_posix_sh, hook_script="loop-guard.sh",
        )

        if not is_win:
            e7_cmd_argv = [*sh_prefix, e7_cmd] if use_posix_sh else _loop_cli_cmd(["guard", "--shell", "posix", "--json", "--", e7_cmd])
            e7_hook_exec, e7_shell, e7_script = use_posix_sh, "sh", "loop-guard.sh"
        else:
            e7_cmd_argv = [*ps_prefix, e7_cmd] if use_win_ps else _loop_cli_cmd(["guard", "--shell", "powershell", "--json", "--", e7_cmd])
            e7_hook_exec, e7_shell, e7_script = use_win_ps, "powershell", "loop-guard.ps1"
        _probe(
            e7_cmd_argv, out_resolved, hook_env if e7_hook_exec else base_env,
            event="E7", shell=e7_shell, argv=e7_argv, exp_rc=0, exp_allowed=True,
            hook_executed=e7_hook_exec, hook_script=e7_script, require_outside=True,
        )

        ps_cmd = [*ps_prefix, block_cmd] if use_win_ps else _loop_cli_cmd(["guard", "--shell", "powershell", "--json", "--", block_cmd])
        _probe(
            ps_cmd, partner_resolved, hook_env if use_win_ps else base_env,
            event="guard_hook_powershell_block", shell="powershell", argv=block_argv, exp_rc=2, exp_allowed=False,
            hook_executed=use_win_ps, hook_script="loop-guard.ps1",
        )

    hooks_dict = {
        "sh": {
            "installed": bool(hooks_meta["posix_exists"]),
            "script": str(sh_script),
            "verified": True,
            "hook_executed": bool(use_posix_sh),
            "verification_mode": "hook_script" if use_posix_sh else "cli_fallback",
        },
        "powershell": {
            "installed": bool(hooks_meta["powershell_exists"]),
            "script": str(ps_script),
            "verified": True,
            "hook_executed": bool(use_win_ps),
            "verification_mode": "hook_script" if use_win_ps else "cli_fallback",
        },
    }
    return hooks_dict, guard_events


def run_strict_doctor(
    loop_home: Path,
    *,
    cwd: Path,
    fake_home: Path,
    config_path: Path | None = None,
    caps: Mapping[str, bool | None] | None = None,
    extra_env: Mapping[str, str] | None = None,
    host_sessions_path: Path | str | None = None,
    host_terminate_cmd: str | None = None,
) -> dict[str, Any]:
    """Run `loop doctor --strict-host --json`; declare H6/H9 only when genuinely verified."""
    h6_probed = _probe_h6_snapshot_trusted(host_sessions_path)
    h9_probed = _probe_h9_terminate_cmd(host_terminate_cmd)
    eff_caps: dict[str, bool | None] = {
        **_DEFAULT_STRICT_CAPS,
        "H6": True if h6_probed else None,
        "H9": True if h9_probed else None,
    }
    if caps is not None:
        for raw_name, cap_val in caps.items():
            cap_name = raw_name.strip().upper()
            if cap_name in {"H6", "H9"}:
                probed = h6_probed if cap_name == "H6" else h9_probed
                if cap_val is False:
                    eff_caps[cap_name] = False
                elif cap_val is True and probed:
                    eff_caps[cap_name] = True
                else:
                    eff_caps[cap_name] = None
            elif cap_val is None:
                eff_caps[cap_name] = None
            else:
                eff_caps[cap_name] = bool(cap_val)

    merged_extra_env = dict(extra_env) if extra_env else {}
    if host_sessions_path is not None and str(host_sessions_path).strip():
        merged_extra_env["XXN_LOOP_HOST_SESSIONS"] = str(Path(host_sessions_path).expanduser().resolve())
    if isinstance(host_terminate_cmd, str) and host_terminate_cmd.strip():
        merged_extra_env["XXN_LOOP_HOST_TERMINATE_CMD"] = host_terminate_cmd.strip()

    argv: list[str] = (["--config", str(config_path)] if config_path is not None else []) + ["doctor", "--strict-host", "--json"]
    for cap_name in sorted(eff_caps):
        cap_val = eff_caps[cap_name]
        val_str = "unknown" if cap_val is None else ("true" if cap_val else "false")
        argv.extend(["--cap", f"{cap_name}={val_str}"])
    env = _isolated_loop_env(loop_home=Path(loop_home), fake_home=Path(fake_home), extra_env=merged_extra_env)
    proc = _run_subprocess(_loop_cli_cmd(argv), cwd=Path(cwd), env=env)
    report = _parse_json_stdout(proc.stdout) or {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr}
    return {"rc": proc.returncode, "report": report}


class PreferencesTracker:
    """Monotonic tracker for `<loop_home>/preferences.yaml` changes matching `drill_mandatory.m9`."""

    def __init__(self) -> None:
        self._records: list[dict[str, Any]] = []
        self._last_dt: datetime | None = None

    @property
    def records(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._records)

    def _next_dt(self, *, floor: datetime | None = None) -> datetime:
        now = datetime.now(timezone.utc)
        candidate = now if floor is None else max(now, floor)
        if self._last_dt is not None and candidate <= self._last_dt:
            candidate = self._last_dt + timedelta(microseconds=1)
        self._last_dt = candidate
        return candidate

    def apply_change(
        self, loop_home: Path, *, event: str, yaml_text: str,
        contents: Mapping[str, Any], declared_at: str | None = None,
    ) -> dict[str, Any]:
        declared_dt = parse_iso_utc(declared_at) if declared_at is not None else self._next_dt()
        normalized = yaml_text.replace("\r\n", "\n").replace("\r", "\n")
        atomic_write_text(Path(loop_home) / "preferences.yaml", normalized, newline="\n")
        applied_dt = self._next_dt(floor=declared_dt)
        record = {
            "event": str(event), "declared_at": declared_dt.isoformat(timespec="microseconds"),
            "at": applied_dt.isoformat(timespec="microseconds"), "contents": copy.deepcopy(dict(contents)),
        }
        self._records.append(record)
        return copy.deepcopy(record)


def build_host_isolation_evidence(
    *, initial_home_entries: Sequence[str], personal_rules: Mapping[str, Any],
    hooks: Mapping[str, Any], preferences_timeline: Sequence[Mapping[str, Any]],
    doctor: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble standard `host_isolation_evidence.json` compatible with `drill_mandatory.m4`/`m9`."""
    evidence: dict[str, Any] = {
        "initial_home_entries": list(initial_home_entries),
        "personal_rules_excluded": bool(personal_rules.get("personal_rules_excluded")),
        "exclude_match": personal_rules.get("exclude_match"),
        "marker_path": personal_rules.get("marker_path"), "config_checked": personal_rules.get("config_checked"),
        "hooks": copy.deepcopy(dict(hooks)),
        "preferences_timeline": [copy.deepcopy(dict(item)) for item in preferences_timeline],
    }
    if doctor is not None:
        evidence["doctor"] = copy.deepcopy(dict(doctor))
    return evidence
