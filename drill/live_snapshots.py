"""Read-only GitHub/GitLab snapshot providers, branch protection, git ls-remote, and GitLab API trace shim."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from xxn_lite_loop.forge_http import parse_include_stdout
from xxn_lite_loop.schema import parse_comment_record

from drill.sandbox_io import format_cmd_arg, write_utf8_lf

RunnerFn = Callable[..., Any]
_FREE_PRIVATE_403_NEEDLE = "Upgrade to GitHub Pro or make this repository public"

_GLAB_PROXY_SCRIPT = r'''import json, os, re, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

def _parse_api_args(argv):
    method, endpoint, input_src, include_headers, i = "GET", "", None, False, 2
    while i < len(argv):
        tok = argv[i]
        if tok in {"-X", "--method"} and i + 1 < len(argv):
            method, i = argv[i + 1].upper(), i + 2
        elif tok in {"--input", "-F", "-f"} and i + 1 < len(argv):
            if tok == "--input": input_src = argv[i + 1]
            i += 2
        elif tok in {"--hostname", "-H", "--header"} and i + 1 < len(argv):
            i += 2
        elif tok in {"-i", "--include"}:
            include_headers, i = True, i + 1
        elif tok.startswith("-"):
            i += 1
        else:
            endpoint, i = tok, i + 1
    return method, endpoint, input_src, include_headers

def _parse_resp(raw_bytes, include_headers, rc):
    text = raw_bytes.decode("utf-8", errors="replace")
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

def main():
    real_bin, trace_file, shim_dir = os.environ["XXN_GLAB_REAL_BIN"], os.environ.get("XXN_GLAB_TRACE_FILE", ""), os.environ.get("XXN_GLAB_SHIM_DIR", "")
    argv = sys.argv
    reads_stdin = any(argv[i] in {"--input", "-F", "-f"} and i + 1 < len(argv) and argv[i + 1] == "-" for i in range(1, len(argv)))
    stdin_bytes = sys.stdin.buffer.read() if reads_stdin else None
    env = os.environ.copy()
    if shim_dir and "PATH" in env:
        norm = os.path.normcase(os.path.abspath(shim_dir))
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if os.path.normcase(os.path.abspath(p)) != norm)
    real_cmd = [sys.executable, real_bin, *argv[1:]] if real_bin.lower().endswith(".py") else [real_bin, *argv[1:]]
    proc = subprocess.run(real_cmd, input=stdin_bytes, capture_output=True, env=env, check=False)
    sys.stdout.buffer.write(proc.stdout); sys.stdout.buffer.flush()
    sys.stderr.buffer.write(proc.stderr); sys.stderr.buffer.flush()
    if trace_file and len(argv) >= 2 and argv[1] == "api":
        method, endpoint, input_src, include_headers = _parse_api_args(argv)
        req_obj = {}
        try:
            if input_src == "-" and stdin_bytes: req_obj = json.loads(stdin_bytes.decode("utf-8", errors="replace"))
            elif input_src and Path(input_src).is_file(): req_obj = json.loads(Path(input_src).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            req_obj = {}
        status, resp_obj = _parse_resp(proc.stdout, include_headers, proc.returncode)
        entry = {"method": method, "path": "/api/v4/" + endpoint.lstrip("/"), "request": req_obj if isinstance(req_obj, dict) else {}, "status": status, "response": resp_obj, "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
        p = Path(trace_file); p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return int(proc.returncode)

if __name__ == "__main__":
    raise SystemExit(main())
'''


def _decode(data: Any) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data or "")


def _run_subprocess(cmd: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None, runner: RunnerFn | None = None, timeout: float = 60.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {"capture_output": True, "check": False, "timeout": timeout}
    if cwd is not None: kwargs["cwd"] = str(cwd)
    if env is not None: kwargs["env"] = dict(env)
    proc = (runner or subprocess.run)(list(cmd), **kwargs)
    return int(proc.returncode), _decode(proc.stdout), _decode(proc.stderr)


def _parse_api_stdout(stdout: str, rc: int) -> tuple[int | None, Any]:
    text = stdout.strip()
    if text.startswith("HTTP/"):
        status, _hdrs, body = parse_include_stdout(stdout)
        try:
            return status, (json.loads(body) if body.strip() else None)
        except ValueError:
            return status, body
    if not text:
        return (200 if rc == 0 else None), None
    try:
        parsed = json.loads(text)
    except ValueError:
        return (200 if rc == 0 else None), text
    status = int(str(parsed["status"])) if (isinstance(parsed, Mapping) and str(parsed.get("status", "")).isdigit()) else (200 if rc == 0 else None)
    return status, parsed


def _pr_num_token(value: Any) -> str:
    text = str(value or "").strip()
    m = re.fullmatch(r".*[#!](\d+)", text)
    return m.group(1) if m else (text if text.isdigit() else "")


def _issue_ref_from_baseline(branch: str) -> str | None:
    m = re.fullmatch(r"loop/(.+)-([1-9]\d*)-main", str(branch or "").strip())
    return f"{m.group(1).replace('+', '/')}#{m.group(2)}" if m else None


def collect_git_ls_remote(remote: str, *, cwd: Path | None = None, env: Mapping[str, str] | None = None, runner: RunnerFn | None = None) -> dict[str, str]:
    """Run `git ls-remote --heads <remote>` and return `{"refs/heads/<branch>": "<oid>"}`."""
    eff_env = dict(env) if env is not None else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    rc, stdout, stderr = _run_subprocess(["git", "ls-remote", "--heads", remote], cwd=cwd, env=eff_env, runner=runner)
    if rc != 0:
        raise RuntimeError(f"git ls-remote --heads {remote!r} failed (rc={rc}): {stderr.strip()}")
    refs = {parts[1]: parts[0] for line in stdout.splitlines() if len((parts := line.strip().split())) >= 2 and parts[1].startswith("refs/heads/")}
    return dict(sorted(refs.items()))


def collect_commit_parents(repo: str, oids: Sequence[str], *, forge: str, gitlab_host: str | None = None, github_host: str = "github.com", local_repo_dir: Path | None = None, runner: RunnerFn | None = None) -> dict[str, list[str]]:
    """Collect real parent OIDs for `oids` via local git or GitHub/GitLab API (never fabricated)."""
    result: dict[str, list[str]] = {}
    for raw_oid in oids:
        oid = str(raw_oid or "").strip()
        if not oid or oid in result:
            continue
        if local_repo_dir is not None and Path(local_repo_dir).is_dir():
            rc, out, _ = _run_subprocess(["git", "rev-list", "--parents", "-n", "1", oid], cwd=Path(local_repo_dir), runner=runner)
            parts = out.strip().split()
            if rc == 0 and parts and parts[0] == oid:
                result[oid] = parts[1:]
                continue
        if forge in {"github", "gitlab"}:
            if forge == "github":
                cmd = ["gh", "api"] + (["--hostname", github_host] if github_host and github_host != "github.com" else []) + [f"repos/{repo}/commits/{oid}"]
            else:
                cmd = ["glab", "api"] + (["--hostname", gitlab_host] if gitlab_host else []) + [f"projects/{quote(repo, safe='')}/repository/commits/{oid}"]
            rc, out, err = _run_subprocess(cmd, runner=runner)
            status, body = _parse_api_stdout(out, rc)
            if rc != 0 or not isinstance(body, Mapping):
                raise RuntimeError(f"failed fetching {forge} commit parents for {repo}@{oid} (rc={rc}, status={status}): {err.strip()}")
            result[oid] = (
                [str(p["sha"]) for p in (body.get("parents") or []) if isinstance(p, Mapping) and p.get("sha")]
                if forge == "github"
                else [str(p) for p in (body.get("parent_ids") or []) if p]
            )
        else:
            raise ValueError(f"unsupported forge for collect_commit_parents: {forge!r}")
    return result


def _hydrate_issue_prs(issues_by_ref: dict[str, dict[str, Any]], prs_list: list[dict[str, Any]], *, pr_unit_bindings: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, dict[str, Any]]:
    """Bind PR/MR objects into `issue['prs']`, `issue['merged_prs']`, and top-level `snapshot['prs']`."""
    pr_by_num: dict[str, dict[str, Any]] = {}
    prs_by_branch: dict[str, list[dict[str, Any]]] = {}
    root_prs: dict[str, dict[str, Any]] = {}
    for pr in prs_list:
        key = str(pr["pr"])
        root_prs[key] = deepcopy(pr)
        if tok := _pr_num_token(key):
            pr_by_num[tok] = pr
        if br := str(pr.get("branch") or ""):
            prs_by_branch.setdefault(br, []).append(pr)
    baseline_to_ref = {"loop/" + ref.replace("/", "+").replace("#", "-") + "-main": ref for ref in issues_by_ref}

    for ref, issue in issues_by_ref.items():
        ua_to_pr: dict[str, dict[str, Any]] = {}
        merge_cid_by_ua: dict[str, int] = {}
        all_cids = sorted(int(c["id"]) for c in issue.get("comments", []))
        for comment in issue.get("comments", []):
            raw_rec = parse_comment_record(comment)
            rec = raw_rec if isinstance(raw_rec, dict) else {}
            kind, key = rec.get("kind"), str(rec.get("key") or "")
            if kind == "brief" and key.startswith("brief:"):
                cands = prs_by_branch.get(str(rec.get("branch") or ""), [])
                if cands:
                    ua_to_pr[key.removeprefix("brief:")] = cands[-1]
            elif kind in {"receipt", "merge"} and ":" in key:
                ua = key.split(":", 1)[1]
                if (tok := _pr_num_token(rec.get("pr"))) and tok in pr_by_num:
                    ua_to_pr[ua] = pr_by_num[tok]
                if kind == "merge":
                    merge_cid_by_ua[ua] = int(comment["id"])
        for ua, raw_id in (pr_unit_bindings or {}).get(ref, {}).items():
            if (tok := _pr_num_token(raw_id)) and tok in pr_by_num:
                ua_to_pr[str(ua)] = pr_by_num[tok]

        ua_by_pr: dict[str, list[str]] = {}
        for ua, pr in ua_to_pr.items():
            ua_by_pr.setdefault(str(pr["pr"]), []).append(ua)
        issue_prs, merged_prs = {}, {}
        for ua, pr in ua_to_pr.items():
            entry = deepcopy(pr)
            entry.setdefault("issue", ref)
            issue_prs[ua] = entry
            rk = str(pr["pr"])
            if rk in root_prs:
                root_prs[rk]["issue"] = ref
                if len(ua_by_pr.get(rk, [])) == 1:
                    root_prs[rk]["unit"] = ua.split("#")[0]
            if pr.get("merged") is True or str(pr.get("state", "")).lower() == "merged":
                peers = ua_by_pr.get(rk, [ua])
                owner_ua = next((p for p in peers if p in merge_cid_by_ua), None) or max(peers, key=lambda x: int(x.split("#")[1]) if "#" in x and x.split("#")[1].isdigit() else 0)
                entry["merged_by"] = owner_ua
                if ua == owner_ua:
                    mcid = merge_cid_by_ua.get(ua)
                    after_cid = max((cid for cid in all_cids if cid < mcid), default=0) if mcid is not None else (all_cids[-1] if all_cids else 0)
                    merged_prs[ua] = {"pr": pr["pr"], "repo": pr["repo"], "merged_at": pr.get("merged_at"), "after_comment_id": after_cid, "head": pr.get("head"), "base_branch": pr.get("base_branch"), "merge_commit_sha": pr.get("merge_commit_sha")}
        issue["prs"], issue["merged_prs"] = issue_prs, merged_prs

    for pr in root_prs.values():
        if not pr.get("issue"):
            for br in (pr.get("branch"), pr.get("base_branch")):
                if matched := baseline_to_ref.get(str(br or "")):
                    pr["issue"] = matched
                    break
    return root_prs


def _eval_ruleset_flags(rulesets: Sequence[Mapping[str, Any]], target_pattern: str) -> tuple[bool | None, bool | None]:
    want = target_pattern.removeprefix("refs/heads/")
    matched = [
        r
        for rs in rulesets
        if str(rs.get("enforcement") or "active").lower() == "active"
        and (
            want in [str(x).removeprefix("refs/heads/") for x in (((rs.get("conditions") or {}).get("ref_name") or {}).get("include") or [])]
            or (want == "main" and "~DEFAULT_BRANCH" in (((rs.get("conditions") or {}).get("ref_name") or {}).get("include") or []))
        )
        for r in (rs.get("rules") or [])
        if isinstance(r, Mapping)
    ]
    if not matched:
        return None, None
    types = {str(r.get("type") or "") for r in matched}
    return ("non_fast_forward" not in types), ("pull_request" not in types)


def collect_branch_protection(repo: str, *, when: str = "before", host: str = "github.com", runner: RunnerFn | None = None) -> dict[str, Any]:
    """Read `main` and `loop/*` branch protection / rulesets honestly without fabricating unavailable rules."""
    base_cmd = ["gh", "api"] + (["--hostname", host] if host and host != "github.com" else [])

    def _check_403(out: str, err: str, status: int | None, body: Any) -> dict[str, Any] | None:
        combined = f"{out}\n{err}"
        if _FREE_PRIVATE_403_NEEDLE in combined or (status == 403 and "GitHub Pro" in combined):
            msg = str(body.get("message") if isinstance(body, Mapping) else (err or out)).strip()
            return {"when": when, "platform_protection_available": False, "http_status": 403, "error_summary": msg[:300]}
        return None

    rc_bp, out_bp, err_bp = _run_subprocess([*base_cmd, f"repos/{repo}/branches/main/protection"], runner=runner)
    status_bp, body_bp = _parse_api_stdout(out_bp, rc_bp)
    if denied := _check_403(out_bp, err_bp, status_bp, body_bp):
        return denied

    rc_rs, out_rs, err_rs = _run_subprocess([*base_cmd, f"repos/{repo}/rulesets"], runner=runner)
    status_rs, body_rs = _parse_api_stdout(out_rs, rc_rs)
    if denied := _check_403(out_rs, err_rs, status_rs, body_rs):
        return denied

    detailed: list[Mapping[str, Any]] = []
    if rc_rs == 0 and isinstance(body_rs, list):
        for item in body_rs:
            if not isinstance(item, Mapping): continue
            if "rules" in item and "conditions" in item: detailed.append(item)
            elif item.get("id") is not None:
                rc_d, out_d, _ = _run_subprocess([*base_cmd, f"repos/{repo}/rulesets/{item['id']}"], runner=runner)
                _, det = _parse_api_stdout(out_d, rc_d)
                if rc_d == 0 and isinstance(det, Mapping): detailed.append(det)

    main_force, main_direct = _eval_ruleset_flags(detailed, "main")
    if rc_bp == 0 and isinstance(body_bp, Mapping):
        afp = body_bp.get("allow_force_pushes")
        bp_force = bool(afp.get("enabled")) if isinstance(afp, Mapping) else bool(afp)
        lock = bool((body_bp.get("lock_branch") or {}).get("enabled")) if isinstance(body_bp.get("lock_branch"), Mapping) else False
        bp_direct = not (bool(body_bp.get("required_pull_request_reviews")) or lock)
        main_force = bp_force if main_force is None else (main_force and bp_force)
        main_direct = bp_direct if main_direct is None else (main_direct and bp_direct)
    loop_force, loop_direct = _eval_ruleset_flags(detailed, "loop/*")
    return {
        "when": when,
        "platform_protection_available": True,
        when: {
            "main": {"allow_force_push": True if main_force is None else bool(main_force), "allow_direct_push": True if main_direct is None else bool(main_direct)},
            "loop/*": {"allow_force_push": True if loop_force is None else bool(loop_force), "allow_direct_push": True if loop_direct is None else bool(loop_direct)},
        },
    }


def collect_repo_events(repo: str, *, host: str = "github.com", runner: RunnerFn | None = None) -> list[dict[str, Any]]:
    """Read-only fetch of `repos/{repo}/events?per_page=100`."""
    cmd = ["gh", "api"] + (["--hostname", host] if host and host != "github.com" else []) + [f"repos/{repo}/events?per_page=100"]
    rc, out, err = _run_subprocess(cmd, runner=runner)
    status, body = _parse_api_stdout(out, rc)
    if rc != 0 or not isinstance(body, list):
        raise RuntimeError(f"failed fetching GitHub repo events for {repo} (rc={rc}, status={status}): {err.strip()}")
    return [dict(item) for item in body if isinstance(item, Mapping)]


class _BaseApiProvider:
    _forge: str = ""
    _cli_exe: str = ""
    _default_host: str = ""

    def __init__(self, repo: str, owner: str, *, host: str | None = None, local_repo_dir: Path | None = None, runner: RunnerFn | None = None) -> None:
        self.repo, self.owner, self.host = repo, owner, (host or self._default_host)
        self.local_repo_dir = Path(local_repo_dir) if local_repo_dir is not None else None
        self.runner = runner
        self._parents_cache: dict[str, list[str]] = {}

    def _api_get(self, endpoint: str) -> Any:
        cmd = [self._cli_exe, "api"] + (["--hostname", self.host] if (self._forge == "gitlab" or (self.host and self.host != "github.com")) else []) + [endpoint]
        rc, out, err = _run_subprocess(cmd, runner=self.runner)
        status, body = _parse_api_stdout(out, rc)
        if rc != 0 or body is None:
            raise RuntimeError(f"{self._cli_exe} api {endpoint} failed (rc={rc}, status={status}): {err.strip()}")
        return body

    def _api_paginate(self, endpoint: str) -> list[dict[str, Any]]:
        items, page = [], 1
        while True:
            ep = endpoint if page == 1 else f"{endpoint}{'&' if '?' in endpoint else '?'}page={page}"
            batch = self._api_get(ep)
            if not isinstance(batch, list):
                raise RuntimeError(f"expected JSON list from {self._cli_exe} api {ep}")
            items.extend(dict(row) for row in batch if isinstance(row, Mapping))
            if len(batch) < 100:
                return items
            page += 1

    def _parents_for(self, sha: str) -> list[str]:
        if sha not in self._parents_cache:
            self._parents_cache.update(
                collect_commit_parents(self.repo, [sha], forge=self._forge, gitlab_host=self.host, github_host=self.host, local_repo_dir=self.local_repo_dir, runner=self.runner)
            )
        return list(self._parents_cache.get(sha, []))


class GitHubSnapshotProvider(_BaseApiProvider):
    """Read-only GitHub snapshot provider backed by `gh api`."""

    _forge, _cli_exe, _default_host = "github", "gh", "github.com"

    def snapshot(self, tracked_issues: Mapping[str, str], *, host_sessions: Mapping[str, Any] | None = None, pr_unit_bindings: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, Any]:
        issues_by_ref, issues_by_num = {}, {}
        for ref in tracked_issues.values():
            repo_name, num_str = ref.rsplit("#", 1)
            raw_iss = self._api_get(f"repos/{repo_name}/issues/{num_str}")
            raw_comments = self._api_paginate(f"repos/{repo_name}/issues/{num_str}/comments?per_page=100")
            assignees = [str(u["login"]) for u in (raw_iss.get("assignees") or []) if isinstance(u, Mapping) and u.get("login")]
            if not assignees and isinstance(raw_iss.get("assignee"), Mapping) and raw_iss["assignee"].get("login"):
                assignees = [str(raw_iss["assignee"]["login"])]
            labels = sorted(str(lb.get("name") if isinstance(lb, Mapping) else lb) for lb in (raw_iss.get("labels") or []) if (lb.get("name") if isinstance(lb, Mapping) else lb))
            comments_norm = sorted(
                ({"id": int(c["id"]), "author": str((c.get("user") or {}).get("login") or c.get("author") or ""), "body": str(c.get("body") or ""), "created_at": str(c.get("created_at") or ""), "updated_at": str(c.get("updated_at") or c.get("created_at") or ""), "url": str(c.get("html_url") or c.get("url") or "")} for c in raw_comments),
                key=lambda c: int(c["id"]),
            )
            state = "closed" if str(raw_iss.get("state") or "").lower() == "closed" else "open"
            iss_obj = {"ref": ref, "repo": repo_name, "number": int(num_str), "title": str(raw_iss.get("title") or ""), "body": str(raw_iss.get("body") or ""), "assignee": assignees[0] if assignees else "", "assignees": assignees, "labels": labels, "state": state, "closed_at": raw_iss.get("closed_at") if state == "closed" else None, "comments": comments_norm, "prs": {}, "merged_prs": {}}
            issues_by_ref[ref] = issues_by_num[num_str] = iss_obj

        norm_prs = []
        for raw_pr in self._api_paginate(f"repos/{self.repo}/pulls?state=all&per_page=100"):
            num = int(raw_pr["number"])
            raw_files = self._api_paginate(f"repos/{self.repo}/pulls/{num}/files?per_page=100")
            files = [str(f.get("filename") or f.get("path") or "") for f in raw_files if (f.get("filename") or f.get("path"))]
            merged = bool(raw_pr.get("merged") is True or raw_pr.get("merged_at"))
            state = "merged" if merged else ("closed" if str(raw_pr.get("state") or "").lower() == "closed" else "open")
            head_obj = raw_pr.get("head") if isinstance(raw_pr.get("head"), Mapping) else {}
            base_obj = raw_pr.get("base") if isinstance(raw_pr.get("base"), Mapping) else {}
            head_sha_val = str(head_obj.get("sha") or raw_pr.get("head_sha") or "")
            merge_sha_val = str(raw_pr.get("merge_commit_sha") or "") or None
            parents = list(raw_pr.get("parents") or []) or (self._parents_for(merge_sha_val) if (merged and merge_sha_val) else [])
            norm_prs.append({"repo": self.repo, "pr": f"{self.repo}#{num}", "number": num, "head": head_sha_val, "head_sha": head_sha_val, "branch": str(head_obj.get("ref") or raw_pr.get("branch") or ""), "base_branch": str(base_obj.get("ref") or raw_pr.get("base_branch") or ""), "state": state, "merged": merged, "merged_at": raw_pr.get("merged_at") if merged else None, "merge_commit_sha": merge_sha_val, "mergeCommit": {"oid": merge_sha_val} if merge_sha_val else None, "parents": parents, "files": files})

        root_prs = _hydrate_issue_prs(issues_by_ref, norm_prs, pr_unit_bindings=pr_unit_bindings)
        return {"repos": {self.repo: {"issues": issues_by_num}}, "prs": root_prs, "sessions": deepcopy(dict(host_sessions or {}))}

    def collect_branch_protection(self, *, when: str = "before") -> dict[str, Any]:
        return collect_branch_protection(self.repo, when=when, host=self.host, runner=self.runner)

    def collect_repo_events(self) -> list[dict[str, Any]]:
        return collect_repo_events(self.repo, host=self.host, runner=self.runner)


class GitLabSnapshotProvider(_BaseApiProvider):
    """Read-only GitLab snapshot provider backed by `glab api --hostname <host>`."""

    _forge, _cli_exe, _default_host = "gitlab", "glab", "gitlab.com"

    def snapshot(self, tracked_issues: Mapping[str, str], *, host_sessions: Mapping[str, Any] | None = None, pr_unit_bindings: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, Any]:
        issues_by_ref, issues_by_num = {}, {}
        for ref in tracked_issues.values():
            repo_name, iid_str = ref.rsplit("#", 1)
            enc = quote(repo_name, safe="")
            raw_iss = self._api_get(f"projects/{enc}/issues/{iid_str}")
            raw_notes = self._api_paginate(f"projects/{enc}/issues/{iid_str}/notes?per_page=100&sort=asc&order_by=created_at")
            web_url = str(raw_iss.get("web_url") or "")
            ordinary_notes = sorted(
                ({"id": int(n["id"]), "author": str((n.get("author") or {}).get("username") or ""), "body": str(n.get("body") or ""), "created_at": str(n.get("created_at") or ""), "updated_at": str(n.get("updated_at") or n.get("created_at") or ""), "url": f"{web_url}#note_{n['id']}" if web_url else ""} for n in raw_notes if n.get("system") is not True),
                key=lambda c: int(c["id"]),
            )
            assignees = [str(a["username"]) for a in (raw_iss.get("assignees") or []) if isinstance(a, Mapping) and a.get("username")]
            if not assignees and isinstance(raw_iss.get("assignee"), Mapping) and raw_iss["assignee"].get("username"):
                assignees = [str(raw_iss["assignee"]["username"])]
            state = "closed" if str(raw_iss.get("state") or "").lower() == "closed" else "open"
            iss_obj = {"ref": ref, "repo": repo_name, "number": int(iid_str), "title": str(raw_iss.get("title") or ""), "body": str(raw_iss.get("description") or ""), "assignee": assignees[0] if assignees else "", "assignees": assignees, "labels": sorted(str(lb) for lb in (raw_iss.get("labels") or [])), "state": state, "closed_at": raw_iss.get("closed_at") if state == "closed" else None, "comments": ordinary_notes, "prs": {}, "merged_prs": {}}
            issues_by_ref[ref] = issues_by_num[iid_str] = iss_obj

        enc_repo = quote(self.repo, safe="")
        norm_mrs = []
        for raw_mr in self._api_paginate(f"projects/{enc_repo}/merge_requests?state=all&per_page=100"):
            iid = int(raw_mr["iid"])
            pipes = self._api_paginate(f"projects/{enc_repo}/merge_requests/{iid}/pipelines?per_page=100")
            raw_state = str(raw_mr.get("state") or "").lower()
            state = "merged" if raw_state == "merged" else ("closed" if raw_state == "closed" else "open")
            merged = state == "merged"
            head_sha_val = str(raw_mr.get("sha") or "")
            merge_sha_val = str(raw_mr.get("merge_commit_sha") or "") or None
            parents = list(raw_mr.get("parents") or []) or (self._parents_for(merge_sha_val) if (merged and merge_sha_val) else [])
            norm_mrs.append({"repo": self.repo, "pr": f"{self.repo}!{iid}", "iid": iid, "head": head_sha_val, "head_sha": head_sha_val, "branch": str(raw_mr.get("source_branch") or ""), "base_branch": str(raw_mr.get("target_branch") or ""), "state": state, "merged": merged, "merged_at": raw_mr.get("merged_at") if merged else None, "merge_commit_sha": merge_sha_val, "parents": parents, "pipelines": pipes})

        root_prs = _hydrate_issue_prs(issues_by_ref, norm_mrs, pr_unit_bindings=pr_unit_bindings)
        return {"repos": {self.repo: {"issues": issues_by_num}}, "prs": root_prs, "sessions": deepcopy(dict(host_sessions or {}))}


class GlabTraceShim:
    """Cross-platform PATH shim that transparently wraps real `glab` and logs `glab api` calls to JSONL."""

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
        if os.name == "nt":
            write_utf8_lf(self.shim_dir / "glab.cmd", f'@echo off\n"{self.python_exe}" "{proxy_py}" %*\n')
        else:
            sh_path = self.shim_dir / "glab"
            write_utf8_lf(sh_path, f'#!/bin/sh\nexec {format_cmd_arg(self.python_exe, is_windows=False)} {format_cmd_arg(str(proxy_py), is_windows=False)} "$@"\n')
            sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return self.shim_dir

    def env_overlay(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        shim_dir = self.start()
        old_path = (os.environ if base_env is None else base_env).get("PATH", "")
        return {"PATH": f"{shim_dir}{os.pathsep}{old_path}" if old_path else str(shim_dir), "XXN_GLAB_REAL_BIN": self.real_glab, "XXN_GLAB_TRACE_FILE": str(self.trace_file), "XXN_GLAB_SHIM_DIR": str(shim_dir), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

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


def enrich_gitlab_api_trace(raw_trace: Sequence[Mapping[str, Any]], *, tracked_issues: Mapping[str, str], before_labels_by_issue: Mapping[str, Sequence[str]] | None = None, mr_issue_map: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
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
                if ref in tracked_set: entry["issue"] = ref
                if isinstance(resp.get("labels"), list): running_labels[ref] = [str(lb) for lb in resp["labels"]]
            elif m_iss := re.fullmatch(r"issues/(\d+)", rest):
                ref = f"{repo}#{m_iss.group(1)}"
                if ref in tracked_set: entry.setdefault("issue", ref)
                if method == "PUT" and "labels_before" not in entry: entry["labels_before"] = list(running_labels.get(ref, []))
                if method in {"GET", "PUT"} and isinstance(resp, Mapping) and isinstance(resp.get("labels"), list):
                    running_labels[ref] = [str(lb) for lb in resp["labels"]]
            elif m_notes := re.fullmatch(r"issues/(\d+)/notes(?:/(\d+))?", rest):
                ref = f"{repo}#{m_notes.group(1)}"
                if ref in tracked_set: entry.setdefault("issue", ref)
                if method == "GET" and m_notes.group(2) is None and isinstance(resp, list):
                    entry["hydrated_comment_ids"] = [int(n["id"]) for n in resp if isinstance(n, Mapping) and n.get("system") is False and n.get("id") is not None]
            elif m_mr := re.fullmatch(r"merge_requests/(\d+)(?:/.*)?", rest):
                iid_str = m_mr.group(1)
                resolved = entry.get("issue") or mr_map.get(f"{repo}!{iid_str}") or mr_map.get(iid_str)
                if not resolved and isinstance(resp, Mapping):
                    resolved = next((cand for bk in ("target_branch", "source_branch") if (cand := _issue_ref_from_baseline(str(resp.get(bk) or ""))) and cand in tracked_set), None)
                if resolved and resolved in tracked_set: entry["issue"] = resolved
        enriched.append(entry)
    return enriched
