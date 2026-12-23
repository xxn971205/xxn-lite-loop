"""Tests for Issue #198 S-1: Check #2 dual-platform forward-sync topology recognition,
anti-evil-merge 3-way tree content proof (including bilateral rename conflicts and .gitattributes),
and deleted-baseline expected_baseline_tip sync-chain verification (TE-1, TE-2, TE-4, TE-5, TE-6, TE-7).
"""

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
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop.baseline_integrity import (  # noqa: E402
    BaselineAnchorStore,
    _verified_deleted_baseline_target_ref,
    evaluate_issue_baseline_integrity,
)
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.pr_hydration import MergeWitnessStore, hydrate_issue_prs  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
GH_REPO = "org/app"
GL_REPO = "org/group/service"
BASELINE_GH = "loop/org+app-1-main"
BASELINE_GL = "loop/org+group+service-1-main"


def _sha(tag: str) -> str:
    return hashlib.sha1(tag.encode("utf-8")).hexdigest()


def _blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\x00".encode("ascii") + content).hexdigest()


def _b64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def _rec_body(record: dict[str, Any], body: str) -> str:
    return render_record_comment("测试需求", record, body)


def _http_resp(cmd: list[str], status: int, body: Any, headers: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    hdr_lines = [f"HTTP/1.1 {status} {'OK' if status < 400 else 'ERR'}", "Content-Type: application/json"]
    for k, v in (headers or {}).items():
        hdr_lines.append(f"{k}: {v}")
    raw = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("utf-8") + json.dumps(body, ensure_ascii=False).encode("utf-8")
    return subprocess.CompletedProcess(cmd, 0 if status < 400 else 1, stdout=raw, stderr=b"")


class _MockGitRepo:
    """In-memory DAG + tree model serving faithful GitHub or GitLab REST endpoints for tests."""

    def __init__(self, repo: str, *, default_branch: str = "main", project_id: int = 42) -> None:
        self.repo = repo
        self.default_branch = default_branch
        self.project_id = project_id
        self.commits: dict[str, dict[str, Any]] = {}
        self.trees: dict[str, dict[str, tuple[str, bytes]]] = {}
        self.branches: dict[str, str] = {}
        self.commit_prs: dict[str, list[dict[str, Any]]] = {}
        self.pulls_by_number: dict[int, dict[str, Any] | tuple[int, Any]] = {}
        self.mainline_prs: list[dict[str, Any]] = []
        self.compare_file_overrides: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.compare_extra_fields: dict[tuple[str, str], dict[str, Any]] = {}
        self.straight_extra_fields: dict[tuple[str, str], dict[str, Any]] = {}
        self.tree_truncated_shas: set[str] = set()
        self.file_error_routes: dict[tuple[str, str], tuple[int, Any]] = {}
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def add_commit(
        self,
        sha: str,
        parents: list[str],
        files: dict[str, str | bytes | tuple[str, bytes]],
        *,
        message: str = "commit",
        author: dict[str, Any] | None = None,
        verification: dict[str, Any] | None = None,
    ) -> str:
        norm_tree: dict[str, tuple[str, bytes]] = {}
        for p, v in files.items():
            if isinstance(v, tuple):
                norm_tree[p] = (v[0], v[1] if isinstance(v[1], bytes) else v[1].encode("utf-8"))
            elif isinstance(v, bytes):
                norm_tree[p] = ("100644", v)
            else:
                norm_tree[p] = ("100644", v.encode("utf-8"))
        self.trees[sha] = norm_tree
        self.commits[sha] = {
            "sha": sha,
            "parents": list(parents),
            "message": message,
            "author": author or {"name": "dev", "email": "dev@example.com"},
            "verification": verification or {"verified": False},
        }
        return sha

    def set_branch(self, name: str, sha: str) -> None:
        self.branches[name] = sha

    def delete_branch(self, name: str) -> None:
        self.branches.pop(name, None)

    def link_github_pr(
        self,
        sha: str,
        *,
        number: int,
        base_branch: str,
        head_branch: str = "loopwork/stage",
        head_repo: str | None = None,
        base_repo: str | None = None,
        merged_at: str = "2026-01-01T00:00:00Z",
    ) -> None:
        self.commit_prs.setdefault(sha, []).append(
            {
                "number": number,
                "merged_at": merged_at,
                "head": {"ref": head_branch, "repo": {"full_name": head_repo or self.repo}},
                "base": {"ref": base_branch, "repo": {"full_name": base_repo or self.repo}},
            }
        )

    def link_gitlab_mr(
        self,
        sha: str,
        *,
        iid: int,
        target_branch: str,
        source_branch: str = "loopwork/stage",
        source_project_id: int | None = None,
        target_project_id: int | None = None,
        state: str = "merged",
    ) -> None:
        self.commit_prs.setdefault(sha, []).append(
            {
                "iid": iid,
                "state": state,
                "source_branch": source_branch,
                "target_branch": target_branch,
                "source_project_id": self.project_id if source_project_id is None else source_project_id,
                "target_project_id": self.project_id if target_project_id is None else target_project_id,
            }
        )

    def _resolve_ref(self, ref: str) -> str | None:
        if ref in self.branches:
            return self.branches[ref]
        if ref in self.commits:
            return ref
        return None

    def _ancestors_ordered(self, start: str) -> list[str]:
        visited: set[str] = set()
        order: list[str] = []

        def dfs(node: str) -> None:
            if node in visited or node not in self.commits:
                return
            visited.add(node)
            for p in self.commits[node]["parents"]:
                dfs(p)
            order.append(node)

        dfs(start)
        return order

    def _merge_base(self, a: str, b: str) -> str | None:
        anc_a = set(self._ancestors_ordered(a))
        anc_b = set(self._ancestors_ordered(b))
        common = anc_a & anc_b
        if not common:
            return None
        strict: set[str] = set()
        for c in common:
            strict.update(set(self._ancestors_ordered(c)) - {c})
        lcas = sorted(common - strict)
        return lcas[0] if lcas else None

    def _diff_github_files(self, base_sha: str, head_sha: str) -> list[dict[str, Any]]:
        if (base_sha, head_sha) in self.compare_file_overrides:
            return list(self.compare_file_overrides[(base_sha, head_sha)])
        t_b = self.trees[base_sha]
        t_h = self.trees[head_sha]
        files: list[dict[str, Any]] = []
        for path in sorted(set(t_b) | set(t_h)):
            b_ent = t_b.get(path)
            h_ent = t_h.get(path)
            if b_ent is None and h_ent is not None:
                files.append({"filename": path, "status": "added", "sha": _blob_sha(h_ent[1])})
            elif b_ent is not None and h_ent is None:
                files.append({"filename": path, "status": "removed", "sha": _blob_sha(b_ent[1])})
            elif b_ent is not None and h_ent is not None and b_ent != h_ent:
                st = "changed" if b_ent[1] == h_ent[1] else "modified"
                files.append({"filename": path, "status": st, "sha": _blob_sha(h_ent[1])})
        return files

    def _diff_gitlab_entries(self, base_sha: str, head_sha: str) -> list[dict[str, Any]]:
        if (base_sha, head_sha) in self.compare_file_overrides:
            return list(self.compare_file_overrides[(base_sha, head_sha)])
        t_b = self.trees[base_sha]
        t_h = self.trees[head_sha]
        diffs: list[dict[str, Any]] = []
        for path in sorted(set(t_b) | set(t_h)):
            b_ent = t_b.get(path)
            h_ent = t_h.get(path)
            if b_ent is None and h_ent is not None:
                diffs.append({
                    "old_path": path, "new_path": path, "a_mode": "0", "b_mode": h_ent[0],
                    "new_file": True, "renamed_file": False, "deleted_file": False,
                })
            elif b_ent is not None and h_ent is None:
                diffs.append({
                    "old_path": path, "new_path": path, "a_mode": b_ent[0], "b_mode": "0",
                    "new_file": False, "renamed_file": False, "deleted_file": True,
                })
            elif b_ent is not None and h_ent is not None and b_ent != h_ent:
                diffs.append({
                    "old_path": path, "new_path": path, "a_mode": b_ent[0], "b_mode": h_ent[0],
                    "new_file": False, "renamed_file": False, "deleted_file": False,
                })
        return diffs

    def _gh_commit_obj(self, sha: str) -> dict[str, Any]:
        c = self.commits[sha]
        return {
            "sha": sha,
            "parents": [{"sha": p} for p in c["parents"]],
            "commit": {
                "message": c["message"],
                "author": c["author"],
                "committer": c["author"],
                "verification": c["verification"],
            },
        }

    def github_runner(self):
        def _run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            with self._lock:
                self.calls.append(ep)
            prefix = f"repos/{self.repo}"
            if ep == prefix:
                return _http_resp(cmd, 200, {"default_branch": self.default_branch})
            if ep.startswith(f"{prefix}/branches/"):
                br_enc = ep[len(f"{prefix}/branches/") :]
                from urllib.parse import unquote
                br = unquote(br_enc)
                if br in self.branches:
                    return _http_resp(cmd, 200, {"name": br, "commit": {"sha": self.branches[br]}})
                return _http_resp(cmd, 404, {"message": "Branch not found"})
            if ep.startswith(f"{prefix}/pulls?"):
                return _http_resp(cmd, 200, list(self.mainline_prs))
            if ep.startswith(f"{prefix}/pulls/"):
                raw_num = ep[len(f"{prefix}/pulls/") :]
                if raw_num.isdigit() and int(raw_num) in self.pulls_by_number:
                    val = self.pulls_by_number[int(raw_num)]
                    if isinstance(val, tuple):
                        return _http_resp(cmd, val[0], val[1])
                    return _http_resp(cmd, 200, val)
                return _http_resp(cmd, 404, {"message": "Not Found"})
            if ep.startswith(f"{prefix}/compare/"):
                spec = ep[len(f"{prefix}/compare/") :]
                left_enc, right_enc = spec.split("...", 1)
                from urllib.parse import unquote
                left = self._resolve_ref(unquote(left_enc))
                right = self._resolve_ref(unquote(right_enc))
                if left is None or right is None:
                    return _http_resp(cmd, 404, {"message": "Not Found"})
                anc_l = set(self._ancestors_ordered(left))
                ord_r = self._ancestors_ordered(right)
                anc_r = set(ord_r)
                ahead_commits = [s for s in ord_r if s not in anc_l]
                behind_commits = [s for s in self._ancestors_ordered(left) if s not in anc_r]
                if not ahead_commits and not behind_commits:
                    status = "identical"
                elif ahead_commits and not behind_commits:
                    status = "ahead"
                elif behind_commits and not ahead_commits:
                    status = "behind"
                else:
                    status = "diverged"
                mb = self._merge_base(left, right)
                payload: dict[str, Any] = {
                    "status": status,
                    "ahead_by": len(ahead_commits),
                    "behind_by": len(behind_commits),
                    "total_commits": len(ahead_commits),
                    "merge_base_commit": self._gh_commit_obj(mb) if mb else None,
                    "commits": [self._gh_commit_obj(s) for s in ahead_commits],
                    "files": self._diff_github_files(mb, right) if mb else [],
                }
                extra = self.compare_extra_fields.get((left, right))
                if extra:
                    payload.update(extra)
                return _http_resp(cmd, 200, payload)
            if ep.startswith(f"{prefix}/commits/") and ep.endswith("/pulls?per_page=100"):
                sha = ep[len(f"{prefix}/commits/") : -len("/pulls?per_page=100")]
                return _http_resp(cmd, 200, list(self.commit_prs.get(sha, [])))
            if ep.startswith(f"{prefix}/commits/"):
                sha = ep[len(f"{prefix}/commits/") :]
                if sha in self.commits:
                    return _http_resp(cmd, 200, self._gh_commit_obj(sha))
                return _http_resp(cmd, 404, {"message": "No commit found"})
            if ep.startswith(f"{prefix}/git/trees/"):
                rest = ep[len(f"{prefix}/git/trees/") :]
                sha = rest.split("?", 1)[0]
                if sha in self.tree_truncated_shas:
                    return _http_resp(cmd, 200, {"sha": sha, "truncated": True, "tree": []})
                if sha in self.trees:
                    nodes = []
                    for path, (mode, content) in sorted(self.trees[sha].items()):
                        ntype = "commit" if mode == "160000" else "blob"
                        nodes.append({"path": path, "mode": mode, "type": ntype, "sha": _blob_sha(content)})
                    return _http_resp(cmd, 200, {"sha": sha, "truncated": False, "tree": nodes})
                return _http_resp(cmd, 404, {"message": "Tree not found"})
            if ep.startswith(f"{prefix}/git/blobs/"):
                bsha = ep[len(f"{prefix}/git/blobs/") :]
                for (c_sha, fpath), err_pair in self.file_error_routes.items():
                    if c_sha in self.trees and fpath in self.trees[c_sha]:
                        if _blob_sha(self.trees[c_sha][fpath][1]) == bsha:
                            return _http_resp(cmd, err_pair[0], err_pair[1])
                for tree in self.trees.values():
                    for _, (_, content) in tree.items():
                        if _blob_sha(content) == bsha:
                            return _http_resp(cmd, 200, {"sha": bsha, "encoding": "base64", "content": _b64(content)})
                return _http_resp(cmd, 404, {"message": "Blob not found"})
            return _http_resp(cmd, 404, {"message": f"Unmapped GitHub route: {ep}"})

        return _run

    def gitlab_runner(self):
        enc = quote(self.repo, safe="")

        def _run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            ep = cmd[-1]
            with self._lock:
                self.calls.append(ep)
            prefix = f"projects/{enc}"
            if ep == prefix:
                return _http_resp(cmd, 200, {"id": self.project_id, "default_branch": self.default_branch})
            if ep.startswith(f"{prefix}/repository/branches/"):
                from urllib.parse import unquote
                br = unquote(ep[len(f"{prefix}/repository/branches/") :])
                if br in self.branches:
                    return _http_resp(cmd, 200, {"name": br, "commit": {"id": self.branches[br]}})
                return _http_resp(cmd, 404, {"message": "404 Branch Not Found"})
            if ep.startswith(f"{prefix}/merge_requests?"):
                return _http_resp(cmd, 200, list(self.mainline_prs))
            if ep.startswith(f"{prefix}/repository/merge_base?"):
                from urllib.parse import parse_qs
                qs = parse_qs(ep.split("?", 1)[1])
                refs = qs.get("refs[]") or []
                if len(refs) == 2:
                    a = self._resolve_ref(refs[0])
                    b = self._resolve_ref(refs[1])
                    if a and b:
                        mb = self._merge_base(a, b)
                        if mb:
                            return _http_resp(cmd, 200, {"id": mb})
                return _http_resp(cmd, 404, {"message": "404 Not Found"})
            if ep.startswith(f"{prefix}/repository/compare?"):
                from urllib.parse import parse_qs
                qs = parse_qs(ep.split("?", 1)[1])
                from_ref = (qs.get("from") or [""])[0]
                to_ref = (qs.get("to") or [""])[0]
                straight = (qs.get("straight") or ["false"])[0].lower() == "true"
                left = self._resolve_ref(from_ref)
                right = self._resolve_ref(to_ref)
                if left is None or right is None:
                    return _http_resp(cmd, 404, {"message": "404 Ref Not Found"})
                anc_l = set(self._ancestors_ordered(left))
                ord_r = self._ancestors_ordered(right)
                ahead_commits = [s for s in ord_r if s not in anc_l]
                diff_base = left if straight else (self._merge_base(left, right) or left)
                payload: dict[str, Any] = {
                    "commit": {"id": right, "parent_ids": self.commits[right]["parents"]},
                    "commits": [{"id": s, "parent_ids": self.commits[s]["parents"]} for s in ahead_commits],
                    "diffs": self._diff_gitlab_entries(diff_base, right),
                    "compare_timeout": False,
                    "compare_same_ref": left == right,
                    "truncated": False,
                    "overflow": False,
                }
                extra = (self.straight_extra_fields if straight else self.compare_extra_fields).get((left, right))
                if extra:
                    payload.update(extra)
                return _http_resp(cmd, 200, payload)
            if ep.startswith(f"{prefix}/repository/commits/") and ep.endswith("/merge_requests?per_page=100"):
                sha = ep[len(f"{prefix}/repository/commits/") : -len("/merge_requests?per_page=100")]
                return _http_resp(cmd, 200, list(self.commit_prs.get(sha, [])))
            if ep.startswith(f"{prefix}/repository/commits/"):
                sha = ep[len(f"{prefix}/repository/commits/") :]
                if sha in self.commits:
                    return _http_resp(cmd, 200, {"id": sha, "parent_ids": self.commits[sha]["parents"]})
                return _http_resp(cmd, 404, {"message": "404 Commit Not Found"})
            if ep.startswith(f"{prefix}/repository/files/"):
                from urllib.parse import parse_qs, unquote
                path_part, qs_part = ep[len(f"{prefix}/repository/files/") :].split("?", 1)
                fpath = unquote(path_part)
                ref = (parse_qs(qs_part).get("ref") or [""])[0]
                c_sha = self._resolve_ref(ref)
                if c_sha is None:
                    return _http_resp(cmd, 404, {"message": "404 Commit Not Found"})
                if (c_sha, fpath) in self.file_error_routes:
                    st_c, body_c = self.file_error_routes[(c_sha, fpath)]
                    return _http_resp(cmd, st_c, body_c)
                ent = self.trees.get(c_sha, {}).get(fpath)
                if ent is None or ent[0] == "160000":
                    return _http_resp(cmd, 404, {"message": "404 File Not Found"})
                mode, content = ent
                return _http_resp(
                    cmd,
                    200,
                    {
                        "file_path": fpath,
                        "encoding": "base64",
                        "content": _b64(content),
                        "blob_id": _blob_sha(content),
                        "execute_filemode": mode == "100755",
                    },
                )
            return _http_resp(cmd, 404, {"message": f"Unmapped GitLab route: {ep}"})

        return _run


class TestTE1AndTE2ForwardSyncPositive(unittest.TestCase):
    def _track_graph(self, repo, baseline, adapter):
        remote = _MockGitRepo(repo)
        root = remote.add_commit(_sha("root"), [], {})
        stage = remote.add_commit(_sha("stage"), [root], {"stage": "s"})
        upstream = remote.add_commit(_sha("up"), [root], {"up": "u"})
        sync = remote.add_commit(_sha("sync"), [stage, upstream], {"stage": "s", "up": "u"})
        if adapter is GitHubForge:
            remote.link_github_pr(stage, number=10, base_branch=baseline)
            runner = remote.github_runner()
        else:
            remote.link_gitlab_mr(stage, iid=10, target_branch=baseline)
            runner = remote.gitlab_runner()
        remote.set_branch("main", root)
        remote.set_branch("dev/v1", upstream)
        remote.set_branch(baseline, stage)
        remote.set_branch("qa", upstream)
        return remote, runner, root, stage, upstream, sync

    def test_track_sync_unavailable_or_truncated_base(self) -> None:
        for repo, baseline, adapter in ((GH_REPO, BASELINE_GH, GitHubForge), (GL_REPO, BASELINE_GL, GitLabForge)):
            remote, runner, root, stage, upstream, sync = self._track_graph(repo, baseline, adapter)
            remote.set_branch(baseline, sync)
            for broken_sha in (upstream, sync):
                for fault in ("unavailable", "truncated"):
                    with self.subTest(repo=repo, broken_sha=broken_sha, fault=fault):
                        def broken(cmd, **kwargs):
                            endpoint = cmd[-1]
                            if "dev%2Fv1" in endpoint and endpoint.endswith(broken_sha):
                                if fault == "unavailable":
                                    return _http_resp(cmd, 503, {"message": "unavailable"})
                                return _http_resp(cmd, 200, {"commits": [], "total_commits": 300, "overflow": True})
                            return runner(cmd, **kwargs)

                        forge = adapter(owner=OWNER, pinned_token="tok", runner=broken, retry_sleep=lambda _: None)
                        def inspect():
                            return forge.inspect_baseline_integrity(
                                repo, baseline, anchor_sha=root, expected_landed_commits=(stage,),
                                base_branch="dev/v1", release_branch="prod/v1")

                        remote.set_branch("prod/v1", root)
                        result = inspect()
                        if fault == "unavailable":
                            self.assertEqual(result["status"], "unavailable", result)
                            self.assertIn("dev/v1", result["error"])
                            self.assertEqual(result["unlinked_commits"], [])
                        else:
                            self.assertTrue(result["truncated"], result)
                        remote.set_branch("prod/v1", upstream)
                        self.assertEqual(inspect()["status"], "ok")

    def test_track_gitlab_missing_release_with_merge_base_400(self) -> None:
        remote, runner, _, stage, upstream, sync = self._track_graph(GL_REPO, BASELINE_GL, GitLabForge)
        clean = remote.add_commit(_sha("clean"), [stage], {"stage": "s", "fix": "f"})
        test = remote.add_commit(_sha("test"), [upstream], {"up": "u", "test": "x"})
        remote.set_branch("qa", test)
        sources = ("prod/v1", "dev/v1")

        def gitlab(cmd, **kwargs):
            if "merge_base?refs[]=prod%2Fv1" in cmd[-1]:
                return _http_resp(cmd, 400, {"message": "Could not find ref"})
            if "compare?from=prod%2Fv1" in cmd[-1]:
                return _http_resp(cmd, 200, {"commit": None, "commits": []})
            return runner(cmd, **kwargs)

        forge = GitLabForge(owner=OWNER, pinned_token="tok", runner=gitlab, retry_sleep=lambda _: None)
        probe = forge.inspect_unmerged_default_branch_ancestor
        for head, status, ancestor in ((clean, "absent", ""), (sync, "confirmed", upstream)):
            with self.subTest(repair=head):
                result = probe(GL_REPO, head_sha=head, base_branch=BASELINE_GL, upstream_branches=sources)
                self.assertEqual((result["status"], result["ancestor_sha"]), (status, ancestor))
        with self.subTest(delivery=test):
            result = probe(GL_REPO, head_sha=test, base_branch=BASELINE_GL,
                           upstream_branches=("qa",), accepted_branches=sources)
            self.assertEqual((result["status"], result["ancestor_sha"]), ("confirmed", test))

        remote.set_branch("prod/v1", upstream)
        result = probe(GL_REPO, head_sha=clean, base_branch=BASELINE_GL, upstream_branches=sources)
        self.assertEqual(result["status"], "inconclusive")

    def test_track_gitlab_missing_branches_cannot_prove_ancestry_or_landing(self) -> None:
        remote, runner, root, stage, upstream, sync = self._track_graph(GL_REPO, BASELINE_GL, GitLabForge)
        test = remote.add_commit(_sha("test"), [upstream], {"up": "u", "test": "x"})
        remote.set_branch("qa", test)
        remote.delete_branch("dev/v1")
        sources = ("prod/v1", "dev/v1")

        fault = None

        def empty_compare(cmd, **kwargs):
            if fault and fault in cmd[-1]:
                return _http_resp(cmd, 503, {"message": "unavailable"})
            if any(f"compare?from={quote(branch, safe='')}&" in cmd[-1] for branch in sources):
                return _http_resp(cmd, 200, {"commit": None, "commits": []})
            return runner(cmd, **kwargs)

        forge = GitLabForge(owner=OWNER, pinned_token="tok", runner=empty_compare, retry_sleep=lambda _: None)

        def delivery(head, branches):
            return forge.inspect_unmerged_default_branch_ancestor(
                GL_REPO, head_sha=head, base_branch=BASELINE_GL, upstream_branches=("qa",),
                accepted_branches=branches)["status"]

        def landing():
            return forge.inspect_mainline_landing(GL_REPO, BASELINE_GL, anchor_sha=root,
                                                  required_stage_commits=(stage,), target_branch="prod/v1")

        for branches in (("dev/v1",), sources):
            with self.subTest(missing=branches):
                self.assertEqual(delivery(test, branches), "inconclusive")
        with self.subTest(release="missing"):
            result = landing()
            self.assertFalse(result["verified"], result)
            self.assertEqual(result["baseline_tip"], stage)

        remote.set_branch("prod/v1", upstream)
        with self.subTest(release="independent"):
            self.assertEqual(delivery(sync, sources), "absent")
            self.assertEqual(delivery(test, sources), "inconclusive")
        with self.subTest(release="before landing"):
            self.assertFalse(landing()["verified"])
        remote.set_branch("prod/v1", sync)
        self.assertTrue(landing()["verified"])
        for fault in ("branches/prod%2Fv1", f"compare?from={sync}&"):
            with self.subTest(fault=fault):
                self.assertEqual(delivery(sync, sources), "inconclusive")
                self.assertFalse(landing()["verified"])

    def test_track_missing_release_and_uncertain_comparisons(self) -> None:
        sources = ("prod/v1", "dev/v1")
        for repo, baseline, adapter in ((GH_REPO, BASELINE_GH, GitHubForge), (GL_REPO, BASELINE_GL, GitLabForge)):
            remote, runner, root, stage, upstream, sync = self._track_graph(repo, baseline, adapter)
            clean = remote.add_commit(_sha("clean"), [stage], {"stage": "s", "fix": "f"})
            test = remote.add_commit(_sha("test"), [upstream], {"up": "u", "test": "x"})

            def check(forge):
                probe = forge.inspect_unmerged_default_branch_ancestor
                def repair(head):
                    return probe(repo, head_sha=head, base_branch=baseline, upstream_branches=sources)
                def delivery(head):
                    return probe(repo, head_sha=head, base_branch=baseline,
                                 upstream_branches=("qa",), accepted_branches=sources)
                self.assertEqual(repair(clean)["status"], "absent")
                self.assertEqual(repair(sync)["ancestor_sha"], upstream)
                self.assertEqual(delivery(sync)["status"], "absent")
                self.assertEqual(delivery(test)["ancestor_sha"], test)

            remote.set_branch("qa", test)
            with self.subTest(repo=repo, release="missing"):
                check(adapter(owner=OWNER, pinned_token="tok", runner=runner, retry_sleep=lambda _: None))
            with self.subTest(repo=repo, release="fake"), tempfile.TemporaryDirectory() as td:
                fake = FakeForge(Path(td) / "fake.json")
                fake._ensure_repo(repo).update(branch_heads=dict(remote.branches),
                                               ancestry={sha: c["parents"] for sha, c in remote.commits.items()})
                check(fake)

            remote.set_branch("prod/v1", root)

            def ambiguous(cmd, **kwargs):
                if "prod%2Fv1" in cmd[-1] and "/branches/" not in cmd[-1]:
                    return _http_resp(cmd, 404, {"message": "no merge base"})
                return runner(cmd, **kwargs)

            with self.subTest(repo=repo, release="present but comparison missing"):
                probe = adapter(owner=OWNER, pinned_token="tok", runner=ambiguous,
                                retry_sleep=lambda _: None).inspect_unmerged_default_branch_ancestor
                self.assertEqual(probe(repo, head_sha=clean, base_branch=baseline,
                                       upstream_branches=sources)["status"], "inconclusive")

            def broken(cmd, **kwargs):
                if "prod%2Fv1" in cmd[-1]:
                    return _http_resp(cmd, 503, {"message": "unavailable"})
                return runner(cmd, **kwargs)

            with self.subTest(repo=repo, release="unavailable"):
                probe = adapter(owner=OWNER, pinned_token="tok", runner=broken,
                                retry_sleep=lambda _: None).inspect_unmerged_default_branch_ancestor
                self.assertEqual(probe(repo, head_sha=clean, base_branch=baseline,
                                       upstream_branches=sources)["status"], "inconclusive")
                for head, expected in ((sync, "absent"), (test, "inconclusive")):
                    result = probe(repo, head_sha=head, base_branch=baseline,
                                   upstream_branches=("qa",), accepted_branches=sources)
                    self.assertEqual(result["status"], expected, result)

    def test_track_dual_upstream_and_test_ancestry(self) -> None:
        for repo, baseline, adapter in ((GH_REPO, BASELINE_GH, GitHubForge), (GL_REPO, BASELINE_GL, GitLabForge)):
            for source in ("dev/v1", "prod/v1"):
                with self.subTest(repo=repo, source=source):
                    remote, runner, root, stage, upstream, sync = self._track_graph(repo, baseline, adapter)
                    forge = adapter(owner=OWNER, pinned_token="tok", runner=runner, retry_sleep=lambda _: None)
                    sources = ("prod/v1", "dev/v1")
                    for branch in sources:
                        remote.set_branch(branch, root)
                    proof = forge.inspect_unmerged_default_branch_ancestor(
                        repo, head_sha=sync, base_branch=baseline, upstream_branches=("qa",), accepted_branches=sources)
                    self.assertEqual(proof["ancestor_sha"], upstream, proof)
                    remote.set_branch(source, upstream)
                    dual = forge.inspect_unmerged_default_branch_ancestor(
                        repo, head_sha=sync, base_branch=baseline, upstream_branches=sources)
                    self.assertEqual(dual["ancestor_sha"], upstream, dual)
                    proof = forge.inspect_unmerged_default_branch_ancestor(
                        repo, head_sha=sync, base_branch=baseline, upstream_branches=("qa",), accepted_branches=sources)
                    self.assertEqual(proof["status"], "absent", proof)
                    remote.set_branch(baseline, sync)
                    result = forge.inspect_baseline_integrity(
                        repo, baseline, anchor_sha=root, expected_landed_commits=(stage,),
                        base_branch="dev/v1", release_branch="prod/v1")
                    self.assertEqual(result["unlinked_commits"], [], result)
                    self.assertEqual(result["sync_merges"][sync]["second_parent"], upstream)
                    self.assertEqual(result["default_branch"], "prod/v1")
                    remote.set_branch("prod/v1", sync)
                    landing = forge.inspect_mainline_landing(repo, baseline, anchor_sha=root, target_branch="prod/v1",
                                                             required_stage_commits=(stage,), expected_baseline_tip=sync)
                    self.assertTrue(landing["verified"], landing)

    def test_te1_github_forward_sync_pr197_topology_consecutive_syncs_and_reconcile(self) -> None:
        mock_repo = _MockGitRepo(GH_REPO)
        a = mock_repo.add_commit(_sha("A"), [], {"base.txt": "v0\n"})
        s1 = mock_repo.add_commit(_sha("S1"), [a], {"base.txt": "v0\n", "stage1.py": "s1\n"})
        m1 = mock_repo.add_commit(_sha("M1"), [a], {"base.txt": "v0\n", "main1.py": "m1\n"})
        h1 = mock_repo.add_commit(_sha("H1"), [s1, m1], {"base.txt": "v0\n", "stage1.py": "s1\n", "main1.py": "m1\n"})
        s2 = mock_repo.add_commit(_sha("S2"), [h1], {"base.txt": "v0\n", "stage1.py": "s1\n", "main1.py": "m1\n", "stage2.py": "s2\n"})
        m2 = mock_repo.add_commit(_sha("M2"), [m1], {"base.txt": "v0\n", "main1.py": "m1\n", "main2.py": "m2\n"})
        h2 = mock_repo.add_commit(
            _sha("H2"),
            [s2, m2],
            {"base.txt": "v0\n", "stage1.py": "s1\n", "main1.py": "m1\n", "stage2.py": "s2\n", "main2.py": "m2\n"},
        )
        m3 = mock_repo.add_commit(_sha("M3"), [m2], {"base.txt": "v0\n", "main1.py": "m1\n", "main2.py": "m2\n", "main3.py": "m3\n"})
        h3 = mock_repo.add_commit(
            _sha("H3"),
            [h2, m3],
            {"base.txt": "v0\n", "stage1.py": "s1\n", "main1.py": "m1\n", "stage2.py": "s2\n", "main2.py": "m2\n", "main3.py": "m3\n"},
        )

        mock_repo.link_github_pr(s1, number=101, base_branch=BASELINE_GH)
        mock_repo.link_github_pr(s2, number=102, base_branch=BASELINE_GH)
        mock_repo.set_branch("main", m3)

        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=mock_repo.github_runner(), retry_sleep=lambda _: None)

        # 0) Fast path: all commits in pr_verified_set -> zero extra repos/{repo} calls
        mock_repo.set_branch(BASELINE_GH, s1)
        mock_repo.calls.clear()
        res_fast = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1,))
        self.assertEqual(res_fast["status"], "ok", res_fast)
        self.assertNotIn(f"repos/{GH_REPO}", mock_repo.calls)

        # 1) #189 PR #197 topology: single forward sync H1=[S1, M1]
        mock_repo.set_branch(BASELINE_GH, h1)
        res_h1 = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1,))
        self.assertEqual(res_h1["status"], "ok", res_h1)
        self.assertEqual(res_h1["unlinked_commits"], [])
        self.assertEqual(res_h1["pr_commits_verified"], [s1])
        self.assertEqual(res_h1["sync_merges"], {h1: {"first_parent": s1, "second_parent": m1}})

        # 2) Consecutive syncs across S1 -> H1 -> S2 -> H2 -> H3
        mock_repo.set_branch(BASELINE_GH, h3)
        res_h3 = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1, s2))
        self.assertEqual(res_h3["status"], "ok", res_h3)
        self.assertEqual(res_h3["unlinked_commits"], [])
        self.assertEqual(set(res_h3["pr_commits_verified"]), {s1, s2})
        self.assertEqual(set(res_h3["sync_merges"].keys()), {h1, h2, h3})

        # 3) Full reconcile_issue returns checks["baseline_commits"] == "pass"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wl = JsonlWriteLogStore(root / "write-log.jsonl")
            ast_store = BaselineAnchorStore(path=root / "baseline-anchors.json")
            ast_store.record_anchor_immutable(f"{GH_REPO}#1", GH_REPO, BASELINE_GH, a)
            intake_rec = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "source": "用户", "repos": [GH_REPO], "at": "2026-01-01T00:00:00Z"}
            intake_comment = {
                "id": 1,
                "author": OWNER,
                "body": _rec_body(intake_rec, "需求"),
                "created_at": "2026-01-01T00:00:00Z",
            }
            issue = {
                "repo": GH_REPO,
                "number": 1,
                "ref": f"{GH_REPO}#1",
                "title": "ForwardSync",
                "body": "",
                "state": "open",
                "labels": ["loop"],
                "assignees": [OWNER],
                "baseline_branch": BASELINE_GH,
                "comments": [intake_comment],
                "merged_prs": {
                    "3.1#1": {"pr": f"{GH_REPO}#101", "repo": GH_REPO, "head": s1, "landed_sha": s1, "baseline_tip_sha": s1, "base_branch": BASELINE_GH, "merged_at": "2026-01-01T00:01:00Z", "after_comment_id": 1},
                    "3.2#1": {"pr": f"{GH_REPO}#102", "repo": GH_REPO, "head": s2, "landed_sha": s2, "baseline_tip_sha": s2, "base_branch": BASELINE_GH, "merged_at": "2026-01-01T00:02:00Z", "after_comment_id": 1},
                },
                "prs": {},
            }
            wl.append(f"{GH_REPO}#1", intake_comment, intake_rec)
            rec = reconcile_issue(
                issue,
                OWNER,
                write_log=wl,
                forge=gh,
                anchor_store=ast_store,
                check_host=False,
                check_baseline=True,
                check_worktrees=False,
            )
            self.assertEqual(rec.checks["baseline_commits"], "pass", rec.mismatches)
            self.assertEqual(rec.mismatches, [])

    def test_te2_gitlab_and_github_same_file_3way_merge_and_squash_dual_landing(self) -> None:
        base_text = "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n"
        p1_text = "line1-from-baseline\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n"
        p2_text = "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8-from-main\n"
        merged_text = "line1-from-baseline\nline2\nline3\nline4\nline5\nline6\nline7\nline8-from-main\n"

        # (a)+(b) GitLab: squash=True dual landing (landed_sha=Q, baseline_tip_sha=T=[A, Q]) + same-file clean 3-way merge H=[T, M1]
        gl_repo = _MockGitRepo(GL_REPO)
        a = gl_repo.add_commit(_sha("gl-A"), [], {"shared.txt": base_text, ".gitattributes": "*.txt text\n"})
        q = gl_repo.add_commit(_sha("gl-Q"), [a], {"shared.txt": p1_text, ".gitattributes": "*.txt text\n"})
        t = gl_repo.add_commit(_sha("gl-T"), [a, q], {"shared.txt": p1_text, ".gitattributes": "*.txt text\n"})
        m1 = gl_repo.add_commit(_sha("gl-M1"), [a], {"shared.txt": p2_text, ".gitattributes": "*.txt text\n"})
        h = gl_repo.add_commit(_sha("gl-H"), [t, m1], {"shared.txt": merged_text, ".gitattributes": "*.txt text\n"})
        gl_repo.link_gitlab_mr(q, iid=11, target_branch=BASELINE_GL)
        gl_repo.link_gitlab_mr(t, iid=11, target_branch=BASELINE_GL)
        gl_repo.set_branch("main", m1)
        gl_repo.set_branch(BASELINE_GL, h)

        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_repo.gitlab_runner(), retry_sleep=lambda _: None)
        res_gl = gl.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=a, expected_landed_commits=(q, t))
        self.assertEqual(res_gl["status"], "ok", res_gl)
        self.assertEqual(res_gl["unlinked_commits"], [])
        self.assertEqual(set(res_gl["pr_commits_verified"]), {q, t})
        self.assertEqual(res_gl["sync_merges"], {h: {"first_parent": t, "second_parent": m1}})

        # Negative dual-landing: claiming M1 (only reachable via P2, not in pr_verified_set) as expected_landed_commit MUST fail!
        res_p2_landed = gl.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=a, expected_landed_commits=(q, m1))
        self.assertEqual(res_p2_landed["status"], "mismatch", res_p2_landed)
        self.assertIn(m1, res_p2_landed["missing_expected_commits"])

        # Symmetric GitHub same-file clean 3-way merge + convergent same-file edit + >=300 files tree fallback
        gh_repo = _MockGitRepo(GH_REPO)
        ga = gh_repo.add_commit(_sha("gh-A"), [], {"shared.txt": base_text, "both.txt": "old\n"})
        gs1 = gh_repo.add_commit(_sha("gh-S1"), [ga], {"shared.txt": p1_text, "both.txt": "same\n"})
        gm1 = gh_repo.add_commit(_sha("gh-M1"), [ga], {"shared.txt": p2_text, "both.txt": "same\n"})
        gh1 = gh_repo.add_commit(_sha("gh-H1"), [gs1, gm1], {"shared.txt": merged_text, "both.txt": "same\n"})
        gh_repo.link_github_pr(gs1, number=21, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", gm1)
        gh_repo.set_branch(BASELINE_GH, gh1)

        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        res_gh = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ga, expected_landed_commits=(gs1,))
        self.assertEqual(res_gh["status"], "ok", res_gh)
        self.assertEqual(res_gh["unlinked_commits"], [])

        # GitHub >= 300 compare files triggers recursive git/trees fallback and still succeeds when truncated=False
        gh_repo.compare_file_overrides[(ga, gm1)] = [
            {"filename": f"bulk/f{i}.txt", "status": "added", "sha": _blob_sha(b"x")} for i in range(300)
        ]
        res_gh_300 = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ga, expected_landed_commits=(gs1,))
        self.assertEqual(res_gh_300["status"], "ok", res_gh_300)


class TestTE4AntiEvilMergeCounterexamples(unittest.TestCase):
    def test_te4_evil_merges_web_signature_rename_conflict_gitattributes_and_truncation(self) -> None:
        base_text = "a\nb\nc\nd\ne\nf\ng\n"
        p1_text = "a-p1\nb\nc\nd\ne\nf\ng\n"
        p2_text = "a\nb\nc\nd\ne\nf\ng-p2\n"
        clean_merged = "a-p1\nb\nc\nd\ne\nf\ng-p2\n"

        # (a) Untouched 3rd file injected OR single-side file tampered in H -> rejected on GitHub & GitLab
        for platform in ("github", "gitlab"):
            repo_name = GH_REPO if platform == "github" else GL_REPO
            bl = BASELINE_GH if platform == "github" else BASELINE_GL
            mr = _MockGitRepo(repo_name)
            a = mr.add_commit(_sha(f"{platform}-a1"), [], {"untouched.txt": "ok\n", "main.txt": "v0\n"})
            s1 = mr.add_commit(_sha(f"{platform}-s1"), [a], {"untouched.txt": "ok\n", "main.txt": "v0\n", "s.txt": "s\n"})
            m1 = mr.add_commit(_sha(f"{platform}-m1"), [a], {"untouched.txt": "ok\n", "main.txt": "v1\n"})
            # Inject backdoor into untouched.txt
            h_evil1 = mr.add_commit(_sha(f"{platform}-h1"), [s1, m1], {"untouched.txt": "EVIL\n", "main.txt": "v1\n", "s.txt": "s\n"})
            # Tamper single-side file main.txt
            h_evil2 = mr.add_commit(_sha(f"{platform}-h2"), [s1, m1], {"untouched.txt": "ok\n", "main.txt": "TAMPERED\n", "s.txt": "s\n"})
            if platform == "github":
                mr.link_github_pr(s1, number=1, base_branch=bl)
                forge: Any = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr.github_runner(), retry_sleep=lambda _: None)
            else:
                mr.link_gitlab_mr(s1, iid=1, target_branch=bl)
                forge = GitLabForge(owner=OWNER, pinned_token="tok", runner=mr.gitlab_runner(), retry_sleep=lambda _: None)
            mr.set_branch("main", m1)

            for h_bad in (h_evil1, h_evil2):
                mr.set_branch(bl, h_bad)
                res = forge.inspect_baseline_integrity(repo_name, bl, anchor_sha=a, expected_landed_commits=(s1,))
                self.assertEqual(res["status"], "mismatch", (platform, res))
                self.assertIn(h_bad, [u["sha"] for u in res["unlinked_commits"]])

        # (b) Same-file conflict manually resolved in H WITH GitHub Web verified signature -> STILL REJECTED!
        gh_web = _MockGitRepo(GH_REPO)
        a = gh_web.add_commit(_sha("web-A"), [], {"code.py": "x = 1\n"})
        s1 = gh_web.add_commit(_sha("web-S1"), [a], {"code.py": "x = 2\n"})
        m1 = gh_web.add_commit(_sha("web-M1"), [a], {"code.py": "x = 3\n"})
        h_web = gh_web.add_commit(
            _sha("web-H"),
            [s1, m1],
            {"code.py": "x = 2; steal_secret()\n"},
            message="Merge branch 'main' into loop/org+app-1-main",
            author={"name": "GitHub", "email": "noreply@github.com"},
            verification={"verified": True, "reason": "valid"},
        )
        gh_web.link_github_pr(s1, number=2, base_branch=BASELINE_GH)
        gh_web.set_branch("main", m1)
        gh_web.set_branch(BASELINE_GH, h_web)
        res_web = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_web.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1,)
        )
        self.assertEqual(res_web["status"], "mismatch", res_web)
        self.assertIn(h_web, [u["sha"] for u in res_web["unlinked_commits"]])

        # (c) Bilateral same-source rename conflict a->b vs a->c keeping both b and c (GitHub, GitLab & FakeForge)
        gh_ren = _MockGitRepo(GH_REPO)
        ra = gh_ren.add_commit(_sha("ren-A"), [], {"a.txt": "hello\n"})
        rs1 = gh_ren.add_commit(_sha("ren-S1"), [ra], {"b.txt": "hello\n"})
        rm1 = gh_ren.add_commit(_sha("ren-M1"), [ra], {"c.txt": "hello\n"})
        rh = gh_ren.add_commit(_sha("ren-H"), [rs1, rm1], {"b.txt": "hello\n", "c.txt": "hello\n"})
        gh_ren.link_github_pr(rs1, number=3, base_branch=BASELINE_GH)
        gh_ren.compare_file_overrides[(ra, rs1)] = [
            {"filename": "b.txt", "previous_filename": "a.txt", "status": "renamed", "sha": _blob_sha(b"hello\n")}
        ]
        gh_ren.compare_file_overrides[(ra, rm1)] = [
            {"filename": "c.txt", "previous_filename": "a.txt", "status": "renamed", "sha": _blob_sha(b"hello\n")}
        ]
        gh_ren.set_branch("main", rm1)
        gh_ren.set_branch(BASELINE_GH, rh)
        res_ren_gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_ren.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ra, expected_landed_commits=(rs1,)
        )
        self.assertEqual(res_ren_gh["status"], "mismatch", res_ren_gh)
        self.assertTrue(any("重命名冲突" in u["reason"] for u in res_ren_gh["unlinked_commits"]), res_ren_gh)

        # File/directory prefix conflict (foo vs foo/bar.txt)
        gh_pref = _MockGitRepo(GH_REPO)
        pa = gh_pref.add_commit(_sha("pref-A"), [], {"init.txt": "0\n"})
        ps1 = gh_pref.add_commit(_sha("pref-S1"), [pa], {"init.txt": "0\n", "foo": "file\n"})
        pm1 = gh_pref.add_commit(_sha("pref-M1"), [pa], {"init.txt": "0\n", "foo/bar.txt": "nested\n"})
        ph = gh_pref.add_commit(_sha("pref-H"), [ps1, pm1], {"init.txt": "0\n", "foo/bar.txt": "nested\n"})
        gh_pref.link_github_pr(ps1, number=4, base_branch=BASELINE_GH)
        gh_pref.set_branch("main", pm1)
        gh_pref.set_branch(BASELINE_GH, ph)
        res_pref = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_pref.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=pa, expected_landed_commits=(ps1,)
        )
        self.assertEqual(res_pref["status"], "mismatch", res_pref)
        self.assertTrue(any("前缀冲突" in u["reason"] for u in res_pref["unlinked_commits"]), res_pref)

        # (d) .gitattributes forbidding standard text merge: -merge, binary, merge=union, custom driver, filter=lfs
        for rule_name, attr_line in (
            ("unset-merge", "sub/f.txt -merge\n"),
            ("binary", "sub/f.txt binary\n"),
            ("union", "sub/f.txt merge=union\n"),
            ("custom-driver", "sub/f.txt merge=customdriver\n"),
            ("filter", "sub/f.txt filter=lfs\n"),
        ):
            with self.subTest(gitattributes_rule=rule_name):
                gl_attr = _MockGitRepo(GL_REPO)
                aa = gl_attr.add_commit(_sha(f"at-A-{rule_name}"), [], {".gitattributes": attr_line, "sub/f.txt": base_text})
                as1 = gl_attr.add_commit(_sha(f"at-S-{rule_name}"), [aa], {".gitattributes": attr_line, "sub/f.txt": p1_text})
                am1 = gl_attr.add_commit(_sha(f"at-M-{rule_name}"), [aa], {".gitattributes": attr_line, "sub/f.txt": p2_text})
                ah = gl_attr.add_commit(_sha(f"at-H-{rule_name}"), [as1, am1], {".gitattributes": attr_line, "sub/f.txt": clean_merged})
                gl_attr.link_gitlab_mr(as1, iid=5, target_branch=BASELINE_GL)
                gl_attr.set_branch("main", am1)
                gl_attr.set_branch(BASELINE_GL, ah)
                res_at = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_attr.gitlab_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
                    GL_REPO, BASELINE_GL, anchor_sha=aa, expected_landed_commits=(as1,)
                )
                self.assertEqual(res_at["status"], "mismatch", (rule_name, res_at))
                self.assertIn(ah, [u["sha"] for u in res_at["unlinked_commits"]])

        # Non-404 error reading .gitattributes MUST fail-closed (unavailable)
        gl_err = _MockGitRepo(GL_REPO)
        ea = gl_err.add_commit(_sha("err-A"), [], {"f.txt": base_text})
        es1 = gl_err.add_commit(_sha("err-S"), [ea], {"f.txt": p1_text})
        em1 = gl_err.add_commit(_sha("err-M"), [ea], {"f.txt": p2_text})
        eh = gl_err.add_commit(_sha("err-H"), [es1, em1], {"f.txt": clean_merged})
        gl_err.link_gitlab_mr(es1, iid=6, target_branch=BASELINE_GL)
        gl_err.set_branch("main", em1)
        gl_err.set_branch(BASELINE_GL, eh)
        gl_err.file_error_routes[(ea, ".gitattributes")] = (500, {"message": "internal error"})
        res_err = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_err.gitlab_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GL_REPO, BASELINE_GL, anchor_sha=ea, expected_landed_commits=(es1,)
        )
        self.assertEqual(res_err["status"], "unavailable", res_err)

        # (e) Truncation: GitHub >= 300 files + recursive tree truncated=True; GitLab straight overflow=True; FakeForge no-trees backdoor blocked
        gh_tr = _MockGitRepo(GH_REPO)
        ta = gh_tr.add_commit(_sha("tr-A"), [], {"x.txt": "0\n"})
        ts1 = gh_tr.add_commit(_sha("tr-S1"), [ta], {"x.txt": "0\n", "s.txt": "1\n"})
        tm1 = gh_tr.add_commit(_sha("tr-M1"), [ta], {"x.txt": "0\n", "m.txt": "2\n"})
        th = gh_tr.add_commit(_sha("tr-H"), [ts1, tm1], {"x.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gh_tr.link_github_pr(ts1, number=7, base_branch=BASELINE_GH)
        gh_tr.set_branch("main", tm1)
        gh_tr.set_branch(BASELINE_GH, th)
        gh_tr.compare_file_overrides[(ta, tm1)] = [
            {"filename": f"many/{i}.txt", "status": "added", "sha": _blob_sha(b"a")} for i in range(300)
        ]
        gh_tr.tree_truncated_shas.add(tm1)
        res_tr_gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_tr.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ta, expected_landed_commits=(ts1,)
        )
        self.assertEqual(res_tr_gh["status"], "mismatch", res_tr_gh)
        self.assertTrue(res_tr_gh["truncated"])
        self.assertIn(th, [u["sha"] for u in res_tr_gh["unlinked_commits"]])

        gl_ov = _MockGitRepo(GL_REPO)
        oa = gl_ov.add_commit(_sha("ov-A"), [], {"x.txt": "0\n"})
        os1 = gl_ov.add_commit(_sha("ov-S1"), [oa], {"x.txt": "0\n", "s.txt": "1\n"})
        om1 = gl_ov.add_commit(_sha("ov-M1"), [oa], {"x.txt": "0\n", "m.txt": "2\n"})
        oh = gl_ov.add_commit(_sha("ov-H"), [os1, om1], {"x.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_ov.link_gitlab_mr(os1, iid=8, target_branch=BASELINE_GL)
        gl_ov.set_branch("main", om1)
        gl_ov.set_branch(BASELINE_GL, oh)
        gl_ov.straight_extra_fields[(oa, om1)] = {"overflow": True}
        res_ov = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_ov.gitlab_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GL_REPO, BASELINE_GL, anchor_sha=oa, expected_landed_commits=(os1,)
        )
        self.assertEqual(res_ov["status"], "mismatch", res_ov)
        self.assertTrue(res_ov["truncated"])
        self.assertIn(oh, [u["sha"] for u in res_ov["unlinked_commits"]])

        # Intersection > 20 files budget -> fail-closed
        gh_21 = _MockGitRepo(GH_REPO)
        i_base = {f"inter/f{i}.txt": base_text for i in range(21)}
        i_p1 = {f"inter/f{i}.txt": p1_text for i in range(21)}
        i_p2 = {f"inter/f{i}.txt": p2_text for i in range(21)}
        i_h = {f"inter/f{i}.txt": clean_merged for i in range(21)}
        ia = gh_21.add_commit(_sha("i21-A"), [], i_base)
        is1 = gh_21.add_commit(_sha("i21-S1"), [ia], i_p1)
        im1 = gh_21.add_commit(_sha("i21-M1"), [ia], i_p2)
        ih = gh_21.add_commit(_sha("i21-H"), [is1, im1], i_h)
        gh_21.link_github_pr(is1, number=9, base_branch=BASELINE_GH)
        gh_21.set_branch("main", im1)
        gh_21.set_branch(BASELINE_GH, ih)
        res_i21 = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_21.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ia, expected_landed_commits=(is1,)
        )
        self.assertEqual(res_i21["status"], "mismatch", res_i21)
        self.assertIn(ih, [u["sha"] for u in res_i21["unlinked_commits"]])

        # FakeForge symmetric enforcement: rename conflict, .gitattributes -merge, and missing trees (no boolean backdoor)
        with tempfile.TemporaryDirectory() as tmp:
            ff = FakeForge(Path(tmp) / "store.json")
            ff.data["repos"][GH_REPO] = {
                "default_branch": "main",
                "default_branch_head": rm1,
                "ancestry": {rs1: [ra], rm1: [ra], rh: [rs1, rm1]},
                "trees": {
                    ra: {"a.txt": "hello\n"},
                    rs1: {"b.txt": "hello\n"},
                    rm1: {"c.txt": "hello\n"},
                    rh: {"b.txt": "hello\n", "c.txt": "hello\n"},
                },
                "baselines": {
                    BASELINE_GH: {
                        "tip": rh,
                        "commits": [{"sha": rs1, "via_pr": True}, {"sha": rm1}, {"sha": rh}],
                    }
                },
            }
            res_ff_ren = ff.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ra, expected_landed_commits=(rs1,))
            self.assertEqual(res_ff_ren["status"], "mismatch", res_ff_ren)
            self.assertTrue(any("重命名冲突" in u["reason"] for u in res_ff_ren["unlinked_commits"]), res_ff_ren)

            # Without trees, FakeForge MUST NOT exempt H
            ff.data["repos"][GH_REPO]["trees"] = {}
            res_ff_notree = ff.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ra, expected_landed_commits=(rs1,))
            self.assertEqual(res_ff_notree["status"], "mismatch", res_ff_notree)
            self.assertIn(rh, [u["sha"] for u in res_ff_notree["unlinked_commits"]])


class TestTE5TopologyAndZeroPrivatePushCounterexamples(unittest.TestCase):
    def test_te5_private_push_reversed_parents_non_default_p2_self_ref_and_noop_merge(self) -> None:
        # (a) Private push before sync: A -> X -> H=[X, M1]
        mr_a = _MockGitRepo(GH_REPO)
        a = mr_a.add_commit(_sha("t5a-A"), [], {"f.txt": "0\n"})
        x = mr_a.add_commit(_sha("t5a-X"), [a], {"f.txt": "0\n", "priv.txt": "x\n"})
        m1 = mr_a.add_commit(_sha("t5a-M1"), [a], {"f.txt": "0\n", "m.txt": "m\n"})
        h = mr_a.add_commit(_sha("t5a-H"), [x, m1], {"f.txt": "0\n", "priv.txt": "x\n", "m.txt": "m\n"})
        mr_a.set_branch("main", m1)
        mr_a.set_branch(BASELINE_GH, h)
        res_a = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_a.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=a
        )
        self.assertEqual(res_a["status"], "mismatch", res_a)
        unlinked_a = {u["sha"] for u in res_a["unlinked_commits"]}
        self.assertTrue({x, h}.issubset(unlinked_a), res_a)

        # (b) Private push after sync: A -> S1 -> H=[S1, M1] -> Y
        mr_b = _MockGitRepo(GH_REPO)
        ba = mr_b.add_commit(_sha("t5b-A"), [], {"f.txt": "0\n"})
        bs1 = mr_b.add_commit(_sha("t5b-S1"), [ba], {"f.txt": "0\n", "s.txt": "1\n"})
        bm1 = mr_b.add_commit(_sha("t5b-M1"), [ba], {"f.txt": "0\n", "m.txt": "2\n"})
        bh = mr_b.add_commit(_sha("t5b-H"), [bs1, bm1], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        by = mr_b.add_commit(_sha("t5b-Y"), [bh], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n", "sneak.txt": "y\n"})
        mr_b.link_github_pr(bs1, number=10, base_branch=BASELINE_GH)
        mr_b.set_branch("main", bm1)
        mr_b.set_branch(BASELINE_GH, by)
        res_b = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_b.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ba, expected_landed_commits=(bs1,)
        )
        self.assertEqual(res_b["status"], "mismatch", res_b)
        self.assertEqual([u["sha"] for u in res_b["unlinked_commits"]], [by])

        # (c) Reversed parents H=[M1, S1]
        mr_c = _MockGitRepo(GH_REPO)
        ca = mr_c.add_commit(_sha("t5c-A"), [], {"f.txt": "0\n"})
        cs1 = mr_c.add_commit(_sha("t5c-S1"), [ca], {"f.txt": "0\n", "s.txt": "1\n"})
        cm1 = mr_c.add_commit(_sha("t5c-M1"), [ca], {"f.txt": "0\n", "m.txt": "2\n"})
        ch = mr_c.add_commit(_sha("t5c-H"), [cm1, cs1], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        mr_c.link_github_pr(cs1, number=11, base_branch=BASELINE_GH)
        mr_c.set_branch("main", cm1)
        mr_c.set_branch(BASELINE_GH, ch)
        res_c = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_c.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ca, expected_landed_commits=(cs1,)
        )
        self.assertEqual(res_c["status"], "mismatch", res_c)
        self.assertIn(ch, [u["sha"] for u in res_c["unlinked_commits"]])

        # (d) Non-default P2 INCLUDING post-merge --merge self-reference bypass attack + legitimate post-merge contrast
        for platform in ("github", "gitlab"):
            repo_name = GH_REPO if platform == "github" else GL_REPO
            bl = BASELINE_GH if platform == "github" else BASELINE_GL
            mr_d = _MockGitRepo(repo_name)
            da = mr_d.add_commit(_sha(f"{platform}-d-A"), [], {"f.txt": "0\n"})
            ds1 = mr_d.add_commit(_sha(f"{platform}-d-S1"), [da], {"f.txt": "0\n", "s.txt": "1\n"})
            dm1 = mr_d.add_commit(_sha(f"{platform}-d-M1"), [da], {"f.txt": "0\n", "m.txt": "2\n"})
            de = mr_d.add_commit(_sha(f"{platform}-d-E"), [da], {"f.txt": "0\n", "evil.txt": "e\n"})
            dh_evil = mr_d.add_commit(_sha(f"{platform}-d-Hevil"), [ds1, de], {"f.txt": "0\n", "s.txt": "1\n", "evil.txt": "e\n"})
            l_evil = mr_d.add_commit(_sha(f"{platform}-d-Levil"), [dm1, dh_evil], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n", "evil.txt": "e\n"})
            # After --merge of baseline -> main, main points to l_evil = [dm1, dh_evil] so dh_evil & de are ancestors of main!
            mr_d.set_branch("main", l_evil)
            mr_d.set_branch(bl, dh_evil)
            if platform == "github":
                mr_d.link_github_pr(ds1, number=12, base_branch=bl)
                mr_d.mainline_prs.append({
                    "number": 99,
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": l_evil,
                    "head": {"ref": bl, "sha": dh_evil, "repo": {"full_name": repo_name}},
                    "base": {"ref": "main", "repo": {"full_name": repo_name}},
                })
                forge_d: Any = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_d.github_runner(), retry_sleep=lambda _: None)
            else:
                mr_d.link_gitlab_mr(ds1, iid=12, target_branch=bl)
                mr_d.mainline_prs.append({
                    "iid": 99,
                    "state": "merged",
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": l_evil,
                    "sha": dh_evil,
                    "source_branch": bl,
                    "target_branch": "main",
                    "source_project_id": mr_d.project_id,
                    "target_project_id": mr_d.project_id,
                })
                forge_d = GitLabForge(owner=OWNER, pinned_token="tok", runner=mr_d.gitlab_runner(), retry_sleep=lambda _: None)
            res_selfref = forge_d.inspect_baseline_integrity(repo_name, bl, anchor_sha=da, expected_landed_commits=(ds1,), target_ref=dh_evil)
            self.assertEqual(res_selfref["status"], "mismatch", (platform, res_selfref))
            self.assertIn(dh_evil, [u["sha"] for u in res_selfref["unlinked_commits"]])

            # Positive post-merge contrast: legitimate H_ok=[ds1, dm1] merged via L_ok=[dm1, H_ok] passes!
            dh_ok = mr_d.add_commit(_sha(f"{platform}-d-Hok"), [ds1, dm1], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
            l_ok = mr_d.add_commit(_sha(f"{platform}-d-Lok"), [dm1, dh_ok], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
            mr_d.set_branch("main", l_ok)
            mr_d.mainline_prs.clear()
            if platform == "github":
                mr_d.mainline_prs.append({
                    "number": 100,
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": l_ok,
                    "head": {"ref": bl, "sha": dh_ok, "repo": {"full_name": repo_name}},
                    "base": {"ref": "main", "repo": {"full_name": repo_name}},
                })
            else:
                mr_d.mainline_prs.append({
                    "iid": 100,
                    "state": "merged",
                    "merged_at": "2026-01-02T00:00:00Z",
                    "merge_commit_sha": l_ok,
                    "sha": dh_ok,
                    "source_branch": bl,
                    "target_branch": "main",
                    "source_project_id": mr_d.project_id,
                    "target_project_id": mr_d.project_id,
                })
            res_ok_post = forge_d.inspect_baseline_integrity(repo_name, bl, anchor_sha=da, expected_landed_commits=(ds1,), target_ref=dh_ok)
            self.assertEqual(res_ok_post["status"], "ok", (platform, res_ok_post))

        # Fast-forward self-reference attack: H=[ds1, de] FF-merged onto main via baseline_branch -> main PR -> MUST reject!
        mr_ff = _MockGitRepo(GH_REPO)
        ffa = mr_ff.add_commit(_sha("ff-A"), [], {"f.txt": "0\n"})
        ffs1 = mr_ff.add_commit(_sha("ff-S1"), [ffa], {"f.txt": "0\n", "s.txt": "1\n"})
        ffe = mr_ff.add_commit(_sha("ff-E"), [ffa], {"f.txt": "0\n", "e.txt": "evil\n"})
        ffh = mr_ff.add_commit(_sha("ff-H"), [ffs1, ffe], {"f.txt": "0\n", "s.txt": "1\n", "e.txt": "evil\n"})
        mr_ff.link_github_pr(ffs1, number=14, base_branch=BASELINE_GH)
        # Mainline PR from baseline_branch -> main fast-forwarded ffh onto main, so /commits/{ffe}/pulls returns our own baseline PR!
        mr_ff.link_github_pr(ffe, number=98, base_branch="main", head_branch=BASELINE_GH)
        mr_ff.set_branch("main", ffh)
        mr_ff.set_branch(BASELINE_GH, ffh)
        res_ff_self = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_ff.github_runner(), retry_sleep=lambda _: None).inspect_baseline_integrity(
            GH_REPO, BASELINE_GH, anchor_sha=ffa, expected_landed_commits=(ffs1,), target_ref=ffh
        )
        self.assertEqual(res_ff_self["status"], "mismatch", res_ff_self)
        self.assertIn(ffh, [u["sha"] for u in res_ff_self["unlinked_commits"]])

        # (e) Empty no-op merge (P2=A has 0 new commits vs P1=S1) AND 3-parent octopus merge -> both rejected!
        mr_e = _MockGitRepo(GH_REPO)
        ea = mr_e.add_commit(_sha("t5e-A"), [], {"f.txt": "0\n"})
        es1 = mr_e.add_commit(_sha("t5e-S1"), [ea], {"f.txt": "0\n", "s.txt": "1\n"})
        em1 = mr_e.add_commit(_sha("t5e-M1"), [ea], {"f.txt": "0\n", "m.txt": "2\n"})
        eh_noop = mr_e.add_commit(_sha("t5e-Hnoop"), [es1, ea], {"f.txt": "0\n", "s.txt": "1\n"})
        eh_octo = mr_e.add_commit(_sha("t5e-Hocto"), [es1, em1, ea], {"f.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        mr_e.link_github_pr(es1, number=13, base_branch=BASELINE_GH)
        mr_e.set_branch("main", em1)
        gh_e = GitHubForge(owner=OWNER, pinned_token="tok", runner=mr_e.github_runner(), retry_sleep=lambda _: None)

        mr_e.set_branch(BASELINE_GH, eh_noop)
        res_noop = gh_e.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ea, expected_landed_commits=(es1,))
        self.assertEqual(res_noop["status"], "mismatch", res_noop)
        self.assertIn(eh_noop, [u["sha"] for u in res_noop["unlinked_commits"]])

        mr_e.set_branch(BASELINE_GH, eh_octo)
        res_octo = gh_e.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=ea, expected_landed_commits=(es1,))
        self.assertEqual(res_octo["status"], "mismatch", res_octo)
        self.assertIn(eh_octo, [u["sha"] for u in res_octo["unlinked_commits"]])


class TestTE6AndTE7DeletedBaselineLandingAndSyncChain(unittest.TestCase):
    def _seed_issue_with_stage_and_mainline_confirm(
        self,
        *,
        repo: str,
        baseline: str,
        anchor: str,
        stage_landed: str,
        stage_tip: str,
        stage_pr_id: str,
        confirm_targets: dict[str, dict[str, str]] | None,
        ask_targets: dict[str, dict[str, str]] | None,
        delegate_merge: bool = True,
        squash: bool = False,
        extra_comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        comments = [
            {
                "id": 1,
                "author": OWNER,
                "created_at": "2026-01-01T00:00:00Z",
                "body": _rec_body(
                    {
                        "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "",
                        "refs": [f"baseline-anchor:{repo}:{anchor}"], "source": "用户", "repos": [repo],
                        "at": "2026-01-01T00:00:00Z",
                    },
                    "需求",
                ),
            },
            {
                "id": 2,
                "author": OWNER,
                "created_at": "2026-01-01T00:01:00Z",
                "body": _rec_body(
                    {
                        "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                        "version": 1, "tier": "定型", "mainline_merge": True, "retro": False,
                        "gates": {}, "review_limit": 2,
                        "confirm": {"需求设计": "关", "测试期望": "关", "合并进基线": "关", "合并主分支": "开"},
                        "stages": [{"id": "3.1", "name": "交付", "task": "交付", "repo": repo, "done_when": ["C1"]}],
                        "at": "2026-01-01T00:01:00Z",
                    },
                    "路线",
                ),
            },
            {
                "id": 3,
                "author": OWNER,
                "created_at": "2026-01-01T00:01:10Z",
                "body": _rec_body(
                    {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "2026-01-01T00:01:10Z"},
                    "开工",
                ),
            },
            {
                "id": 4,
                "author": OWNER,
                "created_at": "2026-01-01T00:01:20Z",
                "body": _rec_body(
                    {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "hash": "e3b0c44298fc", "design_hash": "e3b0c44298fc", "te_hash": "e3b0c44298fc", "missing": [], "at": "2026-01-01T00:01:20Z"},
                    "设计",
                ),
            },
            {
                "id": 5,
                "author": OWNER,
                "created_at": "2026-01-01T00:02:00Z",
                "body": _rec_body(
                    {"v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": "t", "session": "阶段", "repo": repo, "branch": "loopwork/s31", "done_when": ["C1"], "at": "2026-01-01T00:02:00Z"},
                    "简报",
                ),
            },
            {
                "id": 6,
                "author": OWNER,
                "created_at": "2026-01-01T00:03:00Z",
                "body": _rec_body(
                    {
                        "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                        "refs": ["brief:3.1#1"], "status": "完成",
                        "delivery_pr": {
                            "pr": stage_pr_id,
                            "repo": repo,
                            "head": stage_landed,
                            "head_branch": "loopwork/s31",
                            "base_branch": baseline,
                        },
                        "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                        "reviews": [{"round": 1, "by": "独立实证", "verdict": "通过", "blocking": 0, "summary": "ok"}],
                        "at": "2026-01-01T00:03:00Z",
                    },
                    "回执",
                ),
            },
            {
                "id": 7,
                "author": OWNER,
                "created_at": "2026-01-01T00:03:10Z",
                "body": _rec_body(
                    {"v": 1, "kind": "stopped", "key": "stopped:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "refs": ["brief:3.1#1"], "reason": "done", "at": "2026-01-01T00:03:10Z"},
                    "停",
                ),
            },
            {
                "id": 8,
                "author": OWNER,
                "created_at": "2026-01-01T00:03:20Z",
                "body": _rec_body(
                    {
                        "v": 1, "kind": "confirm",
                        "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(stage_pr_id)}:{stage_landed[:8]}",
                        "by": "偏好", "stage": "3.1", "attempt": 1, "refs": [], "decision": "同意",
                        "pr": stage_pr_id, "head": stage_landed, "at": "2026-01-01T00:03:20Z",
                    },
                    "自动同意",
                ),
            },
        ]
        if ask_targets is not None or confirm_targets is not None or extra_comments is None:
            ask_rec: dict[str, Any] = {
                "v": 1, "kind": "ask", "key": "ask:合并主分支:mainline:p1:r1", "by": "调度", "stage": "", "refs": ["plan:v1"],
                "topic": "合并主分支", "options": [], "recommendation": "同意", "at": "2026-01-01T00:05:00Z",
            }
            if ask_targets is not None:
                ask_rec["targets"] = ask_targets
            comments.append({
                "id": 9, "author": OWNER, "created_at": "2026-01-01T00:05:00Z",
                "body": _rec_body(ask_rec, "请确认合并主分支"),
            })
            conf_rec: dict[str, Any] = {
                "v": 1, "kind": "confirm", "key": "confirm:ask:合并主分支:mainline:p1:r1", "by": "用户", "stage": "",
                "refs": ["ask:合并主分支:mainline:p1:r1"], "decision": "同意", "at": "2026-01-01T00:05:10Z",
            }
            if delegate_merge:
                conf_rec["delegate_merge"] = True
            if confirm_targets is not None:
                conf_rec["targets"] = confirm_targets
            comments.append({
                "id": 10, "author": OWNER, "created_at": "2026-01-01T00:05:10Z",
                "body": _rec_body(conf_rec, "同意合入主分支"),
            })
        if extra_comments:
            comments.extend(extra_comments)

        merged_entry: dict[str, Any] = {
            "pr": stage_pr_id,
            "repo": repo,
            "head": stage_landed,
            "base_branch": baseline,
            "merged_at": "2026-01-01T00:04:00Z",
            "after_comment_id": 8,
            "landed_sha": stage_landed,
            "baseline_tip_sha": stage_tip,
        }
        if squash:
            merged_entry["squash"] = True
            merged_entry["squash_commit_sha"] = stage_landed
            merged_entry["merge_commit_sha"] = stage_tip

        return {
            "repo": repo,
            "number": 1,
            "ref": f"{repo}#1",
            "title": "DeletedBaseline",
            "body": "",
            "state": "open",
            "labels": ["loop"],
            "assignees": [OWNER],
            "baseline_branch": baseline,
            "comments": comments,
            "merged_prs": {"3.1#1": merged_entry},
            "prs": {
                "3.1#1": {
                    **merged_entry,
                    "head_branch": "loopwork/s31",
                    "state": "merged",
                    "merged": True,
                }
            },
        }

    def test_te6_deleted_baseline_locked_sync_chain_gitlab_github_and_fake_close_complete(self) -> None:
        # 1) GitLab dual landing (Q + T) -> forward sync H=[T, M1] -> delegate_merge=True & delegate_merge=False -> deleted baseline verified!
        gl_repo = _MockGitRepo(GL_REPO)
        a = gl_repo.add_commit(_sha("te6-gl-A"), [], {"a.txt": "0\n"})
        q = gl_repo.add_commit(_sha("te6-gl-Q"), [a], {"a.txt": "0\n", "s.txt": "1\n"})
        t = gl_repo.add_commit(_sha("te6-gl-T"), [a, q], {"a.txt": "0\n", "s.txt": "1\n"})
        m1 = gl_repo.add_commit(_sha("te6-gl-M1"), [a], {"a.txt": "0\n", "m.txt": "2\n"})
        h = gl_repo.add_commit(_sha("te6-gl-H"), [t, m1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        sq_main = gl_repo.add_commit(_sha("te6-gl-SqMain"), [m1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_repo.link_gitlab_mr(q, iid=31, target_branch=BASELINE_GL)
        gl_repo.link_gitlab_mr(t, iid=31, target_branch=BASELINE_GL)
        gl_repo.set_branch("main", sq_main)
        # Baseline branch DELETED after mainline squash merge!
        gl_repo.mainline_prs.append({
            "iid": 90,
            "state": "merged",
            "merged_at": "2026-01-01T00:06:00Z",
            "source_branch": BASELINE_GL,
            "target_branch": "main",
            "source_project_id": gl_repo.project_id,
            "target_project_id": gl_repo.project_id,
            "sha": h,
            "squash": True,
            "squash_commit_sha": sq_main,
            "merge_commit_sha": None,
        })

        for delegate_flag, conf_tgts in ((True, {GL_REPO: {"base_branch": "main", "head": h}}), (False, None)):
            with self.subTest(gitlab_delegate_merge=delegate_flag):
                gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_repo.gitlab_runner(), retry_sleep=lambda _: None)
                with tempfile.TemporaryDirectory() as tmp:
                    issue = self._seed_issue_with_stage_and_mainline_confirm(
                        repo=GL_REPO,
                        baseline=BASELINE_GL,
                        anchor=a,
                        stage_landed=q,
                        stage_tip=t,
                        stage_pr_id=f"{GL_REPO}!31",
                        ask_targets={GL_REPO: {"base_branch": "main", "head": h}},
                        confirm_targets=conf_tgts,
                        delegate_merge=delegate_flag,
                        squash=True,
                    )
                    # Hydrate via self_hydrated_prs path bypasses remote stage get_pr while hitting real GitLab probes
                    gl_wrapped = gl
                    with mock.patch.object(gl_wrapped, "get_pr", return_value=issue["prs"]["3.1#1"]):
                        hydrated = hydrate_issue_prs(
                            gl_wrapped,
                            issue,
                            OWNER,
                            witness_store=MergeWitnessStore(fallback_dir=Path(tmp)),
                            force_mainline_check=True,
                        )
                    self.assertEqual(hydrated["merged_prs"]["3.1#1"]["baseline_tip_sha"], t)
                    self.assertEqual(hydrated["mainline_evidence"][GL_REPO]["stage_baseline_tip"], t)
                    self.assertEqual(hydrated["mainline_evidence"][GL_REPO]["expected_baseline_tip"], h)
                    self.assertTrue(hydrated["mainline_status"]["verified"], hydrated["mainline_status"])
                    self.assertEqual(_verified_deleted_baseline_target_ref(hydrated, GL_REPO), h)

                    bl_st, bl_mis = evaluate_issue_baseline_integrity(
                        hydrated,
                        fold_issue_from(hydrated, OWNER),
                        forge=gl_wrapped,
                        fallback_dir=Path(tmp),
                    )
                    self.assertEqual(bl_st, "pass", bl_mis)

        # 2) FakeForge full E2E: `loop close --result 完成 --all-steps` succeeds on deleted baseline with locked sync chain!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"owner": OWNER, "repos": [GH_REPO]}), encoding="utf-8")

            fa = _sha("te6-f-A")
            fs1 = _sha("te6-f-S1")
            fm1 = _sha("te6-f-M1")
            fh = _sha("te6-f-H")
            fl_main = _sha("te6-f-Lmain")
            ff = FakeForge(store_path)
            iss = self._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=fa,
                stage_landed=fs1,
                stage_tip=fs1,
                stage_pr_id=f"{GH_REPO}#10",
                ask_targets={GH_REPO: {"base_branch": "main", "head": fh}},
                confirm_targets={GH_REPO: {"base_branch": "main", "head": fh}},
                delegate_merge=True,
            )
            ff.data["repos"][GH_REPO] = {
                "issues": {"1": iss},
                "default_branch": "main",
                "default_branch_head": fl_main,
                "ancestry": {fs1: [fa], fm1: [fa], fh: [fs1, fm1], fl_main: [fm1, fh]},
                "trees": {
                    fa: {"a.txt": "0\n"},
                    fs1: {"a.txt": "0\n", "s.txt": "1\n"},
                    fm1: {"a.txt": "0\n", "m.txt": "2\n"},
                    fh: {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"},
                },
                "extra_prs": [
                    {
                        "pr": f"{GH_REPO}#99",
                        "repo": GH_REPO,
                        "head": fh,
                        "head_branch": BASELINE_GH,
                        "base_branch": "main",
                        "state": "merged",
                        "merged": True,
                        "merge_commit_sha": fl_main,
                        "landed_sha": fl_main,
                        "merged_at": "2026-01-01T00:06:00Z",
                        "after_comment_id": 10,
                    }
                ],
                "baselines": {
                    BASELINE_GH: {
                        "deleted": True,
                        "deleted_tip": fh,
                        "commits": [{"sha": fs1, "via_pr": True}, {"sha": fm1}, {"sha": fh}],
                    }
                },
            }
            ff.data["next_comment_id"] = 20
            ff.save()

            wl = JsonlWriteLogStore(home / "write-log.jsonl")
            for c in iss["comments"]:
                from xxn_lite_loop.schema import parse_comment_record
                rec = parse_comment_record(c)
                assert rec is not None
                wl.append(f"{GH_REPO}#1", c, rec)

            out_buf, err_buf = io.StringIO(), io.StringIO()
            prev_cwd = os.getcwd()
            try:
                os.chdir(partner_dir)
                with (
                    mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = loop_cli.main(
                        [
                            "--store", str(store_path),
                            "--config", str(config_path),
                            "close", "--issue", f"{GH_REPO}#1",
                            "--result", "完成", "--reason", "全部验收通过", "--all-steps",
                        ]
                    )
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 0, f"stdout={out_buf.getvalue()} stderr={err_buf.getvalue()}")
            final_issue = FakeForge(store_path).get_issue(f"{GH_REPO}#1")
            self.assertIn("loop:已结束", final_issue["labels"])
            self.assertEqual(final_issue["merged_prs"]["3.1#1"]["baseline_tip_sha"], fs1)

        # 3) GitHub deleted baseline + local MergeWitnessStore fallback (ask without targets) AND newer-ask invalidation
        gh_repo = _MockGitRepo(GH_REPO)
        ga = gh_repo.add_commit(_sha("te6-gh-A"), [], {"a.txt": "0\n"})
        gs1 = gh_repo.add_commit(_sha("te6-gh-S1"), [ga], {"a.txt": "0\n", "s.txt": "1\n"})
        gm1 = gh_repo.add_commit(_sha("te6-gh-M1"), [ga], {"a.txt": "0\n", "m.txt": "2\n"})
        gh_sync = gh_repo.add_commit(_sha("te6-gh-H"), [gs1, gm1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_main = gh_repo.add_commit(_sha("te6-gh-L"), [gm1, gh_sync], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gh_repo.link_github_pr(gs1, number=41, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", gl_main)
        gh_repo.mainline_prs.append({
            "number": 91,
            "merged_at": "2026-01-01T00:06:00Z",
            "merge_commit_sha": gl_main,
            "head": {"ref": BASELINE_GH, "sha": gh_sync, "repo": {"full_name": GH_REPO}},
            "base": {"ref": "main", "repo": {"full_name": GH_REPO}},
        })
        gh_forge = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        with tempfile.TemporaryDirectory() as tmp:
            w_store = MergeWitnessStore(fallback_dir=Path(tmp))
            w_store.save(
                f"{GH_REPO}#1",
                f"mainline:{GH_REPO}",
                repo=GH_REPO,
                pr_id=f"{GH_REPO}#91",
                head=gh_sync,
                base_branch="main",
                confirm_cid=10,
                confirm_key="confirm:ask:合并主分支:mainline:p1:r1",
                expected_head=gh_sync,
                expected_base_branch="main",
            )
            iss_w = self._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=ga,
                stage_landed=gs1,
                stage_tip=gs1,
                stage_pr_id=f"{GH_REPO}#41",
                ask_targets=None,
                confirm_targets=None,
                delegate_merge=False,
            )
            with mock.patch.object(gh_forge, "get_pr", return_value=iss_w["prs"]["3.1#1"]):
                hyd_w = hydrate_issue_prs(gh_forge, iss_w, OWNER, witness_store=w_store, force_mainline_check=True)
            self.assertTrue(hyd_w["mainline_status"]["verified"], hyd_w["mainline_status"])
            self.assertEqual(hyd_w["mainline_evidence"][GH_REPO]["stage_baseline_tip"], gs1)
            self.assertEqual(hyd_w["mainline_evidence"][GH_REPO]["expected_baseline_tip"], gh_sync)
            self.assertEqual(_verified_deleted_baseline_target_ref(hyd_w, GH_REPO), gh_sync)

            # Adding a newer mainline ask invalidates the older witness -> fail-closed!
            iss_w_stale = self._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=ga,
                stage_landed=gs1,
                stage_tip=gs1,
                stage_pr_id=f"{GH_REPO}#41",
                ask_targets=None,
                confirm_targets=None,
                delegate_merge=False,
                extra_comments=[
                    {
                        "id": 11,
                        "author": OWNER,
                        "created_at": "2026-01-01T00:05:30Z",
                        "body": _rec_body(
                            {
                                "v": 1, "kind": "ask", "key": "ask:合并主分支:mainline:p1:r2", "by": "调度",
                                "stage": "", "refs": ["plan:v1"], "topic": "合并主分支", "options": [],
                                "recommendation": "同意", "at": "2026-01-01T00:05:30Z",
                            },
                            "新一轮主干提问",
                        ),
                    }
                ],
            )
            with mock.patch.object(gh_forge, "get_pr", return_value=iss_w_stale["prs"]["3.1#1"]):
                hyd_stale = hydrate_issue_prs(gh_forge, iss_w_stale, OWNER, witness_store=w_store, force_mainline_check=True)
            self.assertFalse(hyd_stale["mainline_status"]["verified"], hyd_stale["mainline_status"])
            self.assertIsNone(_verified_deleted_baseline_target_ref(hyd_stale, GH_REPO))

            # delegate_merge=True with mismatched confirm_rec.targets MUST fail-closed (no promotion)
            iss_mismatch_conf = self._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=ga,
                stage_landed=gs1,
                stage_tip=gs1,
                stage_pr_id=f"{GH_REPO}#41",
                ask_targets={GH_REPO: {"base_branch": "main", "head": gh_sync}},
                confirm_targets={GH_REPO: {"base_branch": "main", "head": gs1}},
                delegate_merge=True,
            )
            with mock.patch.object(gh_forge, "get_pr", return_value=iss_mismatch_conf["prs"]["3.1#1"]):
                hyd_mc = hydrate_issue_prs(gh_forge, iss_mismatch_conf, OWNER, witness_store=w_store, force_mainline_check=True)
            self.assertFalse(hyd_mc["mainline_status"]["verified"], hyd_mc["mainline_status"])
            self.assertIsNone(_verified_deleted_baseline_target_ref(hyd_mc, GH_REPO))

    def test_te7_deleted_baseline_unlocked_or_invalid_sync_chain_rejected_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True, exist_ok=True)
            store_path = root / "store.json"
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"owner": OWNER, "repos": [GH_REPO]}), encoding="utf-8")

            fa = _sha("te7-A")
            fc1 = _sha("te7-C1")
            fc2 = _sha("te7-C2")  # multi-commit rebase tip (landed_sha=C1, baseline_tip_sha=C2)
            fm1 = _sha("te7-M1")
            fm2 = _sha("te7-M2")
            fh1 = _sha("te7-H1")
            fh2 = _sha("te7-H2")  # unlocked newer sync commit
            fh_skip = _sha("te7-Hskip")  # skips C2 (parent is C1 instead of C2)
            fh_evil = _sha("te7-Hevil")  # evil merge tampering tree
            fl_main = _sha("te7-Lmain")

            # (a) Unlocked H2 (confirm only locked H1, but deleted baseline mainline PR merged H2)
            ff = FakeForge(store_path)
            iss_unlocked = self._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=fa,
                stage_landed=fc1,
                stage_tip=fc2,
                stage_pr_id=f"{GH_REPO}#10",
                ask_targets={GH_REPO: {"base_branch": "main", "head": fh1}},
                confirm_targets={GH_REPO: {"base_branch": "main", "head": fh1}},
                delegate_merge=True,
            )
            ff.data["repos"][GH_REPO] = {
                "issues": {"1": iss_unlocked},
                "default_branch": "main",
                "default_branch_head": fl_main,
                "ancestry": {fc1: [fa], fc2: [fc1], fm1: [fa], fm2: [fm1], fh1: [fc2, fm1], fh2: [fh1, fm2], fl_main: [fm2, fh2]},
                "trees": {
                    fa: {"a.txt": "0\n"},
                    fc1: {"a.txt": "0\n", "c1.txt": "1\n"},
                    fc2: {"a.txt": "0\n", "c1.txt": "1\n", "c2.txt": "2\n"},
                    fm1: {"a.txt": "0\n", "m1.txt": "m1\n"},
                    fm2: {"a.txt": "0\n", "m1.txt": "m1\n", "m2.txt": "m2\n"},
                    fh1: {"a.txt": "0\n", "c1.txt": "1\n", "c2.txt": "2\n", "m1.txt": "m1\n"},
                    fh2: {"a.txt": "0\n", "c1.txt": "1\n", "c2.txt": "2\n", "m1.txt": "m1\n", "m2.txt": "m2\n"},
                },
                "extra_prs": [
                    {
                        "pr": f"{GH_REPO}#99",
                        "repo": GH_REPO,
                        "head": fh2,
                        "head_branch": BASELINE_GH,
                        "base_branch": "main",
                        "state": "merged",
                        "merged": True,
                        "merge_commit_sha": fl_main,
                        "landed_sha": fl_main,
                        "merged_at": "2026-01-01T00:06:00Z",
                        "after_comment_id": 10,
                    }
                ],
                "baselines": {
                    BASELINE_GH: {
                        "deleted": True,
                        "deleted_tip": fh2,
                        "commits": [{"sha": fc1, "via_pr": True}, {"sha": fc2, "via_pr": True}, {"sha": fm1}, {"sha": fh1}, {"sha": fm2}, {"sha": fh2}],
                    }
                },
            }
            ff.data["next_comment_id"] = 20
            ff.save()
            hydrated_a = hydrate_issue_prs(ff, ff.get_issue(f"{GH_REPO}#1"), OWNER, force_mainline_check=True)
            self.assertFalse(hydrated_a["mainline_status"]["verified"], hydrated_a["mainline_status"])
            self.assertIsNone(_verified_deleted_baseline_target_ref(hydrated_a, GH_REPO))

            # (b1) Confirmed H_skip=[C1, M1] skips multi-commit rebase stage_baseline_tip C2 -> REJECTED!
            # (b2) Confirmed H_evil=[C2, M1] contains evil merge tampering tree -> REJECTED!
            for label, bad_head, bad_parents, bad_tree, bad_commits in (
                (
                    "skip-stage-tip",
                    fh_skip,
                    [fc1, fm1],
                    {"a.txt": "0\n", "c1.txt": "1\n", "m1.txt": "m1\n"},
                    [{"sha": fc1, "via_pr": True}, {"sha": fm1}, {"sha": fh_skip}],
                ),
                (
                    "evil-merge",
                    fh_evil,
                    [fc2, fm1],
                    {"a.txt": "EVIL\n", "c1.txt": "1\n", "c2.txt": "2\n", "m1.txt": "m1\n"},
                    [{"sha": fc1, "via_pr": True}, {"sha": fc2, "via_pr": True}, {"sha": fm1}, {"sha": fh_evil}],
                ),
            ):
                with self.subTest(case=label):
                    iss_bad = self._seed_issue_with_stage_and_mainline_confirm(
                        repo=GH_REPO,
                        baseline=BASELINE_GH,
                        anchor=fa,
                        stage_landed=fc1,
                        stage_tip=fc2,
                        stage_pr_id=f"{GH_REPO}#10",
                        ask_targets={GH_REPO: {"base_branch": "main", "head": bad_head}},
                        confirm_targets={GH_REPO: {"base_branch": "main", "head": bad_head}},
                        delegate_merge=True,
                    )
                    ff_bad = FakeForge(store_path)
                    ff_bad.data["repos"][GH_REPO] = {
                        "issues": {"1": iss_bad},
                        "default_branch": "main",
                        "default_branch_head": fl_main,
                        "ancestry": {fc1: [fa], fc2: [fc1], fm1: [fa], bad_head: bad_parents, fl_main: [fm1, bad_head]},
                        "trees": {
                            fa: {"a.txt": "0\n"},
                            fc1: {"a.txt": "0\n", "c1.txt": "1\n"},
                            fc2: {"a.txt": "0\n", "c1.txt": "1\n", "c2.txt": "2\n"},
                            fm1: {"a.txt": "0\n", "m1.txt": "m1\n"},
                            bad_head: bad_tree,
                        },
                        "extra_prs": [
                            {
                                "pr": f"{GH_REPO}#99",
                                "repo": GH_REPO,
                                "head": bad_head,
                                "head_branch": BASELINE_GH,
                                "base_branch": "main",
                                "state": "merged",
                                "merged": True,
                                "merge_commit_sha": fl_main,
                                "landed_sha": fl_main,
                                "merged_at": "2026-01-01T00:06:00Z",
                                "after_comment_id": 10,
                            }
                        ],
                        "baselines": {
                            BASELINE_GH: {
                                "deleted": True,
                                "deleted_tip": bad_head,
                                "commits": bad_commits,
                            }
                        },
                    }
                    ff_bad.data["next_comment_id"] = 20
                    ff_bad.save()

                    wl_path = home / "write-log.jsonl"
                    if wl_path.exists():
                        wl_path.unlink()
                    wl = JsonlWriteLogStore(wl_path)
                    for c in iss_bad["comments"]:
                        from xxn_lite_loop.schema import parse_comment_record
                        rec = parse_comment_record(c)
                        assert rec is not None
                        wl.append(f"{GH_REPO}#1", c, rec)

                    hydrated_bad = hydrate_issue_prs(ff_bad, ff_bad.get_issue(f"{GH_REPO}#1"), OWNER, force_mainline_check=True)
                    self.assertFalse(hydrated_bad["mainline_status"]["verified"], hydrated_bad["mainline_status"])
                    self.assertIsNone(_verified_deleted_baseline_target_ref(hydrated_bad, GH_REPO))

                    # (c) loop close --result 完成 MUST fail rc=1 with ZERO remote writes
                    before_comments = len(FakeForge(store_path).get_issue(f"{GH_REPO}#1")["comments"])
                    before_labels = list(FakeForge(store_path).get_issue(f"{GH_REPO}#1")["labels"])
                    out_buf, err_buf = io.StringIO(), io.StringIO()
                    prev_cwd = os.getcwd()
                    try:
                        os.chdir(partner_dir)
                        with (
                            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}),
                            redirect_stdout(out_buf),
                            redirect_stderr(err_buf),
                        ):
                            rc = loop_cli.main(
                                [
                                    "--store", str(store_path),
                                    "--config", str(config_path),
                                    "close", "--issue", f"{GH_REPO}#1",
                                    "--result", "完成", "--reason", "尝试强关", "--all-steps",
                                ]
                            )
                    finally:
                        os.chdir(prev_cwd)
                    self.assertEqual(rc, 1, f"expected rc=1, got {rc}; out={out_buf.getvalue()} err={err_buf.getvalue()}")
                    after_iss = FakeForge(store_path).get_issue(f"{GH_REPO}#1")
                    self.assertEqual(len(after_iss["comments"]), before_comments)
                    self.assertEqual(after_iss["labels"], before_labels)


class TestR1ReviewSecurityRegressions(unittest.TestCase):
    """Regressions for R1 auditor (7 blockers) and verifier (rename+edit in full-tree mode)."""

    def test_r1_1_leading_space_filename_not_normalized_away(self) -> None:
        gh_repo = _MockGitRepo(GH_REPO)
        a = gh_repo.add_commit(_sha("r1-1-gh-A"), [], {"base.txt": "0\n"})
        s1 = gh_repo.add_commit(_sha("r1-1-gh-S1"), [a], {"base.txt": "0\n", "f": "same\n"})
        m1 = gh_repo.add_commit(_sha("r1-1-gh-M1"), [a], {"base.txt": "0\n", "f": "same\n"})
        h_evil = gh_repo.add_commit(_sha("r1-1-gh-H"), [s1, m1], {"base.txt": "0\n", "f": "same\n", " f": "evil\n"})
        gh_repo.link_github_pr(s1, number=1, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", m1)
        gh_repo.set_branch(BASELINE_GH, h_evil)
        gh = GitHubForge(owner=OWNER, runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        res_gh = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1,))
        self.assertEqual(res_gh["status"], "mismatch", res_gh)

        gl_repo = _MockGitRepo(GL_REPO)
        ga = gl_repo.add_commit(_sha("r1-1-gl-A"), [], {"base.txt": "0\n"})
        gs1 = gl_repo.add_commit(_sha("r1-1-gl-S1"), [ga], {"base.txt": "0\n", "f": "same\n"})
        gm1 = gl_repo.add_commit(_sha("r1-1-gl-M1"), [ga], {"base.txt": "0\n", "f": "same\n"})
        gh_e = gl_repo.add_commit(_sha("r1-1-gl-H"), [gs1, gm1], {"base.txt": "0\n", "f": "same\n", " f": "evil\n"})
        gl_repo.link_gitlab_mr(gs1, iid=1, target_branch=BASELINE_GL)
        gl_repo.set_branch("main", gm1)
        gl_repo.set_branch(BASELINE_GL, gh_e)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_repo.gitlab_runner(), retry_sleep=lambda _: None)
        res_gl = gl.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=ga, expected_landed_commits=(gs1,))
        self.assertEqual(res_gl["status"], "mismatch", res_gl)

    def test_r1_2_rename_plus_edit_blocked_in_github_300_fallback_and_fakeforge(self) -> None:
        base_lines = "\n".join(f"line {i}" for i in range(1, 101)) + "\n"
        p1_lines = base_lines.replace("line 10\n", "line 10 edited by p1\n")
        p2_lines = base_lines.replace("line 90\n", "line 90 edited by p2\n")

        # (a) GitHub >=300 bulk update + bilateral rename+edit (a.txt->b.txt vs a.txt->c.txt)
        gh_repo = _MockGitRepo(GH_REPO)
        a = gh_repo.add_commit(_sha("r1-2-A"), [], {"a.txt": base_lines})
        s1 = gh_repo.add_commit(_sha("r1-2-S1"), [a], {"b.txt": p1_lines})
        bulk_m1 = {f"bulk_{i}.txt": f"v{i}\n" for i in range(305)}
        bulk_m1["c.txt"] = p2_lines
        m1 = gh_repo.add_commit(_sha("r1-2-M1"), [a], bulk_m1)
        h_tree = dict(bulk_m1)
        h_tree["b.txt"] = p1_lines
        h = gh_repo.add_commit(_sha("r1-2-H"), [s1, m1], h_tree)
        gh_repo.link_github_pr(s1, number=1, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", m1)
        gh_repo.set_branch(BASELINE_GH, h)
        # Simulate GitHub diff -M reporting renamed on B..P1 (a.txt -> b.txt)
        gh_repo.compare_file_overrides[(m1, s1)] = [
            {
                "filename": "b.txt",
                "previous_filename": "a.txt",
                "status": "renamed",
                "sha": _blob_sha(p1_lines.encode("utf-8")),
            }
        ]
        gh = GitHubForge(owner=OWNER, runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        res_gh_ren = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1,))
        self.assertEqual(res_gh_ren["status"], "mismatch", res_gh_ren)

        # (b) Even if B..P1 has no rename hint (capped >=300 on both sides) with rename+edit vs delete
        gh_repo2 = _MockGitRepo(GH_REPO)
        a2 = gh_repo2.add_commit(_sha("r1-2b-A"), [], {"a.txt": base_lines})
        s1_2_tree = {f"sbulk_{i}.txt": f"s{i}\n" for i in range(305)}
        s1_2_tree["b.txt"] = p1_lines
        s1_2 = gh_repo2.add_commit(_sha("r1-2b-S1"), [a2], s1_2_tree)
        m1_2_tree = {f"mbulk_{i}.txt": f"m{i}\n" for i in range(305)}
        m1_2 = gh_repo2.add_commit(_sha("r1-2b-M1"), [a2], m1_2_tree)  # deletes a.txt
        h_2_tree = {**s1_2_tree, **m1_2_tree}
        h_2 = gh_repo2.add_commit(_sha("r1-2b-H"), [s1_2, m1_2], h_2_tree)
        gh_repo2.link_github_pr(s1_2, number=2, base_branch=BASELINE_GH)
        gh_repo2.set_branch("main", m1_2)
        gh_repo2.set_branch(BASELINE_GH, h_2)
        gh2 = GitHubForge(owner=OWNER, runner=gh_repo2.github_runner(), retry_sleep=lambda _: None)
        res_gh2 = gh2.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a2, expected_landed_commits=(s1_2,))
        self.assertEqual(res_gh2["status"], "mismatch", res_gh2)

        # (c) FakeForge: bilateral rename+edit without explicit renames metadata MUST fail-closed
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            ff = FakeForge(store_path)
            fa, fs1, fm1, fh = _sha("r1-2f-A"), _sha("r1-2f-S1"), _sha("r1-2f-M1"), _sha("r1-2f-H")
            ff.data["repos"][GH_REPO] = {
                "default_branch": "main",
                "default_branch_head": fm1,
                "ancestry": {fs1: [fa], fm1: [fa], fh: [fs1, fm1]},
                "trees": {
                    fa: {"a.txt": base_lines},
                    fs1: {"b.txt": p1_lines},
                    fm1: {"c.txt": p2_lines},
                    fh: {"b.txt": p1_lines, "c.txt": p2_lines},
                },
                "extra_prs": [
                    {
                        "pr": f"{GH_REPO}#1",
                        "repo": GH_REPO,
                        "head": fs1,
                        "head_branch": "loopwork/s1",
                        "base_branch": BASELINE_GH,
                        "state": "merged",
                        "merged": True,
                        "landed_sha": fs1,
                        "baseline_tip_sha": fs1,
                    }
                ],
                "baselines": {
                    BASELINE_GH: {
                        "head": fh,
                        "commits": [
                            {"sha": fs1},
                            {"sha": fm1},
                            {"sha": fh},
                        ],
                    }
                },
            }
            ff.save()
            res_ff = ff.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=fa, expected_landed_commits=(fs1,))
            self.assertEqual(res_ff["status"], "mismatch", res_ff)
            self.assertIn(fs1, res_ff["pr_commits_verified"])

    def test_r1_3_out_of_compare_expected_landed_requires_pr_linkage_under_sync(self) -> None:
        # GitHub: anchor_sha is ancestor of H, NOT in compare_shas, NOT linked to baseline PR -> rejected!
        gh_repo = _MockGitRepo(GH_REPO)
        a = gh_repo.add_commit(_sha("r1-3-gh-A"), [], {"a.txt": "0\n"})
        s1 = gh_repo.add_commit(_sha("r1-3-gh-S1"), [a], {"a.txt": "0\n", "s.txt": "1\n"})
        m1 = gh_repo.add_commit(_sha("r1-3-gh-M1"), [a], {"a.txt": "0\n", "m.txt": "2\n"})
        h = gh_repo.add_commit(_sha("r1-3-gh-H"), [s1, m1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gh_repo.link_github_pr(s1, number=1, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", m1)
        gh_repo.set_branch(BASELINE_GH, h)
        gh = GitHubForge(owner=OWNER, runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        res_gh = gh.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=a, expected_landed_commits=(s1, a))
        self.assertEqual(res_gh["status"], "mismatch", res_gh)
        self.assertIn(a, res_gh["missing_expected_commits"])

        # GitLab: same unlinked anchor in expected_landed_commits -> rejected!
        gl_repo = _MockGitRepo(GL_REPO)
        ga = gl_repo.add_commit(_sha("r1-3-gl-A"), [], {"a.txt": "0\n"})
        gs1 = gl_repo.add_commit(_sha("r1-3-gl-S1"), [ga], {"a.txt": "0\n", "s.txt": "1\n"})
        gm1 = gl_repo.add_commit(_sha("r1-3-gl-M1"), [ga], {"a.txt": "0\n", "m.txt": "2\n"})
        gh_l = gl_repo.add_commit(_sha("r1-3-gl-H"), [gs1, gm1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_repo.link_gitlab_mr(gs1, iid=1, target_branch=BASELINE_GL)
        gl_repo.set_branch("main", gm1)
        gl_repo.set_branch(BASELINE_GL, gh_l)
        gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_repo.gitlab_runner(), retry_sleep=lambda _: None)
        res_gl = gl.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=ga, expected_landed_commits=(gs1, ga))
        self.assertEqual(res_gl["status"], "mismatch", res_gl)
        self.assertIn(ga, res_gl["missing_expected_commits"])

        # FakeForge: unlinked reachable_extra in expected_landed_commits under sync -> rejected!
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            ff = FakeForge(store_path)
            fa, fs1, fm1, fh = _sha("r1-3-f-A"), _sha("r1-3-f-S1"), _sha("r1-3-f-M1"), _sha("r1-3-f-H")
            ff.data["repos"][GH_REPO] = {
                "default_branch": "main",
                "default_branch_head": fm1,
                "ancestry": {fs1: [fa], fm1: [fa], fh: [fs1, fm1]},
                "trees": {
                    fa: {"a.txt": "0\n"},
                    fs1: {"a.txt": "0\n", "s.txt": "1\n"},
                    fm1: {"a.txt": "0\n", "m.txt": "2\n"},
                    fh: {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"},
                },
                "extra_prs": [
                    {
                        "pr": f"{GH_REPO}#1",
                        "repo": GH_REPO,
                        "head": fs1,
                        "head_branch": "loopwork/s1",
                        "base_branch": BASELINE_GH,
                        "state": "merged",
                        "merged": True,
                        "landed_sha": fs1,
                        "baseline_tip_sha": fs1,
                    }
                ],
                "baselines": {
                    BASELINE_GH: {
                        "head": fh,
                        "reachable_commits": [fa],
                        "commits": [
                            {"sha": fs1},
                            {"sha": fm1},
                            {"sha": fh},
                        ],
                    }
                },
            }
            ff.save()
            res_ff = ff.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=fa, expected_landed_commits=(fs1, fa))
            self.assertEqual(res_ff["status"], "mismatch", res_ff)
            self.assertIn(fa, res_ff["missing_expected_commits"])
            self.assertIn(fs1, res_ff["pr_commits_verified"])

    def test_r1_4_and_5_gitlab_overflow_flags_and_missing_source_project_id(self) -> None:
        gl_repo = _MockGitRepo(GL_REPO)
        a = gl_repo.add_commit(_sha("r1-4-A"), [], {"a.txt": "0\n"})
        s1 = gl_repo.add_commit(_sha("r1-4-S1"), [a], {"a.txt": "0\n", "s.txt": "1\n"})
        m1 = gl_repo.add_commit(_sha("r1-4-M1"), [a], {"a.txt": "0\n", "m.txt": "2\n"})
        h = gl_repo.add_commit(_sha("r1-4-H"), [s1, m1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_repo.link_gitlab_mr(s1, iid=1, target_branch=BASELINE_GL)
        gl_repo.set_branch("main", m1)
        gl_repo.set_branch(BASELINE_GL, h)
        # R1 #4: overflow=True on forward anchor compare / reverse anchor compare / P1...P2 compare
        for mode, extra_key in (
            ("forward_overflow", (a, h)),
            ("reverse_overflow", (h, a)),
            ("upstream_overflow", (s1, m1)),
        ):
            with self.subTest(overflow_mode=mode):
                gl_repo.compare_extra_fields.clear()
                gl_repo.compare_extra_fields[extra_key] = {"overflow": True}
                gl = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_repo.gitlab_runner(), retry_sleep=lambda _: None)
                res = gl.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=a, expected_landed_commits=(s1,))
                self.assertNotEqual(res["status"], "ok", res)
                self.assertTrue(res["truncated"], res)
        gl_repo.compare_extra_fields.clear()

        # R1 #5: GitLab FF mainline fallback with source_project_id=None MUST reject!
        gl_ff = _MockGitRepo(GL_REPO)
        fa = gl_ff.add_commit(_sha("r1-5-A"), [], {"a.txt": "0\n"})
        fs1 = gl_ff.add_commit(_sha("r1-5-S1"), [fa], {"a.txt": "0\n", "s.txt": "1\n"})
        fm1 = gl_ff.add_commit(_sha("r1-5-M1"), [fa], {"a.txt": "0\n", "m.txt": "2\n"})
        fh = gl_ff.add_commit(_sha("r1-5-H"), [fs1, fm1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_ff.link_gitlab_mr(fs1, iid=1, target_branch=BASELINE_GL)
        gl_ff.commit_prs.setdefault(fm1, []).append({
            "iid": 88,
            "state": "merged",
            "source_branch": "feature/deleted-fork",
            "target_branch": "main",
            "source_project_id": None,
            "target_project_id": gl_ff.project_id,
        })
        gl_ff.set_branch("main", fh)  # FF landed
        gl_ff.set_branch(BASELINE_GL, fh)
        gl2 = GitLabForge(owner=OWNER, pinned_token="tok", runner=gl_ff.gitlab_runner(), retry_sleep=lambda _: None)
        res_ff = gl2.inspect_baseline_integrity(GL_REPO, BASELINE_GL, anchor_sha=fa, expected_landed_commits=(fs1,))
        self.assertEqual(res_ff["status"], "mismatch", res_ff)

    def test_r1_6_confirm_targets_not_overridden_by_witness_and_r1_7_fakeforge_anchor_check(self) -> None:
        # R1 #6: ask has NO targets, confirm explicitly carries stage tip S, local witness has sync tip H -> MUST NOT promote to H!
        gh_repo = _MockGitRepo(GH_REPO)
        ga = gh_repo.add_commit(_sha("r1-6-A"), [], {"a.txt": "0\n"})
        gs1 = gh_repo.add_commit(_sha("r1-6-S1"), [ga], {"a.txt": "0\n", "s.txt": "1\n"})
        gm1 = gh_repo.add_commit(_sha("r1-6-M1"), [ga], {"a.txt": "0\n", "m.txt": "2\n"})
        gh_h = gh_repo.add_commit(_sha("r1-6-H"), [gs1, gm1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_main = gh_repo.add_commit(_sha("r1-6-Lmain"), [gm1, gh_h], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gh_repo.link_github_pr(gs1, number=41, base_branch=BASELINE_GH)
        gh_repo.set_branch("main", gl_main)
        gh_repo.mainline_prs.append({
            "number": 99,
            "state": "closed",
            "merged_at": "2026-01-01T00:06:00Z",
            "merge_commit_sha": gl_main,
            "base": {"ref": "main", "repo": {"full_name": GH_REPO}},
            "head": {"ref": BASELINE_GH, "sha": gh_h, "repo": {"full_name": GH_REPO}},
        })
        gh_forge = GitHubForge(owner=OWNER, runner=gh_repo.github_runner(), retry_sleep=lambda _: None)
        helper = TestTE6AndTE7DeletedBaselineLandingAndSyncChain()
        with tempfile.TemporaryDirectory() as tmp:
            w_store = MergeWitnessStore(fallback_dir=Path(tmp))
            w_store.save(
                f"{GH_REPO}#1",
                f"mainline:{GH_REPO}",
                repo=GH_REPO,
                pr_id=f"{GH_REPO}#99",
                head=gh_h,
                base_branch="main",
                confirm_cid=10,
                confirm_key="confirm:ask:合并主分支:mainline:p1:r1",
                expected_head=gh_h,
                expected_base_branch="main",
                merged_at="2026-01-01T00:06:00Z",
            )
            iss_conf_override = helper._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=ga,
                stage_landed=gs1,
                stage_tip=gs1,
                stage_pr_id=f"{GH_REPO}#41",
                ask_targets=None,
                confirm_targets={GH_REPO: {"base_branch": "main", "head": gs1}},
                delegate_merge=False,
            )
            with mock.patch.object(gh_forge, "get_pr", return_value=iss_conf_override["prs"]["3.1#1"]):
                hyd = hydrate_issue_prs(gh_forge, iss_conf_override, OWNER, witness_store=w_store, force_mainline_check=True)
            self.assertFalse(hyd["mainline_status"]["verified"], hyd["mainline_status"])
            self.assertEqual(hyd["mainline_evidence"][GH_REPO]["expected_baseline_tip"], gs1)
            self.assertIsNone(_verified_deleted_baseline_target_ref(hyd, GH_REPO))

        # R1 #7: FakeForge forward sync MUST reject when anchor_sha is unrelated / unreachable from effective tip!
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "store.json"
            ff = FakeForge(store_path)
            fa, fs1, fm1, fh = _sha("r1-7-A"), _sha("r1-7-S1"), _sha("r1-7-M1"), _sha("r1-7-H")
            bogus_anchor = _sha("r1-7-BOGUS-ANCHOR")
            ff.data["repos"][GH_REPO] = {
                "default_branch": "main",
                "default_branch_head": fm1,
                "ancestry": {fs1: [fa], fm1: [fa], fh: [fs1, fm1]},
                "trees": {
                    fa: {"a.txt": "0\n"},
                    fs1: {"a.txt": "0\n", "s.txt": "1\n"},
                    fm1: {"a.txt": "0\n", "m.txt": "2\n"},
                    fh: {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"},
                },
                "extra_prs": [
                    {
                        "pr": f"{GH_REPO}#1",
                        "repo": GH_REPO,
                        "head": fs1,
                        "head_branch": "loopwork/s1",
                        "base_branch": BASELINE_GH,
                        "state": "merged",
                        "merged": True,
                        "landed_sha": fs1,
                        "baseline_tip_sha": fs1,
                    }
                ],
                "baselines": {
                    BASELINE_GH: {
                        "head": fh,
                        "commits": [
                            {"sha": fs1},
                            {"sha": fm1},
                            {"sha": fh},
                        ],
                    }
                },
            }
            ff.save()
            res_bogus = ff.inspect_baseline_integrity(GH_REPO, BASELINE_GH, anchor_sha=bogus_anchor, expected_landed_commits=(fs1,))
            self.assertEqual(res_bogus["status"], "mismatch", res_bogus)
            self.assertIn(fs1, res_bogus["pr_commits_verified"])

    def test_github_sync_merges_out_of_range_known_pr_fallback_and_fail_closed(self) -> None:
        mock_repo = _MockGitRepo(GH_REPO)
        root_old = mock_repo.add_commit(_sha("oor-root"), [], {"base.txt": "v0\n"})
        s_before = mock_repo.add_commit(_sha("oor-s0"), [root_old], {"base.txt": "v0\n", "s0.py": "0\n"})
        anchor = mock_repo.add_commit(_sha("oor-A"), [s_before], {"base.txt": "v0\n", "s0.py": "0\n"})
        s1 = mock_repo.add_commit(_sha("oor-S1"), [anchor], {"base.txt": "v0\n", "s0.py": "0\n", "s1.py": "1\n"})
        m1 = mock_repo.add_commit(_sha("oor-M1"), [anchor], {"base.txt": "v0\n", "s0.py": "0\n", "m1.py": "m\n"})
        h1 = mock_repo.add_commit(_sha("oor-H1"), [s1, m1], {"base.txt": "v0\n", "s0.py": "0\n", "s1.py": "1\n", "m1.py": "m\n"})

        mock_repo.link_github_pr(s1, number=101, base_branch=BASELINE_GH)
        # s_before is outside anchor...h1 and its commits/{sha}/pulls returns only an open PR
        mock_repo.commit_prs[s_before] = [{
            "number": 98,
            "state": "open",
            "merged_at": None,
            "merge_commit_sha": s_before,
            "head": {"ref": "loopwork/open", "repo": {"full_name": GH_REPO}},
            "base": {"ref": BASELINE_GH, "repo": {"full_name": GH_REPO}},
        }]
        mock_repo.pulls_by_number[99] = {
            "number": 99,
            "state": "closed",
            "merged_at": "2026-01-01T00:00:00Z",
            "merge_commit_sha": s_before,
            "head": {"ref": "loopwork/s0", "repo": {"full_name": GH_REPO}},
            "base": {"ref": BASELINE_GH, "repo": {"full_name": GH_REPO}},
        }
        mock_repo.set_branch("main", m1)
        mock_repo.set_branch(BASELINE_GH, h1)

        gh = GitHubForge(owner=OWNER, pinned_token="tok", runner=mock_repo.github_runner(), retry_sleep=lambda _: None)

        # 1) Out-of-range expected_landed_commit with sync_merges passes via known_merged_prs fallback
        res_ok = gh.inspect_baseline_integrity(
            GH_REPO,
            BASELINE_GH,
            anchor_sha=anchor,
            expected_landed_commits=(s_before, s1),
            known_merged_prs=(f"{GH_REPO}#99",),
        )
        self.assertEqual(res_ok["status"], "ok", res_ok)
        self.assertEqual(res_ok["missing_expected_commits"], [])
        self.assertEqual(res_ok["unlinked_commits"], [])
        self.assertIn(h1, res_ok["sync_merges"])
        self.assertEqual(mock_repo.calls.count(f"repos/{GH_REPO}/pulls/99"), 1)

        # 2) Out-of-range fallback 404 -> mismatch with s_before in missing_expected_commits
        mock_repo.pulls_by_number.pop(99, None)
        res_404 = gh.inspect_baseline_integrity(
            GH_REPO,
            BASELINE_GH,
            anchor_sha=anchor,
            expected_landed_commits=(s_before, s1),
            known_merged_prs=(f"{GH_REPO}#99",),
        )
        self.assertEqual(res_404["status"], "mismatch", res_404)
        self.assertIn(s_before, res_404["missing_expected_commits"])

        # 3) Out-of-range fallback non-404 fault (502 / 429) -> strict fail-closed unavailable
        for status_code, body in ((502, {"message": "Bad Gateway"}), (429, {"message": "rate limit"})):
            with self.subTest(status_code=status_code):
                mock_repo.pulls_by_number[99] = (status_code, body)
                res_err = gh.inspect_baseline_integrity(
                    GH_REPO,
                    BASELINE_GH,
                    anchor_sha=anchor,
                    expected_landed_commits=(s_before, s1),
                    known_merged_prs=(f"{GH_REPO}#99",),
                )
                self.assertEqual(res_err["status"], "unavailable", res_err)
                self.assertTrue(res_err["error"])

    def test_hydrate_issue_prs_deleted_baseline_forward_sync_forwards_known_merged_prs(self) -> None:
        helper = TestTE6AndTE7DeletedBaselineLandingAndSyncChain()
        gh_repo = _MockGitRepo(GH_REPO)
        ga = gh_repo.add_commit(_sha("hyd-known-A"), [], {"a.txt": "0\n"})
        gs1 = gh_repo.add_commit(_sha("hyd-known-S1"), [ga], {"a.txt": "0\n", "s.txt": "1\n"})
        gm1 = gh_repo.add_commit(_sha("hyd-known-M1"), [ga], {"a.txt": "0\n", "m.txt": "2\n"})
        gh_sync = gh_repo.add_commit(_sha("hyd-known-H"), [gs1, gm1], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})
        gl_main = gh_repo.add_commit(_sha("hyd-known-L"), [gm1, gh_sync], {"a.txt": "0\n", "s.txt": "1\n", "m.txt": "2\n"})

        # Intentionally omit gs1 from commits/{sha}/pulls (only an open PR), supply merged PR #41 via GET /pulls/41
        gh_repo.commit_prs[gs1] = [{
            "number": 410,
            "state": "open",
            "merged_at": None,
            "merge_commit_sha": gs1,
            "head": {"ref": "loopwork/open", "repo": {"full_name": GH_REPO}},
            "base": {"ref": BASELINE_GH, "repo": {"full_name": GH_REPO}},
        }]
        gh_repo.pulls_by_number[41] = {
            "number": 41,
            "state": "closed",
            "merged_at": "2026-01-01T00:01:00Z",
            "merge_commit_sha": gs1,
            "head": {"ref": "loopwork/stage", "repo": {"full_name": GH_REPO}},
            "base": {"ref": BASELINE_GH, "repo": {"full_name": GH_REPO}},
        }
        gh_repo.set_branch("main", gl_main)
        gh_repo.mainline_prs.append({
            "number": 91,
            "merged_at": "2026-01-01T00:06:00Z",
            "merge_commit_sha": gl_main,
            "head": {"ref": BASELINE_GH, "sha": gh_sync, "repo": {"full_name": GH_REPO}},
            "base": {"ref": "main", "repo": {"full_name": GH_REPO}},
        })
        gh_forge = GitHubForge(owner=OWNER, pinned_token="tok", runner=gh_repo.github_runner(), retry_sleep=lambda _: None)

        with tempfile.TemporaryDirectory() as tmp:
            w_store = MergeWitnessStore(fallback_dir=Path(tmp))
            w_store.save(
                f"{GH_REPO}#1",
                f"mainline:{GH_REPO}",
                repo=GH_REPO,
                pr_id=f"{GH_REPO}#91",
                head=gh_sync,
                base_branch="main",
                confirm_cid=10,
                confirm_key="confirm:ask:合并主分支:mainline:p1:r1",
                expected_head=gh_sync,
                expected_base_branch="main",
            )
            iss_w = helper._seed_issue_with_stage_and_mainline_confirm(
                repo=GH_REPO,
                baseline=BASELINE_GH,
                anchor=ga,
                stage_landed=gs1,
                stage_tip=gs1,
                stage_pr_id=f"{GH_REPO}#41",
                ask_targets=None,
                confirm_targets=None,
                delegate_merge=False,
            )
            with mock.patch.object(gh_forge, "get_pr", return_value=iss_w["prs"]["3.1#1"]):
                hyd_w = hydrate_issue_prs(gh_forge, iss_w, OWNER, witness_store=w_store, force_mainline_check=True)
            self.assertTrue(hyd_w["mainline_status"]["verified"], hyd_w["mainline_status"])
            self.assertEqual(hyd_w["mainline_evidence"][GH_REPO]["stage_baseline_tip"], gs1)
            self.assertEqual(hyd_w["mainline_evidence"][GH_REPO]["expected_baseline_tip"], gh_sync)
            self.assertEqual(_verified_deleted_baseline_target_ref(hyd_w, GH_REPO), gh_sync)
            self.assertEqual(gh_repo.calls.count(f"repos/{GH_REPO}/pulls/41"), 1)

            bl_st, bl_mis = evaluate_issue_baseline_integrity(
                hyd_w, fold_issue_from(hyd_w, OWNER), forge=gh_forge, fallback_dir=Path(tmp)
            )
            self.assertEqual((bl_st, bl_mis), ("pass", []))


def fold_issue_from(issue: dict[str, Any], owner: str) -> Any:
    from xxn_lite_loop.engine import fold_issue
    return fold_issue(issue, owner)


if __name__ == "__main__":
    unittest.main()
