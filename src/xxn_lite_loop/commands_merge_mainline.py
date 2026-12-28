"""Controlled mainline merge command (`loop merge --mainline`) with 3-state pending recovery (PR 3B)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import ParseResult, urlparse

from .config_layers import resolve_ci_pending_grace_seconds_for_issue
from .config_schema import CONFIG_LOCATION_HINT, resolve_repo_bool_flag, validate_repos_config_flags
from .engine import (
    _host_running_briefs_for_issue,
    _unresolved_reconcile_bell,
    all_unstopped_briefs,
    collect_merge_evidence_errors,
    design_reconfirm_needed,
    is_mainline_unit,
    is_merge_unit,
    is_unit_done,
    latest_valid_mainline_confirm,
)
from .engine.policies import validate_live_mainline_targets_match
from .forge import (
    ALLOW_NO_CI_DETAIL_MARKER,
    CI_PENDING_REASON,
    ForgeConflictError,
    ForgeError,
    ForgeNetworkError,
    ForgeNotFoundError,
    ForgeRateLimitError,
    HostSessionSnapshot,
    extract_pr_repo,
    find_pr_auto_close_match,
    pr_identity,
)
from .forge_http import PlatformKind, _normalize_github_cli_host, redact_secrets, validate_repo_slug
from .forge_merge import (
    classify_mainline_pr_merge_state,
    format_merge_method_config_guidance,
    _resolve_target_platform,
    lookup_repo_config,
    resolve_merge_method_policy,
)
from .forge_remote import _infer_forge_from_host
from .pr_hydration import (
    _parse_iso_with_precision,
    resolve_expected_base_branch,
)
from .reconcile import reconcile_issue
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks
from .schema import ValidationError, is_fix_batch_unit, is_valid_mainline_targets
from .wakeup import build_wakeup_signals
from .write_log import WriteLogStore
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_management_ctx,
    _resolve_pending_store,
    _resolve_witness_store,
    _resolve_write_log,
    _try_nonfatal_sync,
    hydrate_and_fold_issue,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
)

__all__ = ["cmd_merge_mainline", "normalize_mainline_pr_arg"]

_FULL_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BARE_PR_NUM_RE = re.compile(r"^([#!])?([1-9][0-9]*)$", re.ASCII)
_QUALIFIED_PR_REF_RE = re.compile(r"^([^#!]+)([#!])([1-9][0-9]*)$", re.ASCII)
_URL_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:", re.ASCII)
_GITHUB_PR_URL_PATH_RE = re.compile(r"^/([^/]+/[^/]+)/pull/([1-9][0-9]*)/?$", re.ASCII)
_GITLAB_MR_URL_PATH_RE = re.compile(r"^/(.+?)(?:/-)?/merge_requests/([1-9][0-9]*)/?$", re.ASCII)
_FAKE_OFFLINE_GITHUB_HOSTS = frozenset({"github.com", "fake.git"})
_FAKE_OFFLINE_GITLAB_HOSTS = frozenset({"gitlab.com", "fake.git"})
_VALID_TOP_FORGES = frozenset({"auto", "fake", "github", "gitlab"})
_VALID_REPO_FORGES = frozenset({"github", "gitlab"})
_VALID_HTTP_SCHEMES = frozenset({"http", "https"})
_BARE_USERINFO_RE = re.compile(r"[^/\s:@]+:[^/\s@]*@")
_PLATFORM_TOKEN_LOOSE_RE = re.compile(
    r"(?i)(?:gh[pousr]_[A-Za-z0-9_]{4,}|github_pat_[A-Za-z0-9_]{4,}|(?:glpat|gloas|glrt|gldt|glptt|glcbt)-[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]+)*)"
)


def _safe_pr_display(raw_pr: str) -> str:
    redacted = _PLATFORM_TOKEN_LOOSE_RE.sub("[REDACTED]", raw_pr)
    redacted = redact_secrets(redacted)
    return _BARE_USERINFO_RE.sub("[REDACTED]@", redacted)


def _safe_urlparse(raw: str, *, error_msg: str) -> ParseResult:
    try:
        return urlparse(raw)
    except ValueError:
        raise ValidationError(error_msg) from None


def _extract_strict_host_port(
    parsed: ParseResult,
    *,
    prefix: str,
    detail_suffix: str = "",
) -> tuple[str, int | None]:
    if not parsed.netloc or not parsed.hostname or parsed.netloc.endswith(":"):
        raise ValidationError(f"{prefix} 主机或端口格式非法{detail_suffix}")
    try:
        port = parsed.port
    except ValueError:
        raise ValidationError(f"{prefix} 端口格式非法{detail_suffix}") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError(f"{prefix} 端口超出合法范围（须为 1..65535）{detail_suffix}")
    return parsed.hostname, port


def _validate_http_scheme(raw_scheme: Any, *, field_desc: str, default: str = "https") -> str:
    if raw_scheme is None:
        return default
    if not isinstance(raw_scheme, str):
        raise ValidationError(f"{field_desc} 必须为 'http' 或 'https'，收到 {raw_scheme!r}")
    scheme = raw_scheme.strip().lower()
    if not scheme:
        return default
    if scheme not in _VALID_HTTP_SCHEMES:
        raise ValidationError(f"{field_desc} 非法：{raw_scheme!r}（仅允许 'http' 或 'https'）")
    return scheme


def _format_host_port(scheme: str, hostname: str, port: int | None) -> str:
    host = hostname.lower()
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    rendered = f"[{host}]" if ":" in host else host
    return f"{rendered}:{port}" if port is not None else rendered


def _parse_strict_host_origin(
    raw_host: Any,
    *,
    default_scheme: str = "https",
    platform: PlatformKind | None = None,
    field_desc: str = "host",
) -> tuple[str, str]:
    """Strictly parse a configured host/origin into normalized `(scheme, host_port)` (fail-closed)."""
    scheme_hint = _validate_http_scheme(default_scheme, field_desc=f"{field_desc}.scheme")
    if not isinstance(raw_host, str):
        raise ValidationError(f"{field_desc} 必须为非空主机字符串，收到 {raw_host!r}")
    text = raw_host.strip()
    if not text:
        raise ValidationError(f"{field_desc} 不能为空")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValidationError(f"{field_desc} 包含非法空白或控制字符")
    if "@" in text:
        raise ValidationError(f"{field_desc} 不允许携带凭据或 '@' 字符")
    if "\\" in text or any(ch in text for ch in ("?", "#", ";")):
        raise ValidationError(f"{field_desc} 包含非法字符（不允许反斜杠、查询串、锚点或参数）")

    if "://" in text:
        parsed = _safe_urlparse(text, error_msg=f"{field_desc} 主机或协议格式非法")
        scheme = (parsed.scheme or "").lower()
        if scheme not in _VALID_HTTP_SCHEMES or text[: len(scheme) + 3].lower() != f"{scheme}://":
            raise ValidationError(f"{field_desc} 仅支持 http/https 协议")
    else:
        stripped = text[:-1] if text.endswith("/") else text
        if "/" in stripped:
            raise ValidationError(f"{field_desc} 不允许包含路径段：{_safe_pr_display(text)!r}")
        if not stripped.startswith("[") and _URL_SCHEME_PREFIX_RE.match(stripped):
            maybe_prefix, rest = stripped.split(":", 1)
            prefix_low = maybe_prefix.lower()
            if prefix_low in _VALID_HTTP_SCHEMES or (
                prefix_low in {"ftp", "ssh", "file", "git", "javascript"} and not rest.isdigit()
            ):
                raise ValidationError(f"{field_desc} 协议格式非法")
        parsed = _safe_urlparse(f"{scheme_hint}://{stripped}", error_msg=f"{field_desc} 主机或协议格式非法")
        scheme = scheme_hint

    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(f"{field_desc} 不允许携带凭据")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValidationError(f"{field_desc} 不允许包含路径、查询串或锚点：{_safe_pr_display(text)!r}")
    hostname, port = _extract_strict_host_port(
        parsed,
        prefix=field_desc,
        detail_suffix=f"：{_safe_pr_display(text)!r}",
    )
    if platform == "github":
        hostname = _normalize_github_cli_host(hostname)
    return scheme, _format_host_port(scheme, hostname, port)


def _validate_configured_forges(
    config: Mapping[str, Any],
    repo_cfg: Mapping[str, Any],
    target_repo: str,
) -> tuple[str, str]:
    raw_top_forge = config.get("forge")
    if raw_top_forge is not None:
        if not isinstance(raw_top_forge, str):
            raise ValidationError(f"配置字段 forge 非法：{raw_top_forge!r}")
        top_forge = raw_top_forge.strip().lower()
        if top_forge and top_forge not in _VALID_TOP_FORGES:
            raise ValidationError(f"配置字段 forge 非法：{raw_top_forge!r}（仅允许 auto / fake / github / gitlab）")
    else:
        top_forge = ""

    raw_repo_forge = repo_cfg.get("forge")
    if raw_repo_forge is not None:
        if not isinstance(raw_repo_forge, str):
            raise ValidationError(f"repos_config.{target_repo}.forge 非法：{raw_repo_forge!r}")
        repo_forge = raw_repo_forge.strip().lower()
        if repo_forge and repo_forge not in _VALID_REPO_FORGES:
            raise ValidationError(
                f"repos_config.{target_repo}.forge 非法：{raw_repo_forge!r}（仅允许 github / gitlab）"
            )
    else:
        repo_forge = ""
    return top_forge, repo_forge


def _infer_effective_top_forge(config: Mapping[str, Any], top_forge: str, top_host: str) -> str | None:
    if top_forge in _VALID_REPO_FORGES:
        return top_forge
    repos_cfg = config.get("repos_config") if isinstance(config.get("repos_config"), Mapping) else {}
    repos_list = config.get("repos") if isinstance(config.get("repos"), list) else []
    main_name = next((r.strip() for r in repos_list if isinstance(r, str) and r.strip()), "")
    if not main_name and repos_cfg:
        main_name = next((k.strip() for k in repos_cfg if isinstance(k, str) and k.strip()), "")
    main_host = ""
    if main_name:
        main_cfg = lookup_repo_config(repos_cfg, main_name)
        raw_main_forge = main_cfg.get("forge")
        if raw_main_forge is not None:
            if not isinstance(raw_main_forge, str):
                raise ValidationError(f"repos_config.{main_name}.forge 非法：{raw_main_forge!r}")
            main_forge = raw_main_forge.strip().lower()
            if main_forge:
                if main_forge not in _VALID_REPO_FORGES:
                    raise ValidationError(
                        f"repos_config.{main_name}.forge 非法：{raw_main_forge!r}（仅允许 github / gitlab）"
                    )
                return main_forge
        main_host = str(main_cfg.get("host") or "").strip()
    inferred = _infer_forge_from_host(top_host or main_host)
    if inferred in _VALID_REPO_FORGES:
        return inferred
    return "github" if (top_host or main_host) else None


def _resolve_target_origin(
    forge: Any,
    config: Mapping[str, Any],
    target_repo: str,
    target_platform: PlatformKind | None,
) -> tuple[str, str] | None:
    """Resolve normalized `(scheme, host_port)` aligned with `forge_factory.resolve_repo_targets`."""
    repos_cfg = config.get("repos_config") if isinstance(config.get("repos_config"), Mapping) else {}
    repo_cfg = lookup_repo_config(repos_cfg, target_repo)
    top_forge, _ = _validate_configured_forges(config, repo_cfg, target_repo)

    repo_targets = getattr(forge, "_repo_targets", None)
    if isinstance(repo_targets, Mapping):
        rt = repo_targets.get(target_repo)
        if rt is None and target_repo:
            needle = target_repo.strip().casefold()
            rt = next(
                (v for k, v in repo_targets.items() if isinstance(k, str) and k.strip().casefold() == needle),
                None,
            )
        if rt is not None:
            rt_host = str(getattr(rt, "host", "") or "").strip()
            if rt_host:
                rt_scheme = _validate_http_scheme(getattr(rt, "scheme", None), field_desc=f"{target_repo}.scheme")
                return _parse_strict_host_origin(
                    rt_host,
                    default_scheme=rt_scheme,
                    platform=target_platform,
                    field_desc=f"repos_config.{target_repo}.host",
                )

    adapter_host = str(getattr(forge, "host", "") or "").strip()
    if adapter_host:
        adapter_scheme = _validate_http_scheme(
            getattr(getattr(forge, "_client", None), "scheme", None),
            field_desc="forge.scheme",
        )
        return _parse_strict_host_origin(
            adapter_host,
            default_scheme=adapter_scheme,
            platform=target_platform,
            field_desc="forge.host",
        )

    top_scheme_raw = config.get("scheme")
    repo_scheme_raw = repo_cfg.get("scheme")
    top_scheme = _validate_http_scheme(top_scheme_raw, field_desc="scheme") if top_scheme_raw is not None else ""
    repo_scheme = (
        _validate_http_scheme(repo_scheme_raw, field_desc=f"repos_config.{target_repo}.scheme")
        if repo_scheme_raw is not None
        else ""
    )

    raw_top_host = config.get("host")
    top_host = str(raw_top_host).strip() if isinstance(raw_top_host, str) else ""
    if raw_top_host is not None and not isinstance(raw_top_host, str):
        raise ValidationError(f"配置字段 host 必须为字符串，收到 {raw_top_host!r}")

    effective_top_forge = _infer_effective_top_forge(config, top_forge, top_host)
    same_platform = (
        target_platform is None
        or effective_top_forge is None
        or effective_top_forge == target_platform
    )

    raw_repo_host = repo_cfg.get("host")
    if raw_repo_host is not None and not isinstance(raw_repo_host, str):
        raise ValidationError(f"repos_config.{target_repo}.host 必须为字符串，收到 {raw_repo_host!r}")
    repo_host = raw_repo_host.strip() if isinstance(raw_repo_host, str) else ""
    if repo_host:
        fallback_scheme = top_scheme if same_platform else ""
        return _parse_strict_host_origin(
            repo_host,
            default_scheme=repo_scheme or fallback_scheme or "https",
            platform=target_platform,
            field_desc=f"repos_config.{target_repo}.host",
        )

    if top_host and same_platform:
        return _parse_strict_host_origin(
            top_host,
            default_scheme=repo_scheme or top_scheme or "https",
            platform=target_platform,
            field_desc="host",
        )

    if target_platform == "github":
        return (repo_scheme or "https", "github.com")
    if target_platform == "gitlab":
        return (repo_scheme or "https", "gitlab.com")
    return None


def _resolve_target_host(
    forge: Any,
    config: Mapping[str, Any],
    target_repo: str,
    target_platform: PlatformKind | None,
) -> str | None:
    """Resolve normalized target host aligned with `forge_factory.resolve_repo_targets`."""
    origin = _resolve_target_origin(forge, config, target_repo, target_platform)
    return origin[1] if origin is not None else None


def _check_url_origin_matches(
    url_scheme: str,
    url_host: str,
    *,
    expected_origin: tuple[str, str] | None,
    url_platform: PlatformKind,
) -> None:
    if expected_origin is not None:
        exp_scheme, exp_host = expected_origin
        if url_scheme != exp_scheme:
            raise ValidationError(f"--pr URL 协议与目标协议 {exp_scheme!r} 不一致")
        if url_host != exp_host:
            raise ValidationError(f"--pr URL 主机与目标主机 {exp_host!r} 不一致")
        return
    if url_scheme != "https":
        raise ValidationError("--pr URL 协议与离线目标平台不匹配（需使用 'https'）")
    allowed_offline = _FAKE_OFFLINE_GITHUB_HOSTS if url_platform == "github" else _FAKE_OFFLINE_GITLAB_HOSTS
    if url_host not in allowed_offline:
        raise ValidationError("--pr URL 主机不属于目标平台允许的主机")


def normalize_mainline_pr_arg(
    raw_pr: str | None,
    *,
    target_repo: str,
    target_platform: PlatformKind | None,
    target_host: str | None,
    target_scheme: str | None = None,
) -> str | None:
    """Validate and normalize `--pr` at the Stage A boundary into canonical `<repo>#<n>` or `<repo>!<n>`."""
    if raw_pr is None:
        return None
    if not isinstance(raw_pr, str):
        raise ValidationError(f"--pr 参数类型非法：{type(raw_pr).__name__}")
    text = raw_pr.strip()
    if not text:
        raise ValidationError("--pr 不能为空或纯空白")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValidationError("--pr 参数包含空白或控制字符")
    if "@" in text:
        raise ValidationError("--pr 参数禁止携带凭据或 '@' 字符")

    expected_origin: tuple[str, str] | None = None
    if target_host is not None and str(target_host).strip():
        hint_scheme = _validate_http_scheme(target_scheme, field_desc="target_scheme") if target_scheme is not None else "https"
        parsed_origin = _parse_strict_host_origin(
            target_host,
            default_scheme=hint_scheme,
            platform=target_platform,
            field_desc="target_host",
        )
        if target_scheme is not None and parsed_origin[0] != hint_scheme:
            raise ValidationError(f"目标主机协议 {parsed_origin[0]!r} 与 target_scheme {hint_scheme!r} 不一致")
        expected_origin = parsed_origin
    elif target_scheme is not None:
        _validate_http_scheme(target_scheme, field_desc="target_scheme")

    if "://" in text or _URL_SCHEME_PREFIX_RE.match(text):
        parsed = _safe_urlparse(text, error_msg="--pr URL 主机或格式非法")
        scheme = (parsed.scheme or "").lower()
        if scheme not in _VALID_HTTP_SCHEMES:
            raise ValidationError("--pr URL 仅支持 http/https 协议")
        if text[: len(scheme) + 3].lower() != f"{scheme}://":
            raise ValidationError("--pr URL 格式非法（缺少 '://'）")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValidationError("--pr URL 禁止携带凭据（用户名或密码）")
        if "\\" in text:
            raise ValidationError("--pr URL 包含非法反斜杠")
        if parsed.params or parsed.query or parsed.fragment or any(ch in text for ch in ("?", "#", ";")):
            raise ValidationError("--pr URL 不允许携带查询串、锚点或参数")
        hostname, port = _extract_strict_host_port(parsed, prefix="--pr URL")
        url_host = _format_host_port(scheme, hostname, port)
        path = parsed.path or ""
        if "//" in path:
            raise ValidationError("--pr URL 路径格式非法（包含连续斜杠）")

        m_gh = _GITHUB_PR_URL_PATH_RE.fullmatch(path)
        if m_gh is not None:
            url_repo, num_str = m_gh.group(1), m_gh.group(2)
            if target_platform == "gitlab":
                raise ValidationError(f"目标仓库 {target_repo} 为 GitLab，不接受 GitHub PR URL")
            try:
                validate_repo_slug("github", url_repo)
            except ValueError as exc:
                raise ValidationError("--pr URL 仓库路径非法") from exc
            if url_repo.casefold() != target_repo.casefold():
                raise ValidationError(f"--pr URL 仓库与目标仓库 {target_repo!r} 不一致")
            _check_url_origin_matches(scheme, url_host, expected_origin=expected_origin, url_platform="github")
            return f"{target_repo}#{int(num_str)}"

        m_gl = _GITLAB_MR_URL_PATH_RE.fullmatch(path)
        if m_gl is not None:
            url_repo, num_str = m_gl.group(1), m_gl.group(2)
            if target_platform == "github":
                raise ValidationError(f"目标仓库 {target_repo} 为 GitHub，不接受 GitLab MR URL")
            try:
                validate_repo_slug("gitlab", url_repo)
            except ValueError as exc:
                raise ValidationError("--pr URL 仓库路径非法") from exc
            if url_repo.casefold() != target_repo.casefold():
                raise ValidationError(f"--pr URL 仓库与目标仓库 {target_repo!r} 不一致")
            _check_url_origin_matches(scheme, url_host, expected_origin=expected_origin, url_platform="gitlab")
            return f"{target_repo}!{int(num_str)}"

        raise ValidationError(
            "--pr URL 路径不支持或包含多余后缀"
            "（仅支持 GitHub /<owner>/<repo>/pull/<正整数> 与 GitLab /<namespace>/<project>(/-)?/merge_requests/<正整数>）"
        )

    m_bare = _BARE_PR_NUM_RE.fullmatch(text)
    if m_bare is not None:
        prefix, num_str = m_bare.group(1), m_bare.group(2)
        if prefix == "#" and target_platform == "gitlab":
            raise ValidationError(f"目标仓库 {target_repo} 为 GitLab，不接受 '#' 前缀")
        if prefix == "!" and target_platform == "github":
            raise ValidationError(f"目标仓库 {target_repo} 为 GitHub，不接受 '!' 前缀")
        if target_platform == "gitlab":
            sep = "!"
        elif target_platform == "github":
            sep = "#"
        else:
            sep = "!" if prefix == "!" else "#"
            if prefix is not None:
                slug_platform: PlatformKind = "gitlab" if sep == "!" else "github"
                try:
                    validate_repo_slug(slug_platform, target_repo)
                except ValueError as exc:
                    raise ValidationError(f"目标仓库 {target_repo!r} 与前缀 {prefix!r} 对应平台不兼容") from exc
        return f"{target_repo}{sep}{int(num_str)}"

    m_qual = _QUALIFIED_PR_REF_RE.fullmatch(text)
    if m_qual is not None:
        ref_repo, sep, num_str = m_qual.group(1), m_qual.group(2), m_qual.group(3)
        if sep == "#" and target_platform == "gitlab":
            raise ValidationError(f"目标仓库 {target_repo} 为 GitLab，不接受 '#' 分隔符")
        if sep == "!" and target_platform == "github":
            raise ValidationError(f"目标仓库 {target_repo} 为 GitHub，不接受 '!' 分隔符")
        slug_platform = "gitlab" if sep == "!" else "github"
        try:
            validate_repo_slug(slug_platform, ref_repo)
        except ValueError as exc:
            raise ValidationError("--pr 引用仓库格式非法") from exc
        if ref_repo.casefold() != target_repo.casefold():
            raise ValidationError(f"--pr 引用仓库与目标仓库 {target_repo!r} 不一致")
        return f"{target_repo}{sep}{int(num_str)}"

    raise ValidationError(
        "非法 --pr 参数（支持正整数编号、#n/!n、<repo>#n/<repo>!n 或完整 GitHub PR / GitLab MR URL）"
    )


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _is_full_sha40(value: Any) -> bool:
    return isinstance(value, str) and bool(_FULL_SHA40_RE.fullmatch(value.strip()))


def _extract_pr_landed_sha(pr: Mapping[str, Any]) -> str:
    for field in ("landed_sha", "squash_commit_sha", "merge_commit_sha"):
        val = str(pr.get(field) or "").strip()
        if _is_full_sha40(val):
            return val
    return ""


def _extract_gitlab_ff_landed_sha(
    forge: Any,
    *,
    platform: PlatformKind | None,
    repo: str,
    pr_id: str,
    baseline_branch: str,
    expected_base: str,
    live_pr: Mapping[str, Any],
    live_head: str,
) -> str:
    """Verify GitLab non-squash fast-forward MR landing on `default_branch` via `inspect_mainline_landing`."""
    is_gitlab = platform == "gitlab" or (platform is None and "!" in str(live_pr.get("pr") or pr_id))
    if (
        not is_gitlab
        or live_pr.get("squash") is True
        or str(live_pr.get("landed_sha") or "").strip()
        or str(live_pr.get("merge_commit_sha") or "").strip()
        or str(live_pr.get("squash_commit_sha") or "").strip()
        or not _is_full_sha40(live_head)
        or not callable(getattr(forge, "inspect_mainline_landing", None))
    ):
        return ""
    try:
        landing = forge.inspect_mainline_landing(
            repo,
            baseline_branch,
            required_stage_commits=(live_head,),
            target_branch=expected_base,
            expected_baseline_tip=live_head,
        )
    except (ForgeNetworkError, ForgeRateLimitError):
        raise
    except ForgeError:
        return ""
    if not isinstance(landing, Mapping) or landing.get("legacy_exempt") is True:
        return ""
    if str(landing.get("default_branch") or "").strip() != expected_base:
        return ""
    expected_identity = pr_identity(repo, pr_id)
    for item in landing.get("prs") or []:
        if not isinstance(item, Mapping):
            continue
        if pr_identity(repo, str(item.get("pr") or "")) != expected_identity:
            continue
        if (
            item.get("same_repo") is True
            and item.get("state") == "merged"
            and item.get("merged") is True
            and str(item.get("head") or "").strip() == live_head
            and str(item.get("head_branch") or "") == baseline_branch
            and str(item.get("base_branch") or "") == expected_base
            and item.get("compare_valid") is True
            and item.get("landed_on_default") is True
            and str(item.get("landed_sha") or "").strip() == live_head
        ):
            return live_head
    return ""


def _resolve_live_pr_landed_sha(
    forge: Any,
    *,
    platform: PlatformKind | None,
    repo: str,
    pr_id: str,
    baseline_branch: str,
    expected_base: str,
    live_pr: Mapping[str, Any],
    live_head: str,
) -> str:
    landed = _extract_pr_landed_sha(live_pr)
    if landed:
        return landed
    return _extract_gitlab_ff_landed_sha(
        forge,
        platform=platform,
        repo=repo,
        pr_id=pr_id,
        baseline_branch=baseline_branch,
        expected_base=expected_base,
        live_pr=live_pr,
        live_head=live_head,
    )


def _is_merged_pending_drifted(
    live_pr: Mapping[str, Any],
    *,
    p_repo: str,
    p_pr_id: str,
    p_head: str,
    p_base: str,
    baseline_branch: str,
) -> bool:
    live_repo = str(live_pr.get("repo") or p_repo)
    live_pr_id = str(live_pr.get("pr") or p_pr_id)
    live_head = str(live_pr.get("head") or "").strip()
    live_base = str(live_pr.get("base_branch") or "")
    live_head_branch = str(live_pr.get("head_branch") or "")
    return (
        live_pr.get("same_repo") is False
        or live_pr.get("is_fork") is True
        or live_repo != p_repo
        or pr_identity(p_repo, live_pr_id) != pr_identity(p_repo, p_pr_id)
        or live_head != p_head
        or live_base != p_base
        or live_head_branch != baseline_branch
    )


def _inspect_pending_mainline_pr(
    forge: Any,
    pending_store: Any,
    pending: Mapping[str, Any],
    *,
    issue_ref: str,
    ml_ua_key: str,
    target_repo: str,
    target_platform: PlatformKind | None,
    baseline_branch: str,
    requested_pr: str | None,
) -> dict[str, Any] | None:
    """Validate and inspect a pending mainline PR on platform.

    Returns a merged-settlement dict `(repo, pr_id, head, base, landed_sha, merged_at)` if the PR is
    merged without drift, returns `None` after clearing stale pending if the PR is still open, and
    raises `ValidationError` (rc=1) or `CommitStageError` (rc=4) otherwise.
    """
    p_phase = str(pending.get("phase") or "")
    p_repo = str(pending["repo"])
    if p_repo != target_repo:
        raise ValidationError(f"待决主干合并记录仓库 {p_repo!r} 与目标仓库 {target_repo!r} 不一致")
    p_pr_id = str(pending["pr_id"])
    p_head = str(pending["expected_head"])
    p_base = str(pending["expected_base_branch"])
    if requested_pr is not None and pr_identity(p_repo, requested_pr) != pr_identity(p_repo, p_pr_id):
        raise ValidationError(
            f"存在未决主干合并记录 {p_pr_id}（phase={p_phase}），与传入 --pr {requested_pr} 不一致；请先恢复 {p_pr_id}"
        )
    live_pr = _lookup_pr_by_id(forge, issue_ref, ml_ua_key, p_repo, p_pr_id)
    if isinstance(live_pr, dict) and live_pr.get("state") == "merged" and live_pr.get("merged") is True:
        live_head = str(live_pr.get("head") or "").strip()
        live_base = str(live_pr.get("base_branch") or "")
        if _is_merged_pending_drifted(
            live_pr,
            p_repo=p_repo,
            p_pr_id=p_pr_id,
            p_head=p_head,
            p_base=p_base,
            baseline_branch=baseline_branch,
        ):
            pending_store.clear(issue_ref, ml_ua_key)
            raise CommitStageError(
                f"待决主干 PR {p_pr_id} 在平台上已合入但目标或提交发生漂移（head={live_head!r} vs {p_head!r}, base={live_base!r} vs {p_base!r}）",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                recovery=f"请人工核查 {p_repo} 主干提交并刷新需求状态：`loop sync --issue {issue_ref}`",
            )
        live_landed = _resolve_live_pr_landed_sha(
            forge,
            platform=target_platform,
            repo=p_repo,
            pr_id=p_pr_id,
            baseline_branch=baseline_branch,
            expected_base=p_base,
            live_pr=live_pr,
            live_head=live_head,
        )
        return {
            "repo": p_repo,
            "pr_id": p_pr_id,
            "head": p_head,
            "base": p_base,
            "landed_sha": live_landed,
            "merged_at": str(live_pr.get("merged_at") or "").strip(),
        }

    if isinstance(live_pr, dict) and live_pr.get("state") == "open":
        pending_store.clear(issue_ref, ml_ua_key)
        return None

    pending_store.clear(issue_ref, ml_ua_key)
    raise ValidationError(
        f"待决主干 PR {p_pr_id} 在平台上已关闭未合并或不存在，已清理陈旧待决记录"
    )


def _parse_iso_dt(raw: Any) -> datetime | None:
    parsed = _parse_iso_with_precision(raw)
    return parsed[0] if parsed is not None else None


def _lookup_pr_by_id(forge: Any, issue_ref: str, ml_ua_key: str, repo: str, pr_id: str) -> dict[str, Any] | None:
    pr = forge.get_pr(issue_ref, ml_ua_key, repo=repo, pr_id=pr_id)
    if isinstance(pr, dict) and not pr.get("error"):
        return pr
    cands = forge.find_prs(repo, pr_id=pr_id, state="all")
    for item in cands:
        if isinstance(item, dict) and pr_identity(str(item.get("repo") or repo), str(item.get("pr") or "")) == pr_identity(repo, pr_id):
            return item
    return None


def _build_mainline_merge_cmd(
    issue_ref: str,
    target_repo: str,
    *,
    pr_id: str | None = None,
    update_branch: bool = False,
    merge_method: str | None = None,
) -> str:
    parts = ["loop", "merge", "--mainline"]
    if update_branch:
        parts.append("--update-branch")
    parts.extend(["--issue", issue_ref, "--repo", target_repo])
    if pr_id:
        parts.extend(["--pr", pr_id])
    if merge_method:
        parts.extend(["--merge-method", merge_method])
    return " ".join(parts)


def _format_conflict_guidance(
    issue_ref: str,
    target_repo: str,
    pr_id: str,
    target_base: str,
    baseline_branch: str,
    conflict_files: list[str],
) -> str:
    files_part = f"；冲突文件：{', '.join(conflict_files)}" if conflict_files else ""
    return (
        f"主干 PR {pr_id} 与 {target_base} 存在代码冲突（merge_state=conflict{files_part}），严禁盲合或跳过冲突；"
        f"阶段 5 严守只读不改代码（I5）。请由搭档执行 `loop record problem --issue {issue_ref}`（设 triage: 修），"
        f"由调度拉起 `3.修-B<k>` 独立 worktree 合并最新 {target_base} 解冲突，"
        f"经快检与非作者独立评审后以保留双亲的 `--merge-method merge` 合回 `{baseline_branch}`，"
        "复测通过后再回阶段 5 重审五要素并重确认新 head"
    )


def _format_behind_guidance(
    issue_ref: str,
    target_repo: str,
    pr_id: str,
    target_base: str,
    *,
    is_gitlab: bool,
    merge_method: str | None = None,
) -> tuple[str, str]:
    update_cmd = _build_mainline_merge_cmd(
        issue_ref, target_repo, pr_id=pr_id, update_branch=True, merge_method=merge_method,
    )
    if is_gitlab:
        return (
            update_cmd,
            f"主干 MR {pr_id} 落后于目标分支 {target_base}（merge_state=behind），拒绝盲合；"
            f"GitLab 严禁调用改写历史的 /rebase，请由搭档记问题（triage: 修）转入 3.修 独立 worktree 正向合并 {target_base} 并以 `--merge-method merge` 合回基线后重确认新 head",
        )
    return (
        update_cmd,
        f"主干 PR {pr_id} 仅落后于目标分支 {target_base} 且无冲突（merge_state=behind），拒绝盲合；"
        f"请先执行 `{update_cmd}` 触发双亲正向同步与 CI 重跑，调度完成更新后通知搭档。仅搭档可执行 `loop reask` 刷新并确认精确新 head 后合入主干",
    )


def _check_pr_not_blocked_state(pr: Mapping[str, Any], *, pr_id: str, check_conflict: bool = True) -> str | None:
    if pr.get("state") != "open" or pr.get("merged") is True:
        return f"主干 PR {pr_id} 当前状态不是 open（state={pr.get('state')!r}）"
    if pr.get("draft") is True:
        return f"主干 PR {pr_id} 处于草稿状态（draft=true），拒绝合并"
    if check_conflict and pr.get("conflict") is True:
        return f"主干 PR {pr_id} 存在合并冲突，拒绝合并"
    if pr.get("auto_merge") is True or pr.get("queued") is True:
        return f"主干 PR {pr_id} 已启用自动合并或合并队列，拒绝重复提交"
    hit_ac = find_pr_auto_close_match(str(pr.get("title") or "")) or find_pr_auto_close_match(str(pr.get("body") or ""))
    if hit_ac is not None:
        return f"主干 PR {pr_id} 标题或正文包含自动关单关键词 {hit_ac!r}，拒绝合入主干"
    return None


def _verify_mainline_stage_a_invariants(
    folded: Any,
    *,
    issue_ref: str,
    target_repo: str,
    host_snapshot: Any,
) -> None:
    if folded.corrupted:
        raise ValidationError(f"需求 {issue_ref} 存在 {len(folded.corrupted)} 条未作废坏记录，拒绝执行主干合并")
    if folded.reconcile_patrols or _unresolved_reconcile_bell(folded) is not None:
        raise ValidationError(f"需求 {issue_ref} 存在未解决的对账不符异常，拒绝执行主干合并")
    ml_ua_key = f"mainline:{target_repo}"
    non_self_merge_errs = [
        e for e in (folded.merge_evidence_errors or collect_merge_evidence_errors(folded))
        if e.get("ua_key") != ml_ua_key
    ]
    if non_self_merge_errs:
        raise ValidationError(
            "存在未解决的合并证据异常："
            + "；".join(f"{e['ua_key']}（{e['reason']}）" for e in non_self_merge_errs)
        )
    if folded.plan is None:
        raise ValidationError(f"需求 {issue_ref} 缺少有效路线 plan，拒绝执行主干合并")
    reconf = design_reconfirm_needed(folded)
    if reconf:
        raise ValidationError(f"新版设计变更尚未重新确认：{reconf}，拒绝执行主干合并")
    pending_probs = folded.pending_problems()
    if pending_probs:
        raise ValidationError(f"有效问题台账仍有待处理问题：{[p.pid for p in pending_probs]}，拒绝执行主干合并")
    for st in folded.plan.get("stages") or []:
        sid = str(st.get("id") or "")
        if is_merge_unit(sid) and not is_unit_done(folded, sid):
            raise ValidationError(f"交付阶段 {sid} 尚未完成并合进基线，拒绝执行主干合并")
    for uid in sorted(folded.unit_attempts.keys()):
        if is_fix_batch_unit(uid) and folded.effective_latest_attempt(uid) is not None and not is_unit_done(folded, uid):
            raise ValidationError(f"修复批次 {uid} 尚未完成并合进基线，拒绝执行主干合并")
    unstopped_mainline = [f"{u}#{a.attempt}" for u, a in all_unstopped_briefs(folded) if is_mainline_unit(u)]
    if unstopped_mainline:
        raise ValidationError(f"存在尚未停妥（未记 stopped）的主线会话：{unstopped_mainline}，拒绝执行主干合并")
    if isinstance(host_snapshot, HostSessionSnapshot) and host_snapshot.trusted and isinstance(host_snapshot.sessions, dict):
        host_mainline = [
            fq for fq, h_u, _ in _host_running_briefs_for_issue(folded, host_snapshot.sessions) if is_mainline_unit(h_u)
        ]
        if host_mainline:
            raise ValidationError(f"宿主上仍有运行中的主线会话：{host_mainline}，拒绝执行主干合并")
    elif isinstance(host_snapshot, dict):
        host_mainline = [
            fq for fq, h_u, _ in _host_running_briefs_for_issue(folded, host_snapshot) if is_mainline_unit(h_u)
        ]
        if host_mainline:
            raise ValidationError(f"宿主上仍有运行中的主线会话：{host_mainline}，拒绝执行主干合并")


def cmd_merge_mainline(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """Controlled mainline merge (`loop merge --mainline`) with Stage A zero-write & 3-state recovery."""
    if getattr(args, "action", None):
        raise ValidationError("loop merge 的 --mainline 与 --action 互斥，不能同时指定")
    issue_ref = (getattr(args, "issue", None) or "").strip()
    if not issue_ref:
        raise ValidationError("loop merge --mainline 必须指定 --issue <仓#号>")

    validate_repos_config_flags(config)
    owner = require_issue_owner(config, issue_ref, forge)
    cwd = os.getcwd()
    ctx, _ = _require_management_ctx(
        cwd,
        config=config,
        command="merge",
        variant="mainline",
        action_label="loop merge --mainline",
    )
    if ctx.role not in {"搭档", "调度"}:
        raise ValidationError(f"loop merge --mainline 仅允许搭档或调度执行，当前目录角色为 {ctx.role!r}（I5）")

    wl_store = _resolve_write_log(write_log, forge=forge)
    pending_store = _resolve_pending_store(write_log, forge=forge)
    witness_store = _resolve_witness_store(write_log, forge=forge)
    cli_merge_method = getattr(args, "merge_method", None)
    raw_pr = getattr(args, "pr", None)
    update_branch = bool(getattr(args, "update_branch", False))

    merge_method_notice = None

    def _emit(payload: dict[str, Any], *, scheduler_reason: str | None = None) -> None:
        out = dict(payload)
        if merge_method_notice:
            out["merge_method_notice"] = merge_method_notice
            print(f"提示：{merge_method_notice}", file=sys.stderr)
        if ctx.role == "搭档" and scheduler_reason:
            ml_repo = str(out.get("repo") or "").strip()
            out["wakeup"] = build_wakeup_signals(
                config=config,
                cwd=cwd,
                scheduler_needed=True,
                scheduler_reason=scheduler_reason,
                issue_ref=issue_ref,
                record_key=f"mainline:{ml_repo}" if ml_repo else "mainline",
            )
        print(json.dumps(out, ensure_ascii=False))

    with _issue_lock_for(issue_ref, write_log=wl_store, forge=forge):
        forge.refresh()
        raw_issue = forge.get_issue(issue_ref)
        target_repo = (getattr(args, "repo", None) or "").strip() or str(
            raw_issue.get("repo") or issue_ref.rsplit("#", 1)[0]
        )
        outbound_guard(config, target_repo)
        repos_cfg = config.get("repos_config", {})
        target_platform = _resolve_target_platform(forge, config, target_repo)
        target_origin = _resolve_target_origin(forge, config, target_repo, target_platform)
        requested_pr = normalize_mainline_pr_arg(
            raw_pr,
            target_repo=target_repo,
            target_platform=target_platform,
            target_host=target_origin[1] if target_origin is not None else None,
            target_scheme=target_origin[0] if target_origin is not None else None,
        )
        resolved_merge_method = resolve_merge_method_policy(
            target_platform, target_repo, repos_cfg, cli_merge_method=cli_merge_method
        )

        require_issue_not_takeover_pending(
            raw_issue,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            action_label="执行受控主干合并",
        )
        issue, folded = hydrate_and_fold_issue(
            forge,
            raw_issue,
            owner,
            write_log=wl_store,
            force_mainline_check=True,
        )
        require_issue_has_intake(issue_ref, folded, action_label="执行受控主干合并")

        baseline_branch = resolve_expected_base_branch(issue)
        ml_ua_key = f"mainline:{target_repo}"

        # ------------------------------------------------------------------
        # Stage A Priority 1a: `executed_verified` witness recovery FIRST
        # (MUST run BEFORE Stage A invariants & `reconcile_issue` so a landed
        # merge can recover its witness even under baseline/reconcile blocks!)
        # ------------------------------------------------------------------
        pending = pending_store.load(issue_ref, ml_ua_key)
        if pending is not None and str(pending.get("phase") or "") == "executed_verified":
            settled = _inspect_pending_mainline_pr(
                forge,
                pending_store,
                pending,
                issue_ref=issue_ref,
                ml_ua_key=ml_ua_key,
                target_repo=target_repo,
                target_platform=target_platform,
                baseline_branch=baseline_branch,
                requested_pr=requested_pr,
            )
            if settled is None:
                pending = None
            else:
                p_repo = settled["repo"]
                p_pr_id = settled["pr_id"]
                p_head = settled["head"]
                p_base = settled["base"]
                live_landed = settled["landed_sha"]
                live_merged_at = settled["merged_at"]
                p_rec_cmd = _build_mainline_merge_cmd(
                    issue_ref, p_repo, pr_id=p_pr_id, update_branch=False, merge_method=resolved_merge_method,
                )
                p_landed = str(pending.get("landed_sha") or "").strip()
                p_merged_at = str(pending.get("merged_at") or "").strip()
                p_dt = _parse_iso_dt(p_merged_at)
                l_dt = _parse_iso_dt(live_merged_at)
                if not _is_full_sha40(p_landed) or p_landed != live_landed or p_dt is None or l_dt is None or p_dt != l_dt:
                    raise CommitStageError(
                        f"待决已执行凭据与平台已合 PR {p_pr_id} 落点或合并时间不符，拒绝补写机器人执行见证",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        recovery=f"请人工核查 {p_pr_id} 后处理待决记录",
                    )
                ci_evidence = {}
                if pending.get("allow_no_ci") is True:
                    ci_evidence = {"allow_no_ci": True, "ci_detail": pending.get("ci_detail")}
                try:
                    witness_store.save(
                        issue_ref,
                        ml_ua_key,
                        repo=p_repo,
                        pr_id=p_pr_id,
                        head=p_head,
                        base_branch=p_base,
                        confirm_cid=int(pending["confirm_cid"]),
                        merged_at=p_merged_at,
                        landed_sha=p_landed,
                        baseline_tip_sha=p_head,
                        merge_method=str(pending["merge_method"]),
                        confirm_key=str(pending["confirm_key"]),
                        expected_head=p_head,
                        expected_base_branch=p_base,
                        **ci_evidence,
                    )
                except OSError as exc:
                    raise CommitStageError(
                        f"阶段 B 补写主干合并执行见证失败（{p_pr_id}）：{exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        recovery=p_rec_cmd,
                        cause=exc,
                    ) from exc
                pending_store.clear(issue_ref, ml_ua_key)
                sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
                rec_out: dict[str, Any] = {
                    "status": "已合并",
                    "merged": False,
                    "recovered": True,
                    "delegated": True,
                    "pr": p_pr_id,
                    "repo": p_repo,
                    "head": p_head,
                    "landed_sha": p_landed,
                    "merge_method": str(pending["merge_method"]),
                    **ci_evidence,
                    "witness_path": str(witness_store.path_for(issue_ref, ml_ua_key)),
                    "completed_steps": ["recover_mainline_witness"],
                }
                if sync_warn:
                    rec_out["sync_warning"] = sync_warn
                _emit(rec_out, scheduler_reason=f"已凭执行凭据恢复 {p_repo} 主干合并见证，可推进收尾")
                return 0

        hstore = host_store if host_store is not None else forge
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        host_snapshot = hstore.query_sessions() if hasattr(hstore, "query_sessions") else None
        _verify_mainline_stage_a_invariants(
            folded, issue_ref=issue_ref, target_repo=target_repo, host_snapshot=host_snapshot
        )

        report = reconcile_issue(
            issue,
            owner,
            write_log=wl_store,
            forge=forge,
            config=config,
            check_body=True,
            check_host=False,
        )
        if not report.ok:
            raise ValidationError(f"本机写入日志对账不符，拒绝执行主干合并：{report.mismatches}")

        # ------------------------------------------------------------------
        # Stage A Priority 1b: Non-`executed_verified` (`prepared` / unattributed)
        # pending settlement (runs AFTER Stage A invariants & `reconcile_issue`
        # and BEFORE live baseline SHA check so deleted baselines still settle).
        # ------------------------------------------------------------------
        if pending is not None:
            settled = _inspect_pending_mainline_pr(
                forge,
                pending_store,
                pending,
                issue_ref=issue_ref,
                ml_ua_key=ml_ua_key,
                target_repo=target_repo,
                target_platform=target_platform,
                baseline_branch=baseline_branch,
                requested_pr=requested_pr,
            )
            if settled is not None:
                p_repo = settled["repo"]
                p_pr_id = settled["pr_id"]
                p_head = settled["head"]
                live_landed = settled["landed_sha"]
                # p_phase == "prepared" (or platform_merged_unattributed): NEVER fabricate bot witness!
                pending_store.clear(issue_ref, ml_ua_key)
                sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
                unattr_out: dict[str, Any] = {
                    "status": "已落盘（执行归属未知）",
                    "merged": False,
                    "already_landed": True,
                    "recovered": False,
                    "delegated": None,
                    "attribution": "unknown",
                    "pr": p_pr_id,
                    "repo": p_repo,
                    "head": p_head,
                    "landed_sha": live_landed,
                    "completed_steps": ["settle_prepared_unattributed"],
                }
                if sync_warn:
                    unattr_out["sync_warning"] = sync_warn
                _emit(unattr_out, scheduler_reason=f"{p_repo} 主干 PR 已落盘（执行归属未知），待决已清理，可推进收尾")
                return 0

        # ------------------------------------------------------------------
        # Stage A Priority 2: Already landed on platform without pending
        # (Distinguish bot-witnessed vs neutral platform_only; NEVER fabricate bot witness!)
        # ------------------------------------------------------------------
        existing_witness = witness_store.load(issue_ref, ml_ua_key)
        repo_ms = ((issue.get("mainline_status") or {}).get("repos") or {}).get(target_repo) or {}
        if repo_ms.get("verified") is True and repo_ms.get("legacy_exempt") is not True:
            if existing_witness is not None:
                raise ValidationError(
                    f"仓库 {target_repo} 主干合并已完成并已有机器人执行见证（{existing_witness['pr_id']}），无需重复合并"
                )
            verified_pr = str(repo_ms.get("verified_pr") or "").strip() or None
            if requested_pr is not None and verified_pr is not None and pr_identity(target_repo, requested_pr) != pr_identity(target_repo, verified_pr):
                raise ValidationError(
                    f"仓库 {target_repo} 已由 {verified_pr} 落盘主干，与传入 --pr {requested_pr} 不一致"
                )
            neutral_out: dict[str, Any] = {
                "status": "已落盘（无机器人执行见证）",
                "merged": False,
                "already_landed": True,
                "recovered": False,
                "delegated": None,
                "attribution": "platform_only",
                "repo": target_repo,
                "landed_sha": str(repo_ms.get("verified_landed_sha") or ""),
                "completed_steps": [],
            }
            if verified_pr is not None:
                neutral_out["pr"] = verified_pr
            _emit(neutral_out, scheduler_reason=f"{target_repo} 主干已证实落盘（无机器人执行见证），可推进收尾")
            return 0

        # ------------------------------------------------------------------
        # Stage A Priority 3: Verify latest valid human confirm & live baseline snapshot
        # ------------------------------------------------------------------
        repo_cfg = lookup_repo_config(repos_cfg, target_repo)
        if not resolve_repo_bool_flag(repo_cfg, "allow_mainline_merge", repo=target_repo):
            raise ValidationError(
                f"仓库 {target_repo} 未授权主干代合。{CONFIG_LOCATION_HINT}请在生效文件中将 "
                f"repos_config.{target_repo}.allow_mainline_merge 显式设为 true，或在托管平台人工合入目标分支"
            )
        allow_no_ci = resolve_repo_bool_flag(repo_cfg, "allow_no_ci", repo=target_repo) and not repo_cfg.get("required_ci")
        accepted = latest_valid_mainline_confirm(folded)
        if accepted is None:
            raise ValidationError("缺少当前有效路线下的最新有效人工确认（confirm:ask:合并主分支:...），拒绝执行主干合并")
        ask_rec, confirm_rec = accepted
        if confirm_rec.get("delegate_merge") is not True:
            raise ValidationError(
                f"最新主干确认 {confirm_rec['key']} 未开启 delegate_merge=true，仅允许用户人工合入主分支"
            )
        ask_targets = ask_rec.get("targets")
        confirm_targets = confirm_rec.get("targets")
        if not is_valid_mainline_targets(ask_targets) or confirm_targets != ask_targets:
            raise ValidationError(f"主干确认 {confirm_rec['key']} 缺少与提问一致的有效 targets 快照")
        if target_repo not in ask_targets:
            raise ValidationError(f"目标仓库 {target_repo!r} 不在主干授权快照 {sorted(ask_targets.keys())} 中")
        allowed_base = folded.repo_track(target_repo).get("release_branch")
        target_spec = ask_targets[target_repo]
        target_base = str(target_spec["base_branch"])
        target_head = str(target_spec["head"])

        validate_live_mainline_targets_match(
            issue,
            ask_targets,
            require_evidence=True,
            target_repo=target_repo,
            reask_hint=f"调度请通知搭档，仅搭档可执行 `loop reask --ask {issue_ref}:{ask_rec['key']}` 重新确认最新快照",
        )

        confirm_cid = folded.comment_id_by_key.get(confirm_rec["key"])
        if not isinstance(confirm_cid, int) or isinstance(confirm_cid, bool) or confirm_cid <= 0:
            raise ValidationError(f"无法定位主干确认 {confirm_rec['key']} 的有效评论 ID")

        # ------------------------------------------------------------------
        # Stage A Priority 4: Deduplicate existing open same-repo PR & enforce CI
        # ------------------------------------------------------------------
        if not update_branch and resolved_merge_method is None:
            merge_method_notice = (
                "未指定主干合并方式，将使用平台或仓库默认方式。"
                + format_merge_method_config_guidance(target_repo, target_platform)
            )
        existing_pr: dict[str, Any] | None = None
        if requested_pr is not None:
            found_pr = _lookup_pr_by_id(forge, issue_ref, ml_ua_key, target_repo, requested_pr)
            if not isinstance(found_pr, dict):
                raise ValidationError(f"平台上找不到指定的主干 PR {requested_pr}")
            if found_pr.get("same_repo") is False or found_pr.get("is_fork") is True:
                raise ValidationError(f"指定的主干 PR {requested_pr} 非同仓 PR，拒绝使用")
            if str(found_pr.get("head_branch") or "") != baseline_branch or str(found_pr.get("base_branch") or "") != target_base:
                raise ValidationError(
                    f"指定的主干 PR {requested_pr} 分支不匹配（实际 {found_pr.get('head_branch')!r}->{found_pr.get('base_branch')!r}，"
                    f"期望 {baseline_branch!r}->{target_base!r}）"
                )
            if str(found_pr.get("head") or "") != target_head:
                raise ValidationError(
                    f"指定的主干 PR {requested_pr} 提交 {found_pr.get('head')!r} 与授权快照 {target_head!r} 不一致"
                )
            existing_pr = found_pr
        else:
            open_cands = [
                p
                for p in forge.find_prs(target_repo, head_branch=baseline_branch, base_branch=target_base, state="open")
                if isinstance(p, dict) and p.get("same_repo") is not False and p.get("is_fork") is not True
            ]
            if len(open_cands) > 1:
                ids = [str(p.get("pr") or "") for p in open_cands]
                raise ValidationError(f"仓库 {target_repo} 存在多个匹配 {baseline_branch}->{target_base} 的开放 PR：{ids}，无法唯一确定")
            if len(open_cands) == 1:
                cand = open_cands[0]
                cand_pr_id = str(cand.get("pr") or "")
                detail_pr = _lookup_pr_by_id(forge, issue_ref, ml_ua_key, target_repo, cand_pr_id) if cand_pr_id else None
                resolved_cand = detail_pr if isinstance(detail_pr, dict) else cand
                if resolved_cand.get("same_repo") is False or resolved_cand.get("is_fork") is True:
                    raise ValidationError(f"开放主干 PR {cand_pr_id} 非同仓 PR，拒绝使用")
                if (
                    str(resolved_cand.get("head_branch") or "") != baseline_branch
                    or str(resolved_cand.get("base_branch") or "") != target_base
                ):
                    raise ValidationError(
                        f"开放主干 PR {cand_pr_id} 分支不匹配（实际 {resolved_cand.get('head_branch')!r}->{resolved_cand.get('base_branch')!r}，"
                        f"期望 {baseline_branch!r}->{target_base!r}）"
                    )
                if str(resolved_cand.get("head") or "") != target_head:
                    raise ValidationError(
                        f"开放主干 PR {resolved_cand.get('pr')} 的 head {resolved_cand.get('head')!r} 与授权快照 {target_head!r} 不一致"
                    )
                existing_pr = resolved_cand

        is_gitlab_target = target_platform == "gitlab" or (
            target_platform is None and existing_pr is not None and "!" in str(existing_pr.get("pr") or "")
        )

        def _handle_nonclean_merge_state(
            merge_state: str,
            conflict_files: list[str],
            *,
            pr_id_str: str,
            recovery_cmd: str,
            done_steps: list[str],
            unknown_detail: str,
            allow_behind: bool = False,
        ) -> int | None:
            if merge_state == "conflict":
                guidance = _format_conflict_guidance(
                    issue_ref, target_repo, pr_id_str, target_base, baseline_branch, conflict_files
                )
                if done_steps:
                    raise CommitStageError(
                        guidance,
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        recovery=recovery_cmd,
                        details={
                            "completed_steps": done_steps,
                            "pr": pr_id_str,
                            "merge_state": "conflict",
                            "conflict_files": conflict_files,
                        },
                    )
                _emit(
                    {
                        "status": "合并冲突",
                        "merged": False,
                        "merge_state": "conflict",
                        "conflict": True,
                        "behind": False,
                        "conflict_files": conflict_files,
                        "pr": pr_id_str,
                        "repo": target_repo,
                        "head": target_head,
                        "base_branch": target_base,
                        "guidance": guidance,
                        "completed_steps": [],
                    }
                )
                raise ValidationError(guidance)
            if merge_state == "behind" and not allow_behind:
                upd_cmd, guidance = _format_behind_guidance(
                    issue_ref,
                    target_repo,
                    pr_id_str,
                    target_base,
                    is_gitlab=is_gitlab_target,
                    merge_method=resolved_merge_method,
                )
                if done_steps:
                    raise CommitStageError(
                        guidance,
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        recovery=upd_cmd,
                        details={
                            "completed_steps": done_steps,
                            "pr": pr_id_str,
                            "merge_state": "behind",
                            "update_branch_cmd": upd_cmd,
                        },
                    )
                _emit(
                    {
                        "status": "主干落后需同步",
                        "merged": False,
                        "merge_state": "behind",
                        "conflict": False,
                        "behind": True,
                        "pr": pr_id_str,
                        "repo": target_repo,
                        "head": target_head,
                        "base_branch": target_base,
                        "update_branch_cmd": upd_cmd,
                        "guidance": guidance,
                        "completed_steps": [],
                    }
                )
                raise ValidationError(guidance)
            if merge_state == "unknown":
                _emit(
                    {
                        "status": "待重试",
                        "merged": False,
                        "retryable": True,
                        "merge_state": "unknown",
                        "pr": pr_id_str,
                        "repo": target_repo,
                        "head": target_head,
                        "base_branch": target_base,
                        "detail": unknown_detail,
                        "recovery_cmd": recovery_cmd,
                        "completed_steps": done_steps,
                    }
                )
                return 3
            return None

        if update_branch:
            if existing_pr is None:
                raise ValidationError(
                    f"仓库 {target_repo} 未找到匹配的开放主干 PR（{baseline_branch}->{target_base}），"
                    "无法执行 --update-branch（远端零写入）"
                )
            ex_pr_id = str(existing_pr.get("pr") or "")
            state_err = _check_pr_not_blocked_state(existing_pr, pr_id=ex_pr_id, check_conflict=False)
            if state_err is not None:
                raise ValidationError(state_err)
            rec_cmd_upd = _build_mainline_merge_cmd(
                issue_ref, target_repo, pr_id=ex_pr_id, update_branch=True, merge_method=resolved_merge_method,
            )
            merge_state, conflict_files = classify_mainline_pr_merge_state(existing_pr)
            rc_upd_pre = _handle_nonclean_merge_state(
                merge_state,
                conflict_files,
                pr_id_str=ex_pr_id,
                recovery_cmd=rec_cmd_upd,
                done_steps=[],
                unknown_detail=f"主干 PR {ex_pr_id} 可合并状态仍在平台异步计算中（merge_state=unknown），请稍后重试",
                allow_behind=True,
            )
            if rc_upd_pre is not None:
                return rc_upd_pre
            if merge_state != "behind":
                raise ValidationError(
                    f"主干 PR {ex_pr_id} 当前状态为 merge_state={merge_state!r}（未落后于 {target_base}），"
                    "无需执行 --update-branch（远端零写入）"
                )
            try:
                upd = forge.update_mainline_pr_branch(
                    target_repo,
                    ex_pr_id,
                    allowed_base_branch=allowed_base,
                    expected_head=target_head,
                    expected_base_branch=target_base,
                )
            except ForgeError as exc:
                if exc.code == "unsupported_update_branch":
                    raise ValidationError(str(exc)) from exc
                raise
            upd_dict = upd if isinstance(upd, Mapping) else {}
            upd_state = str(upd_dict.get("merge_state") or "").strip().lower()
            upd_accepted = bool(upd_dict.get("accepted"))
            if upd_state == "unknown" and not upd_accepted:
                _emit(
                    {
                        "status": "待重试",
                        "merged": False,
                        "updated_branch": False,
                        "accepted": False,
                        "retryable": True,
                        "merge_state": "unknown",
                        "pr": ex_pr_id,
                        "repo": target_repo,
                        "head": target_head,
                        "base_branch": target_base,
                        "detail": str(upd_dict.get("message") or f"主干 PR {ex_pr_id} 写前可合并状态仍在平台计算中（merge_state=unknown），未发送 update-branch"),
                        "recovery_cmd": rec_cmd_upd,
                        "completed_steps": [],
                    }
                )
                return 3
            new_head = str(upd_dict.get("new_head") or "").strip()
            reask_hint = "调度完成更新后通知搭档，仅搭档可执行 `loop reask` 重新确认新 head。"
            reask_cmd = f"loop reask --ask {issue_ref}:{ask_rec['key']}"
            rec_cmd_after = _build_mainline_merge_cmd(
                issue_ref, target_repo, pr_id=ex_pr_id, update_branch=False, merge_method=resolved_merge_method,
            )
            update_message = str(upd_dict.get("message") or "")
            if upd_dict.get("updated") is True and _is_full_sha40(new_head):
                _emit(
                    {
                        "status": "已更新分支待CI与重确认",
                        "merged": False,
                        "updated_branch": True,
                        "accepted": True,
                        "retryable": True,
                        "ci_pending": True,
                        "merge_state": "behind",
                        "pr": ex_pr_id,
                        "repo": target_repo,
                        "base_branch": target_base,
                        "previous_head": target_head,
                        "new_head": new_head,
                        "reask_cmd": reask_cmd,
                        "recovery_cmd": rec_cmd_after,
                        "detail": (update_message or f"已将 {target_base} 正向同步至 {baseline_branch}") + "。" + reask_hint,
                        "completed_steps": ["update_mainline_pr_branch"],
                    },
                    scheduler_reason=f"已对 {target_repo} 主干 PR {ex_pr_id} 执行正向同步（{target_head[:8]} -> {new_head[:8]}），待 CI 全绿并重确认新 head 后合入主干。{reask_hint}",
                )
                return 3
            _emit(
                {
                    "status": "同步已受理待回读",
                    "merged": False,
                    "updated_branch": False,
                    "accepted": True,
                    "retryable": True,
                    "ci_pending": False,
                    "merge_state": "behind",
                    "pr": ex_pr_id,
                    "repo": target_repo,
                    "base_branch": target_base,
                    "previous_head": target_head,
                    "new_head": "",
                    "reask_cmd": reask_cmd,
                    "recovery_cmd": rec_cmd_after,
                    "detail": (update_message or f"平台已受理 {ex_pr_id} 的 update-branch（HTTP 202），请稍后回读核实双亲新 head") + "。" + reask_hint,
                    "completed_steps": ["update_mainline_pr_branch_accepted"],
                },
                scheduler_reason=f"平台已受理 {target_repo} 主干 PR {ex_pr_id} 的正向同步请求，新 head 待回读核验后再走重确认与合并。{reask_hint}",
            )
            return 3

        if existing_pr is not None:
            ex_pr_id = str(existing_pr.get("pr") or "")
            state_err = _check_pr_not_blocked_state(existing_pr, pr_id=ex_pr_id, check_conflict=False)
            if state_err is not None:
                raise ValidationError(state_err)
            rec_cmd_ex = _build_mainline_merge_cmd(
                issue_ref, target_repo, pr_id=ex_pr_id, update_branch=False, merge_method=resolved_merge_method,
            )
            merge_state, conflict_files = classify_mainline_pr_merge_state(existing_pr)
            rc_ex_state = _handle_nonclean_merge_state(
                merge_state,
                conflict_files,
                pr_id_str=ex_pr_id,
                recovery_cmd=rec_cmd_ex,
                done_steps=[],
                unknown_detail=f"主干 PR {ex_pr_id} 可合并状态仍在平台异步计算中（merge_state=unknown），拒绝盲合，请稍后重试",
            )
            if rc_ex_state is not None:
                return rc_ex_state
            ci_ok, ci_reason, ci_detail = forge.check_pr_required_ci(
                issue_ref, ml_ua_key, repo=target_repo, pr_id=ex_pr_id, allow_no_ci=allow_no_ci
            )
            if not ci_ok:
                if ci_reason == CI_PENDING_REASON:
                    _emit(
                        {
                            "status": "等待CI",
                            "merged": False,
                            "ci_pending": True,
                            "retryable": True,
                            "pr": ex_pr_id,
                            "repo": target_repo,
                            "head": target_head,
                            "reason": ci_reason,
                            "detail": ci_detail,
                            "recovery_cmd": rec_cmd_ex,
                            "completed_steps": [],
                        }
                    )
                    return 3
                if ci_reason == "缺必需的 CI 结果":
                    grace = resolve_ci_pending_grace_seconds_for_issue(config, issue_ref)
                    created_dt = _parse_iso_dt(existing_pr.get("created_at")) if grace > 0 else None
                    if grace > 0 and created_dt is not None and (_now_utc() - created_dt).total_seconds() < grace:
                        _emit(
                            {
                                "status": "等待CI",
                                "merged": False,
                                "ci_pending": True,
                                "ci_grace_wait": True,
                                "retryable": True,
                                "grace_seconds": grace,
                                "pr": ex_pr_id,
                                "repo": target_repo,
                                "head": target_head,
                                "reason": ci_reason,
                                "detail": ci_detail,
                                "recovery_cmd": rec_cmd_ex,
                                "completed_steps": [],
                            }
                        )
                        return 3
                raise ValidationError(f"主干 PR {ex_pr_id} 必需 CI 校验未通过（{ci_reason}）：{ci_detail}")

        # ------------------------------------------------------------------
        # Stage B Step B1: Create mainline PR if absent (zero local-path leaks, no auto-close)
        # ------------------------------------------------------------------
        completed_steps: list[str] = []
        if existing_pr is None:
            pr_title = f"[Loop] 合并主分支：{issue['title']} ({issue_ref})"
            pr_body = (
                f"Loop: {issue_ref}\n\n"
                f"由授权确认 `{confirm_rec['key']}` 触发的受控主干合并 PR（`{baseline_branch}` -> `{target_base}`）。"
            )
            hit_ac = find_pr_auto_close_match(pr_title) or find_pr_auto_close_match(pr_body)
            if hit_ac is not None:
                raise ValidationError(
                    f"主干 PR 标题或正文命中自动关单关键词 {hit_ac!r}，已拦截（远端零写入）"
                )
            assert_no_remote_local_path_leaks(
                {"pr_title": pr_title, "pr_body": pr_body},
                guard=outbound_guard(config, target_repo),
                context=f"创建主干 PR {target_repo} ({issue_ref})",
            )
            base_rec_cmd = _build_mainline_merge_cmd(
                issue_ref, target_repo, update_branch=False, merge_method=resolved_merge_method,
            )
            try:
                created_pr = forge.create_mainline_pr(
                    target_repo,
                    head_branch=baseline_branch,
                    base_branch=target_base,
                    allowed_base_branch=allowed_base,
                    title=pr_title,
                    body=pr_body,
                )
            except (ForgeNetworkError, ForgeRateLimitError) as exc:
                if getattr(exc, "sent", None) is False:
                    _emit(
                        {
                            "status": "待重试",
                            "merged": False,
                            "retryable": True,
                            "repo": target_repo,
                            "head": target_head,
                            "completed_steps": [],
                            "recovery_cmd": base_rec_cmd,
                            "detail": f"连接阶段失败（未创建主干 PR）：{exc}",
                        }
                    )
                    return 3
                # Response timeout after request may have landed: deduplicate in the SAME call!
                recovered_pr: dict[str, Any] | None = None
                try:
                    dedup_cands = [
                        p
                        for p in forge.find_prs(
                            target_repo, head_branch=baseline_branch, base_branch=target_base, state="open"
                        )
                        if isinstance(p, dict)
                        and p.get("same_repo") is not False
                        and p.get("is_fork") is not True
                        and str(p.get("head") or "") == target_head
                    ]
                    if len(dedup_cands) == 1:
                        recovered_pr = dedup_cands[0]
                except ForgeError:
                    recovered_pr = None
                if recovered_pr is None:
                    _emit(
                        {
                            "status": "待重试",
                            "merged": False,
                            "retryable": True,
                            "repo": target_repo,
                            "head": target_head,
                            "completed_steps": [],
                            "recovery_cmd": base_rec_cmd,
                            "detail": f"创建主干 PR 响应超时，同次查重未定位到唯一开放 PR：{exc}",
                        }
                    )
                    return 3
                created_pr = recovered_pr
            completed_steps.append("create_mainline_pr")
            target_pr = created_pr
            target_pr_id = str(created_pr["pr"])
            rec_cmd = _build_mainline_merge_cmd(
                issue_ref, target_repo, pr_id=target_pr_id, update_branch=False, merge_method=resolved_merge_method,
            )

            if str(created_pr.get("head") or "") != target_head:
                raise CommitStageError(
                    f"已创建主干 PR {target_pr_id}，但平台返回 head {created_pr.get('head')!r} != 授权快照 {target_head!r}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id},
                )
            ci_ok, ci_reason, ci_detail = forge.check_pr_required_ci(
                issue_ref, ml_ua_key, repo=target_repo, pr_id=target_pr_id, allow_no_ci=allow_no_ci
            )
            if not ci_ok:
                if ci_reason == CI_PENDING_REASON:
                    _emit(
                        {
                            "status": "等待CI",
                            "merged": False,
                            "ci_pending": True,
                            "retryable": True,
                            "pr": target_pr_id,
                            "repo": target_repo,
                            "head": target_head,
                            "reason": ci_reason,
                            "detail": ci_detail,
                            "completed_steps": completed_steps,
                            "recovery_cmd": rec_cmd,
                        }
                    )
                    return 3
                if ci_reason == "缺必需的 CI 结果":
                    grace = resolve_ci_pending_grace_seconds_for_issue(config, issue_ref)
                    if grace > 0:
                        _emit(
                            {
                                "status": "等待CI",
                                "merged": False,
                                "ci_pending": True,
                                "ci_grace_wait": True,
                                "retryable": True,
                                "grace_seconds": grace,
                                "pr": target_pr_id,
                                "repo": target_repo,
                                "head": target_head,
                                "reason": ci_reason,
                                "detail": ci_detail,
                                "completed_steps": completed_steps,
                                "recovery_cmd": rec_cmd,
                            }
                        )
                        return 3
                raise CommitStageError(
                    f"已创建主干 PR {target_pr_id}，但必需 CI 校验未通过（{ci_reason}）：{ci_detail}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id, "reason": ci_reason},
                )
        else:
            target_pr = existing_pr
            target_pr_id = str(existing_pr["pr"])
            rec_cmd = _build_mainline_merge_cmd(
                issue_ref, target_repo, pr_id=target_pr_id, update_branch=False, merge_method=resolved_merge_method,
            )

        # ------------------------------------------------------------------
        # Stage B Step B2: Final pre-merge PR re-read + `prepared` pending
        # + exact-SHA `merge_mainline_pr` + upgrade to `executed_verified`
        # ------------------------------------------------------------------
        reread_pr = _lookup_pr_by_id(forge, issue_ref, ml_ua_key, target_repo, target_pr_id)
        if not isinstance(reread_pr, dict):
            if completed_steps:
                raise CommitStageError(
                    f"合并前最后回读主干 PR {target_pr_id} 失败（不存在）",
                    exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id},
                )
            raise ValidationError(f"合并前最后回读主干 PR {target_pr_id} 失败（不存在）")
        reread_err = _check_pr_not_blocked_state(reread_pr, pr_id=target_pr_id, check_conflict=False)
        if reread_err is None and (
            reread_pr.get("same_repo") is False
            or reread_pr.get("is_fork") is True
            or str(reread_pr.get("head_branch") or "") != baseline_branch
            or str(reread_pr.get("base_branch") or "") != target_base
            or str(reread_pr.get("head") or "") != target_head
        ):
            reread_err = f"合并前最后回读主干 PR {target_pr_id} 目标或 head 发生漂移"
        if reread_err is not None:
            if completed_steps:
                raise CommitStageError(
                    reread_err, exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id},
                )
            raise ValidationError(reread_err)
        reread_state, reread_conflict_files = classify_mainline_pr_merge_state(reread_pr)
        rc_reread = _handle_nonclean_merge_state(
            reread_state,
            reread_conflict_files,
            pr_id_str=target_pr_id,
            recovery_cmd=rec_cmd,
            done_steps=completed_steps,
            unknown_detail=f"合并前最后回读主干 PR {target_pr_id} 可合并状态仍在计算中（merge_state=unknown），拒绝盲合",
        )
        if rc_reread is not None:
            return rc_reread

        def _wait_for_final_ci(detail: str) -> int:
            _emit(
                {
                    "status": "等待CI",
                    "merged": False,
                    "ci_pending": True,
                    "retryable": True,
                    "pr": target_pr_id,
                    "repo": target_repo,
                    "head": target_head,
                    "reason": CI_PENDING_REASON,
                    "detail": detail,
                    "completed_steps": completed_steps,
                    "recovery_cmd": rec_cmd,
                }
            )
            return 3

        ci_ok_final, ci_reason_final, ci_detail_final = forge.check_pr_required_ci(
            issue_ref, ml_ua_key, repo=target_repo, pr_id=target_pr_id, allow_no_ci=allow_no_ci
        )
        if not ci_ok_final:
            if ci_reason_final == CI_PENDING_REASON:
                return _wait_for_final_ci(ci_detail_final)
            if completed_steps:
                raise CommitStageError(
                    f"合并前最后复核主干 PR {target_pr_id} CI 失败（{ci_reason_final}）：{ci_detail_final}",
                    exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id, "reason": ci_reason_final},
                )
            raise ValidationError(f"合并前最后复核主干 PR {target_pr_id} CI 失败（{ci_reason_final}）：{ci_detail_final}")

        ci_evidence = {}
        if allow_no_ci and ALLOW_NO_CI_DETAIL_MARKER in ci_detail_final:
            ci_evidence = {"allow_no_ci": True, "ci_detail": ci_detail_final}
        method_hint = resolved_merge_method or "squash"
        pending_store.save_mainline(
            issue_ref,
            repo=target_repo,
            pr_id=target_pr_id,
            expected_head=target_head,
            expected_base_branch=target_base,
            phase="prepared",
            confirm_key=str(confirm_rec["key"]),
            confirm_cid=confirm_cid,
            merge_method=method_hint,
        )

        try:
            merge_res = forge.merge_mainline_pr(
                issue_ref,
                repo=target_repo,
                pr_id=target_pr_id,
                expected_head=target_head,
                expected_base_branch=target_base,
                allowed_base_branch=allowed_base,
                allow_auto_merge=False,
                allow_merge_queue=False,
                merge_method=resolved_merge_method,
                confirm_cid=confirm_cid,
            )
        except (ForgeNetworkError, ForgeRateLimitError) as exc:
            if getattr(exc, "sent", None) is False:
                pending_store.clear(issue_ref, ml_ua_key)
                _emit(
                    {
                        "status": "待重试",
                        "merged": False,
                        "retryable": True,
                        "pr": target_pr_id,
                        "repo": target_repo,
                        "head": target_head,
                        "detail": f"连接阶段失败（未发送主干合并请求）：{exc}",
                        "completed_steps": completed_steps,
                        "recovery_cmd": rec_cmd,
                    }
                )
                return 3
            # Request sent or unknown delivery -> keep `prepared` pending on disk for safe recovery!
            _emit(
                {
                    "status": "待决",
                    "merged": False,
                    "retryable": True,
                    "pr": target_pr_id,
                    "repo": target_repo,
                    "head": target_head,
                    "detail": f"主干合并请求结果未明（已保留 prepared 待决记录）：{exc}",
                    "completed_steps": completed_steps,
                    "recovery_cmd": rec_cmd,
                }
            )
            return 3
        except (ForgeConflictError, ForgeNotFoundError, ForgeError) as exc:
            pending_store.clear(issue_ref, ml_ua_key)
            if completed_steps:
                raise CommitStageError(
                    f"主干合并失败（{target_pr_id}）：{exc}",
                    exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id},
                    cause=exc,
                ) from exc
            raise ValidationError(f"主干合并失败（{target_pr_id}）：{exc}") from exc

        if not (merge_res.status == "merged" and merge_res.merged is True):
            res_merge_state = str(getattr(merge_res, "merge_state", "") or "").strip().lower()
            if res_merge_state in {"conflict", "behind", "unknown", "ci_still_running"}:
                pending_store.clear(issue_ref, ml_ua_key)
                if res_merge_state == "ci_still_running":
                    return _wait_for_final_ci(merge_res.detail)
                res_cf = list(getattr(merge_res, "conflict_files", ()) or ())
                rc_adapter_state = _handle_nonclean_merge_state(
                    res_merge_state,
                    res_cf,
                    pr_id_str=target_pr_id,
                    recovery_cmd=rec_cmd,
                    done_steps=completed_steps,
                    unknown_detail=merge_res.detail or f"合并前最终核验主干 PR {target_pr_id} 可合并状态仍在计算中（merge_state=unknown），未发送合并请求",
                )
                if rc_adapter_state is not None:
                    return rc_adapter_state
            if merge_res.status in {"queued_or_deferred", "unknown_outcome"}:
                _emit(
                    {
                        "status": "待决",
                        "merged": False,
                        "retryable": True,
                        "pr": target_pr_id,
                        "repo": target_repo,
                        "head": target_head,
                        "detail": merge_res.detail or f"主干合并结果未明（{merge_res.status}）",
                        "completed_steps": completed_steps,
                        "recovery_cmd": rec_cmd,
                    }
                )
                return 3
            pending_store.clear(issue_ref, ml_ua_key)
            msg = merge_res.detail or f"主干 PR {target_pr_id} 合并被拒绝（{merge_res.status}）"
            if completed_steps:
                raise CommitStageError(
                    msg, exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                    details={"completed_steps": completed_steps, "pr": target_pr_id, "status": merge_res.status},
                )
            raise ValidationError(msg)

        # HTTP success confirmed: extract landed_sha & merged_at, immediately upgrade pending to `executed_verified`!
        landed_sha = str(merge_res.landed_sha or "").strip()
        merged_at = str(merge_res.merged_at or "").strip()
        actual_method = str(merge_res.merge_method or method_hint).strip().lower()
        if not _is_full_sha40(landed_sha) or not _parse_iso_dt(merged_at):
            post_pr = _lookup_pr_by_id(forge, issue_ref, ml_ua_key, target_repo, target_pr_id)
            if isinstance(post_pr, dict):
                if not _is_full_sha40(landed_sha):
                    landed_sha = _resolve_live_pr_landed_sha(
                        forge,
                        platform=target_platform,
                        repo=target_repo,
                        pr_id=target_pr_id,
                        baseline_branch=baseline_branch,
                        expected_base=target_base,
                        live_pr=post_pr,
                        live_head=str(post_pr.get("head") or target_head).strip(),
                    )
                if not _parse_iso_dt(merged_at):
                    merged_at = str(post_pr.get("merged_at") or "").strip()
        if not _is_full_sha40(landed_sha) or not _parse_iso_dt(merged_at):
            raise CommitStageError(
                f"主干 PR {target_pr_id} 已合并但未能取得完整 landed_sha 或 merged_at 执行凭据",
                exit_code=4, stage="B", issue_ref=issue_ref, recovery=rec_cmd,
                details={"completed_steps": completed_steps, "pr": target_pr_id},
            )

        completed_steps.append("merge_mainline_pr")
        try:
            pending_store.save_mainline(
                issue_ref,
                repo=target_repo,
                pr_id=target_pr_id,
                expected_head=target_head,
                expected_base_branch=target_base,
                phase="executed_verified",
                confirm_key=str(confirm_rec["key"]),
                confirm_cid=confirm_cid,
                merge_method=actual_method,
                landed_sha=landed_sha,
                merged_at=merged_at,
                **ci_evidence,
            )
        except OSError as exc:
            raise CommitStageError(
                f"阶段 B 主干合并已成功（{target_pr_id} @ {landed_sha}），但升级本地 executed_verified 待决凭据失败：{exc}",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                recovery=rec_cmd,
                details={
                    "completed_steps": completed_steps,
                    "pr": target_pr_id,
                    "landed_sha": landed_sha,
                    "merged_at": merged_at,
                    "merge_method": actual_method,
                    **ci_evidence,
                },
                cause=exc,
            ) from exc

        # ------------------------------------------------------------------
        # Stage B Step B3: Persist MergeWitnessStore & clear MergePendingStore
        # ------------------------------------------------------------------
        try:
            witness_store.save(
                issue_ref,
                ml_ua_key,
                repo=target_repo,
                pr_id=target_pr_id,
                head=target_head,
                base_branch=target_base,
                confirm_cid=confirm_cid,
                merged_at=merged_at,
                landed_sha=landed_sha,
                baseline_tip_sha=target_head,
                merge_method=actual_method,
                confirm_key=str(confirm_rec["key"]),
                expected_head=target_head,
                expected_base_branch=target_base,
                **ci_evidence,
            )
        except OSError as exc:
            raise CommitStageError(
                f"阶段 B 主干合并已成功（{target_pr_id} @ {landed_sha}），但落盘本地执行见证失败：{exc}（已保留 executed_verified 待决凭据）",
                exit_code=4,
                stage="B",
                issue_ref=issue_ref,
                recovery=rec_cmd,
                details={"completed_steps": completed_steps, "pr": target_pr_id, "landed_sha": landed_sha},
                cause=exc,
            ) from exc

        pending_store.clear(issue_ref, ml_ua_key)
        completed_steps.append("save_mainline_witness")

        # ------------------------------------------------------------------
        # Stage C: Non-fatal derived view refresh & structured JSON output
        # ------------------------------------------------------------------
        sync_warn = _try_nonfatal_sync(forge, issue_ref, owner, config=config, write_log=wl_store)
        out_ok: dict[str, Any] = {
            "status": "已合并",
            "merged": True,
            "delegated": True,
            "pr": target_pr_id,
            "repo": target_repo,
            "head": target_head,
            "landed_sha": landed_sha,
            "merge_method": actual_method,
            **ci_evidence,
            "witness_path": str(witness_store.path_for(issue_ref, ml_ua_key)),
            "completed_steps": completed_steps,
        }
        if sync_warn:
            out_ok["sync_warning"] = sync_warn
        _emit(out_ok, scheduler_reason=f"已完成 {target_repo} 受控主干合并（{target_pr_id} @ {landed_sha[:8]}），可推进收尾")
        return 0
