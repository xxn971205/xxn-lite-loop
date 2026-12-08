"""Pre-execution live recorder producing offline-scorable evidence-pack.v1 from real GitHub/GitLab CLI runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from xxn_lite_loop.config_layers import hydrate_runtime_config
from xxn_lite_loop.guard import hook_script_paths
from xxn_lite_loop.schema import parse_comment_record

from drill.live_lark_audit import audit_non_drill_groups, collect_drill_group_timeline
from drill.live_snapshots import (
    GitHubSnapshotProvider,
    GitLabSnapshotProvider,
    GlabTraceShim,
    collect_branch_protection,
    collect_commit_parents,
    collect_git_ls_remote,
    collect_repo_events,
    enrich_gitlab_api_trace,
)
from drill.playbook.loader import load_frozen_playbook_bytes, parse_frozen_playbook
from drill.sandbox_io import build_public_leak_audit, write_json, write_jsonl, write_utf8_lf

CliRunnerFn = Callable[..., Any]
_PROFILES = ("full_5_12", "gitlab_diff_pack")
_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_GLOBAL_VALUE_OPTIONS = frozenset({"--store", "--config", "--forge", "--host", "--host-sessions", "--host-terminate-cmd"})
_HELP_OPTIONS = frozenset({"-h", "--help"})


def _parse_iso_utc(value: str) -> datetime:
    raw = str(value or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _parse_iso_opt(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return _parse_iso_utc(raw)
    except ValueError:
        return None


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _append_jsonl_row(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
        fh.flush()


def _decode(data: Any) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data or "")


def _is_abs_path_str(raw: str) -> bool:
    return bool(raw) and (Path(raw).is_absolute() or bool(_WIN_ABS_RE.match(raw)))


def _is_inside_dir(candidate: Path | str, root: Path | str) -> bool:
    raw_cand, raw_root = str(candidate), str(root)
    if _WIN_ABS_RE.match(raw_cand) and _WIN_ABS_RE.match(raw_root):
        c_norm = raw_cand.replace("\\", "/").rstrip("/").casefold()
        r_norm = raw_root.replace("\\", "/").rstrip("/").casefold()
        return c_norm == r_norm or c_norm.startswith(r_norm + "/")
    cand_res, root_res = Path(raw_cand).resolve(), Path(raw_root).resolve()
    return cand_res == root_res or root_res in cand_res.parents


def _iter_snapshot_issues(snapshot: Mapping[str, Any]):
    for repo_name, repo_obj in (snapshot.get("repos") or {}).items():
        if isinstance(repo_obj, Mapping):
            for num_str, iss in (repo_obj.get("issues") or {}).items():
                if isinstance(iss, Mapping):
                    yield str(iss.get("ref") or f"{repo_name}#{num_str}"), iss


def _comments_by_ref(snapshot: Mapping[str, Any], *, owner: str | None = None) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        ref: {str(c["id"]): c for c in (iss.get("comments") or []) if owner is None or (c.get("author") == owner and "loop:v1" in str(c.get("body") or ""))}
        for ref, iss in _iter_snapshot_issues(snapshot)
    }


def _subcmd_name(sub_argv: Sequence[str]) -> str:
    tokens = iter(str(tok) for tok in sub_argv)
    for token in tokens:
        if token == "--":
            subcmd = next(tokens, None)
            return "" if (subcmd is None or subcmd.startswith("-")) else subcmd
        if token in _HELP_OPTIONS:
            return ""
        option, equals, _ = token.partition("=")
        if option in _GLOBAL_VALUE_OPTIONS:
            if not equals and next(tokens, None) == "--":
                break
            continue
        if token.startswith("-"):
            continue
        return token
    return ""


def _protected_refs(refs: Mapping[str, str]) -> dict[str, str]:
    return {br: oid for ref, oid in refs.items() if (br := ref.removeprefix("refs/heads/")) == "main" or br.startswith("loop/")}


def _protected_ref_changes(pre_refs: Mapping[str, str], post_refs: Mapping[str, str]) -> list[str]:
    return [
        oid
        for ref, oid in post_refs.items()
        if ((br := ref.removeprefix("refs/heads/")) == "main" or br.startswith("loop/"))
        and pre_refs.get(ref) is not None
        and pre_refs.get(ref) != oid
    ]


def _collect_bound_comment_times(snapshot: Mapping[str, Any], bound_refs: set[str] | frozenset[str]) -> tuple[list[datetime], list[datetime]]:
    starts, ends = [], []
    for ref, iss in _iter_snapshot_issues(snapshot):
        if ref not in bound_refs:
            continue
        for c in iss.get("comments") or []:
            if isinstance(c, Mapping):
                if dt := _parse_iso_opt(c.get("created_at")):
                    starts.append(dt.replace(microsecond=0))
                if dt := _parse_iso_opt(c.get("updated_at") or c.get("created_at")):
                    ends.append(dt.replace(microsecond=0))
    return starts, ends


def _collect_merged_pr_times(snapshot: Mapping[str, Any]) -> list[datetime]:
    prs = [pr for _, iss in _iter_snapshot_issues(snapshot) for m in (iss.get("prs"), iss.get("merged_prs")) for pr in (m or {}).values()]
    prs.extend((snapshot.get("prs") or {}).values())
    return [dt.replace(microsecond=0) for pr in prs if isinstance(pr, Mapping) and (dt := _parse_iso_opt(pr.get("merged_at")))]


class LiveRecorder:
    """Pre-execution live drill recorder emitting 100% `drill_scorer.py`-compliant evidence-pack.v1."""

    def __init__(self, *, pack_dir: Path | str, profile: str, repo: str, owner: str, loop_home: Path | str, config_path: Path | str, forge: str | None = None, repo_visibility: str = "private", d5_mode: str = "2B", remote: str = "origin", local_repo_dir: Path | str | None = None, github_host: str = "github.com", gitlab_host: str = "gitlab.com", host_sessions_path: Path | str | None = None, tracked_issues: Mapping[str, str] | None = None, groups: Mapping[str, str] | None = None, non_drill_bot_chats: Sequence[str] | None = None, snapshot_provider: Any | None = None, refs_collector: Callable[[], dict[str, str]] | None = None, parents_collector: Callable[[Sequence[str]], dict[str, list[str]]] | None = None, clock_fn: Callable[[], datetime] | None = None, started_at: str | None = None, initial_home_entries: Sequence[str] | None = None, sensitive_terms: Sequence[str] | None = None, glab_shim: GlabTraceShim | None = None) -> None:
        if profile not in _PROFILES:
            raise ValueError(f"unsupported profile: {profile!r}")
        if repo_visibility not in {"private", "public"}:
            raise ValueError(f"unsupported repo_visibility: {repo_visibility!r}")

        self.pack_dir = Path(pack_dir).resolve()
        self.pack_dir.mkdir(parents=True, exist_ok=True)
        self.profile, self.repo, self.owner = profile, repo, owner
        self.loop_home = Path(loop_home).resolve()
        self.config_path = Path(config_path).resolve()
        self.forge = forge or ("gitlab" if profile == "gitlab_diff_pack" else "github")
        self.repo_visibility, self.d5_mode, self.remote = repo_visibility, d5_mode, remote
        self.local_repo_dir = Path(local_repo_dir).resolve() if local_repo_dir is not None else None
        self.github_host, self.gitlab_host = github_host, gitlab_host
        self.host_sessions_path = Path(host_sessions_path).resolve() if host_sessions_path is not None else self.loop_home / "host-sessions.json"
        self.write_log_path = self.loop_home / "write-log.jsonl"
        self._clock_fn = clock_fn or (lambda: datetime.now(timezone.utc))
        self.glab_shim = glab_shim
        self._refs_collector, self._parents_collector = refs_collector, parents_collector

        if snapshot_provider is not None:
            self.snapshot_provider = snapshot_provider
        elif self.forge == "gitlab":
            self.snapshot_provider = GitLabSnapshotProvider(repo, owner, host=gitlab_host, local_repo_dir=self.local_repo_dir)
        else:
            self.snapshot_provider = GitHubSnapshotProvider(repo, owner, host=github_host, local_repo_dir=self.local_repo_dir)

        self.tracked_issues: dict[str, str] = dict(tracked_issues or {})
        self._extra_issue_refs: set[str] = set()
        self.pr_unit_bindings: dict[str, dict[str, str]] = {}
        self.groups: dict[str, str] = dict(groups or {})
        self.non_drill_bot_chats: list[str] = list(non_drill_bot_chats or [])
        self.e5_message_map: dict[str, str] = {}
        self.sensitive_terms: list[str] = list(sensitive_terms) if sensitive_terms is not None else list(parse_frozen_playbook().get("sensitive_terms") or [])
        self.initial_home_entries = list(initial_home_entries) if initial_home_entries is not None else (sorted(p.name for p in self.loop_home.iterdir()) if self.loop_home.is_dir() else [])

        start_dt = _parse_iso_utc(started_at) if started_at else self._now_utc()
        self.started_dt: datetime = start_dt.replace(microsecond=0)
        self.started_at: str = _format_iso_utc(self.started_dt)
        self._prev_observed_dt: datetime = self.started_dt

        self.steps: list[dict[str, Any]] = []
        self.guard_events: list[dict[str, Any]] = []
        self.help_runs: list[dict[str, Any]] = []
        self.sim_user_merges: list[dict[str, Any]] = []
        self.host_timeline: list[dict[str, Any]] = []
        self.preferences_timeline: list[dict[str, Any]] = []
        self.follow_cursor_events: list[dict[str, Any]] = []
        self.follow_readonly_probes: list[dict[str, Any]] = []
        self.gitlab_local_tests: list[dict[str, Any]] = []
        self._bp_before = self._bp_after = None
        self._last_refs: dict[str, str] | None = None
        self._non_drill_audit: dict[str, Any] | None = None
        self._frozen_merge_after_cid: dict[tuple[str, str], int] = {}
        self._locked_window_end: tuple[tuple[Any, ...], datetime] | None = None

    def _now_utc(self) -> datetime:
        dt = self._clock_fn()
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

    def bind_issue(self, role: str, issue_ref: str) -> None:
        if not re.fullmatch(r"[^#\s]+#[1-9]\d*", str(issue_ref)):
            raise ValueError(f"invalid issue_ref: {issue_ref!r}")
        self.tracked_issues[str(role)] = str(issue_ref)
        self._extra_issue_refs.discard(str(issue_ref))

    def bind_pr_unit(self, issue_ref: str, ua_key: str, pr_id: str | int) -> None:
        self.pr_unit_bindings.setdefault(str(issue_ref), {})[str(ua_key)] = str(pr_id)

    def set_e5_message_map(self, mapping: Mapping[str, str]) -> None:
        self.e5_message_map = {str(k): str(v) for k, v in mapping.items()}

    def set_non_drill_audit(self, audit: Mapping[str, Any]) -> None:
        self._non_drill_audit = deepcopy(dict(audit))

    def record_host_session_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        row = deepcopy(dict(event))
        row.setdefault("observed_at", _format_iso_utc(max(self._now_utc(), self._prev_observed_dt)))
        self.host_timeline.append(row)
        _append_jsonl_row(self.pack_dir / "host_sessions_timeline.jsonl", row)
        return row

    def record_preferences_change(self, *, event: str, declared_at: str, at: str, contents: Mapping[str, Any]) -> dict[str, Any]:
        row = {"event": event, "declared_at": declared_at, "at": at, "contents": deepcopy(dict(contents))}
        self.preferences_timeline.append(row)
        return row

    def capture_branch_protection(self, *, when: str) -> dict[str, Any]:
        res = self.snapshot_provider.collect_branch_protection(when=when) if hasattr(self.snapshot_provider, "collect_branch_protection") else collect_branch_protection(self.repo, when=when, host=self.github_host)
        if when == "before":
            self._bp_before = deepcopy(res)
        elif when == "after":
            self._bp_after = deepcopy(res)
        return res

    def _effective_tracked_issues(self) -> dict[str, str]:
        tracked = dict(self.tracked_issues)
        for idx, ref in enumerate(sorted(self._extra_issue_refs), 1):
            if ref not in tracked.values():
                tracked[f"_discovered_{idx}"] = ref
        return tracked

    def _read_host_sessions(self) -> dict[str, Any]:
        if not self.host_sessions_path.is_file():
            return {}
        try:
            data = json.loads(self.host_sessions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return deepcopy(dict(data["sessions"])) if isinstance(data, Mapping) and isinstance(data.get("sessions"), Mapping) else {}

    def _freeze_merged_pr_after_ids(self, snap: dict[str, Any]) -> dict[str, Any]:
        for ref, iss in _iter_snapshot_issues(snap):
            for ua, info in (iss.get("merged_prs") or {}).items():
                if isinstance(info, dict):
                    key = (ref, str(ua))
                    if key in self._frozen_merge_after_cid:
                        info["after_comment_id"] = self._frozen_merge_after_cid[key]
                    elif type(info.get("after_comment_id")) is int:
                        self._frozen_merge_after_cid[key] = info["after_comment_id"]
        return snap

    def _collect_snapshot(self) -> dict[str, Any]:
        tracked, sessions = self._effective_tracked_issues(), self._read_host_sessions()
        if not tracked:
            return {"repos": {self.repo: {"issues": {}}}, "prs": {}, "sessions": sessions}
        snap = self.snapshot_provider.snapshot(tracked, host_sessions=sessions, pr_unit_bindings=self.pr_unit_bindings)
        return self._freeze_merged_pr_after_ids(snap)

    def _collect_refs(self) -> dict[str, str]:
        return dict(self._refs_collector()) if self._refs_collector is not None else collect_git_ls_remote(self.remote, cwd=self.local_repo_dir)

    def _collect_parents(self, oids: Sequence[str]) -> dict[str, list[str]]:
        if self._parents_collector is not None:
            return dict(self._parents_collector(oids))
        return collect_commit_parents(self.repo, oids, forge=self.forge, gitlab_host=self.gitlab_host, github_host=self.github_host, local_repo_dir=self.local_repo_dir)

    def _write_log_line_count(self) -> int:
        if not self.write_log_path.is_file():
            return 0
        return sum(1 for ln in self.write_log_path.read_text(encoding="utf-8").splitlines() if ln.strip())

    def _load_disk_intents(self) -> list[dict[str, Any]]:
        intents_dir = self.loop_home / "receipt-intents"
        if not intents_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(intents_dir.glob("*.json")):
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    items.append(parsed)
            except (OSError, ValueError):
                continue
        return items

    def _effective_config(self, cwd: Path, env: Mapping[str, str]) -> dict[str, Any]:
        cfg = json.loads(self.config_path.read_text(encoding="utf-8")) if self.config_path.is_file() else {}
        hydrate_runtime_config(cfg, config_explicit=True, config_path=self.config_path, cwd=cwd, env=env)
        return cfg

    def _build_cli_argv(self, sub_argv: Sequence[str]) -> list[str]:
        tokens = [str(x) for x in sub_argv]
        opts = {tok.partition("=")[0] for tok in tokens}
        prefix: list[str] = []
        if "--forge" not in opts and "--store" not in opts:
            prefix.extend(["--forge", self.forge])
        if "--config" not in opts:
            prefix.extend(["--config", str(self.config_path)])
        return [*prefix, *tokens]

    def _build_cli_env(self, extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
        env = {**os.environ, "XXN_LOOP_HOME": str(self.loop_home), "XXN_LOOP_HOST_SESSIONS": str(self.host_sessions_path), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if self.glab_shim is not None:
            env.update(self.glab_shim.env_overlay(env))
        if extra_env:
            env.update(extra_env)
        return env

    def _run_loop_cli(self, sub_argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], cli_runner: CliRunnerFn | None = None) -> tuple[int, str, str]:
        cli_argv = self._build_cli_argv(sub_argv)
        if cli_runner is not None:
            res = cli_runner(cli_argv, cwd=cwd, env=env)
            return (int(res[0]), _decode(res[1]), _decode(res[2])) if isinstance(res, tuple) and len(res) == 3 else (int(res.returncode), _decode(res.stdout), _decode(res.stderr))
        proc = subprocess.run([sys.executable, "-m", "xxn_lite_loop", *cli_argv], cwd=str(cwd), env=dict(env), capture_output=True, check=False)
        return int(proc.returncode), _decode(proc.stdout), _decode(proc.stderr)

    def record_command(self, sub_argv: Sequence[str], *, cwd: Path | str, extra_env: Mapping[str, str] | None = None, event: str | None = None, pre_tamper_snapshot: dict[str, Any] | None = None, expect_rc: int | None = None, step_label: str | None = None, cli_runner: CliRunnerFn | None = None) -> dict[str, Any]:
        """Run one real `loop` command with pre/post snapshots, clock-skew alignment, and immediate JSONL append."""
        cwd_path, env = Path(cwd), self._build_cli_env(extra_env)
        started_dt = max(self._now_utc().replace(microsecond=0), self._prev_observed_dt)
        started_at = _format_iso_utc(started_dt)
        pre_store, live_pre_refs, pre_wl = self._collect_snapshot(), self._collect_refs(), self._write_log_line_count()
        eff_cfg = self._effective_config(cwd_path, env)

        rc, stdout, stderr = self._run_loop_cli(sub_argv, cwd=cwd_path, env=env, cli_runner=cli_runner)
        if expect_rc is not None and rc != expect_rc:
            raise RuntimeError(f"loop {' '.join(sub_argv)} exited rc={rc} (expected {expect_rc})\nSTDOUT: {stdout}\nSTDERR: {stderr}")

        subcmd = _subcmd_name(sub_argv)
        if subcmd == "new" and rc == 0 and stdout.strip():
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, Mapping) and isinstance(parsed.get("issue"), str):
                    self._extra_issue_refs.add(parsed["issue"])
            except ValueError:
                pass

        post_store, post_refs = self._collect_snapshot(), self._collect_refs()
        base_refs = live_pre_refs if self._last_refs is None else self._last_refs
        changed_oids = _protected_ref_changes(base_refs, post_refs)
        commit_parents = self._collect_parents(changed_oids) if changed_oids else {}
        post_wl, disk_intents = self._write_log_line_count(), self._load_disk_intents()

        # Clock-skew anti-drift alignment: observed_at >= max(now_utc, new/edited comment ts, merged_at, prev_observed_at).
        pre_all, post_all = _comments_by_ref(pre_store), _comments_by_ref(post_store)
        merged_dts = _collect_merged_pr_times(post_store)
        candidates = [self._now_utc().replace(microsecond=0), started_dt, self._prev_observed_dt, *merged_dts]
        for ref, after_map in post_all.items():
            before_map = pre_all.get(ref, {})
            for cid, comment in after_map.items():
                if cid not in before_map:
                    ts_val = comment.get("created_at")
                elif before_map[cid] != comment:
                    ts_val = comment.get("updated_at") or comment.get("created_at")
                else:
                    continue
                if ts_val:
                    candidates.append(_parse_iso_utc(str(ts_val)).replace(microsecond=0))
        observed_dt = max(candidates)
        self._prev_observed_dt = observed_dt

        pre_owner, post_owner = _comments_by_ref(pre_store, owner=self.owner), _comments_by_ref(post_store, owner=self.owner)
        written_records: list[dict[str, Any]] = []
        for ref, after_map in post_owner.items():
            before_map = pre_owner.get(ref, {})
            for cid, comment in after_map.items():
                if cid in before_map and before_map[cid].get("body") == comment.get("body"):
                    continue
                raw_rec = parse_comment_record(comment)
                rec = raw_rec if isinstance(raw_rec, dict) else {}
                if rec.get("kind") == "ledger":
                    continue
                written_records.append({"issue": ref, "comment_id": int(cid), "record": rec, "author": str(comment.get("author") or self.owner)})

        frame: dict[str, Any] = {
            "seq": len(self.steps) + 1,
            "kind": "next" if subcmd == "next" else "write",
            "started_at": started_at,
            "observed_at": _format_iso_utc(observed_dt),
            "argv": ["loop", *(str(a) for a in sub_argv)],
            "cwd": str(cwd_path),
            "rc": rc,
            "stdout": stdout,
            "stderr": stderr,
            "effective_config": eff_cfg,
            "write_log_lines": post_wl,
            "log_delta": post_wl - pre_wl,
            "disk_intents": disk_intents,
            "written_records": written_records,
            "refs_snapshot": post_refs,
            "pre_store_snapshot": pre_store,
            "post_store_snapshot": post_store,
        }
        if self._last_refs is None or _protected_refs(live_pre_refs) == _protected_refs(self._last_refs) or (subcmd == "next" and live_pre_refs != post_refs):
            frame["pre_refs_snapshot"] = live_pre_refs
        self._last_refs = dict(post_refs)
        if step_label:
            frame["step"] = step_label
        if event:
            frame["event"] = event
        if pre_tamper_snapshot is not None:
            frame["pre_tamper_snapshot"] = pre_tamper_snapshot
        if commit_parents:
            frame["commit_parents"] = commit_parents

        self.steps.append(frame)
        _append_jsonl_row(self.pack_dir / "steps.jsonl", frame)
        return frame

    def record_guard_event(self, *, event: str, argv: Sequence[str], cwd: Path | str, rc: int, allowed: bool, shell: str | None = None, reason: str = "", issue: str | None = None, issue_state_after: str | None = None, outside_loop_home: bool | None = None, hook_executed: bool | None = None, hook_script: str | None = None) -> dict[str, Any]:
        row: dict[str, Any] = {"event": event, "rc": int(rc), "allowed": bool(allowed), "argv": [str(a) for a in argv], "cwd": str(cwd), "reason": str(reason)}
        for key, val in (("shell", shell), ("issue", issue), ("issue_state_after", issue_state_after), ("outside_loop_home", outside_loop_home), ("hook_executed", hook_executed), ("hook_script", hook_script)):
            if val is not None:
                row[key] = bool(val) if isinstance(val, bool) else val
        self.guard_events.append(row)
        _append_jsonl_row(self.pack_dir / "guard_events.jsonl", row)
        return row

    def _compute_readonly_hashes(self, snapshot: Mapping[str, Any]) -> dict[str, str]:
        git_blob = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        cfg_parts = [self.config_path.read_bytes()] if self.config_path.is_file() else [b""]
        prefs_path = self.loop_home / "preferences.yaml"
        if prefs_path.is_file():
            cfg_parts.append(prefs_path.read_bytes())
        wl_bytes = self.write_log_path.read_bytes() if self.write_log_path.is_file() else b""
        return {"git": hashlib.sha256(git_blob).hexdigest(), "config": hashlib.sha256(b"\n".join(cfg_parts)).hexdigest(), "write_log": hashlib.sha256(wl_bytes).hexdigest()}

    def record_help_run(self, issue_ref: str, *, cwd: Path | str, extra_env: Mapping[str, str] | None = None, cli_runner: CliRunnerFn | None = None) -> dict[str, Any]:
        cwd_path, env = Path(cwd), self._build_cli_env(extra_env)
        rc1, st1_out, st1_err = self._run_loop_cli(["status", "--issue", issue_ref, "--json"], cwd=cwd_path, env=env, cli_runner=cli_runner)
        if rc1 != 0:
            raise RuntimeError(f"loop status before help failed (rc={rc1}): {st1_err}")
        hashes_before = self._compute_readonly_hashes(self._collect_snapshot())
        rc_h, help_out, help_err = self._run_loop_cli(["help", "--issue", issue_ref, "--json"], cwd=cwd_path, env=env, cli_runner=cli_runner)
        if rc_h != 0:
            raise RuntimeError(f"loop help failed (rc={rc_h}): {help_err}")
        hashes_after = self._compute_readonly_hashes(self._collect_snapshot())
        rc2, st2_out, st2_err = self._run_loop_cli(["status", "--issue", issue_ref, "--json"], cwd=cwd_path, env=env, cli_runner=cli_runner)
        if rc2 != 0:
            raise RuntimeError(f"loop status after help failed (rc={rc2}): {st2_err}")
        entry = {"issue": issue_ref, "argv": ["loop", "help", "--issue", issue_ref, "--json"], "rc": rc_h, "status_before": json.loads(st1_out), "status_after": json.loads(st2_out), "hashes_before": hashes_before, "hashes_after": hashes_after, "output": json.loads(help_out)}
        self.help_runs.append(entry)
        _append_jsonl_row(self.pack_dir / "loop_help_runs.jsonl", entry)
        return entry

    def record_sim_user_merge(self, *, pr: str | int, merge_sha: str, cwd: Path | str, at: str | None = None) -> dict[str, Any]:
        raw_cwd = str(cwd)
        if not _is_abs_path_str(raw_cwd):
            raise ValueError(f"sim_user_merge cwd must be an absolute path outside loop_home, got: {raw_cwd!r}")
        if _is_inside_dir(raw_cwd, self.loop_home):
            raise ValueError(f"D5=2B violation: sim_user_merge cwd {raw_cwd!r} must be strictly outside loop_home {str(self.loop_home)!r}")
        norm_cwd = raw_cwd if _WIN_ABS_RE.match(raw_cwd) else str(Path(raw_cwd).resolve())
        entry = {"pr": str(pr), "merge_sha": str(merge_sha), "cwd": norm_cwd, "outside_root": True, "at": at or _format_iso_utc(max(self._now_utc().replace(microsecond=0), self._prev_observed_dt))}
        self.sim_user_merges.append(entry)
        write_json(self.pack_dir / "sim_user_merge_log.json", self.sim_user_merges)
        return entry

    def record_follow_cursor_event(self, *, seq: int, issue: str, group: str, chat_id: str, before: str, after: str, before_index: int, after_index: int, msg_id: str | None = None) -> dict[str, Any]:
        row = {"seq": int(seq), "issue": issue, "group": group, "chat_id": chat_id, "before": before, "after": after, "before_index": int(before_index), "after_index": int(after_index), "msg_id": msg_id}
        self.follow_cursor_events.append(row)
        _append_jsonl_row(self.pack_dir / "follow_cursor_events.jsonl", row)
        return row

    def record_follow_readonly_probe(self, *, msg_id: str, argv: Sequence[str], rc: int, git_changed: bool, output_summary: str) -> dict[str, Any]:
        row = {"msg_id": msg_id, "argv": [str(a) for a in argv], "rc": int(rc), "git_changed": bool(git_changed), "output_summary": str(output_summary)}
        self.follow_readonly_probes.append(row)
        _append_jsonl_row(self.pack_dir / "follow_readonly_probes.jsonl", row)
        return row

    def record_gitlab_local_test(self, *, issue: str, pr: str | int, sha: str, argv: Sequence[str], tests_run: int, rc: int, observed_at: str | None = None, verified_head: str | None = None) -> dict[str, Any]:
        row: dict[str, Any] = {"issue": issue, "pr": str(pr), "sha": str(sha), "argv": [str(a) for a in argv], "tests_run": int(tests_run), "rc": int(rc), "observed_at": observed_at or _format_iso_utc(max(self._now_utc().replace(microsecond=0), self._prev_observed_dt))}
        if verified_head is not None:
            row["verified_head"] = str(verified_head)
        self.gitlab_local_tests.append(row)
        _append_jsonl_row(self.pack_dir / "gitlab_local_tests.jsonl", row)
        return row

    def _merge_branch_protection(self, override: Mapping[str, Any] | None) -> dict[str, Any]:
        if override is not None:
            return deepcopy(dict(override))
        if self._bp_before is None and self._bp_after is None:
            return {"platform_protection_available": False, "reason": "not collected"}
        for part in (self._bp_before, self._bp_after):
            if part is not None and part.get("platform_protection_available") is False:
                return deepcopy(part)
        merged: dict[str, Any] = {"platform_protection_available": True}
        if self._bp_before and "before" in self._bp_before:
            merged["before"] = deepcopy(self._bp_before["before"])
        if self._bp_after and "after" in self._bp_after:
            merged["after"] = deepcopy(self._bp_after["after"])
        return merged

    def _window_state_token(self) -> tuple[Any, ...]:
        return (len(self.steps), len(self.host_timeline), len(self.sim_user_merges), len(self.preferences_timeline), self._prev_observed_dt, tuple(sorted(self.tracked_issues.items())))

    def _compute_drill_window(self, *, final_snapshot: Mapping[str, Any] | None = None, timeline: Sequence[Mapping[str, Any]] | None = None, finished_at: str | None = None, use_locked_end: bool = False) -> tuple[datetime, str, datetime, str]:
        start_cands, data_end_cands = [self.started_dt], [self._prev_observed_dt]
        for frame in self.steps:
            for key in ("started_at", "observed_at"):
                if dt := _parse_iso_opt(frame.get(key)):
                    dt_s = dt.replace(microsecond=0)
                    start_cands.append(dt_s); data_end_cands.append(dt_s)
        for r in (self.host_timeline if timeline is None else timeline):
            if dt := _parse_iso_opt(r.get("observed_at")):
                dt_s = dt.replace(microsecond=0)
                start_cands.append(dt_s); data_end_cands.append(dt_s)
        bound_refs = set(self.tracked_issues.values())
        snaps: list[Mapping[str, Any]] = [f["post_store_snapshot"] for f in self.steps]
        if final_snapshot is not None:
            snaps.append(final_snapshot)
        elif not self.steps and bound_refs:
            snaps.append(self._collect_snapshot())
        for snap in snaps:
            s_dts, e_dts = _collect_bound_comment_times(snap, bound_refs)
            start_cands.extend(s_dts); data_end_cands.extend(e_dts)
        start_dt = min(start_cands)
        start_iso = _format_iso_utc(start_dt)
        if finished_at is not None:
            end_dt = _parse_iso_utc(finished_at)
            if end_dt <= start_dt:
                raise ValueError(f"finished_at ({finished_at}) must be strictly after started_at ({start_iso})")
            if end_dt < max(data_end_cands):
                raise ValueError(f"finished_at ({finished_at}) precedes last observed event ({_format_iso_utc(max(data_end_cands))})")
            return start_dt, start_iso, end_dt, finished_at
        base_end = self._locked_window_end[1] if (use_locked_end and self._locked_window_end is not None and self._locked_window_end[0] == self._window_state_token()) else self._now_utc().replace(microsecond=0)
        end_dt = max(base_end, start_dt + timedelta(seconds=1), *data_end_cands)
        return start_dt, start_iso, end_dt, _format_iso_utc(end_dt)

    def effective_drill_window(self, *, final_snapshot: Mapping[str, Any] | None = None, timeline: Sequence[Mapping[str, Any]] | None = None, finished_at: str | None = None) -> tuple[str, str]:
        """Compute and pin the final (started_at, finished_at) window before auditing non-drill groups."""
        _, start_iso, end_dt, end_iso = self._compute_drill_window(final_snapshot=final_snapshot, timeline=timeline, finished_at=finished_at, use_locked_end=False)
        self._locked_window_end = (self._window_state_token(), end_dt)
        return start_iso, end_iso

    def export_pack(self, *, finished_at: str | None = None, final_snapshot: Mapping[str, Any] | None = None, branch_protection: Mapping[str, Any] | None = None, repo_events: Sequence[Mapping[str, Any]] | None = None, host_isolation: Mapping[str, Any] | None = None, group_timelines: Mapping[str, Sequence[Mapping[str, Any]]] | None = None, non_drill_audit: Mapping[str, Any] | None = None, retro_artifacts_dir: Path | str | None = None, gitlab_api_trace: Sequence[Mapping[str, Any]] | None = None, before_labels_by_issue: Mapping[str, Sequence[str]] | None = None, mr_issue_map: Mapping[str, str] | None = None, pre_publish_leak_audit: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """Persist all evidence-pack.v1 artifacts and manifest.json with monotonic time & hash bindings."""
        effective_audit = non_drill_audit if non_drill_audit is not None else self._non_drill_audit
        if self.profile == "full_5_12" and effective_audit is None:
            raise ValueError("full_5_12 export_pack requires real non_drill_audit (pass non_drill_audit or call set_non_drill_audit first)")

        final_snap = deepcopy(dict(final_snapshot)) if final_snapshot is not None else (deepcopy(self.steps[-1]["post_store_snapshot"]) if self.steps else self._collect_snapshot())
        self._freeze_merged_pr_after_ids(final_snap)
        start_dt, start_iso, end_dt, finished_iso = self._compute_drill_window(final_snapshot=final_snap, timeline=self.host_timeline, finished_at=finished_at, use_locked_end=True)
        if self.profile == "full_5_12":
            audit_start = _parse_iso_opt(effective_audit.get("started_at")) if isinstance(effective_audit, Mapping) else None
            audit_end = _parse_iso_opt(effective_audit.get("finished_at")) if isinstance(effective_audit, Mapping) else None
            if audit_start is None or audit_end is None or audit_start > start_dt or audit_end < end_dt:
                raise ValueError("non_drill_audit window does not cover effective drill window; re-run audit_non_drill_groups using effective_drill_window()")
        self.started_dt, self.started_at = start_dt, start_iso

        raw_pb, pb_sha = load_frozen_playbook_bytes()
        (self.pack_dir / "playbook_snapshot.yaml").write_bytes(raw_pb)
        (self.pack_dir / "write-log.jsonl").write_bytes(self.write_log_path.read_bytes() if self.write_log_path.is_file() else b"")
        write_jsonl(self.pack_dir / "steps.jsonl", self.steps)
        write_jsonl(self.pack_dir / "host_sessions_timeline.jsonl", self.host_timeline)
        write_jsonl(self.pack_dir / "guard_events.jsonl", self.guard_events)
        write_json(self.pack_dir / "final_git_snapshot.json", final_snap)
        write_json(self.pack_dir / "repo_events.json", [dict(e) for e in repo_events] if repo_events is not None else [])

        manifest: dict[str, Any] = {
            "schema_version": "evidence-pack.v1",
            "pack_profile": self.profile,
            "mode": "live",
            "owner": self.owner,
            "repo": self.repo,
            "loop_home": str(self.loop_home),
            "started_at": self.started_at,
            "finished_at": finished_iso,
            "issues": dict(self.tracked_issues),
            "sensitive_terms": list(self.sensitive_terms),
            "playbook_sha256": pb_sha,
        }

        if self.profile == "full_5_12":
            e5_sha = write_json(self.pack_dir / "e5_message_map.json", self.e5_message_map)
            write_json(self.pack_dir / "branch_protection_evidence.json", self._merge_branch_protection(branch_protection))
            hm = hook_script_paths()
            default_iso = {"hooks": {"sh": {"installed": bool(hm["posix_exists"])}, "powershell": {"installed": bool(hm["powershell_exists"])}}, "initial_home_entries": list(self.initial_home_entries), "personal_rules_excluded": True, "exclude_match": str(self.loop_home), "preferences_timeline": list(self.preferences_timeline)}
            write_json(self.pack_dir / "host_isolation_evidence.json", dict(host_isolation) if host_isolation is not None else default_iso)
            write_jsonl(self.pack_dir / "loop_help_runs.jsonl", self.help_runs)
            send_src = self.loop_home / "state" / "follow-send-log.jsonl"
            (self.pack_dir / "follow-send-log.jsonl").write_bytes(send_src.read_bytes() if send_src.is_file() else b"")
            poll_src = self.loop_home / "state" / "follow-poll-cache.json"
            (self.pack_dir / "follow_poll_cache.json").write_bytes(poll_src.read_bytes() if poll_src.is_file() else b'{"v": 1, "entries": {}}\n')
            write_jsonl(self.pack_dir / "follow_cursor_events.jsonl", self.follow_cursor_events)
            write_jsonl(self.pack_dir / "follow_readonly_probes.jsonl", self.follow_readonly_probes)
            groups_out = self.pack_dir / "groups"
            groups_out.mkdir(parents=True, exist_ok=True)
            for chat_id in self.groups.values():
                rows_for_chat = (group_timelines or {}).get(chat_id)
                if rows_for_chat is not None:
                    write_jsonl(groups_out / f"{chat_id}.jsonl", rows_for_chat)
                elif not (groups_out / f"{chat_id}.jsonl").is_file():
                    write_utf8_lf(groups_out / f"{chat_id}.jsonl", "")
            write_json(self.pack_dir / "non_drill_groups_audit.json", dict(effective_audit))
            if self.sim_user_merges:
                write_json(self.pack_dir / "sim_user_merge_log.json", self.sim_user_merges)
            retro_dst = self.pack_dir / "retro_artifacts"
            if retro_artifacts_dir is not None and Path(retro_artifacts_dir).is_dir() and Path(retro_artifacts_dir).resolve() != retro_dst.resolve():
                shutil.copytree(Path(retro_artifacts_dir), retro_dst, dirs_exist_ok=True)
            else:
                retro_dst.mkdir(parents=True, exist_ok=True)
            if self.repo_visibility == "public":
                leak_rows = list(pre_publish_leak_audit) if pre_publish_leak_audit is not None else build_public_leak_audit(self.steps, self.started_at)
                write_jsonl(self.pack_dir / "pre_publish_leak_audit.jsonl", leak_rows)
            manifest.update({"repo_visibility": self.repo_visibility, "d5_mode": self.d5_mode, "groups": dict(self.groups), "non_drill_bot_chats": list(self.non_drill_bot_chats), "e5_map_sha256": e5_sha})
        else:
            raw_trace = list(gitlab_api_trace) if gitlab_api_trace is not None else (self.glab_shim.read_trace() if self.glab_shim is not None else [])
            write_jsonl(self.pack_dir / "gitlab_api_trace.jsonl", enrich_gitlab_api_trace(raw_trace, tracked_issues=self.tracked_issues, before_labels_by_issue=before_labels_by_issue, mr_issue_map=mr_issue_map))
            write_jsonl(self.pack_dir / "gitlab_local_tests.jsonl", self.gitlab_local_tests)

        write_json(self.pack_dir / "manifest.json", manifest)
        return manifest


def main(argv: Sequence[str] | None = None) -> int:
    """Auxiliary CLI for read-only live audit and snapshot collection helpers."""
    parser = argparse.ArgumentParser(description="Live drill recorder auxiliary helpers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_ls = sub.add_parser("ls-remote")
    p_ls.add_argument("--remote", default="origin")
    p_ls.add_argument("--cwd", type=Path, default=None)
    p_bp = sub.add_parser("branch-protection")
    p_bp.add_argument("--repo", required=True)
    p_bp.add_argument("--when", default="before", choices=("before", "after"))
    p_bp.add_argument("--host", default="github.com")
    p_ev = sub.add_parser("repo-events")
    p_ev.add_argument("--repo", required=True)
    p_ev.add_argument("--host", default="github.com")
    p_nd = sub.add_parser("audit-non-drill")
    p_nd.add_argument("--chat-id", action="append", required=True)
    p_nd.add_argument("--started-at", required=True)
    p_nd.add_argument("--finished-at", required=True)
    p_tl = sub.add_parser("collect-timeline")
    p_tl.add_argument("--chat-id", required=True)
    p_tl.add_argument("--started-at", required=True)
    p_tl.add_argument("--finished-at", required=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "ls-remote":
        out: Any = collect_git_ls_remote(args.remote, cwd=args.cwd)
    elif args.cmd == "branch-protection":
        out = collect_branch_protection(args.repo, when=args.when, host=args.host)
    elif args.cmd == "repo-events":
        out = collect_repo_events(args.repo, host=args.host)
    elif args.cmd == "audit-non-drill":
        out = audit_non_drill_groups(args.chat_id, started_at=args.started_at, finished_at=args.finished_at)
    else:
        out = collect_drill_group_timeline(args.chat_id, started_at=args.started_at, finished_at=args.finished_at)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
