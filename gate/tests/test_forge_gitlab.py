"""100% offline unit & contract tests for GitLabForge (Issue #6 Phase 2 PR 2B)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from forge_contract_mixin import ForgeContractMixin  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.baseline_integrity import evaluate_issue_baseline_integrity  # noqa: E402
from xxn_lite_loop.baseline_probe import (  # noqa: E402
    GITLAB_COMPARE_MAX_COMMITS,
    GITLAB_GRAPH_MAX_BACKFILL,
    _ProbeCompareCache,
    _gitlab_is_ancestor,
    _gitlab_is_ancestor_via_merge_base,
    _gitlab_list_commits_between_via_graph,
    _gitlab_resolve_ref_to_sha40,
    inspect_gitlab_baseline_integrity,
    inspect_remote_default_ancestor,
)
from xxn_lite_loop.engine import default_workdir, fold_issue  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    CI_PENDING_REASON, ForgeAuthError, ForgeAuthorMismatchError, ForgeConflictError, ForgeError, ForgeNetworkError, ForgeNotFoundError,
)
from xxn_lite_loop.forge_gitlab import GitLabForge, evaluate_gitlab_ci, normalize_gitlab_mr  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import record_entry  # noqa: E402

# ---------------------------------------------------------------------------
# Embedded sanitized GitLab 14.0.12 HTTP response fixtures (100% offline)
# ---------------------------------------------------------------------------

GL14_USER_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:27:21 GMT\r\n\r\n"
    '{"id":101,"name":"Alice Demo","username":"alice","state":"active",'
    '"web_url":"http://gitlab.example.local/alice"}'
)

GL14_ISSUE_CREATE_NULL_DESC_HTTP = (
    "HTTP/1.1 201 Created\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:28:44 GMT\r\n\r\n"
    '{"id":201,"iid":1,"project_id":301,'
    '"title":"[loop-probe] gitlab 14.0.12 hidden block & forge contract probe",'
    '"description":null,"state":"opened","created_at":"2026-12-06T19:28:44.640+08:00",'
    '"updated_at":"2026-12-06T19:28:44.640+08:00","closed_at":null,"labels":[],'
    '"assignees":[],"assignee":null,'
    '"author":{"id":101,"name":"Alice Demo","username":"alice"},'
    '"web_url":"http://gitlab.example.local/acme/demo-repo/-/issues/1"}'
)

GL14_ISSUE_LABELS_DELTA_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:28:47 GMT\r\n\r\n"
    '{"id":201,"iid":1,"project_id":301,'
    '"title":"[loop-probe] gitlab 14.0.12 hidden block & forge contract probe",'
    '"description":null,"state":"opened","created_at":"2026-12-06T19:28:44.640+08:00",'
    '"updated_at":"2026-12-06T19:28:46.628+08:00","closed_at":null,'
    '"labels":["biz:keep","loop","loop:待确认"],"assignees":[],"assignee":null,'
    '"author":{"id":101,"name":"Alice Demo","username":"alice"},'
    '"web_url":"http://gitlab.example.local/acme/demo-repo/-/issues/1"}'
)

GL14_NOTES_PAGE_1_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:28:48 GMT\r\n"
    'Link: <http://gitlab.example.local/api/v4/projects/acme%2Fdemo-repo/issues/1/notes'
    '?order_by=created_at&page=2&per_page=2&sort=asc>; rel="next", '
    '<http://gitlab.example.local/api/v4/projects/acme%2Fdemo-repo/issues/1/notes'
    '?order_by=created_at&page=2&per_page=2&sort=asc>; rel="last"\r\n'
    "X-Next-Page: 2\r\n"
    "X-Page: 1\r\n"
    "X-Per-Page: 2\r\n"
    "X-Total: 4\r\n"
    "X-Total-Pages: 2\r\n\r\n"
    '[{"id":502,"body":"UTF-8 second\\n\\n<!-- loop:v1\\n{\\"v\\":1,\\"note\\":\\"a--\\\\u003eb\\"}\\n-->",'
    '"author":{"id":101,"username":"alice"},'
    '"created_at":"2026-12-06T19:28:45.994+08:00","updated_at":"2026-12-06T19:28:45.994+08:00","system":false},'
    '{"id":501,"body":"UTF-8 first 中文","author":{"id":101,"username":"alice"},'
    '"created_at":"2026-12-06T19:28:45.386+08:00","updated_at":"2026-12-06T19:28:45.386+08:00","system":false}]'
)

GL14_NOTES_PAGE_2_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:28:48 GMT\r\n"
    'Link: <http://gitlab.example.local/api/v4/projects/acme%2Fdemo-repo/issues/1/notes'
    '?order_by=created_at&page=1&per_page=2&sort=asc>; rel="prev"\r\n'
    "X-Next-Page: \r\n"
    "X-Page: 2\r\n"
    "X-Per-Page: 2\r\n"
    "X-Total: 4\r\n"
    "X-Total-Pages: 2\r\n\r\n"
    '[{"id":503,"body":"assigned to @alice","author":{"id":101,"username":"alice"},'
    '"created_at":"2026-12-06T19:28:47.335+08:00","updated_at":"2026-12-06T19:28:47.336+08:00","system":true},'
    '{"id":504,"body":"unassigned @alice","author":{"id":101,"username":"alice"},'
    '"created_at":"2026-12-06T19:28:47.704+08:00","updated_at":"2026-12-06T19:28:47.705+08:00","system":true}]'
)

GL14_MR_OPEN_CHECKING_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:29:49 GMT\r\n\r\n"
    '{"id":601,"iid":1,"project_id":301,"title":"[loop-probe] GitLab 14 merge contract",'
    '"description":null,"state":"opened","merged_at":null,"closed_at":null,'
    '"target_branch":"loop/probe-base-14","source_branch":"loopwork/probe-gitlab-14",'
    '"source_project_id":301,"target_project_id":301,"draft":false,"work_in_progress":false,'
    '"merge_when_pipeline_succeeds":false,"merge_status":"checking",'
    '"sha":"a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4",'
    '"web_url":"http://gitlab.example.local/acme/demo-repo/-/merge_requests/1",'
    '"has_conflicts":false,"blocking_discussions_resolved":true,"pipeline":null,"head_pipeline":null,'
    '"diff_refs":{"base_sha":"f0e1d2c3f0e1d2c3f0e1d2c3f0e1d2c3f0e1d2c3",'
    '"head_sha":"a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4","start_sha":"f0e1d2c3f0e1d2c3f0e1d2c3f0e1d2c3f0e1d2c3"}}'
)

GL14_PROTECTED_BRANCHES_HTTP = (
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/json\r\n"
    "Date: Sun, 06 Dec 2026 11:27:21 GMT\r\n\r\n"
    '[{"id":701,"name":"master","push_access_levels":[{"access_level":40}],'
    '"merge_access_levels":[{"access_level":40}],"allow_force_push":false}]'
)


def _http_bytes(
    status_line: str, body: Any, *, headers: Mapping[str, str] | None = None
) -> bytes:
    hdrs = {"Content-Type": "application/json", "Date": "Sun, 06 Dec 2026 12:00:00 GMT", **(headers or {})}
    head = "\r\n".join([status_line, *(f"{k}: {v}" for k, v in hdrs.items())])
    body_text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return (head + "\r\n\r\n" + body_text).encode("utf-8")


def _parse_glab_cmd(cmd: Sequence[str], input_bytes: bytes | None) -> tuple[str, str, str, dict[str, str], Any]:
    """Extract (host, method, endpoint, headers, json_payload) from `glab api -i ...` argv."""
    assert cmd[0] == "glab" and cmd[1] == "api", f"unexpected cmd: {cmd}"
    host, method, headers = "", "GET", {}
    idx = 2
    endpoint = ""
    while idx < len(cmd):
        tok = cmd[idx]
        if tok == "--hostname":
            host = cmd[idx + 1]
            idx += 2
        elif tok == "-X":
            method = cmd[idx + 1].upper()
            idx += 2
        elif tok == "-H":
            k, v = cmd[idx + 1].split(":", 1)
            headers[k.strip().lower()] = v.strip()
            idx += 2
        elif tok == "--input":
            idx += 2
        elif tok == "-i":
            idx += 1
        else:
            endpoint = tok
            idx += 1
    payload = json.loads(input_bytes.decode("utf-8")) if input_bytes is not None else None
    return host, method, endpoint, headers, payload


class _OfflineGitLabServer:
    """In-memory offline GitLab REST v4 simulator for contract and integration tests."""

    def __init__(self, *, host: str = "gitlab.example.com", scheme: str = "https", auth_user: str = "alice") -> None:
        self.host = host
        self.scheme = scheme
        self.auth_user = auth_user
        self.users: dict[str, int] = {"alice": 101, "bob": 102, "charlie": 103}
        self.project_ids: dict[str, int] = {}
        self.next_project_id = 500
        self.next_issue_iid: dict[str, int] = {}
        self.next_note_id = 1000
        self.next_pipeline_id = 2000
        self.next_job_id = 3000
        self.issues: dict[str, dict[int, dict[str, Any]]] = {}
        self.notes: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.mrs: dict[str, dict[int, dict[str, Any]]] = {}
        self.pipelines: dict[tuple[str, int], dict[str, Any]] = {}
        self.mr_pipelines: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pipeline_jobs: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pipeline_bridges: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.protected_branches: dict[str, list[dict[str, Any]]] = {}
        self.mr_merge_behaviors: dict[tuple[str, int], dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.force_note_author: str | None = None
        self._lock = threading.RLock()

    def _project_id(self, repo: str) -> int:
        if repo not in self.project_ids:
            self.project_ids[repo] = self.next_project_id
            self.next_project_id += 1
        return self.project_ids[repo]

    def _user_obj(self, username: str) -> dict[str, Any]:
        uid = self.users.setdefault(username, 100 + len(self.users) + 1)
        return {"id": uid, "username": username, "name": username}

    def _user_by_id(self, uid: int) -> dict[str, Any] | None:
        for uname, uval in self.users.items():
            if uval == uid:
                return {"id": uval, "username": uname, "name": uname}
        return None

    def seed_mr(
        self, repo: str, *, number: int, head: str, head_branch: str, base_branch: str,
        state: str = "open", conflict: bool = False, draft: bool = False, auto_merge: bool = False,
        queued: bool = False, is_fork: bool = False, required_ci: dict[str, str | None] | None = None,
        merge_base_override: str | None = None, merge_rejected_queue: bool = False,
        merge_queued: bool = False, merge_unknown_outcome: str | None = None,
    ) -> str:
        pid = self._project_id(repo)
        gl_state = {"open": "opened", "closed": "closed", "merged": "merged"}[state]
        head_pipeline: dict[str, Any] | None = None
        if required_ci is not None:
            pipe_id = self.next_pipeline_id
            self.next_pipeline_id += 1
            jobs: list[dict[str, Any]] = []
            has_fail = False
            has_pending = False
            for name, val in required_ci.items():
                jid = self.next_job_id
                self.next_job_id += 1
                if val == "pass":
                    jobs.append({"id": jid, "name": name, "status": "success", "allow_failure": False})
                elif val in (None, "", "missing"):
                    continue
                elif val == "pending":
                    has_pending = True
                    jobs.append({"id": jid, "name": name, "status": "running", "allow_failure": False})
                else:
                    has_fail = True
                    jobs.append({"id": jid, "name": name, "status": "failed", "allow_failure": False})
            p_status = "failed" if has_fail else ("running" if has_pending else "success")
            head_pipeline = {"id": pipe_id, "sha": head, "status": p_status, "source": "push"}
            self.pipelines[(repo, pipe_id)] = head_pipeline
            self.mr_pipelines[(repo, number)] = [head_pipeline]
            self.pipeline_jobs[(repo, pipe_id)] = jobs
            self.pipeline_bridges[(repo, pipe_id)] = []
        else:
            self.mr_pipelines[(repo, number)] = []

        raw_mr: dict[str, Any] = {
            "id": 9000 + number,
            "iid": number,
            "project_id": pid,
            "title": f"MR !{number}",
            "description": "",
            "state": gl_state,
            "sha": head,
            "source_branch": head_branch,
            "target_branch": base_branch,
            "source_project_id": pid + 9999 if is_fork else pid,
            "target_project_id": pid,
            "merged_at": "2026-12-06T12:00:00Z" if state == "merged" else None,
            "has_conflicts": conflict,
            "draft": draft,
            "work_in_progress": draft,
            "merge_when_pipeline_succeeds": auto_merge,
            "merge_status": "can_be_merged" if not conflict else "cannot_be_merged",
            "detailed_merge_status": "merge_train_waiting" if queued else ("conflict" if conflict else "mergeable"),
            "web_url": f"{self.scheme}://{self.host}/{repo}/-/merge_requests/{number}",
            "head_pipeline": head_pipeline,
        }
        self.mrs.setdefault(repo, {})[number] = raw_mr
        self.mr_merge_behaviors[(repo, number)] = {
            "merge_base_override": merge_base_override,
            "merge_rejected_queue": merge_rejected_queue,
            "merge_queued": merge_queued,
            "merge_unknown_outcome": merge_unknown_outcome,
        }
        return f"{repo}!{number}"

    def scramble_notes(self, repo: str, iid: int) -> None:
        notes = self.notes.get((repo, iid), [])
        notes.reverse()

    def runner(
        self, cmd: Sequence[str], *, input: bytes | None = None, capture_output: bool = True,
        timeout: float | None = None, env: Mapping[str, str] | None = None, check: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        del capture_output, timeout, check
        if cmd[:3] == ["glab", "config", "get"]:
            with self._lock:
                user = self.auth_user
            if not user:
                return subprocess.CompletedProcess(list(cmd), 1, stdout=b"", stderr=b"no token found\n")
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=f"glpat-pinned-test-token-{user}\n".encode("utf-8"), stderr=b""
            )
        with self._lock:
            return self._dispatch_runner(cmd, input=input, env=env)

    def _dispatch_runner(
        self, cmd: Sequence[str], *, input: bytes | None = None, env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        host, method, endpoint, headers, payload = _parse_glab_cmd(cmd, input)
        self.calls.append({"host": host, "method": method, "endpoint": endpoint, "headers": headers, "payload": payload, "env": dict(env or {})})
        if method in {"POST", "PUT", "PATCH"} and payload is not None:
            if headers.get("content-type", "").lower() != "application/json":
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 415 Unsupported Media Type", {"error": "The provided content-type '' is not supported."}), stderr=b""
                )

        parsed = urlsplit(endpoint)
        path = parsed.path.lstrip("/")
        qs = parse_qs(parsed.query)
        parts = path.split("/")

        # GET user
        if method == "GET" and path == "user":
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", self._user_obj(self.auth_user)), stderr=b"")

        # GET users?username=...
        if method == "GET" and path == "users":
            uname = (qs.get("username") or [""])[0]
            items = [self._user_obj(uname)] if uname in self.users else []
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", items), stderr=b"")

        if len(parts) < 3 or parts[0] != "projects":
            return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Not found"}), stderr=b"")

        repo = unquote(parts[1])
        res = parts[2]
        rest = parts[3:]

        # GET projects/{enc}/users
        if method == "GET" and res == "users":
            uname = (qs.get("username") or [""])[0]
            items = [self._user_obj(uname)] if uname in self.users else []
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", items), stderr=b"")

        # Issues & Notes
        if res == "issues":
            if not rest and method == "POST":
                assert isinstance(payload, dict)
                iid = self.next_issue_iid.get(repo, 1)
                self.next_issue_iid[repo] = iid + 1
                assignees = [u for uid in (payload.get("assignee_ids") or []) if (u := self._user_by_id(int(uid))) is not None]
                labels = sorted({lb.strip() for lb in str(payload.get("labels") or "").split(",") if lb.strip()})
                issue_obj = {
                    "id": 5000 + iid, "iid": iid, "project_id": self._project_id(repo),
                    "title": payload.get("title", ""), "description": payload.get("description", ""),
                    "state": "opened", "closed_at": None, "labels": labels,
                    "assignees": assignees, "assignee": assignees[0] if assignees else None,
                    "web_url": f"{self.scheme}://{self.host}/{repo}/-/issues/{iid}",
                }
                self.issues.setdefault(repo, {})[iid] = issue_obj
                self.notes[(repo, iid)] = []
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", issue_obj), stderr=b"")

            if not rest and method == "GET":
                state_f = (qs.get("state") or ["all"])[0]
                label_f = (qs.get("labels") or [""])[0]
                assignee_f = (qs.get("assignee_username") or [""])[0]
                out = []
                for iss in self.issues.get(repo, {}).values():
                    if state_f != "all" and iss["state"] != state_f:
                        continue
                    if label_f and label_f not in iss["labels"]:
                        continue
                    if assignee_f and assignee_f not in [a["username"] for a in iss["assignees"]]:
                        continue
                    out.append(iss)
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", out), stderr=b"")

            iid = int(rest[0])
            issue_obj = self.issues.get(repo, {}).get(iid)
            if issue_obj is None:
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Issue Not Found"}), stderr=b"")

            if len(rest) == 1 and method == "GET":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", issue_obj), stderr=b"")

            if len(rest) == 1 and method == "PUT":
                assert isinstance(payload, dict)
                if "description" in payload:
                    issue_obj["description"] = payload["description"]
                if payload.get("state_event") == "close":
                    issue_obj["state"] = "closed"
                    issue_obj["closed_at"] = "2026-12-06T12:05:00Z"
                elif payload.get("state_event") == "reopen":
                    issue_obj["state"] = "opened"
                    issue_obj["closed_at"] = None
                if "assignee_ids" in payload:
                    assignees = [u for uid in payload["assignee_ids"] if (u := self._user_by_id(int(uid))) is not None]
                    issue_obj["assignees"] = assignees
                    issue_obj["assignee"] = assignees[0] if assignees else None
                cur_labels = set(issue_obj["labels"])
                if payload.get("remove_labels"):
                    cur_labels -= {x.strip() for x in str(payload["remove_labels"]).split(",") if x.strip()}
                if payload.get("add_labels"):
                    cur_labels |= {x.strip() for x in str(payload["add_labels"]).split(",") if x.strip()}
                issue_obj["labels"] = sorted(cur_labels)
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", issue_obj), stderr=b"")

            if len(rest) >= 2 and rest[1] == "notes":
                if len(rest) == 2 and method == "GET":
                    # Inject a system note to verify GitLabForge always filters system=True
                    sys_note = {
                        "id": 999999, "body": "added label", "author": self._user_obj(self.auth_user),
                        "created_at": "2026-12-06T12:00:00Z", "updated_at": "2026-12-06T12:00:00Z", "system": True,
                    }
                    all_notes = [*self.notes.get((repo, iid), []), sys_note]
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", all_notes), stderr=b"")
                if len(rest) == 2 and method == "POST":
                    assert isinstance(payload, dict)
                    nid = self.next_note_id
                    self.next_note_id += 1
                    author_name = self.force_note_author or self.auth_user
                    note = {
                        "id": nid, "body": payload.get("body", ""), "author": self._user_obj(author_name),
                        "created_at": "2026-12-06T12:01:00Z", "updated_at": "2026-12-06T12:01:00Z", "system": False,
                    }
                    self.notes.setdefault((repo, iid), []).append(note)
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", note), stderr=b"")
                if len(rest) == 3 and method == "PUT":
                    assert isinstance(payload, dict)
                    nid = int(rest[2])
                    for note in self.notes.get((repo, iid), []):
                        if note["id"] == nid:
                            note["body"] = payload.get("body", "")
                            note["updated_at"] = "2026-12-06T12:02:00Z"
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", note), stderr=b"")
                    return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Note Not Found"}), stderr=b"")

        # Merge Requests
        if res == "merge_requests":
            if not rest and method == "POST":
                assert isinstance(payload, dict)
                src_br = str(payload.get("source_branch") or "")
                tgt_br = str(payload.get("target_branch") or "")
                for existing in self.mrs.get(repo, {}).values():
                    if existing["state"] in {"opened", "locked"} and existing["source_branch"] == src_br and existing["target_branch"] == tgt_br:
                        return subprocess.CompletedProcess(
                            list(cmd),
                            1,
                            stdout=_http_bytes(
                                "HTTP/1.1 409 Conflict",
                                {"message": [f"Another open merge request already exists for this source branch: !{existing['iid']}"]},
                            ),
                            stderr=b"",
                        )
                pid = self._project_id(repo)
                iid = max(self.mrs.get(repo, {}).keys(), default=0) + 1
                raw_mr = {
                    "id": 9000 + iid,
                    "iid": iid,
                    "project_id": pid,
                    "title": str(payload.get("title") or ""),
                    "description": "" if payload.get("description") is None else str(payload.get("description")),
                    "state": "opened",
                    "sha": f"{iid:040x}",
                    "source_branch": src_br,
                    "target_branch": tgt_br,
                    "source_project_id": pid,
                    "target_project_id": pid,
                    "merged_at": None,
                    "has_conflicts": False,
                    "draft": False,
                    "work_in_progress": False,
                    "merge_when_pipeline_succeeds": False,
                    "merge_status": "can_be_merged",
                    "detailed_merge_status": "mergeable",
                    "web_url": f"{self.scheme}://{self.host}/{repo}/-/merge_requests/{iid}",
                    "head_pipeline": None,
                }
                self.mrs.setdefault(repo, {})[iid] = raw_mr
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", raw_mr), stderr=b"")

            if not rest and method == "GET":
                state_f = (qs.get("state") or ["all"])[0]
                src_f = (qs.get("source_branch") or [None])[0]
                tgt_f = (qs.get("target_branch") or [None])[0]
                out = []
                for mr in self.mrs.get(repo, {}).values():
                    if state_f != "all" and mr["state"] != state_f:
                        continue
                    if src_f is not None and mr["source_branch"] != src_f:
                        continue
                    if tgt_f is not None and mr["target_branch"] != tgt_f:
                        continue
                    out.append(mr)
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", out), stderr=b"")

            mr_iid = int(rest[0])
            mr_obj = self.mrs.get(repo, {}).get(mr_iid)
            if mr_obj is None:
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 MR Not Found"}), stderr=b"")
            if len(rest) == 1 and method == "GET":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", mr_obj), stderr=b"")
            if len(rest) == 1 and method == "PUT":
                assert isinstance(payload, dict)
                if payload.get("state_event") == "close" and mr_obj["state"] == "opened":
                    mr_obj["state"] = "closed"
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", mr_obj), stderr=b"")
            if len(rest) == 2 and rest[1] == "merge" and method == "PUT":
                assert isinstance(payload, dict)
                beh = self.mr_merge_behaviors.get((repo, mr_iid), {})
                if beh.get("merge_base_override"):
                    mr_obj["target_branch"] = beh["merge_base_override"]
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes("HTTP/1.1 409 Conflict", {"message": "Target branch was modified"}), stderr=b""
                    )
                if beh.get("merge_rejected_queue"):
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes("HTTP/1.1 405 Method Not Allowed", {"message": "Merge train must be used"}), stderr=b""
                    )
                if beh.get("merge_queued"):
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 202 Accepted", {"message": "Queued"}), stderr=b""
                    )
                if beh.get("merge_unknown_outcome"):
                    outcome = beh["merge_unknown_outcome"]
                    resp_obj = dict(mr_obj)
                    resp_obj["state"] = "locked"
                    if outcome == "merged":
                        mr_obj["state"] = "merged"
                        mr_obj["merged_at"] = "2026-12-06T12:00:05.123Z"
                    elif outcome == "closed":
                        mr_obj["state"] = "closed"
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", resp_obj), stderr=b"")
                if mr_obj["state"] != "opened":
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes("HTTP/1.1 405 Method Not Allowed", {"message": "405 Method Not Allowed"}), stderr=b""
                    )
                if payload.get("sha") != mr_obj["sha"]:
                    return subprocess.CompletedProcess(
                        list(cmd), 1,
                        stdout=_http_bytes("HTTP/1.1 409 Conflict", {"message": f"SHA does not match HEAD of source branch: {mr_obj['sha']}"}),
                        stderr=b"",
                    )
                mr_obj["state"] = "merged"
                mr_obj["merged_at"] = "2026-12-06T12:00:05.123Z"
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", mr_obj), stderr=b"")
            if len(rest) == 2 and rest[1] == "pipelines" and method == "GET":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", self.mr_pipelines.get((repo, mr_iid), [])), stderr=b"")

        # Pipelines & Jobs & Bridges
        if res == "pipelines" and rest:
            pid = int(rest[0])
            if len(rest) == 1 and method == "GET":
                pipe = self.pipelines.get((repo, pid))
                if pipe is None:
                    return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Pipeline Not Found"}), stderr=b"")
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", pipe), stderr=b"")
            if len(rest) == 2 and rest[1] == "jobs" and method == "GET":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", self.pipeline_jobs.get((repo, pid), [])), stderr=b"")
            if len(rest) == 2 and rest[1] == "bridges" and method == "GET":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", self.pipeline_bridges.get((repo, pid), [])), stderr=b"")

        # Protected branches
        if res == "protected_branches" and method == "GET":
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", self.protected_branches.get(repo, [])), stderr=b"")

        return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": f"Unhandled {method} {endpoint}"}), stderr=b"")


class TestGitLabForgeContract(ForgeContractMixin, unittest.TestCase):
    """Shared Forge full 14-member contract suite running on GitLabForge with multi-level group slugs."""

    def setUp(self) -> None:
        self.server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        self._contract_forge = None

    def expected_self_hydrated_prs(self) -> bool:
        return False

    def default_repo(self) -> str:
        return "group/sub/api"

    def secondary_repo(self) -> str:
        return "group/sub/web"

    def format_pr_id(self, repo: str, number: int) -> str:
        return f"{repo}!{number}"

    def make_forge(self) -> GitLabForge:
        return GitLabForge(
            host="gitlab.example.com",
            scheme="https",
            owner="alice",
            runner=self.server.runner,
            base_env={},
            retry_sleep=lambda _: None,
        )

    def seed_pr(
        self, issue_ref: str, ua_key: str, *, repo: str, number: int, head: str,
        head_branch: str, base_branch: str, state: str = "open", conflict: bool = False,
        draft: bool = False, auto_merge: bool = False, queued: bool = False,
        is_fork: bool = False, required_ci: dict[str, str | None] | None = None,
        merge_base_override: str | None = None, merge_rejected_queue: bool = False,
        merge_queued: bool = False, merge_unknown_outcome: str | None = None, **_: Any,
    ) -> str:
        del issue_ref, ua_key
        return self.server.seed_mr(
            repo, number=number, head=head, head_branch=head_branch, base_branch=base_branch,
            state=state, conflict=conflict, draft=draft, auto_merge=auto_merge,
            queued=queued, is_fork=is_fork, required_ci=required_ci,
            merge_base_override=merge_base_override, merge_rejected_queue=merge_rejected_queue,
            merge_queued=merge_queued, merge_unknown_outcome=merge_unknown_outcome,
        )

    def seed_extra_pr(
        self, repo: str, *, number: int, head: str, head_branch: str, base_branch: str,
        state: str = "open", is_fork: bool = False,
    ) -> str:
        return self.server.seed_mr(
            repo, number=number, head=head, head_branch=head_branch, base_branch=base_branch,
            state=state, is_fork=is_fork,
        )

    def seed_comment_out_of_order(self, issue_ref: str) -> None:
        repo, iid_s = issue_ref.rsplit("#", 1)
        self.server.scramble_notes(repo, int(iid_s))


class TestGitLab14EmbeddedFixtures(unittest.TestCase):
    """Offline replay of sanitized GitLab 14.0.12 HTTP samples (http scheme, null description, checking MR)."""

    def test_gitlab14_http_user_issue_labels_notes_pagination_and_mr_checking_retries(self) -> None:
        mr_calls = 0
        sleeps: list[float] = []
        recorded_puts: list[tuple[str, Any]] = []

        def fake_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal mr_calls
            host, method, endpoint, headers, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            self.assertEqual(host, "gitlab.example.local")
            if method in {"POST", "PUT"}:
                self.assertEqual(headers.get("content-type"), "application/json")
            if method == "GET" and endpoint == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_USER_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint == "version":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"version": "14.0.12"}), stderr=b""
                )
            if method == "GET" and endpoint == "users?username=alice":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 101, "username": "alice"}]), stderr=b""
                )
            if method == "POST" and endpoint == "projects/acme%2Fdemo-repo/issues":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_ISSUE_CREATE_NULL_DESC_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint == "projects/acme%2Fdemo-repo/issues/1":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_ISSUE_LABELS_DELTA_HTTP.encode("utf-8"), stderr=b"")
            if method == "PUT" and endpoint == "projects/acme%2Fdemo-repo/issues/1":
                recorded_puts.append((endpoint, payload))
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_ISSUE_LABELS_DELTA_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint.startswith("projects/acme%2Fdemo-repo/issues/1/notes"):
                if "page=2" in endpoint:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_NOTES_PAGE_2_HTTP.encode("utf-8"), stderr=b"")
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_NOTES_PAGE_1_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint.split("?", 1)[0] == "projects/acme%2Fdemo-repo/merge_requests/1":
                mr_calls += 1
                if mr_calls < 3:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_MR_OPEN_CHECKING_HTTP.encode("utf-8"), stderr=b"")
                ready_http = GL14_MR_OPEN_CHECKING_HTTP.replace('"merge_status":"checking"', '"merge_status":"can_be_merged"')
                return subprocess.CompletedProcess(list(cmd), 0, stdout=ready_http.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint.startswith("projects/acme%2Fdemo-repo/merge_requests/1/pipelines"):
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if method == "GET" and endpoint.startswith("projects/acme%2Fdemo-repo/protected_branches"):
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_PROTECTED_BRANCHES_HTTP.encode("utf-8"), stderr=b"")
            raise AssertionError(f"unexpected call: {method} {endpoint}")

        forge = GitLabForge(
            host="gitlab.example.local",
            scheme="http",
            owner="alice",
            repos_config={"acme/demo-repo": {"allow_no_ci": True}},
            pinned_token="glpat-demo-offline",
            runner=fake_runner,
            base_env={},
            checking_retries=2,
            retry_sleep=sleeps.append,
        )
        self.assertEqual(forge.authenticated_user(), "alice")

        created = forge.create_issue("acme/demo-repo", "t", "", "alice", labels=["loop"])
        self.assertEqual(created["ref"], "acme/demo-repo#1")
        self.assertEqual(created["body"], "")
        self.assertEqual(created["state"], "open")

        fetched = forge.get_issue("acme/demo-repo#1")
        self.assertEqual(fetched["body"], "")
        self.assertEqual([c["id"] for c in fetched["comments"]], [501, 502])
        self.assertEqual(
            fetched["comments"][0]["url"],
            "http://gitlab.example.local/acme/demo-repo/-/issues/1#note_501",
        )
        self.assertIn("<!-- loop:v1", fetched["comments"][1]["body"])

        updated = forge.update_issue("acme/demo-repo#1", labels=["loop", "loop:进行中"], assignees=[])
        self.assertEqual(len(recorded_puts), 1)
        put_payload = recorded_puts[0][1]
        self.assertEqual(put_payload["add_labels"], "loop:进行中")
        self.assertEqual(put_payload["remove_labels"], "loop:待确认")
        self.assertEqual(put_payload["assignee_ids"], [])
        self.assertIn("biz:keep", updated["labels"])

        from xxn_lite_loop.http_etag_cache import readonly_etag_cache_scope
        with readonly_etag_cache_scope(persist_writes=False):
            mr = forge.get_pr("acme/demo-repo#1", "3.1#1", pr_id="acme/demo-repo!1")
            self.assertEqual(forge.get_pr("acme/demo-repo#1", "3.1#1", pr_id="acme/demo-repo!1"), mr)
        assert mr is not None
        self.assertEqual(mr_calls, 3)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(mr["pr"], "acme/demo-repo!1")
        self.assertEqual(mr["state"], "open")
        self.assertEqual(mr["head"], "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4")
        self.assertFalse(mr["conflict"])
        self.assertFalse(mr["draft"])
        self.assertFalse(mr["auto_merge"])
        self.assertFalse(mr["queued"])
        self.assertEqual(mr["_gitlab_detailed_merge_status"], "")
        self.assertEqual(mr["_gitlab_merge_status"], "can_be_merged")

        # D1=A with synthetic GitLab 14 protected_branches (`master` only) allows unprotected `loop/probe-base-14`
        ok_ci, reason_ci, _ = forge.check_pr_required_ci(
            "acme/demo-repo#1", "3.1#1", pr_id="acme/demo-repo!1"
        )
        self.assertTrue(ok_ci)
        self.assertIsNone(reason_ci)

    def test_x_next_page_without_link_and_mr_pipelines_fallback_highest_id(self) -> None:
        head_sha = "f" * 40

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "projects/g%2Fr/issues/2":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 2, "title": "t", "description": "d", "state": "opened", "labels": ["loop"],
                        "assignees": [{"id": 1, "username": "alice"}],
                        "web_url": "https://gitlab.example.com/g/r/-/issues/2",
                    }), stderr=b""
                )
            if method == "GET" and ep.startswith("projects/g%2Fr/issues/2/notes"):
                if "page=2" not in ep:
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [
                            {"id": 11, "body": "p1", "author": {"username": "alice"}, "system": False}
                        ], headers={"X-Next-Page": "2"}), stderr=b""
                    )
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [
                        {"id": 12, "body": "sys", "author": {"username": "alice"}, "system": True},
                        {"id": 13, "body": "p2", "author": {"username": "alice"}, "system": False},
                    ], headers={"X-Next-Page": ""}), stderr=b""
                )
            if method == "GET" and ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/8":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 8, "state": "opened", "sha": head_sha,
                        "source_project_id": 1, "target_project_id": 1,
                        "source_branch": "loopwork/8", "target_branch": "loop/base", "head_pipeline": None,
                    }), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/merge_requests/8/pipelines?per_page=100":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [
                        {"id": 100, "sha": head_sha, "status": "failed"},
                        {"id": 200, "sha": head_sha, "status": "success"},
                    ]), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/pipelines/200":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "id": 200, "sha": head_sha, "status": "success", "source": "push",
                    }), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/pipelines/200/jobs?per_page=100":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 1, "name": "ci", "status": "success"}]), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/pipelines/200/bridges?per_page=100":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if method == "GET" and ep == "projects/g%2Fr/protected_branches?per_page=100":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            raise AssertionError(f"unexpected {method} {ep}")

        forge = GitLabForge(host="gitlab.example.com", pinned_token="tok", runner=runner, base_env={})
        iss = forge.get_issue("g/r#2")
        self.assertEqual([c["id"] for c in iss["comments"]], [11, 13])

        ok, reason, _ = forge.check_pr_required_ci("g/r#2", "3.1#1", repo="g/r", pr_id="g/r!8")
        self.assertTrue(ok)
        self.assertIsNone(reason)


class TestGitLab16And17AndCloseRaces(unittest.TestCase):
    """GitLab 16/17 MR normalization fields, bridge jobs, and close_pr 409/422 concurrency re-read."""

    def test_normalize_gitlab16_17_fields(self) -> None:
        raw_locked = {
            "iid": 9, "state": "locked", "sha": "", "diff_refs": {"head_sha": "a" * 40},
            "source_branch": "loopwork/a", "target_branch": "loop/base",
            "has_conflicts": False, "detailed_merge_status": "conflict", "merge_status": "cannot_be_merged",
            "draft": False, "work_in_progress": True, "auto_merge_enabled": True,
            "web_url": "https://gitlab.example.com/g/s/r/-/merge_requests/9",
        }
        norm = normalize_gitlab_mr("g/s/r", raw_locked)
        self.assertEqual(norm["pr"], "g/s/r!9")
        self.assertEqual(norm["state"], "open")
        self.assertEqual(norm["head"], "a" * 40)
        self.assertTrue(norm["conflict"])
        self.assertTrue(norm["draft"])
        self.assertTrue(norm["auto_merge"])
        self.assertTrue(norm["queued"])
        self.assertEqual(norm["_gitlab_raw_state"], "locked")
        self.assertEqual(norm["_gitlab_detailed_merge_status"], "conflict")

        raw_train = {
            "iid": 10, "state": "opened", "sha": "b" * 40,
            "source_branch": "loopwork/b", "target_branch": "loop/base",
            "detailed_merge_status": "merge_train_waiting", "auto_merge": True,
        }
        norm_train = normalize_gitlab_mr("g/s/r", raw_train)
        self.assertTrue(norm_train["queued"])
        self.assertTrue(norm_train["auto_merge"])

    def test_close_pr_handles_409_race_reread(self) -> None:
        for concurrent_state, expected_status in (("merged", "already_merged"), ("closed", "already_closed")):
            with self.subTest(concurrent_state=concurrent_state):
                get_count = 0

                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal get_count
                    _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    if method == "GET" and ep == "user":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
                    if method == "GET" and ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/5":
                        get_count += 1
                        st = "opened" if get_count == 1 else concurrent_state
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "iid": 5, "state": st, "sha": "a" * 40, "source_project_id": 1, "target_project_id": 1,
                                "source_branch": "loopwork/x", "target_branch": "loop/y",
                            }), stderr=b""
                        )
                    if method == "PUT" and ep == "projects/g%2Fr/merge_requests/5":
                        return subprocess.CompletedProcess(
                            list(cmd), 1, stdout=_http_bytes("HTTP/1.1 409 Conflict", {"message": "State changed"}), stderr=b""
                        )
                    raise AssertionError(f"unexpected: {method} {ep}")

                forge = GitLabForge(host="gitlab.example.com", owner="alice", pinned_token="tok", runner=runner, base_env={})
                res = forge.close_pr("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!5", reason="race")
                self.assertFalse(res.closed)
                self.assertEqual(res.status, expected_status)

    def test_find_prs_open_includes_locked_mrs_and_matches_pr_id_lookup(self) -> None:
        queried_states: list[str] = []
        opened_mr = {
            "iid": 11, "state": "opened", "sha": "a" * 40,
            "source_project_id": 301, "target_project_id": 301,
            "source_branch": "loopwork/11", "target_branch": "loop/base",
            "web_url": "https://gitlab.example.local/acme/demo-repo/-/merge_requests/11",
        }
        locked_mr = {
            "iid": 12, "state": "locked", "sha": "b" * 40,
            "source_project_id": 301, "target_project_id": 301,
            "source_branch": "loopwork/12", "target_branch": "loop/base",
            "web_url": "https://gitlab.example.local/acme/demo-repo/-/merge_requests/12",
        }
        fork_locked_mr = {
            "iid": 13, "state": "locked", "sha": "c" * 40,
            "source_project_id": 999, "target_project_id": 301,
            "source_branch": "loopwork/13", "target_branch": "loop/base",
        }
        closed_mr = {
            "iid": 14, "state": "closed", "sha": "d" * 40,
            "source_project_id": 301, "target_project_id": 301,
            "source_branch": "loopwork/14", "target_branch": "loop/base",
        }

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            parsed = urlsplit(ep)
            qs = parse_qs(parsed.query)
            if method == "GET" and parsed.path == "projects/acme%2Fdemo-repo/merge_requests":
                state_q = (qs.get("state") or [""])[0]
                self.assertNotEqual(state_q, "all", "find_prs(state='open') must not scan state=all")
                queried_states.append(state_q)
                if state_q == "opened":
                    # Simulate strictly filtering out locked MRs, as GitLab server does for state=opened
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [opened_mr]), stderr=b"")
                if state_q == "locked":
                    # Include a concurrent duplicate of !11 plus fork !13 to verify dedup and fork filtering
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [locked_mr, opened_mr, fork_locked_mr]), stderr=b""
                    )
                if state_q == "closed":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [closed_mr]), stderr=b"")
            if method == "GET" and parsed.path == "projects/acme%2Fdemo-repo/merge_requests/12":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", locked_mr), stderr=b"")
            raise AssertionError(f"unexpected: {method} {ep}")

        forge = GitLabForge(host="gitlab.example.local", pinned_token="tok", runner=runner, base_env={})
        open_prs = forge.find_prs("acme/demo-repo", base_branch="loop/base", state="open")
        self.assertEqual(queried_states, ["opened", "locked"])
        self.assertEqual([p["pr"] for p in open_prs], ["acme/demo-repo!11", "acme/demo-repo!12"])
        locked_from_list = open_prs[1]
        self.assertEqual(locked_from_list["state"], "open")
        self.assertTrue(locked_from_list["queued"])

        locked_by_id = forge.find_prs("acme/demo-repo", pr_id="acme/demo-repo!12", state="open")
        self.assertEqual(len(locked_by_id), 1)
        self.assertEqual(locked_by_id[0], locked_from_list)


class TestGitLabCiThreeLayerB5AndD1(unittest.TestCase):
    """Exhaustive B5 + D1=A negative controls for evaluate_gitlab_ci & check_pr_required_ci."""

    def test_pure_evaluate_gitlab_ci_matrix(self) -> None:
        sha = "a" * 40
        p_ok = {"id": 10, "sha": sha, "status": "success", "source": "push"}

        # Overall failed pipeline is NEVER bypassed by a passing required_ci subset
        ok, reason, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha,
            head_pipeline={"id": 10, "sha": sha, "status": "failed", "source": "push"},
            jobs=[{"id": 1, "name": "unit", "status": "success"}, {"id": 2, "name": "e2e", "status": "failed"}],
            required_ci=["unit"],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # Overall pending pipeline -> CI 运行中
        for pending_st in ("created", "waiting_for_resource", "preparing", "pending", "running", "scheduled"):
            with self.subTest(pending_st=pending_st):
                ok_p, r_p, _ = evaluate_gitlab_ci(
                    pr_id="g/r!1", head_sha=sha,
                    head_pipeline={"id": 10, "sha": sha, "status": pending_st, "source": "push"},
                    jobs=[{"id": 1, "name": "unit", "status": "success"}],
                )
                self.assertFalse(ok_p)
                self.assertEqual(r_p, CI_PENDING_REASON)

        # Required job failed even with allow_failure=True -> CI 不过
        ok, reason, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 1, "name": "unit", "status": "success"},
                {"id": 2, "name": "lint", "status": "failed", "allow_failure": True},
            ],
            required_ci=["unit", "lint"],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # Required job manual or skipped -> 缺必需的 CI 结果
        for req_bad_st in ("manual", "skipped"):
            with self.subTest(req_bad_st=req_bad_st):
                ok_r, r_r, _ = evaluate_gitlab_ci(
                    pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
                    jobs=[{"id": 1, "name": "unit", "status": req_bad_st, "allow_failure": True}],
                    required_ci=["unit"],
                )
                self.assertFalse(ok_r)
                self.assertEqual(r_r, "缺必需的 CI 结果")

        # Empty jobs list even with pipeline status=success -> 缺必需的 CI 结果 (no empty-jobs early return!)
        ok, reason, _ = evaluate_gitlab_ci(pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok, jobs=[], bridges=[])
        self.assertFalse(ok)
        self.assertEqual(reason, "缺必需的 CI 结果")

        # Zero success jobs (only skipped) -> 缺必需的 CI 结果
        ok, reason, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[{"id": 1, "name": "docs", "status": "skipped"}],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "缺必需的 CI 结果")

        # Optional allow_failure=True failed + passing job -> PASS
        ok, reason, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 1, "name": "unit", "status": "success"},
                {"id": 2, "name": "opt_lint", "status": "failed", "allow_failure": True},
            ],
        )
        self.assertTrue(ok)
        self.assertIsNone(reason)

        # Blocking manual (allow_failure=False) -> 缺必需的 CI 结果; non-blocking manual -> PASS
        ok_bm, r_bm, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 1, "name": "unit", "status": "success"},
                {"id": 2, "name": "gate", "status": "manual", "allow_failure": False},
            ],
        )
        self.assertFalse(ok_bm)
        self.assertEqual(r_bm, "缺必需的 CI 结果")

        ok_om, r_om, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 1, "name": "unit", "status": "success"},
                {"id": 2, "name": "deploy", "status": "manual", "allow_failure": True},
            ],
        )
        self.assertTrue(ok_om)
        self.assertIsNone(r_om)

        # Highest job ID deduplication + bridge job integration
        ok_dedup, r_dedup, _ = evaluate_gitlab_ci(
            pr_id="g/r!1", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 10, "name": "unit", "status": "failed"},
                {"id": 20, "name": "unit", "status": "success"},
            ],
            bridges=[{"id": 30, "name": "downstream", "status": "success"}],
            required_ci=["unit", "downstream"],
        )
        self.assertTrue(ok_dedup)
        self.assertIsNone(r_dedup)

    def test_evaluate_gitlab_ci_aggregation_priority_and_pending_jobs_fetch(self) -> None:
        sha = "b" * 40
        p_ok = {"id": 20, "sha": sha, "status": "success", "source": "push"}
        p_run = {"id": 21, "sha": sha, "status": "running", "source": "push"}

        # 1. Blocking manual + running job -> CI 运行中
        ok1, r1, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_run,
            jobs=[
                {"id": 1, "name": "gate", "status": "manual", "allow_failure": False},
                {"id": 2, "name": "build", "status": "running", "allow_failure": False},
            ],
        )
        self.assertFalse(ok1)
        self.assertEqual(r1, CI_PENDING_REASON)

        # 2. All running jobs done, only blocking manual remains -> 缺必需的 CI 结果 (even with missing required_ci)
        for pipe in (p_ok, p_run, {"id": 22, "sha": sha, "status": "manual", "source": "push"}):
            for req in ((), ("summary",)):
                with self.subTest(pipe_status=pipe["status"], required_ci=req):
                    ok2, r2, _ = evaluate_gitlab_ci(
                        pr_id="g/r!2", head_sha=sha, head_pipeline=pipe,
                        jobs=[
                            {"id": 1, "name": "unit", "status": "success"},
                            {"id": 2, "name": "gate", "status": "manual", "allow_failure": False},
                        ],
                        required_ci=req,
                    )
                    self.assertFalse(ok2)
                    self.assertEqual(r2, "缺必需的 CI 结果")

        # 3. Success pipeline missing required job BUT having a failed non-allow-failure job -> CI 不过
        ok3, r3, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_ok,
            jobs=[
                {"id": 1, "name": "unit", "status": "success"},
                {"id": 2, "name": "lint", "status": "failed", "allow_failure": False},
            ],
            required_ci=["unit", "e2e"],
        )
        self.assertFalse(ok3)
        self.assertEqual(r3, "CI 不过")

        # 4. Pending or manual pipeline with already-failed job -> CI 不过 (even if allow_failure=True for required_ci)
        ok4, r4, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_run,
            jobs=[
                {"id": 1, "name": "unit", "status": "failed", "allow_failure": False},
                {"id": 2, "name": "e2e", "status": "running", "allow_failure": False},
            ],
        )
        self.assertFalse(ok4)
        self.assertEqual(r4, "CI 不过")

        p_manual = {"id": 23, "sha": sha, "status": "manual", "source": "push"}
        ok4m, r4m, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_manual,
            jobs=[
                {"id": 1, "name": "lint", "status": "failed", "allow_failure": True},
                {"id": 2, "name": "approval", "status": "manual", "allow_failure": False},
            ],
            required_ci=["lint"],
        )
        self.assertFalse(ok4m)
        self.assertEqual(r4m, "CI 不过")

        ok4m_run, r4m_run, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_manual,
            jobs=[
                {"id": 1, "name": "build", "status": "running", "allow_failure": False},
                {"id": 2, "name": "approval", "status": "manual", "allow_failure": False},
            ],
        )
        self.assertFalse(ok4m_run)
        self.assertEqual(r4m_run, CI_PENDING_REASON)

        # HTTP integration: manual pipeline fetches /jobs & /bridges so failed required job returns CI 不过
        srv_m = _OfflineGitLabServer(auth_user="alice")
        srv_m.seed_mr("g/r", number=7, head=sha, head_branch="loopwork/1-3-1", base_branch="loop/1", required_ci={"lint": "pass"})
        mr_m = srv_m.mrs["g/r"][7]
        mr_m["head_pipeline"]["status"] = "manual"
        srv_m.pipeline_jobs[("g/r", mr_m["head_pipeline"]["id"])] = [
            {"id": 10, "name": "lint", "status": "failed", "allow_failure": True},
            {"id": 11, "name": "approval", "status": "manual", "allow_failure": False},
        ]
        forge_m = GitLabForge(
            host="gitlab.example.com", owner="alice", pinned_token="tok",
            runner=srv_m.runner, base_env={}, repos_config={"g/r": {"required_ci": ["lint"]}},
        )
        ok_hm, r_hm, _ = forge_m.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!7")
        self.assertFalse(ok_hm)
        self.assertEqual(r_hm, "CI 不过")
        self.assertTrue(any("/jobs" in c["endpoint"] for c in srv_m.calls))
        self.assertTrue(any("/bridges" in c["endpoint"] for c in srv_m.calls))

        # 5. Pending pipeline with empty jobs (not yet created) -> CI 运行中
        ok5, r5, _ = evaluate_gitlab_ci(
            pr_id="g/r!2", head_sha=sha, head_pipeline=p_run, jobs=[], bridges=[],
        )
        self.assertFalse(ok5)
        self.assertEqual(r5, CI_PENDING_REASON)

        # 6. Pending pipeline in GitLabForge.check_pr_required_ci synchronously fetches /jobs & /bridges
        called_eps: list[str] = []
        jobs_payload: list[dict[str, Any]] = [
            {"id": 1, "name": "unit", "status": "failed", "allow_failure": False},
            {"id": 2, "name": "e2e", "status": "running", "allow_failure": False},
        ]

        def pending_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            called_eps.append(f"{method} {ep}")
            if ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/9":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 9, "state": "opened", "sha": sha,
                        "source_project_id": 1, "target_project_id": 1,
                        "source_branch": "loopwork/9", "target_branch": "loop/base",
                        "head_pipeline": {"id": 901, "sha": sha, "status": "running", "source": "push"},
                    }), stderr=b""
                )
            if ep == "projects/g%2Fr/pipelines/901/jobs?per_page=100":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", jobs_payload), stderr=b""
                )
            if ep == "projects/g%2Fr/pipelines/901/bridges?per_page=100":
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Not Found"}), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/protected_branches?per_page=100":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            raise AssertionError(f"unexpected: {method} {ep}")

        forge = GitLabForge(host="gitlab.example.com", pinned_token="tok", runner=pending_runner, base_env={})
        ok6, r6, _ = forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!9")
        self.assertFalse(ok6)
        self.assertEqual(r6, "CI 不过")
        self.assertIn("GET projects/g%2Fr/pipelines/901/jobs?per_page=100", called_eps)
        self.assertIn("GET projects/g%2Fr/pipelines/901/bridges?per_page=100", called_eps)

        # When all jobs are still running -> CI 运行中
        jobs_payload[:] = [{"id": 2, "name": "e2e", "status": "running", "allow_failure": False}]
        ok7, r7, _ = forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!9")
        self.assertFalse(ok7)
        self.assertEqual(r7, CI_PENDING_REASON)

    def test_source_hydration_merged_results_parent_sha_and_bridges_404_fallback(self) -> None:
        head_sha = "1" * 40
        merged_sha = "2" * 40
        parent_match = True
        bridges_status = 404
        called_endpoints: list[str] = []

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            called_endpoints.append(f"{method} {ep}")
            if ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/7":
                # head_pipeline omits `source`, triggering GET pipelines/701 hydration
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 7, "state": "opened", "sha": head_sha,
                        "source_project_id": 1, "target_project_id": 1,
                        "source_branch": "loopwork/7", "target_branch": "loop/base",
                        "head_pipeline": {"id": 701, "sha": merged_sha, "status": "success"},
                    }), stderr=b""
                )
            if ep == "projects/g%2Fr/pipelines/701":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "id": 701, "sha": merged_sha, "status": "success", "source": "merge_request_event",
                    }), stderr=b""
                )
            if ep == f"projects/g%2Fr/repository/commits/{merged_sha}":
                parents = ["3" * 40, head_sha] if parent_match else ["3" * 40, "4" * 40]
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": merged_sha, "parent_ids": parents}), stderr=b""
                )
            if ep == "projects/g%2Fr/pipelines/701/jobs?per_page=100":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 1, "name": "test", "status": "success"}]), stderr=b""
                )
            if ep == "projects/g%2Fr/pipelines/701/bridges?per_page=100":
                if bridges_status == 404:
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Not Found"}), stderr=b""
                    )
                return subprocess.CompletedProcess(
                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 403 Forbidden", {"message": "Forbidden"}), stderr=b""
                )
            if method == "GET" and ep == "projects/g%2Fr/protected_branches?per_page=100":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            raise AssertionError(f"unexpected: {method} {ep}")

        forge = GitLabForge(host="gitlab.example.com", pinned_token="tok", runner=runner, base_env={})
        ok, reason, _ = forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!7")
        self.assertTrue(ok)
        self.assertIsNone(reason)
        self.assertIn("GET projects/g%2Fr/pipelines/701", called_endpoints)
        self.assertIn(f"GET projects/g%2Fr/repository/commits/{merged_sha}", called_endpoints)

        # Parent SHA mismatch -> fail closed
        parent_match = False
        ok_bad, r_bad, _ = forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!7")
        self.assertFalse(ok_bad)
        self.assertEqual(r_bad, "缺必需的 CI 结果")

        # Bridges 403 does NOT silently fall back to []
        parent_match = True
        bridges_status = 403
        with self.assertRaises(ForgeAuthError):
            forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!7")

    def test_gitlab14_merged_results_pipeline_missing_source(self) -> None:
        head_sha = "1" * 40
        merged_sha = "2" * 40
        base_sha = "3" * 40
        other_sha = "4" * 40

        def _make_runner(
            *, pipe_ref: str, parent_ids: list[str], pipe_source: str | None = None, called: list[str]
        ) -> Any:
            def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                called.append(f"{method} {ep}")
                if ep.split("?", 1)[0] == "projects/acme%2Fdemo-repo/merge_requests/7":
                    hp: dict[str, Any] = {"id": 701, "sha": merged_sha, "ref": pipe_ref, "status": "success"}
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                            "iid": 7, "state": "opened", "sha": head_sha,
                            "source_project_id": 301, "target_project_id": 301,
                            "source_branch": "loopwork/7", "target_branch": "loop/base",
                            "head_pipeline": hp,
                        }), stderr=b""
                    )
                if ep == "projects/acme%2Fdemo-repo/pipelines/701":
                    detail: dict[str, Any] = {"id": 701, "sha": merged_sha, "ref": pipe_ref, "status": "success"}
                    if pipe_source is not None:
                        detail["source"] = pipe_source
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", detail), stderr=b"")
                if ep == f"projects/acme%2Fdemo-repo/repository/commits/{merged_sha}":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": merged_sha, "parent_ids": parent_ids}), stderr=b""
                    )
                if ep == "projects/acme%2Fdemo-repo/pipelines/701/jobs?per_page=100":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 1, "name": "test", "status": "success"}]), stderr=b""
                    )
                if ep == "projects/acme%2Fdemo-repo/pipelines/701/bridges?per_page=100":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                if method == "GET" and ep == "projects/acme%2Fdemo-repo/protected_branches?per_page=100":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                raise AssertionError(f"unexpected: {method} {ep}")
            return runner

        # 1. Positive case: GitLab 14.0.12 omits `source` everywhere, ref matches refs/merge-requests/7/merge, >=2 parents incl. head_sha
        called_ok: list[str] = []
        forge_ok = GitLabForge(
            host="gitlab.example.local", pinned_token="tok",
            runner=_make_runner(pipe_ref="refs/merge-requests/7/merge", parent_ids=[base_sha, head_sha], called=called_ok),
            base_env={},
        )
        ok, reason, msg = forge_ok.check_pr_required_ci("acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!7")
        self.assertTrue(ok, msg)
        self.assertIsNone(reason)
        self.assertEqual(msg, "")
        self.assertIn(f"GET projects/acme%2Fdemo-repo/repository/commits/{merged_sha}", called_ok)

        # 2. Negative control A: missing `source` + non-MR ref ("main", "loopwork/7", or wrong MR iid) -> fail closed even if parents contain head_sha
        for bad_ref in ("main", "loopwork/7", "refs/merge-requests/8/merge"):
            with self.subTest(bad_ref=bad_ref):
                called_a: list[str] = []
                forge_a = GitLabForge(
                    host="gitlab.example.local", pinned_token="tok",
                    runner=_make_runner(pipe_ref=bad_ref, parent_ids=[base_sha, head_sha], called=called_a),
                    base_env={},
                )
                ok_a, reason_a, _ = forge_a.check_pr_required_ci("acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!7")
                self.assertFalse(ok_a)
                self.assertEqual(reason_a, "缺必需的 CI 结果")
                self.assertNotIn(f"GET projects/acme%2Fdemo-repo/repository/commits/{merged_sha}", called_a)

                # Pure evaluator check with parents explicitly passed still rejects
                ok_eval_a, reason_eval_a, _ = evaluate_gitlab_ci(
                    pr_id="acme/demo-repo!7", head_sha=head_sha, mr_iid=7,
                    head_pipeline={"id": 701, "sha": merged_sha, "ref": bad_ref, "status": "success"},
                    jobs=[{"id": 1, "name": "test", "status": "success"}],
                    pipeline_commit_parents=[base_sha, head_sha],
                )
                self.assertFalse(ok_eval_a)
                self.assertEqual(reason_eval_a, "缺必需的 CI 结果")

        # 3. Negative control B: missing `source` + matching ref, but <2 parents or missing head_sha -> fail closed
        for bad_parents in ([head_sha], [base_sha, other_sha], []):
            with self.subTest(bad_parents=bad_parents):
                called_b: list[str] = []
                forge_b = GitLabForge(
                    host="gitlab.example.local", pinned_token="tok",
                    runner=_make_runner(pipe_ref="refs/merge-requests/7/merge", parent_ids=bad_parents, called=called_b),
                    base_env={},
                )
                ok_b, reason_b, _ = forge_b.check_pr_required_ci("acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!7")
                self.assertFalse(ok_b)
                self.assertEqual(reason_b, "缺必需的 CI 结果")

        # 4. Negative control C: explicit non-MR source ("push"/"web"/"schedule") even with MR ref and 2 parents -> fail closed
        for bad_source in ("push", "web", "schedule"):
            with self.subTest(bad_source=bad_source):
                called_c: list[str] = []
                forge_c = GitLabForge(
                    host="gitlab.example.local", pinned_token="tok",
                    runner=_make_runner(
                        pipe_ref="refs/merge-requests/7/merge", parent_ids=[base_sha, head_sha],
                        pipe_source=bad_source, called=called_c,
                    ),
                    base_env={},
                )
                ok_c, reason_c, _ = forge_c.check_pr_required_ci("acme/demo-repo#1", "3.1#1", repo="acme/demo-repo", pr_id="acme/demo-repo!7")
                self.assertFalse(ok_c)
                self.assertEqual(reason_c, "缺必需的 CI 结果")

    def test_d1_allow_no_ci_protected_branch_wildcard_and_403_fail_closed(self) -> None:
        cases = (
            ("loop/feat-1", [{"name": "main"}, {"name": "release/*"}], 200, [], True, None),
            ("main", [{"name": "main"}], 200, [], False, "缺必需的 CI 结果"),
            ("release/v2", [{"name": "release/*"}], 200, [], False, "缺必需的 CI 结果"),
            ("loop/feat-1", [], 403, [], False, "缺必需的 CI 结果"),
            ("loop/feat-1", [], 200, ["unit"], False, "缺必需的 CI 结果"),
        )
        for target_branch, prot_rules, prot_status, req_ci, exp_ok, exp_reason in cases:
            with self.subTest(target_branch=target_branch, prot_status=prot_status, req_ci=req_ci):
                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    _, _, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    if ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/3":
                        return subprocess.CompletedProcess(
                            list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "iid": 3, "state": "opened", "sha": "a" * 40,
                                "source_project_id": 1, "target_project_id": 1,
                                "source_branch": "loopwork/3", "target_branch": target_branch, "head_pipeline": None,
                            }), stderr=b""
                        )
                    if ep.startswith("projects/g%2Fr/merge_requests/3/pipelines"):
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                    if ep == "projects/g%2Fr/repository/branches/loop%2Ffeat-1":
                        return subprocess.CompletedProcess(
                            list(cmd), 1, stdout=_http_bytes("HTTP/1.1 403 Forbidden", {"message": "Forbidden"}), stderr=b""
                        )
                    if ep.startswith("projects/g%2Fr/protected_branches"):
                        if prot_status == 403:
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_http_bytes("HTTP/1.1 403 Forbidden", {"message": "403 Forbidden"}), stderr=b""
                            )
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", prot_rules), stderr=b"")
                    raise AssertionError(f"unexpected {ep}")

                forge = GitLabForge(
                    host="gitlab.example.com",
                    repos_config={"g/r": {"allow_no_ci": True, "required_ci": req_ci}},
                    pinned_token="tok",
                    runner=runner,
                    base_env={},
                )
                ok, reason, _ = forge.check_pr_required_ci("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!3")
                self.assertEqual(ok, exp_ok)
                self.assertEqual(reason, exp_reason)


class TestGitLabB6B7UserCacheAndReceiptLinkage(unittest.TestCase):
    """B6 truncated 2xx, B7 pinned vs unpinned credential checks, user-id cache/fallback, receipt linkage, merge_pr."""

    def test_b6_truncated_201_empty_200_and_bool_id_raise_sent_true(self) -> None:
        responses = [
            b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n\r\n{\"id\": 12",
            _http_bytes("HTTP/1.1 200 OK", {}),
            _http_bytes("HTTP/1.1 201 Created", {"id": True, "author": {"username": "alice"}, "body": "x"}),
        ]
        for raw_post_resp in responses:
            with self.subTest(resp=raw_post_resp[:40]):
                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    if method == "GET" and ep == "user":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
                    if method == "POST" and ep.endswith("/notes"):
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=raw_post_resp, stderr=b"")
                    raise AssertionError(f"unexpected {method} {ep}")

                forge = GitLabForge(host="gitlab.example.com", owner="alice", pinned_token="tok", runner=runner, base_env={})
                with self.assertRaises(ForgeNetworkError) as ctx:
                    forge.add_comment("g/r#1", "hello", author="alice")
                self.assertIs(ctx.exception.sent, True)

    def test_b7_pinned_immunity_unpinned_live_check_and_zero_writes_on_mismatch(self) -> None:
        # 1. Pinned token: resolves once from os.environ (no base_env), caches GET user until refresh(), ignores os.environ drift
        user_calls = 0
        seen_tokens: list[str | None] = []

        def pinned_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal user_calls
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            seen_tokens.append((kwargs.get("env") or {}).get("GITLAB_TOKEN"))
            if method == "GET" and ep == "user":
                user_calls += 1
                tok = (kwargs.get("env") or {}).get("GITLAB_TOKEN")
                uname = "alice" if tok == "glpat-initial-alice" else "bob"
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": uname}), stderr=b"")
            if method == "POST" and ep.endswith("/notes"):
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", {"id": 77, "body": "ok", "author": {"username": "alice"}}), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        with mock.patch.dict(os.environ, {"GITLAB_TOKEN": "glpat-initial-alice"}):
            forge_pinned = GitLabForge(host="gitlab.example.com", owner="alice", runner=pinned_runner)
            self.assertEqual(forge_pinned.authenticated_user(), "alice")
            # Simulate external account switch directly in process os.environ
            os.environ["GITLAB_TOKEN"] = "glpat-switched-bob"
            forge_pinned.add_comment("g/r#1", "msg1", author="alice")
            forge_pinned.add_comment("g/r#1", "msg2", author="alice")
            self.assertEqual(user_calls, 1)
            self.assertEqual(len(seen_tokens), 3)
            self.assertTrue(all(t == "glpat-initial-alice" for t in seen_tokens))

            # Explicit refresh() re-reads os.environ and detects the switched account via B7
            forge_pinned.refresh()
            with self.assertRaises(ForgeAuthError):
                forge_pinned.add_comment("g/r#1", "msg3", author="alice")
            self.assertEqual(seen_tokens[-1], "glpat-switched-bob")

        # 2. Unpinned token: checks GET user live before EVERY write; mismatch blocks with ZERO remote writes
        unpinned_user_calls = 0
        write_calls = 0
        current_user = "alice"

        def unpinned_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal unpinned_user_calls, write_calls
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                unpinned_user_calls += 1
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": current_user}), stderr=b"")
            if method in {"POST", "PUT"}:
                write_calls += 1
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", {"id": 88, "body": "ok", "author": {"username": current_user}}), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        forge_unpinned = GitLabForge(
            host="gitlab.example.com", owner="alice", pinned_token=None, resolve_token=False,
            runner=unpinned_runner, base_env={},
        )
        forge_unpinned.add_comment("g/r#1", "ok1", author="alice")
        self.assertEqual(unpinned_user_calls, 1)
        self.assertEqual(write_calls, 1)

        current_user = "bob"  # Switched externally before next write
        with self.assertRaises(ForgeAuthError):
            forge_unpinned.add_comment("g/r#1", "blocked", author="alice")
        with self.assertRaises(ForgeAuthError):
            forge_unpinned.create_issue("g/r", "t", "b", "alice")
        with self.assertRaises(ForgeAuthError):
            forge_unpinned.update_comment("g/r#1", 88, "blocked")
        with self.assertRaises(ForgeAuthError):
            forge_unpinned.update_issue("g/r#1", body="blocked")
        with self.assertRaises(ForgeAuthError):
            forge_unpinned.close_pr("g/r#1", "3.1#1", repo="g/r", pr_id="g/r!1")
        self.assertEqual(unpinned_user_calls, 6)
        self.assertEqual(write_calls, 1)  # Zero additional writes!

    def test_user_id_cache_project_fallback_refresh(self) -> None:
        user_queries: list[str] = []

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
            if method == "GET" and ep.startswith("users?username="):
                user_queries.append(ep)
                if "username=bob" in ep:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                if "username=charlie" in ep:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 303, "username": "charlie"}]), stderr=b"")
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if method == "GET" and ep.startswith("projects/g%2Fsub%2Fr/users?username="):
                user_queries.append(ep)
                if "username=bob" in ep:
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [{"id": 202, "username": "bob"}]), stderr=b"")
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if method == "POST" and ep == "projects/g%2Fsub%2Fr/issues":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", {
                        "iid": 1, "title": payload["title"], "description": payload["description"],
                        "state": "opened", "labels": ["loop"], "assignees": [{"id": payload["assignee_ids"][0], "username": "bob"}],
                    }), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        forge = GitLabForge(host="gitlab.example.com", owner="alice", pinned_token="tok", runner=runner, base_env={})
        # Global /users returns [] for bob -> falls back to project /users and caches 202
        forge.create_issue("g/sub/r", "t1", "b", "bob", labels=["loop"])
        self.assertEqual(user_queries, ["users?username=bob", "projects/g%2Fsub%2Fr/users?username=bob"])

        # Second call reuses cache (zero extra user queries)
        forge.create_issue("g/sub/r", "t2", "b", "bob", labels=["loop"])
        self.assertEqual(len(user_queries), 2)

        # refresh() clears cache so next call queries again
        forge.refresh()
        forge.create_issue("g/sub/r", "t3", "b", "bob", labels=["loop"])
        self.assertEqual(len(user_queries), 4)

        # Missing user everywhere raises ForgeNotFoundError
        with self.assertRaises(ForgeNotFoundError):
            forge.create_issue("g/sub/r", "t4", "b", "ghost", labels=["loop"])

    def test_post_write_author_mismatch_and_receipt_linkage_preserves_b3_intent_rc4(self) -> None:
        server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        forge = GitLabForge(host="gitlab.example.com", owner="alice", pinned_token="tok", runner=server.runner, base_env={})

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            dispatch_dir = home / "roles" / "调度"
            partner_dir = home / "roles" / "搭档"
            dispatch_dir.mkdir(parents=True, exist_ok=True)
            partner_dir.mkdir(parents=True, exist_ok=True)
            cfg = {"owner": "alice", "repos": ["g/r"], "forge": "gitlab"}
            cfg_path = tmp_path / ".loop-config.json"
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            store_placeholder = tmp_path / "unused-store.json"
            wl = JsonlWriteLogStore(home / "write-log.jsonl")

            # Seed issue + intake + run + plan + brief via real record_entry on GitLabForge
            issue = forge.create_issue("g/r", "B7 Receipt Test", "design doc", "alice", labels=["loop"])
            issue_ref = issue["ref"]
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                stage_dir = Path(str(default_workdir(issue, "3.1", 1, repos=["g/r"])))
                stage_dir.mkdir(parents=True, exist_ok=True)
                record_entry(
                    forge, cfg, issue_ref, "intake",
                    {"key": "intake:1", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["g/r"], "brought": []},
                    "intake", cwd=str(partner_dir), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, issue_ref, "run",
                    {"key": "run:1", "stage": "", "refs": [], "state": "on"},
                    "go", cwd=str(partner_dir), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, issue_ref, "plan",
                    {
                        "key": "plan:v1", "stage": "", "refs": [], "version": 1, "tier": "直行",
                        "gates": {"进入阶段交付": "自动", "进入环境验证": "自动"},
                        "stages": [{"id": "3.1", "name": "实现", "task": "t", "done_when": ["d"], "repo": "g/r"}],
                    },
                    "plan", cwd=str(partner_dir), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, issue_ref, "brief",
                    {
                        "key": "brief:3.1#1", "stage": "3.1", "attempt": 1, "refs": [], "title": "s1",
                        "session": "阶段", "workdir": str(stage_dir), "done_when": ["d"],
                    },
                    "brief", cwd=str(dispatch_dir), write_log=wl, skip_sync=True,
                )

            # Simulate platform returning wrong author on the next note POST after landing
            server.force_note_author = "impostor"
            post_notes_before = sum(1 for c in server.calls if c["method"] == "POST" and "/notes" in c["endpoint"])

            receipt_file = stage_dir / "receipt.md"
            receipt_file.write_text(
                "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - id: C1\n    ok: false\n    evidence: blocked\n---\n详细说明\n",
                encoding="utf-8",
            )
            fq_brief = f"{issue_ref}:brief:3.1#1"

            def _run_receipt() -> tuple[int, str, str]:
                prev_cwd = os.getcwd()
                out_buf, err_buf = io.StringIO(), io.StringIO()
                try:
                    os.chdir(stage_dir)
                    with (
                        mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}),
                        mock.patch("xxn_lite_loop.store.FakeForge", return_value=forge),
                        redirect_stdout(out_buf),
                        redirect_stderr(err_buf),
                    ):
                        rc = loop_mod.main([
                            "--store", str(store_placeholder),
                            "--config", str(cfg_path),
                            "receipt", "--brief", fq_brief, "--file", str(receipt_file),
                        ])
                finally:
                    os.chdir(prev_cwd)
                return rc, out_buf.getvalue(), err_buf.getvalue()

            rc1, out1, err1 = _run_receipt()
            self.assertEqual(rc1, 4, err1 or out1)
            self.assertIn("loop void", out1 + err1)
            post_notes_after_1 = sum(1 for c in server.calls if c["method"] == "POST" and "/notes" in c["endpoint"])
            self.assertEqual(post_notes_after_1 - post_notes_before, 1)
            self.assertFalse((home / "receipt-intents").exists())

            # Re-running receipt refuses blind resend (rc=4, still 1 POST total)
            rc2, out2, err2 = _run_receipt()
            self.assertEqual(rc2, 4, err2 or out2)
            self.assertIn("loop void", out2 + err2)
            post_notes_after_2 = sum(1 for c in server.calls if c["method"] == "POST" and "/notes" in c["endpoint"])
            self.assertEqual(post_notes_after_2 - post_notes_before, 1)

    def test_gitlab14_create_pr_missing_sha_reread_wip_draft_and_409_conflict(self) -> None:
        # 1. GitLab 14.0.12 fixture: initial POST returns sha=None & diff_refs=None; bounded reread fills sha
        get_count = {"n": 0}
        sleeps: list[float] = []

        def gl14_reread_runner(
            cmd: Sequence[str], *, input: bytes | None = None, capture_output: bool = True,
            timeout: float | None = None, env: Mapping[str, str] | None = None, check: bool = False,
        ) -> subprocess.CompletedProcess[bytes]:
            del capture_output, timeout, env, check
            if cmd[:3] == ["glab", "config", "get"]:
                return subprocess.CompletedProcess(list(cmd), 0, stdout=b"glpat-gl14-token\n", stderr=b"")
            _, method, endpoint, _, payload = _parse_glab_cmd(cmd, input)
            if method == "GET" and endpoint == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_USER_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint == "version":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"version": "14.0.12"}), stderr=b""
                )
            if method == "POST" and endpoint == "projects/acme%2Fdemo-repo/merge_requests":
                assert isinstance(payload, dict)
                body = {
                    "id": 701,
                    "iid": 14,
                    "project_id": 301,
                    "title": payload["title"],
                    "description": payload["description"],
                    "state": "opened",
                    "source_branch": payload["source_branch"],
                    "target_branch": payload["target_branch"],
                    "source_project_id": 301,
                    "target_project_id": 301,
                    "draft": False,
                    "work_in_progress": False,
                    "merge_when_pipeline_succeeds": False,
                    "merge_status": "unchecked",
                    "sha": None,
                    "diff_refs": None,
                    "web_url": "http://gitlab.example.local/acme/demo-repo/-/merge_requests/14",
                }
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", body), stderr=b"")
            if method == "GET" and endpoint.split("?", 1)[0] == "projects/acme%2Fdemo-repo/merge_requests/14":
                get_count["n"] += 1
                hydrated_sha = "b" * 40 if get_count["n"] >= 2 else None
                body = {
                    "id": 701,
                    "iid": 14,
                    "project_id": 301,
                    "title": "GL14 MR",
                    "description": "说明\n\nLoop: acme/demo-repo#1",
                    "state": "opened",
                    "source_branch": "loopwork/acme+demo-repo-1-3.1-r1",
                    "target_branch": "loop/acme+demo-repo-1-main",
                    "source_project_id": 301,
                    "target_project_id": 301,
                    "draft": False,
                    "work_in_progress": False,
                    "merge_when_pipeline_succeeds": False,
                    "merge_status": "can_be_merged",
                    "sha": hydrated_sha,
                    "diff_refs": {"head_sha": hydrated_sha, "start_sha": "a" * 40} if hydrated_sha else None,
                    "web_url": "http://gitlab.example.local/acme/demo-repo/-/merge_requests/14",
                }
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", body), stderr=b"")
            return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404"}), stderr=b"")

        gl14 = GitLabForge(
            host="gitlab.example.local",
            scheme="http",
            owner="alice",
            runner=gl14_reread_runner,
            checking_retries=2,
            retry_sleep=sleeps.append,
        )
        created = gl14.create_pr(
            "acme/demo-repo",
            head_branch="loopwork/acme+demo-repo-1-3.1-r1",
            base_branch="loop/acme+demo-repo-1-main",
            title="GL14 MR",
            body="说明\n\nLoop: acme/demo-repo#1",
        )
        self.assertEqual(created["pr"], "acme/demo-repo!14")
        self.assertEqual(created["head"], "b" * 40)
        self.assertEqual(created["body"], "说明\n\nLoop: acme/demo-repo#1")
        self.assertEqual(get_count["n"], 2)
        self.assertEqual(len(sleeps), 2)

        # 2. GitLab 14.0.12 work_in_progress=True (draft=False) rejected as draft
        def gl14_wip_runner(
            cmd: Sequence[str], *, input: bytes | None = None, capture_output: bool = True,
            timeout: float | None = None, env: Mapping[str, str] | None = None, check: bool = False,
        ) -> subprocess.CompletedProcess[bytes]:
            del capture_output, timeout, env, check
            if cmd[:3] == ["glab", "config", "get"]:
                return subprocess.CompletedProcess(list(cmd), 0, stdout=b"glpat-gl14-token\n", stderr=b"")
            _, method, endpoint, _, payload = _parse_glab_cmd(cmd, input)
            if method == "GET" and endpoint == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=GL14_USER_HTTP.encode("utf-8"), stderr=b"")
            if method == "GET" and endpoint == "version":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"version": "14.0.12"}), stderr=b""
                )
            if method == "POST" and endpoint == "projects/acme%2Fdemo-repo/merge_requests":
                assert isinstance(payload, dict)
                body = {
                    "id": 702,
                    "iid": 15,
                    "project_id": 301,
                    "title": payload["title"],
                    "description": payload["description"],
                    "state": "opened",
                    "source_branch": payload["source_branch"],
                    "target_branch": payload["target_branch"],
                    "source_project_id": 301,
                    "target_project_id": 301,
                    "draft": False,
                    "work_in_progress": True,
                    "sha": "c" * 40,
                    "web_url": "http://gitlab.example.local/acme/demo-repo/-/merge_requests/15",
                }
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", body), stderr=b"")
            return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404"}), stderr=b"")

        gl14_wip = GitLabForge(host="gitlab.example.local", scheme="http", owner="alice", runner=gl14_wip_runner)
        with self.assertRaises(ForgeConflictError):
            gl14_wip.create_pr(
                "acme/demo-repo",
                head_branch="loopwork/acme+demo-repo-1-3.2-r1",
                base_branch="loop/acme+demo-repo-1-main",
                title="WIP: GL14",
                body="Loop: acme/demo-repo#1",
            )

        # 3. GitLab 409 duplicate MR conflict
        srv = _OfflineGitLabServer(host="gitlab.example.local", scheme="http", auth_user="alice")
        gl_dup = GitLabForge(host="gitlab.example.local", scheme="http", owner="alice", runner=srv.runner)
        first = gl_dup.create_pr(
            "acme/demo-repo",
            head_branch="loopwork/acme+demo-repo-1-3.3-r1",
            base_branch="loop/acme+demo-repo-1-main",
            title="GL14 first",
            body="Loop: acme/demo-repo#1",
        )
        self.assertEqual(first["pr"], "acme/demo-repo!1")
        with self.assertRaises(ForgeConflictError):
            gl_dup.create_pr(
                "acme/demo-repo",
                head_branch="loopwork/acme+demo-repo-1-3.3-r1",
                base_branch="loop/acme+demo-repo-1-main",
                title="GL14 dup",
                body="Loop: acme/demo-repo#1",
            )


class TestGitLabRefreshCacheRetryAndBoundedConcurrency(unittest.TestCase):
    def test_te2_refresh_retains_auth_user_on_same_token_clears_user_id_cache_and_blocks_switch(self) -> None:
        server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=server.runner, base_env={}, retry_sleep=lambda _: None)

        iss = forge.create_issue("g/r", "TE2", "body", "bob", labels=["loop"])
        self.assertIn("bob", forge._user_id_cache)
        user_gets_before = sum(1 for c in server.calls if c["method"] == "GET" and c["endpoint"] == "user")
        self.assertEqual(user_gets_before, 1)

        # Same non-empty pinned_token: refresh() retains _auth_user (0 extra GET /user) but clears _user_id_cache
        forge.refresh()
        self.assertEqual(forge._user_id_cache, {})
        self.assertEqual(forge.authenticated_user(), "alice")
        forge.add_comment(iss["ref"], "same token ok", author="alice")
        user_gets_same = sum(1 for c in server.calls if c["method"] == "GET" and c["endpoint"] == "user")
        self.assertEqual(user_gets_same, 1)

        # Switched account -> glab config get token returns bob's token -> refresh() invalidates _auth_user -> B7 blocks
        server.auth_user = "bob"
        forge.refresh()
        writes_before = sum(1 for c in server.calls if c["method"] in ("POST", "PUT", "PATCH", "DELETE"))
        with self.assertRaises(ForgeAuthError):
            forge.add_comment(iss["ref"], "must not land", author="alice")
        self.assertEqual(
            sum(1 for c in server.calls if c["method"] in ("POST", "PUT", "PATCH", "DELETE")),
            writes_before,
        )
        self.assertEqual(sum(1 for c in server.calls if c["method"] == "GET" and c["endpoint"] == "user"), 2)

        # Logout (empty auth_user -> empty token): refresh() clears _auth_user
        server.auth_user = "alice"
        forge.refresh()
        self.assertEqual(forge.authenticated_user(), "alice")
        server.auth_user = ""
        forge.refresh()
        self.assertIsNone(forge._client.pinned_token)
        self.assertIsNone(forge._auth_user)

    def test_te2_te5_unpinned_merge_final_get_503_backoff_switch_blocks_with_zero_puts(self) -> None:
        sha = "c" * 40
        base = "loop/g+r-1-main"
        for mode in ("merge_pr", "merge_mainline_pr"):
            with self.subTest(mode=mode):
                server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
                orig_runner = server.runner
                mr_get_count = 0
                sleeps: list[float] = []

                def on_sleep(secs: float) -> None:
                    sleeps.append(secs)
                    server.auth_user = "bob"

                def wrapped_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal mr_get_count
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "GET" and ep == "projects/g%2Fr":
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                            )
                        if m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/91":
                            mr_get_count += 1
                            if mr_get_count == 1:
                                return subprocess.CompletedProcess(
                                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 503 Service Unavailable", {"message": "transient"}), stderr=b""
                                )
                    return orig_runner(cmd, **kwargs)

                forge = GitLabForge(
                    host="gitlab.example.com", owner="alice", pinned_token=None, resolve_token=False,
                    runner=wrapped_runner, base_env={}, retry_sleep=on_sleep,
                )
                iss = forge.create_issue("g/r", f"GLSwitch503-{mode}", "body", "alice", labels=["loop"])
                mr_id = server.seed_mr(
                    "g/r",
                    number=91,
                    head=sha,
                    head_branch=base if mode == "merge_mainline_pr" else "loopwork/g+r-1-3.1-r1",
                    base_branch="main" if mode == "merge_mainline_pr" else base,
                    state="open",
                )
                with self.assertRaises(ForgeAuthError):
                    if mode == "merge_pr":
                        forge.merge_pr(iss["ref"], "3.1#1", repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch=base)
                    else:
                        forge.merge_mainline_pr(iss["ref"], repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch="main")

                self.assertEqual(len(sleeps), 1)
                self.assertEqual(mr_get_count, 1)
                self.assertEqual([c for c in server.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")], [])

    def test_te6_gitlab_writes_and_merge_put_never_retry_on_502_503_eof(self) -> None:
        sha = "d" * 40
        base = "loop/g+r-1-main"
        server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        orig_runner = server.runner
        sleeps: list[float] = []
        fault_spec: dict[str, Any] = {"method": "", "ep": "", "kind": "", "hits": 0}

        def wrapped_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if cmd[:2] == ["glab", "api"]:
                _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                if m == "GET" and ep == "projects/g%2Fr":
                    return subprocess.CompletedProcess(
                        list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                    )
                if m == fault_spec["method"] and ep == fault_spec["ep"]:
                    fault_spec["hits"] += 1
                    if fault_spec["kind"] == "eof":
                        return subprocess.CompletedProcess(list(cmd), 1, stdout=b"", stderr=b'Put "https://gitlab.example.com/api/v4/x": EOF')
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes(f"HTTP/1.1 {fault_spec['kind']} Err", {"message": "upstream"}), stderr=b""
                    )
            return orig_runner(cmd, **kwargs)

        forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped_runner, base_env={}, retry_sleep=sleeps.append)
        iss = forge.create_issue("g/r", "TE6-GL", "body", "alice", labels=["loop"])
        mr_base = server.seed_mr("g/r", number=41, head=sha, head_branch="loopwork/g+r-1-3.1-r1", base_branch=base, state="open")
        mr_main = server.seed_mr("g/r", number=42, head=sha, head_branch=base, base_branch="main", state="open")

        ops = [
            ("add_comment", "POST", f"projects/g%2Fr/issues/{iss['number']}/notes", lambda: forge.add_comment(iss["ref"], "hi", author="alice")),
            ("update_issue", "PUT", f"projects/g%2Fr/issues/{iss['number']}", lambda: forge.update_issue(iss["ref"], body="upd")),
            ("merge_pr_put", "PUT", "projects/g%2Fr/merge_requests/41/merge", lambda: forge.merge_pr(iss["ref"], "3.1#1", repo="g/r", pr_id=mr_base, expected_head=sha, expected_base_branch=base)),
            ("merge_mainline_put", "PUT", "projects/g%2Fr/merge_requests/42/merge", lambda: forge.merge_mainline_pr(iss["ref"], repo="g/r", pr_id=mr_main, expected_head=sha, expected_base_branch="main")),
        ]
        for label, tm, tep, invoke in ops:
            for fk in ("502", "503", "eof"):
                with self.subTest(op=label, fail_kind=fk):
                    sleeps.clear()
                    fault_spec.update({"method": tm, "ep": tep, "kind": fk, "hits": 0})
                    with self.assertRaises(ForgeNetworkError) as cm:
                        invoke()
                    self.assertEqual(fault_spec["hits"], 1)
                    self.assertEqual(sleeps, [])
                    self.assertIsNone(cm.exception.sent)

    def test_te4_gitlab_list_loop_issues_bounded_concurrency_and_order(self) -> None:
        server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        orig_runner = server.runner
        lock = threading.Lock()
        active = 0
        peak = 0
        entered = 0
        barrier = threading.Barrier(4, timeout=3.0)
        delay_enabled = False

        def wrapped_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal active, peak, entered
            if delay_enabled and cmd[:2] == ["glab", "api"]:
                _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                if m == "GET" and "/notes" in ep:
                    with lock:
                        active += 1
                        peak = max(peak, active)
                        entered += 1
                        wait_now = entered <= 4
                    try:
                        if wait_now:
                            barrier.wait()
                        time.sleep(0.02)
                    finally:
                        with lock:
                            active -= 1
            return orig_runner(cmd, **kwargs)

        forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped_runner, base_env={}, retry_sleep=lambda _: None)
        created_refs: list[str] = []
        for idx in range(6):
            iss = forge.create_issue("g/r", f"GL Issue {idx}", "body", "alice", labels=["loop"])
            forge.add_comment(iss["ref"], f"note-{idx}", author="alice")
            created_refs.append(iss["ref"])

        delay_enabled = True
        listed = forge.list_loop_issues(["g/r"], "alice", include_comments=True)
        self.assertEqual([iss["ref"] for iss in listed], created_refs)
        self.assertEqual([iss["comments"][0]["body"] for iss in listed], [f"note-{i}" for i in range(6)])
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 4)

    def test_r1_regressions_concurrent_refresh_merge_unpinned_writes_and_list_error_order(self) -> None:
        sha = "e" * 40
        base = "loop/g+r-1-main"

        # 1. B1: Pinned merge_pr & merge_mainline_pr with concurrent refresh() to Bob during 503 backoff -> ForgeAuthError, 0 PUTs
        for mode in ("merge_pr", "merge_mainline_pr"):
            with self.subTest(b1_mode=mode):
                server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
                orig_runner = server.runner
                mr_gets = 0
                forge_holder: list[GitLabForge] = []

                def on_sleep(_: float) -> None:
                    server.auth_user = "bob"
                    forge_holder[0].refresh()

                def wrapped(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal mr_gets
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "GET" and ep == "projects/g%2Fr":
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                            )
                        if m == "GET" and ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/71":
                            mr_gets += 1
                            if mr_gets == 1:
                                return subprocess.CompletedProcess(
                                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 503 Service Unavailable", {"message": "retry"}), stderr=b""
                                )
                    return orig_runner(cmd, **kwargs)

                forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped, base_env={}, retry_sleep=on_sleep)
                forge_holder.append(forge)
                iss = forge.create_issue("g/r", f"GL-B1-{mode}", "b", "alice", labels=["loop"])
                mr_id = server.seed_mr(
                    "g/r",
                    number=71,
                    head=sha,
                    head_branch=base if mode == "merge_mainline_pr" else "loopwork/g+r-1-3.1-r1",
                    base_branch="main" if mode == "merge_mainline_pr" else base,
                    state="open",
                )
                with self.assertRaises(ForgeAuthError):
                    if mode == "merge_pr":
                        forge.merge_pr(iss["ref"], "3.1#1", repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch=base)
                    else:
                        forge.merge_mainline_pr(iss["ref"], repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch="main")
                self.assertEqual(mr_gets, 1)
                self.assertEqual([c for c in server.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")], [])

        # 2. B2: Unpinned create_mainline_pr / create_issue / update_issue / close_pr switch to Bob during intermediate GET 503 -> 0 writes
        b2_cases = [
            ("create_mainline_pr", "projects/g%2Fr", lambda f, iss, mr: f.create_mainline_pr("g/r", head_branch=base, base_branch="main", title="Main", body="Loop: g/r#1")),
            ("create_issue", "users?username=bob", lambda f, iss, mr: f.create_issue("g/r", "New", "body", "bob", labels=["loop"])),
            ("update_issue", "projects/g%2Fr/issues/1", lambda f, iss, mr: f.update_issue(iss["ref"], labels=["loop", "loop:进行中"])),
            ("close_pr", "projects/g%2Fr/merge_requests/72", lambda f, iss, mr: f.close_pr(iss["ref"], "3.1#1", repo="g/r", pr_id=mr)),
        ]
        for label, flaky_ep, invoke in b2_cases:
            with self.subTest(b2_op=label):
                srv = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
                orig = srv.runner
                fault_armed = False
                fault_hits = 0

                def _runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal fault_hits
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "GET" and ep == "projects/g%2Fr":
                            if fault_armed and ep == flaky_ep and fault_hits == 0:
                                fault_hits += 1
                                return subprocess.CompletedProcess(
                                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 503 Service Unavailable", {"message": "retry"}), stderr=b""
                                )
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                            )
                        if fault_armed and m == "GET" and (ep == flaky_ep or ep.split("?", 1)[0] == flaky_ep) and fault_hits == 0:
                            fault_hits += 1
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_http_bytes("HTTP/1.1 503 Service Unavailable", {"message": "retry"}), stderr=b""
                            )
                    return orig(cmd, **kwargs)

                fg = GitLabForge(
                    host="gitlab.example.com", owner="alice", pinned_token=None, resolve_token=False,
                    runner=_runner, base_env={}, retry_sleep=lambda _: setattr(srv, "auth_user", "bob"),
                )
                seed_iss = fg.create_issue("g/r", "Seed", "body", "alice", labels=["loop"])
                seed_mr = srv.seed_mr("g/r", number=72, head=sha, head_branch="loopwork/g+r-1-3.1-r1", base_branch=base, state="open")
                writes_before = sum(1 for c in srv.calls if c["method"] in ("POST", "PUT", "PATCH", "DELETE"))
                fault_armed = True
                with self.assertRaises(ForgeAuthError):
                    invoke(fg, seed_iss, seed_mr)
                self.assertEqual(fault_hits, 1)
                self.assertEqual(sum(1 for c in srv.calls if c["method"] in ("POST", "PUT", "PATCH", "DELETE")), writes_before)

        # 3. Verifier #1: list_loop_issues preserves serial first-exception order across repos & malformed items
        def err_order_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, _, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if ep.startswith("projects/g%2Fr1/issues?"):
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [
                    {"iid": 1, "title": "ok", "description": "", "state": "opened", "assignees": [{"username": "alice"}], "labels": ["loop"]},
                    {"iid": "bad-iid", "title": "bad", "description": "", "state": "opened", "assignees": [{"username": "alice"}], "labels": ["loop"]},
                ]), stderr=b"")
            if ep.startswith("projects/g%2Fr1/issues/1/notes"):
                time.sleep(0.02)
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 401 Unauthorized", {"message": "bad auth"}), stderr=b"")
            if ep.startswith("projects/g%2Fr2/issues?"):
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 429 Too Many Requests", {"message": "slow"}, headers={"Retry-After": "10"}), stderr=b"")
            raise AssertionError(f"unexpected endpoint: {ep}")

        fg_err = GitLabForge(host="gitlab.example.com", owner="alice", pinned_token="tok", runner=err_order_runner, base_env={}, retry_sleep=lambda _: None)
        with self.assertRaises(ForgeAuthError):
            fg_err.list_loop_issues(["g/r1", "g/r2"], "alice", include_comments=True)
        with self.assertRaises(ForgeAuthError):
            fg_err.list_loop_issues(["g/r1"], "alice", include_comments=True)

    def test_te4_gitlab_list_loop_issues_mixed_4_plus_1_and_serial_process_cap(self) -> None:
        server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
        orig_runner = server.runner
        lock = threading.Lock()
        active = 0
        peak = 0
        r1_notes_active = 0
        four_in_flight = threading.Event()
        release = threading.Event()
        armed = False

        def wrapped(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal active, peak, r1_notes_active
            if armed and cmd[:2] == ["glab", "api"]:
                _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                if m == "GET" and "/issues" in ep:
                    is_r1_note = ep.startswith("projects/g%2Fr1/issues/") and "/notes" in ep
                    with lock:
                        active += 1
                        peak = max(peak, active)
                        if is_r1_note:
                            r1_notes_active += 1
                            if r1_notes_active == 4:
                                four_in_flight.set()
                    try:
                        if is_r1_note:
                            self.assertTrue(release.wait(timeout=3.0))
                        else:
                            time.sleep(0.01)
                    finally:
                        with lock:
                            active -= 1
            return orig_runner(cmd, **kwargs)

        forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped, base_env={}, retry_sleep=lambda _: None)
        serial_forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped, base_env={}, retry_sleep=lambda _: None)
        serial_forge.self_hydrated_prs = True  # type: ignore[attr-defined]

        r1_refs: list[str] = []
        for idx in range(4):
            iss = forge.create_issue("g/r1", f"GL-R1-{idx}", "b", "alice", labels=["loop"])
            forge.add_comment(iss["ref"], f"n1-{idx}", author="alice")
            r1_refs.append(iss["ref"])
        r2_iss = forge.create_issue("g/r2", "GL-R2-0", "b", "alice", labels=["loop"])
        forge.add_comment(r2_iss["ref"], "n2-0", author="alice")

        armed = True
        out_a: list[dict[str, Any]] = []
        out_b: list[dict[str, Any]] = []
        out_c: list[dict[str, Any]] = []

        ta = threading.Thread(target=lambda: out_a.extend(forge.list_loop_issues(["g/r1"], "alice", include_comments=True)))
        ta.start()
        self.assertTrue(four_in_flight.wait(timeout=3.0))
        tb = threading.Thread(target=lambda: out_b.extend(forge.list_loop_issues(["g/r2"], "alice", include_comments=True)))
        tc = threading.Thread(target=lambda: out_c.extend(serial_forge.list_loop_issues(["g/r2"], "alice", include_comments=True)))
        tb.start()
        tc.start()
        time.sleep(0.05)
        release.set()
        for t in (ta, tb, tc):
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())

        self.assertEqual([i["ref"] for i in out_a], r1_refs)
        self.assertEqual([i["ref"] for i in out_b], [r2_iss["ref"]])
        self.assertEqual([i["ref"] for i in out_c], [r2_iss["ref"]])
        self.assertEqual(out_b[0]["comments"][0]["body"], "n2-0")
        self.assertEqual(out_c[0]["comments"][0]["body"], "n2-0")
        self.assertEqual(peak, 4)

    def test_r2_token_bound_writes_and_unpinned_merge_switch_protection(self) -> None:
        sha = "d" * 40
        base = "loop/g+r-1-main"

        # 1. create_pr & ensure_baseline_branch bind verified Alice token when GET user 503 backoff switches to Bob
        for op in ("create_pr", "ensure_baseline_branch"):
            with self.subTest(write_op=op):
                server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
                orig_runner = server.runner
                alice_token = "glpat-pinned-test-token-alice"
                write_tokens_seen: list[str] = []
                forge_holder: list[GitLabForge] = []
                user_get_hits = 0
                armed = False

                def on_sleep(_: float) -> None:
                    server.auth_user = "bob"
                    forge_holder[0].refresh()

                def wrapped(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    nonlocal user_get_hits
                    if cmd[:2] == ["glab", "api"]:
                        _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if m == "GET" and ep == "projects/g%2Fr":
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                            )
                        if m == "GET" and ep == "projects/g%2Fr/repository/branches/main":
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"name": "main", "commit": {"id": sha}}), stderr=b""
                            )
                        if m == "GET" and ep.startswith("projects/g%2Fr/repository/branches/loop%2F"):
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Branch Not Found"}), stderr=b""
                            )
                        if armed and m == "GET" and ep == "user":
                            user_get_hits += 1
                            if user_get_hits == 1:
                                return subprocess.CompletedProcess(
                                    list(cmd), 1, stdout=_http_bytes("HTTP/1.1 503 Service Unavailable", {"message": "retry"}), stderr=b""
                                )
                            env = kwargs.get("env") or {}
                            uname = "alice" if env.get("GITLAB_TOKEN") == alice_token else server.auth_user
                            return subprocess.CompletedProcess(
                                list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", server._user_obj(uname)), stderr=b""
                            )
                        if armed and m == "POST":
                            env = kwargs.get("env") or {}
                            write_tokens_seen.append(str(env.get("GITLAB_TOKEN") or ""))
                            if ep == "projects/g%2Fr/repository/branches":
                                return subprocess.CompletedProcess(
                                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 201 Created", {"name": base, "commit": {"id": sha}}), stderr=b""
                                )
                    return orig_runner(cmd, **kwargs)

                forge = GitLabForge(host="gitlab.example.com", owner="alice", runner=wrapped, base_env={}, retry_sleep=on_sleep)
                forge_holder.append(forge)
                forge._auth_user = None
                armed = True
                if op == "create_pr":
                    forge.create_pr("g/r", head_branch="loopwork/g+r-1-3.1-r1", base_branch=base, title="MR", body="Loop: g/r#1")
                else:
                    self.assertTrue(forge.ensure_baseline_branch("g/r", base))
                self.assertEqual(write_tokens_seen, [alice_token])

        # 2. Unpinned merge_pr & merge_mainline_pr (explicit resolve_token=False & discovery-failed) block pre-snapshot switch
        for unpinned_kind in ("explicit_unpinned", "discovery_failed"):
            for mode in ("merge_pr", "merge_mainline_pr"):
                with self.subTest(unpinned_kind=unpinned_kind, mode=mode):
                    server = _OfflineGitLabServer(host="gitlab.example.com", scheme="https", auth_user="alice")
                    orig_runner = server.runner
                    fail_token_lookup = unpinned_kind == "discovery_failed"

                    def wrapped_unp(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                        if fail_token_lookup and cmd[:4] == ["glab", "config", "get", "token"]:
                            return subprocess.CompletedProcess(list(cmd), 1, stdout=b"", stderr=b"no token")
                        if cmd[:2] == ["glab", "api"]:
                            _, m, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                            if m == "GET" and ep == "projects/g%2Fr":
                                return subprocess.CompletedProcess(
                                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b""
                                )
                        return orig_runner(cmd, **kwargs)

                    forge = GitLabForge(
                        host="gitlab.example.com",
                        owner="alice",
                        pinned_token=None,
                        resolve_token=(unpinned_kind == "discovery_failed"),
                        runner=wrapped_unp,
                        base_env={},
                        retry_sleep=lambda _: None,
                    )
                    self.assertIsNone(forge._client.pinned_token)
                    iss = forge.create_issue("g/r", f"Unp-{mode}", "b", "alice", labels=["loop"])
                    mr_id = server.seed_mr(
                        "g/r",
                        number=82,
                        head=sha,
                        head_branch=base if mode == "merge_mainline_pr" else "loopwork/g+r-1-3.1-r1",
                        base_branch="main" if mode == "merge_mainline_pr" else base,
                        state="open",
                    )

                    orig_acquire = forge._acquire_verified_merge_put_token

                    def switch_then_acquire(active_token: list[str | None]) -> str | None:
                        server.auth_user = "bob"
                        forge.refresh()
                        return orig_acquire(active_token)

                    forge._acquire_verified_merge_put_token = switch_then_acquire  # type: ignore[method-assign]
                    with self.assertRaises(ForgeAuthError):
                        if mode == "merge_pr":
                            forge.merge_pr(iss["ref"], "3.1#1", repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch=base)
                        else:
                            forge.merge_mainline_pr(iss["ref"], repo="g/r", pr_id=mr_id, expected_head=sha, expected_base_branch="main")
                    self.assertEqual([c for c in server.calls if c["method"] == "PUT" and c["endpoint"].endswith("/merge")], [])


class TestGitLab126Compatibility(unittest.TestCase):
    """TE-1..TE-5 unit tests for self-hosted GitLab 12.6+ compatibility."""

    def test_te1_server_version_probe_parse_cache_and_fault_tolerance(self) -> None:
        valid_cases = (
            ({"version": "12.6.4"}, (12, 6)),
            ({"version": "12.6.4-ee"}, (12, 6)),
            ({"version": "14.0.12-jh"}, (14, 0)),
            ({"version": "16.2.1"}, (16, 2)),
        )
        for body, expected in valid_cases:
            with self.subTest(body=body):
                calls: list[str] = []

                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    calls.append(f"{method} {ep}")
                    if method == "GET" and ep == "version":
                        return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", body), stderr=b"")
                    raise AssertionError(f"unexpected {method} {ep}")

                forge = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner, base_env={})
                self.assertEqual(forge._get_server_version(), expected)
                self.assertEqual(forge._get_server_version(), expected)
                self.assertEqual(calls, ["GET version"])

        invalid_cases: tuple[tuple[str, int, bytes], ...] = (
            ("http_401", 1, _http_bytes("HTTP/1.1 401 Unauthorized", {"message": "401 Unauthorized"})),
            ("http_403", 1, _http_bytes("HTTP/1.1 403 Forbidden", {"message": "403 Forbidden"})),
            ("http_404", 1, _http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Not Found"})),
            ("missing_key", 0, _http_bytes("HTTP/1.1 200 OK", {"revision": "abc123"})),
            ("non_string_version", 0, _http_bytes("HTTP/1.1 200 OK", {"version": 126})),
            ("bad_version_str", 0, _http_bytes("HTTP/1.1 200 OK", {"version": "unknown-build"})),
            ("list_payload", 0, _http_bytes("HTTP/1.1 200 OK", ["12.6.4"])),
            ("malformed_json", 0, b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{not-json"),
        )
        for name, rc, raw_stdout in invalid_cases:
            with self.subTest(case=name):
                calls = []

                def err_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                    calls.append(f"{method} {ep}")
                    return subprocess.CompletedProcess(list(cmd), rc, stdout=raw_stdout, stderr=b"")

                forge = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=err_runner, base_env={})
                self.assertIsNone(forge._get_server_version())
                self.assertIsNone(forge._get_server_version())
                self.assertEqual(calls, ["GET version"])

    def test_te2_update_issue_label_version_downgrade_and_400_fallback_cache(self) -> None:
        # 1) GitLab 12.6.4 sends full `labels` preserving all non-loop labels and omits add_labels/remove_labels
        put_payloads_126: list[dict[str, Any]] = []
        version_hits_126 = 0
        current_labels_126 = ["loop", "bug", "priority::high"]

        def runner_126(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal version_hits_126, current_labels_126
            _, method, ep, _, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
            if method == "GET" and ep == "version":
                version_hits_126 += 1
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"version": "12.6.4"}), stderr=b"")
            if method == "GET" and ep == "projects/g%2Fr/issues/1":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": list(current_labels_126)}), stderr=b""
                )
            if method == "PUT" and ep == "projects/g%2Fr/issues/1":
                assert isinstance(payload, dict)
                put_payloads_126.append(dict(payload))
                current_labels_126 = [x for x in str(payload.get("labels") or "").split(",") if x]
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": list(current_labels_126)}), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        forge_126 = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_126, base_env={})
        updated_126 = forge_126.update_issue("g/r#1", labels=["loop", "loop:阶段交付"])
        self.assertEqual(version_hits_126, 1)
        self.assertEqual(len(put_payloads_126), 1)
        self.assertEqual(put_payloads_126[0], {"labels": "bug,loop,loop:阶段交付,priority::high"})
        self.assertNotIn("add_labels", put_payloads_126[0])
        self.assertNotIn("remove_labels", put_payloads_126[0])
        self.assertEqual(updated_126["labels"], ["bug", "loop", "loop:阶段交付", "priority::high"])

        # Non-ASCII, spaces, and colons in non-loop labels are preserved while old loop:* labels are removed
        current_labels_126 = ["loop", "loop:阶段交付", "客户 需求:高优", "priority::high"]
        updated_126_2 = forge_126.update_issue("g/r#1", labels=["loop", "loop:已结束"])
        self.assertEqual(version_hits_126, 1)
        self.assertEqual(put_payloads_126[1], {"labels": "loop,loop:已结束,priority::high,客户 需求:高优"})
        self.assertEqual(updated_126_2["labels"], ["loop", "loop:已结束", "priority::high", "客户 需求:高优"])

        # 2) GitLab 14.0.12 uses incremental add_labels and does not send full labels
        put_payloads_14: list[dict[str, Any]] = []

        def runner_14(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
            if method == "GET" and ep == "version":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"version": "14.0.12"}), stderr=b"")
            if method == "GET" and ep == "projects/g%2Fr/issues/1":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": ["loop", "bug", "priority::high"]}), stderr=b""
                )
            if method == "PUT" and ep == "projects/g%2Fr/issues/1":
                assert isinstance(payload, dict)
                put_payloads_14.append(dict(payload))
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": ["bug", "loop", "loop:阶段交付", "priority::high"]}), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        forge_14 = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_14, base_env={})
        forge_14.update_issue("g/r#1", labels=["loop", "loop:阶段交付"])
        self.assertEqual(put_payloads_14, [{"add_labels": "loop:阶段交付"}])
        self.assertNotIn("labels", put_payloads_14[0])

        # 3) Unknown version (/version 404) encountering HTTP 400 on pure add_labels auto-downgrades once and caches
        put_payloads_unk: list[dict[str, Any]] = []
        version_hits_unk = 0
        current_labels_unk = ["loop", "bug", "priority::high"]

        def runner_unk(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal version_hits_unk, current_labels_unk
            _, method, ep, _, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
            if method == "GET" and ep == "version":
                version_hits_unk += 1
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404 Not Found"}), stderr=b"")
            if method == "GET" and ep == "projects/g%2Fr/issues/1":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": list(current_labels_unk)}), stderr=b""
                )
            if method == "PUT" and ep == "projects/g%2Fr/issues/1":
                assert isinstance(payload, dict)
                put_payloads_unk.append(dict(payload))
                if "add_labels" in payload or "remove_labels" in payload:
                    return subprocess.CompletedProcess(
                        list(cmd), 1, stdout=_http_bytes("HTTP/1.1 400 Bad Request", {
                            "error": "labels is missing, at least one parameter must be provided",
                        }), stderr=b""
                    )
                current_labels_unk = [x for x in str(payload.get("labels") or "").split(",") if x]
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": list(current_labels_unk)}), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        forge_unk = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_unk, base_env={})
        first_res = forge_unk.update_issue("g/r#1", labels=["loop", "loop:阶段交付"])
        self.assertEqual(version_hits_unk, 1)
        self.assertEqual(put_payloads_unk, [
            {"add_labels": "loop:阶段交付"},
            {"labels": "bug,loop,loop:阶段交付,priority::high"},
        ])
        self.assertEqual(first_res["labels"], ["bug", "loop", "loop:阶段交付", "priority::high"])

        # Second label update directly uses full `labels` with zero extra HTTP 400 or /version calls
        second_res = forge_unk.update_issue("g/r#1", labels=["loop", "loop:待复盘"])
        self.assertEqual(version_hits_unk, 1)
        self.assertEqual(len(put_payloads_unk), 3)
        self.assertEqual(put_payloads_unk[2], {"labels": "bug,loop,loop:待复盘,priority::high"})
        self.assertEqual(second_res["labels"], ["bug", "loop", "loop:待复盘", "priority::high"])

        # 4) Negative guard: mixed non-label PUT with unknown version + HTTP 400 does NOT blindly retry
        mixed_puts = 0

        def runner_mixed_400(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal mixed_puts
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if method == "GET" and ep == "user":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
            if method == "GET" and ep == "version":
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404"}), stderr=b"")
            if method == "GET" and ep == "projects/g%2Fr/issues/1":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"iid": 1, "title": "t", "state": "opened", "labels": ["loop"]}), stderr=b""
                )
            if method == "PUT" and ep == "projects/g%2Fr/issues/1":
                mixed_puts += 1
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 400 Bad Request", {"error": "bad description"}), stderr=b"")
            raise AssertionError(f"unexpected {method} {ep}")

        forge_mixed = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_mixed_400, base_env={})
        with self.assertRaises(ForgeError) as cm:
            forge_mixed.update_issue("g/r#1", body="new body", labels=["loop", "loop:阶段交付"])
        self.assertEqual(cm.exception.code, "http_400")
        self.assertEqual(mixed_puts, 1)

    def test_te3_baseline_integrity_two_level_fallback_anti_spoofing_and_fail_closed(self) -> None:
        repo = "group/repo"
        enc = "group%2Frepo"
        baseline = "loop/group+repo-329-main"
        enc_base = "loop%2Fgroup%2Brepo-329-main"
        anchor = "a" * 40
        commit1 = "b" * 40
        commit2 = "c" * 40

        def _mr(iid: int, **overrides: Any) -> dict[str, Any]:
            base_mr: dict[str, Any] = {
                "iid": iid,
                "project_id": 77,
                "source_project_id": 77,
                "target_project_id": 77,
                "state": "merged",
                "target_branch": baseline,
                "source_branch": f"loopwork/stage-{iid}",
                "sha": "e" * 40,
                "merge_commit_sha": commit1,
                "squash_commit_sha": None,
            }
            base_mr.update(overrides)
            return base_mr

        # 1) Level 1: commits/{sha}/merge_requests returns [], known_merged_prs hits same-project merged MR + E2E evaluate_issue_baseline_integrity
        calls_l1: list[str] = []

        def runner_l1(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            calls_l1.append(f"{method} {ep}")
            if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_base}":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                    "commits": [{"id": commit1}], "compare_timeout": False, "truncated": False, "compare_same_ref": False,
                }), stderr=b"")
            if ep == f"projects/{enc}/repository/compare?from={enc_base}&to={anchor}":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                    "commits": [], "compare_timeout": False, "truncated": False,
                }), stderr=b"")
            if ep == f"projects/{enc}/repository/commits/{commit1}/merge_requests?per_page=100":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if ep == f"projects/{enc}/merge_requests/21":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", _mr(21, merge_commit_sha=commit1.upper())), stderr=b"")
            raise AssertionError(f"unexpected {method} {ep}")

        gl_l1 = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_l1, base_env={}, retry_sleep=lambda _: None)
        res_l1 = gl_l1.inspect_baseline_integrity(
            repo, baseline, anchor_sha=anchor, known_merged_prs=(f"{repo}!21", "other/repo!99", f"{repo}#21"),
        )
        self.assertEqual(res_l1["status"], "ok", res_l1)
        self.assertEqual(res_l1["pr_commits_verified"], [commit1])
        self.assertEqual(calls_l1.count(f"GET projects/{enc}/merge_requests/21"), 1)
        self.assertFalse(any("state=merged" in c for c in calls_l1))

        # End-to-end evaluate_issue_baseline_integrity via GitLabForge
        calls_l1.clear()
        intake_body = (
            "需求\n\n"
            '<!-- loop:record {"v":1,"kind":"intake","key":"intake","by":"搭档","stage":"",'
            f'"refs":[],"source":"用户","repos":["{repo}"],"at":"2026-12-23T00:00:00Z"}} -->'
        )
        issue_e2e = {
            "repo": repo,
            "number": 329,
            "ref": f"{repo}#329",
            "title": "GitLab 12.6 fallback E2E",
            "body": "",
            "state": "open",
            "labels": ["loop"],
            "assignees": ["alice"],
            "baseline_branch": baseline,
            "baseline_anchors": {repo: anchor},
            "comments": [{"id": 1, "author": "alice", "body": intake_body, "created_at": "2026-12-23T00:00:00Z"}],
            "merged_prs": {
                "3.1#1": {"repo": repo, "pr": f"{repo}!21", "head": commit1, "landed_sha": commit1},
            },
            "prs": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            bl_st, bl_mm = evaluate_issue_baseline_integrity(
                issue_e2e, fold_issue(issue_e2e, "alice"), forge=gl_l1, fallback_dir=Path(tmp)
            )
        self.assertEqual((bl_st, bl_mm), ("pass", []))
        self.assertEqual(calls_l1.count(f"GET projects/{enc}/merge_requests/21"), 1)

        # 2) Level 2: without known_merged_prs (or known MR 404), paginated state=merged&target_branch lookup caches across multiple commits
        list_calls = 0

        def runner_l2(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal list_calls
            _, method, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
            if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_base}":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                    "commits": [{"id": commit1}, {"id": commit2}], "compare_timeout": False, "truncated": False, "compare_same_ref": False,
                }), stderr=b"")
            if ep == f"projects/{enc}/repository/compare?from={enc_base}&to={anchor}":
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                    "commits": [], "compare_timeout": False, "truncated": False,
                }), stderr=b"")
            if ep in {
                f"projects/{enc}/repository/commits/{commit1}/merge_requests?per_page=100",
                f"projects/{enc}/repository/commits/{commit2}/merge_requests?per_page=100",
            }:
                return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
            if ep == f"projects/{enc}/merge_requests/404":
                return subprocess.CompletedProcess(list(cmd), 1, stdout=_http_bytes("HTTP/1.1 404 Not Found", {"message": "404"}), stderr=b"")
            if ep == f"projects/{enc}/merge_requests?state=merged&target_branch={enc_base}&per_page=100":
                list_calls += 1
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes(
                        "HTTP/1.1 200 OK",
                        [_mr(31, merge_commit_sha=commit1)],
                        headers={"X-Next-Page": "2"},
                    ), stderr=b""
                )
            if ep == f"projects/{enc}/merge_requests?state=merged&target_branch={enc_base}&per_page=100&page=2":
                list_calls += 1
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=_http_bytes(
                        "HTTP/1.1 200 OK",
                        [_mr(32, merge_commit_sha=None, squash_commit_sha=commit2)],
                        headers={"X-Next-Page": ""},
                    ), stderr=b""
                )
            raise AssertionError(f"unexpected {method} {ep}")

        gl_l2 = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_l2, base_env={}, retry_sleep=lambda _: None)
        res_l2 = gl_l2.inspect_baseline_integrity(repo, baseline, anchor_sha=anchor, known_merged_prs=("!404",))
        self.assertEqual(res_l2["status"], "ok", res_l2)
        self.assertEqual(res_l2["pr_commits_verified"], [commit1, commit2])
        self.assertEqual(list_calls, 2)  # Fetched page 1 + page 2 strictly once across both commits

        # 3) Strict anti-spoofing / anti-fork rejections -> ALL return mismatch
        reject_cases: tuple[tuple[str, list[dict[str, Any]]], ...] = (
            ("cross_fork", [_mr(50, source_project_id=999, target_project_id=77)]),
            ("deleted_fork_null_source_pid", [_mr(51, source_project_id=None, target_project_id=77)]),
            ("explicit_is_fork_flag", [_mr(52, is_fork=True)]),
            ("explicit_same_repo_false", [_mr(53, same_repo=False)]),
            ("mismatched_project_id", [_mr(54, project_id=88)]),
            ("wrong_target_branch", [_mr(55, target_branch="main")]),
            ("unmerged_opened", [_mr(56, state="opened")]),
            ("closed_not_merged", [_mr(57, state="closed")]),
            ("short_sha", [_mr(58, merge_commit_sha=commit1[:12])]),
            ("non_hex_sha", [_mr(59, merge_commit_sha="z" * 40)]),
            ("mismatched_40_sha", [_mr(60, merge_commit_sha="f" * 40)]),
            ("empty_merge_and_squash_sha_even_if_head_matches", [_mr(61, sha=commit1, merge_commit_sha=None, squash_commit_sha=None)]),
            ("private_push_no_mr", []),
        )
        for case_name, bad_mrs in reject_cases:
            for via_known in (True, False):
                with self.subTest(case=case_name, via_known=via_known):
                    def runner_bad(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                        _, _, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_base}":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "commits": [{"id": commit1, "parent_ids": [anchor]}],
                                "compare_timeout": False, "truncated": False, "compare_same_ref": False,
                            }), stderr=b"")
                        if ep == f"projects/{enc}/repository/compare?from={enc_base}&to={anchor}":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "commits": [], "compare_timeout": False, "truncated": False,
                            }), stderr=b"")
                        if ep == f"projects/{enc}/repository/commits/{commit1}/merge_requests?per_page=100":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                        if via_known and bad_mrs and ep == f"projects/{enc}/merge_requests/{bad_mrs[0]['iid']}":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", bad_mrs[0]), stderr=b"")
                        if ep == f"projects/{enc}/merge_requests?state=merged&target_branch={enc_base}&per_page=100":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", [] if via_known else bad_mrs), stderr=b"")
                        raise AssertionError(f"unexpected {ep}")

                    gl_bad = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_bad, base_env={}, retry_sleep=lambda _: None)
                    known_arg = (f"{repo}!{bad_mrs[0]['iid']}",) if (via_known and bad_mrs) else ()
                    res_bad = gl_bad.inspect_baseline_integrity(repo, baseline, anchor_sha=anchor, known_merged_prs=known_arg)
                    self.assertEqual(res_bad["status"], "mismatch", f"{case_name} (via_known={via_known}): {res_bad}")
                    self.assertEqual(res_bad["pr_commits_verified"], [])
                    self.assertEqual([u["sha"] for u in res_bad["unlinked_commits"]], [commit1])

        # 4) Strict non-404 fail-closed on single known MR lookup and merged MR list lookup (502 / 429)
        for fail_target in ("known_mr", "list_mrs"):
            for status_code, status_text in ((502, "502 Bad Gateway"), (429, "429 Too Many Requests")):
                with self.subTest(fail_target=fail_target, status_code=status_code):
                    def runner_err(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                        _, _, ep, _, _ = _parse_glab_cmd(cmd, kwargs.get("input"))
                        if ep == f"projects/{enc}/repository/compare?from={anchor}&to={enc_base}":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "commits": [{"id": commit1, "parent_ids": [anchor]}],
                                "compare_timeout": False, "truncated": False, "compare_same_ref": False,
                            }), stderr=b"")
                        if ep == f"projects/{enc}/repository/compare?from={enc_base}&to={anchor}":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                                "commits": [], "compare_timeout": False, "truncated": False,
                            }), stderr=b"")
                        if ep == f"projects/{enc}/repository/commits/{commit1}/merge_requests?per_page=100":
                            return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                        if fail_target == "known_mr" and ep == f"projects/{enc}/merge_requests/21":
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_http_bytes(f"HTTP/1.1 {status_text}", {"message": status_text}), stderr=b""
                            )
                        if fail_target == "list_mrs" and ep == f"projects/{enc}/merge_requests?state=merged&target_branch={enc_base}&per_page=100":
                            return subprocess.CompletedProcess(
                                list(cmd), 1, stdout=_http_bytes(f"HTTP/1.1 {status_text}", {"message": status_text}), stderr=b""
                            )
                        raise AssertionError(f"unexpected {ep}")

                    gl_err = GitLabForge(host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner_err, base_env={}, retry_sleep=lambda _: None)
                    known_arg = (f"{repo}!21",) if fail_target == "known_mr" else ()
                    res_err = gl_err.inspect_baseline_integrity(repo, baseline, anchor_sha=anchor, known_merged_prs=known_arg)
                    self.assertEqual(res_err["status"], "unavailable", res_err)
                    self.assertIn(str(status_code), res_err["error"])

    def test_te4_te5_squash_landed_sha_fallback_and_version_aware_merge_body(self) -> None:
        head_sha = "1" * 40
        sq_sha = "2" * 40
        mg_sha = "3" * 40
        base = "loop/g+r-1-main"

        def _make_merge_forge(
            *,
            version_resp: tuple[int, bytes],
            merge_put_resp: tuple[int, bytes],
            recorded_puts: list[dict[str, Any]],
            mode: str,
        ) -> tuple[GitLabForge, str, str]:
            def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                _, method, ep, _, payload = _parse_glab_cmd(cmd, kwargs.get("input"))
                if method == "GET" and ep == "user":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 1, "username": "alice"}), stderr=b"")
                if method == "GET" and ep == "version":
                    return subprocess.CompletedProcess(list(cmd), version_resp[0], stdout=version_resp[1], stderr=b"")
                if method == "GET" and ep == "projects/g%2Fr":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {"id": 500, "default_branch": "main"}), stderr=b"")
                if method == "GET" and ep == "projects/g%2Fr/issues/1":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 1, "title": "t", "description": "", "state": "opened", "labels": ["loop"],
                        "assignees": [{"id": 1, "username": "alice"}],
                    }), stderr=b"")
                if method == "GET" and ep.startswith("projects/g%2Fr/issues/1/notes"):
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", []), stderr=b"")
                if method == "GET" and ep.split("?", 1)[0] == "projects/g%2Fr/merge_requests/11":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout=_http_bytes("HTTP/1.1 200 OK", {
                        "iid": 11,
                        "project_id": 500,
                        "source_project_id": 500,
                        "target_project_id": 500,
                        "title": "Stage MR",
                        "description": "",
                        "state": "opened",
                        "sha": head_sha,
                        "source_branch": base if mode == "merge_mainline_pr" else "loopwork/g+r-1-3.1-r1",
                        "target_branch": "main" if mode == "merge_mainline_pr" else base,
                        "has_conflicts": False,
                        "draft": False,
                        "work_in_progress": False,
                        "merge_when_pipeline_succeeds": False,
                        "merge_status": "can_be_merged",
                        "diverged_commits_count": 0,
                    }), stderr=b"")
                if method == "PUT" and ep == "projects/g%2Fr/merge_requests/11/merge":
                    assert isinstance(payload, dict)
                    recorded_puts.append(dict(payload))
                    return subprocess.CompletedProcess(list(cmd), merge_put_resp[0], stdout=merge_put_resp[1], stderr=b"")
                raise AssertionError(f"unexpected {method} {ep}")

            fg = GitLabForge(
                host="gitlab.example.local", owner="alice", pinned_token="tok", runner=runner, base_env={}, retry_sleep=lambda _: None
            )
            return fg, "g/r#1", "g/r!11"

        # TE-4: squash=True with squash_commit_sha=None falls back to 40-char merge_commit_sha; prefers squash_commit_sha when present
        squash_cases = (
            ("fallback_merge_commit_sha", None, mg_sha, mg_sha),
            ("prefer_squash_commit_sha", sq_sha, mg_sha, sq_sha),
            ("both_empty", None, None, ""),
            ("malformed_non_empty_squash_sha_fail_closed", "short123", mg_sha, ""),
        )
        for mode in ("merge_pr", "merge_mainline_pr"):
            for cname, raw_sq, raw_mg, exp_landed in squash_cases:
                with self.subTest(te="TE-4", mode=mode, case=cname):
                    puts: list[dict[str, Any]] = []
                    merge_resp = _http_bytes("HTTP/1.1 200 OK", {
                        "iid": 11,
                        "state": "merged",
                        "sha": head_sha,
                        "target_branch": "main" if mode == "merge_mainline_pr" else base,
                        "squash": True,
                        "squash_commit_sha": raw_sq,
                        "merge_commit_sha": raw_mg,
                        "merged_at": "2026-12-23T10:00:00Z",
                    })
                    fg, iref, mrid = _make_merge_forge(
                        version_resp=(0, _http_bytes("HTTP/1.1 200 OK", {"version": "12.6.4"})),
                        merge_put_resp=(0, merge_resp),
                        recorded_puts=puts,
                        mode=mode,
                    )
                    if mode == "merge_pr":
                        res = fg.merge_pr(iref, "3.1#1", repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch=base, merge_method="squash")
                    else:
                        res = fg.merge_mainline_pr(iref, repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch="main", merge_method="squash")
                    self.assertTrue(res.merged)
                    self.assertEqual(res.landed_sha, exp_landed)
                    self.assertEqual(len(puts), 1)

        # TE-5: < 16.0 omits auto_merge; >= 16.0 and unknown keep auto_merge=False; strictly 1 PUT (zero write retry)
        version_cases = (
            ("12.6.4", (0, _http_bytes("HTTP/1.1 200 OK", {"version": "12.6.4"})), False),
            ("14.0.12", (0, _http_bytes("HTTP/1.1 200 OK", {"version": "14.0.12"})), False),
            ("16.3.0", (0, _http_bytes("HTTP/1.1 200 OK", {"version": "16.3.0"})), True),
            ("unknown_404", (1, _http_bytes("HTTP/1.1 404 Not Found", {"message": "404"})), True),
        )
        for mode in ("merge_pr", "merge_mainline_pr"):
            for vname, vresp, expect_auto_merge in version_cases:
                for mmethod in (None, "squash", "merge"):
                    with self.subTest(te="TE-5", mode=mode, version=vname, merge_method=mmethod):
                        puts = []
                        merge_resp = _http_bytes("HTTP/1.1 200 OK", {
                            "iid": 11,
                            "state": "merged",
                            "sha": head_sha,
                            "target_branch": "main" if mode == "merge_mainline_pr" else base,
                            "squash": mmethod == "squash",
                            "squash_commit_sha": None,
                            "merge_commit_sha": mg_sha,
                            "merged_at": "2026-12-23T10:00:00Z",
                        })
                        fg, iref, mrid = _make_merge_forge(
                            version_resp=vresp,
                            merge_put_resp=(0, merge_resp),
                            recorded_puts=puts,
                            mode=mode,
                        )
                        if mode == "merge_pr":
                            res = fg.merge_pr(iref, "3.1#1", repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch=base, merge_method=mmethod)
                        else:
                            res = fg.merge_mainline_pr(iref, repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch="main", merge_method=mmethod)
                        self.assertTrue(res.merged)
                        self.assertEqual(len(puts), 1)
                        sent_body = puts[0]
                        self.assertEqual(sent_body["sha"], head_sha)
                        self.assertIs(sent_body["merge_when_pipeline_succeeds"], False)
                        if expect_auto_merge:
                            self.assertIn("auto_merge", sent_body)
                            self.assertIs(sent_body["auto_merge"], False)
                        else:
                            self.assertNotIn("auto_merge", sent_body)
                        if mmethod == "squash":
                            self.assertIs(sent_body.get("squash"), True)
                        elif mmethod == "merge":
                            self.assertIs(sent_body.get("squash"), False)
                        else:
                            self.assertNotIn("squash", sent_body)

        # TE-5 zero write retry on HTTP 400/406 rejection (unknown version never retries PUT without auto_merge)
        for mode in ("merge_pr", "merge_mainline_pr"):
            with self.subTest(te="TE-5-no-retry", mode=mode):
                puts = []
                fg, iref, mrid = _make_merge_forge(
                    version_resp=(1, _http_bytes("HTTP/1.1 404 Not Found", {"message": "404"})),
                    merge_put_resp=(1, _http_bytes("HTTP/1.1 400 Bad Request", {"error": "auto_merge is invalid"})),
                    recorded_puts=puts,
                    mode=mode,
                )
                with self.assertRaises(ForgeError) as cm:
                    if mode == "merge_pr":
                        fg.merge_pr(iref, "3.1#1", repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch=base)
                    else:
                        fg.merge_mainline_pr(iref, repo="g/r", pr_id=mrid, expected_head=head_sha, expected_base_branch="main")
                self.assertEqual(cm.exception.code, "http_400")
                self.assertEqual(len(puts), 1)


def _ct_sha(label: str) -> str:
    return hashlib.sha1(label.encode("utf-8")).hexdigest()


def _ct_http_resp(
    cmd: list[str],
    status: int,
    body: Any,
    *,
    headers: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    reason = "OK" if 200 <= status < 300 else "ERR"
    lines = [f"HTTP/1.1 {status} {reason}", "Content-Type: application/json"]
    for k, v in (headers or {}).items():
        lines.append(f"{k}: {v}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + json.dumps(body, ensure_ascii=False).encode("utf-8")
    return subprocess.CompletedProcess(cmd, 0 if 200 <= status < 300 else 1, stdout=raw, stderr=b"")


def _ct_blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\x00".encode("ascii") + content).hexdigest()


class _GitLabCompareTimeoutGraphMock:
    """In-memory GitLab commit DAG + REST v4 mock for compare_timeout pure commit-graph fallback tests."""

    REPO = "org/group/service"
    ENC_REPO = quote(REPO, safe="")
    BASELINE = "loop/org+group+service-333-main"
    ENC_BASELINE = quote(BASELINE, safe="")

    def __init__(self, repo: str = REPO, default_branch: str = "main", project_id: int = 77) -> None:
        self.repo = repo
        self.enc = quote(repo, safe="")
        self.default_branch = default_branch
        self.project_id = project_id
        self.commits: dict[str, dict[str, Any]] = {}
        self.commit_order: list[str] = []
        self.trees: dict[str, dict[str, tuple[str, bytes]]] = {}
        self.branches: dict[str, str] = {}
        self.refs: dict[str, str] = {}
        self.commit_mrs: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[str] = []
        self.compare_overrides: dict[tuple[str, str, bool], tuple[int, Any]] = {}
        self.merge_base_overrides: dict[tuple[str, str], tuple[int, Any]] = {}
        self.branch_overrides: dict[str, tuple[int, Any]] = {}
        self.commit_overrides: dict[str, tuple[int, Any]] = {}
        self.commits_page_size: int = 100
        self.commits_list_override: Any = None
        self.omit_parent_ids_for: set[str] = set()
        self.bad_parent_ids_for: dict[str, Any] = {}

    def add_commit(
        self,
        sha: str,
        parents: list[str],
        tree: dict[str, str | tuple[str, bytes]] | None = None,
    ) -> str:
        norm_tree: dict[str, tuple[str, bytes]] = {}
        for p, v in (tree or {}).items():
            norm_tree[p] = v if isinstance(v, tuple) else ("100644", v.encode("utf-8"))
        self.commits[sha] = {"id": sha, "parents": list(parents)}
        self.commit_order.append(sha)
        self.trees[sha] = norm_tree
        return sha

    def set_branch(self, name: str, sha: str) -> None:
        self.branches[name] = sha

    def link_mr(self, sha: str, *, iid: int, target_branch: str = BASELINE) -> None:
        self.commit_mrs.setdefault(sha, []).append(
            {
                "iid": iid,
                "state": "merged",
                "target_branch": target_branch,
                "source_project_id": self.project_id,
                "target_project_id": self.project_id,
                "project_id": self.project_id,
                "merge_commit_sha": sha,
            }
        )

    def _resolve(self, ref: str) -> str | None:
        if ref in self.branches:
            return self.branches[ref]
        if ref in self.refs:
            return self.refs[ref]
        low = ref.lower()
        for s in self.commits:
            if s.lower() == low:
                return s
        return None

    def _ancestors_ordered(self, start: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        queue = [start]
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur not in self.commits:
                continue
            seen.add(cur)
            out.append(cur)
            for p in self.commits[cur]["parents"]:
                if p not in seen:
                    queue.append(p)
        return out

    def _merge_base(self, a: str, b: str) -> str | None:
        common = set(self._ancestors_ordered(a)) & set(self._ancestors_ordered(b))
        if not common:
            return None
        strict: set[str] = set()
        for c in common:
            strict.update(set(self._ancestors_ordered(c)) - {c})
        lcas = [c for c in common if c not in strict]
        return lcas[0] if len(lcas) == 1 else None

    def _commit_payload(self, sha: str) -> dict[str, Any]:
        if sha in self.omit_parent_ids_for:
            return {"id": sha}
        if sha in self.bad_parent_ids_for:
            return {"id": sha, "parent_ids": self.bad_parent_ids_for[sha]}
        return {"id": sha, "parent_ids": list(self.commits[sha]["parents"])}

    def _diff_entries(self, base_sha: str, head_sha: str) -> list[dict[str, Any]]:
        tb = self.trees.get(base_sha, {})
        th = self.trees.get(head_sha, {})
        diffs: list[dict[str, Any]] = []
        for path in sorted(set(tb) | set(th)):
            eb = tb.get(path)
            eh = th.get(path)
            if eb is None and eh is not None:
                diffs.append(
                    {"old_path": path, "new_path": path, "a_mode": "0", "b_mode": eh[0], "new_file": True, "deleted_file": False, "renamed_file": False}
                )
            elif eb is not None and eh is None:
                diffs.append(
                    {"old_path": path, "new_path": path, "a_mode": eb[0], "b_mode": "0", "new_file": False, "deleted_file": True, "renamed_file": False}
                )
            elif eb != eh:
                diffs.append(
                    {"old_path": path, "new_path": path, "a_mode": eb[0], "b_mode": eh[0], "new_file": False, "deleted_file": False, "renamed_file": False}
                )
        return diffs

    def make_forge(self) -> GitLabForge:
        return GitLabForge(
            host="gitlab.example.local",
            owner="alice",
            pinned_token="tok",
            runner=self.runner(),
            base_env={},
            retry_sleep=lambda _: None,
        )

    def runner(self):
        prefix = f"projects/{self.enc}"

        def _run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            self.calls.append(ep)
            if ep == prefix:
                return _ct_http_resp(cmd, 200, {"id": self.project_id, "default_branch": self.default_branch})

            if ep.startswith(f"{prefix}/repository/branches/"):
                br = unquote(ep[len(f"{prefix}/repository/branches/") :])
                if br in self.branch_overrides:
                    st, body = self.branch_overrides[br]
                    return _ct_http_resp(cmd, st, body)
                if br in self.branches:
                    return _ct_http_resp(cmd, 200, {"name": br, "commit": {"id": self.branches[br]}})
                return _ct_http_resp(cmd, 404, {"message": "404 Branch Not Found"})

            if ep.startswith(f"{prefix}/repository/merge_base?"):
                qs = parse_qs(ep.split("?", 1)[1])
                refs = qs.get("refs[]") or []
                if len(refs) == 2:
                    r1, r2 = refs[0], refs[1]
                    if (r1, r2) in self.merge_base_overrides:
                        st, body = self.merge_base_overrides[(r1, r2)]
                        return _ct_http_resp(cmd, st, body)
                    if (r2, r1) in self.merge_base_overrides:
                        st, body = self.merge_base_overrides[(r2, r1)]
                        return _ct_http_resp(cmd, st, body)
                    a = self._resolve(r1)
                    b = self._resolve(r2)
                    if a and b:
                        mb = self._merge_base(a, b)
                        if mb:
                            return _ct_http_resp(cmd, 200, {"id": mb})
                return _ct_http_resp(cmd, 404, {"message": "404 Merge Base Not Found"})

            if ep.startswith(f"{prefix}/repository/compare?"):
                qs = parse_qs(ep.split("?", 1)[1])
                from_ref = (qs.get("from") or [""])[0]
                to_ref = (qs.get("to") or [""])[0]
                straight = (qs.get("straight") or ["false"])[0].lower() == "true"
                if (from_ref, to_ref, straight) in self.compare_overrides:
                    st, body = self.compare_overrides[(from_ref, to_ref, straight)]
                    return _ct_http_resp(cmd, st, body)
                left = self._resolve(from_ref)
                right = self._resolve(to_ref)
                if left and right and (left, right, straight) in self.compare_overrides:
                    st, body = self.compare_overrides[(left, right, straight)]
                    return _ct_http_resp(cmd, st, body)
                if left is None or right is None:
                    return _ct_http_resp(cmd, 404, {"message": "404 Ref Not Found"})
                anc_l = set(self._ancestors_ordered(left))
                ord_r = self._ancestors_ordered(right)
                ahead = [s for s in ord_r if s not in anc_l]
                diff_base = left if straight else (self._merge_base(left, right) or left)
                return _ct_http_resp(
                    cmd,
                    200,
                    {
                        "commit": self._commit_payload(right),
                        "commits": [self._commit_payload(s) for s in reversed(ahead)],
                        "diffs": self._diff_entries(diff_base, right),
                        "compare_timeout": False,
                        "compare_same_ref": left == right,
                        "truncated": False,
                        "overflow": False,
                    },
                )

            if ep.startswith(f"{prefix}/repository/commits?"):
                qs = parse_qs(ep.split("?", 1)[1])
                ref_name = (qs.get("ref_name") or [""])[0]
                page = int((qs.get("page") or ["1"])[0])
                if self.commits_list_override is not None:
                    return self.commits_list_override(cmd, ref_name, page)
                tip = self._resolve(ref_name)
                if tip is None:
                    return _ct_http_resp(cmd, 404, {"message": "404 Ref Not Found"})
                reachable = set(self._ancestors_ordered(tip))
                ordered = [s for s in reversed(self.commit_order) if s in reachable]
                ps = self.commits_page_size
                start = (page - 1) * ps
                chunk = ordered[start : start + ps]
                next_page = str(page + 1) if start + ps < len(ordered) else ""
                hdrs = {"X-Next-Page": next_page} if next_page else {}
                return _ct_http_resp(cmd, 200, [self._commit_payload(s) for s in chunk], headers=hdrs)

            if ep.startswith(f"{prefix}/repository/commits/") and ep.endswith("/merge_requests?per_page=100"):
                sha = unquote(ep[len(f"{prefix}/repository/commits/") : -len("/merge_requests?per_page=100")])
                return _ct_http_resp(cmd, 200, list(self.commit_mrs.get(sha, [])))

            if ep.startswith(f"{prefix}/repository/commits/"):
                ref = unquote(ep[len(f"{prefix}/repository/commits/") :])
                if ref in self.commit_overrides:
                    st, body = self.commit_overrides[ref]
                    return _ct_http_resp(cmd, st, body)
                resolved = self._resolve(ref)
                if resolved is not None:
                    return _ct_http_resp(cmd, 200, self._commit_payload(resolved))
                return _ct_http_resp(cmd, 404, {"message": "404 Commit Not Found"})

            if ep.startswith(f"{prefix}/repository/files/"):
                path_part, qs_part = ep[len(f"{prefix}/repository/files/") :].split("?", 1)
                fpath = unquote(path_part)
                ref = (parse_qs(qs_part).get("ref") or [""])[0]
                c_sha = self._resolve(ref)
                if c_sha is None:
                    return _ct_http_resp(cmd, 404, {"message": "404 Commit Not Found"})
                ent = self.trees.get(c_sha, {}).get(fpath)
                if ent is None:
                    return _ct_http_resp(cmd, 404, {"message": "404 File Not Found"})
                mode, content = ent
                return _ct_http_resp(
                    cmd,
                    200,
                    {
                        "file_path": fpath,
                        "encoding": "base64",
                        "content": base64.b64encode(content).decode("ascii"),
                        "blob_id": _ct_blob_sha(content),
                        "execute_filemode": mode == "100755",
                    },
                )

            if ep.startswith(f"{prefix}/merge_requests?"):
                return _ct_http_resp(cmd, 200, [])

            return _ct_http_resp(cmd, 404, {"message": f"Unmapped route: {ep}"})

        return _run


class TestGitLabCompareTimeoutCommitGraphFallback(unittest.TestCase):
    """Issue #333 TE-1..TE-4: GitLab compare_timeout pure commit-graph fallback & strict fail-closed bounds."""

    def test_te1_resolve_ref_to_sha40_and_merge_base_ancestry(self) -> None:
        mock_gl = _GitLabCompareTimeoutGraphMock()
        enc = mock_gl.ENC_REPO
        root = mock_gl.add_commit(_ct_sha("te1_root"), [])
        child = mock_gl.add_commit(_ct_sha("te1_child"), [root])
        sibling = mock_gl.add_commit(_ct_sha("te1_sibling"), [root])
        orphan = mock_gl.add_commit(_ct_sha("te1_orphan"), [])
        slash_br = "feature/team/sub-branch"
        mock_gl.set_branch(slash_br, child)
        mock_gl.refs["v1.2.3"] = root
        mock_gl.refs[root[:10]] = root

        mock_gl.branch_overrides["err/branch"] = (500, {"message": "internal error"})
        mock_gl.branch_overrides["bad/branch"] = (200, {"name": "bad/branch", "commit": {"id": "not-40-hex"}})
        mock_gl.branch_overrides["nonobj/branch"] = (200, ["unexpected-list"])
        mock_gl.commit_overrides["err-tag"] = (500, {"message": "internal error"})
        mock_gl.commit_overrides["bad-tag"] = (200, {"id": "1234abcd"})
        bad_sha = _ct_sha("te1_wrong_return")
        mock_gl.commit_overrides[bad_sha] = (200, {"id": root})
        malformed_sha = _ct_sha("te1_malformed")
        mock_gl.commit_overrides[malformed_sha] = (200, {"id": "short"})
        err_sha = _ct_sha("te1_err_sha")
        mock_gl.commit_overrides[err_sha] = (500, {"message": "boom"})

        client = mock_gl.make_forge()._client
        cache = _ProbeCompareCache()

        # 40-char SHA normalized + cached
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, root.upper(), cache=cache), ("ok", root))
        calls_before = len(mock_gl.calls)
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, root, cache=cache), ("ok", root))
        self.assertEqual(len(mock_gl.calls), calls_before)

        # Slash branch, tag, short SHA
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, slash_br, cache=cache), ("ok", child))
        self.assertIn(f"projects/{enc}/repository/branches/{quote(slash_br, safe='')}", mock_gl.calls)
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, "v1.2.3", cache=cache), ("ok", root))
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, root[:10], cache=cache), ("ok", root))

        # 404 missing vs 500/malformed error
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, "no/such/ref", cache=cache), ("missing", ""))
        self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, _ct_sha("missing"), cache=cache), ("missing", ""))
        for bad_ref in ("", "   ", "err/branch", "bad/branch", "nonobj/branch", "err-tag", "bad-tag", bad_sha, malformed_sha, err_sha):
            with self.subTest(bad_ref=bad_ref):
                self.assertEqual(_gitlab_resolve_ref_to_sha40(client, enc, bad_ref, cache=cache), ("error", ""))

        # Equal refs -> (True, True) without calling merge_base
        mock_gl.calls.clear()
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, child, slash_br), (True, True))
        self.assertFalse(any("merge_base" in c for c in mock_gl.calls))

        # Slash branch resolved to 40-char SHA BEFORE merge_base
        mock_gl.calls.clear()
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, root, slash_br), (True, True))
        mb_calls = [c for c in mock_gl.calls if "repository/merge_base" in c]
        self.assertEqual(mb_calls, [f"projects/{enc}/repository/merge_base?refs[]={root}&refs[]={child}"])

        # Non-ancestor, 404 no common ancestor, missing refs
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, sibling, slash_br), (False, True))
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, orphan, slash_br), (False, True))
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, _ct_sha("absent"), slash_br), (False, True))
        self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, root, "missing/branch"), (False, False))

        # 500 & malformed merge_base -> (False, False) fail-closed
        for status_code, body in (
            (500, {"message": "500"}),
            (200, {"id": "not-40-hex"}),
            (200, ["bad-list"]),
        ):
            mock_gl.merge_base_overrides[(root, child)] = (status_code, body)
            self.assertEqual(_gitlab_is_ancestor_via_merge_base(client, enc, root, child), (False, False))

    def test_te2_is_ancestor_and_remote_default_ancestor_timeout_fallback(self) -> None:
        mock_gl = _GitLabCompareTimeoutGraphMock()
        enc = mock_gl.ENC_REPO
        baseline = mock_gl.BASELINE
        root = mock_gl.add_commit(_ct_sha("te2_root"), [])
        base_tip = mock_gl.add_commit(_ct_sha("te2_base"), [root])
        main_new = mock_gl.add_commit(_ct_sha("te2_main"), [root])
        work_from_base = mock_gl.add_commit(_ct_sha("te2_work_base"), [base_tip])
        work_from_main = mock_gl.add_commit(_ct_sha("te2_work_main"), [main_new])
        mock_gl.set_branch("main", main_new)
        mock_gl.set_branch(baseline, base_tip)
        client = mock_gl.make_forge()._client
        cache = _ProbeCompareCache()

        # Non-timeout paths invoke zero merge_base calls
        mock_gl.calls.clear()
        self.assertEqual(_gitlab_is_ancestor(client, enc, root, baseline, cache=cache), (True, True, False))
        self.assertEqual(
            inspect_remote_default_ancestor(client, mock_gl.REPO, base_tip, baseline, gitlab=True),
            {"status": "absent", "ancestor_sha": "", "head_in_base": True},
        )
        self.assertFalse(any("merge_base" in c for c in mock_gl.calls))

        # _gitlab_is_ancestor compare_timeout=True fallback (slash branch & 40-char SHA + cache single-flight)
        mock_gl.compare_overrides[(baseline, root, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_gl.compare_overrides[(baseline, main_new, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_gl.compare_overrides[(base_tip, root, False)] = (200, {"commits": [], "compare_timeout": True})
        self.assertEqual(_gitlab_is_ancestor(client, enc, root, baseline, cache=cache), (True, True, False))
        self.assertEqual(_gitlab_is_ancestor(client, enc, main_new, baseline, cache=cache), (False, True, False))
        self.assertEqual(_gitlab_is_ancestor(client, enc, root, base_tip, cache=cache), (True, True, False))

        # inspect_remote_default_ancestor.in_base compare_timeout=True fallback
        mock_gl.compare_overrides[(baseline, base_tip, False)] = (200, {"commits": [], "compare_timeout": True})
        self.assertEqual(
            inspect_remote_default_ancestor(client, mock_gl.REPO, base_tip, baseline, gitlab=True),
            {"status": "absent", "ancestor_sha": "", "head_in_base": True},
        )
        mock_gl.compare_overrides[(baseline, work_from_base, False)] = (200, {"commits": [], "compare_timeout": True})
        self.assertEqual(
            inspect_remote_default_ancestor(client, mock_gl.REPO, work_from_base, baseline, gitlab=True),
            {"status": "absent", "ancestor_sha": ""},
        )
        mock_gl.compare_overrides[(baseline, work_from_main, False)] = (200, {"commits": [], "compare_timeout": True})
        self.assertEqual(
            inspect_remote_default_ancestor(client, mock_gl.REPO, work_from_main, baseline, gitlab=True),
            {"status": "confirmed", "ancestor_sha": main_new},
        )

        # overflow / truncated (alone or alongside compare_timeout=True) -> strict fail-closed without merge_base
        for extra in (
            {"overflow": True},
            {"truncated": True},
            {"compare_timeout": True, "overflow": True},
            {"compare_timeout": True, "truncated": True},
        ):
            with self.subTest(extra=extra):
                mock_gl.calls.clear()
                mock_gl.compare_overrides[(baseline, base_tip, False)] = (200, {"commits": [], **extra})
                self.assertEqual(_gitlab_is_ancestor(client, enc, base_tip, baseline), (False, False, True))
                self.assertEqual(
                    inspect_remote_default_ancestor(client, mock_gl.REPO, base_tip, baseline, gitlab=True),
                    {"status": "inconclusive", "ancestor_sha": ""},
                )
                self.assertFalse(any("merge_base" in c for c in mock_gl.calls))

        # compare_timeout=True + merge_base 500 -> fail-closed
        mock_gl.compare_overrides[(baseline, root, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_gl.compare_overrides[(baseline, work_from_base, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_gl.merge_base_overrides[(root, base_tip)] = (500, {"message": "500"})
        mock_gl.merge_base_overrides[(work_from_base, base_tip)] = (500, {"message": "500"})
        self.assertEqual(_gitlab_is_ancestor(client, enc, root, baseline), (False, False, True))
        self.assertEqual(
            inspect_remote_default_ancestor(client, mock_gl.REPO, work_from_base, baseline, gitlab=True),
            {"status": "inconclusive", "ancestor_sha": ""},
        )

    def test_te3_baseline_integrity_graph_traversal_pruning_divergence_and_fail_closed(self) -> None:
        baseline = _GitLabCompareTimeoutGraphMock.BASELINE
        enc = _GitLabCompareTimeoutGraphMock.ENC_REPO
        enc_bl = _GitLabCompareTimeoutGraphMock.ENC_BASELINE

        # 1) 2-commit linear chain: forward compare_timeout skips duplicate reverse compare; reverse-only timeout also passes
        mock_lin = _GitLabCompareTimeoutGraphMock()
        anchor = mock_lin.add_commit(_ct_sha("te3_anchor"), [])
        c1 = mock_lin.add_commit(_ct_sha("te3_c1"), [anchor])
        c2 = mock_lin.add_commit(_ct_sha("te3_c2"), [c1])
        mock_lin.set_branch(baseline, c2)
        mock_lin.link_mr(c1, iid=11)
        mock_lin.link_mr(c2, iid=12)
        mock_lin.compare_overrides[(anchor, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_lin.compare_overrides[(baseline, anchor, False)] = (500, {"message": "must skip duplicate reverse compare"})
        res_fwd = mock_lin.make_forge().inspect_baseline_integrity(mock_lin.REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_fwd["status"], "ok", res_fwd)
        self.assertEqual(res_fwd["pr_commits_verified"], [c1, c2])
        self.assertNotIn(f"projects/{enc}/repository/compare?from={enc_bl}&to={anchor}", mock_lin.calls)

        mock_lin.compare_overrides.clear()
        mock_lin.calls.clear()
        mock_lin.compare_overrides[(baseline, anchor, False)] = (200, {"commits": [], "compare_timeout": True})
        res_rev = mock_lin.make_forge().inspect_baseline_integrity(mock_lin.REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_rev["status"], "ok", res_rev)
        self.assertEqual(res_rev["pr_commits_verified"], [c1, c2])

        # 2A) Merge commit whose second parent IS an anchor ancestor -> safely pruned
        mock_m1 = _GitLabCompareTimeoutGraphMock()
        old_r = mock_m1.add_commit(_ct_sha("te3_old_r"), [])
        old_anc = mock_m1.add_commit(_ct_sha("te3_old_anc"), [old_r])
        anc_m1 = mock_m1.add_commit(_ct_sha("te3_anc_m1"), [old_anc])
        cm1 = mock_m1.add_commit(_ct_sha("te3_cm1"), [anc_m1])
        merge1 = mock_m1.add_commit(_ct_sha("te3_merge1"), [cm1, old_anc])
        mock_m1.set_branch(baseline, merge1)
        mock_m1.link_mr(cm1, iid=21)
        mock_m1.link_mr(merge1, iid=22)
        mock_m1.compare_overrides[(anc_m1, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_m1 = mock_m1.make_forge().inspect_baseline_integrity(mock_m1.REPO, baseline, anchor_sha=anc_m1)
        self.assertEqual(res_m1["status"], "ok", res_m1)
        self.assertEqual(res_m1["pr_commits_verified"], [cm1, merge1])

        # 2B) Merge commit whose second parent is NOT an anchor ancestor -> included for MR check while its older parent is pruned
        mock_m2 = _GitLabCompareTimeoutGraphMock()
        old_r2 = mock_m2.add_commit(_ct_sha("te3_old_r2"), [])
        old_anc2 = mock_m2.add_commit(_ct_sha("te3_old_anc2"), [old_r2])
        anc_m2 = mock_m2.add_commit(_ct_sha("te3_anc_m2"), [old_anc2])
        cm2 = mock_m2.add_commit(_ct_sha("te3_cm2"), [anc_m2])
        side2 = mock_m2.add_commit(_ct_sha("te3_side2"), [old_anc2])
        merge2 = mock_m2.add_commit(_ct_sha("te3_merge2"), [cm2, side2])
        mock_m2.set_branch(baseline, merge2)
        mock_m2.link_mr(cm2, iid=31)
        mock_m2.link_mr(merge2, iid=32)
        mock_m2.compare_overrides[(anc_m2, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_m2_miss = mock_m2.make_forge().inspect_baseline_integrity(mock_m2.REPO, baseline, anchor_sha=anc_m2)
        self.assertEqual(res_m2_miss["status"], "mismatch", res_m2_miss)
        self.assertEqual([u["sha"] for u in res_m2_miss["unlinked_commits"]], [side2])
        mock_m2.link_mr(side2, iid=33)
        res_m2_ok = mock_m2.make_forge().inspect_baseline_integrity(mock_m2.REPO, baseline, anchor_sha=anc_m2)
        self.assertEqual(res_m2_ok["status"], "ok", res_m2_ok)
        self.assertEqual(set(res_m2_ok["pr_commits_verified"]), {cm2, side2, merge2})

        # 3) Baseline rollback & force-push divergence -> mismatch (both forward and reverse timeout)
        mock_div = _GitLabCompareTimeoutGraphMock()
        pre = mock_div.add_commit(_ct_sha("te3_pre"), [])
        anc_d = mock_div.add_commit(_ct_sha("te3_anc_d"), [pre])
        div = mock_div.add_commit(_ct_sha("te3_div"), [pre])
        mock_div.set_branch(baseline, div)
        mock_div.compare_overrides[(anc_d, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_div = mock_div.make_forge().inspect_baseline_integrity(mock_div.REPO, baseline, anchor_sha=anc_d)
        self.assertEqual(res_div["status"], "mismatch", res_div)
        self.assertTrue(any(u["sha"] == anc_d for u in res_div["unlinked_commits"]), res_div)

        mock_div.compare_overrides.clear()
        mock_div.set_branch(baseline, pre)
        mock_div.compare_overrides[(baseline, anc_d, False)] = (200, {"commits": [], "compare_timeout": True})
        res_rb = mock_div.make_forge().inspect_baseline_integrity(mock_div.REPO, baseline, anchor_sha=anc_d)
        self.assertEqual(res_rb["status"], "mismatch", res_rb)
        self.assertTrue(any(u["sha"] == anc_d for u in res_rb["unlinked_commits"]), res_rb)

        # 4a) Missing or malformed parent_ids -> unavailable
        for mode in ("missing", "malformed"):
            with self.subTest(parent_mode=mode):
                mock_bp = _GitLabCompareTimeoutGraphMock()
                a_bp = mock_bp.add_commit(_ct_sha(f"bp_a_{mode}"), [])
                c_bp = mock_bp.add_commit(_ct_sha(f"bp_c_{mode}"), [a_bp])
                mock_bp.set_branch(baseline, c_bp)
                if mode == "missing":
                    mock_bp.omit_parent_ids_for.add(c_bp)
                else:
                    mock_bp.bad_parent_ids_for[c_bp] = ["short-sha"]
                mock_bp.compare_overrides[(a_bp, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
                res_bp = mock_bp.make_forge().inspect_baseline_integrity(mock_bp.REPO, baseline, anchor_sha=a_bp)
                self.assertEqual(res_bp["status"], "unavailable", res_bp)

        # 4b) Pagination truncated boundary non-anchor-ancestors exceeding backfill budget -> unavailable + truncated
        mock_pag = _GitLabCompareTimeoutGraphMock()
        a_pag = mock_pag.add_commit(_ct_sha("te3_pag_a"), [])
        prev = a_pag
        for idx in range(GITLAB_GRAPH_MAX_BACKFILL + 3):
            prev = mock_pag.add_commit(_ct_sha(f"te3_pag_{idx}"), [prev])
        mock_pag.set_branch(baseline, prev)
        mock_pag.commits_page_size = 1
        mock_pag.compare_overrides[(a_pag, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_pag = inspect_gitlab_baseline_integrity(
            mock_pag.make_forge()._client, mock_pag.REPO, baseline, anchor_sha=a_pag, max_pages=1
        )
        self.assertEqual(res_pag["status"], "unavailable", res_pag)
        self.assertTrue(res_pag["truncated"], res_pag)

        # Pagination truncated with boundary parent that IS an anchor ancestor -> pruned cleanly & passes
        mock_pp = _GitLabCompareTimeoutGraphMock()
        old_pp = mock_pp.add_commit(_ct_sha("te3_old_pp"), [])
        anc_pp = mock_pp.add_commit(_ct_sha("te3_anc_pp"), [old_pp])
        m_pp = mock_pp.add_commit(_ct_sha("te3_m_pp"), [anc_pp, old_pp])
        mock_pp.set_branch(baseline, m_pp)
        mock_pp.link_mr(m_pp, iid=41)
        mock_pp.commits_page_size = 1
        mock_pp.compare_overrides[(anc_pp, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_pp = inspect_gitlab_baseline_integrity(
            mock_pp.make_forge()._client, mock_pp.REPO, baseline, anchor_sha=anc_pp, max_pages=1
        )
        self.assertEqual(res_pp["status"], "ok", res_pp)
        self.assertEqual(res_pp["pr_commits_verified"], [m_pp])

        # 4c) Commits reaching GITLAB_COMPARE_MAX_COMMITS (250) -> unavailable + truncated
        mock_max = _GitLabCompareTimeoutGraphMock()
        a_max = mock_max.add_commit(_ct_sha("te3_max_a"), [])
        prev_m = a_max
        for idx in range(GITLAB_COMPARE_MAX_COMMITS):
            prev_m = mock_max.add_commit(_ct_sha(f"te3_max_{idx}"), [prev_m])
        mock_max.set_branch(baseline, prev_m)
        mock_max.compare_overrides[(a_max, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        res_max = inspect_gitlab_baseline_integrity(
            mock_max.make_forge()._client, mock_max.REPO, baseline, anchor_sha=a_max, max_pages=5
        )
        self.assertEqual(res_max["status"], "unavailable", res_max)
        self.assertTrue(res_max["truncated"], res_max)

        # 4d) 502 errors & forged disconnected graph -> unavailable
        mock_502 = _GitLabCompareTimeoutGraphMock()
        a5 = mock_502.add_commit(_ct_sha("te3_a502"), [])
        c5 = mock_502.add_commit(_ct_sha("te3_c502"), [a5])
        mock_502.set_branch(baseline, c5)
        mock_502.compare_overrides[(a5, baseline, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_502.merge_base_overrides[(a5, c5)] = (502, {"message": "502 Bad Gateway"})
        self.assertEqual(
            mock_502.make_forge().inspect_baseline_integrity(mock_502.REPO, baseline, anchor_sha=a5)["status"],
            "unavailable",
        )
        mock_502.merge_base_overrides.clear()
        mock_502.commits_list_override = lambda cmd, _ref, _page: _ct_http_resp(cmd, 502, {"message": "502"})
        self.assertEqual(
            mock_502.make_forge().inspect_baseline_integrity(mock_502.REPO, baseline, anchor_sha=a5)["status"],
            "unavailable",
        )
        mock_502.compare_overrides.clear()
        mock_502.commits_list_override = None
        mock_502.compare_overrides[(baseline, a5, False)] = (200, {"commits": [], "compare_timeout": True})
        mock_502.merge_base_overrides[(a5, c5)] = (502, {"message": "502"})
        res_r502 = mock_502.make_forge().inspect_baseline_integrity(mock_502.REPO, baseline, anchor_sha=a5)
        self.assertEqual(res_r502["status"], "unavailable", res_r502)
        self.assertTrue(res_r502["truncated"], res_r502)

        mock_forged = _GitLabCompareTimeoutGraphMock()
        af = mock_forged.add_commit(_ct_sha("te3_af"), [])
        hf = mock_forged.add_commit(_ct_sha("te3_hf"), [])
        mock_forged.merge_base_overrides[(af, hf)] = (200, {"id": af})
        g_forged = _gitlab_list_commits_between_via_graph(mock_forged.make_forge()._client, enc, af, hf)
        self.assertFalse(g_forged.ok, g_forged)

    def test_te4_sync_merge_p1_p2_fallback_and_straight_compare_fail_closed(self) -> None:
        baseline = _GitLabCompareTimeoutGraphMock.BASELINE

        # 1) Normal upstream evolution with compare(P1...P2) compare_timeout=True -> passes
        mock_ok = _GitLabCompareTimeoutGraphMock()
        anchor = mock_ok.add_commit(_ct_sha("te4_anchor"), [], {"base.txt": "v0\n"})
        stage = mock_ok.add_commit(_ct_sha("te4_stage"), [anchor], {"base.txt": "v0\n", "feat.txt": "f\n"})
        upstream = mock_ok.add_commit(_ct_sha("te4_up"), [anchor], {"base.txt": "v0\n", "up.txt": "u\n"})
        sync_h = mock_ok.add_commit(
            _ct_sha("te4_sync"), [stage, upstream], {"base.txt": "v0\n", "feat.txt": "f\n", "up.txt": "u\n"}
        )
        mock_ok.set_branch("main", upstream)
        mock_ok.set_branch(baseline, sync_h)
        mock_ok.link_mr(stage, iid=101)
        mock_ok.compare_overrides[(stage, upstream, False)] = (200, {"commits": [], "compare_timeout": True})
        res_ok = mock_ok.make_forge().inspect_baseline_integrity(mock_ok.REPO, baseline, anchor_sha=anchor)
        self.assertEqual(res_ok["status"], "ok", res_ok)
        self.assertFalse(res_ok["truncated"])
        self.assertIn(sync_h, res_ok.get("sync_merges", {}))

        # 2) No-op sync merge (P2 already ancestor of P1) with compare(P1...P2) compare_timeout=True -> rejected
        mock_noop = _GitLabCompareTimeoutGraphMock()
        a_n = mock_noop.add_commit(_ct_sha("te4_na"), [], {"base.txt": "v0\n"})
        s_n = mock_noop.add_commit(_ct_sha("te4_ns"), [a_n], {"base.txt": "v0\n", "feat.txt": "f\n"})
        h_n = mock_noop.add_commit(_ct_sha("te4_nh"), [s_n, a_n], {"base.txt": "v0\n", "feat.txt": "f\n"})
        mock_noop.set_branch("main", a_n)
        mock_noop.set_branch(baseline, h_n)
        mock_noop.link_mr(s_n, iid=102)
        mock_noop.compare_overrides[(s_n, a_n, False)] = (200, {"commits": [], "compare_timeout": True})
        res_noop = mock_noop.make_forge().inspect_baseline_integrity(mock_noop.REPO, baseline, anchor_sha=a_n)
        self.assertEqual(res_noop["status"], "mismatch", res_noop)
        self.assertTrue(any("空转合并拒绝" in u["reason"] for u in res_noop["unlinked_commits"]), res_noop)

        # 3) straight=true diff compares hitting compare_timeout=True MUST remain strictly fail-closed (truncated=True)
        for pair in ((anchor, stage), (anchor, upstream), (stage, sync_h), (upstream, sync_h)):
            with self.subTest(straight_pair=pair):
                mock_ok.compare_overrides.clear()
                mock_ok.compare_overrides[(pair[0], pair[1], True)] = (
                    200,
                    {"commits": [], "diffs": [], "compare_timeout": True},
                )
                res_st = mock_ok.make_forge().inspect_baseline_integrity(mock_ok.REPO, baseline, anchor_sha=anchor)
                self.assertEqual(res_st["status"], "mismatch", res_st)
                self.assertTrue(res_st["truncated"], res_st)
                self.assertNotIn(sync_h, res_st.get("sync_merges", {}))


if __name__ == "__main__":
    unittest.main()
