#!/usr/bin/env python3
"""Health-check policy verification, offline observation, and hard gate (pure stdlib)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

def _default_repo_root() -> Path:
    script_path = Path(__file__).resolve()
    if script_path.parent.name == "gate":
        candidate = script_path.parent.parent
        if (candidate / ".git").exists():
            return candidate
    cwd = Path.cwd().resolve()
    res = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return Path(res.stdout.strip())
    return cwd


REPO_ROOT = _default_repo_root()
POLICY_REL_PATH = "policy/health-check.json"
DEFAULT_REPO = "xxn971205/xxn-lite-loop"
EXPECTED_OWNER_LOGIN = "xxn971205"
SCHEMA_VERSION = 1
LARGE_FILE_LOC_THRESHOLD = 1200

PROTECTED_FILES: tuple[str, ...] = (
    "policy/health-check.json",
    "gate/health_gate.py",
    "docs/testing-health-standard.md",
)
VALID_WAIVER_TRIGGERS: tuple[str, ...] = (
    "cadence_prs",
    "cadence_milestone",
    "fast_macos",
    "fast_windows",
)
POLICY_KEYS: frozenset[str] = frozenset(
    {
        "schemaVersion",
        "lastCheckedSha",
        "lastCheckedDate",
        "lastCheckedIssue",
        "lastCheckedMilestone",
        "nextRequiredMilestone",
        "rulingCommentId",
        "thresholds",
        "waiver",
    }
)
THRESHOLD_KEYS: frozenset[str] = frozenset(
    {
        "maxPrsSinceLastCheck",
        "ciFastWarnSeconds",
    }
)
CI_FAST_KEYS: frozenset[str] = frozenset({"macos", "windows"})
WAIVER_KEYS: frozenset[str] = frozenset(
    {
        "rulingIssue",
        "rulingCommentId",
        "targetIssue",
        "milestone",
        "triggers",
        "reason",
        "expiresAt",
    }
)
COMMENT_WAIVER_KEYS: frozenset[str] = frozenset(
    {
        "targetIssue",
        "milestone",
        "triggers",
        "reason",
        "expiresAt",
    }
)
TRUSTED_TERMINAL_ASSOCIATIONS: frozenset[str] = frozenset(
    {
        "OWNER",
        "MEMBER",
        "COLLABORATOR",
    }
)

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DIGITS_RE = re.compile(r"^[1-9]\d*$")
MILESTONE_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)$")
LH_V1_RE = re.compile(r"^<!--\s*lh:v1\s+(\{.*\})\s*-->$")
LH_V_HEADER_OPEN_RE = re.compile(r"<!--\s*lh:v\d+\b", re.IGNORECASE)
LOOP_V1_OPEN_RE = re.compile(r"<!--\s*loop:v1\b")
LOOP_V1_BLOCK_RE = re.compile(r"<!--\s*loop:v1\b(.*?)-->", re.DOTALL)
BLOCKQUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]*)+")
FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
GITHUB_REMOTE_RE = re.compile(
    r"(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


class PolicyError(ValueError):
    """Raised when policy JSON or schema constraints are violated."""


class GitHubApiError(RuntimeError):
    """Raised when GitHub API retrieval fails or returns malformed data."""


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _is_strict_pos_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise PolicyError(f"JSON 包含重复键: {key!r}")
        out[key] = val
    return out


def _reject_non_finite(token: str) -> Any:
    raise PolicyError(f"JSON 不允许非有限数值: {token!r}")


def parse_strict_json(raw_text: str) -> Any:
    try:
        return json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except PolicyError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError) as exc:
        raise PolicyError(f"JSON 解析失败: {exc}") from exc


def parse_milestone(value: str) -> tuple[int, int]:
    if not isinstance(value, str):
        raise PolicyError(f"里程碑必须为字符串，收到: {value!r}")
    match = MILESTONE_RE.match(value)
    if not match:
        raise PolicyError(f"里程碑格式非法（须匹配 ^v(0|[1-9]\\d*)\\.(0|[1-9]\\d*)$）: {value!r}")
    try:
        return int(match.group(1)), int(match.group(2))
    except ValueError as exc:
        preview = f"{value[:32]}...(len={len(value)})" if len(value) > 64 else value
        raise PolicyError(f"里程碑版本号超出整数转换上限: {preview!r}") from exc


def parse_iso_date(value: Any, *, field_name: str) -> dt.date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise PolicyError(f"{field_name} 必须为 YYYY-MM-DD 日期字符串，收到: {value!r}")
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise PolicyError(f"{field_name} 不是合法日历日期: {value!r}") from exc


def parse_iso_timestamp(value: Any) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"无效时间戳: {value!r}")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _check_exact_keys(obj: dict[str, Any], expected: frozenset[str], *, context: str) -> None:
    keys = set(obj.keys())
    extra = sorted(keys - expected)
    missing = sorted(expected - keys)
    if extra:
        raise PolicyError(f"{context} 包含禁止的额外键: {', '.join(extra)}")
    if missing:
        raise PolicyError(f"{context} 缺少必填键: {', '.join(missing)}")


def _validate_waiver_triggers(triggers: Any, *, field_name: str = "waiver.triggers") -> list[str]:
    if not isinstance(triggers, list) or not triggers:
        raise PolicyError(f"{field_name} 必须为非空字符串数组")
    seen_triggers: set[str] = set()
    validated: list[str] = []
    for item in triggers:
        if not isinstance(item, str) or item not in VALID_WAIVER_TRIGGERS:
            raise PolicyError(
                f"{field_name} 包含非法触发项 {item!r}（仅允许 {', '.join(VALID_WAIVER_TRIGGERS)}）"
            )
        if item in seen_triggers:
            raise PolicyError(f"{field_name} 包含重复项: {item!r}")
        seen_triggers.add(item)
        validated.append(item)
    return validated


def validate_policy_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise PolicyError("策略根对象必须为 JSON object")
    _check_exact_keys(data, POLICY_KEYS, context="policy")

    if type(data["schemaVersion"]) is not int or data["schemaVersion"] != SCHEMA_VERSION:
        raise PolicyError(f"schemaVersion 必须为整数 {SCHEMA_VERSION}，收到: {data['schemaVersion']!r}")

    sha = data["lastCheckedSha"]
    if not isinstance(sha, str) or not SHA40_RE.match(sha):
        raise PolicyError(f"lastCheckedSha 必须为 40 位小写十六进制 SHA，收到: {sha!r}")

    parse_iso_date(data["lastCheckedDate"], field_name="lastCheckedDate")

    if not _is_strict_pos_int(data["lastCheckedIssue"]):
        raise PolicyError(f"lastCheckedIssue 必须为正整数，收到: {data['lastCheckedIssue']!r}")

    last_ms = parse_milestone(data["lastCheckedMilestone"])
    next_ms = parse_milestone(data["nextRequiredMilestone"])
    if next_ms <= last_ms:
        raise PolicyError(
            f"nextRequiredMilestone ({data['nextRequiredMilestone']}) 必须严格大于 "
            f"lastCheckedMilestone ({data['lastCheckedMilestone']})"
        )

    ruling_id = data["rulingCommentId"]
    if not isinstance(ruling_id, str) or not DIGITS_RE.match(ruling_id):
        raise PolicyError(f"rulingCommentId 必须为正整数数字串，收到: {ruling_id!r}")

    thresholds = data["thresholds"]
    if not isinstance(thresholds, dict):
        raise PolicyError("thresholds 必须为 JSON object")
    _check_exact_keys(thresholds, THRESHOLD_KEYS, context="thresholds")

    if not _is_strict_pos_int(thresholds["maxPrsSinceLastCheck"]):
        raise PolicyError(
            f"thresholds.maxPrsSinceLastCheck 必须为正整数，收到: {thresholds['maxPrsSinceLastCheck']!r}"
        )

    fast_warn = thresholds["ciFastWarnSeconds"]
    if not isinstance(fast_warn, dict):
        raise PolicyError("thresholds.ciFastWarnSeconds 必须为 JSON object")
    _check_exact_keys(fast_warn, CI_FAST_KEYS, context="thresholds.ciFastWarnSeconds")
    for plat in ("macos", "windows"):
        if not _is_strict_pos_int(fast_warn[plat]):
            raise PolicyError(
                f"thresholds.ciFastWarnSeconds.{plat} 必须为正整数，收到: {fast_warn[plat]!r}"
            )

    waiver = data["waiver"]
    if waiver is not None:
        if not isinstance(waiver, dict):
            raise PolicyError("waiver 必须为 null 或 JSON object")
        _check_exact_keys(waiver, WAIVER_KEYS, context="waiver")
        if not _is_strict_pos_int(waiver["rulingIssue"]):
            raise PolicyError(f"waiver.rulingIssue 必须为正整数，收到: {waiver['rulingIssue']!r}")
        if not isinstance(waiver["rulingCommentId"], str) or not DIGITS_RE.match(waiver["rulingCommentId"]):
            raise PolicyError(
                f"waiver.rulingCommentId 必须为正整数数字串，收到: {waiver['rulingCommentId']!r}"
            )
        if not _is_strict_pos_int(waiver["targetIssue"]):
            raise PolicyError(f"waiver.targetIssue 必须为正整数，收到: {waiver['targetIssue']!r}")
        parse_milestone(waiver["milestone"])

        _validate_waiver_triggers(waiver["triggers"], field_name="waiver.triggers")

        reason = waiver["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise PolicyError("waiver.reason 必须为非空字符串")
        parse_iso_date(waiver["expiresAt"], field_name="waiver.expiresAt")

    return data


def parse_policy_json(raw_text: str) -> dict[str, Any]:
    parsed = parse_strict_json(raw_text)
    return validate_policy_dict(parsed)


def parse_lh_v1_header(body: str) -> dict[str, Any] | None:
    if not isinstance(body, str):
        return None
    for raw_line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        match = LH_V1_RE.match(stripped)
        if not match:
            return None
        try:
            payload = parse_strict_json(match.group(1))
        except PolicyError:
            return None
        return payload if isinstance(payload, dict) else None
    return None


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def git_rev_parse(repo_root: Path, ref: str) -> str | None:
    res = _run_git(repo_root, "rev-parse", "--verify", ref)
    if res.returncode != 0:
        return None
    out = res.stdout.strip()
    return out or None


def git_blob_exists(repo_root: Path, rev: str, rel_path: str) -> bool:
    res = _run_git(repo_root, "cat-file", "-e", f"{rev}:{rel_path}")
    return res.returncode == 0


def git_show_text(repo_root: Path, rev: str, rel_path: str) -> str | None:
    res = _run_git(repo_root, "show", f"{rev}:{rel_path}")
    if res.returncode != 0:
        return None
    return res.stdout


def git_is_clean(repo_root: Path) -> bool:
    res = _run_git(repo_root, "status", "--porcelain")
    return res.returncode == 0 and res.stdout.strip() == ""


def git_is_shallow(repo_root: Path) -> bool:
    res = _run_git(repo_root, "rev-parse", "--is-shallow-repository")
    if res.returncode != 0:
        return True
    return res.stdout.strip().lower() == "true"


def git_diff_changed_files(repo_root: Path, base_sha: str, head_sha: str) -> set[str]:
    res = _run_git(repo_root, "diff", "--no-renames", "--name-only", "-z", base_sha, head_sha)
    if res.returncode != 0:
        raise RuntimeError(f"git diff 失败 ({base_sha}..{head_sha}): {res.stderr.strip()}")
    return {item for item in res.stdout.split("\0") if item}


def _first_parent_list(repo_root: Path, tip_sha: str, *, max_count: int | None = None) -> list[str]:
    args = ["rev-list", "--first-parent"]
    if max_count is not None:
        args.extend(["--max-count", str(max_count)])
    args.append(tip_sha)
    res = _run_git(repo_root, *args)
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def first_parent_distance(repo_root: Path, ancestor_sha: str, tip_sha: str) -> int | None:
    """Return distance along tip_sha's first-parent chain to ancestor_sha, or None if not found."""
    fast_window = 500
    commits = _first_parent_list(repo_root, tip_sha, max_count=fast_window)
    try:
        return commits.index(ancestor_sha)
    except ValueError:
        if len(commits) < fast_window:
            return None
    full_commits = _first_parent_list(repo_root, tip_sha)
    try:
        return full_commits.index(ancestor_sha)
    except ValueError:
        return None


def first_parent_commits_between(repo_root: Path, base_sha: str, head_sha: str) -> list[str] | None:
    """Return commits in base_sha..head_sha along head_sha's first-parent chain (oldest->newest)."""
    dist = first_parent_distance(repo_root, base_sha, head_sha)
    if dist is None:
        return None
    if dist == 0:
        return []
    res = _run_git(repo_root, "rev-list", "--first-parent", "--reverse", f"{base_sha}..{head_sha}")
    if res.returncode != 0:
        return None
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def infer_repo_slug(repo_root: Path, env: Mapping[str, str] | None = None) -> str:
    source_env = os.environ if env is None else env
    env_repo = (source_env.get("GITHUB_REPOSITORY") or "").strip()
    if env_repo and "/" in env_repo:
        return env_repo
    res = _run_git(repo_root, "remote", "get-url", "origin")
    if res.returncode == 0:
        match = GITHUB_REMOTE_RE.search(res.stdout.strip())
        if match:
            return match.group(1)
    return DEFAULT_REPO


class GitHubClient:
    """Minimal stdlib GitHub REST API client supporting token env, gh auth token, and local HTTP tests."""

    def __init__(
        self,
        *,
        api_base: str | None = None,
        token: str | None = None,
        timeout_s: float = 15.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        source_env = os.environ if env is None else env
        resolved_base = api_base or source_env.get("HEALTH_GATE_GITHUB_API_URL") or "https://api.github.com"
        self.api_base = resolved_base.rstrip("/")
        self.timeout_s = timeout_s
        self._explicit_token = token
        self._env = source_env
        self._cached_token: str | None = None
        self._token_resolved = False

    def _resolve_token(self) -> str | None:
        if self._token_resolved:
            return self._cached_token
        self._token_resolved = True
        if self._explicit_token:
            self._cached_token = self._explicit_token
            return self._cached_token
        for key in ("GITHUB_TOKEN", "GH_TOKEN"):
            val = (self._env.get(key) or "").strip()
            if val:
                self._cached_token = val
                return self._cached_token
        if self.api_base == "https://api.github.com" and shutil.which("gh"):
            res = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                self._cached_token = res.stdout.strip()
        return self._cached_token

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            return path_or_url
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        return self.api_base + path_or_url

    def get_json(self, path_or_url: str) -> tuple[Any, dict[str, str]]:
        url = self._build_url(path_or_url)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "xxn-lite-loop-health-gate",
        }
        token = self._resolve_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except OSError:
                pass
            raise GitHubApiError(f"GitHub API HTTP {exc.code} ({url}): {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise GitHubApiError(f"GitHub API 网络请求失败 ({url}): {exc}") from exc

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GitHubApiError(f"GitHub API 返回非 JSON ({url}): {exc}") from exc
        return payload, resp_headers

    def get_paginated(
        self,
        path: str,
        *,
        items_key: str | None = None,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path
        pages = 0
        while next_url is not None:
            pages += 1
            if pages > max_pages:
                raise GitHubApiError(f"GitHub API 分页超过上限 {max_pages} 页（截断拒绝）: {path}")
            payload, headers = self.get_json(next_url)
            if items_key is not None:
                if not isinstance(payload, dict) or not isinstance(payload.get(items_key), list):
                    raise GitHubApiError(f"GitHub API 响应缺少列表字段 {items_key!r}: {next_url}")
                batch = payload[items_key]
            else:
                if not isinstance(payload, list):
                    raise GitHubApiError(f"GitHub API 响应应为列表: {next_url}")
                batch = payload
            for item in batch:
                if isinstance(item, dict):
                    results.append(item)
            link_header = headers.get("link", "")
            match = LINK_NEXT_RE.search(link_header)
            next_url = match.group(1) if match else None
        return results


def _issue_url_matches(issue_url: Any, repo: str, expected_issue: int) -> bool:
    if not isinstance(issue_url, str):
        return False
    parsed = urllib.parse.urlparse(issue_url)
    expected_suffix = f"/repos/{repo.lower()}/issues/{expected_issue}"
    return parsed.path.rstrip("/").lower().endswith(expected_suffix)


def verify_ruling_comment(
    client: GitHubClient,
    repo: str,
    expected_issue: int,
    comment_id: str,
) -> tuple[dict[str, Any], str]:
    comment, _ = client.get_json(f"/repos/{repo}/issues/comments/{comment_id}")
    if not isinstance(comment, dict):
        raise PolicyError(f"裁决评论 #{comment_id} 响应格式非法")
    if not _issue_url_matches(comment.get("issue_url"), repo, expected_issue):
        raise PolicyError(
            f"裁决评论 {comment_id} 不属于 {repo}#{expected_issue}（实际 issue_url={comment.get('issue_url')!r}）"
        )
    user = comment.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    if login != EXPECTED_OWNER_LOGIN:
        raise PolicyError(
            f"裁决评论 {comment_id} 作者不符（期望 {EXPECTED_OWNER_LOGIN!r}，实际 {login!r}）"
        )
    assoc = comment.get("author_association")
    if assoc != "OWNER":
        raise PolicyError(
            f"裁决评论 {comment_id} author_association 必须为 'OWNER'，实际 {assoc!r}"
        )
    body = comment.get("body")
    if not isinstance(body, str) or not body.strip():
        raise PolicyError(f"裁决评论 {comment_id} 正文为空")
    meta = parse_lh_v1_header(body)
    if meta is None or meta.get("kind") != "ruling":
        raise PolicyError(f"裁决评论 {comment_id} 首非空行缺少合法 lh:v1 kind=ruling 标记")
    if "总镖头裁决" not in body:
        raise PolicyError(f"裁决评论 {comment_id} 正文缺少 '总镖头裁决' 字样")
    return meta, body


def verify_issue_open(client: GitHubClient, repo: str, issue_number: int) -> dict[str, Any]:
    issue, _ = client.get_json(f"/repos/{repo}/issues/{issue_number}")
    if not isinstance(issue, dict):
        raise PolicyError(f"Issue #{issue_number} 响应格式非法")
    if "pull_request" in issue:
        raise PolicyError(f"#{issue_number} 是 Pull Request 而非 Issue")
    if issue.get("state") != "open":
        raise PolicyError(f"Issue #{issue_number} 当前状态为 {issue.get('state')!r}（非 OPEN，不可重放或放行）")
    return issue


@dataclass(frozen=True)
class TerminalSignal:
    kind: str
    comment_id: str


def _is_owner_comment(comment: Mapping[str, Any]) -> bool:
    if comment.get("author_association") != "OWNER":
        return False
    user = comment.get("user")
    return isinstance(user, dict) and user.get("login") == EXPECTED_OWNER_LOGIN


def _extract_owner_loop_v1_record(
    comment: Mapping[str, Any],
    *,
    repo: str,
    issue_number: int,
) -> tuple[int, dict[str, Any]] | None:
    if not _is_owner_comment(comment):
        return None
    if "issue_url" in comment and not _issue_url_matches(comment.get("issue_url"), repo, issue_number):
        return None
    cid = comment.get("id")
    if not _is_strict_pos_int(cid):
        return None
    body = comment.get("body")
    if not isinstance(body, str):
        return None
    match = LOOP_V1_BLOCK_RE.search(body)
    if not match:
        return None
    try:
        data = parse_strict_json(match.group(1).strip())
    except PolicyError:
        return None
    if not isinstance(data, dict):
        return None
    if type(data.get("v")) is not int or data.get("v") != 1:
        return None
    kind = data.get("kind")
    key = data.get("key")
    if not isinstance(kind, str) or not kind.strip():
        return None
    if not isinstance(key, str) or not key.strip():
        return None
    return cid, data


def _resolve_voided_comment_ids(loop_records: list[tuple[int, dict[str, Any]]]) -> set[int]:
    void_edges: list[tuple[int, int]] = []
    for cid, data in loop_records:
        if data["kind"] != "void":
            continue
        by = data.get("by")
        if not isinstance(by, str) or by != "搭档":
            continue
        target_cid = data.get("comment")
        if _is_strict_pos_int(target_cid):
            void_edges.append((cid, target_cid))

    voided_ids: set[int] = set()
    for v_cid, target_cid in sorted(void_edges, key=lambda pair: pair[0], reverse=True):
        if v_cid in voided_ids or target_cid == v_cid:
            continue
        voided_ids.add(target_cid)
    return voided_ids


def _find_terminal_signal(
    comments: list[dict[str, Any]],
    *,
    repo: str,
    issue_number: int,
) -> TerminalSignal | None:
    loop_records: list[tuple[int, dict[str, Any]]] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        assoc = str(comment.get("author_association") or "")
        body = comment.get("body")
        if assoc in TRUSTED_TERMINAL_ASSOCIATIONS and isinstance(body, str):
            issue_ok = ("issue_url" not in comment) or _issue_url_matches(comment.get("issue_url"), repo, issue_number)
            owner_login_ok = True
            if assoc == "OWNER" and "user" in comment:
                user = comment.get("user")
                owner_login_ok = isinstance(user, dict) and user.get("login") == EXPECTED_OWNER_LOGIN
            if issue_ok and owner_login_ok:
                meta = parse_lh_v1_header(body)
                if meta is not None and meta.get("kind") == "receipt":
                    report = meta.get("acceptance_report")
                    if isinstance(report, str) and report.strip():
                        return TerminalSignal(kind="lh_receipt", comment_id=str(comment.get("id") or "unknown"))

        extracted = _extract_owner_loop_v1_record(comment, repo=repo, issue_number=issue_number)
        if extracted is not None:
            loop_records.append(extracted)

    voided_ids = _resolve_voided_comment_ids(loop_records)

    for cid, data in loop_records:
        if cid in voided_ids or data["kind"] != "close":
            continue
        by = data.get("by")
        if not isinstance(by, str) or by not in {"搭档", "调度"}:
            continue
        result = data.get("result")
        if not isinstance(result, str) or not result.strip():
            continue
        if "refs" in data:
            refs = data["refs"]
            if not isinstance(refs, list) or not all(isinstance(item, str) for item in refs):
                continue
        return TerminalSignal(kind="loop_close", comment_id=str(cid))

    return None


def _format_terminal_signal_error(issue_number: int, signal: TerminalSignal) -> str:
    if signal.kind == "lh_receipt":
        return (
            f"waiver 目标需求 #{issue_number} 已发布含非空 acceptance_report 的终局 receipt"
            f"（评论 {signal.comment_id}），豁免已自动失效"
        )
    return (
        f"waiver 目标需求 #{issue_number} 已发布终局 loop:v1 close 记录"
        f"（评论 {signal.comment_id}），豁免已自动失效"
    )


def _strip_loop_v1_blocks(text: str) -> str:
    decoder = json.JSONDecoder()
    out: list[str] = []
    pos = 0
    n = len(text)
    for match in LOOP_V1_OPEN_RE.finditer(text):
        if match.start() < pos:
            continue
        out.append(text[pos : match.start()])
        cursor = match.end()
        while cursor < n and text[cursor].isspace():
            cursor += 1
        close_end: int | None = None
        if cursor < n and text[cursor] == "{":
            try:
                _, json_end = decoder.raw_decode(text, cursor)
            except (json.JSONDecodeError, ValueError, RecursionError):
                json_end = None
            if json_end is not None:
                tail = json_end
                while tail < n and text[tail].isspace():
                    tail += 1
                if text.startswith("-->", tail):
                    close_end = tail + 3
        if close_end is None:
            close_idx = text.find("-->", match.end())
            if close_idx != -1 and not LH_V_HEADER_OPEN_RE.search(text, match.end(), close_idx):
                close_end = close_idx + 3
        if close_end is None:
            out.append(text[match.start() : match.end()])
            pos = match.end()
        else:
            pos = close_end
    out.append(text[pos:])
    return "".join(out)


def _split_blockquote_prefix(line: str) -> tuple[int, str]:
    match = BLOCKQUOTE_PREFIX_RE.match(line)
    if not match:
        return 0, line
    prefix = match.group(0)
    return prefix.count(">"), line[match.end() :]


def _strip_fenced_code_blocks(text: str) -> str:
    lines = text.split("\n")
    parsed_lines = [_split_blockquote_prefix(line) for line in lines]
    kept: list[str] = []
    i = 0
    total = len(lines)
    while i < total:
        open_depth, inner_line = parsed_lines[i]
        match = FENCE_OPEN_RE.match(inner_line)
        if match:
            fence = match.group(1)
            info = match.group(2)
            fence_char = fence[0]
            fence_len = len(fence)
            if fence_char == "`" and "`" in info:
                kept.append(lines[i])
                i += 1
                continue
            close_idx: int | None = None
            for j in range(i + 1, total):
                q_depth, q_inner = parsed_lines[j]
                if q_depth < open_depth:
                    break
                if q_depth == open_depth:
                    stripped = q_inner.strip(" \t")
                    if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                        close_idx = j
                        break
            if close_idx is not None:
                i = close_idx + 1
                continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept)


def _find_lh_header_close(text: str, start: int) -> int:
    n = len(text)
    cursor = start
    while cursor < n and text[cursor].isspace():
        cursor += 1
    if cursor < n and text[cursor] == "{":
        try:
            _, json_end = json.JSONDecoder().raw_decode(text, cursor)
        except (json.JSONDecodeError, ValueError, RecursionError):
            json_end = None
        if json_end is not None:
            tail = json_end
            while tail < n and text[tail].isspace():
                tail += 1
            if text.startswith("-->", tail):
                return tail
    in_string = False
    i = start
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if text.startswith("-->", i):
            return i
        i += 1
    return -1


def _iter_lh_header_fragments(body: str) -> list[str]:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    without_loop = _strip_loop_v1_blocks(normalized)
    text = _strip_fenced_code_blocks(without_loop)
    fragments: list[str] = []
    n = len(text)
    i = 0
    line_end = text.find("\n")
    if line_end == -1:
        line_end = n
    missing_lengths: set[int] = set()

    while i < n:
        if i >= line_end:
            if text[i] == "\n":
                i += 1
            line_end = text.find("\n", i)
            if line_end == -1:
                line_end = n
            missing_lengths.clear()
            continue
        if text[i] == "`":
            run_end = i
            while run_end < line_end and text[run_end] == "`":
                run_end += 1
            tick_len = run_end - i
            closed_end: int | None = None
            if tick_len not in missing_lengths:
                search = run_end
                while search < line_end:
                    if text[search] != "`":
                        search += 1
                        continue
                    cand_end = search
                    while cand_end < line_end and text[cand_end] == "`":
                        cand_end += 1
                    if cand_end - search == tick_len:
                        closed_end = cand_end
                        break
                    search = cand_end
                if closed_end is None:
                    missing_lengths.add(tick_len)
            i = closed_end if closed_end is not None else run_end
            continue
        if text[i] == "<":
            match = LH_V_HEADER_OPEN_RE.match(text, i)
            if match:
                close_idx = _find_lh_header_close(text, match.end())
                if close_idx != -1:
                    fragments.append(text[match.end() : close_idx])
                    i = close_idx + 3
                    if i > line_end:
                        line_end = text.find("\n", i)
                        if line_end == -1:
                            line_end = n
                        missing_lengths.clear()
                    continue
                fragments.append(text[match.end() :])
                break
        i += 1
    return fragments


def _scan_top_level_object_waiver_key(fragment: str) -> bool:
    brace_depth = 0
    bracket_depth = 0
    top_state = "key"
    seen_top_object = False
    i = 0
    n = len(fragment)

    def _next_non_space(idx: int) -> str | None:
        while idx < n and fragment[idx].isspace():
            idx += 1
        return fragment[idx] if idx < n else None

    while i < n:
        ch = fragment[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            while i < n:
                if fragment[i] == "\\":
                    i += 2
                    continue
                if fragment[i] == '"':
                    i += 1
                    break
                i += 1
            token = fragment[start:i]
            if brace_depth == 1 and bracket_depth == 0:
                if top_state == "key" or (top_state == "after_value" and _next_non_space(i) == ":"):
                    try:
                        decoded = json.loads(token)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        decoded = None
                    if decoded == "waiver":
                        return True
                    top_state = "after_key"
                else:
                    top_state = "after_value"
            continue
        if ch == "{":
            brace_depth += 1
            if brace_depth == 1 and bracket_depth == 0:
                seen_top_object = True
                top_state = "key"
            i += 1
            continue
        if ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
                if brace_depth == 0 and bracket_depth == 0:
                    if seen_top_object:
                        break
                elif brace_depth == 1 and bracket_depth == 0:
                    top_state = "after_value"
            i += 1
            continue
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
                if brace_depth == 1 and bracket_depth == 0:
                    top_state = "after_value"
            i += 1
            continue
        if ch == ",":
            if brace_depth == 1 and bracket_depth == 0:
                top_state = "key"
            i += 1
            continue
        if ch == ":":
            if brace_depth == 1 and bracket_depth == 0:
                top_state = "value"
            i += 1
            continue
        if ch == "_" or ch.isalpha():
            start = i
            i += 1
            while i < n and (fragment[i] == "_" or fragment[i].isalnum()):
                i += 1
            ident = fragment[start:i]
            if brace_depth == 1 and bracket_depth == 0:
                if top_state == "key" or (top_state == "after_value" and _next_non_space(i) == ":"):
                    if ident == "waiver":
                        return True
                    top_state = "after_key"
                else:
                    top_state = "after_value"
            continue
        if brace_depth == 1 and bracket_depth == 0:
            top_state = "after_value"
        i += 1
    return False


def _header_fragment_has_waiver_key(fragment: str) -> bool:
    try:
        parsed = parse_strict_json(fragment.strip())
    except PolicyError:
        return _scan_top_level_object_waiver_key(fragment)
    return isinstance(parsed, dict) and "waiver" in parsed


def _has_waiver_intent(body: str) -> bool:
    first_meta = parse_lh_v1_header(body)
    if first_meta is not None:
        return "waiver" in first_meta
    for fragment in _iter_lh_header_fragments(body):
        if _header_fragment_has_waiver_key(fragment):
            return True
    return False


def _find_latest_comment_waiver_candidate(
    comments: list[dict[str, Any]],
    *,
    repo: str,
    issue_number: int,
) -> dict[str, Any] | None:
    candidates: list[tuple[int, dict[str, Any]]] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        if not _is_owner_comment(comment):
            continue
        if not _issue_url_matches(comment.get("issue_url"), repo, issue_number):
            continue
        cid = comment.get("id")
        if not _is_strict_pos_int(cid):
            continue
        body = comment.get("body")
        if not isinstance(body, str) or not body.strip():
            continue
        if _has_waiver_intent(body):
            candidates.append((cid, comment))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


def _verify_comment_waiver_candidate(
    comment: Mapping[str, Any],
    *,
    target_issue: int,
    milestone: str,
    required_triggers: list[str],
    today_utc: dt.date,
    terminal_signal: TerminalSignal | None,
) -> tuple[str, list[str]]:
    cid_str = str(comment["id"])
    body = str(comment.get("body") or "")

    meta = parse_lh_v1_header(body)
    if meta is None:
        raise PolicyError(f"评论豁免 {cid_str} 首非空行缺少合法 lh:v1 JSON 标头")
    if meta.get("kind") != "ruling":
        raise PolicyError(f"评论豁免 {cid_str} 标头 kind 必须为 'ruling'，实际 {meta.get('kind')!r}")
    if "总镖头裁决" not in body:
        raise PolicyError(f"评论豁免 {cid_str} 正文缺少 '总镖头裁决' 字样")
    if not re.search(rf"(?<!\d)#{target_issue}(?!\d)", body):
        raise PolicyError(f"评论豁免 {cid_str} 正文未显式提及目标需求 #{target_issue}")

    waiver = meta.get("waiver")
    if waiver is None:
        raise PolicyError(f"评论豁免 {cid_str} 已通过 waiver=null 撤销，禁止回退旧豁免")
    if not isinstance(waiver, dict):
        raise PolicyError(f"评论豁免 {cid_str} 的 waiver 字段必须为 JSON object 或 null")
    _check_exact_keys(waiver, COMMENT_WAIVER_KEYS, context=f"comment waiver {cid_str}")

    w_target = waiver["targetIssue"]
    if not _is_strict_pos_int(w_target):
        raise PolicyError(f"评论豁免 {cid_str} 的 targetIssue 必须为严格正整数，收到: {w_target!r}")
    if w_target != target_issue:
        raise PolicyError(f"评论豁免 {cid_str} 目标单不匹配（waiver=#{w_target}, 请求=#{target_issue}）")

    w_milestone = waiver["milestone"]
    parse_milestone(w_milestone)
    if w_milestone != milestone:
        raise PolicyError(f"评论豁免 {cid_str} 里程碑不匹配（waiver={w_milestone}, 请求={milestone}）")

    w_triggers = _validate_waiver_triggers(waiver["triggers"], field_name="waiver.triggers")
    missing_triggers = sorted(set(required_triggers) - set(w_triggers))
    if missing_triggers:
        raise PolicyError(f"评论豁免 {cid_str} 未覆盖全部触发项，缺少: {', '.join(missing_triggers)}")

    reason = waiver["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise PolicyError(f"评论豁免 {cid_str} 的 reason 必须为非空字符串")

    expires_at = parse_iso_date(waiver["expiresAt"], field_name="waiver.expiresAt")
    if today_utc > expires_at:
        raise PolicyError(
            f"评论豁免 {cid_str} 已过期（today={today_utc.isoformat()} > expiresAt={expires_at.isoformat()}）"
        )

    if terminal_signal is not None:
        raise PolicyError(_format_terminal_signal_error(target_issue, terminal_signal))

    return cid_str, [f"source=issue_comment,comment={cid_str},target=#{target_issue},expiresAt={expires_at.isoformat()}"]


def verify_waiver_live(
    client: GitHubClient,
    repo: str,
    waiver: dict[str, Any],
    *,
    today_utc: dt.date,
    target_issue: int | None = None,
    milestone: str | None = None,
    required_triggers: list[str] | None = None,
    require_ruling_issue_open: bool = False,
    target_comments: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Validate waiver against live GitHub state; raises PolicyError or GitHubApiError on failure."""
    evidence: list[str] = []
    w_target = waiver["targetIssue"]
    w_milestone = waiver["milestone"]
    w_ruling_issue = waiver["rulingIssue"]
    w_comment_id = waiver["rulingCommentId"]
    expires_at = parse_iso_date(waiver["expiresAt"], field_name="waiver.expiresAt")

    if today_utc > expires_at:
        raise PolicyError(f"waiver 已过期（today={today_utc.isoformat()} > expiresAt={expires_at.isoformat()}）")
    if target_issue is not None and w_target != target_issue:
        raise PolicyError(f"waiver 目标单不匹配（waiver=#{w_target}, 请求=#{target_issue}）")
    if milestone is not None and w_milestone != milestone:
        raise PolicyError(f"waiver 里程碑不匹配（waiver={w_milestone}, 请求={milestone}）")
    if required_triggers is not None:
        missing_triggers = sorted(set(required_triggers) - set(waiver["triggers"]))
        if missing_triggers:
            raise PolicyError(f"waiver 未覆盖全部触发项，缺少: {', '.join(missing_triggers)}")

    _, ruling_body = verify_ruling_comment(client, repo, w_ruling_issue, w_comment_id)
    if not re.search(rf"(?<!\d)#{w_target}(?!\d)", ruling_body):
        raise PolicyError(f"waiver 裁决评论 {w_comment_id} 正文未显式提及目标需求 #{w_target}")

    if require_ruling_issue_open and w_ruling_issue != w_target:
        verify_issue_open(client, repo, w_ruling_issue)
        evidence.append(f"waiver.rulingIssue=#{w_ruling_issue}:OPEN")

    verify_issue_open(client, repo, w_target)
    comments = (
        target_comments
        if target_comments is not None and (target_issue is None or w_target == target_issue)
        else client.get_paginated(f"/repos/{repo}/issues/{w_target}/comments?per_page=100", max_pages=20)
    )
    terminal_signal = _find_terminal_signal(comments, repo=repo, issue_number=w_target)
    if terminal_signal is not None:
        raise PolicyError(_format_terminal_signal_error(w_target, terminal_signal))

    evidence.append(f"source=policy_file,comment={w_comment_id},target=#{w_target},expiresAt={expires_at.isoformat()}")
    return evidence


_METRIC_LABEL_PATTERNS: dict[str, str] = {
    "maxPrsSinceLastCheck": (
        r"(?:maxPrsSinceLastCheck|max_prs|累计[^，。,;；\n]{0,12}PR\s*数?|合入\s*PR\s*数?|PR\s*数(?:上限|阈值)?)"
    ),
    "ciFastWarnSeconds.macos": r"\bmacos\b",
    "ciFastWarnSeconds.windows": r"\bwindows\b",
}
_METRIC_GUARD_EXTRAS: dict[str, tuple[str, ...]] = {
    "maxPrsSinceLastCheck": (r"\bciFastWarnSeconds\b",),
    "ciFastWarnSeconds.macos": (r"\bPRs?\b",),
    "ciFastWarnSeconds.windows": (r"\bPRs?\b",),
}


def _ruling_mentions_metric_value(ruling_body: str, metric_name: str, new_val: int) -> bool:
    """Verify the ruling body explicitly binds `new_val` to the specific relaxed threshold field."""
    num_pat = rf"(?<!\d){new_val}(?!\d)"
    label_pattern = _METRIC_LABEL_PATTERNS.get(metric_name)
    if label_pattern is None:
        return bool(re.search(num_pat, ruling_body))

    label_re = re.compile(label_pattern, re.IGNORECASE)
    other_parts = [pat for key, pat in _METRIC_LABEL_PATTERNS.items() if key != metric_name]
    other_parts.extend(_METRIC_GUARD_EXTRAS.get(metric_name, ()))
    other_parts.append(r"[。；;]")
    barrier_re = re.compile("|".join(other_parts), re.IGNORECASE)

    lines = ruling_body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for line in lines:
        for match in label_re.finditer(line):
            tail = line[match.end() :]
            num_match = re.search(num_pat, tail)
            if num_match and not barrier_re.search(tail[: num_match.start()]):
                return True
    return False


def _check_threshold_monotonicity(
    base_policy: dict[str, Any],
    cand_policy: dict[str, Any],
    ruling_meta: dict[str, Any],
    ruling_body: str,
) -> None:
    base_t = base_policy["thresholds"]
    cand_t = cand_policy["thresholds"]
    relaxed: list[tuple[str, int, int]] = []

    if cand_t["maxPrsSinceLastCheck"] > base_t["maxPrsSinceLastCheck"]:
        relaxed.append(("maxPrsSinceLastCheck", base_t["maxPrsSinceLastCheck"], cand_t["maxPrsSinceLastCheck"]))
    for plat in ("macos", "windows"):
        b_val = base_t["ciFastWarnSeconds"][plat]
        c_val = cand_t["ciFastWarnSeconds"][plat]
        if c_val > b_val:
            relaxed.append((f"ciFastWarnSeconds.{plat}", b_val, c_val))

    relaxed_milestone: tuple[str, str] | None = None
    if (
        parse_milestone(cand_policy["lastCheckedMilestone"]) == parse_milestone(base_policy["lastCheckedMilestone"])
        and parse_milestone(cand_policy["nextRequiredMilestone"]) > parse_milestone(base_policy["nextRequiredMilestone"])
    ):
        relaxed_milestone = (base_policy["nextRequiredMilestone"], cand_policy["nextRequiredMilestone"])

    if not relaxed and relaxed_milestone is None:
        return

    if ruling_meta.get("allow_threshold_relax") is not True:
        parts = [f"{name}: {old}->{new}" for name, old, new in relaxed]
        if relaxed_milestone is not None:
            parts.append(f"nextRequiredMilestone: {relaxed_milestone[0]}->{relaxed_milestone[1]}")
        details = ", ".join(parts)
        raise PolicyError(
            f"禁止放宽阈值（{details}）：所指裁决首行 lh:v1 JSON 缺少 \"allow_threshold_relax\": true"
        )

    for name, old_val, new_val in relaxed:
        if not _ruling_mentions_metric_value(ruling_body, name, new_val):
            raise PolicyError(
                f"阈值放宽 {name} ({old_val}->{new_val}) 未在裁决正文中明确绑定该字段与新数值 {new_val}"
            )
    if relaxed_milestone is not None:
        old_ms, new_ms = relaxed_milestone
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(new_ms)}(?!\d)", ruling_body):
            raise PolicyError(
                f"里程碑阈值放宽 nextRequiredMilestone ({old_ms}->{new_ms}) 未在裁决正文中显式写明 {new_ms}"
            )


def evaluate_hard_triggers(
    policy: dict[str, Any],
    *,
    pr_count: int | None,
    milestone: str | None,
    fast_ms: Mapping[str, int | None],
) -> list[str]:
    """Pure trigger evaluator for both check and unit tests (LOC/ratio are never hard triggers)."""
    thresholds = policy["thresholds"]
    triggers: list[str] = []
    if pr_count is not None and pr_count >= thresholds["maxPrsSinceLastCheck"]:
        triggers.append("cadence_prs")
    if milestone is not None and parse_milestone(milestone) >= parse_milestone(policy["nextRequiredMilestone"]):
        triggers.append("cadence_milestone")
    macos_ms = fast_ms.get("macos")
    if macos_ms is not None and macos_ms >= thresholds["ciFastWarnSeconds"]["macos"] * 1000:
        triggers.append("fast_macos")
    windows_ms = fast_ms.get("windows")
    if windows_ms is not None and windows_ms >= thresholds["ciFastWarnSeconds"]["windows"] * 1000:
        triggers.append("fast_windows")
    return triggers


@dataclass(frozen=True)
class LocObservation:
    prod_loc: int
    gate_loc: int
    unit_loc: int
    test_to_prod_ratio: float | None
    large_prod_files: tuple[tuple[str, int], ...]


def _count_bytes_lines(raw: bytes) -> int:
    if not raw:
        return 0
    return raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1)


def _count_py_lines_in_dir(
    root: Path,
    base_dir: Path,
    *,
    collect_large: bool = False,
    sub_dir: Path | None = None,
) -> tuple[int, int, list[tuple[str, int]]]:
    resolved_root = root.resolve()
    resolved_base = base_dir.resolve()
    if not resolved_base.is_dir():
        return 0, 0, []
    total = 0
    sub_total = 0
    large: list[tuple[str, int]] = []
    sub_prefix = os.path.normcase(str(sub_dir.resolve()) + os.sep) if sub_dir is not None else None
    stack = [resolved_base]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if entry.is_dir(follow_symlinks=False):
                if name in {"__pycache__", ".git", ".venv", ".mypy_cache", ".pytest_cache"}:
                    continue
                stack.append(Path(entry.path))
            elif name.endswith(".py") and entry.is_file(follow_symlinks=False):
                try:
                    raw = Path(entry.path).read_bytes()
                except OSError:
                    continue
                lines = _count_bytes_lines(raw)
                total += lines
                if sub_prefix is not None and os.path.normcase(entry.path).startswith(sub_prefix):
                    sub_total += lines
                if collect_large and lines > LARGE_FILE_LOC_THRESHOLD:
                    rel = Path(entry.path).relative_to(resolved_root).as_posix()
                    large.append((rel, lines))
    large.sort(key=lambda item: (-item[1], item[0]))
    return total, sub_total, large


def collect_soft_loc_metrics(repo_root: Path) -> LocObservation:
    prod_loc, _, large_prod = _count_py_lines_in_dir(
        repo_root,
        repo_root / "src" / "xxn_lite_loop",
        collect_large=True,
    )
    gate_dir = repo_root / "gate"
    gate_loc, unit_loc, _ = _count_py_lines_in_dir(
        repo_root,
        gate_dir,
        collect_large=False,
        sub_dir=gate_dir / "tests",
    )
    ratio = round(unit_loc / prod_loc, 3) if prod_loc > 0 else None
    return LocObservation(
        prod_loc=prod_loc,
        gate_loc=gate_loc,
        unit_loc=unit_loc,
        test_to_prod_ratio=ratio,
        large_prod_files=tuple(large_prod),
    )


def _detect_platform(override: str | None = None) -> str:
    if override:
        return override
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32" or os.name == "nt":
        return "windows"
    return "other"


def _make_result_payload(
    *,
    mode: str,
    status: str,
    head_sha: str | None = None,
    target_issue: int | None = None,
    milestone: str | None = None,
    baseline_sha: str | None = None,
    pr_count: int | None = None,
    fast_ms: Mapping[str, int | None] | None = None,
    triggers: list[str] | None = None,
    errors: list[str] | None = None,
    waiver_comment_id: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    resolved_fast = {
        "macos": None if fast_ms is None else fast_ms.get("macos"),
        "windows": None if fast_ms is None else fast_ms.get("windows"),
    }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "mode": mode,
        "status": status,
        "headSha": head_sha,
        "targetIssue": target_issue,
        "milestone": milestone,
        "baselineSha": baseline_sha,
        "prCount": pr_count,
        "fastMs": resolved_fast,
        "triggers": list(triggers or []),
        "errors": list(errors or []),
        "waiverCommentId": waiver_comment_id,
        "evidence": list(evidence or []),
    }


def observe_health(
    *,
    repo_root: Path = REPO_ROOT,
    fast_seconds: float | None = None,
    platform_override: str | None = None,
    include_loc: bool = True,
) -> tuple[int, dict[str, Any], str]:
    """Pure offline observation for in-flight reminders. Always returns rc=0."""
    fast_window = 500
    fp_commits = _first_parent_list(repo_root, "HEAD", max_count=fast_window)
    head_sha = fp_commits[0] if fp_commits else None
    platform_name = _detect_platform(platform_override)
    fast_ms: dict[str, int | None] = {"macos": None, "windows": None}
    if fast_seconds is not None and fast_seconds >= 0:
        ms_val = int(round(fast_seconds * 1000))
        if platform_name in ("macos", "windows"):
            fast_ms[platform_name] = ms_val

    policy_path = repo_root / POLICY_REL_PATH
    evidence: list[dict[str, Any]] = []
    errors: list[str] = []

    loc_obs = collect_soft_loc_metrics(repo_root) if include_loc else None
    if loc_obs is not None:
        evidence.append(
            {
                "id": "soft_loc",
                "summary": (
                    f"prod_loc={loc_obs.prod_loc}, gate_loc={loc_obs.gate_loc}, "
                    f"unit_loc={loc_obs.unit_loc}, testToProdRatio={loc_obs.test_to_prod_ratio}, "
                    f"large_files_gt_{LARGE_FILE_LOC_THRESHOLD}={len(loc_obs.large_prod_files)}"
                ),
                "prodLoc": loc_obs.prod_loc,
                "gateLoc": loc_obs.gate_loc,
                "unitLoc": loc_obs.unit_loc,
                "testToProdRatio": loc_obs.test_to_prod_ratio,
                "largeProdFiles": [{"path": p, "lines": n} for p, n in loc_obs.large_prod_files],
            }
        )

    if not policy_path.is_file():
        errors.append(f"observe: 缺少策略文件 {POLICY_REL_PATH}")
        payload = _make_result_payload(
            mode="observe",
            status="unknown",
            head_sha=head_sha,
            fast_ms=fast_ms,
            errors=errors,
            evidence=evidence,
        )
        return 0, payload, f"WARNING: health-check observe unknown (missing {POLICY_REL_PATH})"

    try:
        policy = parse_policy_json(policy_path.read_text(encoding="utf-8"))
    except (OSError, PolicyError) as exc:
        errors.append(f"observe: 策略文件非法: {exc}")
        payload = _make_result_payload(
            mode="observe",
            status="unknown",
            head_sha=head_sha,
            fast_ms=fast_ms,
            errors=errors,
            evidence=evidence,
        )
        return 0, payload, f"WARNING: health-check observe unknown (invalid policy: {exc})"

    baseline_sha = policy["lastCheckedSha"]
    local_commits: int | None = None
    if head_sha is not None:
        try:
            local_commits = fp_commits.index(baseline_sha)
        except ValueError:
            if len(fp_commits) >= fast_window:
                local_commits = first_parent_distance(repo_root, baseline_sha, head_sha)
        if local_commits is None:
            errors.append(
                f"observe: lastCheckedSha ({baseline_sha[:12]}) 不在当前 HEAD 首父链上，无法离线计数"
            )
    else:
        errors.append("observe: 无法解析本地 HEAD")

    evidence.append(
        {
            "id": "local_cadence",
            "summary": f"local_first_parent_commits={local_commits}, threshold={policy['thresholds']['maxPrsSinceLastCheck']}",
        }
    )

    triggers = evaluate_hard_triggers(
        policy,
        pr_count=local_commits,
        milestone=None,
        fast_ms=fast_ms,
    )

    if triggers:
        status = "due"
    elif errors:
        status = "unknown"
    else:
        status = "ok"

    payload = _make_result_payload(
        mode="observe",
        status=status,
        head_sha=head_sha,
        baseline_sha=baseline_sha,
        pr_count=local_commits,
        fast_ms=fast_ms,
        triggers=triggers,
        errors=errors,
        evidence=evidence,
    )

    loc_part = ""
    if loc_obs is not None:
        ratio_str = f"{loc_obs.test_to_prod_ratio:.3f}" if loc_obs.test_to_prod_ratio is not None else "n/a"
        loc_part = (
            f", prod_loc={loc_obs.prod_loc}, ratio={ratio_str}, "
            f"hot_files={len(loc_obs.large_prod_files)}"
        )
    fast_part = f"{fast_seconds:.1f}s({platform_name})" if fast_seconds is not None else "n/a"

    if status == "due":
        line = (
            f"WARNING: health-check due (triggers={','.join(triggers)}, "
            f"commits={local_commits}/{policy['thresholds']['maxPrsSinceLastCheck']}, "
            f"fast={fast_part}{loc_part})"
        )
    elif status == "unknown":
        line = (
            f"WARNING: health-check observe unknown ({'; '.join(errors)}; "
            f"fast={fast_part}{loc_part})"
        )
    else:
        line = (
            f"health-check observe: ok (commits={local_commits}/{policy['thresholds']['maxPrsSinceLastCheck']}, "
            f"fast={fast_part}{loc_part})"
        )
    return 0, payload, line


def _count_verified_prs(
    client: GitHubClient,
    repo: str,
    commits: list[str],
) -> tuple[int | None, dict[str, dict[str, Any]], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    evidence: list[dict[str, Any]] = []
    if not commits:
        evidence.append({"id": "pr_count", "summary": "lastCheckedSha == HEAD，累计已合入 PR 数为 0"})
        return 0, {}, errors, evidence

    commit_set = set(commits)
    sha_to_prs: dict[str, dict[int, dict[str, Any]]] = {sha: {} for sha in commits}
    repo_lower = repo.lower()

    def _record_pr(pr: dict[str, Any]) -> None:
        if not pr.get("merged_at"):
            return
        base = pr.get("base")
        if not isinstance(base, dict) or base.get("ref") != "main":
            return
        base_repo = base.get("repo")
        full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
        if isinstance(full_name, str) and full_name.lower() != repo_lower:
            return
        merge_sha = pr.get("merge_commit_sha")
        number = pr.get("number")
        if isinstance(merge_sha, str) and merge_sha in commit_set and _is_strict_pos_int(number):
            sha_to_prs[merge_sha][number] = pr

    # Single-page fast path covering recent merged PRs into main
    recent_pulls, _ = client.get_json(
        f"/repos/{repo}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100"
    )
    if not isinstance(recent_pulls, list):
        raise GitHubApiError("pulls 列表 API 返回非数组")
    for item in recent_pulls:
        if isinstance(item, dict):
            _record_pr(item)

    fallback_queries = 0
    for sha in commits:
        if sha_to_prs[sha]:
            continue
        fallback_queries += 1
        assoc_pulls = client.get_paginated(f"/repos/{repo}/commits/{sha}/pulls?per_page=100")
        for item in assoc_pulls:
            _record_pr(item)

    pr_by_sha: dict[str, dict[str, Any]] = {}
    unique_pr_numbers: set[int] = set()
    for sha in commits:
        matched = sha_to_prs[sha]
        if not matched:
            errors.append(f"pr_count: 提交 {sha[:12]} 无法归属到 {repo} 已合入 main 的 PR（禁止回退估算）")
        elif len(matched) > 1:
            nums = ", ".join(f"#{n}" for n in sorted(matched))
            errors.append(f"pr_count: 提交 {sha[:12]} 命中多个合并 PR（歧义: {nums}）")
        else:
            pr_num, pr_obj = next(iter(matched.items()))
            unique_pr_numbers.add(pr_num)
            pr_by_sha[sha] = pr_obj

    if errors:
        return None, pr_by_sha, errors, evidence

    evidence.append(
        {
            "id": "pr_count",
            "summary": f"verified_prs={len(unique_pr_numbers)}, commits={len(commits)}, fallback_queries={fallback_queries}",
        }
    )
    return len(unique_pr_numbers), pr_by_sha, errors, evidence


def _extract_step_elapsed_ms(job: dict[str, Any], step_name: str) -> int | None:
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        return None
    steps = job.get("steps")
    if not isinstance(steps, list):
        return None
    for step in steps:
        if not isinstance(step, dict) or step.get("name") != step_name:
            continue
        if step.get("status") != "completed" or step.get("conclusion") != "success":
            return None
        try:
            started = parse_iso_timestamp(step.get("started_at"))
            completed = parse_iso_timestamp(step.get("completed_at"))
        except ValueError:
            return None
        delta_ms = int(round((completed - started).total_seconds() * 1000))
        if delta_ms < 0:
            return None
        return delta_ms
    return None


def _fetch_trusted_fast_timings(
    client: GitHubClient,
    repo: str,
    repo_root: Path,
    head_sha: str,
    pr_by_sha: Mapping[str, dict[str, Any]],
) -> tuple[dict[str, int | None], list[str], list[dict[str, Any]]]:
    fast_ms: dict[str, int | None] = {"macos": None, "windows": None}
    errors: list[str] = []
    evidence: list[dict[str, Any]] = []

    local_tree_sha = git_rev_parse(repo_root, f"{head_sha}^{{tree}}")
    if not local_tree_sha:
        errors.append(f"ci_fast: 无法计算本地 {head_sha[:12]}^{{tree}}")
        return fast_ms, errors, evidence

    candidates: list[tuple[tuple[str, int], dict[str, Any], str]] = []

    # Candidate A: workflow_dispatch runs directly on head_sha
    wd_payload, _ = client.get_json(
        f"/repos/{repo}/actions/workflows/ci.yml/runs?head_sha={head_sha}&event=workflow_dispatch&status=completed&per_page=20"
    )
    if isinstance(wd_payload, dict) and isinstance(wd_payload.get("workflow_runs"), list):
        for run in wd_payload["workflow_runs"]:
            if not isinstance(run, dict):
                continue
            if run.get("head_sha") == head_sha and run.get("conclusion") == "success":
                sort_key = (str(run.get("created_at") or ""), int(run.get("id") or 0))
                candidates.append((sort_key, run, f"workflow_dispatch@{head_sha[:12]}"))

    # Candidate B: pull_request runs for merged PR whose merge_commit_sha == head_sha and tree == local HEAD^{tree}
    head_pr = pr_by_sha.get(head_sha)
    if head_pr is None:
        assoc_pulls = client.get_paginated(f"/repos/{repo}/commits/{head_sha}/pulls?per_page=100")
        matched_head_prs = []
        for item in assoc_pulls:
            if not item.get("merged_at"):
                continue
            base = item.get("base")
            if not isinstance(base, dict) or base.get("ref") != "main":
                continue
            base_repo = base.get("repo")
            full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
            if isinstance(full_name, str) and full_name.lower() != repo.lower():
                continue
            if item.get("merge_commit_sha") == head_sha:
                matched_head_prs.append(item)
        if len(matched_head_prs) == 1:
            head_pr = matched_head_prs[0]

    pr_mismatch_reason: str | None = None
    if head_pr is not None:
        pr_head = head_pr.get("head")
        pr_head_sha = pr_head.get("sha") if isinstance(pr_head, dict) else None
        if isinstance(pr_head_sha, str) and SHA40_RE.match(pr_head_sha):
            commit_obj, _ = client.get_json(f"/repos/{repo}/commits/{pr_head_sha}")
            remote_tree_sha = (
                commit_obj.get("commit", {}).get("tree", {}).get("sha")
                if isinstance(commit_obj, dict)
                else None
            )
            if remote_tree_sha != local_tree_sha:
                pr_mismatch_reason = (
                    f"ci_fast: PR #{head_pr.get('number')} head {pr_head_sha[:12]} tree "
                    f"({remote_tree_sha}) 与本地 HEAD^{{tree}} ({local_tree_sha}) 不等价"
                )
            else:
                pr_runs_payload, _ = client.get_json(
                    f"/repos/{repo}/actions/workflows/ci.yml/runs?head_sha={pr_head_sha}&event=pull_request&status=completed&per_page=20"
                )
                if isinstance(pr_runs_payload, dict) and isinstance(pr_runs_payload.get("workflow_runs"), list):
                    for run in pr_runs_payload["workflow_runs"]:
                        if not isinstance(run, dict):
                            continue
                        if run.get("head_sha") == pr_head_sha and run.get("conclusion") == "success":
                            sort_key = (str(run.get("created_at") or ""), int(run.get("id") or 0))
                            candidates.append(
                                (sort_key, run, f"pull_request#{head_pr.get('number')}@{pr_head_sha[:12]}")
                            )

    if not candidates:
        if pr_mismatch_reason is not None:
            errors.append(pr_mismatch_reason)
        elif not errors:
            errors.append(f"ci_fast: 未找到匹配 {head_sha[:12]}（同树）的成功 CI 运行")
        return fast_ms, errors, evidence

    # Always inspect the newest matching completed green run (never cherry-pick an older faster run)
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, latest_run, source_desc = candidates[0]
    run_id = latest_run.get("id")
    jobs = client.get_paginated(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", items_key="jobs")
    jobs_by_name = {str(j.get("name") or ""): j for j in jobs}

    ci_result_job = jobs_by_name.get("CI Result")
    if (
        ci_result_job is None
        or ci_result_job.get("status") != "completed"
        or ci_result_job.get("conclusion") != "success"
    ):
        errors.append(f"ci_fast: CI Run {run_id} 的 'CI Result' 作业未成功")
        return fast_ms, errors, evidence

    mac_job = jobs_by_name.get("Fast Gate (macos-latest)")
    win_job = jobs_by_name.get("Fast Gate (windows-latest)")
    mac_ms = _extract_step_elapsed_ms(mac_job, "Run fast gate") if mac_job else None
    win_ms = _extract_step_elapsed_ms(win_job, "Run fast gate") if win_job else None

    if mac_ms is None:
        errors.append(f"ci_fast: CI Run {run_id} 缺少成功的 Fast Gate (macos-latest) / 'Run fast gate' 计时")
    if win_ms is None:
        errors.append(f"ci_fast: CI Run {run_id} 缺少成功的 Fast Gate (windows-latest) / 'Run fast gate' 计时")

    fast_ms["macos"] = mac_ms
    fast_ms["windows"] = win_ms
    evidence.append(
        {
            "id": f"ci_run:{run_id}",
            "summary": f"source={source_desc}, tree={local_tree_sha[:12]}, macos_ms={mac_ms}, windows_ms={win_ms}",
        }
    )
    return fast_ms, errors, evidence


def run_check(
    *,
    repo_root: Path = REPO_ROOT,
    repo: str | None = None,
    target_issue: int,
    milestone: str,
    client: GitHubClient | None = None,
    today_utc: dt.date | None = None,
) -> tuple[int, dict[str, Any]]:
    """Hard gate before starting a new business issue. Fail-closed exit 2 on due or unknown."""
    errors: list[str] = []
    evidence: list[dict[str, Any]] = []
    resolved_repo = repo or infer_repo_slug(repo_root)
    resolved_today = today_utc or dt.datetime.now(dt.timezone.utc).date()
    api = client or GitHubClient()

    try:
        parse_milestone(milestone)
    except PolicyError as exc:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            target_issue=target_issue,
            milestone=milestone,
            errors=[f"args: {exc}"],
        )

    if target_issue < 1:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            target_issue=target_issue,
            milestone=milestone,
            errors=[f"args: --target-issue 必须为正整数，收到 {target_issue}"],
        )

    head_sha = git_rev_parse(repo_root, "HEAD")
    if not head_sha:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            target_issue=target_issue,
            milestone=milestone,
            errors=["git: 无法解析本地 HEAD"],
        )

    if not git_is_clean(repo_root):
        errors.append("git: 工作区不干净，请在干净且同步 origin/main 的检出中执行 check")
    if git_is_shallow(repo_root):
        errors.append("git: 当前为浅克隆，无法验证首父链历史（请先 git fetch --unshallow）")

    origin_main_sha = git_rev_parse(repo_root, "origin/main")
    if not origin_main_sha:
        errors.append("git: 缺少 origin/main 引用（请先 git fetch origin main）")
    elif head_sha != origin_main_sha:
        errors.append(
            f"git: HEAD ({head_sha[:12]}) != origin/main ({origin_main_sha[:12]})，请先同步主干"
        )

    policy_text = git_show_text(repo_root, head_sha, POLICY_REL_PATH)
    policy: dict[str, Any] | None = None
    baseline_sha: str | None = None
    if policy_text is None:
        errors.append(f"policy: HEAD ({head_sha[:12]}) 缺少 {POLICY_REL_PATH}")
    else:
        try:
            policy = parse_policy_json(policy_text)
            baseline_sha = policy["lastCheckedSha"]
        except PolicyError as exc:
            errors.append(f"policy: {exc}")

    if errors or policy is None or baseline_sha is None:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            errors=errors,
            evidence=evidence,
        )

    commits = first_parent_commits_between(repo_root, baseline_sha, head_sha)
    if commits is None:
        errors.append(f"git: lastCheckedSha ({baseline_sha[:12]}) 不在 HEAD 首父链上")
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            errors=errors,
            evidence=evidence,
        )

    pr_count: int | None = None
    fast_ms: dict[str, int | None] = {"macos": None, "windows": None}
    try:
        # Verify remote main matches local HEAD
        ref_obj, _ = api.get_json(f"/repos/{resolved_repo}/git/ref/heads/main")
        remote_main_sha = ref_obj.get("object", {}).get("sha") if isinstance(ref_obj, dict) else None
        if remote_main_sha != head_sha:
            errors.append(
                f"git: 本地 HEAD ({head_sha[:12]}) != 远端 main ({str(remote_main_sha)[:12]})，请先 git fetch origin main"
            )
        else:
            evidence.append({"id": "remote_main", "summary": f"HEAD == origin/main == remote main ({head_sha[:12]})"})

        # Verify target issue is OPEN and not a PR
        verify_issue_open(api, resolved_repo, target_issue)
        evidence.append({"id": f"target_issue:{target_issue}", "summary": f"{resolved_repo}#{target_issue} OPEN"})

        # Count verified merged PRs on main first-parent chain
        pr_count, pr_by_sha, pr_errors, pr_ev = _count_verified_prs(api, resolved_repo, commits)
        errors.extend(pr_errors)
        evidence.extend(pr_ev)

        # Fetch trusted dual-platform Fast Gate timings
        fast_ms, fast_errors, fast_ev = _fetch_trusted_fast_timings(
            api, resolved_repo, repo_root, head_sha, pr_by_sha
        )
        errors.extend(fast_errors)
        evidence.extend(fast_ev)
    except (GitHubApiError, PolicyError) as exc:
        errors.append(f"evidence: {exc}")

    # Re-verify HEAD did not drift during check
    head_after = git_rev_parse(repo_root, "HEAD")
    if head_after != head_sha:
        errors.append(f"git: 检查期间 HEAD 发生漂移（{head_sha[:12]} -> {str(head_after)[:12]}）")

    # Unknown always takes precedence over waiver
    if errors or pr_count is None or fast_ms["macos"] is None or fast_ms["windows"] is None:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            errors=errors,
            evidence=evidence,
        )

    triggers = evaluate_hard_triggers(
        policy,
        pr_count=pr_count,
        milestone=milestone,
        fast_ms=fast_ms,
    )
    if not triggers:
        return 0, _make_result_payload(
            mode="check",
            status="pass",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            triggers=[],
            errors=[],
            evidence=evidence,
        )

    try:
        target_comments = api.get_paginated(
            f"/repos/{resolved_repo}/issues/{target_issue}/comments?per_page=100",
            max_pages=20,
        )
    except GitHubApiError as exc:
        return 2, _make_result_payload(
            mode="check",
            status="unknown",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            triggers=triggers,
            errors=[f"evidence: 无法完整读取 #{target_issue} 评论（分页超限或 API 错误）: {exc}"],
            evidence=evidence,
        )

    comment_candidate = _find_latest_comment_waiver_candidate(
        target_comments,
        repo=resolved_repo,
        issue_number=target_issue,
    )
    if comment_candidate is not None:
        terminal_signal = _find_terminal_signal(target_comments, repo=resolved_repo, issue_number=target_issue)
        try:
            waiver_cid, waiver_ev = _verify_comment_waiver_candidate(
                comment_candidate,
                target_issue=target_issue,
                milestone=milestone,
                required_triggers=triggers,
                today_utc=resolved_today,
                terminal_signal=terminal_signal,
            )
        except PolicyError as exc:
            return 2, _make_result_payload(
                mode="check",
                status="due",
                head_sha=head_sha,
                target_issue=target_issue,
                milestone=milestone,
                baseline_sha=baseline_sha,
                pr_count=pr_count,
                fast_ms=fast_ms,
                triggers=triggers,
                errors=[f"评论 waiver 无效或已失效: {exc}"],
                evidence=evidence,
            )

        for item in waiver_ev:
            evidence.append({"id": "waiver", "summary": item})
        return 0, _make_result_payload(
            mode="check",
            status="waived",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            triggers=triggers,
            errors=[],
            waiver_comment_id=waiver_cid,
            evidence=evidence,
        )

    waiver = policy.get("waiver")
    if waiver is None:
        return 2, _make_result_payload(
            mode="check",
            status="due",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            triggers=triggers,
            errors=[
                f"health-check due: 命中硬信号 ({', '.join(triggers)}) 且无书面 waiver；"
                "请先完成独立工程体检刷新基线，或由仓库所有者在目标 Issue 发布书面豁免评论"
            ],
            evidence=evidence,
        )

    try:
        waiver_ev = verify_waiver_live(
            api,
            resolved_repo,
            waiver,
            today_utc=resolved_today,
            target_issue=target_issue,
            milestone=milestone,
            required_triggers=triggers,
            target_comments=target_comments,
        )
    except (PolicyError, GitHubApiError) as exc:
        return 2, _make_result_payload(
            mode="check",
            status="due",
            head_sha=head_sha,
            target_issue=target_issue,
            milestone=milestone,
            baseline_sha=baseline_sha,
            pr_count=pr_count,
            fast_ms=fast_ms,
            triggers=triggers,
            errors=[f"waiver 无效或已失效: {exc}"],
            evidence=evidence,
        )

    for item in waiver_ev:
        evidence.append({"id": "waiver", "summary": item})
    return 0, _make_result_payload(
        mode="check",
        status="waived",
        head_sha=head_sha,
        target_issue=target_issue,
        milestone=milestone,
        baseline_sha=baseline_sha,
        pr_count=pr_count,
        fast_ms=fast_ms,
        triggers=triggers,
        errors=[],
        waiver_comment_id=waiver["rulingCommentId"],
        evidence=evidence,
    )


def _is_waiver_only_policy_edit(
    touched_protected: list[str],
    base_policy: dict[str, Any],
    cand_policy: dict[str, Any],
) -> bool:
    if touched_protected != [POLICY_REL_PATH]:
        return False
    base_without_waiver = {k: v for k, v in base_policy.items() if k != "waiver"}
    cand_without_waiver = {k: v for k, v in cand_policy.items() if k != "waiver"}
    return base_without_waiver == cand_without_waiver and base_policy["waiver"] != cand_policy["waiver"]


def _waiver_already_dead(
    client: GitHubClient,
    repo: str,
    waiver: dict[str, Any],
    *,
    today_utc: dt.date,
) -> bool:
    expires_at = parse_iso_date(waiver["expiresAt"], field_name="waiver.expiresAt")
    if today_utc > expires_at:
        return True
    try:
        verify_issue_open(client, repo, waiver["targetIssue"])
    except PolicyError:
        return True
    comments = client.get_paginated(
        f"/repos/{repo}/issues/{waiver['targetIssue']}/comments?per_page=100",
        max_pages=20,
    )
    return _find_terminal_signal(comments, repo=repo, issue_number=waiver["targetIssue"]) is not None


def verify_policy(
    *,
    repo_root: Path = REPO_ROOT,
    repo: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    event: str = "pull_request",
    client: GitHubClient | None = None,
    today_utc: dt.date | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify protected health policy & gate files (trusted-base CI check)."""
    resolved_repo = repo or infer_repo_slug(repo_root)
    resolved_head = head_sha or git_rev_parse(repo_root, "HEAD")
    resolved_today = today_utc or dt.datetime.now(dt.timezone.utc).date()
    errors: list[str] = []
    evidence: list[dict[str, Any]] = []

    if not resolved_head:
        return 2, _make_result_payload(
            mode="verify-policy",
            status="fail",
            errors=["git: 无法解析 --head-sha / HEAD"],
        )

    # All 3 protected files must exist and be non-empty at head_sha
    for rel in PROTECTED_FILES:
        blob = git_show_text(repo_root, resolved_head, rel)
        if blob is None or not blob.strip():
            errors.append(f"protected: HEAD ({resolved_head[:12]}) 缺少或清空受保护文件 {rel}")

    cand_raw = git_show_text(repo_root, resolved_head, POLICY_REL_PATH)
    cand_policy: dict[str, Any] | None = None
    baseline_sha: str | None = None
    if cand_raw is not None:
        try:
            cand_policy = parse_policy_json(cand_raw)
            baseline_sha = cand_policy["lastCheckedSha"]
        except PolicyError as exc:
            errors.append(f"schema: {exc}")

    if cand_policy is not None and baseline_sha is not None:
        ancestry_tip = base_sha if (base_sha and event != "workflow_dispatch") else resolved_head
        if first_parent_distance(repo_root, baseline_sha, ancestry_tip) is None:
            errors.append(
                f"ancestry: lastCheckedSha ({baseline_sha[:12]}) 不在基线首父链 ({ancestry_tip[:12]}) 上"
            )
        else:
            evidence.append(
                {
                    "id": "static_policy",
                    "summary": f"schema OK, lastCheckedSha={baseline_sha[:12]} on first-parent chain",
                }
            )

    if errors or cand_policy is None:
        return 2, _make_result_payload(
            mode="verify-policy",
            status="fail",
            head_sha=resolved_head,
            baseline_sha=baseline_sha,
            errors=errors,
            evidence=evidence,
        )

    # workflow_dispatch or no base_sha: static validation + first-parent ancestry only (zero network)
    if event == "workflow_dispatch" or not base_sha:
        evidence.append({"id": "mode", "summary": f"event={event}: 仅执行静态 Schema 与首父链核验"})
        return 0, _make_result_payload(
            mode="verify-policy",
            status="pass",
            head_sha=resolved_head,
            baseline_sha=baseline_sha,
            evidence=evidence,
        )

    try:
        changed_files = git_diff_changed_files(repo_root, base_sha, resolved_head)
    except RuntimeError as exc:
        return 2, _make_result_payload(
            mode="verify-policy",
            status="fail",
            head_sha=resolved_head,
            baseline_sha=baseline_sha,
            errors=[str(exc)],
            evidence=evidence,
        )

    touched_protected = [path for path in PROTECTED_FILES if path in changed_files]
    if not touched_protected:
        # Soft-in-flight zero-block: ordinary PRs do not trigger network calls or due-blocking
        evidence.append({"id": "soft_in_flight", "summary": "未修改受保护文件，静态校验通过（零网络）"})
        return 0, _make_result_payload(
            mode="verify-policy",
            status="pass",
            head_sha=resolved_head,
            baseline_sha=baseline_sha,
            evidence=evidence,
        )

    evidence.append({"id": "touched_protected", "summary": ", ".join(touched_protected)})
    api = client or GitHubClient()
    base_raw = git_show_text(repo_root, base_sha, POLICY_REL_PATH)
    base_policy: dict[str, Any] | None = None
    if base_raw is not None:
        try:
            base_policy = parse_policy_json(base_raw)
        except PolicyError as exc:
            errors.append(f"base_policy: 基线策略无法解析: {exc}")
            return 2, _make_result_payload(
                mode="verify-policy",
                status="fail",
                head_sha=resolved_head,
                baseline_sha=baseline_sha,
                errors=errors,
                evidence=evidence,
            )

    try:
        if base_policy is None:
            # First introduction PR: verify rulingCommentId on OPEN lastCheckedIssue
            ruling_meta, _ = verify_ruling_comment(
                api,
                resolved_repo,
                cand_policy["lastCheckedIssue"],
                cand_policy["rulingCommentId"],
            )
            verify_issue_open(api, resolved_repo, cand_policy["lastCheckedIssue"])
            evidence.append(
                {
                    "id": "initial_ruling",
                    "summary": (
                        f"首次建档核验通过: issue=#{cand_policy['lastCheckedIssue']}(OPEN), "
                        f"comment={cand_policy['rulingCommentId']}, kind={ruling_meta.get('kind')}"
                    ),
                }
            )
            if cand_policy["waiver"] is not None:
                for item in verify_waiver_live(
                    api,
                    resolved_repo,
                    cand_policy["waiver"],
                    today_utc=resolved_today,
                    require_ruling_issue_open=True,
                ):
                    evidence.append({"id": "waiver", "summary": item})
        elif _is_waiver_only_policy_edit(touched_protected, base_policy, cand_policy):
            if cand_policy["waiver"] is not None:
                for item in verify_waiver_live(
                    api,
                    resolved_repo,
                    cand_policy["waiver"],
                    today_utc=resolved_today,
                    require_ruling_issue_open=True,
                ):
                    evidence.append({"id": "waiver_edit", "summary": item})
            else:
                assert base_policy["waiver"] is not None
                if _waiver_already_dead(api, resolved_repo, base_policy["waiver"], today_utc=resolved_today):
                    evidence.append({"id": "waiver_clear", "summary": "清理已失效/已完结旧 waiver 放行"})
                else:
                    verify_ruling_comment(
                        api,
                        resolved_repo,
                        cand_policy["lastCheckedIssue"],
                        cand_policy["rulingCommentId"],
                    )
                    verify_issue_open(api, resolved_repo, cand_policy["lastCheckedIssue"])
                    evidence.append({"id": "waiver_clear", "summary": "持有效 OPEN 裁决清理 waiver 放行"})
        else:
            # Non-waiver policy update or protected code/standard update
            if cand_policy["lastCheckedSha"] != base_policy["lastCheckedSha"]:
                step_dist = first_parent_distance(
                    repo_root,
                    base_policy["lastCheckedSha"],
                    cand_policy["lastCheckedSha"],
                )
                if step_dist is None or step_dist <= 0:
                    raise PolicyError(
                        f"lastCheckedSha 必须沿首父链严格前移（base={base_policy['lastCheckedSha'][:12]} "
                        f"-> head={cand_policy['lastCheckedSha'][:12]}）"
                    )
                evidence.append(
                    {
                        "id": "sha_advance",
                        "summary": f"{base_policy['lastCheckedSha'][:12]} -> {cand_policy['lastCheckedSha'][:12]} (+{step_dist})",
                    }
                )

            if parse_milestone(cand_policy["lastCheckedMilestone"]) < parse_milestone(base_policy["lastCheckedMilestone"]):
                raise PolicyError(
                    f"lastCheckedMilestone 不可倒退（{base_policy['lastCheckedMilestone']} -> "
                    f"{cand_policy['lastCheckedMilestone']}）"
                )

            ruling_meta, ruling_body = verify_ruling_comment(
                api,
                resolved_repo,
                cand_policy["lastCheckedIssue"],
                cand_policy["rulingCommentId"],
            )
            verify_issue_open(api, resolved_repo, cand_policy["lastCheckedIssue"])
            _check_threshold_monotonicity(base_policy, cand_policy, ruling_meta, ruling_body)
            evidence.append(
                {
                    "id": "ruling_verified",
                    "summary": (
                        f"issue=#{cand_policy['lastCheckedIssue']}(OPEN), "
                        f"comment={cand_policy['rulingCommentId']}"
                    ),
                }
            )

            if cand_policy["waiver"] != base_policy["waiver"] and cand_policy["waiver"] is not None:
                for item in verify_waiver_live(
                    api,
                    resolved_repo,
                    cand_policy["waiver"],
                    today_utc=resolved_today,
                    require_ruling_issue_open=True,
                ):
                    evidence.append({"id": "waiver", "summary": item})
    except (PolicyError, GitHubApiError) as exc:
        errors.append(str(exc))
        return 2, _make_result_payload(
            mode="verify-policy",
            status="fail",
            head_sha=resolved_head,
            baseline_sha=baseline_sha,
            errors=errors,
            evidence=evidence,
        )

    return 0, _make_result_payload(
        mode="verify-policy",
        status="pass",
        head_sha=resolved_head,
        baseline_sha=baseline_sha,
        evidence=evidence,
    )


def _format_human_result(payload: dict[str, Any]) -> str:
    mode = payload["mode"]
    status = payload["status"]
    lines = [f"[health-gate:{mode}] status={status}"]
    if payload["baselineSha"]:
        lines.append(f"  baselineSha={payload['baselineSha'][:12]} headSha={str(payload['headSha'] or '')[:12]}")
    if payload["prCount"] is not None:
        lines.append(f"  prCount={payload['prCount']} fastMs={payload['fastMs']}")
    if payload["triggers"]:
        lines.append(f"  triggers={', '.join(payload['triggers'])}")
    if payload["waiverCommentId"]:
        lines.append(f"  waiverCommentId={payload['waiverCommentId']}")
    for ev in payload["evidence"]:
        lines.append(f"  evidence[{ev.get('id')}]: {ev.get('summary')}")
    for err in payload["errors"]:
        lines.append(f"  ERROR: {err}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gate/health_gate.py",
        description="Engineering health-check gate (Soft-in-Flight, Hard-at-Gate)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_obs = sub.add_parser("observe", help="Pure offline observation (always exits 0)")
    p_obs.add_argument("--repo-root", type=Path, default=None, help="Override repository root directory")
    p_obs.add_argument("--fast-seconds", type=float, default=None, help="Measured local fast-gate duration in seconds")
    p_obs.add_argument(
        "--platform",
        choices=("macos", "windows", "other"),
        default=None,
        help="Optional platform override for deterministic testing",
    )
    p_obs.add_argument("--json", action="store_true", dest="as_json", help="Emit single JSON object")

    p_chk = sub.add_parser("check", help="Hard gate before starting a new business issue")
    p_chk.add_argument("--repo-root", type=Path, default=None, help="Override repository root directory")
    p_chk.add_argument("--target-issue", type=int, required=True, help="Target open GitHub issue number")
    p_chk.add_argument("--milestone", type=str, required=True, help="Target milestone (e.g. v4.0, v4.1)")
    p_chk.add_argument("--repo", type=str, default=None, help="GitHub repository slug (OWNER/REPO)")
    p_chk.add_argument("--json", action="store_true", dest="as_json", help="Emit single JSON object")

    p_ver = sub.add_parser("verify-policy", help="Verify protected policy and health-gate files")
    p_ver.add_argument("--repo-root", type=Path, default=None, help="Override repository root directory")
    p_ver.add_argument("--repo", type=str, default=None, help="GitHub repository slug (OWNER/REPO)")
    p_ver.add_argument("--base-sha", type=str, default=None, help="Base commit SHA for PR diff")
    p_ver.add_argument("--head-sha", type=str, default=None, help="Head commit SHA to validate")
    p_ver.add_argument(
        "--event",
        choices=("pull_request", "workflow_dispatch", "local"),
        default="pull_request",
        help="Triggering event mode",
    )
    p_ver.add_argument("--json", action="store_true", dest="as_json", help="Emit single JSON object")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    repo_root: Path | None = None,
    client_factory: Callable[[], GitHubClient] | None = None,
) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    effective_root = Path(args.repo_root).resolve() if args.repo_root is not None else (repo_root or _default_repo_root())

    if args.command == "observe":
        rc, payload, line = observe_health(
            repo_root=effective_root,
            fast_seconds=args.fast_seconds,
            platform_override=args.platform,
        )
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(line)
        return rc

    client = client_factory() if client_factory is not None else None

    if args.command == "check":
        rc, payload = run_check(
            repo_root=effective_root,
            repo=args.repo,
            target_issue=args.target_issue,
            milestone=args.milestone,
            client=client,
        )
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(_format_human_result(payload))
        return rc

    if args.command == "verify-policy":
        rc, payload = verify_policy(
            repo_root=effective_root,
            repo=args.repo,
            base_sha=args.base_sha,
            head_sha=args.head_sha,
            event=args.event,
            client=client,
        )
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(_format_human_result(payload))
        return rc

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
