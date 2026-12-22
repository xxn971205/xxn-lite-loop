"""Shared helpers and fixtures for 5.10 thin guard hook E2E tests."""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.cli_worker import scrub_hermetic_env
from gate.unit_runner import _create_windows_job_for_process, terminate_process_tree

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

ARGV_ECHO_CASES: tuple[str, ...] = (
    "",
    'a "b" c',
    "hello world",
    "中文 搭档",
    "C:\\foo\\",
    "C:\\foo bar\\",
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
    env = scrub_hermetic_env(os.environ)
    if loop_home is not None:
        env.update(HOME=str(loop_home.parent), USERPROFILE=str(loop_home.parent), XXN_LOOP_HOME=str(loop_home))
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


# The unmodified hook opens raw streams, so Console.SetIn/SetOut cannot redirect it.
_PS_HOST = r"""
class Console {
    static [bool] $IsInputRedirected = $true
    static [Text.Encoding] $InputEncoding
    static [Text.Encoding] $OutputEncoding
    static [IO.MemoryStream] $Source
    static [IO.MemoryStream] $Output
    static [IO.MemoryStream] $Errors
    static [IO.Stream] OpenStandardInput() { return [Console]::Source }
    static [IO.Stream] OpenStandardOutput() { return [Console]::Output }
    static [IO.Stream] OpenStandardError() { return [Console]::Errors }
}

$utf8 = [Text.UTF8Encoding]::new($false)
[System.Console]::InputEncoding = $utf8
[System.Console]::OutputEncoding = $utf8
$root = $PWD.Path
while ($null -ne ($line = [System.Console]::ReadLine())) {
    try {
        $request = ConvertFrom-Json -InputObject $line -ErrorAction Stop
        $desired = @{}
        foreach ($pair in $request.env) { $desired[$pair[0]] = $pair[1] }
        foreach ($key in [Environment]::GetEnvironmentVariables().Keys) {
            if (!$desired.ContainsKey($key)) { Remove-Item -LiteralPath "Env:$key" -ErrorAction Stop }
        }
        foreach ($key in $desired.Keys) {
            if ([Environment]::GetEnvironmentVariable($key) -cne $desired[$key]) {
                [Environment]::SetEnvironmentVariable($key, $desired[$key])
            }
        }
        Set-Location -LiteralPath $request.cwd -ErrorAction Stop
        [Environment]::CurrentDirectory = $request.cwd
        [Console]::Source = [IO.MemoryStream]::new([Convert]::FromBase64String($request.stdin))
        [Console]::Output = [IO.MemoryStream]::new()
        [Console]::Errors = [IO.MemoryStream]::new()
        $argv = @($request.argv)
        $LASTEXITCODE = $null
        & $request.hook @argv
        if ($null -eq $LASTEXITCODE) { throw 'hook did not exit' }
        $reply = @{
            rc = $LASTEXITCODE
            stdout = [Convert]::ToBase64String([Console]::Output.ToArray())
            stderr = [Convert]::ToBase64String([Console]::Errors.ToArray())
        }
    } catch {
        $reply = @{error = $_.ToString() + $_.ScriptStackTrace}
    } finally {
        Set-Location -LiteralPath $root
        [Environment]::CurrentDirectory = $root
    }
    [System.Console]::WriteLine((ConvertTo-Json -InputObject $reply -Compress))
}
"""


class PersistentPowerShellHost:
    def __init__(self, exe: str):
        self.proc = subprocess.Popen(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _PS_HOST],
            cwd=REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        self.job = _create_windows_job_for_process(self.proc)

    def close(self) -> None:
        with self.proc:
            terminate_process_tree(self.proc, job_handle=self.job)

    def run(self, hook: Path, args: list[str], *, cwd: Path, env: dict[str, str],
            stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        request = dict(hook=str(hook), argv=args, cwd=str(cwd), env=list(env.items()),
                       stdin=base64.b64encode(stdin_bytes or b"").decode("ascii"))
        assert self.proc.stdin and self.proc.stdout
        watchdog = threading.Timer(30, self.proc.kill)
        watchdog.start()
        try:
            self.proc.stdin.write(json.dumps(request).encode("ascii") + b"\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        finally:
            watchdog.cancel()
        if not line:
            raise AssertionError(f"PowerShell host stopped or timed out running {hook}")
        result = json.loads(line)
        if "error" in result:
            raise AssertionError(result["error"])
        return subprocess.CompletedProcess([str(hook), *args], result["rc"],
                                           base64.b64decode(result["stdout"]), base64.b64decode(result["stderr"]))


class PowerShellHostMixin:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._shells = available_powershell_shells()
        cls._hosts = {}
        for _, exe in cls._shells:
            host = PersistentPowerShellHost(exe)
            cls.addClassCleanup(host.close)
            cls._hosts[exe] = host

    def run_ps_hook(self, exe, hook, args, **kwargs):
        return self._hosts[exe].run(hook, args, **kwargs)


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


def read_spy_count(counter_file: Path) -> int:
    if not counter_file.is_file():
        return 0
    return len(counter_file.read_text(encoding="utf-8").splitlines())


def create_counting_loop_spy(
    target_dir: Path,
    counter_file: Path,
    *,
    delegate_to: str | None = None,
    dump_stdin_to: Path | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    py_file = target_dir / "loop_spy.py"
    py_file.write_text(
        "import pathlib, subprocess, sys\n"
        f"COUNTER = pathlib.Path({str(counter_file)!r})\n"
        f"DELEGATE = {delegate_to!r}\n"
        f"DUMP = {str(dump_stdin_to) if dump_stdin_to else None!r}\n"
        "with COUNTER.open('a', encoding='utf-8') as fh:\n"
        "    fh.write('1\\n')\n"
        "raw = sys.stdin.buffer.read() if not sys.stdin.isatty() else b''\n"
        "if DUMP:\n"
        "    pathlib.Path(DUMP).write_bytes(raw)\n"
        "if DELEGATE:\n"
        "    p = subprocess.run([DELEGATE, *sys.argv[1:]], input=raw, capture_output=True, check=False)\n"
        "    sys.stdout.buffer.write(p.stdout)\n"
        "    sys.stderr.buffer.write(p.stderr)\n"
        "    sys.exit(p.returncode)\n"
        "if 'decision-json' in sys.argv:\n"
        "    sys.stdout.write('{\"decision\":\"allow\"}\\n')\n"
        "elif 'exit-code' not in sys.argv:\n"
        "    sys.stdout.write('{\"allowed\":true,\"outside_loop_home\":true}\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = target_dir / "loop-spy.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = target_dir / "loop-spy"
    wrapper.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_file))} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def setup_worktree_fixtures(root: Path) -> dict[str, Path]:
    main_repo = root / "main-repo"
    main_git = main_repo / ".git"
    worktrees_dir = main_git / "worktrees"
    main_git.mkdir(parents=True, exist_ok=True)
    (main_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (main_git / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n", encoding="utf-8")

    valid_marker = json.dumps({
        "v": 1,
        "claim_id": "claim:3.1#1:1",
        "issue_ref": "team/api#1",
        "brief_key": "brief:3.1#1",
        "unit_id": "3.1",
        "attempt": 1,
        "role": "阶段",
        "repo": "team/api",
        "seq": 1,
        "mode": "worktree",
    }, ensure_ascii=False)

    def _mk_wt(name: str, *, marker_text: str | None = None, relative_gitdir: bool = False) -> Path:
        wt_dir = root / name
        wt_dir.mkdir(parents=True, exist_ok=True)
        gd = worktrees_dir / name
        gd.mkdir(parents=True, exist_ok=True)
        (gd / "commondir").write_text("../..\n", encoding="utf-8")
        (gd / "HEAD").write_text("ref: refs/heads/loopwork/test\n", encoding="utf-8")
        (gd / "gitdir").write_text(str(wt_dir / ".git") + "\n", encoding="utf-8")
        ptr = os.path.relpath(gd, wt_dir).replace("\\", "/") if relative_gitdir else str(gd).replace("\\", "/")
        (wt_dir / ".git").write_text(f"gitdir: {ptr}\n", encoding="utf-8")
        if marker_text is not None:
            (gd / "xxn-loop.json").write_text(marker_text, encoding="utf-8")
        return wt_dir

    unclaimed_wt = _mk_wt("unclaimed-wt")
    claimed_wt = _mk_wt("claimed-wt", marker_text=valid_marker)
    claimed_sub = claimed_wt / "sub" / "deep"
    claimed_sub.mkdir(parents=True, exist_ok=True)
    claimed_nested_repo = claimed_wt / "nested-repo"
    (claimed_nested_repo / ".git").mkdir(parents=True, exist_ok=True)
    claimed_nested_sub = claimed_nested_repo / "inner"
    claimed_nested_sub.mkdir(parents=True, exist_ok=True)
    claimed_rel_wt = _mk_wt("claimed-rel-wt", marker_text=valid_marker, relative_gitdir=True)
    corrupt_wt = _mk_wt("corrupt-wt", marker_text="{corrupt marker")
    bad_dotgit_dir = root / "bad-dotgit"
    bad_dotgit_dir.mkdir(parents=True, exist_ok=True)
    (bad_dotgit_dir / ".git").write_text("not-a-gitdir-pointer\n", encoding="utf-8")

    return {
        "main_repo": main_repo,
        "unclaimed_wt": unclaimed_wt,
        "claimed_wt": claimed_wt,
        "claimed_sub": claimed_sub,
        "claimed_nested_sub": claimed_nested_sub,
        "claimed_rel_wt": claimed_rel_wt,
        "corrupt_wt": corrupt_wt,
        "bad_dotgit_dir": bad_dotgit_dir,
    }


def run_hook_unclosed_stdin(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    partial_bytes: bytes,
    wait_timeout: float = 5.0,
) -> tuple[int, bytes, bytes, float]:
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None
        if partial_bytes:
            proc.stdin.write(partial_bytes)
            proc.stdin.flush()
        proc.wait(timeout=wait_timeout)
        elapsed = time.monotonic() - t0
        out_b = proc.stdout.read() if proc.stdout else b""
        err_b = proc.stderr.read() if proc.stderr else b""
        return proc.returncode, out_b, err_b, elapsed
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                stream.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
