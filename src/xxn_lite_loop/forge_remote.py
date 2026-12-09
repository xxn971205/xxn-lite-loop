"""Git remote coordinates for runtime and repository onboarding."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

RealForgeKind = Literal["github", "gitlab"]

_SCP_REMOTE_RE = re.compile(r"^(?P<host>[^:/\s]+):(?P<path>.+)$")


@dataclass(frozen=True)
class RemoteRepoInfo:
    """Repository coordinates inferred from a git remote URL."""

    forge: RealForgeKind | None
    host: str
    scheme: str
    repo: str | None


def _infer_forge_from_host(host: str) -> RealForgeKind | None:
    low = host.strip().lower().split(":", 1)[0]
    if not low:
        return None
    if low == "github.com" or low.endswith(".ghe.com") or "github" in low:
        return "github"
    if low == "gitlab.com" or "gitlab" in low:
        return "gitlab"
    return None


def parse_git_remote_url(raw_url: str, *, require_repo: bool = True) -> RemoteRepoInfo | None:
    """Parse HTTPS/HTTP/SSH/SCP git remote URL into `(forge, host, scheme, repo_slug)`."""
    text = raw_url.strip()
    if not text:
        return None

    host = ""
    scheme = "https"
    raw_path = ""
    if "://" in text:
        parsed = urlparse(text)
        if not parsed.hostname:
            return None
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https", "ssh"}:
            return None
        host = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{parsed.port}"
        if scheme == "ssh":
            scheme = "https"
        raw_path = parsed.path
    else:
        match = _SCP_REMOTE_RE.match(text.rsplit("@", 1)[-1])
        if not match:
            return None
        host = match.group("host").strip()
        raw_path = match.group("path").strip()

    repo = raw_path.strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    repo = repo.strip("/")
    if "/" not in repo:
        if require_repo:
            return None
        repo = None

    forge = _infer_forge_from_host(host)
    return RemoteRepoInfo(forge=forge, host=host, scheme=scheme, repo=repo)
