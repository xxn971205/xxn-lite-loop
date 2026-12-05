"""Local JSON fake Git hosting platform for loop-proto-scratch."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_issue_ref(issue_ref: str) -> tuple[str, int]:
    if "#" not in issue_ref:
        raise ValueError(f"invalid issue ref (expected <repo>#<number>): {issue_ref}")
    repo, num_str = issue_ref.rsplit("#", 1)
    if not repo or not num_str.isdigit():
        raise ValueError(f"invalid issue ref (expected <repo>#<number>): {issue_ref}")
    return repo, int(num_str)


def format_issue_ref(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def parse_fq_key(fq_key: str) -> tuple[str, str]:
    """5.1 & 5.2 I6: Parse fully-qualified key `<repo>#<num>:<local_key>`."""
    if not isinstance(fq_key, str) or ":" not in fq_key:
        raise ValueError(f"必须使用全限定 key（<仓>#<号>:<记录 key>），收到：{fq_key!r}")
    issue_ref, local_key = fq_key.split(":", 1)
    if not local_key or not local_key.strip():
        raise ValueError(f"全限定 key 缺少记录 key 部分：{fq_key!r}")
    try:
        parse_issue_ref(issue_ref)
    except ValueError as exc:
        raise ValueError(f"必须使用全限定 key（<仓>#<号>:<记录 key>），收到：{fq_key!r}") from exc
    return issue_ref, local_key


def format_fq_key(issue_ref: str, local_key: str) -> str:
    return f"{issue_ref}:{local_key}"


def comment_url(repo: str, number: int, comment_id: int) -> str:
    return f"https://fake.git/{repo}/issues/{number}#issuecomment-{comment_id}"


def issue_assignees(issue: dict[str, Any]) -> list[str]:
    """Return normalized assignee list supporting both 'assignees' and legacy 'assignee'."""
    raw = issue.get("assignees")
    if isinstance(raw, list):
        return [str(a) for a in raw if a]
    single = issue.get("assignee")
    if isinstance(single, str) and single:
        return [single]
    return []


def issue_visible_to_owner(issue: dict[str, Any], owner: str) -> bool:
    """5.2 #6: 只看 assignee 包含本人、带 loop 标签、还没打 loop:已结束 的 issue。"""
    if owner not in issue_assignees(issue):
        return False
    labels = set(issue.get("labels", []))
    if "loop" not in labels:
        return False
    if "loop:已结束" in labels:
        return False
    return True


class FakeForge:
    """File-backed fake GitHub/GitLab issue & comment store."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.reload()

    def reload(self) -> None:
        if self.path.exists():
            self.data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            self.data.setdefault("sessions", {})
        else:
            self.data = {"next_comment_id": 1, "repos": {}, "sessions": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _ensure_repo(self, repo: str) -> dict[str, Any]:
        repos = self.data["repos"]
        if repo not in repos:
            repos[repo] = {"next_issue_number": 1, "issues": {}}
        return repos[repo]

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        assignee: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        repo_obj = self._ensure_repo(repo)
        num = repo_obj["next_issue_number"]
        repo_obj["next_issue_number"] = num + 1
        issue = {
            "repo": repo,
            "number": num,
            "ref": format_issue_ref(repo, num),
            "title": title,
            "body": body,
            "assignee": assignee,
            "assignees": [assignee] if assignee else [],
            "labels": sorted(set(labels or [])),
            "state": "open",
            "closed_at": None,
            "merged_prs": {},
            "prs": {},
            "comments": [],
        }
        repo_obj["issues"][str(num)] = issue
        self.save()
        return issue

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        repo, num = parse_issue_ref(issue_ref)
        repo_obj = self.data["repos"].get(repo)
        if not repo_obj or str(num) not in repo_obj["issues"]:
            raise KeyError(f"issue not found: {issue_ref}")
        return repo_obj["issues"][str(num)]

    def list_loop_issues(self, repos: list[str], owner: str) -> list[dict[str, Any]]:
        """5.1 Labels & 5.2 #6:
        Scan all issues (open or closed) with assignee containing owner,
        label 'loop', and without label 'loop:已结束'."""
        result: list[dict[str, Any]] = []
        for repo in repos:
            repo_obj = self.data["repos"].get(repo)
            if not repo_obj:
                continue
            for num_str in sorted(repo_obj["issues"].keys(), key=int):
                issue = repo_obj["issues"][num_str]
                if issue_visible_to_owner(issue, owner):
                    result.append(issue)
        return result

    def list_all_issues(self, repos: list[str]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for repo in repos:
            repo_obj = self.data["repos"].get(repo)
            if not repo_obj:
                continue
            for num_str in sorted(repo_obj["issues"].keys(), key=int):
                result.append(repo_obj["issues"][num_str])
        return result

    def add_comment(
        self,
        issue_ref: str,
        author: str,
        body: str,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        issue = self.get_issue(issue_ref)
        cid = self.data["next_comment_id"]
        self.data["next_comment_id"] = cid + 1
        comment = {
            "id": cid,
            "author": author,
            "body": body,
            "created_at": created_at or now_iso(),
            "url": comment_url(issue["repo"], issue["number"], cid),
        }
        issue["comments"].append(comment)
        self.save()
        return comment

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        issue = self.get_issue(issue_ref)
        for comment in issue["comments"]:
            if comment["id"] == comment_id:
                comment["body"] = body
                comment["updated_at"] = now_iso()
                self.save()
                return comment
        raise KeyError(f"comment {comment_id} not found on {issue_ref}")

    def update_issue(
        self,
        issue_ref: str,
        *,
        body: str | None = None,
        labels: list[str] | None = None,
        state: str | None = None,
        closed_at: str | None = None,
        assignees: list[str] | None = None,
    ) -> dict[str, Any]:
        issue = self.get_issue(issue_ref)
        if body is not None:
            issue["body"] = body
        if labels is not None:
            issue["labels"] = sorted(set(labels))
        if state is not None:
            if state not in ("open", "closed"):
                raise ValueError(f"invalid issue state: {state}")
            prev_state = issue.get("state")
            issue["state"] = state
            if state == "closed":
                if closed_at is not None:
                    issue["closed_at"] = closed_at
                elif prev_state != "closed" or not issue.get("closed_at"):
                    issue["closed_at"] = now_iso()
            else:
                issue["closed_at"] = None
        elif closed_at is not None:
            issue["closed_at"] = closed_at
        if assignees is not None:
            issue["assignees"] = list(assignees)
            issue["assignee"] = assignees[0] if assignees else ""
        self.save()
        return issue

    def mark_pr_merged(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        pr_id: str,
        merged_at: str | None = None,
        head: str | None = None,
    ) -> dict[str, Any]:
        """Mark a unit attempt's PR as merged into baseline on the platform (5.2 B10, 5.10)."""
        issue = self.get_issue(issue_ref)
        comments = issue.get("comments") or []
        max_cid = max((int(c.get("id", 0)) for c in comments), default=0)
        merged_prs = issue.setdefault("merged_prs", {})
        info: dict[str, Any] = {
            "pr": pr_id,
            "merged_at": merged_at or now_iso(),
            "after_comment_id": max_cid,
        }
        if head:
            info["head"] = head
        merged_prs[unit_attempt_key] = info
        prs = issue.setdefault("prs", {})
        if unit_attempt_key in prs and isinstance(prs[unit_attempt_key], dict):
            prs[unit_attempt_key]["state"] = "merged"
            prs[unit_attempt_key]["merged"] = True
            if not info.get("head") and prs[unit_attempt_key].get("head"):
                info["head"] = prs[unit_attempt_key]["head"]
        self.save()
        return info

    def get_pr(self, issue_ref: str, unit_attempt_key: str) -> dict[str, Any] | None:
        """Return platform PR dict for `<unit>#<attempt>`, or None if PR does not exist (R4-N1/I2)."""
        issue = self.get_issue(issue_ref)
        prs = issue.get("prs") or {}
        pr = prs.get(unit_attempt_key)
        return dict(pr) if isinstance(pr, dict) else None

    def set_pr(
        self,
        issue_ref: str,
        unit_attempt_key: str,
        *,
        pr_id: str,
        head: str,
        state: str = "open",
        required_ci: dict[str, str | None] | None = None,
        ci: str | None = None,
        conflict: bool = False,
        draft: bool = False,
        altered: bool = False,
        error: str | None = None,
        detail: str | None = None,
        merge_no_effect: bool = False,
    ) -> dict[str, Any]:
        """Create or update a platform PR entry with head SHA and required CI status (R4-N1/I2)."""
        issue = self.get_issue(issue_ref)
        prs = issue.setdefault("prs", {})
        entry: dict[str, Any] = {
            "pr": pr_id,
            "head": head,
            "state": state,
            "merged": state == "merged",
            "conflict": conflict,
            "draft": draft,
            "altered": altered,
        }
        if required_ci is not None:
            entry["required_ci"] = dict(required_ci)
        if ci is not None:
            entry["ci"] = ci
        if error is not None:
            entry["error"] = error
        if detail is not None:
            entry["detail"] = detail
        if merge_no_effect:
            entry["merge_no_effect"] = True
        prs[unit_attempt_key] = entry
        self.save()
        return dict(entry)

    def update_pr_head(self, issue_ref: str, unit_attempt_key: str, head: str) -> dict[str, Any]:
        """Update an existing PR's head commit SHA on the platform (R4-I2)."""
        issue = self.get_issue(issue_ref)
        prs = issue.setdefault("prs", {})
        pr = prs.get(unit_attempt_key)
        if not isinstance(pr, dict):
            raise KeyError(f"PR not found for {issue_ref} {unit_attempt_key}")
        pr["head"] = head
        self.save()
        return dict(pr)

    def delete_pr(self, issue_ref: str, unit_attempt_key: str) -> bool:
        """Remove a PR from the platform (simulate missing/deleted PR for R4-N1)."""
        issue = self.get_issue(issue_ref)
        prs = issue.setdefault("prs", {})
        existed = unit_attempt_key in prs
        prs.pop(unit_attempt_key, None)
        self.save()
        return existed

    def carry_over_pr(self, issue_ref: str, from_ua_key: str, to_ua_key: str) -> dict[str, Any] | None:
        """R5-R8: Carry over an open PR from `from_ua_key` to `to_ua_key` on retry/rework."""
        issue = self.get_issue(issue_ref)
        prs = issue.setdefault("prs", {})
        if to_ua_key in prs and isinstance(prs[to_ua_key], dict):
            return dict(prs[to_ua_key])
        prev = prs.get(from_ua_key)
        if not isinstance(prev, dict) or prev.get("state") != "open":
            return None
        copied = dict(prev)
        if isinstance(prev.get("required_ci"), dict):
            copied["required_ci"] = dict(prev["required_ci"])
        copied["merged"] = False
        prs[to_ua_key] = copied
        self.save()
        return dict(copied)

    def is_pr_merged(self, issue_ref: str, unit_attempt_key: str) -> bool:
        """Return True iff the platform PR currently exists and is merged (R4-N1)."""
        issue = self.get_issue(issue_ref)
        pr = (issue.get("prs") or {}).get(unit_attempt_key)
        if not isinstance(pr, dict):
            return False
        return pr.get("state") == "merged" and bool(pr.get("merged"))

    def check_pr_required_ci(self, issue_ref: str, unit_attempt_key: str) -> tuple[bool, str | None, str]:
        """Evaluate required CI checks for a PR.
        Returns (ok, fail_reason, detail) where fail_reason is None, '找不到 PR', '缺必需的 CI 结果', or 'CI 不过'."""
        pr = self.get_pr(issue_ref, unit_attempt_key)
        if pr is None:
            return False, "找不到 PR", f"平台上找不到 {unit_attempt_key} 对应的目标 PR"
        pr_id = str(pr.get("pr") or f"PR #{unit_attempt_key}")
        if "required_ci" in pr:
            req = pr.get("required_ci")
            if not isinstance(req, dict) or not req:
                return False, "缺必需的 CI 结果", f"{pr_id} 缺少必需的 CI 检查结果"
            missing = [name for name, val in req.items() if val in (None, "", "missing", "pending")]
            if missing:
                return False, "缺必需的 CI 结果", f"{pr_id} 缺少必需的 CI 结果：{missing}"
            failed = [f"{name}={val}" for name, val in req.items() if val != "pass"]
            if failed:
                return False, "CI 不过", f"{pr_id} 必需 CI 未通过：{failed}"
            return True, None, ""
        if "ci" in pr:
            ci_val = pr.get("ci")
            if ci_val in (None, "", "missing", "pending"):
                return False, "缺必需的 CI 结果", f"{pr_id} 缺少必需的 CI 结果（ci={ci_val!r}）"
            if ci_val != "pass":
                return False, "CI 不过", f"{pr_id} CI 检查未通过（ci={ci_val!r}）"
            return True, None, ""
        return False, "缺必需的 CI 结果", f"{pr_id} 未上报任何必需的 CI 检查结果"

    # ------------------------------------------------------------------
    # Host Session State (H6 查会话状态 & H9 结束会话, R4 Task 1)
    # ------------------------------------------------------------------

    def register_session(self, fq_brief_key: str) -> dict[str, Any]:
        """Register host session as running when brief is created (preserve pre-seeded fields)."""
        sessions = self.data.setdefault("sessions", {})
        existing = sessions.get(fq_brief_key)
        if isinstance(existing, dict):
            entry = dict(existing)
            if entry.get("state") != "exited":
                entry["state"] = "running"
            entry.setdefault("stop_fail", False)
            entry.setdefault("turns", 0)
            entry.setdefault("context_pct", 0)
            entry.setdefault("exit_reason", None)
        else:
            entry = {
                "state": "running",
                "stop_fail": False,
                "turns": 0,
                "context_pct": 0,
                "exit_reason": None,
            }
        sessions[fq_brief_key] = entry
        self.save()
        return dict(entry)

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        """H6: Query host session state for `<repo>#<num>:brief:<unit>#<attempt>`."""
        sess = (self.data.get("sessions") or {}).get(fq_brief_key)
        return dict(sess) if isinstance(sess, dict) else None

    def delete_session(self, fq_brief_key: str) -> bool:
        """Remove a host session entry (simulate brief recorded but host failed to spawn)."""
        sessions = self.data.setdefault("sessions", {})
        existed = fq_brief_key in sessions
        sessions.pop(fq_brief_key, None)
        self.save()
        return existed

    def set_session(self, fq_brief_key: str, **updates: Any) -> dict[str, Any]:
        """Update host session attributes and persist."""
        sessions = self.data.setdefault("sessions", {})
        existing = sessions.get(fq_brief_key)
        entry = (
            dict(existing)
            if isinstance(existing, dict)
            else {
                "state": "running",
                "stop_fail": False,
                "turns": 0,
                "context_pct": 0,
                "exit_reason": None,
            }
        )
        entry.update(updates)
        sessions[fq_brief_key] = entry
        self.save()
        return dict(entry)

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        """H6: Return True iff session exists in host registry with state == 'running'."""
        sess = (self.data.get("sessions") or {}).get(fq_brief_key)
        return bool(isinstance(sess, dict) and sess.get("state") == "running")

    def terminate_session(self, fq_brief_key: str) -> bool:
        """H9: Terminate host session. If stop_fail is True, keep state='running' and return False."""
        sessions = self.data.setdefault("sessions", {})
        entry = sessions.get(fq_brief_key)
        if isinstance(entry, dict) and entry.get("stop_fail") is True:
            entry["state"] = "running"
            self.save()
            return False
        if isinstance(entry, dict):
            entry["state"] = "exited"
            entry["exit_reason"] = entry.get("exit_reason") or "terminated_by_scheduler"
        else:
            sessions[fq_brief_key] = {
                "state": "exited",
                "stop_fail": False,
                "turns": 0,
                "context_pct": 0,
                "exit_reason": "terminated_by_scheduler",
            }
        self.save()
        return True
