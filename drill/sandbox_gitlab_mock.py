"""Local offline GitLab REST API v4 server simulator for real `GitLabForge` drill runs."""

from __future__ import annotations

import email.utils
import json
import re
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from xxn_lite_loop import forge_http
from xxn_lite_loop.schema import parse_comment_record

from drill.sandbox_clock import VirtualClock
from drill.sandbox_io import LocalGitOps

_HTTP_REASONS: dict[int, str] = {
    200: "OK", 201: "Created", 404: "Not Found",
    405: "Method Not Allowed", 409: "Conflict", 422: "Unprocessable Entity",
}


def _parse_glab_api_cmd(cmd: Sequence[str], input_bytes: bytes | None) -> tuple[str, str, str, Any]:
    """Parse `(host, method, endpoint, json_payload)` from `glab api -i ...` argv."""
    host, method, endpoint, idx = "", "GET", "", 2
    while idx < len(cmd):
        tok = str(cmd[idx])
        if tok == "--hostname":
            host, idx = str(cmd[idx + 1]), idx + 2
        elif tok == "-X":
            method, idx = str(cmd[idx + 1]).upper(), idx + 2
        elif tok in {"-H", "--input"}:
            idx += 2
        elif tok == "-i":
            idx += 1
        else:
            endpoint, idx = tok, idx + 1
    payload = json.loads(input_bytes.decode("utf-8")) if input_bytes is not None else None
    return host, method, endpoint, payload


class LocalGitLabMock:
    """In-memory GitLab REST API v4 simulator invoked by real `GitLabForge` via `glab api -i`."""

    def __init__(
        self,
        *,
        repo: str,
        owner: str,
        git: LocalGitOps,
        clock: VirtualClock,
        host: str = "gitlab.example.local",
        scheme: str = "https",
    ) -> None:
        self.repo, self.owner, self.git, self.clock = repo, owner, git, clock
        self.host, self.scheme = host, scheme
        self.project_id, self.owner_id = 123, 101
        self._next_issue_iid: dict[str, int] = {repo: 1}
        self._next_note_id, self._next_sys_note_id = 1001, 999001
        self._issues: dict[str, dict[int, dict[str, Any]]] = {repo: {}}
        self._notes: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._mrs: dict[str, dict[int, dict[str, Any]]] = {repo: {}}
        self._mr_meta: dict[tuple[str, int], dict[str, Any]] = {}
        self._recent_merge_parents: dict[str, list[str]] = {}
        self._last_note_sec_by_issue: dict[tuple[str, int], int] = {}
        self.api_trace: list[dict[str, Any]] = []

    def _user_obj(self) -> dict[str, Any]:
        return {"id": self.owner_id, "username": self.owner, "name": self.owner, "state": "active"}

    def set_next_issue_number(self, repo: str, number: int) -> None:
        self._next_issue_iid[repo] = int(number)

    def _alloc_issue_iid(self, repo: str) -> int:
        iid = self._next_issue_iid.get(repo, 1)
        existing = self._issues.setdefault(repo, {})
        while iid in existing:
            iid += 1
        self._next_issue_iid[repo] = iid + 1
        return iid

    def seed_mr(
        self,
        repo: str,
        *,
        issue_ref: str,
        ua_key: str,
        iid: int,
        head_sha: str,
        source_branch: str,
        target_branch: str,
        title: str = "",
    ) -> dict[str, Any]:
        now = self.clock.now_iso()
        rc, base_sha, _ = self.git.run_git(["rev-parse", target_branch])
        start_sha = base_sha if rc == 0 else head_sha
        raw_mr: dict[str, Any] = {
            "id": 600 + iid, "iid": int(iid), "project_id": self.project_id,
            "title": title or f"MR !{iid} ({source_branch})", "description": "", "state": "opened",
            "created_at": now, "updated_at": now, "merged_at": None, "closed_at": None,
            "source_branch": source_branch, "target_branch": target_branch,
            "source_project_id": self.project_id, "target_project_id": self.project_id,
            "draft": False, "work_in_progress": False,
            "merge_when_pipeline_succeeds": False, "auto_merge_enabled": False,
            "merge_status": "can_be_merged", "detailed_merge_status": "mergeable",
            "has_conflicts": False, "blocking_discussions_resolved": True,
            "sha": head_sha, "merge_commit_sha": None, "squash_commit_sha": None,
            "pipeline": None, "head_pipeline": None,
            "web_url": f"{self.scheme}://{self.host}/{repo}/-/merge_requests/{iid}",
            "diff_refs": {"base_sha": start_sha, "start_sha": start_sha, "head_sha": head_sha},
        }
        self._mrs.setdefault(repo, {})[int(iid)] = raw_mr
        self._mr_meta[(repo, int(iid))] = {"issue_ref": issue_ref, "ua_key": ua_key, "parents": []}
        return deepcopy(raw_mr)

    def get_mr_snapshot(self, repo: str, iid: int) -> dict[str, Any] | None:
        raw = self._mrs.get(repo, {}).get(int(iid))
        if raw is None:
            return None
        return self._format_store_pr(repo, raw, self._mr_meta.get((repo, int(iid)), {}))

    def pop_recent_merge_parents(self) -> dict[str, list[str]]:
        out = dict(self._recent_merge_parents)
        self._recent_merge_parents.clear()
        return out

    def inject_tamper(self, repo: str, iid: int, *, add_label: str, ledger_suffix: str) -> None:
        iss = self._issues[repo][int(iid)]
        if add_label not in iss["labels"]:
            iss["labels"] = sorted([*iss["labels"], add_label])
        notes = self._notes[(repo, int(iid))]
        ledger_note = next(
            n for n in notes if not n.get("system") and (parse_comment_record(n) or {}).get("kind") == "ledger"
        )
        ledger_note["body"] = str(ledger_note["body"]) + ledger_suffix
        ledger_note["updated_at"] = self.clock.now_iso()

    def mark_mr_local_tests_passed(self, repo: str, iid: int, head_sha: str) -> None:
        meta = self._mr_meta.get((repo, int(iid)))
        if meta is None:
            raise KeyError(f"unknown GitLab MR {repo}!{iid}")
        meta["local_tests_passed_sha"] = str(head_sha)

    def _format_store_pr(self, repo: str, raw: Mapping[str, Any], meta: Mapping[str, Any]) -> dict[str, Any]:
        raw_state = str(raw.get("state") or "").lower()
        norm_state = "merged" if raw_state == "merged" else ("closed" if raw_state == "closed" else "open")
        head = str(raw.get("sha") or "")
        entry: dict[str, Any] = {
            "repo": repo, "pr": f"{repo}!{raw['iid']}", "head": head,
            "branch": str(raw.get("source_branch") or ""), "base_branch": str(raw.get("target_branch") or ""),
            "state": norm_state, "merged": norm_state == "merged", "merged_at": raw.get("merged_at"),
            "merge_commit_sha": raw.get("merge_commit_sha"), "parents": list(meta.get("parents") or []),
            "pipelines": [],
        }
        # Snapshot-only field for offline checker B10: GitLab REST endpoints still serve head_pipeline=null and pipelines=[].
        if head and meta.get("local_tests_passed_sha") == head:
            entry["ci"] = "pass"
        return entry

    def export_store_snapshot(self, host_sessions: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Export FakeForge-compatible snapshot for `steps.jsonl` and `final_git_snapshot.json`."""
        repos_out: dict[str, Any] = {}
        for repo, issue_map in self._issues.items():
            issues_out: dict[str, Any] = {}
            for iid, raw in issue_map.items():
                issue_ref, web_url = f"{repo}#{iid}", str(raw.get("web_url") or "")
                ordinary_notes = sorted(
                    (
                        {
                            "id": int(n["id"]),
                            "author": str((n.get("author") or {}).get("username") or ""),
                            "body": str(n.get("body") or ""),
                            "created_at": str(n.get("created_at") or ""),
                            "updated_at": str(n.get("updated_at") or n.get("created_at") or ""),
                            "url": f"{web_url}#note_{n['id']}" if web_url else "",
                        }
                        for n in self._notes.get((repo, iid), [])
                        if not n.get("system")
                    ),
                    key=lambda c: int(c["id"]),
                )
                prs_out = {
                    str(meta["ua_key"]): self._format_store_pr(repo, raw_mr, meta)
                    for mr_iid, raw_mr in self._mrs.get(repo, {}).items()
                    for meta in (self._mr_meta.get((repo, mr_iid), {}),)
                    if meta.get("issue_ref") == issue_ref and meta.get("ua_key")
                }
                assignees = [str(a.get("username") or "") for a in (raw.get("assignees") or []) if a.get("username")]
                state = "closed" if str(raw.get("state") or "").lower() == "closed" else "open"
                issues_out[str(iid)] = {
                    "repo": repo, "number": int(iid), "ref": issue_ref,
                    "title": str(raw.get("title") or ""), "body": str(raw.get("description") or ""),
                    "assignee": assignees[0] if assignees else "", "assignees": assignees,
                    "labels": sorted(str(lb) for lb in (raw.get("labels") or [])),
                    "state": state, "closed_at": raw.get("closed_at") if state == "closed" else None,
                    "merged_prs": {}, "prs": prs_out, "comments": ordinary_notes,
                }
            repos_out[repo] = {"next_issue_number": self._next_issue_iid.get(repo, 1), "issues": issues_out}
        return {"repos": repos_out, "sessions": deepcopy(dict(host_sessions or {}))}

    @contextmanager
    def patched(self) -> Iterator[None]:
        """Intercept `glab` calls inside `xxn_lite_loop.forge_http.subprocess.run` and restore on exit."""
        orig_run = forge_http.subprocess.run

        def _intercept(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "glab":
                return self._handle_glab(list(cmd), kwargs.get("input"))
            return orig_run(cmd, *args, **kwargs)

        forge_http.subprocess.run = _intercept
        try:
            yield
        finally:
            forge_http.subprocess.run = orig_run

    def _http_bytes(self, status: int, body: Any) -> bytes:
        reason = _HTTP_REASONS.get(status, "OK")
        date_hdr = email.utils.format_datetime(self.clock.now(), usegmt=True)
        head = f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nDate: {date_hdr}"
        body_text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return (head + "\r\n\r\n" + body_text).encode("utf-8")

    def _record_trace(
        self,
        *,
        method: str,
        endpoint: str,
        status: int,
        request: Any = None,
        response: Any = None,
        issue: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "method": method, "path": "/api/v4/" + endpoint.lstrip("/"), "status": status,
            "observed_at": self.clock.now_iso(),
            "request": deepcopy(request) if request is not None else {},
            "response": deepcopy(response),
        }
        if issue is not None:
            entry["issue"] = issue
        if extra:
            entry.update(deepcopy(dict(extra)))
        self.api_trace.append(entry)

    def _handle_glab(self, cmd: Sequence[str], input_bytes: bytes | None) -> subprocess.CompletedProcess[bytes]:
        if len(cmd) >= 4 and cmd[1] == "config" and cmd[2] == "get" and cmd[3] == "token":
            return subprocess.CompletedProcess(args=list(cmd), returncode=0, stdout=b"drill-sandbox-token\n", stderr=b"")
        if len(cmd) < 2 or cmd[1] != "api":
            return subprocess.CompletedProcess(args=list(cmd), returncode=1, stdout=b"", stderr=b"unsupported glab cmd")
        _, method, endpoint, payload = _parse_glab_api_cmd(cmd, input_bytes)
        status, body = self._dispatch(method, endpoint, payload)
        rc = 0 if 200 <= status < 300 else 1
        return subprocess.CompletedProcess(args=list(cmd), returncode=rc, stdout=self._http_bytes(status, body), stderr=b"")

    def _dispatch(self, method: str, endpoint: str, payload: Any) -> tuple[int, Any]:
        parsed = urlsplit(endpoint.lstrip("/"))
        path, qs = parsed.path.strip("/"), parse_qs(parsed.query)
        if method == "GET" and path == "user":
            body = self._user_obj()
            self._record_trace(method=method, endpoint=endpoint, status=200, response=body)
            return 200, body
        if method == "GET" and (path == "users" or re.fullmatch(r"projects/[^/]+/users", path)):
            uname = (qs.get("username") or [""])[0]
            body = [self._user_obj()] if uname == self.owner else []
            self._record_trace(method=method, endpoint=endpoint, status=200, response=body)
            return 200, body

        m = re.match(r"^projects/([^/]+)/(.*)$", path)
        if not m:
            return 404, {"message": f"unknown endpoint: {path}"}
        repo, rest = unquote(m.group(1)), m.group(2)

        if rest == "issues":
            return self._handle_issues_collection(method, endpoint, repo, qs, payload)
        if m_iss := re.fullmatch(r"issues/(\d+)", rest):
            return self._handle_issue_item(method, endpoint, repo, int(m_iss.group(1)), payload)
        if m_notes := re.fullmatch(r"issues/(\d+)/notes", rest):
            return self._handle_notes_collection(method, endpoint, repo, int(m_notes.group(1)), payload)
        if m_note := re.fullmatch(r"issues/(\d+)/notes/(\d+)", rest):
            return self._handle_note_item(method, endpoint, repo, int(m_note.group(1)), int(m_note.group(2)), payload)
        if rest == "protected_branches" and method == "GET":
            rules = [{"id": 701, "name": "main", "push_access_levels": [{"access_level": 40}], "merge_access_levels": [{"access_level": 40}], "allow_force_push": False}]
            self._record_trace(method=method, endpoint=endpoint, status=200, response=rules)
            return 200, rules
        if rest == "merge_requests" and method == "GET":
            return self._handle_mr_list(endpoint, repo, qs)
        if m_mr := re.fullmatch(r"merge_requests/(\d+)", rest):
            return self._handle_mr_item(method, endpoint, repo, int(m_mr.group(1)), payload)
        if m_pipes := re.fullmatch(r"merge_requests/(\d+)/pipelines", rest):
            issue_ref = self._mr_meta.get((repo, int(m_pipes.group(1))), {}).get("issue_ref")
            self._record_trace(method=method, endpoint=endpoint, status=200, issue=issue_ref, response=[])
            return 200, []
        if (m_merge := re.fullmatch(r"merge_requests/(\d+)/merge", rest)) and method == "PUT":
            return self._handle_mr_merge(endpoint, repo, int(m_merge.group(1)), payload)
        if rest == "repository/compare" and method == "GET":
            return self._handle_repo_compare(endpoint, qs)
        if (m_cmr := re.fullmatch(r"repository/commits/([^/]+)/merge_requests", rest)) and method == "GET":
            return self._handle_commit_mrs(endpoint, repo, unquote(m_cmr.group(1)))
        if (m_cmt := re.fullmatch(r"repository/commits/([^/]+)", rest)) and method == "GET":
            return self._handle_commit_get(endpoint, unquote(m_cmt.group(1)))
        return 404, {"message": f"unhandled GitLab endpoint: {method} {path}"}

    def _handle_issues_collection(
        self, method: str, endpoint: str, repo: str, qs: dict[str, list[str]], payload: Any
    ) -> tuple[int, Any]:
        if method == "GET":
            want_state = (qs.get("state") or ["all"])[0]
            want_labels = {x for x in (qs.get("labels") or [""])[0].split(",") if x}
            want_assignee = (qs.get("assignee_username") or [""])[0]
            items = [
                deepcopy(raw)
                for raw in self._issues.get(repo, {}).values()
                if (want_state == "all" or raw["state"] == want_state)
                and (not want_labels or want_labels.issubset(set(raw["labels"])))
                and (not want_assignee or any(a["username"] == want_assignee for a in raw["assignees"]))
            ]
            self._record_trace(method=method, endpoint=endpoint, status=200, response=items)
            return 200, items
        if method == "POST":
            body = payload if isinstance(payload, Mapping) else {}
            iid, now = self._alloc_issue_iid(repo), self.clock.now_iso()
            req_labels = [x.strip() for x in str(body.get("labels") or "").split(",") if x.strip()]
            labels = sorted(set(req_labels) | {"team:store"})
            aids = body.get("assignee_ids") if isinstance(body.get("assignee_ids"), list) else []
            assignees = [self._user_obj()] if self.owner_id in aids else []
            raw_issue: dict[str, Any] = {
                "id": 200 + iid, "iid": iid, "project_id": self.project_id,
                "title": str(body.get("title") or ""), "description": str(body.get("description") or ""),
                "state": "opened", "created_at": now, "updated_at": now, "closed_at": None,
                "labels": labels, "assignees": assignees, "assignee": assignees[0] if assignees else None,
                "author": self._user_obj(), "web_url": f"{self.scheme}://{self.host}/{repo}/-/issues/{iid}",
            }
            self._issues.setdefault(repo, {})[iid] = raw_issue
            sys_nid = self._next_sys_note_id
            self._next_sys_note_id += 1
            self._notes[(repo, iid)] = [
                {"id": sys_nid, "body": "changed the description", "author": self._user_obj(), "created_at": now, "updated_at": now, "system": True}
            ]
            self._record_trace(method=method, endpoint=endpoint, status=201, issue=f"{repo}#{iid}", request=body, response=raw_issue)
            return 201, deepcopy(raw_issue)
        return 405, {"message": f"method {method} not allowed on issues"}

    def _handle_issue_item(self, method: str, endpoint: str, repo: str, iid: int, payload: Any) -> tuple[int, Any]:
        raw = self._issues.get(repo, {}).get(iid)
        if raw is None:
            return 404, {"message": f"issue {repo}#{iid} not found"}
        issue_ref = f"{repo}#{iid}"
        if method == "GET":
            self._record_trace(method=method, endpoint=endpoint, status=200, issue=issue_ref, response=raw)
            return 200, deepcopy(raw)
        if method == "PUT":
            body = payload if isinstance(payload, Mapping) else {}
            labels_before = list(raw["labels"])
            if "description" in body:
                raw["description"] = "" if body["description"] is None else str(body["description"])
            if body.get("state_event") == "close":
                raw["state"], raw["closed_at"] = "closed", self.clock.now_iso()
            elif body.get("state_event") == "reopen":
                raw["state"], raw["closed_at"] = "opened", None
            if "assignee_ids" in body and isinstance(body["assignee_ids"], list):
                raw["assignees"] = [self._user_obj()] if self.owner_id in body["assignee_ids"] else []
                raw["assignee"] = raw["assignees"][0] if raw["assignees"] else None
            cur_labels = set(raw["labels"])
            if isinstance(body.get("labels"), str):
                cur_labels = {x.strip() for x in body["labels"].split(",") if x.strip()}
            if isinstance(body.get("add_labels"), str):
                cur_labels |= {x.strip() for x in body["add_labels"].split(",") if x.strip()}
            if isinstance(body.get("remove_labels"), str):
                cur_labels -= {x.strip() for x in body["remove_labels"].split(",") if x.strip()}
            raw["labels"], raw["updated_at"] = sorted(cur_labels), self.clock.now_iso()
            self._record_trace(
                method=method, endpoint=endpoint, status=200, issue=issue_ref,
                request=body, response=raw, extra={"labels_before": labels_before},
            )
            return 200, deepcopy(raw)
        return 405, {"message": f"method {method} not allowed on issue"}

    def _handle_notes_collection(self, method: str, endpoint: str, repo: str, iid: int, payload: Any) -> tuple[int, Any]:
        if iid not in self._issues.get(repo, {}):
            return 404, {"message": f"issue {repo}#{iid} not found"}
        issue_ref, notes = f"{repo}#{iid}", self._notes.setdefault((repo, iid), [])
        if method == "GET":
            hydrated_ids = [int(n["id"]) for n in notes if n.get("system") is False]
            self._record_trace(
                method=method, endpoint=endpoint, status=200, issue=issue_ref,
                response=notes, extra={"hydrated_comment_ids": hydrated_ids},
            )
            return 200, deepcopy(notes)
        if method == "POST":
            body = payload if isinstance(payload, Mapping) else {}
            now, nid = self.clock.now_iso(), self._next_note_id
            self._next_note_id += 1
            note = {"id": nid, "body": str(body.get("body") or ""), "author": self._user_obj(), "created_at": now, "updated_at": now, "system": False}
            notes.append(note)
            self._last_note_sec_by_issue[(repo, iid)] = int(self.clock.now().timestamp())
            self._record_trace(method=method, endpoint=endpoint, status=201, issue=issue_ref, request=body, response=note)
            return 201, deepcopy(note)
        return 405, {"message": f"method {method} not allowed on notes"}

    def _handle_note_item(self, method: str, endpoint: str, repo: str, iid: int, nid: int, payload: Any) -> tuple[int, Any]:
        target = next((n for n in self._notes.get((repo, iid), []) if int(n["id"]) == nid), None)
        if target is None:
            return 404, {"message": f"note {nid} not found"}
        if method == "PUT":
            body = payload if isinstance(payload, Mapping) else {}
            target["body"], target["updated_at"] = str(body.get("body") or ""), self.clock.now_iso()
            self._record_trace(method=method, endpoint=endpoint, status=200, issue=f"{repo}#{iid}", request=body, response=target)
            return 200, deepcopy(target)
        return 405, {"message": f"method {method} not allowed on note"}

    def _ensure_clock_past_issue_notes(self, repo: str, iid: int) -> None:
        issue_ref = str(self._mr_meta.get((repo, iid), {}).get("issue_ref") or "")
        if "#" in issue_ref:
            iss_repo, iss_num = issue_ref.rsplit("#", 1)
            last_sec = self._last_note_sec_by_issue.get((iss_repo, int(iss_num)))
            if last_sec is not None and int(self.clock.now().timestamp()) <= last_sec:
                self.clock.advance(seconds=2)

    def _handle_mr_list(self, endpoint: str, repo: str, qs: dict[str, list[str]]) -> tuple[int, Any]:
        want_state, want_src, want_tgt = (qs.get("state") or ["all"])[0], (qs.get("source_branch") or [""])[0], (qs.get("target_branch") or [""])[0]
        out = [
            deepcopy(raw)
            for raw in self._mrs.get(repo, {}).values()
            if (want_state == "all" or raw["state"] == want_state)
            and (not want_src or raw["source_branch"] == want_src)
            and (not want_tgt or raw["target_branch"] == want_tgt)
        ]
        self._record_trace(method="GET", endpoint=endpoint, status=200, response=out)
        return 200, out

    def _handle_mr_item(self, method: str, endpoint: str, repo: str, iid: int, payload: Any) -> tuple[int, Any]:
        raw = self._mrs.get(repo, {}).get(iid)
        if raw is None:
            return 404, {"message": f"MR {repo}!{iid} not found"}
        issue_ref = self._mr_meta.get((repo, iid), {}).get("issue_ref")
        if method == "GET":
            self._ensure_clock_past_issue_notes(repo, iid)
            self._record_trace(method=method, endpoint=endpoint, status=200, issue=issue_ref, response=raw)
            return 200, deepcopy(raw)
        if method == "PUT":
            body = payload if isinstance(payload, Mapping) else {}
            if body.get("state_event") == "close" and raw["state"] == "opened":
                raw["state"] = "closed"
                raw["closed_at"] = raw["updated_at"] = self.clock.now_iso()
            self._record_trace(method=method, endpoint=endpoint, status=200, issue=issue_ref, request=body, response=raw)
            return 200, deepcopy(raw)
        return 405, {"message": f"method {method} not allowed on MR"}

    def _handle_mr_merge(self, endpoint: str, repo: str, iid: int, payload: Any) -> tuple[int, Any]:
        raw = self._mrs.get(repo, {}).get(iid)
        if raw is None:
            return 404, {"message": f"MR {repo}!{iid} not found"}
        body, issue_ref = (payload if isinstance(payload, Mapping) else {}), self._mr_meta.get((repo, iid), {}).get("issue_ref")
        if raw["state"] != "opened":
            return 405, {"message": f"MR !{iid} is not open (state={raw['state']})"}
        req_sha = str(body.get("sha") or "")
        rc_head, live_head, err_head = self.git.run_git(["rev-parse", "--verify", f"refs/heads/{raw['source_branch']}"])
        if rc_head != 0 or not live_head:
            return 409, {"message": f"source branch {raw['source_branch']!r} not found: {err_head}"}
        if not req_sha or req_sha != str(raw["sha"]) or req_sha != live_head:
            return 409, {
                "message": (
                    f"SHA does not match live HEAD of source branch "
                    f"(req={req_sha!r}, cached={raw['sha']!r}, live={live_head!r})"
                )
            }
        oid, parents = self.git.merge_no_ff(
            str(raw["target_branch"]), req_sha,
            f"Merge !{iid} ({raw['source_branch']}@{req_sha[:12]}) into {raw['target_branch']}",
        )
        self.clock.advance(seconds=2)
        merged_at = self.clock.now_iso()
        raw["state"], raw["merge_commit_sha"], raw["merged_at"], raw["updated_at"] = "merged", oid, merged_at, merged_at
        self._mr_meta.setdefault((repo, iid), {})["parents"] = list(parents)
        self._recent_merge_parents[oid] = list(parents)
        self._record_trace(method="PUT", endpoint=endpoint, status=200, issue=issue_ref, request=body, response=raw)
        return 200, deepcopy(raw)

    def _handle_repo_compare(self, endpoint: str, qs: dict[str, list[str]]) -> tuple[int, Any]:
        ref_from, ref_to = (qs.get("from") or [""])[0], (qs.get("to") or [""])[0]
        rc, out, _ = self.git.run_git(["rev-list", f"{ref_from}..{ref_to}"])
        resp = {"commits": [{"id": s} for s in out.splitlines() if s.strip()] if rc == 0 else [], "compare_timeout": False, "compare_same_ref": ref_from == ref_to}
        self._record_trace(method="GET", endpoint=endpoint, status=200, response=resp)
        return 200, resp

    def _handle_commit_get(self, endpoint: str, sha: str) -> tuple[int, Any]:
        rc, out, _ = self.git.run_git(["rev-list", "--parents", "-n", "1", sha])
        if rc != 0 or not out:
            return 404, {"message": f"commit {sha} not found"}
        parts = out.split()
        resp = {"id": parts[0], "parent_ids": parts[1:]}
        self._record_trace(method="GET", endpoint=endpoint, status=200, response=resp)
        return 200, resp

    def _handle_commit_mrs(self, endpoint: str, repo: str, sha: str) -> tuple[int, Any]:
        matched = [deepcopy(r) for r in self._mrs.get(repo, {}).values() if r.get("sha") == sha or r.get("merge_commit_sha") == sha]
        self._record_trace(method="GET", endpoint=endpoint, status=200, response=matched)
        return 200, matched
