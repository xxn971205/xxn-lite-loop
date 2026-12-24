#!/usr/bin/env python3
"""Self-hosted CLI idle-window upgrade guardrail and SHA timeline recorder (pure stdlib)."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import errno
import inspect
import io
import json
import os
from pathlib import Path, PurePath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from typing import Any, Iterator, Literal

if os.name == "nt":  # pragma: no cover - Windows-only import
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl

REPO_ROOT = Path(__file__).resolve().parent.parent
SELF_REPO = "xxn971205/xxn-lite-loop"
DEFAULT_REF = "main"
HISTORY_REL_PATH = Path("state") / "cli-upgrade-history.jsonl"
HISTORY_LOCK_NAME = ".cli-upgrade-history.lock"
PACKAGE_NAME = "xxn_lite_loop"
DEFAULT_PACKAGE_SRC = "src/xxn_lite_loop"
_IGNORED_BYTECODE_SUFFIXES = (".pyc", ".pyo")
_WINDOWS_EMBEDDED_SHEBANG_RE = re.compile(rb"#!([^\r\n\x00]+?pythonw?\.exe)", re.IGNORECASE)
_LOCK_POLL_SECONDS = 0.02
_LOCK_TIMEOUT_SECONDS = 30.0
_SAFE_BARE_ARG_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_PS_SMART_SINGLE_QUOTES = ("\u2018", "\u2019", "\u201a", "\u201b")
_PS_SMART_DOUBLE_QUOTES = ("\u201c", "\u201d", "\u201e", "\u201f")


@dataclass(frozen=True)
class ManifestDiff:
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()

    @property
    def aligned(self) -> bool:
        return not self.missing and not self.extra and not self.modified

    @property
    def all_files(self) -> tuple[str, ...]:
        return tuple(sorted((*self.missing, *self.extra, *self.modified)))

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "missing": list(self.missing),
            "extra": list(self.extra),
            "modified": list(self.modified),
        }


@dataclass(frozen=True)
class StatusReport:
    ok: bool
    aligned: bool
    ref: str
    main_sha: str | None
    installed_sha: str | None
    loop_bin: str | None
    python_bin: str | None
    package_dir: str | None
    history_path: str
    expected_file_count: int
    installed_file_count: int
    diff: ManifestDiff
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": "status",
            "aligned": self.aligned,
            "ref": self.ref,
            "main_sha": self.main_sha,
            "installed_sha": self.installed_sha,
            "loop_bin": self.loop_bin,
            "python_bin": self.python_bin,
            "package_dir": self.package_dir,
            "history_path": self.history_path,
            "expected_file_count": self.expected_file_count,
            "installed_file_count": self.installed_file_count,
            "diff": self.diff.to_dict(),
            "diff_files": list(self.diff.all_files),
            "error": self.error,
        }


@dataclass(frozen=True)
class ClaimFinding:
    path: str
    kind: Literal["active", "corrupt"]
    reason: str
    issue_ref: str | None = None
    claim_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "reason": self.reason,
            "issue_ref": self.issue_ref,
            "claim_id": self.claim_id,
        }


@dataclass(frozen=True)
class UpgradeReport:
    ok: bool
    blocked: bool
    exit_code: int
    ref: str
    main_sha: str | None
    from_sha: str | None
    to_sha: str | None
    loop_bin: str | None
    package_dir: str | None
    history_path: str
    history_entry: dict[str, str] | None = None
    block_stage: Literal["status", "claims"] | None = None
    reasons: tuple[str, ...] = ()
    active_claims: tuple[ClaimFinding, ...] = ()
    corrupt_claims: tuple[ClaimFinding, ...] = ()
    status_after: StatusReport | None = None
    recovery_command: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": "upgrade",
            "blocked": self.blocked,
            "exit_code": self.exit_code,
            "block_stage": self.block_stage,
            "reasons": list(self.reasons),
            "active_claims": [c.to_dict() for c in self.active_claims],
            "corrupt_claims": [c.to_dict() for c in self.corrupt_claims],
            "ref": self.ref,
            "main_sha": self.main_sha,
            "from_sha": self.from_sha,
            "to_sha": self.to_sha,
            "loop_bin": self.loop_bin,
            "package_dir": self.package_dir,
            "history_path": self.history_path,
            "history_entry": self.history_entry,
            "status_after": self.status_after.to_dict() if self.status_after is not None else None,
            "recovery_command": self.recovery_command,
            "error": self.error,
        }


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _expand_user_with_env(raw: str, env_map: Mapping[str, str]) -> Path:
    if raw == "~" or raw.startswith("~/") or raw.startswith("~\\"):
        if os.name == "nt":
            home_override = env_map.get("USERPROFILE") or env_map.get("HOME")
        else:
            home_override = env_map.get("HOME")
        if home_override:
            return Path(home_override.rstrip("/\\") + raw[1:])
    return Path(os.path.expanduser(raw))


def resolve_loop_home(
    loop_home: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    env_map = os.environ if env is None else env
    if loop_home is not None:
        raw = str(loop_home)
        if not raw or raw != raw.strip():
            raise ValueError(f"非法 loop_home 路径: {loop_home!r}")
        return _expand_user_with_env(raw, env_map)

    env_home = env_map.get("XXN_LOOP_HOME")
    if env_home is not None and env_home != "":
        if env_home != env_home.strip():
            raise ValueError(f"XXN_LOOP_HOME 不能包含首尾空白: {env_home!r}")
        return _expand_user_with_env(env_home, env_map)

    return _expand_user_with_env("~/.xxn-loop", env_map)


def resolve_history_path(loop_home: Path) -> Path:
    return loop_home / HISTORY_REL_PATH


def _default_which(name: str, env_map: Mapping[str, str]) -> str | None:
    return shutil.which(name, path=env_map.get("PATH"))


def _is_same_or_subpath(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _filter_self_venv_from_path(
    raw_path: str | None,
    *,
    repo_root: Path | None,
    env_map: Mapping[str, str],
) -> str | None:
    if not raw_path:
        return raw_path
    excluded: list[Path] = []
    venv_raw = (env_map.get("VIRTUAL_ENV") or "").strip()
    if venv_raw:
        venv_path = _expand_user_with_env(venv_raw, env_map)
        py_parent = Path(sys.executable).parent
        if _is_same_or_subpath(py_parent, venv_path) or (
            repo_root is not None and _is_same_or_subpath(venv_path, repo_root)
        ):
            excluded.append(venv_path)

    kept: list[str] = []
    for seg in raw_path.split(os.pathsep):
        if not seg:
            continue
        seg_path = Path(seg)
        if repo_root is not None and _is_same_or_subpath(seg_path, repo_root):
            continue
        if any(_is_same_or_subpath(seg_path, ex) for ex in excluded):
            continue
        kept.append(seg)
    return os.pathsep.join(kept)


def _resolve_uv_tool_bin_loop(
    *,
    env_map: Mapping[str, str],
    which_fn: Callable[[str], str | None] | None,
    runner: Callable[..., Any] | None,
) -> Path | None:
    raw_env_dir = (env_map.get("UV_TOOL_BIN_DIR") or "").strip()
    bin_dir: Path | None = _expand_user_with_env(raw_env_dir, env_map) if raw_env_dir else None
    if bin_dir is None:
        uv_bin = which_fn("uv") if which_fn is not None else _default_which("uv", env_map)
        if not uv_bin:
            return None
        exec_fn = runner or subprocess.run
        try:
            proc = exec_fn(
                [uv_bin, "tool", "dir", "--bin"],
                env=dict(env_map),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        out = (proc.stdout or "").strip()
        if not out:
            return None
        bin_dir = _expand_user_with_env(out.splitlines()[0].strip(), env_map)

    names = ("loop.exe", "loop") if os.name == "nt" else ("loop",)
    for fname in names:
        cand = bin_dir / fname
        if cand.is_file():
            return cand
    return None


def resolve_loop_executable(
    loop_bin: Path | str | None = None,
    *,
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> Path:
    env_map = os.environ if env is None else env
    if loop_bin is not None:
        candidate = _expand_user_with_env(str(loop_bin), env_map)
        if not candidate.is_file():
            raise FileNotFoundError(f"指定的 loop 可执行文件不存在: {candidate}")
        return candidate

    if which_fn is not None:
        found = which_fn("loop")
    else:
        filtered_path = _filter_self_venv_from_path(
            env_map.get("PATH"),
            repo_root=repo_root,
            env_map=env_map,
        )
        found = shutil.which("loop", path=filtered_path) if filtered_path else None
        if not found:
            tool_loop = _resolve_uv_tool_bin_loop(env_map=env_map, which_fn=None, runner=runner)
            if tool_loop is not None:
                found = str(tool_loop)

    if not found:
        raise FileNotFoundError("未在 PATH 或 uv tool 目录中找到已安装的 loop 可执行文件")
    candidate = Path(found)
    if not candidate.is_file():
        raise FileNotFoundError(f"解析到的 loop 可执行文件不存在: {candidate}")
    return candidate


def _parse_shebang_interpreter(
    script_path: Path,
    *,
    env_map: Mapping[str, str],
    which_fn: Callable[[str], str | None] | None,
) -> Path | None:
    try:
        with script_path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return None

    if not head.startswith(b"#!"):
        return None
    lines = head.splitlines()
    if not lines:
        return None
    try:
        first_line = lines[0][2:].decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not first_line:
        return None

    if Path(first_line).is_file():
        resolved_direct = Path(first_line)
        if resolved_direct.name in {"sh", "bash"}:
            if len(lines) >= 2:
                second = lines[1].decode("utf-8", errors="ignore").strip()
                if second.startswith("'''exec'"):
                    rest = second[len("'''exec'") :].strip()
                    try:
                        exec_tokens = shlex.split(rest)
                    except ValueError:
                        exec_tokens = []
                    if exec_tokens and Path(exec_tokens[0]).is_file():
                        return Path(exec_tokens[0])
            return None
        return resolved_direct

    try:
        tokens = shlex.split(first_line)
    except ValueError:
        return None
    if not tokens:
        return None

    first_cmd = tokens[0]
    if Path(first_cmd).name == "env":
        for tok in tokens[1:]:
            if tok.startswith("-"):
                continue
            found = which_fn(tok) if which_fn is not None else _default_which(tok, env_map)
            if found and Path(found).is_file():
                return Path(found)
            return None
        return None

    if Path(first_cmd).is_file():
        return Path(first_cmd)
    return None


def _parse_windows_embedded_python(exe_path: Path) -> Path | None:
    try:
        size = exe_path.stat().st_size
        with exe_path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            tail = fh.read()
    except OSError:
        return None

    matches = _WINDOWS_EMBEDDED_SHEBANG_RE.findall(tail)
    for raw_target in reversed(matches):
        decoded = raw_target.decode("utf-8", errors="ignore").strip().strip('"')
        if decoded and Path(decoded).is_file():
            return Path(decoded)
    return None


def _resolve_uv_tool_python(
    *,
    env_map: Mapping[str, str],
    which_fn: Callable[[str], str | None] | None,
    runner: Callable[..., Any],
) -> Path | None:
    uv_bin = which_fn("uv") if which_fn is not None else _default_which("uv", env_map)
    if not uv_bin:
        return None
    try:
        proc = runner(
            [uv_bin, "tool", "dir"],
            env=dict(env_map),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    if not out:
        return None
    tool_root = Path(out.splitlines()[0].strip()) / "xxn-lite-loop"
    candidates = (
        (tool_root / "Scripts" / "python.exe", tool_root / "bin" / "python")
        if os.name == "nt"
        else (tool_root / "bin" / "python", tool_root / "bin" / "python3")
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def resolve_bound_python(
    loop_exe: Path,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> Path:
    env_map = os.environ if env is None else env
    exec_fn = runner or subprocess.run
    resolved = loop_exe.resolve()

    shebang_py = _parse_shebang_interpreter(resolved, env_map=env_map, which_fn=which_fn)
    if shebang_py is not None:
        return shebang_py

    sibling_names = ("python.exe", "python") if os.name == "nt" else ("python", "python3")
    for name in sibling_names:
        sibling = resolved.parent / name
        if sibling.is_file():
            return sibling

    embedded = _parse_windows_embedded_python(resolved)
    if embedded is not None:
        return embedded

    uv_py = _resolve_uv_tool_python(env_map=env_map, which_fn=which_fn, runner=exec_fn)
    if uv_py is not None:
        return uv_py

    raise FileNotFoundError(f"无法解析 loop 可执行文件绑定的 Python 解释器: {loop_exe}")


def resolve_installed_package_dir(
    loop_exe: Path | None,
    *,
    package_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[Path | None, Path]:
    env_map = os.environ if env is None else env
    if package_dir is not None:
        explicit = _expand_user_with_env(str(package_dir), env_map).resolve()
        if not explicit.is_dir():
            raise FileNotFoundError(f"指定的安装包目录不存在: {explicit}")
        return None, explicit

    if loop_exe is None:
        raise FileNotFoundError("未提供 loop 可执行文件或 package_dir，无法定位已安装包目录")

    exec_fn = runner or subprocess.run
    bound_python = resolve_bound_python(loop_exe, env=env_map, which_fn=which_fn, runner=exec_fn)
    probe_env = dict(env_map)
    probe_env.pop("PYTHONPATH", None)
    probe_env["PYTHONUTF8"] = "1"
    probe_env["PYTHONIOENCODING"] = "utf-8"

    proc = exec_fn(
        [
            str(bound_python),
            "-P",
            "-c",
            "import pathlib, xxn_lite_loop; print(pathlib.Path(xxn_lite_loop.__file__).resolve().parent)",
        ],
        cwd=tempfile.gettempdir(),
        env=probe_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise RuntimeError(f"通过绑定解释器定位 xxn_lite_loop 包目录失败: {detail}")

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("绑定解释器未输出 xxn_lite_loop 包目录")
    pkg_dir = Path(lines[-1]).resolve()
    if not pkg_dir.is_dir():
        raise FileNotFoundError(f"定位到的 xxn_lite_loop 包目录不存在: {pkg_dir}")
    return bound_python, pkg_dir


def _run_git_bytes(
    repo_root: Path,
    args: Sequence[str],
    *,
    stdin_bytes: bytes | None = None,
    runner: Callable[..., Any] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    exec_fn = runner or subprocess.run
    return exec_fn(
        ["git", "-C", str(repo_root), *args],
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )


def resolve_commit_sha(
    repo_root: Path,
    ref: str = DEFAULT_REF,
    *,
    runner: Callable[..., Any] | None = None,
) -> str:
    proc = _run_git_bytes(repo_root, ["rev-parse", "--verify", f"{ref}^{{commit}}"], runner=runner)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"无法解析 Git 引用 {ref!r}: {err or f'exit code {proc.returncode}'}")
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    if not sha:
        raise RuntimeError(f"Git 引用 {ref!r} 返回空提交 SHA")
    return sha


def _parse_ls_tree_blobs(raw: bytes) -> list[tuple[str, str]]:
    blobs: list[tuple[str, str]] = []
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta_raw, sep, path_raw = entry.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta_raw.decode("utf-8", errors="replace").split(" ")
        if len(meta_parts) != 3:
            continue
        _, obj_type, oid = meta_parts
        if obj_type != "blob":
            continue
        blobs.append((path_raw.decode("utf-8"), oid))
    return blobs


def _is_ignored_package_rel(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if "__pycache__" in parts:
        return True
    return rel_path.lower().endswith(_IGNORED_BYTECODE_SUFFIXES)


def _batch_read_git_blobs(
    repo_root: Path,
    oids: Sequence[str],
    *,
    runner: Callable[..., Any] | None = None,
) -> dict[str, bytes]:
    unique_oids = list(dict.fromkeys(oids))
    if not unique_oids:
        return {}
    stdin_payload = ("\n".join(unique_oids) + "\n").encode("ascii")
    proc = _run_git_bytes(repo_root, ["cat-file", "--batch"], stdin_bytes=stdin_payload, runner=runner)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git cat-file --batch 失败: {err or f'exit code {proc.returncode}'}")

    buf = proc.stdout
    pos = 0
    total = len(buf)
    result: dict[str, bytes] = {}
    for expected_oid in unique_oids:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            raise RuntimeError(f"git cat-file --batch 输出提前截断（期望对象 {expected_oid}）")
        header = buf[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] != "blob":
            raise RuntimeError(f"Git 对象读取失败: {header}")
        oid, _, size_str = parts[0], parts[1], parts[2]
        size = int(size_str)
        end = pos + size
        if end > total:
            raise RuntimeError(f"git cat-file --batch 对象 {oid} 内容长度不足")
        result[oid] = buf[pos:end]
        pos = end + 1
    return result


def load_expected_manifest(
    repo_root: Path,
    ref: str = DEFAULT_REF,
    *,
    runner: Callable[..., Any] | None = None,
) -> tuple[str, dict[str, bytes]]:
    commit_sha = resolve_commit_sha(repo_root, ref, runner=runner)

    pyproject_proc = _run_git_bytes(repo_root, ["show", f"{commit_sha}:pyproject.toml"], runner=runner)
    if pyproject_proc.returncode != 0:
        err = pyproject_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"无法读取 {ref} ({commit_sha[:12]}) 的 pyproject.toml: {err}")
    try:
        pyproject_data = tomllib.loads(pyproject_proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"解析 {ref} ({commit_sha[:12]}) 的 pyproject.toml 失败: {exc}") from exc

    wheel_cfg = (
        pyproject_data.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
    )
    if not isinstance(wheel_cfg, dict):
        wheel_cfg = {}

    raw_packages = wheel_cfg.get("packages")
    if isinstance(raw_packages, list) and all(isinstance(p, str) for p in raw_packages):
        packages = [p.replace("\\", "/").strip("/") for p in raw_packages if p.strip()]
    else:
        packages = [DEFAULT_PACKAGE_SRC]

    rel_to_oid: dict[str, str] = {}
    for pkg_src in packages:
        if pkg_src != PACKAGE_NAME and not pkg_src.endswith(f"/{PACKAGE_NAME}"):
            continue
        ls_proc = _run_git_bytes(repo_root, ["ls-tree", "-r", "-z", commit_sha, "--", pkg_src], runner=runner)
        if ls_proc.returncode != 0:
            err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"列出 {ref}:{pkg_src} 失败: {err}")
        prefix = pkg_src.rstrip("/") + "/"
        for git_path, oid in _parse_ls_tree_blobs(ls_proc.stdout):
            if not git_path.startswith(prefix):
                continue
            rel = git_path[len(prefix) :]
            if _is_ignored_package_rel(rel):
                continue
            rel_to_oid[rel] = oid

    if not rel_to_oid:
        raise RuntimeError(f"{ref} ({commit_sha[:12]}) 中未找到 {PACKAGE_NAME} 源码文件")

    raw_force_include = wheel_cfg.get("force-include")
    if isinstance(raw_force_include, dict):
        pkg_prefix = f"{PACKAGE_NAME}/"
        for src_raw, dst_raw in raw_force_include.items():
            if not isinstance(src_raw, str) or not isinstance(dst_raw, str):
                continue
            src_rel = src_raw.replace("\\", "/").lstrip("./").rstrip("/")
            dst_rel = dst_raw.replace("\\", "/").lstrip("./").rstrip("/")
            if not dst_rel.startswith(pkg_prefix):
                continue
            target_rel = dst_rel[len(pkg_prefix) :]
            ls_proc = _run_git_bytes(repo_root, ["ls-tree", "-r", "-z", commit_sha, "--", src_rel], runner=runner)
            if ls_proc.returncode != 0:
                err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"列出 force-include 源 {src_rel!r} 失败: {err}")
            blobs = _parse_ls_tree_blobs(ls_proc.stdout)
            if not blobs:
                raise RuntimeError(f"force-include 源文件在 {ref} ({commit_sha[:12]}) 中不存在: {src_rel}")
            if len(blobs) == 1 and blobs[0][0] == src_rel:
                if not _is_ignored_package_rel(target_rel):
                    rel_to_oid[target_rel] = blobs[0][1]
            else:
                src_dir_prefix = src_rel + "/"
                for git_path, oid in blobs:
                    if not git_path.startswith(src_dir_prefix):
                        continue
                    sub_rel = git_path[len(src_dir_prefix) :]
                    mapped = f"{target_rel}/{sub_rel}" if target_rel else sub_rel
                    if not _is_ignored_package_rel(mapped):
                        rel_to_oid[mapped] = oid

    blobs_by_oid = _batch_read_git_blobs(repo_root, list(rel_to_oid.values()), runner=runner)
    manifest = {rel: blobs_by_oid[oid] for rel, oid in sorted(rel_to_oid.items())}
    return commit_sha, manifest


def scan_installed_package(package_dir: Path) -> dict[str, bytes]:
    actual: dict[str, bytes] = {}
    root = Path(package_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            if fname.lower().endswith(_IGNORED_BYTECODE_SUFFIXES):
                continue
            fpath = cur_dir / fname
            rel = fpath.relative_to(root).as_posix()
            actual[rel] = fpath.read_bytes()
    return actual


def diff_manifests(expected: Mapping[str, bytes], actual: Mapping[str, bytes]) -> ManifestDiff:
    expected_keys = set(expected)
    actual_keys = set(actual)
    missing = tuple(sorted(expected_keys - actual_keys))
    extra = tuple(sorted(actual_keys - expected_keys))
    modified = tuple(sorted(k for k in (expected_keys & actual_keys) if expected[k] != actual[k]))
    return ManifestDiff(missing=missing, extra=extra, modified=modified)


def read_latest_history_sha(history_path: Path) -> str | None:
    if not os.path.lexists(history_path) or history_path.is_symlink() or not history_path.is_file():
        return None
    try:
        lines = history_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            to_sha = rec.get("to_sha")
            if isinstance(to_sha, str) and to_sha.strip():
                return to_sha.strip()
    return None


def _resolve_installed_sha_from_history(
    repo_root: Path,
    actual: Mapping[str, bytes],
    history_path: Path,
    *,
    runner: Callable[..., Any] | None = None,
) -> str | None:
    candidate_sha = read_latest_history_sha(history_path)
    if not candidate_sha:
        return None
    try:
        resolved_sha, hist_manifest = load_expected_manifest(repo_root, candidate_sha, runner=runner)
    except RuntimeError:
        return None
    if diff_manifests(hist_manifest, actual).aligned:
        return resolved_sha
    return None


def inspect_status(
    *,
    repo_root: Path = REPO_ROOT,
    ref: str = DEFAULT_REF,
    loop_bin: Path | str | None = None,
    package_dir: Path | str | None = None,
    loop_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> StatusReport:
    try:
        resolved_home = resolve_loop_home(loop_home, env=env)
        history_path = resolve_history_path(resolved_home)
    except ValueError as exc:
        return StatusReport(
            ok=False,
            aligned=False,
            ref=ref,
            main_sha=None,
            installed_sha=None,
            loop_bin=str(loop_bin) if loop_bin is not None else None,
            python_bin=None,
            package_dir=str(package_dir) if package_dir is not None else None,
            history_path="",
            expected_file_count=0,
            installed_file_count=0,
            diff=ManifestDiff(),
            error=str(exc),
        )
    loop_exe: Path | None = None
    python_bin: Path | None = None
    pkg_dir: Path | None = None
    main_sha: str | None = None

    try:
        if package_dir is None:
            loop_exe = resolve_loop_executable(
                loop_bin, repo_root=repo_root, env=env, which_fn=which_fn, runner=runner
            )
        elif loop_bin is not None:
            loop_exe = resolve_loop_executable(
                loop_bin, repo_root=repo_root, env=env, which_fn=which_fn, runner=runner
            )
        python_bin, pkg_dir = resolve_installed_package_dir(
            loop_exe,
            package_dir=package_dir,
            env=env,
            which_fn=which_fn,
            runner=runner,
        )
        main_sha, expected = load_expected_manifest(repo_root, ref, runner=runner)
        actual = scan_installed_package(pkg_dir)
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
        return StatusReport(
            ok=False,
            aligned=False,
            ref=ref,
            main_sha=main_sha,
            installed_sha=None,
            loop_bin=str(loop_exe) if loop_exe is not None else None,
            python_bin=str(python_bin) if python_bin is not None else None,
            package_dir=str(pkg_dir) if pkg_dir is not None else None,
            history_path=str(history_path),
            expected_file_count=0,
            installed_file_count=0,
            diff=ManifestDiff(),
            error=str(exc),
        )

    diff = diff_manifests(expected, actual)
    installed_sha = (
        main_sha
        if diff.aligned
        else _resolve_installed_sha_from_history(repo_root, actual, history_path, runner=runner)
    )
    return StatusReport(
        ok=diff.aligned,
        aligned=diff.aligned,
        ref=ref,
        main_sha=main_sha,
        installed_sha=installed_sha,
        loop_bin=str(loop_exe) if loop_exe is not None else None,
        python_bin=str(python_bin) if python_bin is not None else None,
        package_dir=str(pkg_dir),
        history_path=str(history_path),
        expected_file_count=len(expected),
        installed_file_count=len(actual),
        diff=diff,
        error=None,
    )


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_repo(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[^/\s#]+(?:/[^/\s#]+)+", value) is not None


def _valid_issue(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    repo, _, number = value.partition("#")
    return _valid_repo(repo) and number.isdecimal()


def check_status_window(
    loop_exe: Path,
    *,
    repo_root: Path | None = None,
    loop_home: Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    env_map = dict(os.environ if env is None else env)
    env_map.pop("PYTHONPATH", None)
    if loop_home is not None:
        env_map["XXN_LOOP_HOME"] = str(loop_home)
    env_map["PYTHONUTF8"] = "1"
    env_map["PYTHONIOENCODING"] = "utf-8"
    exec_fn = runner or subprocess.run
    run_kwargs: dict[str, Any] = {
        "env": env_map,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "check": False,
    }
    if repo_root is not None:
        run_kwargs["cwd"] = str(repo_root)

    try:
        proc = exec_fn([str(loop_exe), "status", "--json"], **run_kwargs)
    except OSError as exc:
        return False, (f"执行 loop status --json 失败: {exc}",)

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return False, (f"loop status --json 返回非零退出码 {proc.returncode}: {detail}",)

    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        return False, (f"loop status --json 输出不是合法 JSON: {exc}",)

    if not isinstance(payload, dict):
        return False, ("loop status --json 顶层结果不是 JSON 对象",)

    summary = payload.get("summary")
    issues = payload.get("issues")
    if not isinstance(summary, dict) or not isinstance(issues, list):
        return False, ("loop status --json 缺少合法 summary 或 issues",)
    reasons: list[str] = []
    for section in (payload, summary):
        for field in ("incomplete_repos", "offline_skipped_repos"):
            repos = section.get(field, [])
            if not isinstance(repos, list) or not all(_valid_repo(r) for r in repos):
                return False, (f"loop status --json 中 {field} 字段类型非法",)
            if SELF_REPO in {r.casefold() for r in repos}:
                return False, (f"本仓未完成查询 {field}={repos}",)

    session_count = 0
    for item in issues:
        if not isinstance(item, dict) or not _valid_issue(item.get("issue")):
            return False, ("loop status --json 包含无法识别的需求",)
        ref = item["issue"]
        sessions = item.get("active_sessions", [])
        if not isinstance(sessions, list):
            return False, (f"{ref} 的 active_sessions 非法",)
        session_count += len(sessions)
        paused = item.get("lifecycle") == "未开工/已停"
        if paused and not sessions:
            continue
        repos = item.get("repos")
        if ref.partition("#")[0].casefold() == SELF_REPO:
            reasons.append(f"本仓存在在途需求或未停会话：{ref}")
        elif not isinstance(repos, list) or not repos or not all(_valid_repo(r) for r in repos):
            reasons.append(f"{ref} 缺少有效参与仓列表，无法排除本仓参与")
        elif SELF_REPO in {r.casefold() for r in repos}:
            reasons.append(f"本仓参与的需求或会话尚未结束：{ref}")

    for key, expected in (("total_issues", len(issues)), ("active_session_count", session_count)):
        count = summary.get(key)
        if not _is_non_bool_int(count) or count != expected:
            reasons.append(f"summary.{key} 与需求明细不符：{count!r}，预期 {expected}")

    return not reasons, tuple(reasons)


def check_claims_window(
    loop_home: Path,
) -> tuple[bool, tuple[ClaimFinding, ...], tuple[ClaimFinding, ...], tuple[str, ...]]:
    claims_dir = loop_home / "claims"
    if not os.path.lexists(claims_dir):
        return True, (), (), ()
    if claims_dir.is_symlink() or not claims_dir.is_dir():
        msg = f"认领目录非法或为符号链接: {claims_dir}"
        finding = ClaimFinding(path=str(claims_dir), kind="corrupt", reason=msg)
        return False, (), (finding,), (msg,)

    active: list[ClaimFinding] = []
    corrupt: list[ClaimFinding] = []
    reasons: list[str] = []

    try:
        with os.scandir(claims_dir) as it:
            claim_files = sorted(
                (Path(entry.path) for entry in it if entry.name.endswith(".json")),
                key=lambda p: p.name,
            )
    except OSError as exc:
        msg = f"无法遍历认领目录 {claims_dir}: {exc}"
        finding = ClaimFinding(path=str(claims_dir), kind="corrupt", reason=msg)
        return False, (), (finding,), (msg,)

    for claim_path in claim_files:
        if claim_path.is_symlink() or not claim_path.is_file():
            reason = f"认领文件是符号链接或非常规文件: {claim_path}"
            corrupt.append(ClaimFinding(path=str(claim_path), kind="corrupt", reason=reason))
            reasons.append(reason)
            continue
        try:
            raw_text = claim_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            reason = f"认领文件损坏或不可读: {claim_path} ({exc})"
            corrupt.append(ClaimFinding(path=str(claim_path), kind="corrupt", reason=reason))
            reasons.append(reason)
            continue

        if not isinstance(payload, dict):
            reason = f"认领文件顶层不是 JSON 对象: {claim_path}"
            corrupt.append(ClaimFinding(path=str(claim_path), kind="corrupt", reason=reason))
            reasons.append(reason)
            continue

        released_at = payload.get("released_at")
        if isinstance(released_at, str) and released_at.strip() != "":
            continue

        issue_ref = payload.get("issue_ref") if isinstance(payload.get("issue_ref"), str) else None
        repo = payload.get("repo")
        if ((repo is not None and not _valid_repo(repo))
                or ("issue_ref" in payload and not _valid_issue(issue_ref))
                or not (repo or issue_ref)
                or (released_at is not None and not isinstance(released_at, str))):
            reason = f"认领文件归属或释放状态损坏: {claim_path}"
            corrupt.append(ClaimFinding(path=str(claim_path), kind="corrupt", reason=reason))
            reasons.append(reason)
            continue
        if SELF_REPO not in {(repo or "").casefold(), (issue_ref or "").partition("#")[0].casefold()}:
            continue
        claim_id = (
            payload.get("fq_claim_id")
            if isinstance(payload.get("fq_claim_id"), str)
            else (payload.get("claim_id") if isinstance(payload.get("claim_id"), str) else None)
        )
        detail = f" ({claim_id or issue_ref})" if (claim_id or issue_ref) else ""
        reason = f"存在未释放认领（released_at 为空）: {claim_path.name}{detail}"
        active.append(
            ClaimFinding(
                path=str(claim_path),
                kind="active",
                reason=reason,
                issue_ref=issue_ref,
                claim_id=claim_id,
            )
        )
        reasons.append(reason)

    return (not active and not corrupt), tuple(active), tuple(corrupt), tuple(reasons)


def _acquire_file_lock(fd: int, *, timeout_seconds: float = _LOCK_TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        try:
            if os.name != "nt":
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows-only branch
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return
        except OSError as exc:
            retry_errnos = (
                (errno.EDEADLK, errno.EACCES, errno.EAGAIN)
                if os.name == "nt"
                else (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
            )
            if not isinstance(exc, BlockingIOError) and exc.errno not in retry_errnos:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("获取升级历史文件锁超时") from exc
            time.sleep(min(_LOCK_POLL_SECONDS, remaining))


def _release_file_lock(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 0, os.SEEK_SET)  # pragma: no cover - Windows-only branch
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(str(lock_path), open_flags, 0o600)
    locked = False
    try:
        _acquire_file_lock(fd)
        locked = True
        yield
    finally:
        if locked:
            try:
                _release_file_lock(fd)
            finally:
                os.close(fd)
        else:
            os.close(fd)


def _validate_history_target(history_path: Path) -> None:
    parent = history_path.parent
    if os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir()):
        raise OSError(f"拒绝写入符号链接或非目录状态路径: {parent}")
    if os.path.lexists(history_path) and (history_path.is_symlink() or not history_path.is_file()):
        raise OSError(f"拒绝写入符号链接或非常规历史文件: {history_path}")
    lock_path = parent / HISTORY_LOCK_NAME
    if os.path.lexists(lock_path) and (lock_path.is_symlink() or not lock_path.is_file()):
        raise OSError(f"拒绝使用符号链接或非常规锁文件: {lock_path}")


def append_upgrade_history(
    history_path: Path,
    *,
    upgraded_at: str,
    from_sha: str,
    to_sha: str,
) -> dict[str, str]:
    _validate_history_target(history_path)
    parent = history_path.parent

    parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "upgraded_at": upgraded_at,
        "from_sha": from_sha,
        "to_sha": to_sha,
    }
    encoded_line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

    with _exclusive_lock(parent / HISTORY_LOCK_NAME):
        if os.path.lexists(history_path) and (history_path.is_symlink() or not history_path.is_file()):
            raise OSError(f"拒绝写入符号链接或非常规历史文件: {history_path}")
        existing = history_path.read_bytes() if history_path.exists() else b""
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        combined = existing + encoded_line

        fd, tmp_name = tempfile.mkstemp(prefix=".cli-upgrade-history.tmp.", dir=str(parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(combined)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            try:
                os.replace(tmp_name, history_path)
            except PermissionError:
                if os.name == "nt" and os.path.lexists(history_path) and not history_path.is_symlink():
                    os.chmod(history_path, 0o666)
                    os.replace(tmp_name, history_path)
                else:
                    raise
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return entry


def _encode_b64_arg(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_b64_arg(raw: str) -> str:
    token = raw.strip()
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token):
        raise ValueError("非法的 --history-path-b64 编码")
    pad = "=" * (-len(token) % 4)
    try:
        decoded = base64.urlsafe_b64decode((token + pad).encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"解码 --history-path-b64 失败: {exc}") from exc
    if not decoded.strip():
        raise ValueError("--history-path-b64 解码结果不能为空")
    return decoded


def _try_cross_platform_shell_arg(value: str) -> str | None:
    if not value:
        return "''"
    if value.startswith("-"):
        return None
    if _SAFE_BARE_ARG_RE.fullmatch(value):
        return value
    if not any(ch in value for ch in ("'", '"', "\r", "\n", *_PS_SMART_SINGLE_QUOTES, *_PS_SMART_DOUBLE_QUOTES)):
        return f"'{value}'"
    if not any(ch in value for ch in ('"', "$", "`", "\\", "!", "\r", "\n", *_PS_SMART_DOUBLE_QUOTES)):
        return f'"{value}"'
    return None


def _require_cross_platform_shell_arg(name: str, value: str) -> str:
    quoted = _try_cross_platform_shell_arg(value)
    if quoted is None:
        raise ValueError(f"参数 {name} 包含无法跨 POSIX/PowerShell 统一引用的字符: {value!r}")
    return quoted


def build_recovery_command(
    history_path: PurePath | str,
    *,
    upgraded_at: str,
    from_sha: str,
    to_sha: str,
) -> str:
    raw_history = str(history_path)
    quoted_history = _try_cross_platform_shell_arg(raw_history)
    if quoted_history is not None:
        history_args = ("--history-path", quoted_history)
    else:
        history_args = ("--history-path-b64", _encode_b64_arg(raw_history))
    parts = (
        "uv",
        "run",
        "--locked",
        "python",
        "gate/self_host_upgrade.py",
        "record-history",
        *history_args,
        "--upgraded-at",
        _require_cross_platform_shell_arg("--upgraded-at", upgraded_at),
        "--from-sha",
        _require_cross_platform_shell_arg("--from-sha", from_sha),
        "--to-sha",
        _require_cross_platform_shell_arg("--to-sha", to_sha),
    )
    return " ".join(parts)


def _extract_tar_archive(archive_bytes: bytes, dest_dir: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tf:
        extract_params = inspect.signature(tf.extractall).parameters
        if "filter" in extract_params:
            tf.extractall(path=dest_dir, filter="data")
        else:  # pragma: no cover - Python < 3.11.4 fallback
            resolved_dest = dest_dir.resolve()
            for member in tf.getmembers():
                target = (dest_dir / member.name).resolve()
                if not target.is_relative_to(resolved_dest):
                    raise RuntimeError(f"tar 归档路径越界: {member.name}")
            tf.extractall(path=dest_dir)


_HOST_OVERRIDES = frozenset({
    "XXN_LOOP_HOME", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "HOME", "USERPROFILE", "HOMEDRIVE",
    "HOMEPATH", "LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME", "XDG_BIN_HOME", "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME", "UV_CONFIG_FILE",
})


def _strip_host_override_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k.upper() not in _HOST_OVERRIDES}


def _windows_profile() -> Path:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    open_token = ctypes.WinDLL("advapi32", use_last_error=True).OpenProcessToken
    open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    profile = ctypes.WinDLL("userenv", use_last_error=True).GetUserProfileDirectoryW
    profile.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    folder = ctypes.WinDLL("shell32").SHGetFolderPathW
    folder.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR]

    token = wintypes.HANDLE()
    token_query_impersonate = 0x0008 | 0x0004
    if not open_token(kernel.GetCurrentProcess(), token_query_impersonate, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        profile(token, None, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_unicode_buffer(size.value)
        if not profile(token, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        known = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        csidl_profile = 0x0028
        if folder(None, csidl_profile, token, 0, known) != 0 or not os.path.samefile(buffer.value, known.value):
            raise RuntimeError("无法核实 Windows 进程令牌的用户主目录")
        return Path(buffer.value)
    finally:
        kernel.CloseHandle(token)


def _resolve_real_os_home() -> Path:
    try:
        if os.name == "nt":
            home = _windows_profile()
        else:
            import pwd

            home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        if not home.is_absolute() or not home.is_dir():
            raise RuntimeError("系统账户主目录无效，已中止升级")
        return home.resolve(strict=True)
    except (KeyError, OSError) as exc:
        raise RuntimeError("无法读取系统账户主目录，已中止升级") from exc


def _case_insensitive(directory: Path) -> bool:
    if os.name == "nt":
        return True
    for path in (directory, *directory.parents):
        alternate = path.name.swapcase()
        if alternate != path.name:
            try:
                return os.path.samefile(path, path.with_name(alternate))
            except FileNotFoundError:
                return False
    return True


def _paths_overlap_physical(a: Path, b: Path) -> bool:
    def split(path: Path) -> tuple[Path, tuple[str, ...]]:
        path = path.resolve(strict=False)
        for ancestor in (path, *path.parents):
            try:
                ancestor.stat()
            except FileNotFoundError:
                continue
            return ancestor, path.relative_to(ancestor).parts
        raise RuntimeError("无法核验升级目录的物理路径")

    anc_a, rem_a = split(a)
    anc_b, rem_b = split(b)
    if not rem_a and any(os.path.samefile(anc_a, p) for p in (anc_b, *anc_b.parents)):
        return True
    if not rem_b and any(os.path.samefile(anc_b, p) for p in (anc_a, *anc_a.parents)):
        return True
    if not os.path.samefile(anc_a, anc_b):
        return False
    if _case_insensitive(anc_a):
        rem_a = tuple(map(str.casefold, rem_a))
        rem_b = tuple(map(str.casefold, rem_b))
    length = min(len(rem_a), len(rem_b))
    return rem_a[:length] == rem_b[:length]


def _same_directory(a: Path, b: Path) -> bool:
    return a.resolve() == b.resolve() or (a.exists() and b.exists() and os.path.samefile(a, b))


def _check_upgrade_target(
    repo_root: Path,
    loop_exe: Path,
    loop_home: Path,
    package_dir: str | None,
    *,
    env: Mapping[str, str],
    which_fn: Callable[[str], str | None] | None,
    runner: Callable[..., Any],
) -> dict[str, str]:
    uv = which_fn("uv") if which_fn else _default_which("uv", env)
    if not uv:
        raise FileNotFoundError("未找到 uv 可执行文件，无法确认工具目录")

    def tool_dir(settings: Mapping[str, str], *flags: str) -> Path:
        proc = runner(
            [uv, "tool", "dir", *flags], env=dict(settings), capture_output=True,
            text=True, encoding="utf-8", check=False,
        )
        if proc.returncode or not Path(proc.stdout.strip()).is_absolute():
            raise RuntimeError("无法确认 uv 工具目录，已中止升级")
        return Path(proc.stdout.strip()).resolve()

    real_home = _resolve_real_os_home()
    host = _strip_host_override_env(env)
    host_tools = tool_dir(host)
    host_bin = tool_dir(host, "--bin")
    host_home = real_home / ".xxn-loop"
    launcher = "loop.exe" if os.name == "nt" else "loop"
    tools = env.get("UV_TOOL_DIR", "")
    bins = env.get("UV_TOOL_BIN_DIR", "")
    if (
        not any(k.upper() in {"UV_TOOL_DIR", "UV_TOOL_BIN_DIR"} for k in env)
        and repo_root.resolve() == REPO_ROOT
        and _same_directory(loop_home, host_home)
        and all(
            _same_directory(_expand_user_with_env(v, env), host_home)
            for k, v in env.items() if k.upper() == "XXN_LOOP_HOME" and v
        )
        and loop_exe.resolve() == (host_bin / launcher).resolve()
        and package_dir
        and _is_same_or_subpath(Path(package_dir), host_tools / "xxn-lite-loop")
    ):
        _, installed = resolve_installed_package_dir(loop_exe, env=host, which_fn=which_fn, runner=runner)
        if installed == Path(package_dir):
            return host

    if Path(tools).is_absolute() and Path(bins).is_absolute():
        protected = {host_tools, host_bin, real_home / ".local/bin", real_home / ".local/share/uv/tools"}
        for key, value in env.items():
            if key.upper() not in {"XDG_BIN_HOME", "XDG_DATA_HOME"} or not Path(value).is_absolute():
                continue
            if key.upper() == "XDG_BIN_HOME":
                protected.add(Path(value))
            else:
                protected.add(Path(value) / "uv/tools")
        targets = (Path(tools), Path(bins))
        if not any(_paths_overlap_physical(path, root) for path in targets for root in protected):
            return host | {"UV_TOOL_DIR": tools, "UV_TOOL_BIN_DIR": bins}
    raise RuntimeError("非默认升级目标须同时隔离 UV_TOOL_DIR 和 UV_TOOL_BIN_DIR，拒绝修改宿主工具目录")


_WHEEL_PROBE = """
import sys
from importlib.metadata import distributions

sys.path.insert(0, sys.argv[1])
dist, = distributions(path=[sys.argv[1]])
entries = dist.entry_points.select(group="console_scripts", name="loop")
if dist.name != "xxn-lite-loop" or len(entries) != 1:
    raise SystemExit("wheel 必须是 xxn-lite-loop 且包含唯一的 loop 命令")
entry, = entries
if entry.value != "xxn_lite_loop.cli:main" or not callable(entry.load()):
    raise SystemExit("无效的 xxn-lite-loop 或 loop 入口")
"""


def reinstall_from_commit(
    repo_root: Path,
    commit_sha: str,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> None:
    env_map = os.environ if env is None else env
    exec_fn = runner or subprocess.run
    uv_bin = which_fn("uv") if which_fn is not None else _default_which("uv", env_map)
    if not uv_bin:
        raise FileNotFoundError("未找到 uv 可执行文件，无法刷新本机 loop 安装")

    archive_proc = _run_git_bytes(repo_root, ["archive", "--format=tar", commit_sha], runner=runner)
    if archive_proc.returncode != 0:
        err = archive_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"导出 {commit_sha[:12]} 源码快照失败: {err or f'exit code {archive_proc.returncode}'}")

    with tempfile.TemporaryDirectory(prefix="xxn-loop-self-upgrade-") as tmp_dir:
        src_dir = Path(tmp_dir) / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        _extract_tar_archive(archive_proc.stdout, src_dir)

        install_env = dict(env_map)
        install_env["PYTHONUTF8"] = "1"
        install_env["PYTHONIOENCODING"] = "utf-8"
        output = Path(tmp_dir) / "wheels"
        output.mkdir()

        def run_step(cmd: list[str], action: str) -> None:
            proc = exec_fn(
                cmd, env=install_env, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                raise RuntimeError(f"{action}失败: {detail}")

        run_step(
            [uv_bin, "build", "--offline", "--wheel", "--out-dir", str(output), str(src_dir)],
            "离线构建 wheel",
        )
        wheels = list(output.glob("*.whl"))
        if len(wheels) != 1:
            raise RuntimeError("离线构建未产出唯一 wheel，已中止升级")
        wheel = str(wheels[0])
        run_step([sys.executable, "-I", "-S", "-c", _WHEEL_PROBE, wheel], "wheel 的 loop 入口校验")
        run_step([uv_bin, "tool", "install", "--offline", "--force", "--reinstall", wheel], "uv tool install 重装")


def run_upgrade(
    *,
    repo_root: Path = REPO_ROOT,
    ref: str = DEFAULT_REF,
    loop_bin: Path | str | None = None,
    package_dir: Path | str | None = None,
    loop_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
    install_fn: Callable[[Path, str], None] | None = None,
    now_fn: Callable[[], str] | None = None,
) -> UpgradeReport:
    try:
        resolved_home = resolve_loop_home(loop_home, env=env)
        history_path = resolve_history_path(resolved_home)
    except ValueError as exc:
        return UpgradeReport(
            ok=False,
            blocked=True,
            exit_code=2,
            ref=ref,
            main_sha=None,
            from_sha=None,
            to_sha=None,
            loop_bin=str(loop_bin) if loop_bin is not None else None,
            package_dir=str(package_dir) if package_dir is not None else None,
            history_path="",
            block_stage="claims",
            reasons=(str(exc),),
            error=str(exc),
        )

    try:
        loop_exe = resolve_loop_executable(
            loop_bin, repo_root=repo_root, env=env, which_fn=which_fn, runner=runner
        )
    except FileNotFoundError as exc:
        return UpgradeReport(
            ok=False,
            blocked=True,
            exit_code=2,
            ref=ref,
            main_sha=None,
            from_sha=None,
            to_sha=None,
            loop_bin=None,
            package_dir=str(package_dir) if package_dir is not None else None,
            history_path=str(history_path),
            block_stage="status",
            reasons=(str(exc),),
            error=str(exc),
        )

    status_ok, status_reasons = check_status_window(
        loop_exe,
        repo_root=repo_root,
        loop_home=resolved_home if loop_home is not None else None,
        env=env,
        runner=runner,
    )
    if not status_ok:
        return UpgradeReport(
            ok=False,
            blocked=True,
            exit_code=2,
            ref=ref,
            main_sha=None,
            from_sha=None,
            to_sha=None,
            loop_bin=str(loop_exe),
            package_dir=str(package_dir) if package_dir is not None else None,
            history_path=str(history_path),
            block_stage="status",
            reasons=status_reasons,
        )

    claims_ok, active_claims, corrupt_claims, claim_reasons = check_claims_window(resolved_home)
    if not claims_ok:
        return UpgradeReport(
            ok=False,
            blocked=True,
            exit_code=2,
            ref=ref,
            main_sha=None,
            from_sha=None,
            to_sha=None,
            loop_bin=str(loop_exe),
            package_dir=str(package_dir) if package_dir is not None else None,
            history_path=str(history_path),
            block_stage="claims",
            reasons=claim_reasons,
            active_claims=active_claims,
            corrupt_claims=corrupt_claims,
        )

    before_status = inspect_status(
        repo_root=repo_root,
        ref=ref,
        loop_bin=loop_bin,
        package_dir=package_dir,
        loop_home=resolved_home,
        env=env,
        which_fn=which_fn,
        runner=runner,
    )
    try:
        main_sha = before_status.main_sha or resolve_commit_sha(repo_root, ref, runner=runner)
    except RuntimeError as exc:
        return UpgradeReport(
            ok=False,
            blocked=False,
            exit_code=1,
            ref=ref,
            main_sha=None,
            from_sha=None,
            to_sha=None,
            loop_bin=str(loop_exe),
            package_dir=before_status.package_dir,
            history_path=str(history_path),
            error=str(exc),
        )

    from_sha = before_status.installed_sha or "unknown"

    try:
        _validate_history_target(history_path)
    except OSError as exc:
        return UpgradeReport(
            ok=False,
            blocked=False,
            exit_code=1,
            ref=ref,
            main_sha=main_sha,
            from_sha=from_sha,
            to_sha=None,
            loop_bin=str(loop_exe),
            package_dir=before_status.package_dir,
            history_path=str(history_path),
            error=f"Stage A 前置校验失败（尚未执行重装）: {exc}",
        )

    try:
        if install_fn is not None:
            install_fn(repo_root, main_sha)
        else:
            install_env = _check_upgrade_target(
                repo_root, loop_exe, resolved_home, before_status.package_dir,
                env=os.environ if env is None else env, which_fn=which_fn, runner=runner or subprocess.run,
            )
            reinstall_from_commit(repo_root, main_sha, env=install_env, which_fn=which_fn, runner=runner)
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        return UpgradeReport(
            ok=False,
            blocked=False,
            exit_code=1,
            ref=ref,
            main_sha=main_sha,
            from_sha=from_sha,
            to_sha=None,
            loop_bin=str(loop_exe),
            package_dir=before_status.package_dir,
            history_path=str(history_path),
            error=str(exc),
        )

    after_status = inspect_status(
        repo_root=repo_root,
        ref=ref,
        loop_bin=loop_bin,
        package_dir=package_dir,
        loop_home=resolved_home,
        env=env,
        which_fn=which_fn,
        runner=runner,
    )
    if not after_status.aligned:
        detail = after_status.error or (
            f"重装后仍与 {ref} ({main_sha[:12]}) 存在 {len(after_status.diff.all_files)} 处字节差异: "
            + ", ".join(after_status.diff.all_files[:10])
        )
        return UpgradeReport(
            ok=False,
            blocked=False,
            exit_code=1,
            ref=ref,
            main_sha=main_sha,
            from_sha=from_sha,
            to_sha=None,
            loop_bin=after_status.loop_bin or str(loop_exe),
            package_dir=after_status.package_dir,
            history_path=str(history_path),
            status_after=after_status,
            error=detail,
        )

    timestamp = now_fn() if now_fn is not None else _now_iso()
    try:
        entry = append_upgrade_history(
            history_path,
            upgraded_at=timestamp,
            from_sha=from_sha,
            to_sha=main_sha,
        )
    except (OSError, TimeoutError) as exc:
        recovery_cmd = build_recovery_command(
            history_path,
            upgraded_at=timestamp,
            from_sha=from_sha,
            to_sha=main_sha,
        )
        return UpgradeReport(
            ok=False,
            blocked=False,
            exit_code=4,
            ref=ref,
            main_sha=main_sha,
            from_sha=from_sha,
            to_sha=main_sha,
            loop_bin=after_status.loop_bin or str(loop_exe),
            package_dir=after_status.package_dir,
            history_path=str(history_path),
            status_after=after_status,
            recovery_command=recovery_cmd,
            error=f"CLI 已重装并与 {ref} ({main_sha[:12]}) 逐字节对齐，但追记升级历史失败（请先修复历史路径后执行恢复命令，rc=4）: {exc}",
        )

    return UpgradeReport(
        ok=True,
        blocked=False,
        exit_code=0,
        ref=ref,
        main_sha=main_sha,
        from_sha=from_sha,
        to_sha=main_sha,
        loop_bin=after_status.loop_bin or str(loop_exe),
        package_dir=after_status.package_dir,
        history_path=str(history_path),
        history_entry=entry,
        status_after=after_status,
    )


def _format_status_text(report: StatusReport) -> str:
    if report.error:
        return f"ERROR: {report.error}"
    lines = [
        f"对齐状态：{'已对齐' if report.aligned else '存在漂移'}",
        f"目标引用：{report.ref} ({report.main_sha})",
        f"已装提交：{report.installed_sha or 'unknown'}",
        f"安装包目录：{report.package_dir}",
        f"核验文件数：预期 {report.expected_file_count} / 已装 {report.installed_file_count}",
    ]
    if not report.aligned:
        if report.diff.missing:
            lines.append("缺失文件：")
            lines.extend(f"  - {p}" for p in report.diff.missing)
        if report.diff.extra:
            lines.append("多余文件：")
            lines.extend(f"  - {p}" for p in report.diff.extra)
        if report.diff.modified:
            lines.append("内容差异：")
            lines.extend(f"  - {p}" for p in report.diff.modified)
    return "\n".join(lines)


def _format_upgrade_text(report: UpgradeReport) -> str:
    if report.blocked:
        lines = [f"BLOCKED: 空窗校验未通过（阶段：{report.block_stage}），已中止升级。"]
        lines.extend(f"  - {reason}" for reason in report.reasons)
        return "\n".join(lines)
    if not report.ok:
        lines = [f"ERROR: {report.error or '升级失败'}"]
        if report.recovery_command:
            lines.append(f"恢复命令：{report.recovery_command}")
        return "\n".join(lines)
    return "\n".join(
        (
            "自举 CLI 升级并逐字节核验完成（0 差异）。",
            f"提交变更：{report.from_sha} -> {report.to_sha}",
            f"安装包目录：{report.package_dir}",
            f"历史记录：{report.history_path}",
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gate/self_host_upgrade.py",
        description="本仓自举 CLI 对齐检查与空窗受控升级工具（纯标准库）",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd_name, help_text in (
        ("status", "逐字节核验本机已装 loop 与 main 预期安装包清单是否对齐"),
        ("upgrade", "在空窗期受控刷新本机 loop、复核 0 差异并原子追记升级 SHA 时间线"),
    ):
        p = sub.add_parser(cmd_name, help=help_text, allow_abbrev=False)
        p.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
        p.add_argument("--ref", default=DEFAULT_REF, help=f"用于比对和升级的 Git 引用（默认：{DEFAULT_REF}）")
        p.add_argument("--repo-root", default=None, help="覆盖仓库根目录路径（默认：当前脚本所在仓库根）")
        p.add_argument("--loop-bin", default=None, help="显式指定已安装的 loop 可执行文件路径")
        p.add_argument("--package-dir", default=None, help="显式指定已安装的 xxn_lite_loop 包目录")
        p.add_argument("--loop-home", default=None, help="显式指定 Loop 根目录（默认读取 XXN_LOOP_HOME 或 ~/.xxn-loop）")
    rec = sub.add_parser(
        "record-history",
        help="在升级后历史追记失败（rc=4）时，加锁原子补记单条升级 SHA 历史记录",
        allow_abbrev=False,
    )
    rec.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    target_group = rec.add_mutually_exclusive_group()
    target_group.add_argument("--history-path", default=None, help="显式指定 cli-upgrade-history.jsonl 路径")
    target_group.add_argument(
        "--history-path-b64",
        default=None,
        help="以 URL-safe Base64 传入 cli-upgrade-history.jsonl 路径（用于含冲突引号与特殊字符的路径）",
    )
    target_group.add_argument(
        "--loop-home",
        default=None,
        help="显式指定 Loop 根目录（默认读取 XXN_LOOP_HOME 或 ~/.xxn-loop）",
    )
    rec.add_argument("--upgraded-at", required=True, help="原升级完成时间（ISO-8601 字符串）")
    rec.add_argument("--from-sha", required=True, help="原升级前提交 SHA（或 unknown）")
    rec.add_argument("--to-sha", required=True, help="原升级后目标提交 SHA")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
    install_fn: Callable[[Path, str], None] | None = None,
    now_fn: Callable[[], str] | None = None,
) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "status":
        repo_root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
        report = inspect_status(
            repo_root=repo_root,
            ref=args.ref,
            loop_bin=args.loop_bin,
            package_dir=args.package_dir,
            loop_home=args.loop_home,
            env=env,
            which_fn=which_fn,
            runner=runner,
        )
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            stream = sys.stderr if report.error else sys.stdout
            print(_format_status_text(report), file=stream)
        return 0 if report.aligned else 1

    if args.command == "upgrade":
        repo_root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
        report = run_upgrade(
            repo_root=repo_root,
            ref=args.ref,
            loop_bin=args.loop_bin,
            package_dir=args.package_dir,
            loop_home=args.loop_home,
            env=env,
            which_fn=which_fn,
            runner=runner,
            install_fn=install_fn,
            now_fn=now_fn,
        )
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            stream = sys.stdout if report.ok else sys.stderr
            print(_format_upgrade_text(report), file=stream)
        return report.exit_code

    if args.command == "record-history":
        env_map = os.environ if env is None else env
        error: str | None = None
        entry: dict[str, str] | None = None
        history_path_str = ""
        try:
            if args.history_path_b64 is not None:
                target_history = _expand_user_with_env(_decode_b64_arg(str(args.history_path_b64)), env_map)
            elif args.history_path is not None:
                raw_hp = str(args.history_path)
                if not raw_hp.strip():
                    raise ValueError("--history-path 不能为空")
                target_history = _expand_user_with_env(raw_hp, env_map)
            else:
                resolved_home = resolve_loop_home(args.loop_home, env=env)
                target_history = resolve_history_path(resolved_home)
            history_path_str = str(target_history)
            upgraded_at = args.upgraded_at.strip()
            from_sha = args.from_sha.strip()
            to_sha = args.to_sha.strip()
            if not upgraded_at or not from_sha or not to_sha:
                raise ValueError("--upgraded-at、--from-sha 与 --to-sha 均不能为空")
            entry = append_upgrade_history(
                target_history,
                upgraded_at=upgraded_at,
                from_sha=from_sha,
                to_sha=to_sha,
            )
        except (OSError, TimeoutError, ValueError) as exc:
            error = str(exc)

        ok = error is None and entry is not None
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": ok,
                        "mode": "record-history",
                        "history_path": history_path_str,
                        "history_entry": entry,
                        "error": error,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif ok:
            assert entry is not None
            print(
                f"已补记升级历史：{history_path_str}"
                f"（{entry['from_sha']} -> {entry['to_sha']} @ {entry['upgraded_at']}）"
            )
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return 0 if ok else 1

    parser.error(f"未知子命令: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
