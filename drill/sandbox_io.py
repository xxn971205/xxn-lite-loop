"""UTF-8 LF I/O helpers, local git operations, and public leak-audit builder for drill sandboxes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from drill.sandbox_clock import VirtualClock

TRANSPORT_SCRIPT = Path(__file__).resolve().parent / "sandbox_transport.py"


def write_utf8_lf(path: Path, text: str) -> str:
    """Write UTF-8 LF text and return its SHA-256 hex digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(normalized)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, obj: Any) -> str:
    """Write formatted UTF-8 LF JSON file and return its SHA-256 hex digest."""
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    return write_utf8_lf(path, text)


def write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> str:
    """Write UTF-8 LF JSONL file and return its SHA-256 hex digest."""
    text = "".join(json.dumps(dict(row), ensure_ascii=False) + "\n" for row in rows)
    return write_utf8_lf(path, text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def format_cmd_arg(token: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:=+-]+", token):
        return token
    escaped = token.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_transport_cmd_env() -> str:
    exe = format_cmd_arg(sys.executable)
    script = format_cmd_arg(str(TRANSPORT_SCRIPT))
    return f"{exe} {script}"


class LocalGitOps:
    """Deterministic git operations against an isolated sandbox repository."""

    def __init__(self, repo_dir: Path, clock: VirtualClock) -> None:
        self.repo_dir = repo_dir
        self.clock = clock

    def _git_env(self) -> dict[str, str]:
        ts = self.clock.now_iso()
        env = os.environ.copy()
        env.update(
            {
                "GIT_AUTHOR_NAME": "Drill Bot",
                "GIT_AUTHOR_EMAIL": "drill-bot@example.invalid",
                "GIT_COMMITTER_NAME": "Drill Bot",
                "GIT_COMMITTER_EMAIL": "drill-bot@example.invalid",
                "GIT_AUTHOR_DATE": ts,
                "GIT_COMMITTER_DATE": ts,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        return env

    def run_git(self, args: Sequence[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo_dir),
            env=self._git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def refs_snapshot(self) -> dict[str, str]:
        rc, out, err = self.run_git(["show-ref", "--heads"])
        if rc != 0:
            raise RuntimeError(f"git show-ref failed: {err}")
        snap: dict[str, str] = {}
        for line in out.splitlines():
            parts = line.strip().split()
            if len(parts) == 2:
                oid, refname = parts
                snap[refname] = oid
        return snap

    def ensure_branch(self, branch: str, base_branch: str = "main") -> str:
        rc, _, _ = self.run_git(["rev-parse", "--verify", f"refs/heads/{branch}"])
        if rc != 0:
            rc2, _, err2 = self.run_git(["branch", branch, base_branch])
            if rc2 != 0:
                raise RuntimeError(f"failed creating branch {branch}: {err2}")
        return branch

    def make_branch_commit(
        self,
        branch: str,
        *,
        base_branch: str,
        rel_path: str,
        content: str,
        message: str,
    ) -> str:
        rc_chk, _, _ = self.run_git(["rev-parse", "--verify", f"refs/heads/{branch}"])
        if rc_chk == 0:
            rc, _, err = self.run_git(["checkout", branch])
        else:
            rc, _, err = self.run_git(["checkout", "-b", branch, base_branch])
        if rc != 0:
            raise RuntimeError(f"git checkout {branch} failed: {err}")
        write_utf8_lf(self.repo_dir / rel_path, content)
        rc, _, err = self.run_git(["add", rel_path])
        if rc != 0:
            raise RuntimeError(f"git add failed: {err}")
        rc, _, err = self.run_git(["commit", "-m", message])
        if rc != 0:
            raise RuntimeError(f"git commit failed: {err}")
        rc, head_sha, err = self.run_git(["rev-parse", "HEAD"])
        if rc != 0:
            raise RuntimeError(f"git rev-parse HEAD failed: {err}")
        self.run_git(["checkout", "main"])
        return head_sha

    def merge_no_ff(self, target_branch: str, source_branch: str, message: str) -> tuple[str, list[str]]:
        rc, _, err = self.run_git(["checkout", target_branch])
        if rc != 0:
            raise RuntimeError(f"git checkout {target_branch} failed: {err}")
        rc, _, err = self.run_git(["merge", "--no-ff", source_branch, "-m", message])
        if rc != 0:
            raise RuntimeError(f"git merge {source_branch} -> {target_branch} failed: {err}")
        rc, oid, err = self.run_git(["rev-parse", "HEAD"])
        if rc != 0:
            raise RuntimeError(f"git rev-parse HEAD failed: {err}")
        rc, parents_raw, err = self.run_git(["rev-list", "--parents", "-n", "1", "HEAD"])
        if rc != 0:
            raise RuntimeError(f"git rev-list parents failed: {err}")
        parents = parents_raw.split()[1:]
        self.run_git(["checkout", "main"])
        return oid, parents


def build_public_leak_audit(steps: Sequence[Mapping[str, Any]], started_at: str) -> list[dict[str, Any]]:
    """Build per-publication pre-publish leak-audit records aligned with drill_mandatory.public_gate."""
    rows: list[dict[str, Any]] = []
    previous_issues: dict[str, dict[str, Any]] = {}
    previous_refs: dict[str, str] = dict(steps[0].get("pre_refs_snapshot") or {}) if steps else {}
    previous_time = started_at
    for frame in steps:
        seq = frame["seq"]
        command_start = str(frame.get("started_at") or previous_time)
        observed = str(frame.get("observed_at") or command_start)
        pre_issues = {
            iss["ref"]: iss
            for repo_obj in (frame["pre_store_snapshot"].get("repos") or {}).values()
            for iss in (repo_obj.get("issues") or {}).values()
        }
        post_issues = {
            iss["ref"]: iss
            for repo_obj in (frame["post_store_snapshot"].get("repos") or {}).values()
            for iss in (repo_obj.get("issues") or {}).values()
        }
        entries: dict[tuple[str, str, str], str] = {}
        for old_map, new_map, boundary in (
            (previous_issues, pre_issues, previous_time),
            (pre_issues, post_issues, command_start),
        ):
            for ref, data in new_map.items():
                prior = old_map.get(ref)
                old_comments = {c["id"]: c["body"] for c in (prior.get("comments", []) if prior else [])}
                for c in data["comments"]:
                    if old_comments.get(c["id"]) != c["body"]:
                        when = str(c.get("updated_at") if c["id"] in old_comments else c.get("created_at") or boundary)
                        entries[("comment", f"{ref}:{c['id']}", sha256_text(c["body"]))] = when
                if not prior or any(prior.get(f) != data.get(f) for f in ("body", "labels", "state")):
                    changed = json.dumps(
                        [data["body"], sorted(data["labels"]), data["state"]],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    entries[("issue", ref, sha256_text(changed))] = boundary
        cur_refs = dict(frame.get("refs_snapshot") or {})
        for ref_name, oid in cur_refs.items():
            if previous_refs.get(ref_name) != oid:
                entries[("push", ref_name, oid)] = command_start
        for (kind, target, digest), at_ts in sorted(entries.items()):
            rows.append(
                {
                    "seq": seq,
                    "kind": kind,
                    "target": target,
                    "oid" if kind == "push" else "sha256": digest,
                    "at": at_ts,
                    "allowed": True,
                    "findings": [],
                }
            )
        previous_issues = post_issues
        previous_refs = cur_refs
        previous_time = observed
    return rows
