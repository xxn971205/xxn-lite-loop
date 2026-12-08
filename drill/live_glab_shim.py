"""Cross-platform GitLab `glab api` trace shim (via `sitecustomize.py` + POSIX PATH fallback) and trace enricher."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from drill.sandbox_io import format_cmd_arg, write_utf8_lf

_GLAB_PROXY_SCRIPT = r'''import json, os, re, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

def _parse_api_args(argv):
    method, endpoint, input_src, include_headers, i = "GET", "", None, False, 2
    while i < len(argv):
        tok = argv[i]
        if tok in {"-X", "--method"} and i + 1 < len(argv):
            method, i = argv[i + 1].upper(), i + 2
        elif tok.startswith("--method="):
            method, i = tok.split("=", 1)[1].upper(), i + 1
        elif tok in {"--input", "-F", "-f"} and i + 1 < len(argv):
            if tok == "--input": input_src = argv[i + 1]
            i += 2
        elif tok.startswith("--input="):
            input_src, i = tok.split("=", 1)[1], i + 1
        elif tok in {"--hostname", "-H", "--header"} and i + 1 < len(argv):
            i += 2
        elif tok.startswith(("--hostname=", "--header=")):
            i += 1
        elif tok in {"-i", "--include"}:
            include_headers, i = True, i + 1
        elif tok.startswith("-"):
            i += 1
        else:
            endpoint, i = tok, i + 1
    return method, endpoint, input_src, include_headers

def _parse_resp(raw_data, include_headers, rc):
    if raw_data is None:
        text = ""
    elif isinstance(raw_data, (bytes, bytearray)):
        text = raw_data.decode("utf-8", errors="replace")
    else:
        text = str(raw_data)
    status, body = (200 if rc == 0 else 500), text
    if include_headers:
        blocks = re.split(r"\r?\n\r?\n", text)
        idx = 0
        while idx < len(blocks) - 1 and blocks[idx].startswith("HTTP/"):
            m = re.match(r"^HTTP/\S+\s+(\d{3})", blocks[idx].splitlines()[0])
            if m: status = int(m.group(1))
            idx += 1
        body = "\n\n".join(blocks[idx:]) if idx > 0 else text
    try:
        return status, (json.loads(body) if body.strip() else {})
    except ValueError:
        return status, {"raw": body}

def _strip_shim_env(base_env, shim_dir):
    env = dict(base_env)
    if not shim_dir:
        return env
    norm = os.path.normcase(os.path.abspath(shim_dir))
    for key in ("PATH", "PYTHONPATH"):
        val = env.get(key)
        if not val:
            continue
        kept = [p for p in val.split(os.pathsep) if p and os.path.normcase(os.path.abspath(p)) != norm]
        if kept:
            env[key] = os.pathsep.join(kept)
        elif key == "PYTHONPATH":
            env.pop(key, None)
        else:
            env[key] = ""
    return env

def _build_real_cmd(real_bin, args_tail):
    if not real_bin:
        return None
    if real_bin.lower().endswith(".py"):
        return [sys.executable, real_bin, *args_tail]
    return [real_bin, *args_tail]

def _append_trace(trace_file, argv, input_data, stdout_data, rc):
    method, endpoint, input_src, include_headers = _parse_api_args(argv)
    req_obj = {}
    try:
        if input_src == "-" and input_data:
            raw_in = input_data.decode("utf-8", errors="replace") if isinstance(input_data, (bytes, bytearray)) else str(input_data)
            req_obj = json.loads(raw_in)
        elif input_src and Path(input_src).is_file():
            req_obj = json.loads(Path(input_src).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        req_obj = {}
    status, resp_obj = _parse_resp(stdout_data, include_headers, rc)
    entry = {
        "method": method,
        "path": "/api/v4/" + endpoint.lstrip("/"),
        "request": req_obj if isinstance(req_obj, dict) else {},
        "status": status,
        "response": resp_obj,
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    p = Path(trace_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def main():
    real_bin = os.environ.get("XXN_GLAB_REAL_BIN", "")
    trace_file = os.environ.get("XXN_GLAB_TRACE_FILE", "")
    shim_dir = os.environ.get("XXN_GLAB_SHIM_DIR", "")
    argv = sys.argv
    reads_stdin = any(
        (argv[i] in {"--input", "-F", "-f"} and i + 1 < len(argv) and argv[i + 1] == "-") or argv[i] == "--input=-"
        for i in range(1, len(argv))
    )
    stdin_bytes = sys.stdin.buffer.read() if reads_stdin else None
    env = _strip_shim_env(os.environ, shim_dir)
    real_cmd = _build_real_cmd(real_bin, argv[1:]) or ["glab", *argv[1:]]
    proc = subprocess.run(real_cmd, input=stdin_bytes, capture_output=True, env=env, check=False)
    sys.stdout.buffer.write(proc.stdout); sys.stdout.buffer.flush()
    sys.stderr.buffer.write(proc.stderr); sys.stderr.buffer.flush()
    if trace_file and len(argv) >= 2 and argv[1] == "api":
        _append_trace(trace_file, argv, stdin_bytes, proc.stdout, int(proc.returncode))
    return int(proc.returncode)

if __name__ == "__main__":
    raise SystemExit(main())
'''

_GLAB_SITECUSTOMIZE_SCRIPT = r'''import importlib.util, os, subprocess
from pathlib import Path

def _install_xxn_glab_trace_hook():
    if not os.environ.get("XXN_GLAB_TRACE_FILE") or getattr(subprocess.run, "_xxn_glab_trace_wrapped", False):
        return
    proxy_path = Path(__file__).with_name("_glab_trace_proxy.py")
    if not proxy_path.is_file():
        return
    spec = importlib.util.spec_from_file_location("_xxn_glab_trace_proxy", str(proxy_path))
    if spec is None or spec.loader is None:
        return
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    orig_run = subprocess.run

    def _traced_run(*pargs, **kwargs):
        raw_args = pargs[0] if pargs else kwargs.get("args")
        if isinstance(raw_args, (list, tuple)) and len(raw_args) >= 1:
            exe = os.path.basename(str(raw_args[0])).lower()
            if exe in {"glab", "glab.exe"}:
                argv_str = [str(a) for a in raw_args]
                call_kwargs = dict(kwargs)
                base_env = call_kwargs.get("env")
                eff_env = os.environ if base_env is None else base_env
                cur_trace = eff_env.get("XXN_GLAB_TRACE_FILE") or os.environ.get("XXN_GLAB_TRACE_FILE", "")
                real_bin = eff_env.get("XXN_GLAB_REAL_BIN") or os.environ.get("XXN_GLAB_REAL_BIN", "")
                shim_dir = eff_env.get("XXN_GLAB_SHIM_DIR") or os.environ.get("XXN_GLAB_SHIM_DIR", str(proxy_path.parent))
                real_cmd = proxy._build_real_cmd(real_bin, argv_str[1:]) or argv_str
                call_kwargs["env"] = proxy._strip_shim_env(eff_env, shim_dir)
                new_pargs = (real_cmd, *pargs[1:]) if pargs else pargs
                if not pargs:
                    call_kwargs["args"] = real_cmd
                try:
                    proc = orig_run(*new_pargs, **call_kwargs)
                except subprocess.CalledProcessError as exc:
                    if cur_trace and len(argv_str) >= 2 and argv_str[1] == "api":
                        proxy._append_trace(cur_trace, argv_str, call_kwargs.get("input"), exc.stdout, int(exc.returncode))
                    raise
                if cur_trace and len(argv_str) >= 2 and argv_str[1] == "api":
                    proxy._append_trace(cur_trace, argv_str, call_kwargs.get("input"), proc.stdout, int(proc.returncode))
                return proc
        return orig_run(*pargs, **kwargs)

    _traced_run._xxn_glab_trace_wrapped = True
    subprocess.run = _traced_run

_install_xxn_glab_trace_hook()
'''


def _issue_ref_from_baseline(branch: str) -> str | None:
    m = re.fullmatch(r"loop/(.+)-([1-9]\d*)-main", str(branch or "").strip())
    return f"{m.group(1).replace('+', '/')}#{m.group(2)}" if m else None


class GlabTraceShim:
    """Cross-platform `sitecustomize.py` (+ POSIX PATH) shim that transparently logs `glab api` calls to JSONL."""

    def __init__(self, trace_file: Path | str, *, real_glab: str | None = None, python_exe: str | None = None) -> None:
        self.trace_file = Path(trace_file).resolve()
        resolved = real_glab or shutil.which("glab")
        if not resolved:
            raise FileNotFoundError("glab executable not found on PATH and real_glab was not provided")
        self.real_glab, self.python_exe = str(resolved), python_exe or sys.executable
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.shim_dir: Path | None = None

    def start(self) -> Path:
        if self.shim_dir is not None:
            return self.shim_dir
        self._tmpdir = tempfile.TemporaryDirectory(prefix="xxn-glab-shim-")
        self.shim_dir = Path(self._tmpdir.name).resolve()
        proxy_py = self.shim_dir / "_glab_trace_proxy.py"
        write_utf8_lf(proxy_py, _GLAB_PROXY_SCRIPT)
        write_utf8_lf(self.shim_dir / "sitecustomize.py", _GLAB_SITECUSTOMIZE_SCRIPT)
        if os.name != "nt":
            sh_path = self.shim_dir / "glab"
            write_utf8_lf(sh_path, f'#!/bin/sh\nexec {format_cmd_arg(self.python_exe, is_windows=False)} {format_cmd_arg(str(proxy_py), is_windows=False)} "$@"\n')
            sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return self.shim_dir

    def env_overlay(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        shim_dir = self.start()
        src = os.environ if base_env is None else base_env
        old_pp = src.get("PYTHONPATH", "")
        overlay: dict[str, str] = {
            "PYTHONPATH": f"{shim_dir}{os.pathsep}{old_pp}" if old_pp else str(shim_dir),
            "XXN_GLAB_REAL_BIN": self.real_glab,
            "XXN_GLAB_TRACE_FILE": str(self.trace_file),
            "XXN_GLAB_SHIM_DIR": str(shim_dir),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        if os.name != "nt":
            old_path = src.get("PATH", "")
            overlay["PATH"] = f"{shim_dir}{os.pathsep}{old_path}" if old_path else str(shim_dir)
        return overlay

    def read_trace(self) -> list[dict[str, Any]]:
        if not self.trace_file.is_file():
            return []
        return [json.loads(ln) for ln in self.trace_file.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def close(self) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = self.shim_dir = None

    def __enter__(self) -> GlabTraceShim:
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def enrich_gitlab_api_trace(
    raw_trace: Sequence[Mapping[str, Any]],
    *,
    tracked_issues: Mapping[str, str],
    before_labels_by_issue: Mapping[str, Sequence[str]] | None = None,
    mr_issue_map: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Populate `issue`, `labels_before`, and `hydrated_comment_ids` on raw `GlabTraceShim` entries."""
    tracked_set = set(tracked_issues.values())
    running_labels = {ref: list(labels) for ref, labels in (before_labels_by_issue or {}).items()}
    mr_map = {str(k): str(v) for k, v in (mr_issue_map or {}).items()}
    enriched: list[dict[str, Any]] = []
    for raw in raw_trace:
        entry = deepcopy(dict(raw))
        method = str(entry.get("method") or "").upper()
        path = urlsplit(str(entry.get("path") or "")).path.strip("/").removeprefix("api/v4/")
        resp = entry.get("response")
        if m_proj := re.match(r"^projects/([^/]+)/(.*)$", path):
            repo, rest = unquote(m_proj.group(1)), m_proj.group(2)
            if rest == "issues" and method == "POST" and isinstance(resp, Mapping) and resp.get("iid") is not None:
                ref = f"{repo}#{resp['iid']}"
                if ref in tracked_set:
                    entry["issue"] = ref
                if isinstance(resp.get("labels"), list):
                    running_labels[ref] = [str(lb) for lb in resp["labels"]]
            elif m_iss := re.fullmatch(r"issues/(\d+)", rest):
                ref = f"{repo}#{m_iss.group(1)}"
                if ref in tracked_set:
                    entry.setdefault("issue", ref)
                if method == "PUT" and "labels_before" not in entry:
                    entry["labels_before"] = list(running_labels.get(ref, []))
                if method in {"GET", "PUT"} and isinstance(resp, Mapping) and isinstance(resp.get("labels"), list):
                    running_labels[ref] = [str(lb) for lb in resp["labels"]]
            elif m_notes := re.fullmatch(r"issues/(\d+)/notes(?:/(\d+))?", rest):
                ref = f"{repo}#{m_notes.group(1)}"
                if ref in tracked_set:
                    entry.setdefault("issue", ref)
                if method == "GET" and m_notes.group(2) is None and isinstance(resp, list):
                    entry["hydrated_comment_ids"] = [
                        int(n["id"]) for n in resp if isinstance(n, Mapping) and n.get("system") is False and n.get("id") is not None
                    ]
            elif m_mr := re.fullmatch(r"merge_requests/(\d+)(?:/.*)?", rest):
                iid_str = m_mr.group(1)
                resolved = entry.get("issue") or mr_map.get(f"{repo}!{iid_str}") or mr_map.get(iid_str)
                if not resolved and isinstance(resp, Mapping):
                    resolved = next(
                        (cand for bk in ("target_branch", "source_branch") if (cand := _issue_ref_from_baseline(str(resp.get(bk) or ""))) and cand in tracked_set),
                        None,
                    )
                if resolved and resolved in tracked_set:
                    entry["issue"] = resolved
        enriched.append(entry)
    return enriched
