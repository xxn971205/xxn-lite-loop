"""Offline unit, contract, fixture replay, and B4/B6/B7 tests for GitHubForge."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import receipt as receipt_mod  # noqa: E402
from xxn_lite_loop.engine import default_workdir  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ALLOW_NO_CI_DETAIL_MARKER,
    CI_PENDING_REASON,
    ClosePrResult,
    ForgeAuthError,
    ForgeAuthorMismatchError,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    UnavailableHostSessionStore,
)
from xxn_lite_loop.forge_factory import create_multi_repo_forge  # noqa: E402
from xxn_lite_loop.forge_github import (  # noqa: E402
    GitHubForge,
    RequiredCheckSpec,
    evaluate_github_ci,
)
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError, record_entry  # noqa: E402

if __package__:
    from .forge_contract_mixin import ForgeContractMixin
else:
    _TESTS_DIR = str(Path(__file__).resolve().parent)
    if _TESTS_DIR not in sys.path:
        sys.path.insert(0, _TESTS_DIR)
    from forge_contract_mixin import ForgeContractMixin


def _http_bytes(status: int, reason: str, body: Any, *, headers: Mapping[str, str] | None = None) -> bytes:
    hdrs = {"Content-Type": "application/json; charset=utf-8", "Date": "Sun, 06 Dec 2026 12:00:00 GMT", **(headers or {})}
    lines = [f"HTTP/2.0 {status} {reason}", *(f"{k}: {v}" for k, v in hdrs.items())]
    body_str = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return ("\r\n".join(lines) + "\r\n\r\n" + body_str).encode("utf-8")


def _proc(cmd: Sequence[str], *, stdout: bytes = b"", stderr: bytes = b"", rc: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(list(cmd), rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Embedded real GitHub REST API samples (offline replay, zero /tmp dependency)
# ---------------------------------------------------------------------------

REAL_USER_SAMPLE: dict[str, Any] = {
    "login": "xxn971205",
    "id": 45761324,
    "type": "User",
    "html_url": "https://github.com/xxn971205",
}

REAL_ISSUE_4_SAMPLE: dict[str, Any] = {
    "url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/issues/4",
    "html_url": "https://github.com/xxn971205/xxn-lite-loop/issues/4",
    "id": 6814162761,
    "number": 4,
    "title": "[需求 1] 核心状态机与记账命令",
    "user": {"login": "xxn971205", "id": 45761324},
    "labels": [],
    "state": "open",
    "assignees": [],
    "assignee": None,
    "comments": 2,
    "created_at": "2026-12-05T16:14:16Z",
    "updated_at": "2026-12-06T08:17:37Z",
    "closed_at": None,
    "body": "## 用户场景\n核心状态机与记账命令",
}

REAL_ISSUE_4_COMMENTS_P1: list[dict[str, Any]] = [
    {
        "id": 7441136810,
        "html_url": "https://github.com/xxn971205/xxn-lite-loop/issues/4#issuecomment-7441136810",
        "user": {"login": "xxn971205", "id": 45761324},
        "created_at": "2026-12-05T16:14:18Z",
        "updated_at": "2026-12-05T16:14:18Z",
        "body": '<!-- lh:v1 {"kind":"grade","level":"design"} -->\n第一条评论',
    },
]

REAL_ISSUE_4_COMMENTS_P2: list[dict[str, Any]] = [
    {
        "id": 7443701037,
        "html_url": "https://github.com/xxn971205/xxn-lite-loop/issues/4#issuecomment-7443701037",
        "user": {"login": "xxn971205", "id": 45761324},
        "created_at": "2026-12-05T19:05:58Z",
        "updated_at": "2026-12-05T19:05:58Z",
        "body": '<!-- lh:v1 {"kind":"phase0","verdict":"pass_with_notes"} -->\n第二页评论',
    },
]

REAL_PR_28_SAMPLE: dict[str, Any] = {
    "url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/pulls/28",
    "html_url": "https://github.com/xxn971205/xxn-lite-loop/pull/28",
    "number": 28,
    "state": "closed",
    "title": "fix(receipt): exclude verified duplicate_delivery (PR 4B)",
    "draft": False,
    "merged": True,
    "mergeable": None,
    "mergeable_state": "unknown",
    "auto_merge": None,
    "merged_at": "2026-12-06T07:50:04Z",
    "head": {
        "ref": "fix/issue4-pr4b-dup-fold-unify",
        "sha": "ebb71d26393c3b205db77d5c306fc0ed148bd072",
        "repo": {"id": 1466854710, "full_name": "xxn971205/xxn-lite-loop"},
    },
    "base": {
        "ref": "main",
        "sha": "9d545e5b18c62ba436ec0483d53f0e808eb52206",
        "repo": {"id": 1466854710, "full_name": "xxn971205/xxn-lite-loop"},
    },
}

REAL_PR_28_CHECK_RUNS_SAMPLE: dict[str, Any] = {
    "total_count": 4,
    "check_runs": [
        {
            "id": 146001329616,
            "name": "Full Gate - Scenarios (${{ matrix.os }})",
            "status": "completed",
            "conclusion": "skipped",
            "app": {"id": 15368, "slug": "github-actions"},
        },
        {
            "id": 146001329131,
            "name": "Full Gate - Exhaustive (${{ matrix.os }})",
            "status": "completed",
            "conclusion": "skipped",
            "app": {"id": 15368, "slug": "github-actions"},
        },
        {
            "id": 146001328332,
            "name": "Fast Gate (macos-latest)",
            "status": "completed",
            "conclusion": "success",
            "app": {"id": 15368, "slug": "github-actions"},
        },
        {
            "id": 146001328154,
            "name": "Fast Gate (windows-latest)",
            "status": "completed",
            "conclusion": "success",
            "app": {"id": 15368, "slug": "github-actions"},
        },
    ],
}

REAL_BRANCH_MAIN_SAMPLE: dict[str, Any] = {"name": "main", "protected": True}
REAL_BRANCH_PROTECTION_MAIN_SAMPLE: dict[str, Any] = {
    "url": "https://api.github.com/repos/xxn971205/xxn-lite-loop/branches/main/protection",
    "required_pull_request_reviews": {"required_approving_review_count": 0},
    "enforce_admins": {"enabled": False},
}


# ---------------------------------------------------------------------------
# In-memory mock GitHub REST API server for contract & integration tests
# ---------------------------------------------------------------------------

class MockGitHubServer:
    """Offline stateful GitHub REST simulator driven via `GitHubForge(..., runner=server)`."""

    def __init__(self, *, active_token: str = "ghp_alice_secret_token_1234", active_login: str = "alice") -> None:
        self.tokens: dict[str, str] = {active_token: active_login}
        self.active_cli_token: str = active_token
        self.repo_ids: dict[str, int] = {}
        self.next_repo_id = 1000
        self.next_comment_id = 100
        self.issues: dict[str, dict[int, dict[str, Any]]] = {}
        self.next_issue_num: dict[str, int] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.comment_index: dict[int, tuple[str, int, dict[str, Any]]] = {}
        self.prs: dict[str, dict[int, dict[str, Any]]] = {}
        self.check_runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.commit_statuses: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.branches: dict[tuple[str, str], dict[str, Any]] = {}
        self.branch_protections: dict[tuple[str, str], dict[str, Any] | int] = {}
        self.branch_rules: dict[tuple[str, str], list[dict[str, Any]] | int] = {}
        self.calls: list[dict[str, Any]] = []
        self.pr_merge_behaviors: dict[tuple[str, int], dict[str, Any]] = {}
        self.pr_queued: dict[tuple[str, int], bool] = {}
        self.repo_settings: dict[str, dict[str, Any]] = {}
        self.comments_page_size: int = 100
        self.statuses_page_size: int = 100
        self.custom_handler: Callable[[str, str, Any, dict[str, str]], subprocess.CompletedProcess[bytes] | None] | None = None
        self.override_comment_author: str | None = None
        self._lock = threading.RLock()

    def _repo_id(self, repo: str) -> int:
        if repo not in self.repo_ids:
            self.repo_ids[repo] = self.next_repo_id
            self.next_repo_id += 1
        return self.repo_ids[repo]

    def _repo_from_id(self, rid: int) -> str | None:
        return next((r for r, i in self.repo_ids.items() if i == rid), None)

    def seed_pr(
        self,
        repo: str,
        *,
        number: int,
        head: str,
        head_branch: str,
        base_branch: str,
        state: str = "open",
        conflict: bool = False,
        draft: bool = False,
        auto_merge: bool = False,
        queued: bool = False,
        is_fork: bool = False,
        deleted_fork: bool = False,
        required_ci: dict[str, str | None] | None = None,
        mergeable_override: bool | None = True,
        merge_base_override: str | None = None,
        merge_rejected_queue: bool = False,
        merge_queued: bool = False,
        merge_unknown_outcome: str | None = None,
        body: str = "",
    ) -> str:
        self._repo_id(repo)
        is_merged = state == "merged"
        api_state = "open" if state == "open" else "closed"
        head_repo: dict[str, Any] | None
        if deleted_fork:
            head_repo = None
        elif is_fork:
            head_repo = {"full_name": f"outsider-fork/{repo.split('/', 1)[1]}"}
        else:
            head_repo = {"full_name": repo}

        raw_pr: dict[str, Any] = {
            "number": number,
            "state": api_state,
            "merged": is_merged,
            "merged_at": "2026-12-06T07:50:04Z" if is_merged else None,
            "mergeable": False if conflict else mergeable_override,
            "mergeable_state": "dirty" if conflict else "clean",
            "draft": draft,
            "auto_merge": {"enabled_by": {"login": "alice"}} if auto_merge else None,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "body": body,
            "head": {"sha": head, "ref": head_branch, "repo": head_repo},
            "base": {"ref": base_branch, "repo": {"full_name": repo}},
        }
        self.prs.setdefault(repo, {})[number] = raw_pr
        self.pr_queued[(repo, number)] = bool(queued)
        self.pr_merge_behaviors[(repo, number)] = {
            "merge_base_override": merge_base_override,
            "merge_rejected_queue": merge_rejected_queue,
            "merge_queued": merge_queued,
            "merge_unknown_outcome": merge_unknown_outcome,
        }
        self.branches.setdefault((repo, base_branch), {"name": base_branch, "protected": False})
        self.branch_rules.setdefault((repo, base_branch), [])

        runs: list[dict[str, Any]] = []
        if required_ci:
            for idx, (name, val) in enumerate(required_ci.items(), start=1):
                if val == "pass":
                    status, conclusion = "completed", "success"
                elif val == "pending":
                    status, conclusion = "in_progress", None
                elif val in (None, "", "missing"):
                    continue
                else:
                    status, conclusion = "completed", "failure"
                runs.append({
                    "id": number * 1000 + idx,
                    "name": name,
                    "status": status,
                    "conclusion": conclusion,
                    "app": {"id": 15368, "slug": "github-actions"},
                })
        self.check_runs[(repo, head)] = runs
        self.commit_statuses[(repo, head)] = []
        return f"{repo}#{number}"

    def scramble_comments(self, issue_ref: str) -> None:
        repo, num_str = issue_ref.rsplit("#", 1)
        self.comments.setdefault((repo, int(num_str)), []).reverse()

    def _resolve_login(self, env: Mapping[str, str]) -> str | None:
        tok = (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or env.get("GH_ENTERPRISE_TOKEN") or self.active_cli_token).strip()
        return self.tokens.get(tok)

    def __call__(
        self,
        cmd: Sequence[str],
        *,
        input: bytes | None = None,
        capture_output: bool = True,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        del capture_output, timeout, check
        cmd_list = list(cmd)
        env_dict = dict(env or {})
        if cmd_list[:3] == ["gh", "auth", "token"]:
            with self._lock:
                self.calls.append({"kind": "auth_token", "cmd": cmd_list, "env": env_dict})
                active_tok = self.active_cli_token
            if not active_tok:
                return _proc(cmd_list, stderr=b"not logged into any GitHub hosts\n", rc=1)
            return _proc(cmd_list, stdout=(active_tok + "\n").encode("utf-8"), rc=0)

        method = cmd_list[cmd_list.index("-X") + 1]
        endpoint = cmd_list[-1]
        body = json.loads(input.decode("utf-8")) if input is not None else None
        with self._lock:
            self.calls.append({"kind": "api", "method": method, "endpoint": endpoint, "body": body, "cmd": cmd_list, "env": env_dict})
            handler = self.custom_handler

        if handler is not None:
            override = handler(method, endpoint, body, env_dict)
            if override is not None:
                return override

        with self._lock:
            return self._dispatch_api(cmd_list, method, endpoint, body, env_dict)

    def _dispatch_api(
        self,
        cmd_list: list[str],
        method: str,
        endpoint: str,
        body: Any,
        env_dict: dict[str, str],
    ) -> subprocess.CompletedProcess[bytes]:
        login = self._resolve_login(env_dict)
        if not login:
            return _proc(cmd_list, stdout=_http_bytes(401, "Unauthorized", {"message": "Bad credentials"}), rc=1)

        parsed = urlparse(endpoint)
        path = parsed.path.lstrip("/")
        qs = parse_qs(parsed.query)

        # Rewrite repositories/<id>/... to repos/<owner>/<repo>/...
        m_rid = re.match(r"^repositories/(\d+)/(.*)$", path)
        if m_rid:
            resolved_repo = self._repo_from_id(int(m_rid.group(1)))
            if resolved_repo is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            path = f"repos/{resolved_repo}/{m_rid.group(2)}"

        if method == "GET" and path == "user":
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", {"login": login}), rc=0)

        # POST graphql (read-only PR mergeQueueEntry queries)
        if method == "POST" and path == "graphql":
            assert isinstance(body, dict)
            query_str = str(body.get("query") or "")
            variables = body.get("variables") if isinstance(body.get("variables"), dict) else {}
            owner_var = str(variables.get("owner") or "")
            name_var = str(variables.get("name") or "")
            repo_slug = f"{owner_var}/{name_var}" if owner_var and name_var else ""
            repo_prs = self.prs.get(repo_slug, {})
            repo_data: dict[str, Any] = {}
            for alias, num_str in re.findall(r"(\w+)\s*:\s*pullRequest\(\s*number\s*:\s*(\d+)\s*\)", query_str):
                num = int(num_str)
                pr_obj = repo_prs.get(num)
                if pr_obj is None:
                    repo_data[alias] = None
                else:
                    mqe = {"state": "QUEUED"} if self.pr_queued.get((repo_slug, num), False) else None
                    repo_data[alias] = {"number": num, "mergeQueueEntry": mqe}
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", {"data": {"repository": repo_data}}), rc=0)

        # POST / GET repos/{o}/{r}/issues
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues$", path):
            repo = m.group(1)
            self._repo_id(repo)
            if method == "POST":
                num = self.next_issue_num.get(repo, 1)
                self.next_issue_num[repo] = num + 1
                assignees = [{"login": a} for a in (body.get("assignees") or [])]
                iss = {
                    "number": num,
                    "title": body.get("title", ""),
                    "body": body.get("body", ""),
                    "state": "open",
                    "closed_at": None,
                    "assignees": assignees,
                    "assignee": assignees[0] if assignees else None,
                    "labels": [{"name": lb} for lb in (body.get("labels") or [])],
                    "html_url": f"https://github.com/{repo}/issues/{num}",
                }
                self.issues.setdefault(repo, {})[num] = iss
                self.comments[(repo, num)] = []
                return _proc(cmd_list, stdout=_http_bytes(201, "Created", iss), rc=0)
            if method == "GET":
                req_labels = set(qs.get("labels", [""])[0].split(",")) - {""}
                req_assignee = qs.get("assignee", [None])[0]
                req_state = qs.get("state", ["open"])[0]
                items: list[dict[str, Any]] = []
                for iss in sorted(self.issues.get(repo, {}).values(), key=lambda x: x["number"]):
                    if req_state != "all" and iss["state"] != req_state:
                        continue
                    iss_labels = {lb["name"] for lb in iss["labels"]}
                    if req_labels and not req_labels.issubset(iss_labels):
                        continue
                    iss_assignees = [a["login"] for a in iss["assignees"]]
                    if req_assignee is not None and req_assignee not in iss_assignees:
                        continue
                    items.append(iss)
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", items), rc=0)

        # GET / PATCH repos/{o}/{r}/issues/{n}
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues/(\d+)$", path):
            repo, num = m.group(1), int(m.group(2))
            iss = self.issues.get(repo, {}).get(num)
            if iss is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            if method == "GET":
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", iss), rc=0)
            if method == "PATCH":
                if "body" in body:
                    iss["body"] = body["body"]
                if "state" in body:
                    iss["state"] = body["state"]
                    iss["closed_at"] = "2026-12-06T10:00:00Z" if body["state"] == "closed" else None
                if "assignees" in body:
                    iss["assignees"] = [{"login": a} for a in body["assignees"]]
                    iss["assignee"] = iss["assignees"][0] if iss["assignees"] else None
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", iss), rc=0)

        # GET / POST repos/{o}/{r}/issues/{n}/comments
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues/(\d+)/comments$", path):
            repo, num = m.group(1), int(m.group(2))
            if num not in self.issues.get(repo, {}):
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            if method == "GET":
                all_c = list(self.comments.get((repo, num), []))
                page = int(qs.get("page", ["1"])[0])
                per_page = min(int(qs.get("per_page", ["100"])[0]), self.comments_page_size)
                start = (page - 1) * per_page
                chunk = all_c[start : start + per_page]
                hdrs: dict[str, str] = {}
                if start + per_page < len(all_c):
                    rid = self._repo_id(repo)
                    hdrs["Link"] = f'<https://api.github.com/repositories/{rid}/issues/{num}/comments?per_page={per_page}&page={page + 1}>; rel="next"'
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", chunk, headers=hdrs), rc=0)
            if method == "POST":
                cid = self.next_comment_id
                self.next_comment_id += 1
                comment_author = self.override_comment_author or login
                cobj = {
                    "id": cid,
                    "user": {"login": comment_author},
                    "body": body.get("body", ""),
                    "created_at": "2026-12-06T00:00:01Z",
                    "updated_at": "2026-12-06T00:00:01Z",
                    "html_url": f"https://github.com/{repo}/issues/{num}#issuecomment-{cid}",
                }
                self.comments.setdefault((repo, num), []).append(cobj)
                self.comment_index[cid] = (repo, num, cobj)
                return _proc(cmd_list, stdout=_http_bytes(201, "Created", cobj), rc=0)

        # PATCH repos/{o}/{r}/issues/comments/{cid}
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues/comments/(\d+)$", path):
            repo, cid = m.group(1), int(m.group(2))
            entry = self.comment_index.get(cid)
            if entry is None or entry[0] != repo:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            cobj = entry[2]
            cobj["body"] = body.get("body", "")
            cobj["updated_at"] = "2026-12-06T00:01:00Z"
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", cobj), rc=0)

        # POST repos/{o}/{r}/issues/{n}/labels
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues/(\d+)/labels$", path):
            repo, num = m.group(1), int(m.group(2))
            iss = self.issues.get(repo, {}).get(num)
            if iss is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            existing = {lb["name"] for lb in iss["labels"]}
            for lb in body.get("labels") or []:
                existing.add(lb)
            iss["labels"] = [{"name": lb} for lb in sorted(existing)]
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", iss["labels"]), rc=0)

        # DELETE repos/{o}/{r}/issues/{n}/labels/{name}
        if m := re.match(r"^repos/([^/]+/[^/]+)/issues/(\d+)/labels/(.+)$", path):
            repo, num, lb = m.group(1), int(m.group(2)), unquote(m.group(3))
            iss = self.issues.get(repo, {}).get(num)
            if iss is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            before = [x["name"] for x in iss["labels"]]
            if lb not in before:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Label does not exist"}), rc=1)
            iss["labels"] = [{"name": x} for x in before if x != lb]
            return _proc(cmd_list, stdout=_http_bytes(204, "No Content", ""), rc=0)

        # GET / POST repos/{o}/{r}/pulls (list omits merged/mergeable/mergeable_state like real GitHub)
        if m := re.match(r"^repos/([^/]+/[^/]+)/pulls$", path):
            repo = m.group(1)
            if method == "POST":
                assert isinstance(body, dict)
                head_ref = str(body.get("head") or "")
                base_ref = str(body.get("base") or "")
                for existing in self.prs.get(repo, {}).values():
                    if (
                        existing["state"] == "open"
                        and existing["head"]["ref"] == head_ref
                        and existing["base"]["ref"] == base_ref
                        and existing["head"]["repo"]
                        and existing["head"]["repo"]["full_name"].lower() == repo.lower()
                    ):
                        return _proc(
                            cmd_list,
                            stdout=_http_bytes(
                                422,
                                "Unprocessable Entity",
                                {"message": "Validation Failed", "errors": [{"message": f"A pull request already exists for {repo}:{head_ref}"}]},
                            ),
                            rc=1,
                        )
                next_num = max(self.prs.get(repo, {}).keys(), default=0) + 1
                self._repo_id(repo)
                raw_pr = {
                    "number": next_num,
                    "title": str(body.get("title") or ""),
                    "body": "" if body.get("body") is None else str(body.get("body")),
                    "state": "open",
                    "merged": False,
                    "merged_at": None,
                    "mergeable": True,
                    "mergeable_state": "clean",
                    "draft": bool(body.get("draft", False)),
                    "auto_merge": None,
                    "html_url": f"https://github.com/{repo}/pull/{next_num}",
                    "head": {"sha": f"{next_num:040x}", "ref": head_ref, "repo": {"full_name": repo}},
                    "base": {"sha": "0" * 40, "ref": base_ref, "repo": {"full_name": repo}},
                }
                self.prs.setdefault(repo, {})[next_num] = raw_pr
                return _proc(cmd_list, stdout=_http_bytes(201, "Created", raw_pr), rc=0)
            req_state = qs.get("state", ["open"])[0]
            req_head = qs.get("head", [None])[0]
            req_base = qs.get("base", [None])[0]
            items = []
            for pr in sorted(self.prs.get(repo, {}).values(), key=lambda x: x["number"]):
                if req_state != "all" and pr["state"] != req_state:
                    continue
                if req_base is not None and pr["base"]["ref"] != req_base:
                    continue
                if req_head is not None:
                    head_owner = (pr["head"]["repo"]["full_name"].split("/", 1)[0] if pr["head"]["repo"] else "")
                    if f"{head_owner}:{pr['head']['ref']}" != req_head and pr["head"]["ref"] != req_head.split(":", 1)[-1]:
                        continue
                list_item = {k: v for k, v in pr.items() if k not in ("merged", "mergeable", "mergeable_state")}
                items.append(list_item)
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", items), rc=0)

        # GET repos/{o}/{r} (repo merge settings)
        if m := re.match(r"^repos/([^/]+/[^/]+)$", path):
            repo = m.group(1)
            settings = self.repo_settings.get(
                repo,
                {"full_name": repo, "allow_merge_commit": True, "allow_squash_merge": True, "allow_rebase_merge": True},
            )
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", settings), rc=0)

        # PUT repos/{o}/{r}/pulls/{num}/merge
        if m := re.match(r"^repos/([^/]+/[^/]+)/pulls/(\d+)/merge$", path):
            if method == "PUT":
                repo, num = m.group(1), int(m.group(2))
                pr = self.prs.get(repo, {}).get(num)
                if pr is None:
                    return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
                beh = self.pr_merge_behaviors.get((repo, num), {})
                if beh.get("merge_base_override"):
                    pr["base"]["ref"] = beh["merge_base_override"]
                    return _proc(cmd_list, stdout=_http_bytes(409, "Conflict", {"message": "Base branch was modified"}), rc=1)
                if beh.get("merge_rejected_queue"):
                    return _proc(cmd_list, stdout=_http_bytes(405, "Method Not Allowed", {"message": "Pull request must be merged via merge queue"}), rc=1)
                if beh.get("merge_queued"):
                    return _proc(cmd_list, stdout=_http_bytes(202, "Accepted", {"message": "Queued for merge"}), rc=0)
                if beh.get("merge_unknown_outcome"):
                    outcome = beh["merge_unknown_outcome"]
                    if outcome == "merged":
                        pr["state"] = "closed"
                        pr["merged"] = True
                        pr["merged_at"] = "2026-12-06T12:00:05Z"
                    elif outcome == "closed":
                        pr["state"] = "closed"
                        pr["merged"] = False
                    return _proc(cmd_list, stdout=_http_bytes(200, "OK", {"merged": False, "message": f"unknown ({outcome})"}), rc=0)
                if pr["state"] != "open" or pr["merged"]:
                    return _proc(cmd_list, stdout=_http_bytes(405, "Method Not Allowed", {"message": "Pull Request is not mergeable"}), rc=1)
                if (body or {}).get("sha") != pr["head"]["sha"]:
                    return _proc(cmd_list, stdout=_http_bytes(409, "Conflict", {"message": "Head branch was modified"}), rc=1)
                pr["state"] = "closed"
                pr["merged"] = True
                pr["merged_at"] = "2026-12-06T12:00:05Z"
                return _proc(
                    cmd_list,
                    stdout=_http_bytes(200, "OK", {"sha": pr["head"]["sha"], "merged": True, "message": "Pull Request successfully merged"}),
                    rc=0,
                )

        # GET / PATCH repos/{o}/{r}/pulls/{num}
        if m := re.match(r"^repos/([^/]+/[^/]+)/pulls/(\d+)$", path):
            repo, num = m.group(1), int(m.group(2))
            pr = self.prs.get(repo, {}).get(num)
            if pr is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Not Found"}), rc=1)
            if method == "GET":
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", pr), rc=0)
            if method == "PATCH":
                if body.get("state") == "closed":
                    pr["state"] = "closed"
                return _proc(cmd_list, stdout=_http_bytes(200, "OK", pr), rc=0)

        # GET repos/{o}/{r}/branches/{branch}
        if m := re.match(r"^repos/([^/]+/[^/]+)/branches/([^/]+)$", path):
            repo, br = m.group(1), unquote(m.group(2))
            obj = self.branches.get((repo, br))
            if obj is None:
                return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": "Branch not found"}), rc=1)
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", obj), rc=0)

        # GET repos/{o}/{r}/branches/{branch}/protection
        if m := re.match(r"^repos/([^/]+/[^/]+)/branches/([^/]+)/protection$", path):
            repo, br = m.group(1), unquote(m.group(2))
            prot = self.branch_protections.get((repo, br), 404)
            if isinstance(prot, int):
                return _proc(cmd_list, stdout=_http_bytes(prot, "Error", {"message": f"HTTP {prot}"}), rc=1)
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", prot), rc=0)

        # GET repos/{o}/{r}/rules/branches/{branch}
        if m := re.match(r"^repos/([^/]+/[^/]+)/rules/branches/([^/]+)$", path):
            repo, br = m.group(1), unquote(m.group(2))
            rules = self.branch_rules.get((repo, br), [])
            if isinstance(rules, int):
                return _proc(cmd_list, stdout=_http_bytes(rules, "Error", {"message": f"HTTP {rules}"}), rc=1)
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", rules), rc=0)

        # GET repos/{o}/{r}/commits/{sha}/check-runs
        if m := re.match(r"^repos/([^/]+/[^/]+)/commits/([^/]+)/check-runs$", path):
            repo, sha = m.group(1), unquote(m.group(2))
            runs = self.check_runs.get((repo, sha), [])
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", {"total_count": len(runs), "check_runs": runs}), rc=0)

        # GET repos/{o}/{r}/commits/{sha}/statuses
        if m := re.match(r"^repos/([^/]+/[^/]+)/commits/([^/]+)/statuses$", path):
            repo, sha = m.group(1), unquote(m.group(2))
            all_st = list(self.commit_statuses.get((repo, sha), []))
            page = int(qs.get("page", ["1"])[0])
            per_page = min(int(qs.get("per_page", ["100"])[0]), self.statuses_page_size)
            start = (page - 1) * per_page
            chunk = all_st[start : start + per_page]
            hdrs = {}
            if start + per_page < len(all_st):
                hdrs["Link"] = f'<https://api.github.com/repos/{repo}/commits/{sha}/statuses?per_page={per_page}&page={page + 1}>; rel="next"'
            return _proc(cmd_list, stdout=_http_bytes(200, "OK", chunk, headers=hdrs), rc=0)

        return _proc(cmd_list, stdout=_http_bytes(404, "Not Found", {"message": f"Unhandled mock route: {method} {path}"}), rc=1)


# ---------------------------------------------------------------------------
# 1. Shared ForgeContractMixin suite (full 14 members + 11 MergeStatus) on GitHubForge
# ---------------------------------------------------------------------------

class TestGitHubForgeContract(ForgeContractMixin, unittest.TestCase):
    """Run the entire backend-agnostic ForgeContractMixin against GitHubForge."""

    def setUp(self) -> None:
        self.server = MockGitHubServer(active_token="ghp_alice_contract_9999", active_login=self.default_owner())
        self.server.comments_page_size = 1  # Exercise multi-page repositories/<id> Link pagination

    def make_forge(self) -> GitHubForge:
        return GitHubForge(
            host="github.com",
            owner=self.default_owner(),
            runner=self.server,
            base_env={},
            retry_sleep=lambda _: None,
        )

    def expected_self_hydrated_prs(self) -> bool:
        return False

    def seed_pr(
        self,
        issue_ref: str,
        ua_key: str,
        *,
        repo: str,
        number: int,
        head: str,
        head_branch: str,
        base_branch: str,
        state: str = "open",
        conflict: bool = False,
        draft: bool = False,
        auto_merge: bool = False,
        queued: bool = False,
        is_fork: bool = False,
        required_ci: dict[str, str | None] | None = None,
        merge_base_override: str | None = None,
        merge_rejected_queue: bool = False,
        merge_queued: bool = False,
        merge_unknown_outcome: str | None = None,
    ) -> str:
        del issue_ref, ua_key
        return self.server.seed_pr(
            repo, number=number, head=head, head_branch=head_branch, base_branch=base_branch,
            state=state, conflict=conflict, draft=draft, auto_merge=auto_merge, queued=queued,
            is_fork=is_fork, required_ci=required_ci,
            merge_base_override=merge_base_override, merge_rejected_queue=merge_rejected_queue,
            merge_queued=merge_queued, merge_unknown_outcome=merge_unknown_outcome,
        )

    def seed_extra_pr(
        self,
        repo: str,
        *,
        number: int,
        head: str,
        head_branch: str,
        base_branch: str,
        state: str = "open",
        is_fork: bool = False,
    ) -> str:
        return self.server.seed_pr(
            repo, number=number, head=head, head_branch=head_branch, base_branch=base_branch,
            state=state, is_fork=is_fork,
        )

    def seed_comment_out_of_order(self, issue_ref: str) -> None:
        self.server.scramble_comments(issue_ref)


# ---------------------------------------------------------------------------
# 2. Real GitHub JSON fixture replay, pagination, PR retry & anti-fork tests
# ---------------------------------------------------------------------------

class TestGitHubForgeFixturesAndPagination(unittest.TestCase):
    def test_real_captured_fixtures_replay_issue_pr_and_ci(self) -> None:
        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            ep = cmd[-1]
            if ep == "user":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_USER_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/issues/4":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_ISSUE_4_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/issues/4/comments?per_page=100":
                hdrs = {"Link": '<https://api.github.com/repositories/1466854710/issues/4/comments?per_page=100&page=2>; rel="next"'}
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_ISSUE_4_COMMENTS_P1, headers=hdrs))
            if ep == "repositories/1466854710/issues/4/comments?per_page=100&page=2":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_ISSUE_4_COMMENTS_P2))
            if ep == "repos/xxn971205/xxn-lite-loop/pulls/28":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_PR_28_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/branches/main":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_BRANCH_MAIN_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/branches/main/protection":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_BRANCH_PROTECTION_MAIN_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/rules/branches/main":
                return _proc(cmd, stdout=_http_bytes(200, "OK", []))
            if ep == "repos/xxn971205/xxn-lite-loop/commits/ebb71d26393c3b205db77d5c306fc0ed148bd072/check-runs?per_page=100":
                return _proc(cmd, stdout=_http_bytes(200, "OK", REAL_PR_28_CHECK_RUNS_SAMPLE))
            if ep == "repos/xxn971205/xxn-lite-loop/commits/ebb71d26393c3b205db77d5c306fc0ed148bd072/statuses?per_page=100":
                return _proc(cmd, stdout=_http_bytes(200, "OK", []))
            raise AssertionError(f"unexpected endpoint: {ep}")

        forge = GitHubForge(owner="xxn971205", pinned_token="ghp_replay_1234", runner=runner, base_env={})
        self.assertEqual(forge.authenticated_user(), "xxn971205")

        issue = forge.get_issue("xxn971205/xxn-lite-loop#4")
        self.assertEqual(issue["ref"], "xxn971205/xxn-lite-loop#4")
        self.assertEqual([c["id"] for c in issue["comments"]], [7441136810, 7443701037])
        self.assertEqual(issue["comments"][0]["author"], "xxn971205")

        pr = forge.get_pr("xxn971205/xxn-lite-loop#4", "3.1#1", pr_id="xxn971205/xxn-lite-loop#28")
        assert pr is not None
        self.assertEqual(pr["pr"], "xxn971205/xxn-lite-loop#28")
        self.assertEqual(pr["state"], "merged")
        self.assertTrue(pr["merged"])
        self.assertTrue(forge.is_pr_merged("xxn971205/xxn-lite-loop#4", "3.1#1", pr_id="xxn971205/xxn-lite-loop#28"))

        ok, reason, detail = forge.check_pr_required_ci(
            "xxn971205/xxn-lite-loop#4", "3.1#1", pr_id="xxn971205/xxn-lite-loop#28",
        )
        self.assertTrue(ok, detail)
        self.assertIsNone(reason)

    def test_issues_endpoint_filters_out_pull_requests_and_null_body(self) -> None:
        pr_as_issue = {
            "number": 28,
            "title": "A pull request",
            "body": None,
            "state": "open",
            "labels": [{"name": "loop"}],
            "assignees": [{"login": "alice"}],
            "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/28"},
        }
        real_issue = {
            "number": 5,
            "title": "Real issue",
            "body": None,
            "state": "open",
            "labels": [{"name": "loop"}],
            "assignees": [{"login": "alice"}],
        }

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            ep = cmd[-1]
            if ep == "repos/o/r/issues/28":
                return _proc(cmd, stdout=_http_bytes(200, "OK", pr_as_issue))
            if ep.startswith("repos/o/r/issues?"):
                return _proc(cmd, stdout=_http_bytes(200, "OK", [pr_as_issue, real_issue]))
            if ep == "repos/o/r/issues/5/comments?per_page=100":
                return _proc(cmd, stdout=_http_bytes(200, "OK", []))
            raise AssertionError(f"unexpected endpoint: {ep}")

        forge = GitHubForge(owner="alice", pinned_token="ghp_test_1234", runner=runner, base_env={})
        with self.assertRaises(ForgeNotFoundError):
            forge.get_issue("o/r#28")

        listed = forge.list_loop_issues(["o/r"], "alice")
        self.assertEqual([iss["ref"] for iss in listed], ["o/r#5"])
        self.assertEqual(listed[0]["body"], "")

    def test_pagination_mid_page_error_and_malformed_next_abort_whole_call(self) -> None:
        for mode, expected_exc in (("mid_page_502", ForgeNetworkError), ("malformed_link", ForgeError)):
            with self.subTest(mode=mode):
                def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                    del kwargs
                    ep = cmd[-1]
                    if ep == "repos/o/r/issues/1":
                        return _proc(cmd, stdout=_http_bytes(200, "OK", {"number": 1, "title": "t", "body": "", "state": "open"}))
                    if ep == "repos/o/r/issues/1/comments?per_page=100":
                        link = (
                            '<https://api.github.com/repositories/77/issues/1/comments?page=2>; rel="next"'
                            if mode == "mid_page_502"
                            else 'https://api.github.com/repositories/77/issues/1/comments?page=2; rel="next"'
                        )
                        return _proc(cmd, stdout=_http_bytes(200, "OK", [{"id": 1, "user": {"login": "alice"}, "body": "p1"}], headers={"Link": link}))
                    if ep == "repositories/77/issues/1/comments?page=2":
                        return _proc(cmd, stdout=_http_bytes(502, "Bad Gateway", {"message": "upstream fail"}), rc=1)
                    raise AssertionError(f"unexpected endpoint: {ep}")

                forge = GitHubForge(owner="alice", pinned_token="ghp_tok_1", runner=runner, base_env={}, retry_sleep=lambda _: None)
                with self.assertRaises(expected_exc):
                    forge.get_issue("o/r#1")

    def test_get_pr_mergeable_none_bounded_retry_and_deleted_fork_rejection(self) -> None:
        calls = {"detail": 0, "sleeps": []}

        def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            del kwargs
            ep = cmd[-1]
            if ep == "repos/o/r/pulls/10":
                calls["detail"] += 1
                mergeable = None if calls["detail"] < 3 else False
                return _proc(cmd, stdout=_http_bytes(200, "OK", {
                    "number": 10, "state": "open", "merged": False, "mergeable": mergeable,
                    "mergeable_state": "dirty" if mergeable is False else "unknown",
                    "head": {"sha": "a" * 40, "ref": "feat", "repo": {"full_name": "O/R"}},
                    "base": {"ref": "loop/o+r-1"},
                }))
            if ep == "repos/o/r/pulls/11":
                return _proc(cmd, stdout=_http_bytes(200, "OK", {
                    "number": 11, "state": "open", "merged": False, "mergeable": True,
                    "head": {"sha": "b" * 40, "ref": "deleted-fork", "repo": None},
                    "base": {"ref": "loop/o+r-1"},
                }))
            if ep == "graphql":
                return _proc(cmd, stdout=_http_bytes(200, "OK", {
                    "data": {"repository": {"pr_10": {"number": 10, "mergeQueueEntry": None}}},
                }))
            raise AssertionError(f"unexpected endpoint: {ep}")

        forge = GitHubForge(
            owner="alice", pinned_token="ghp_tok_1", runner=runner, base_env={},
            mergeable_retries=2, retry_sleep=lambda s: calls["sleeps"].append(s),
        )
        from xxn_lite_loop.http_etag_cache import readonly_etag_cache_scope
        with readonly_etag_cache_scope(persist_writes=False):
            pr = forge.get_pr("o/r#1", "3.1#1", pr_id="o/r#10")
            self.assertEqual(forge.get_pr("o/r#1", "3.1#1", pr_id="o/r#10"), pr)
        assert pr is not None
        self.assertTrue(pr["conflict"])
        self.assertEqual(calls["detail"], 3)
        self.assertEqual(len(calls["sleeps"]), 2)

        # Deleted fork (head.repo=None) is strictly rejected
        self.assertIsNone(forge.get_pr("o/r#1", "3.2#1", pr_id="o/r#11"))
        self.assertEqual(forge.find_prs("o/r", pr_id="o/r#11"), [])

    def test_find_prs_separates_merged_from_closed_and_paginates_check_runs(self) -> None:
        server = MockGitHubServer()
        pr_closed = server.seed_pr("o/r", number=20, head="1" * 40, head_branch="b-closed", base_branch="loop/o+r-1", state="closed")
        pr_merged = server.seed_pr("o/r", number=21, head="2" * 40, head_branch="b-merged", base_branch="loop/o+r-1", state="merged")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        self.assertEqual([p["pr"] for p in forge.find_prs("o/r", state="closed")], [pr_closed])
        self.assertEqual([p["pr"] for p in forge.find_prs("o/r", state="merged")], [pr_merged])

        # Multi-page check-runs pagination collects page 2 failure
        sha = "3" * 40
        pr_ci = server.seed_pr("o/r", number=22, head=sha, head_branch="b-ci", base_branch="loop/o+r-1", state="open")

        def paginate_cr(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "GET" and ep == f"repos/o/r/commits/{sha}/check-runs?per_page=100":
                hdrs = {"Link": f'<https://api.github.com/repos/o/r/commits/{sha}/check-runs?per_page=100&page=2>; rel="next"'}
                return _proc(["gh"], stdout=_http_bytes(200, "OK", {
                    "total_count": 2,
                    "check_runs": [{"id": 1, "name": "lint", "status": "completed", "conclusion": "success", "app": {"id": 15368}}],
                }, headers=hdrs))
            if m == "GET" and ep == f"repos/o/r/commits/{sha}/check-runs?per_page=100&page=2":
                return _proc(["gh"], stdout=_http_bytes(200, "OK", {
                    "total_count": 2,
                    "check_runs": [{"id": 2, "name": "test", "status": "completed", "conclusion": "failure", "app": {"id": 15368}}],
                }))
            return None

        server.custom_handler = paginate_cr
        ok, reason, _ = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_ci)
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")


# ---------------------------------------------------------------------------
# 3. B4 source+App isolated CI evaluation & D1=A branch protection tests
# ---------------------------------------------------------------------------

class TestGitHubForgeCiIsolationAndD1(unittest.TestCase):
    def test_evaluate_github_ci_source_and_app_isolation_matrix(self) -> None:
        # 1. Unpinned required check: failing check_run is NEVER masked by passing commit_status
        ok, reason, _ = evaluate_github_ci(
            "o/r#1",
            [{"id": 10, "name": "ci", "status": "completed", "conclusion": "failure", "app": {"id": 15368}}],
            [{"id": 20, "context": "ci", "state": "success"}],
            required_checks=[RequiredCheckSpec("ci", None)],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # 2. Pinned app_id: passing check_run + FAILING same-name commit_status -> CI 不过
        ok, reason, _ = evaluate_github_ci(
            "o/r#1",
            [{"id": 10, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 15368}}],
            [{"id": 20, "context": "ci", "state": "failure"}],
            required_checks=[RequiredCheckSpec("ci", 15368)],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # 3. Pinned app_id: passing check_run + PENDING same-name commit_status -> CI 运行中
        ok, reason, _ = evaluate_github_ci(
            "o/r#1",
            [{"id": 10, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 15368}}],
            [{"id": 20, "context": "ci", "state": "pending"}],
            required_checks=[RequiredCheckSpec("ci", 15368)],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, CI_PENDING_REASON)

        # 4. Pinned app_id: status-only (no matching check_run) -> fail-closed 缺必需的 CI 结果
        ok, reason, detail = evaluate_github_ci(
            "o/r#1",
            [{"id": 10, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 99999}}],
            [{"id": 20, "context": "ci", "state": "success"}],
            required_checks=[RequiredCheckSpec("ci", 15368)],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "缺必需的 CI 结果")
        self.assertIn("commit_status_only", detail)

        # 5. Pinned app_id: matching check_run pass + passing commit_status -> pass
        ok, reason, _ = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 10, "name": "ci", "status": "completed", "conclusion": "failure", "app": {"id": 15368}},
                {"id": 11, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
            ],
            [{"id": 20, "context": "ci", "state": "success"}],
            required_checks=[RequiredCheckSpec("ci", 15368)],
        )
        self.assertTrue(ok)
        self.assertIsNone(reason)

        # 6. No required checks: all skipped -> 缺必需的 CI 结果; mixed pass+skipped -> pass
        ok_skip, reason_skip, _ = evaluate_github_ci(
            "o/r#1",
            [{"id": 1, "name": "job", "status": "completed", "conclusion": "skipped", "app": {"id": 15368}}],
            [],
        )
        self.assertFalse(ok_skip)
        self.assertEqual(reason_skip, "缺必需的 CI 结果")

        # 6b. Explicit required checks accept GitHub completed/skipped conclusion (B3)
        ok_req_skip, reason_req_skip, detail_req_skip = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 1, "name": "lint", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
                {"id": 2, "name": "deploy-if-changed", "status": "completed", "conclusion": "skipped", "app": {"id": 15368}},
            ],
            [],
            required_checks=[RequiredCheckSpec("lint", None), RequiredCheckSpec("deploy-if-changed", None)],
        )
        self.assertTrue(ok_req_skip, detail_req_skip)
        self.assertIsNone(reason_req_skip)

        ok_pin_skip, reason_pin_skip, detail_pin_skip = evaluate_github_ci(
            "o/r#1",
            [{"id": 3, "name": "deploy-if-changed", "status": "completed", "conclusion": "skipped", "app": {"id": 15368}}],
            [],
            required_checks=[RequiredCheckSpec("deploy-if-changed", 15368)],
        )
        self.assertTrue(ok_pin_skip, detail_pin_skip)
        self.assertIsNone(reason_pin_skip)

        # 7. Reverse-chronological commit_statuses (newest ID first, as GitHub returns) keeps highest ID
        ok_rev, reason_rev, _ = evaluate_github_ci(
            "o/r#1",
            [],
            [
                {"id": 500, "context": "deploy", "state": "success"},
                {"id": 400, "context": "deploy", "state": "failure"},
            ],
            required_checks=[RequiredCheckSpec("deploy", None)],
        )
        self.assertTrue(ok_rev)
        self.assertIsNone(reason_rev)

    def test_evaluate_github_ci_priority_aggregator_and_head_sha_isolation(self) -> None:
        head_a = "a" * 40
        head_old = "0" * 40

        # 1. Priority: failed > pending > missing when required_checks are mixed
        ok, reason, _ = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 1, "name": "lint", "status": "in_progress", "conclusion": None, "head_sha": head_a},
                {"id": 2, "name": "test", "status": "completed", "conclusion": "failure", "head_sha": head_a},
            ],
            [],
            required_checks=[
                RequiredCheckSpec("lint", None),
                RequiredCheckSpec("test", None),
                RequiredCheckSpec("summary", None),
            ],
            head_sha=head_a,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "CI 不过")

        # 2. Aggregator required check (e.g. CI Result) missing while sibling job on same head is running -> CI 运行中
        ok_agg, reason_agg, _ = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 10, "name": "Fast Gate", "status": "in_progress", "conclusion": None, "head_sha": head_a},
                {"id": 11, "name": "Build", "status": "completed", "conclusion": "success", "head_sha": head_a},
            ],
            [],
            required_checks=[RequiredCheckSpec("CI Result", None)],
            head_sha=head_a,
        )
        self.assertFalse(ok_agg)
        self.assertEqual(reason_agg, CI_PENDING_REASON)

        # 3. Once all sibling jobs finish and CI Result is still missing -> 缺必需的 CI 结果
        ok_done_miss, reason_done_miss, _ = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 10, "name": "Fast Gate", "status": "completed", "conclusion": "success", "head_sha": head_a},
                {"id": 11, "name": "Build", "status": "completed", "conclusion": "success", "head_sha": head_a},
            ],
            [],
            required_checks=[RequiredCheckSpec("CI Result", None)],
            head_sha=head_a,
        )
        self.assertFalse(ok_done_miss)
        self.assertEqual(reason_done_miss, "缺必需的 CI 结果")

        # 4. Stale head_sha check_runs and commit_statuses are ignored (never mask missing or pending)
        ok_stale, reason_stale, _ = evaluate_github_ci(
            "o/r#1",
            [
                {"id": 1, "name": "CI Result", "status": "completed", "conclusion": "success", "head_sha": head_old},
                {"id": 2, "name": "Other", "status": "in_progress", "conclusion": None, "head_sha": head_old},
            ],
            [{"id": 3, "context": "CI Result", "state": "success", "sha": head_old}],
            required_checks=[RequiredCheckSpec("CI Result", None)],
            head_sha=head_a,
        )
        self.assertFalse(ok_stale)
        self.assertEqual(reason_stale, "缺必需的 CI 结果")

        # 5. Through GitHubForge.check_pr_required_ci: stale check_run with mismatched head_sha is ignored
        server = MockGitHubServer()
        pr_id = server.seed_pr("o/r", number=88, head=head_a, head_branch="feat-88", base_branch="loop/o+r-1")
        server.branches[("o/r", "loop/o+r-1")] = {"name": "loop/o+r-1", "protected": False}
        server.branch_rules[("o/r", "loop/o+r-1")] = []
        server.check_runs[("o/r", head_a)] = [
            {"id": 1, "name": "CI Result", "status": "completed", "conclusion": "success", "head_sha": head_old, "app": {"id": 15368}},
        ]
        forge = GitHubForge(
            owner="alice",
            repos_config={"o/r": {"required_ci": ["CI Result"]}},
            runner=server,
            base_env={},
            retry_sleep=lambda _: None,
        )
        ok_f, reason_f, _ = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertFalse(ok_f)
        self.assertEqual(reason_f, "缺必需的 CI 结果")

    def test_paginated_page2_commit_status_and_branch_protection_d1_controls(self) -> None:
        server = MockGitHubServer()
        server.statuses_page_size = 1
        sha = "c" * 40
        pr_id = server.seed_pr(
            "o/r", number=7, head=sha, head_branch="feat-ci", base_branch="loop/o+r-1", state="open",
        )
        server.branches[("o/r", "loop/o+r-1")] = {"name": "loop/o+r-1", "protected": True}
        server.branch_protections[("o/r", "loop/o+r-1")] = {
            "required_status_checks": {
                "checks": [{"context": "page2-status", "app_id": -1}],
                "contexts": ["page2-status"],
            }
        }
        server.commit_statuses[("o/r", sha)] = [
            {"id": 1, "context": "other", "state": "success"},
            {"id": 2, "context": "page2-status", "state": "success"},
        ]

        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        ok, reason, detail = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertTrue(ok, detail)
        self.assertIsNone(reason)

        # D1=A Case 1: branch.protected=True + permission-hiding 404 on /protection MUST disable allow_no_ci
        server2 = MockGitHubServer()
        sha2 = "d" * 40
        pr2 = server2.seed_pr("o/r", number=8, head=sha2, head_branch="no-ci", base_branch="main", state="open")
        server2.branches[("o/r", "main")] = {"name": "main", "protected": True}
        server2.branch_protections[("o/r", "main")] = 404
        server2.branch_rules[("o/r", "main")] = []
        forge_protected = GitHubForge(
            owner="alice", repos_config={"o/r": {"allow_no_ci": True}},
            runner=server2, base_env={}, retry_sleep=lambda _: None,
        )
        ok_p, reason_p, _ = forge_protected.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr2)
        self.assertFalse(ok_p)
        self.assertEqual(reason_p, "缺必需的 CI 结果")

        # D1=A Case 2: branch.protected=False + rules 200 [] + allow_no_ci=True -> passes with 0 signals
        server2.branches[("o/r", "main")] = {"name": "main", "protected": False}
        ok_u, reason_u, _ = forge_protected.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr2)
        self.assertTrue(ok_u)
        self.assertIsNone(reason_u)

        # D1=A Case 3: branch.protected=False + non-empty ruleset (with integration_id) -> disables allow_no_ci & enforces pin
        server2.branch_rules[("o/r", "main")] = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "rule-check", "integration_id": 15368}]},
            }
        ]
        ok_r, reason_r, _ = forge_protected.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr2)
        self.assertFalse(ok_r)
        self.assertEqual(reason_r, "缺必需的 CI 结果")

        # D1=A Case 4: repos_config.required_ci non-empty with 0 signals -> fail-closed even when allow_no_ci=True (N2)
        forge_cfg_req_empty = GitHubForge(
            owner="alice",
            repos_config={"o/r": {"allow_no_ci": True, "required_ci": ["ci"]}},
            runner=server2, base_env={}, retry_sleep=lambda _: None,
        )
        server2.branches[("o/r", "main")] = {"name": "main", "protected": False}
        server2.branch_rules[("o/r", "main")] = []
        server2.check_runs[("o/r", sha2)] = []
        server2.commit_statuses[("o/r", sha2)] = []
        ok_cfg0, reason_cfg0, _ = forge_cfg_req_empty.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr2)
        self.assertFalse(ok_cfg0)
        self.assertEqual(reason_cfg0, "缺必需的 CI 结果")

        # D1=A Case 5: repos_config.required_ci with app_id enforced cleanly
        forge_cfg_req = GitHubForge(
            owner="alice",
            repos_config={"o/r": {"allow_no_ci": True, "required_ci": [{"name": "cfg-check", "app_id": 15368}]}},
            runner=server2, base_env={}, retry_sleep=lambda _: None,
        )
        server2.check_runs[("o/r", sha2)] = [
            {"id": 50, "name": "cfg-check", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
        ]
        ok_c, reason_c, _ = forge_cfg_req.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr2)
        self.assertTrue(ok_c)
        self.assertIsNone(reason_c)

    def test_b1_protected_branch_fallback_and_unverifiable_policy_fail_closed(self) -> None:
        server = MockGitHubServer()
        sha = "e" * 40
        pr_id = server.seed_pr("o/r", number=9, head=sha, head_branch="feat-b1", base_branch="main", state="open")
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        # 1. Classic protected branch + /protection 404, but GET /branches/{base} embeds required_status_checks.contexts
        server.branches[("o/r", "main")] = {
            "name": "main",
            "protected": True,
            "protection": {"enabled": True, "required_status_checks": {"contexts": ["release-check"]}},
        }
        server.branch_protections[("o/r", "main")] = 404
        server.branch_rules[("o/r", "main")] = []
        server.check_runs[("o/r", sha)] = [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
        ]
        ok1, reason1, detail1 = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertFalse(ok1)
        self.assertEqual(reason1, "缺必需的 CI 结果")
        self.assertIn("release-check", detail1)

        server.check_runs[("o/r", sha)].append(
            {"id": 2, "name": "release-check", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
        )
        ok1_pass, reason1_pass, detail1_pass = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertTrue(ok1_pass, detail1_pass)
        self.assertIsNone(reason1_pass)

        # 2. Protected branch + /protection 404 + GET /branches/{base} lacks readable protection.required_status_checks -> fail-closed even with lint=success
        server.branches[("o/r", "main")] = {"name": "main", "protected": True}
        server.branch_protections[("o/r", "main")] = 404
        server.branch_rules[("o/r", "main")] = []
        server.check_runs[("o/r", sha)] = [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success", "app": {"id": 15368}},
        ]
        ok2, reason2, _ = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertFalse(ok2)
        self.assertEqual(reason2, "缺必需的 CI 结果")

        # 3. /rules/branches/{base} returns 403 -> fail-closed even with lint=success
        server.branches[("o/r", "main")] = {"name": "main", "protected": False}
        server.branch_rules[("o/r", "main")] = 403
        ok3, reason3, _ = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertFalse(ok3)
        self.assertEqual(reason3, "缺必需的 CI 结果")

        # 4. GET /branches/{base} returns 404 -> fail-closed even with lint=success
        server.branches.pop(("o/r", "main"))
        server.branch_rules[("o/r", "main")] = []
        ok4, reason4, _ = forge.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pr_id)
        self.assertFalse(ok4)
        self.assertEqual(reason4, "缺必需的 CI 结果")

    def test_github_free_private_repo_rules_plan_403_positive_and_negative_matrix(self) -> None:
        plan_403_body = {
            "message": "Upgrade to GitHub Pro or make this repository public to enable this feature.",
            "documentation_url": "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch",
            "status": "403",
        }
        sha = "f" * 40
        pass_run = [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 15368}}]
        fail_run = [{"id": 2, "name": "ci", "status": "completed", "conclusion": "failure", "app": {"id": 15368}}]
        pending_run = [{"id": 3, "name": "ci", "status": "in_progress", "conclusion": None, "app": {"id": 15368}}]

        def _make_env(
            *,
            private: Any = True,
            protected: bool = False,
            rules_resp: subprocess.CompletedProcess[bytes] | None = None,
            repo_resp: subprocess.CompletedProcess[bytes] | None = None,
            check_runs: list[dict[str, Any]] | None = None,
            repos_config: Mapping[str, Mapping[str, Any]] | None = None,
        ) -> tuple[MockGitHubServer, GitHubForge, str]:
            srv = MockGitHubServer()
            pid = srv.seed_pr("o/r", number=71, head=sha, head_branch="feat-71", base_branch="main", state="open")
            srv.branches[("o/r", "main")] = {"name": "main", "protected": protected}
            if protected:
                srv.branch_protections[("o/r", "main")] = {"required_status_checks": {"contexts": []}}
            srv.repo_settings["o/r"] = {"full_name": "o/r", "private": private} if private is not None else {"full_name": "o/r"}
            srv.check_runs[("o/r", sha)] = list(check_runs or [])
            srv.commit_statuses[("o/r", sha)] = []

            def handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                del b, env
                if m == "GET" and ep == "repos/o/r/rules/branches/main" and rules_resp is not None:
                    return rules_resp
                if m == "GET" and ep == "repos/o/r" and repo_resp is not None:
                    return repo_resp
                return None

            srv.custom_handler = handler
            fg = GitHubForge(
                owner="alice",
                repos_config=repos_config,
                runner=srv,
                base_env={},
                retry_sleep=lambda _: None,
            )
            return srv, fg, pid

        def _repo_get_count(srv: MockGitHubServer) -> int:
            return sum(1 for c in srv.calls if c.get("method") == "GET" and c.get("endpoint") == "repos/o/r")

        # Baseline zero-overhead: normal repo with 200 [] rules never calls GET repos/{repo}
        srv_ok, fg_ok, pid_ok = _make_env(private=False, check_runs=pass_run)
        ok, reason, _ = fg_ok.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid_ok)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        self.assertEqual(_repo_get_count(srv_ok), 0)

        # (1) GitHub Free private repo + official plan 403 (with/without trailing dot, mixed case) + green CI -> pass
        for msg in (
            plan_403_body["message"],
            "Upgrade to GitHub Pro or make this repository public to enable this feature",
            "  UPGRADE TO GITHUB PRO OR MAKE THIS REPOSITORY PUBLIC TO ENABLE THIS FEATURE.  ",
        ):
            with self.subTest(plan_msg=msg):
                resp = _proc(["gh"], stdout=_http_bytes(403, "Forbidden", {**plan_403_body, "message": msg}), rc=1)
                srv, fg, pid = _make_env(private=True, rules_resp=resp, check_runs=pass_run)
                ok, reason, detail = fg.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid)
                self.assertTrue(ok, detail)
                self.assertIsNone(reason)
                self.assertEqual(_repo_get_count(srv), 1)

        # (2) GitHub Free private repo + official plan 403 + failing/missing/pending CI (allow_no_ci=False) -> reject
        plan_resp = _proc(["gh"], stdout=_http_bytes(403, "Forbidden", plan_403_body), rc=1)
        for case, runs, exp_reason in (
            ("ci_fail", fail_run, "CI 不过"),
            ("ci_missing", [], "缺必需的 CI 结果"),
            ("ci_pending", pending_run, CI_PENDING_REASON),
        ):
            with self.subTest(case=case):
                srv, fg, pid = _make_env(private=True, rules_resp=plan_resp, check_runs=runs)
                ok, reason, detail = fg.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid)
                self.assertFalse(ok)
                self.assertEqual(reason, exp_reason)
                self.assertNotIn("不可验证", detail)
                self.assertEqual(_repo_get_count(srv), 1)

        # (3) GitHub Free private repo + official plan 403 + allow_no_ci=True (free-private-repo mode)
        srv3a, fg3a, pid3a = _make_env(
            private=True, rules_resp=plan_resp, check_runs=[], repos_config={"o/r": {"allow_no_ci": True}},
        )
        ok3a, reason3a, detail3a = fg3a.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid3a)
        self.assertTrue(ok3a, detail3a)
        self.assertIsNone(reason3a)
        self.assertIn(ALLOW_NO_CI_DETAIL_MARKER, detail3a)
        self.assertEqual(_repo_get_count(srv3a), 1)

        # (3b) allow_no_ci=True but remote CI exists and fails -> still rejected
        _, fg3b, pid3b = _make_env(
            private=True, rules_resp=plan_resp, check_runs=fail_run, repos_config={"o/r": {"allow_no_ci": True}},
        )
        ok3b, reason3b, _ = fg3b.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid3b)
        self.assertFalse(ok3b)
        self.assertEqual(reason3b, "CI 不过")

        # (3c) allow_no_ci=True with explicit required_ci -> still enforced
        _, fg3c, pid3c = _make_env(
            private=True, rules_resp=plan_resp, check_runs=[],
            repos_config={"o/r": {"allow_no_ci": True, "required_ci": ["unit"]}},
        )
        ok3c, reason3c, detail3c = fg3c.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid3c)
        self.assertFalse(ok3c)
        self.assertEqual(reason3c, "缺必需的 CI 结果")
        self.assertIn("unit=missing", detail3c)

        # (4a) Non-plan 403 / loose substring / double dot / empty or non-JSON body / 404 -> strict fail-closed, 0 repo GETs
        bad_rules_resps = [
            ("integration_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", {"message": "Resource not accessible by integration"}), rc=1)),
            ("extra_suffix_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", {"message": plan_403_body["message"] + " extra"}), rc=1)),
            ("double_dot_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", {"message": plan_403_body["message"] + "."}), rc=1)),
            ("empty_body_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", ""), rc=1)),
            ("plain_text_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", plan_403_body["message"]), rc=1)),
            ("non_string_msg_403", _proc(["gh"], stdout=_http_bytes(403, "Forbidden", {"message": ["Upgrade"]}), rc=1)),
            ("status_404_same_msg", _proc(["gh"], stdout=_http_bytes(404, "Not Found", plan_403_body), rc=1)),
        ]
        for label, bad_resp in bad_rules_resps:
            with self.subTest(bad_rules=label):
                srv, fg, pid = _make_env(
                    private=True, rules_resp=bad_resp, check_runs=pass_run, repos_config={"o/r": {"allow_no_ci": True}},
                )
                ok, reason, detail = fg.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid)
                self.assertFalse(ok)
                self.assertEqual(reason, "缺必需的 CI 结果")
                self.assertIn("不可验证", detail)
                self.assertEqual(_repo_get_count(srv), 0)

        # (4b) Public repo (private=False) or non-bool/missing private -> strict fail-closed
        for priv_val in (False, None, "true", 1):
            with self.subTest(private=priv_val):
                srv, fg, pid = _make_env(
                    private=priv_val, rules_resp=plan_resp, check_runs=pass_run, repos_config={"o/r": {"allow_no_ci": True}},
                )
                ok, reason, detail = fg.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid)
                self.assertFalse(ok)
                self.assertEqual(reason, "缺必需的 CI 结果")
                self.assertIn("不可验证", detail)
                self.assertEqual(_repo_get_count(srv), 1)

        # (4c) Protected branch (protected=True) + plan 403 -> strict fail-closed, 0 repo GETs
        srv4c, fg4c, pid4c = _make_env(
            private=True, protected=True, rules_resp=plan_resp, check_runs=pass_run,
        )
        ok4c, reason4c, detail4c = fg4c.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid4c)
        self.assertFalse(ok4c)
        self.assertEqual(reason4c, "缺必需的 CI 结果")
        self.assertIn("不可验证", detail4c)
        self.assertEqual(_repo_get_count(srv4c), 0)

        # (4d) GET repos/{repo} fails (403 / 404 -> protection_unverifiable; 500 -> ForgeNetworkError)
        for status_code in (403, 404):
            with self.subTest(repo_meta_status=status_code):
                repo_err = _proc(["gh"], stdout=_http_bytes(status_code, "Error", {"message": "denied"}), rc=1)
                srv, fg, pid = _make_env(
                    private=True, rules_resp=plan_resp, repo_resp=repo_err, check_runs=pass_run,
                    repos_config={"o/r": {"allow_no_ci": True}},
                )
                ok, reason, detail = fg.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid)
                self.assertFalse(ok)
                self.assertEqual(reason, "缺必需的 CI 结果")
                self.assertIn("不可验证", detail)
                self.assertEqual(_repo_get_count(srv), 1)

        repo_500 = _proc(["gh"], stdout=_http_bytes(500, "Internal Server Error", {"message": "boom"}), rc=1)
        _, fg4e, pid4e = _make_env(private=True, rules_resp=plan_resp, repo_resp=repo_500, check_runs=pass_run)
        with self.assertRaises(ForgeNetworkError):
            fg4e.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid4e)

        # (4e) Rate-limit 403 still raises ForgeRateLimitError even if message matches
        rl_resp = _proc(
            ["gh"],
            stdout=_http_bytes(403, "Forbidden", plan_403_body, headers={"X-RateLimit-Remaining": "0"}),
            rc=1,
        )
        _, fg4f, pid4f = _make_env(private=True, rules_resp=rl_resp, check_runs=pass_run)
        with self.assertRaises(ForgeRateLimitError):
            fg4f.check_pr_required_ci("o/r#1", "3.1#1", repo="o/r", pr_id=pid4f)


# ---------------------------------------------------------------------------
# 4. B6 truncated writes, B7 credential pinning + receipt.py, partial update_issue, close_pr race, merge_pr stub
# ---------------------------------------------------------------------------

class TestGitHubForgeB6B7AndWriteEdgeCases(unittest.TestCase):
    def test_b6_truncated_201_bool_id_empty_200_and_204_404_label_delete(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={})
        iss = forge.create_issue("o/r", "B6 test", "body", "alice", labels=["loop", "loop:进行中", "biz"])
        ref = iss["ref"]

        # 1. Truncated 201 on add_comment -> ForgeNetworkError(sent=True)
        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(201, "Created", '{"id": 123'), rc=0)
            if (m == "POST" and ep.endswith("/comments")) else None
        )
        with self.assertRaises(ForgeNetworkError) as cm_trunc:
            forge.add_comment(ref, "hello", author="alice")
        self.assertIs(cm_trunc.exception.sent, True)

        # 2. Boolean id on add_comment -> ForgeNetworkError(sent=True)
        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(201, "Created", {"id": True, "user": {"login": "alice"}, "body": "x"}), rc=0)
            if (m == "POST" and ep.endswith("/comments")) else None
        )
        with self.assertRaises(ForgeNetworkError) as cm_bool:
            forge.add_comment(ref, "hello", author="alice")
        self.assertIs(cm_bool.exception.sent, True)

        # 3. Non-list JSON on POST .../labels -> ForgeNetworkError(sent=True)
        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(200, "OK", {"unexpected": "dict"}), rc=0)
            if (m == "POST" and ep.endswith("/labels")) else None
        )
        with self.assertRaises(ForgeNetworkError) as cm_nonlist:
            forge.update_issue(ref, labels=["loop", "loop:阶段交付"])
        self.assertIs(cm_nonlist.exception.sent, True)

        # 4. Empty HTTP 200 and unexpected 201 [] on DELETE .../labels/{name} -> ForgeNetworkError(sent=True) (N1)
        for status_code, reason_text, payload in ((200, "OK", ""), (201, "Created", []), (204, "No Content", "unexpected")):
            with self.subTest(delete_label_status=status_code):
                server.custom_handler = lambda m, ep, b, env, sc=status_code, rt=reason_text, pl=payload: (
                    _proc(["gh"], stdout=_http_bytes(sc, rt, pl), rc=0)
                    if (m == "DELETE" and "/labels/" in ep) else None
                )
                with self.assertRaises(ForgeNetworkError) as cm_bad_del:
                    forge.update_issue(ref, labels=["loop"])
                self.assertIs(cm_bad_del.exception.sent, True)

        # 5. HTTP 404 (with gh rc=1) on DELETE .../labels/{name} is idempotent success; 204 and 200 list are also success
        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(404, "Not Found", {"message": "Label does not exist"}), rc=1)
            if (m == "DELETE" and "/labels/" in ep) else None
        )
        updated_404 = forge.update_issue(ref, labels=["loop"])
        self.assertEqual(set(updated_404["labels"]), {"loop", "biz"})

        server.custom_handler = None
        updated_204 = forge.update_issue(ref, labels=["loop", "loop:进行中"])
        self.assertIn("loop:进行中", updated_204["labels"])
        updated_204_rm = forge.update_issue(ref, labels=["loop"])
        self.assertEqual(set(updated_204_rm["labels"]), {"loop", "biz"})

    def test_b6_multi_method_truncated_missing_key_and_bool_id_controls(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        iss = forge.create_issue("o/r", "Multi B6", "body", "alice", labels=["loop"])
        ref = iss["ref"]
        cmt = forge.add_comment(ref, "c1", author="alice")
        pr_id = server.seed_pr("o/r", number=55, head="f" * 40, head_branch="feat-b6", base_branch="main", state="open")

        cases: list[tuple[str, str, str, int, Any, Callable[[], Any]]] = [
            ("create_issue_trunc", "POST", "repos/o/r/issues", 201, '{"number": 9', lambda: forge.create_issue("o/r", "t", "b", "alice")),
            ("create_issue_missing_key", "POST", "repos/o/r/issues", 201, {"title": "t"}, lambda: forge.create_issue("o/r", "t", "b", "alice")),
            ("create_issue_bool_id", "POST", "repos/o/r/issues", 201, {"number": True, "title": "t"}, lambda: forge.create_issue("o/r", "t", "b", "alice")),
            ("update_comment_trunc", "PATCH", f"repos/o/r/issues/comments/{cmt['id']}", 200, '{"id": 1', lambda: forge.update_comment(ref, cmt["id"], "c2")),
            ("update_comment_missing_key", "PATCH", f"repos/o/r/issues/comments/{cmt['id']}", 200, {"body": "c2"}, lambda: forge.update_comment(ref, cmt["id"], "c2")),
            ("update_comment_bool_id", "PATCH", f"repos/o/r/issues/comments/{cmt['id']}", 200, {"id": False, "body": "c2"}, lambda: forge.update_comment(ref, cmt["id"], "c2")),
            ("update_issue_trunc", "PATCH", f"repos/o/r/issues/{iss['number']}", 200, '{"number": 1', lambda: forge.update_issue(ref, body="v2")),
            ("update_issue_missing_key", "PATCH", f"repos/o/r/issues/{iss['number']}", 200, {"body": "v2"}, lambda: forge.update_issue(ref, body="v2")),
            ("update_issue_bool_id", "PATCH", f"repos/o/r/issues/{iss['number']}", 200, {"number": True, "body": "v2"}, lambda: forge.update_issue(ref, body="v2")),
            ("close_pr_trunc", "PATCH", "repos/o/r/pulls/55", 200, '{"number": 55', lambda: forge.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id)),
            ("close_pr_missing_key", "PATCH", "repos/o/r/pulls/55", 200, {"number": 55}, lambda: forge.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id)),
            ("close_pr_bool_id", "PATCH", "repos/o/r/pulls/55", 200, {"number": True, "state": "closed"}, lambda: forge.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id)),
        ]
        for name, method, ep_match, status_code, payload, invoke in cases:
            with self.subTest(case=name):
                server.custom_handler = lambda m, ep, b, env, mm=method, em=ep_match, sc=status_code, pl=payload: (
                    _proc(["gh"], stdout=_http_bytes(sc, "OK", pl), rc=0) if (m == mm and ep == em) else None
                )
                with self.assertRaises(ForgeNetworkError) as cm:
                    invoke()
                self.assertIs(cm.exception.sent, True)
        server.custom_handler = None

    def test_b7_memory_pinned_token_immune_to_gh_auth_switch_and_unpinned_rechecks(self) -> None:
        tok_alice = "ghp_alice_pinned_secret_AAA"
        tok_bob = "ghp_bob_switched_secret_BBB"
        server = MockGitHubServer(active_token=tok_alice, active_login="alice")
        server.tokens[tok_bob] = "bob"

        forge = GitHubForge(owner="alice", runner=server, base_env={})
        iss = forge.create_issue("o/r", "Pin test", "body", "alice", labels=["loop"])

        # Simulate external terminal `gh auth switch` to bob
        server.active_cli_token = tok_bob
        c = forge.add_comment(iss["ref"], "still alice via pinned token", author="alice")
        self.assertEqual(c["author"], "alice")
        # Token never appears in argv and is injected via GH_TOKEN env
        for call in server.calls:
            self.assertNotIn(tok_alice, " ".join(call["cmd"]))
            self.assertNotIn(tok_bob, " ".join(call["cmd"]))
        last_post = [x for x in server.calls if x.get("method") == "POST" and x["endpoint"].endswith("/comments")][-1]
        self.assertEqual(last_post["env"].get("GH_TOKEN"), tok_alice)

        # After refresh(), re-resolved token picks up bob -> pre-write B7 blocks with zero writes!
        forge.refresh()
        writes_before = len([x for x in server.calls if x.get("method") in ("POST", "PATCH", "DELETE")])
        with self.assertRaises(ForgeAuthError):
            forge.add_comment(iss["ref"], "must not land", author="alice")
        writes_after = len([x for x in server.calls if x.get("method") in ("POST", "PATCH", "DELETE")])
        self.assertEqual(writes_before, writes_after)

        # Unpinned mode (resolve_token=False, pinned_token=None): re-checks GET user every write
        server.active_cli_token = tok_alice
        unpinned = GitHubForge(owner="alice", pinned_token=None, resolve_token=False, runner=server, base_env={})
        self.assertEqual(unpinned.authenticated_user(), "alice")
        server.active_cli_token = tok_bob
        with self.assertRaises(ForgeAuthError):
            unpinned.add_comment(iss["ref"], "blocked immediately")

    def test_b2_unpinned_rechecks_identity_before_every_subwrite_in_update_issue_and_close_pr(self) -> None:
        tok_alice = "ghp_alice_unpinned_AAA"
        tok_bob = "ghp_bob_unpinned_BBB"
        server = MockGitHubServer(active_token=tok_alice, active_login="alice")
        server.tokens[tok_bob] = "bob"
        unpinned = GitHubForge(
            owner="alice", pinned_token=None, resolve_token=False,
            runner=server, base_env={}, retry_sleep=lambda _: None,
        )
        iss = unpinned.create_issue("o/r", "B2 test", "body v1", "alice", labels=["loop", "loop:进行中"])
        ref = iss["ref"]

        # 1a. Switch active account to bob right after PATCH in update_issue(body=..., labels=...)
        def switch_after_patch(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "GET" and ep == "user" and any(c.get("method") == "PATCH" for c in server.calls):
                server.active_cli_token = tok_bob
            return None

        server.calls.clear()
        server.custom_handler = switch_after_patch
        with self.assertRaises(ForgeAuthError) as cm_upd:
            unpinned.update_issue(ref, body="body v2", labels=["loop", "loop:阶段交付"])
        self.assertIn("patch_issue:body", str(cm_upd.exception))
        label_writes = [
            c for c in server.calls
            if (c.get("method") == "POST" and str(c.get("endpoint", "")).endswith("/labels"))
            or (c.get("method") == "DELETE" and "/labels/" in str(c.get("endpoint", "")))
        ]
        self.assertEqual(label_writes, [])

        # 1b. Switch active account to bob right after POST .../labels -> DELETE must be 0 calls
        server.active_cli_token = tok_alice
        server.calls.clear()
        server.custom_handler = lambda m, ep, b, env: (
            setattr(server, "active_cli_token", tok_bob)
            if (m == "GET" and ep == "user" and any(c.get("method") == "POST" and str(c.get("endpoint", "")).endswith("/labels") for c in server.calls))
            else None
        )
        with self.assertRaises(ForgeAuthError) as cm_del:
            unpinned.update_issue(ref, body="body v3", labels=["loop", "loop:阶段交付"])
        self.assertIn("patch_issue:body", str(cm_del.exception))
        self.assertIn("add_labels:loop:阶段交付", str(cm_del.exception))
        del_writes = [c for c in server.calls if c.get("method") == "DELETE" and "/labels/" in str(c.get("endpoint", ""))]
        self.assertEqual(del_writes, [])

        # 2. Switch active account to bob during get_pr inside close_pr -> PATCH pulls/{num} must be 0 calls
        server.custom_handler = None
        server.active_cli_token = tok_alice
        pr_id = server.seed_pr("o/r", number=61, head="a" * 40, head_branch="feat-b2", base_branch="main", state="open")

        def switch_after_get_pr(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "GET" and ep == "user" and any(c.get("method") == "GET" and c.get("endpoint") == "repos/o/r/pulls/61" for c in server.calls):
                server.active_cli_token = tok_bob
            return None

        server.calls.clear()
        server.custom_handler = switch_after_get_pr
        with self.assertRaises(ForgeAuthError):
            unpinned.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id, reason="obsolete")
        patch_pulls = [c for c in server.calls if c.get("method") == "PATCH" and c.get("endpoint") == "repos/o/r/pulls/61"]
        self.assertEqual(patch_pulls, [])

        # 2b. Happy-path unpinned close_pr verifies owner via GET /user exactly once (right before PATCH)
        server.custom_handler = None
        server.active_cli_token = tok_alice
        server.calls.clear()
        closed_res = unpinned.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id, reason="obsolete")
        self.assertTrue(closed_res.closed)
        user_gets = [c for c in server.calls if c.get("method") == "GET" and c.get("endpoint") == "user"]
        self.assertEqual(len(user_gets), 1, f"Expected single GET /user in close_pr, got {user_gets}")

    def test_b7_pre_write_mismatch_zero_writes_and_post_write_author_mismatch_with_receipt(self) -> None:
        server = MockGitHubServer(active_token="ghp_alice_tok_777", active_login="alice")
        forge = GitHubForge(owner="alice", runner=server, base_env={})
        iss = forge.create_issue("o/r", "B7 receipt test", "body", "alice", labels=["loop"])
        ref = iss["ref"]

        # Pre-write author mismatch (author="bob" != owner="alice") -> zero remote POST
        posts_before = len([x for x in server.calls if x.get("method") == "POST"])
        with self.assertRaises(ForgeAuthError):
            forge.add_comment(ref, "wrong explicit author", author="bob")
        self.assertEqual(len([x for x in server.calls if x.get("method") == "POST"]), posts_before)

        # End-to-end receipt.py integration when post-write comment lands under wrong author
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".xxn-loop"
            for role in ("搭档", "调度", "巡检"):
                (home / "roles" / role).mkdir(parents=True, exist_ok=True)
            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            cfg = {"owner": "alice", "repos": ["o/r"]}
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                stage_dir = Path(str(default_workdir(iss, "3.1", 1, repos=["o/r"])))
                stage_dir.mkdir(parents=True, exist_ok=True)
                record_entry(
                    forge, cfg, ref, "intake",
                    {"key": "intake:1", "stage": "", "refs": [], "owner": "alice", "source": "用户", "repos": ["o/r"], "brought": []},
                    "intake", cwd=str(home / "roles" / "搭档"), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, ref, "run",
                    {"key": "run:1", "stage": "", "refs": [], "state": "on"},
                    "go", cwd=str(home / "roles" / "搭档"), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, ref, "plan",
                    {
                        "key": "plan:v1", "stage": "", "refs": [], "version": 1, "tier": "直行",
                        "gates": {"进入阶段交付": "自动", "进入环境验证": "自动"},
                        "stages": [{"id": "3.1", "name": "实现", "task": "t", "done_when": ["d"], "repo": "o/r"}],
                    },
                    "plan", cwd=str(home / "roles" / "搭档"), write_log=wl, skip_sync=True,
                )
                record_entry(
                    forge, cfg, ref, "brief",
                    {
                        "key": "brief:3.1#1", "stage": "3.1", "attempt": 1, "refs": [], "title": "s1",
                        "session": "阶段", "workdir": str(stage_dir), "done_when": ["d"],
                    },
                    "brief", cwd=str(home / "roles" / "调度"), write_log=wl, skip_sync=True,
                )
                rcpt_file = stage_dir / "receipt.md"
                rcpt_file.write_text(
                    "---\nstatus: 卡住\nreason: 卡住\nchecks:\n  - id: C1\n    ok: false\n    evidence: blocked\n---\n正文\n",
                    encoding="utf-8",
                )
                fq_brief = f"{ref}:brief:3.1#1"

                # Simulate platform returning wrong comment author after POST landed
                server.override_comment_author = "evil-bot"
                prev_cwd = os.getcwd()
                try:
                    os.chdir(stage_dir)
                    args = argparse.Namespace(brief=fq_brief, file=str(rcpt_file))
                    with self.assertRaises(CommitStageError) as cm_rc4:
                        receipt_mod.cmd_receipt(
                            args, forge, cfg, write_log=wl, host_store=UnavailableHostSessionStore(),
                        )
                finally:
                    os.chdir(prev_cwd)
                    server.override_comment_author = None

                self.assertEqual(cm_rc4.exception.exit_code, 4)
                self.assertIsInstance(cm_rc4.exception.cause, ForgeAuthorMismatchError)
                self.assertEqual(len(cm_rc4.exception.landed_comment_ids), 1)
                bad_cid = cm_rc4.exception.landed_comment_ids[0]
                self.assertIn(f"loop void --issue {ref} --comment {bad_cid}", cm_rc4.exception.recovery)
                self.assertFalse((home / "receipt-intents").exists())

                post_before_retry = sum(
                    1 for c in server.calls if c.get("method") == "POST" and "/comments" in str(c.get("endpoint", ""))
                )
                prev_cwd2 = os.getcwd()
                os.chdir(stage_dir)
                try:
                    with self.assertRaises(CommitStageError) as cm_retry:
                        receipt_mod.cmd_receipt(
                            argparse.Namespace(
                                brief=fq_brief, file=str(rcpt_file), design_file=None,
                                max_chars=None, detail_link=None, companion_out=None, refs="",
                            ),
                            forge,
                            cfg,
                            write_log=wl,
                            host_store=UnavailableHostSessionStore(),
                        )
                finally:
                    os.chdir(prev_cwd2)
                self.assertEqual(cm_retry.exception.exit_code, 4)
                post_after_retry = sum(
                    1 for c in server.calls if c.get("method") == "POST" and "/comments" in str(c.get("endpoint", ""))
                )
                self.assertEqual(post_after_retry, post_before_retry)

    def test_update_issue_partial_failure_preserves_error_class_and_reports_progress(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={})
        iss = forge.create_issue("o/r", "Partial", "body v1", "alice", labels=["loop", "loop:进行中"])
        ref = iss["ref"]

        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(429, "Too Many Requests", {"message": "rate limit"}, headers={"Retry-After": "10"}), rc=1)
            if (m == "DELETE" and "/labels/" in ep) else None
        )
        with self.assertRaises(ForgeRateLimitError) as cm:
            forge.update_issue(ref, body="body v2", labels=["loop", "loop:阶段交付"])
        self.assertTrue(cm.exception.retryable)
        self.assertIs(cm.exception.sent, False)
        self.assertIn("patch_issue:body", str(cm.exception))
        self.assertIn("add_labels:loop:阶段交付", str(cm.exception))

    def test_close_pr_race_reclassification_and_merge_pr_not_open(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={})
        iss = forge.create_issue("o/r", "Race", "body", "alice", labels=["loop"])
        ref = iss["ref"]
        pr_id = server.seed_pr("o/r", number=41, head="a" * 40, head_branch="feat-race", base_branch="loop/o+r-1", state="open")

        def race_patch(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "PATCH" and ep == "repos/o/r/pulls/41":
                server.prs["o/r"][41]["state"] = "closed"
                server.prs["o/r"][41]["merged"] = True
                server.prs["o/r"][41]["merged_at"] = "2026-12-06T12:00:00Z"
                return _proc(["gh"], stdout=_http_bytes(422, "Unprocessable Entity", {"message": "Pull request already merged"}), rc=1)
            return None

        server.custom_handler = race_patch
        res = forge.close_pr(ref, "3.1#1", repo="o/r", pr_id=pr_id, reason="obsolete")
        self.assertIsInstance(res, ClosePrResult)
        self.assertFalse(res.closed)
        self.assertEqual(res.status, "already_merged")

        merge_res = forge.merge_pr(
            ref, "3.1#1", repo="o/r", pr_id=pr_id,
            expected_head="a" * 40, expected_base_branch="loop/o+r-1",
        )
        self.assertFalse(merge_res.merged)
        self.assertEqual(merge_res.status, "not_open")

    def test_create_pr_anti_fork_owner_check_and_body_roundtrip(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={})

        # Normal creation sends draft=False and preserves body
        pr = forge.create_pr(
            "o/r",
            head_branch="loopwork/o+r-1-3.1-r1",
            base_branch="loop/o+r-1-main",
            title="阶段 3.1",
            body="实现说明\n\nLoop: o/r#1",
        )
        self.assertEqual(pr["pr"], "o/r#1")
        self.assertEqual(pr["body"], "实现说明\n\nLoop: o/r#1")
        self.assertFalse(pr["draft"])
        post_calls = [c for c in server.calls if c.get("method") == "POST" and c.get("endpoint") == "repos/o/r/pulls"]
        self.assertEqual(len(post_calls), 1)
        self.assertIs(post_calls[0]["body"]["draft"], False)

        # Fork PR returned by server is rejected with ForgeConflictError
        def fork_resp(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            del b, env
            if m == "POST" and ep == "repos/o/r/pulls":
                raw = {
                    "number": 99,
                    "state": "open",
                    "draft": False,
                    "body": "Loop: o/r#1",
                    "html_url": "https://github.com/o/r/pull/99",
                    "head": {"sha": "a" * 40, "ref": "loopwork/o+r-1-3.2-r1", "repo": {"full_name": "evil/r"}},
                    "base": {"sha": "0" * 40, "ref": "loop/o+r-1-main", "repo": {"full_name": "o/r"}},
                }
                return _proc(["gh"], stdout=_http_bytes(201, "Created", raw), rc=0)
            return None

        server.custom_handler = fork_resp
        with self.assertRaises(ForgeConflictError):
            forge.create_pr(
                "o/r",
                head_branch="loopwork/o+r-1-3.2-r1",
                base_branch="loop/o+r-1-main",
                title="Fork response",
                body="Loop: o/r#1",
            )

        # B7 owner mismatch blocks before POST
        server.custom_handler = None
        wrong_owner_forge = GitHubForge(owner="bob", runner=server, base_env={})
        with self.assertRaises(ForgeAuthError):
            wrong_owner_forge.create_pr(
                "o/r",
                head_branch="loopwork/o+r-1-3.3-r1",
                base_branch="loop/o+r-1-main",
                title="Wrong owner",
                body="Loop: o/r#1",
            )

    def test_github_queued_pr_detected_via_graphql_with_null_auto_merge(self) -> None:
        """GitHub REST omits merge queue state (`auto_merge=None`); GraphQL `mergeQueueEntry` must hydrate `queued=True`."""
        server = MockGitHubServer()
        server.seed_pr(
            "o/r",
            number=65880,
            head="a" * 40,
            head_branch="loopwork/o+r-1-3.1-r1",
            base_branch="loop/o+r-1-main",
            state="open",
            auto_merge=False,
            queued=True,
            body="Loop: o/r#1",
        )
        server.seed_pr(
            "o/r",
            number=65881,
            head="b" * 40,
            head_branch="loopwork/o+r-1-3.2-r1",
            base_branch="loop/o+r-1-main",
            state="open",
            auto_merge=False,
            queued=False,
            body="Loop: o/r#1",
        )
        server.seed_pr(
            "o/r",
            number=65882,
            head="c" * 40,
            head_branch="loopwork/o+r-1-3.3-r1",
            base_branch="loop/o+r-1-main",
            state="closed",
            queued=True,
        )
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        # find_prs batches open PRs into a single GraphQL query and detects queued=True despite auto_merge=False
        server.calls.clear()
        open_prs = forge.find_prs("o/r", state="open")
        by_id = {p["pr"]: p for p in open_prs}
        self.assertIs(by_id["o/r#65880"]["auto_merge"], False)
        self.assertIs(by_id["o/r#65880"]["queued"], True)
        self.assertIs(by_id["o/r#65881"]["queued"], False)
        gql_calls = [c for c in server.calls if c.get("method") == "POST" and c.get("endpoint") == "graphql"]
        self.assertEqual(len(gql_calls), 1, f"expected single batched GraphQL query, got {gql_calls}")

        # get_pr (by branch and by pr_id) also hydrates queued=True with at most 1 GraphQL call
        server.calls.clear()
        pr_by_branch = forge.get_pr(
            "o/r#1", "3.1#1", repo="o/r", branch="loopwork/o+r-1-3.1-r1", base_branch="loop/o+r-1-main"
        )
        assert pr_by_branch is not None
        self.assertIs(pr_by_branch["queued"], True)
        gql_calls_get = [c for c in server.calls if c.get("method") == "POST" and c.get("endpoint") == "graphql"]
        self.assertEqual(len(gql_calls_get), 1)

        # Closed/merged PRs issue zero GraphQL calls
        server.calls.clear()
        closed_prs = forge.find_prs("o/r", state="closed")
        self.assertEqual(len(closed_prs), 1)
        self.assertFalse(any(c.get("endpoint") == "graphql" for c in server.calls))

    def test_github_graphql_merge_queue_errors_fail_closed_and_old_ghes_fallback(self) -> None:
        server = MockGitHubServer()
        server.seed_pr(
            "o/r",
            number=70,
            head="d" * 40,
            head_branch="loopwork/o+r-1-3.1-r1",
            base_branch="loop/o+r-1-main",
            state="open",
            auto_merge=False,
            queued=True,
        )
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        # 1. GraphQL 500 fails closed with sent=False
        server.custom_handler = lambda m, ep, b, env: (
            _proc(["gh"], stdout=_http_bytes(502, "Bad Gateway", {"message": "upstream failure"}), rc=1)
            if (m == "POST" and ep == "graphql") else None
        )
        with self.assertRaises(ForgeNetworkError) as cm_502:
            forge.find_prs("o/r", state="open")
        self.assertIs(cm_502.exception.sent, False)

        # 2. GraphQL RATE_LIMITED fails closed with ForgeRateLimitError(sent=False)
        server.custom_handler = lambda m, ep, b, env: (
            _proc(
                ["gh"],
                stdout=_http_bytes(200, "OK", {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}),
                rc=0,
            )
            if (m == "POST" and ep == "graphql") else None
        )
        with self.assertRaises(ForgeRateLimitError) as cm_rl:
            forge.find_prs("o/r", state="open")
        self.assertIs(cm_rl.exception.sent, False)

        # 3. Older GHES schema without mergeQueueEntry degrades cleanly to queued=False
        server.custom_handler = lambda m, ep, b, env: (
            _proc(
                ["gh"],
                stdout=_http_bytes(
                    200,
                    "OK",
                    {
                        "errors": [
                            {
                                "extensions": {"code": "undefinedField"},
                                "message": "Field 'mergeQueueEntry' doesn't exist on type 'PullRequest'",
                            }
                        ]
                    },
                ),
                rc=0,
            )
            if (m == "POST" and ep == "graphql") else None
        )
        prs_ghes = forge.find_prs("o/r", state="open")
        self.assertEqual(len(prs_ghes), 1)
        self.assertIs(prs_ghes[0]["queued"], False)


class TestGitHubRefreshCacheRetryAndBoundedConcurrency(unittest.TestCase):
    def test_te2_refresh_retains_auth_user_on_same_token_and_clears_on_change_or_logout(self) -> None:
        tok_alice = "ghp_te2_alice_1111"
        tok_bob = "ghp_te2_bob_2222"
        server = MockGitHubServer(active_token=tok_alice, active_login="alice")
        server.tokens[tok_bob] = "bob"
        server.repo_settings["o/r"] = {"allow_merge_commit": False, "allow_squash_merge": True}
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)

        iss = forge.create_issue("o/r", "TE2", "body", "alice", labels=["loop"])
        self.assertEqual(forge._resolve_merge_method("o/r"), "squash")
        self.assertEqual(forge._repo_merge_methods.get("o/r"), "squash")
        user_gets_before = sum(1 for c in server.calls if c.get("method") == "GET" and c.get("endpoint") == "user")
        self.assertEqual(user_gets_before, 1)

        # Same non-empty pinned_token: refresh() keeps _auth_user (0 extra GET /user) but clears _repo_merge_methods
        forge.refresh()
        self.assertEqual(forge._repo_merge_methods, {})
        self.assertEqual(forge.authenticated_user(), "alice")
        forge.add_comment(iss["ref"], "after same-token refresh", author="alice")
        user_gets_after_same = sum(1 for c in server.calls if c.get("method") == "GET" and c.get("endpoint") == "user")
        self.assertEqual(user_gets_after_same, 1)

        # Switched CLI token: refresh() clears _auth_user -> next write re-queries GET /user and blocks with 0 writes
        server.active_cli_token = tok_bob
        forge.refresh()
        writes_before = sum(1 for c in server.calls if c.get("method") in ("POST", "PATCH", "DELETE", "PUT"))
        with self.assertRaises(ForgeAuthError):
            forge.add_comment(iss["ref"], "must not land", author="alice")
        self.assertEqual(
            sum(1 for c in server.calls if c.get("method") in ("POST", "PATCH", "DELETE", "PUT")),
            writes_before,
        )
        self.assertEqual(
            sum(1 for c in server.calls if c.get("method") == "GET" and c.get("endpoint") == "user"),
            2,
        )

        # Logout (empty token): refresh() clears _auth_user -> re-queries and fails with 0 writes
        server.active_cli_token = tok_alice
        forge.refresh()
        self.assertEqual(forge.authenticated_user(), "alice")
        server.active_cli_token = ""
        forge.refresh()
        writes_before_logout = sum(1 for c in server.calls if c.get("method") in ("POST", "PATCH", "DELETE", "PUT"))
        with self.assertRaises(ForgeAuthError):
            forge.add_comment(iss["ref"], "must not land logged out", author="alice")
        self.assertEqual(
            sum(1 for c in server.calls if c.get("method") in ("POST", "PATCH", "DELETE", "PUT")),
            writes_before_logout,
        )

    def test_te2_te5_unpinned_merge_final_get_503_backoff_switch_blocks_with_zero_puts(self) -> None:
        sha = "a" * 40
        base = "loop/o+r-1-main"
        for mode in ("merge_pr", "merge_mainline_pr"):
            with self.subTest(mode=mode):
                tok_alice = "ghp_unpinned_alice_503"
                tok_bob = "ghp_unpinned_bob_503"
                server = MockGitHubServer(active_token=tok_alice, active_login="alice")
                server.tokens[tok_bob] = "bob"
                server.repo_settings["o/r"] = {"default_branch": "main", "allow_merge_commit": True}
                pr_get_count = 0
                sleeps: list[float] = []

                def on_sleep(secs: float) -> None:
                    sleeps.append(secs)
                    server.active_cli_token = tok_bob

                forge = GitHubForge(
                    owner="alice", pinned_token=None, resolve_token=False,
                    runner=server, base_env={}, retry_sleep=on_sleep,
                )
                iss = forge.create_issue("o/r", f"Switch503-{mode}", "body", "alice", labels=["loop"])
                pr_id = server.seed_pr(
                    "o/r",
                    number=91,
                    head=sha,
                    head_branch=base if mode == "merge_mainline_pr" else "loopwork/o+r-1-3.1-r1",
                    base_branch="main" if mode == "merge_mainline_pr" else base,
                    state="open",
                )

                def flaky_final_get(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                    nonlocal pr_get_count
                    del b, env
                    if m == "GET" and ep == "repos/o/r/pulls/91":
                        pr_get_count += 1
                        if pr_get_count == 1:
                            return _proc(["gh"], stdout=_http_bytes(503, "Service Unavailable", {"message": "transient"}), rc=1)
                    return None

                server.custom_handler = flaky_final_get
                with self.assertRaises(ForgeAuthError):
                    if mode == "merge_pr":
                        forge.merge_pr(iss["ref"], "3.1#1", repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                    else:
                        forge.merge_mainline_pr(iss["ref"], repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch="main")

                self.assertEqual(len(sleeps), 1)
                self.assertEqual(pr_get_count, 1)
                self.assertEqual([c for c in server.calls if c.get("method") == "PUT"], [])

    def test_te6_github_writes_graphql_and_merge_put_never_retry_on_502_503_eof(self) -> None:
        sha = "b" * 40
        base = "loop/o+r-1-main"
        server = MockGitHubServer()
        server.repo_settings["o/r"] = {"default_branch": "main", "allow_merge_commit": True}
        sleeps: list[float] = []
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=sleeps.append)
        iss = forge.create_issue("o/r", "TE6", "body", "alice", labels=["loop"])
        pr_base = server.seed_pr("o/r", number=41, head=sha, head_branch="loopwork/o+r-1-3.1-r1", base_branch=base, state="open")
        pr_main = server.seed_pr("o/r", number=42, head=sha, head_branch=base, base_branch="main", state="open")

        def fail_once_resp(fail_kind: str) -> subprocess.CompletedProcess[bytes]:
            if fail_kind == "eof":
                return _proc(["gh"], stderr=b'Post "https://api.github.com/x": EOF', rc=1)
            return _proc(["gh"], stdout=_http_bytes(int(fail_kind), "Err", {"message": "upstream"}), rc=1)

        ops = [
            ("add_comment", "POST", f"repos/o/r/issues/{iss['number']}/comments", lambda: forge.add_comment(iss["ref"], "hi", author="alice")),
            ("update_issue", "PATCH", f"repos/o/r/issues/{iss['number']}", lambda: forge.update_issue(iss["ref"], body="new")),
            ("graphql", "POST", "graphql", lambda: forge.find_prs("o/r", state="open")),
            ("merge_pr_put", "PUT", "repos/o/r/pulls/41/merge", lambda: forge.merge_pr(iss["ref"], "3.1#1", repo="o/r", pr_id=pr_base, expected_head=sha, expected_base_branch=base)),
            ("merge_mainline_put", "PUT", "repos/o/r/pulls/42/merge", lambda: forge.merge_mainline_pr(iss["ref"], repo="o/r", pr_id=pr_main, expected_head=sha, expected_base_branch="main")),
        ]
        for label, target_method, target_ep, invoke in ops:
            for fail_kind in ("502", "503", "eof"):
                with self.subTest(op=label, fail_kind=fail_kind):
                    sleeps.clear()
                    hit_count = 0

                    def _handler(m: str, ep: str, b: Any, env: dict[str, str], *, tm: str = target_method, tep: str = target_ep, fk: str = fail_kind) -> subprocess.CompletedProcess[bytes] | None:
                        nonlocal hit_count
                        del b, env
                        if m == tm and ep == tep:
                            hit_count += 1
                            return fail_once_resp(fk)
                        return None

                    server.custom_handler = _handler
                    with self.assertRaises(ForgeNetworkError) as cm:
                        invoke()
                    expected_calls = 3 if label == "graphql" else 1
                    self.assertEqual(hit_count, expected_calls)
                    self.assertEqual(len(sleeps), 2 if label == "graphql" else 0)
                    if label == "graphql":
                        self.assertIs(cm.exception.sent, False)
                    else:
                        self.assertIsNone(cm.exception.sent)

    def test_te4_github_and_multirepo_list_loop_issues_bounded_concurrency_and_order(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        created_refs: list[str] = []
        for idx in range(6):
            iss = forge.create_issue("o/r", f"Issue {idx}", f"body {idx}", "alice", labels=["loop"])
            forge.add_comment(iss["ref"], f"comment for {idx}", author="alice")
            created_refs.append(iss["ref"])

        # Measure real concurrent peak across comment fetches in single-repo list_loop_issues
        lock = threading.Lock()
        active = 0
        peak = 0
        barrier = threading.Barrier(4, timeout=3.0)
        entered = 0

        def delayed_comments(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal active, peak, entered
            del b, env
            if m == "GET" and "/comments" in ep:
                with lock:
                    active += 1
                    peak = max(peak, active)
                    entered += 1
                    should_wait = entered <= 4
                try:
                    if should_wait:
                        barrier.wait()
                    time.sleep(0.02)
                finally:
                    with lock:
                        active -= 1
            return None

        server.custom_handler = delayed_comments
        listed = forge.list_loop_issues(["o/r"], "alice", include_comments=True)
        self.assertEqual([iss["ref"] for iss in listed], created_refs)
        self.assertEqual([iss["comments"][0]["body"] for iss in listed], [f"comment for {i}" for i in range(6)])
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 4)

        # MultiRepoForge.list_loop_issues across 4 repos: 2 <= peak <= 4, nested comments stay <= 4, order preserved
        multi_server = MockGitHubServer()
        repos = [f"o/r{i}" for i in range(4)]
        cfg = {"owner": "alice", "repos": repos, "forge": "github"}
        router, _ = create_multi_repo_forge(cfg, default_forge="github", runner=multi_server, base_env={}, retry_sleep=lambda _: None)
        for r in repos:
            for j in range(2):
                iss = router.create_issue(r, f"{r}#{j}", "b", "alice", labels=["loop"])
                router.add_comment(iss["ref"], f"c-{r}-{j}", author="alice")

        m_lock = threading.Lock()
        m_active = 0
        m_peak = 0
        m_barrier = threading.Barrier(4, timeout=3.0)
        m_list_entered = 0

        def multi_delay(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal m_active, m_peak, m_list_entered
            del b, env
            if m == "GET" and "/issues" in ep:
                with m_lock:
                    m_active += 1
                    m_peak = max(m_peak, m_active)
                    is_list = "/comments" not in ep
                    wait_now = False
                    if is_list:
                        m_list_entered += 1
                        wait_now = m_list_entered <= 4
                try:
                    if wait_now:
                        m_barrier.wait()
                    time.sleep(0.015)
                finally:
                    with m_lock:
                        m_active -= 1
            return None

        multi_server.custom_handler = multi_delay
        all_issues = router.list_loop_issues(repos, "alice", include_comments=True)
        self.assertEqual(
            [(iss["repo"], iss["title"], iss["comments"][0]["body"]) for iss in all_issues],
            [(r, f"{r}#{j}", f"c-{r}-{j}") for r in repos for j in range(2)],
        )
        self.assertGreaterEqual(m_peak, 2)
        self.assertLessEqual(m_peak, 4)

    def test_r1_regressions_concurrent_refresh_merge_unpinned_create_mainline_and_list_error_order(self) -> None:
        sha = "f" * 40
        base = "loop/o+r-1-main"

        # 1. B1: Pinned merge_pr & merge_mainline_pr with concurrent refresh() to Bob during 503 backoff -> ForgeAuthError, 0 PUTs
        for mode in ("merge_pr", "merge_mainline_pr"):
            with self.subTest(b1_mode=mode):
                tok_alice = "ghp_b1_alice"
                tok_bob = "ghp_b1_bob"
                server = MockGitHubServer(active_token=tok_alice, active_login="alice")
                server.tokens[tok_bob] = "bob"
                server.repo_settings["o/r"] = {"default_branch": "main", "allow_merge_commit": True}
                pr_gets = 0
                forge_holder: list[GitHubForge] = []

                def on_sleep(_: float) -> None:
                    server.active_cli_token = tok_bob
                    forge_holder[0].refresh()

                forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=on_sleep)
                forge_holder.append(forge)
                iss = forge.create_issue("o/r", f"B1-{mode}", "b", "alice", labels=["loop"])
                pr_id = server.seed_pr(
                    "o/r",
                    number=71,
                    head=sha,
                    head_branch=base if mode == "merge_mainline_pr" else "loopwork/o+r-1-3.1-r1",
                    base_branch="main" if mode == "merge_mainline_pr" else base,
                    state="open",
                )

                def flaky_get(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                    nonlocal pr_gets
                    del b, env
                    if m == "GET" and ep == "repos/o/r/pulls/71":
                        pr_gets += 1
                        if pr_gets == 1:
                            return _proc(["gh"], stdout=_http_bytes(503, "Service Unavailable", {"message": "retry"}), rc=1)
                    return None

                server.custom_handler = flaky_get
                with self.assertRaises(ForgeAuthError):
                    if mode == "merge_pr":
                        forge.merge_pr(iss["ref"], "3.1#1", repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                    else:
                        forge.merge_mainline_pr(iss["ref"], repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch="main")
                self.assertEqual(pr_gets, 1)
                self.assertEqual([c for c in server.calls if c.get("method") == "PUT"], [])

        # 2. B2: Unpinned create_mainline_pr switches CLI to Bob during GET repos/{repo} 503 backoff -> ForgeAuthError, 0 POSTs
        tok_a2, tok_b2 = "ghp_b2_alice", "ghp_b2_bob"
        srv_b2 = MockGitHubServer(active_token=tok_a2, active_login="alice")
        srv_b2.tokens[tok_b2] = "bob"
        srv_b2.repo_settings["o/r"] = {"default_branch": "main"}
        repo_gets = 0
        forge_b2 = GitHubForge(
            owner="alice", pinned_token=None, resolve_token=False, runner=srv_b2, base_env={},
            retry_sleep=lambda _: setattr(srv_b2, "active_cli_token", tok_b2),
        )

        def flaky_repo(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal repo_gets
            del b, env
            if m == "GET" and ep == "repos/o/r":
                repo_gets += 1
                if repo_gets == 1:
                    return _proc(["gh"], stdout=_http_bytes(503, "Service Unavailable", {"message": "retry"}), rc=1)
            return None

        srv_b2.custom_handler = flaky_repo
        with self.assertRaises(ForgeAuthError):
            forge_b2.create_mainline_pr("o/r", head_branch=base, base_branch="main", title="Mainline", body="Loop: o/r#1")
        self.assertEqual(repo_gets, 2)
        self.assertEqual([c for c in srv_b2.calls if c.get("method") == "POST"], [])

        # 3. Verifier #1: list_loop_issues preserves exact serial first-exception order across repos & malformed items
        def err_order_runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            if ep.startswith("repos/o/r1/issues?"):
                return _proc(cmd, stdout=_http_bytes(200, "OK", [
                    {"number": 1, "title": "ok", "body": "", "state": "open", "assignees": [{"login": "alice"}], "labels": [{"name": "loop"}]},
                    {"number": "bad-int", "title": "malformed", "body": "", "state": "open", "assignees": [{"login": "alice"}], "labels": [{"name": "loop"}]},
                ]))
            if ep == "repos/o/r1/issues/1/comments?per_page=100":
                time.sleep(0.02)
                return _proc(cmd, stdout=_http_bytes(401, "Unauthorized", {"message": "bad auth"}), rc=1)
            if ep.startswith("repos/o/r2/issues?"):
                return _proc(cmd, stdout=_http_bytes(429, "Too Many Requests", {"message": "rate limit"}, headers={"Retry-After": "10"}), rc=1)
            raise AssertionError(f"unexpected endpoint: {ep}")

        forge_err = GitHubForge(owner="alice", pinned_token="tok", runner=err_order_runner, base_env={}, retry_sleep=lambda _: None)
        with self.assertRaises(ForgeAuthError):
            forge_err.list_loop_issues(["o/r1", "o/r2"], "alice", include_comments=True)
        with self.assertRaises(ForgeAuthError):
            forge_err.list_loop_issues(["o/r1"], "alice", include_comments=True)

    def test_te4_github_list_loop_issues_mixed_4_plus_1_and_serial_process_cap(self) -> None:
        server = MockGitHubServer()
        forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        serial_forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=lambda _: None)
        serial_forge.self_hydrated_prs = True  # type: ignore[attr-defined]

        r1_refs: list[str] = []
        for idx in range(4):
            iss = forge.create_issue("o/r1", f"R1-{idx}", "b", "alice", labels=["loop"])
            forge.add_comment(iss["ref"], f"c1-{idx}", author="alice")
            r1_refs.append(iss["ref"])
        r2_iss = forge.create_issue("o/r2", "R2-0", "b", "alice", labels=["loop"])
        forge.add_comment(r2_iss["ref"], "c2-0", author="alice")

        lock = threading.Lock()
        active = 0
        peak = 0
        r1_comments_active = 0
        four_in_flight = threading.Event()
        release = threading.Event()

        def handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal active, peak, r1_comments_active
            del b, env
            if m == "GET" and "/issues" in ep:
                is_r1_comment = ep.startswith("repos/o/r1/issues/") and "/comments" in ep
                with lock:
                    active += 1
                    peak = max(peak, active)
                    if is_r1_comment:
                        r1_comments_active += 1
                        if r1_comments_active == 4:
                            four_in_flight.set()
                try:
                    if is_r1_comment:
                        self.assertTrue(release.wait(timeout=3.0))
                    else:
                        time.sleep(0.01)
                finally:
                    with lock:
                        active -= 1
            return None

        server.custom_handler = handler
        out_a: list[dict[str, Any]] = []
        out_b: list[dict[str, Any]] = []
        out_c: list[dict[str, Any]] = []

        ta = threading.Thread(target=lambda: out_a.extend(forge.list_loop_issues(["o/r1"], "alice", include_comments=True)))
        ta.start()
        self.assertTrue(four_in_flight.wait(timeout=3.0))
        tb = threading.Thread(target=lambda: out_b.extend(forge.list_loop_issues(["o/r2"], "alice", include_comments=True)))
        tc = threading.Thread(target=lambda: out_c.extend(serial_forge.list_loop_issues(["o/r2"], "alice", include_comments=True)))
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
        self.assertEqual(out_b[0]["comments"][0]["body"], "c2-0")
        self.assertEqual(out_c[0]["comments"][0]["body"], "c2-0")
        self.assertEqual(peak, 4)

        # Single-repo MultiRepoForge (len=1 -> GitHubForge len=1 -> 4 comments) preserves 4-way concurrency
        m_lock = threading.Lock()
        m_active = 0
        m_peak = 0
        m_barrier = threading.Barrier(4, timeout=3.0)
        cfg = {"owner": "alice", "repos": ["o/r1"], "forge": "github"}
        router, _ = create_multi_repo_forge(cfg, default_forge="github", runner=server, base_env={}, retry_sleep=lambda _: None)

        def single_repo_router_handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
            nonlocal m_active, m_peak
            del b, env
            if m == "GET" and ep.startswith("repos/o/r1/issues/") and "/comments" in ep:
                with m_lock:
                    m_active += 1
                    m_peak = max(m_peak, m_active)
                try:
                    m_barrier.wait()
                finally:
                    with m_lock:
                        m_active -= 1
            return None

        server.custom_handler = single_repo_router_handler
        routed = router.list_loop_issues(["o/r1"], "alice", include_comments=True)
        self.assertEqual([i["ref"] for i in routed], r1_refs)
        self.assertEqual(m_peak, 4)

    def test_r2_token_bound_writes_unpinned_merge_switch_and_upfront_list_validation(self) -> None:
        sha = "c" * 40
        base = "loop/o+r-1-main"

        # 1. All remaining write entry points bind verified Alice token when GET user 503 backoff switches to Bob
        for op in ("create_pr", "ensure_baseline_branch", "update_issue", "close_pr"):
            with self.subTest(write_op=op):
                tok_alice = "ghp_r2_alice_verified"
                tok_bob = "ghp_r2_bob_unverified"
                server = MockGitHubServer(active_token=tok_alice, active_login="alice")
                server.tokens[tok_bob] = "bob"
                server.repo_settings["o/r"] = {"default_branch": "main", "allow_merge_commit": True}
                server.branches[("o/r", "main")] = {"name": "main", "commit": {"sha": sha}}
                write_tokens_seen: list[str] = []
                forge_holder: list[GitHubForge] = []
                user_get_hits = 0
                armed = False

                def on_sleep(_: float) -> None:
                    server.active_cli_token = tok_bob
                    forge_holder[0].refresh()

                def handler(m: str, ep: str, b: Any, env: dict[str, str]) -> subprocess.CompletedProcess[bytes] | None:
                    nonlocal user_get_hits
                    del b
                    if armed and m == "GET" and ep == "user":
                        user_get_hits += 1
                        if user_get_hits == 1:
                            return _proc(["gh"], stdout=_http_bytes(503, "Service Unavailable", {"message": "retry"}), rc=1)
                    if armed and m in ("POST", "PATCH", "DELETE"):
                        write_tokens_seen.append(str(env.get("GH_TOKEN") or ""))
                        if m == "POST" and ep == "repos/o/r/git/refs":
                            return _proc(["gh"], stdout=_http_bytes(201, "Created", {"ref": f"refs/heads/{base}"}))
                    return None

                server.custom_handler = handler
                forge = GitHubForge(owner="alice", runner=server, base_env={}, retry_sleep=on_sleep)
                forge_holder.append(forge)
                iss = forge.create_issue("o/r", "Seed", "body", "alice", labels=["loop", "loop:待办"])
                pr_id = (
                    server.seed_pr("o/r", number=81, head=sha, head_branch="loopwork/o+r-1-3.1-r1", base_branch=base, state="open")
                    if op == "close_pr"
                    else ""
                )
                # Clear cached _auth_user so next write hits GET user
                forge._auth_user = None
                armed = True
                if op == "create_pr":
                    forge.create_pr("o/r", head_branch="loopwork/o+r-1-3.2-r1", base_branch=base, title="PR", body="Loop: o/r#1")
                elif op == "ensure_baseline_branch":
                    self.assertTrue(forge.ensure_baseline_branch("o/r", base))
                elif op == "update_issue":
                    # PATCH uses Alice snapshot; subsequent label subwrites re-check Bob and are blocked by B7 (0 Bob writes)
                    with self.assertRaises(ForgeAuthError):
                        forge.update_issue(iss["ref"], body="v2", labels=["loop", "loop:进行中"])
                elif op == "close_pr":
                    res = forge.close_pr(iss["ref"], "3.1#1", repo="o/r", pr_id=pr_id, reason="done")
                    self.assertTrue(res.closed)

                self.assertGreaterEqual(len(write_tokens_seen), 1)
                self.assertTrue(all(t == tok_alice for t in write_tokens_seen), f"unexpected write tokens: {write_tokens_seen}")

        # 2. Unpinned merge_pr & merge_mainline_pr (explicit resolve_token=False & discovery-failed) block pre-snapshot switch
        for unpinned_kind in ("explicit_unpinned", "discovery_failed"):
            for mode in ("merge_pr", "merge_mainline_pr"):
                with self.subTest(unpinned_kind=unpinned_kind, mode=mode):
                    tok_alice = "ghp_unp_alice"
                    tok_bob = "ghp_unp_bob"
                    server = MockGitHubServer(active_token=tok_alice, active_login="alice")
                    server.tokens[tok_bob] = "bob"
                    server.repo_settings["o/r"] = {"default_branch": "main", "allow_merge_commit": True}
                    fail_token_lookup = unpinned_kind == "discovery_failed"

                    def runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                        if fail_token_lookup and cmd[:3] == ["gh", "auth", "token"]:
                            return _proc(cmd, stdout=b"", stderr=b"no token", rc=1)
                        return server(cmd, **kwargs)

                    forge = GitHubForge(
                        owner="alice",
                        pinned_token=None,
                        resolve_token=(unpinned_kind == "discovery_failed"),
                        runner=runner,
                        base_env={},
                        retry_sleep=lambda _: None,
                    )
                    self.assertIsNone(forge._client.pinned_token)
                    iss = forge.create_issue("o/r", f"Unp-{mode}", "b", "alice", labels=["loop"])
                    pr_id = server.seed_pr(
                        "o/r",
                        number=82,
                        head=sha,
                        head_branch=base if mode == "merge_mainline_pr" else "loopwork/o+r-1-3.1-r1",
                        base_branch="main" if mode == "merge_mainline_pr" else base,
                        state="open",
                    )

                    orig_acquire = forge._acquire_verified_merge_put_token

                    def switch_then_acquire(active_token: list[str | None]) -> str | None:
                        server.active_cli_token = tok_bob
                        forge.refresh()
                        return orig_acquire(active_token)

                    forge._acquire_verified_merge_put_token = switch_then_acquire  # type: ignore[method-assign]
                    with self.assertRaises(ForgeAuthError):
                        if mode == "merge_pr":
                            forge.merge_pr(iss["ref"], "3.1#1", repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch=base)
                        else:
                            forge.merge_mainline_pr(iss["ref"], repo="o/r", pr_id=pr_id, expected_head=sha, expected_base_branch="main")
                    self.assertEqual([c for c in server.calls if c.get("method") == "PUT"], [])

        # 3. list_loop_issues validates non-object list items upfront before fetching comments
        comment_calls = 0

        def non_obj_runner(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal comment_calls
            ep = cmd[-1]
            if ep.startswith("repos/o/r1/issues?"):
                return _proc(cmd, stdout=_http_bytes(200, "OK", [
                    {"number": 1, "title": "ok", "body": "", "state": "open", "assignees": [{"login": "alice"}], "labels": [{"name": "loop"}]},
                    "not-an-object",
                ]))
            if "/comments" in ep:
                comment_calls += 1
                return _proc(cmd, stdout=_http_bytes(401, "Unauthorized", {"message": "bad auth"}), rc=1)
            raise AssertionError(f"unexpected endpoint: {ep}")

        forge_non_obj = GitHubForge(owner="alice", pinned_token="tok", runner=non_obj_runner, base_env={}, retry_sleep=lambda _: None)
        with self.assertRaises(ForgeNetworkError):
            forge_non_obj.list_loop_issues(["o/r1"], "alice", include_comments=True)
        self.assertEqual(comment_calls, 0)


if __name__ == "__main__":
    unittest.main()
