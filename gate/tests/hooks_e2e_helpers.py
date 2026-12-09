"""Shared helpers and fixtures for 5.10 guard hook E2E tests."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

POSIX_HOOK = SRC_DIR / "xxn_lite_loop" / "hooks" / "loop-guard.sh"
PS_HOOK = SRC_DIR / "xxn_lite_loop" / "hooks" / "loop-guard.ps1"

B1_BLOCKED_COMMANDS: tuple[str, ...] = (
    "git push origin --delete feat",
    "git push origin -d feat",
    "git push origin :feat",
    "git push origin +HEAD:loopwork/a",
    "git push origin HEAD:refs/heads/loop/x",
    "git push origin HEAD:refs/heads/main",
    "git push --branches origin",
    'git commit -m "Closes #1"',
)

PS_OBFUSCATION_COMMANDS: tuple[str, ...] = (
    "g`h issue comment 1",
    'iex "git status"',
    "& $tool pr merge 1",
    "Start-Process gh -ArgumentList 'pr merge 1'",
    "powershell -enc SQBFAFgA",
)

ARGV_ECHO_CASES: tuple[str, ...] = (
    "",
    'a "b" c',
    "hello world",
    "中文 搭档",
    "C:\\foo\\",
    "C:\\foo bar\\",
)

FALSE_POSITIVE_PYPROJECT = (
    "[project]\n"
    'name = "other-app"\n'
    'description = "integrates with xxn-lite-loop"\n'
    'dependencies = ["xxn-lite-loop"]\n'
    "\n"
    "[tool.other]\n"
    'name = "xxn-lite-loop"\n'
)

MULTILINE_FALSE_POSITIVE_PYPROJECT = (
    "[project]\n"
    'name = "integration-example"\n'
    'readme = """\n'
    "Example config:\n"
    'name = "xxn-lite-loop"\n'
    '"""\n'
    "notes = '''\n"
    "name = 'xxn-lite-loop'\n"
    "'''\n"
)

SAME_LINE_MULTILINE_TRUE_PYPROJECT = (
    "[project]\n"
    'description = """one-line # triple quotes"""\n'
    "summary = '''single-line # triple quotes'''\n"
    'name = "xxn-lite-loop"\n'
)

_WIN_ARGV_ECHO_CS = r"""
using System;
using System.Text;

public static class Program {
    private static void AppendJson(StringBuilder sb, string s) {
        sb.Append('"');
        foreach (char c in s) {
            if (c == '\\') sb.Append("\\\\");
            else if (c == '"') sb.Append("\\\"");
            else if (c == '\n') sb.Append("\\n");
            else if (c == '\r') sb.Append("\\r");
            else if (c == '\t') sb.Append("\\t");
            else if (c < 0x20) sb.AppendFormat("\\u{0:x4}", (int)c);
            else sb.Append(c);
        }
        sb.Append('"');
    }

    public static int Main(string[] args) {
        var enc = new UTF8Encoding(false);
        var sb = new StringBuilder();
        sb.Append('[');
        for (int i = 0; i < args.Length; i++) {
            if (i > 0) sb.Append(',');
            AppendJson(sb, args[i]);
        }
        sb.Append(']');
        byte[] bytes = enc.GetBytes(sb.ToString());
        using (var stdout = Console.OpenStandardOutput()) {
            stdout.Write(bytes, 0, bytes.Length);
            stdout.Flush();
        }
        return 0;
    }
}
"""


def resolve_loop_exe() -> str:
    candidate = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("loop")
    if found:
        return found
    raise AssertionError("console script 'loop' not found alongside sys.executable or on PATH")


def available_posix_shells() -> list[tuple[str, str]]:
    if os.name == "nt":
        return []
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for name in ("sh", "bash", "zsh"):
        exe = shutil.which(name)
        if not exe and Path(f"/bin/{name}").is_file():
            exe = f"/bin/{name}"
        if exe and exe not in seen_paths:
            seen_paths.add(exe)
            found.append((name, exe))
    return found


def available_powershell_shells() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    candidates = ("powershell.exe", "pwsh") if os.name == "nt" else ("pwsh",)
    for name in candidates:
        exe = shutil.which(name)
        if exe:
            norm = os.path.normcase(os.path.realpath(exe))
            if norm not in seen_paths:
                seen_paths.add(norm)
                found.append((name, exe))
    return found


def base_env(
    loop_home: Path | None,
    *,
    loop_bin: str | None = None,
    include_loop_on_path: bool = False,
    clear_path: bool = False,
    extra: dict[str, str | None] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "XXN_LOOP_BIN",
        "XXN_LOOP_HOME",
        "XXN_LOOP_SESSION_ROOT",
        "XXN_LOOP_GUARD_COMMAND",
        "XXN_LOOP_GUARD_PROTOCOL",
        "XXN_LOOP_GUARD_TIMEOUT_SECONDS",
        "XXN_LOOP_GUARD_INTERNAL_TIMEOUT_SECONDS",
        "XXN_LOOP_GUARD_HARD_DEADLINE",
        "XXN_LOOP_HOOK_STRICT",
        "LOOP_STORE",
        "LOOP_CONFIG",
    ):
        env.pop(k, None)

    if loop_home is not None:
        env["XXN_LOOP_HOME"] = str(loop_home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    if clear_path:
        env["PATH"] = ""
    elif include_loop_on_path:
        loop_dir = str(Path(resolve_loop_exe()).parent)
        cur_path = env.get("PATH", "")
        env["PATH"] = f"{loop_dir}{os.pathsep}{cur_path}" if cur_path else loop_dir

    if loop_bin is not None:
        env["XXN_LOOP_BIN"] = loop_bin

    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return env


def run_posix_hook(
    shell_exe: str,
    hook_path: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [shell_exe, str(hook_path), *args],
        cwd=str(cwd),
        env=env,
        input=stdin_bytes,
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        capture_output=True,
        check=False,
    )


def run_ps_hook(
    ps_exe: str,
    hook_path: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [ps_exe, "-NoProfile"]
    if os.name == "nt":
        cmd.extend(["-ExecutionPolicy", "Bypass"])
    cmd.extend(["-File", str(hook_path), *args])
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_bytes,
        stdin=subprocess.DEVNULL if stdin_bytes is None else None,
        capture_output=True,
        check=False,
    )


def decode_utf8(raw: bytes) -> str:
    return raw.decode("utf-8", errors="strict")


def setup_workspace_dirs(root: Path) -> dict[str, Path]:
    loop_home = root / "loop-home"
    similar_outside = root / "loop-home-other"
    outside = root / "outside-proj"
    stage_dir = loop_home / "work" / "team+api-1" / "3.1#1" / "team+api"
    follow_dir = loop_home / "work" / "team+api-1" / "跟进#1" / "team+api"
    partner_dir = loop_home / "roles" / "搭档"
    for d in (loop_home, similar_outside, outside, stage_dir, follow_dir, partner_dir):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "loop_home": loop_home,
        "similar_outside": similar_outside,
        "outside": outside,
        "stage": stage_dir,
        "follow": follow_dir,
        "partner": partner_dir,
    }


def create_posix_argv_echo_stub(target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    py_file = target_dir / "argv_echo.py"
    py_file.write_text(
        "import json, sys\n"
        "sys.stdout.buffer.write(json.dumps(sys.argv[1:], ensure_ascii=False).encode('utf-8'))\n",
        encoding="utf-8",
    )
    wrapper = target_dir / "argv-echo"
    wrapper.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_file))} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def create_windows_argv_echo_stub(target_dir: Path) -> Path | None:
    if os.name != "nt":
        return create_posix_argv_echo_stub(target_dir)
    ps51 = shutil.which("powershell.exe")
    if not ps51:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    cs_file = target_dir / "argv_echo.cs"
    exe_file = target_dir / "argv-echo.exe"
    build_ps1 = target_dir / "build_echo.ps1"
    cs_file.write_text(_WIN_ARGV_ECHO_CS.strip() + "\n", encoding="utf-8")
    build_ps1.write_text(
        "$src = [System.IO.File]::ReadAllText($args[0], [System.Text.Encoding]::UTF8)\n"
        "Add-Type -TypeDefinition $src -OutputType ConsoleApplication -OutputAssembly $args[1] -ErrorAction Stop\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [ps51, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(build_ps1), str(cs_file), str(exe_file)],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not exe_file.is_file():
        raise AssertionError(
            f"Failed to compile Windows argv-echo.exe: rc={res.returncode} "
            f"stderr={res.stderr.decode('utf-8', errors='replace')}"
        )
    return exe_file
