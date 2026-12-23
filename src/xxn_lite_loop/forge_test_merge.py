from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .baseline_probe import _clean_git_env
from .forge import (
    ForgeAuthError, ForgeConflictError, ForgeError, ForgeNetworkError, TestMerge, validate_test_merge,
)
from .forge_http import CliHttpClient, redact_secrets, validate_repo_slug


class TestMergeConflict(ForgeConflictError):
    def __init__(self, files: list[str]) -> None:
        super().__init__("测试分支预合入冲突")
        self.files = files


class PushUnverified(ForgeError):
    """Push succeeded, but the remote ancestry could not be confirmed."""


def _identity_field(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.isprintable() else ""


def _resolve_git_identity(local_path: str | None, client: CliHttpClient | None = None) -> tuple[str, str]:
    keys = {"PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMROOT", "XDG_CONFIG_HOME",
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env["GIT_TERMINAL_PROMPT"] = "0"
    command = (["git", "-C", local_path, "config"] if local_path and Path(local_path).is_dir()
               else ["git", "config", "--global", "--includes"])

    def config(key: str) -> str:
        try:
            result = subprocess.run([*command, "--null", "--get-all", key], env=env,
                                    capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if not result.returncode:
            for raw in reversed(result.stdout.split(b"\0")):
                if value := _identity_field(raw.decode("utf-8", errors="replace")):
                    return value
        return ""

    name, email = config("user.name"), config("user.email")
    if client is not None and not (name and email):
        try:
            profile = client.get_json("user")
        except Exception:
            profile = None
        if isinstance(profile, dict):
            for field in ("name", "username", "login"):
                name = name or _identity_field(profile.get(field))
            email = email or _identity_field(profile.get("email"))
    return name or "Loop", email or "loop@localhost"


def _extract_push_error_detail(stdout: bytes, stderr: bytes, *, extra_secrets: tuple[str, ...] = ()) -> str:
    errors = stderr.decode("utf-8", errors="replace").splitlines()
    rejected = [line for line in stdout.decode("utf-8", errors="replace").splitlines()
                if "[remote rejected]" in line]
    remote = [line for line in errors if line.startswith("remote:") and line[7:].strip()]
    if rejected and remote:
        lines = sorted(remote, key=lambda line: not re.search(r"error|fatal|reject|denied|declined|拒绝", line, re.I))
    else:
        lines = rejected + errors
    detail = redact_secrets("\n".join(lines), extra_secrets=extra_secrets)
    detail = re.sub(r"(://)[^/\s]+@", r"\1[REDACTED]@", detail)
    detail = " ".join(detail.split())
    if rejected and remote and len(detail) > 300:
        return detail[:180] + " … " + detail[-117:]
    return detail[:300]


def prepare_remote_merge(
    client: CliHttpClient, repos: Mapping[str, Mapping[str, Any]],
    verify_owner: Callable[[], tuple[str, str | None]], repo: str, *,
    source_branch: str, test_branch: str, expected_source_sha: str,
) -> TestMerge:
    validate_repo_slug(client.platform, repo)
    if repo not in repos:
        raise ForgeAuthError(f"测试合入仓库 {repo} 未登记")
    owner, token = verify_owner()
    if not token:
        raise ForgeAuthError("无法取得已核验账号的 Git 凭据")
    remote = f"{client.scheme}://{client.host}/{repo}.git"
    user = "oauth2" if client.platform == "gitlab" else owner
    auth = base64.b64encode(f"{user}:{token}".encode()).decode("ascii")
    local_path = repos[repo].get("local_path")
    return prepare_git_merge(
        remote, source_branch=source_branch, test_branch=test_branch, expected_source_sha=expected_source_sha,
        local_path=local_path, auth=auth, identity=_resolve_git_identity(local_path, client),
    )


def _merge_env(remote: str, auth: str) -> dict[str, str]:
    safe_keys = {"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ATTR_NOSYSTEM"}
    env = {k: v for k, v in _clean_git_env().items() if k in safe_keys or not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if auth:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.{remote}.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}")
    return env


@contextmanager
def prepare_git_merge(
    remote: str, *, source_branch: str, test_branch: str, expected_source_sha: str,
    local_path: str | None = None, auth: str = "", identity: tuple[str, str] | None = None,
) -> Iterator[Callable[[], str | None]]:
    validate_test_merge(source_branch, test_branch, expected_source_sha)
    source = expected_source_sha
    target_ref = f"refs/heads/{test_branch}"
    name, email = identity or _resolve_git_identity(local_path)
    env = _merge_env(remote, auth)
    with tempfile.TemporaryDirectory(prefix="loop-test-") as tmp:
        root = Path(tmp)
        work = root / "checkout"
        command = ["git", "-c", f"core.hooksPath={root / 'no-hooks'}", "-c", f"user.name={name}",
                   "-c", f"user.email={email}", "-c", "http.followRedirects=false"]

        def git(*args: str, allow_failure: bool = False) -> subprocess.CompletedProcess[bytes]:
            try:
                result = subprocess.run([*command, *args], cwd=root if args[0] == "clone" else work,
                                        env=env, capture_output=True, timeout=180)
            except subprocess.TimeoutExpired as exc:
                raise ForgeNetworkError(f"git {args[0]} 超时") from exc
            if result.returncode and not allow_failure:
                if b"Remote branch" in result.stderr or b"couldn't find remote ref" in result.stderr:
                    raise ForgeConflictError(f"远端缺少 {source_branch} 或 {test_branch}")
                if args[0] in {"clone", "fetch"}:
                    raise ForgeNetworkError(f"git {args[0]} 读取远端失败，请检查连接和仓库权限")
                raise ForgeError(f"git {args[0]} 失败（rc={result.returncode}）")
            return result

        def rev(ref: str) -> str:
            return git("rev-parse", "--verify", ref).stdout.strip().decode("ascii")

        def contains(tip: str) -> bool:
            result = git("merge-base", "--is-ancestor", source, tip, allow_failure=True)
            if result.returncode not in (0, 1):
                raise ForgeError("无法核验测试分支祖先")
            return result.returncode == 0

        def prepare(target: str) -> str | None:
            git("fetch", "--no-tags", "origin", f"refs/heads/{source_branch}")
            if rev("FETCH_HEAD") != source:
                raise ForgeConflictError("需求基线已变更，请重新核验")
            if contains(target):
                return None
            git("checkout", "--detach", target)
            if git("merge", "--no-ff", "--no-commit", source, allow_failure=True).returncode:
                paths = git("diff", "--name-only", "--diff-filter=U", "-z").stdout
                if paths:
                    raise TestMergeConflict([p.decode("utf-8", errors="surrogateescape") for p in paths.split(b"\0") if p])
                raise ForgeConflictError("测试分支无法预合入，请检查共同祖先和仓库状态")
            git("commit", "--no-verify", "-m", f"Merge {source_branch} into {test_branch}")
            sha, *parents = git("rev-list", "--parents", "-1", "HEAD").stdout.decode("ascii").split()
            if parents != [target, source]:
                raise ForgeConflictError("测试合入提交双亲校验失败")
            return sha

        reference = ["--reference-if-able", local_path] if local_path else []
        git("clone", "--no-local", "--no-tags", "--no-checkout", "--single-branch", "--branch", test_branch,
            "--template=", *reference, "--", remote, str(work))
        initial = prepare(rev(f"refs/remotes/origin/{test_branch}"))

        def push() -> str | None:
            candidate = initial
            retries = 2
            while candidate:
                result = git("push", "--porcelain", "origin", f"{candidate}:{target_ref}", allow_failure=True)
                if not result.returncode:
                    try:
                        git("fetch", "--no-tags", "origin", target_ref)
                        if contains(rev("FETCH_HEAD")):
                            return candidate
                    except (ForgeError, OSError) as exc:
                        raise PushUnverified("测试分支已推送，远端回读失败") from exc
                    raise PushUnverified("已推送但远端测试分支未包含需求基线")
                rejected = b"[remote rejected]" in result.stdout
                lock_race = b"cannot lock ref" in result.stderr and (
                    not rejected or b"[remote rejected] (failed to update ref)" in result.stdout
                )
                if not lock_race and (rejected or b"[rejected]" not in result.stdout):
                    try:
                        token = base64.b64decode(auth, validate=True).decode().partition(":")[2]
                    except ValueError:
                        token = ""
                    detail = _extract_push_error_detail(result.stdout, result.stderr, extra_secrets=(auth, token))
                    if rejected:
                        raise ForgeConflictError(f"测试分支推送被远端拒绝：{detail}")
                    raise ForgeNetworkError("测试分支推送失败" + (f"：{detail}" if detail else "，请检查连接和权限"))
                if not retries:
                    raise ForgeNetworkError("测试分支持续并发更新，请重试")
                git("fetch", "--no-tags", "origin", target_ref)
                retries -= 1
                candidate = prepare(rev("FETCH_HEAD"))
            return None

        yield push
