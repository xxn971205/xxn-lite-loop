"""Unified session context resolution (PR-1.1a..PR-1.1c).

Residual-risk boundary (D2.5):
- This module seals the "unit worktree treated as an external terminal" gap by rejecting
  management writes from any linked worktree (`claimed_worktree` / `unclaimed_linked_worktree` /
  `corrupt_claim_marker`) and by requiring explicit repository registration (`_repos_source == "explicit"`)
  plus the static `(command + args) -> role` table (`role_table.py`) under `registered_main_checkout`
  (where `user_authorized=False`).
- It does NOT claim to completely seal a session that manually `cd`s back into a registered main
  checkout directory; that residual risk is backstopped by remote branch protection, exact head SHA
  merge verification, and explicit user confirmation records (`confirm` / `plan_sha256` approval).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .claim_marker import WorktreeInspection, format_worktree_refusal_message, inspect_linked_worktree
from .forge_remote import parse_git_remote_url
from .paths import (
    WorkdirContext,
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    classify_loop_workdir,
    is_path_within_session_root,
)
from .role_table import resolve_main_checkout_command_role

__all__ = [
    "SessionContext",
    "SessionContextKind",
    "classify_path_context",
    "detect_registered_main_checkout",
    "format_worktree_refusal",
    "require_legacy_workdir_session",
    "require_partner_or_outside_session",
    "resolve_follow_session",
    "resolve_management_caller_ctx",
    "resolve_retro_redact_session",
    "resolve_session_context",
]

SessionContextKind = Literal[
    "legacy_role",
    "legacy_unit",
    "in_loop_home_invalid_role",
    "claimed_worktree",
    "corrupt_claim_marker",
    "unclaimed_linked_worktree",
    "registered_main_checkout",
    "unclaimed_outside",
]

_WORKTREE_KINDS: frozenset[str] = frozenset(
    {"claimed_worktree", "corrupt_claim_marker", "unclaimed_linked_worktree"}
)


@dataclass(frozen=True)
class SessionContext:
    kind: SessionContextKind
    path: str
    role: str | None = None
    unit_id: str | None = None
    attempt: int | None = None
    issue_ref: str | None = None
    part_repo: str | None = None
    claim_id: str | None = None
    workdir_ctx: WorkdirContext | None = None
    worktree: WorktreeInspection | None = None
    main_checkout: str | None = None
    error: str | None = None
    is_windows: bool = False
    session_root_path: str | None = None
    user_authorized: bool = False


def _canon_fs_str(raw: str | Path) -> str:
    try:
        resolved = os.path.realpath(str(raw))
    except OSError:
        resolved = os.path.abspath(str(raw))
    return os.path.normcase(resolved)


def _find_non_worktree_git_root(path: str | Path) -> Path | None:
    """Walk upward from `path` to the nearest non-worktree Git checkout root (`.git` dir or non-commondir `.git` file)."""
    try:
        cur = Path(os.path.realpath(str(path)))
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate
        if dot_git.is_file():
            try:
                first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if not first_line.lower().startswith("gitdir:"):
                return None
            target_raw = first_line.split(":", 1)[1].strip()
            if not target_raw:
                return None
            gd = Path(target_raw)
            if not gd.is_absolute():
                gd = candidate / gd
            if (gd / "commondir").exists():
                return None
            return candidate
    return None


def _read_raw_origin_url(repo_root: Path) -> str | None:
    """Read raw configured `remote.origin.url` without `insteadOf` rewriting (supports offline GitLab tests)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    return url or None


def _normalize_http_host(raw_host: str, *, scheme: str = "https") -> str:
    text = raw_host.strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if scheme == "https" and text.endswith(":443"):
        return text[:-4]
    if scheme == "http" and text.endswith(":80"):
        return text[:-3]
    return text


def _split_host_port(host_text: str, *, default_port: int) -> tuple[str, int] | None:
    text = host_text.strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if not text:
        return None
    if ":" in text and not text.endswith("]"):
        h, p = text.rsplit(":", 1)
        if not p.isdigit():
            return None
        return h, int(p)
    return text, default_port


def _parse_optional_port(raw_port: Any) -> int | None:
    if isinstance(raw_port, int) and not isinstance(raw_port, bool) and raw_port > 0:
        return raw_port
    if isinstance(raw_port, str) and raw_port.strip().isdigit():
        val = int(raw_port.strip())
        return val if val > 0 else None
    return None


def _origin_host_matches(
    raw_url: str,
    parsed_host: str,
    parsed_scheme: str,
    expected_host: str | None,
    *,
    expected_ssh_host: str | None = None,
    expected_ssh_port: int | None = None,
) -> bool:
    if not expected_host or not expected_host.strip():
        return True
    exp = _normalize_http_host(expected_host, scheme=parsed_scheme)
    if not exp:
        return True
    url_low = raw_url.strip().lower()
    is_ssh = url_low.startswith("ssh://") or "://" not in url_low
    if is_ssh:
        origin_hp = _split_host_port(parsed_host, default_port=22)
        if origin_hp is None:
            return False
        origin_hostname, origin_port = origin_hp
        exp_hostname = exp.split(":", 1)[0]
        exp_http_port = int(exp.split(":", 1)[1]) if ":" in exp and exp.split(":", 1)[1].isdigit() else None
        if expected_ssh_host and expected_ssh_host.strip():
            ssh_hp = _split_host_port(expected_ssh_host, default_port=expected_ssh_port or 22)
            if ssh_hp is None:
                return False
            return origin_hostname == ssh_hp[0] and origin_port == ssh_hp[1]
        if expected_ssh_port is not None:
            return origin_hostname == exp_hostname and origin_port == expected_ssh_port
        if origin_hostname != exp_hostname:
            return False
        # Without explicit ssh_host/ssh_port, allow standard SSH port 22 (SCP or ssh://...:22)
        # or an explicit port matching expected_host; fail-closed on unconfigured custom SSH ports.
        return origin_port == 22 or (exp_http_port is not None and origin_port == exp_http_port)
    return _normalize_http_host(parsed_host, scheme=parsed_scheme) == exp


def detect_registered_main_checkout(
    path: str | Path,
    config: Mapping[str, Any] | None,
) -> tuple[str, str] | None:
    """D2.2: Return `(repo_slug, checkout_root)` iff `config['_repos_source'] == 'explicit'` AND `path`
    resides inside a non-worktree Git checkout matching configured `local_path`/`repo_dirs` or `repos`."""
    if not isinstance(config, Mapping) or config.get("_repos_source") != "explicit":
        return None
    repo_root = _find_non_worktree_git_root(path)
    if repo_root is None:
        return None
    canon_root = _canon_fs_str(repo_root)

    explicit_repos: dict[str, str] = {}
    raw_repos = config.get("repos")
    if isinstance(raw_repos, list):
        for r in raw_repos:
            if isinstance(r, str) and r.strip():
                slug = r.strip()
                explicit_repos[slug.lower()] = slug
    repos_cfg = config.get("repos_config")
    if isinstance(repos_cfg, Mapping):
        for r in repos_cfg:
            if isinstance(r, str) and r.strip():
                slug = r.strip()
                explicit_repos.setdefault(slug.lower(), slug)
    if not explicit_repos:
        return None

    # Match 1: explicit `repos_config[slug].(local_path|path|dir)` or `repo_dirs[slug]`
    if isinstance(repos_cfg, Mapping):
        for slug, entry in repos_cfg.items():
            if not isinstance(slug, str) or not slug.strip() or not isinstance(entry, Mapping):
                continue
            for key in ("local_path", "path", "dir"):
                lp = entry.get(key)
                if isinstance(lp, str) and lp.strip() and _canon_fs_str(lp.strip()) == canon_root:
                    return explicit_repos.get(slug.strip().lower(), slug.strip()), str(repo_root)
    repo_dirs = config.get("repo_dirs")
    if isinstance(repo_dirs, Mapping):
        for slug, lp in repo_dirs.items():
            if isinstance(slug, str) and slug.strip() and isinstance(lp, str) and lp.strip():
                if _canon_fs_str(lp.strip()) == canon_root:
                    return explicit_repos.get(slug.strip().lower(), slug.strip()), str(repo_root)

    # Match 2: raw `remote.origin.url` repo slug (and configured host when present)
    raw_origin = _read_raw_origin_url(repo_root)
    if not raw_origin:
        return None
    parsed = parse_git_remote_url(raw_origin, require_repo=True)
    if parsed is None or not parsed.repo:
        return None
    matched_slug = explicit_repos.get(parsed.repo.strip().lower())
    if matched_slug is None:
        return None

    expected_host: str | None = None
    expected_ssh_host: str | None = None
    expected_ssh_port: int | None = None
    if isinstance(repos_cfg, Mapping):
        rc_entry = repos_cfg.get(matched_slug)
        if not isinstance(rc_entry, Mapping):
            rc_entry = next(
                (v for k, v in repos_cfg.items() if isinstance(k, str) and k.strip().lower() == matched_slug.lower() and isinstance(v, Mapping)),
                None,
            )
        if isinstance(rc_entry, Mapping):
            if isinstance(rc_entry.get("host"), str) and rc_entry["host"].strip():
                expected_host = rc_entry["host"].strip()
            if isinstance(rc_entry.get("ssh_host"), str) and rc_entry["ssh_host"].strip():
                expected_ssh_host = rc_entry["ssh_host"].strip()
            expected_ssh_port = _parse_optional_port(rc_entry.get("ssh_port"))
    if expected_host is None and isinstance(config.get("host"), str) and config["host"].strip():
        expected_host = config["host"].strip()
    if expected_ssh_host is None and isinstance(config.get("ssh_host"), str) and config["ssh_host"].strip():
        expected_ssh_host = config["ssh_host"].strip()
    if expected_ssh_port is None:
        expected_ssh_port = _parse_optional_port(config.get("ssh_port"))

    if not _origin_host_matches(
        raw_origin,
        parsed.host,
        parsed.scheme,
        expected_host,
        expected_ssh_host=expected_ssh_host,
        expected_ssh_port=expected_ssh_port,
    ):
        return None
    return matched_slug, str(repo_root)


def classify_path_context(
    path: str | None,
    *,
    config: Mapping[str, Any] | None = None,
) -> SessionContext:
    """Classify a single directory path without loosening legacy `<loop_home>` boundaries.

    Legacy `<loop_home>/roles/*` and `<loop_home>/work/*` take precedence so existing v3
    worktrees inside `<loop_home>/work/` remain classified as legacy unit sessions.
    Paths outside `<loop_home>` are inspected for Git linked worktrees (`<gitdir>/commondir`)
    and `<gitdir>/xxn-loop.json` claim markers.
    """
    raw_path = "" if path is None else str(path)
    cls = classify_loop_workdir(path)
    if cls.state == "valid_role" and cls.context is not None:
        wctx = cls.context
        kind: SessionContextKind = "legacy_unit" if wctx.unit_id is not None else "legacy_role"
        return SessionContext(
            kind=kind,
            path=raw_path,
            role=wctx.role,
            unit_id=wctx.unit_id,
            attempt=wctx.attempt,
            issue_ref=wctx.issue_ref,
            part_repo=wctx.part_repo,
            workdir_ctx=wctx,
            is_windows=wctx.is_windows,
            user_authorized=(kind == "legacy_role" and wctx.role == "搭档"),
        )
    if cls.state == "in_loop_home_invalid_role":
        return SessionContext(
            kind="in_loop_home_invalid_role",
            path=raw_path,
            is_windows=cls.is_windows,
        )

    insp = inspect_linked_worktree(path)
    if insp.state == "claimed_worktree" and insp.marker is not None:
        m = insp.marker
        return SessionContext(
            kind="claimed_worktree",
            path=raw_path,
            role=m.role,
            unit_id=m.unit_id,
            attempt=m.attempt,
            issue_ref=m.issue_ref,
            part_repo=m.repo,
            claim_id=m.claim_id,
            worktree=insp,
            main_checkout=insp.main_checkout,
            is_windows=(os.name == "nt"),
        )
    if insp.state == "corrupt_claim_marker":
        return SessionContext(
            kind="corrupt_claim_marker",
            path=raw_path,
            worktree=insp,
            main_checkout=insp.main_checkout,
            error=insp.error or "认领标记已损坏",
            is_windows=(os.name == "nt"),
        )
    if insp.state == "unclaimed_linked_worktree":
        return SessionContext(
            kind="unclaimed_linked_worktree",
            path=raw_path,
            worktree=insp,
            main_checkout=insp.main_checkout,
            is_windows=(os.name == "nt"),
        )
    if config is not None and raw_path:
        reg = detect_registered_main_checkout(raw_path, config)
        if reg is not None:
            reg_repo, reg_root = reg
            return SessionContext(
                kind="registered_main_checkout",
                path=raw_path,
                part_repo=reg_repo,
                main_checkout=reg_root,
                is_windows=(os.name == "nt"),
                user_authorized=False,
            )
    return SessionContext(
        kind="unclaimed_outside",
        path=raw_path,
        is_windows=(os.name == "nt"),
        user_authorized=False,
    )


def format_worktree_refusal(ctx: SessionContext, *, action_label: str) -> str:
    """Format an actionable Chinese refusal message; always include `main_checkout` per D2.4."""
    if ctx.worktree is not None:
        return format_worktree_refusal_message(ctx.worktree, action_label=action_label, fallback_path=ctx.path)
    synthetic = WorktreeInspection(
        state=ctx.kind if ctx.kind in _WORKTREE_KINDS else "unclaimed_linked_worktree",  # type: ignore[arg-type]
        worktree_root=ctx.path,
        main_checkout=ctx.main_checkout,
        error=ctx.error,
    )
    return format_worktree_refusal_message(synthetic, action_label=action_label, fallback_path=ctx.path)


def resolve_session_context(
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    require_cwd_in_session_root: bool = False,
    require_session_root_in_loop: bool = False,
) -> SessionContext:
    """Resolve effective session context with double-layer `XXN_LOOP_SESSION_ROOT` + `cwd` tightening."""
    use_patched = env is not None and env is not os.environ
    prev_env = os.environ.copy() if use_patched else None
    if use_patched:
        assert env is not None
        os.environ.clear()
        os.environ.update(dict(env))
    try:
        env_map = os.environ
        eff_cwd = os.getcwd() if cwd is None else cwd

        if "XXN_LOOP_SESSION_ROOT" in env_map:
            if env_map.get("XXN_LOOP_HOME") == "":
                raise ValueError("已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串（I5）")
            active_loop_home()
            raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
            if not _is_valid_abs_session_root_syntax(raw_sr):
                raise ValueError(
                    f"XXN_LOOP_SESSION_ROOT 语法非法（须为规范绝对路径且不含首尾空白）：{raw_sr!r}（I5）"
                )
            sr_ctx = classify_path_context(raw_sr, config=config)
            cwd_ctx = classify_path_context(eff_cwd, config=config)

            if sr_ctx.kind == "corrupt_claim_marker":
                return sr_ctx
            if cwd_ctx.kind == "corrupt_claim_marker":
                return cwd_ctx

            if sr_ctx.kind == "claimed_worktree":
                main_checkout = sr_ctx.main_checkout or cwd_ctx.main_checkout
                main_hint = f"（主检出目录：{main_checkout}）" if main_checkout else ""
                if cwd_ctx.kind in {"legacy_role", "legacy_unit", "in_loop_home_invalid_role"}:
                    raise ValueError(
                        f"当前工作目录落入 Loop 根目录内，与已认领 worktree 会话启动根冲突{main_hint}，拒绝操作（I5）"
                    )
                if cwd_ctx.kind == "claimed_worktree" and cwd_ctx.claim_id != sr_ctx.claim_id:
                    raise ValueError(
                        f"当前工作目录认领（{cwd_ctx.claim_id}）与会话启动根认领（{sr_ctx.claim_id}）不一致{main_hint}，拒绝操作（I5）"
                    )
                return SessionContext(**{**sr_ctx.__dict__, "session_root_path": raw_sr})

            if sr_ctx.kind == "in_loop_home_invalid_role":
                return SessionContext(**{**sr_ctx.__dict__, "session_root_path": raw_sr})

            if sr_ctx.kind in {"legacy_role", "legacy_unit"}:
                if cwd_ctx.kind in _WORKTREE_KINDS:
                    return cwd_ctx
                if cwd_ctx.kind in {"legacy_role", "legacy_unit", "in_loop_home_invalid_role"}:
                    if cwd_ctx.kind == "in_loop_home_invalid_role" or cwd_ctx.workdir_ctx is None:
                        raise ValueError("当前工作目录位于 Loop 根目录内但非合法角色目录，与会话启动根不一致，拒绝操作（I5）")
                    ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_ctx.workdir_ctx)
                    if not ok_sub:
                        raise ValueError(err_msg)
                    return SessionContext(**{**cwd_ctx.__dict__, "session_root_path": raw_sr})
                if require_cwd_in_session_root:
                    raise ValueError(f"当前工作目录 {eff_cwd!r} 不在会话启动根目录 {raw_sr!r} 子树内，拒绝操作（I5）")
                return SessionContext(**{**sr_ctx.__dict__, "session_root_path": raw_sr})

            if sr_ctx.kind == "unclaimed_linked_worktree":
                if cwd_ctx.kind == "claimed_worktree":
                    return cwd_ctx
                if cwd_ctx.kind in {"legacy_role", "legacy_unit", "in_loop_home_invalid_role"}:
                    main_hint = f"（主检出目录：{sr_ctx.main_checkout}）" if sr_ctx.main_checkout else ""
                    raise ValueError(
                        f"会话启动根位于未认领的 Git linked worktree{main_hint}，禁止切入 Loop 根目录内目录操作（I5）"
                    )
                return SessionContext(**{**sr_ctx.__dict__, "session_root_path": raw_sr})

            if sr_ctx.kind == "registered_main_checkout":
                if cwd_ctx.kind in _WORKTREE_KINDS:
                    return cwd_ctx
                if cwd_ctx.kind in {"legacy_role", "legacy_unit", "in_loop_home_invalid_role"}:
                    raise ValueError("会话启动根位于已登记主检出目录，禁止切入 Loop 根目录内目录操作（I5）")
                if cwd_ctx.kind == "registered_main_checkout":
                    return SessionContext(**{**cwd_ctx.__dict__, "session_root_path": raw_sr})
                if require_cwd_in_session_root:
                    return cwd_ctx
                return SessionContext(**{**sr_ctx.__dict__, "session_root_path": raw_sr})

            # sr_ctx is unclaimed_outside: tighten with cwd_ctx (never escalate into Loop home or registered_main_checkout)
            if cwd_ctx.kind in _WORKTREE_KINDS:
                return cwd_ctx
            if require_session_root_in_loop:
                raise ValueError(f"XXN_LOOP_SESSION_ROOT={raw_sr!r} 不在合法 Loop 角色或单元目录下，拒绝写入（I5）")
            if cwd_ctx.kind in {
                "legacy_role",
                "legacy_unit",
                "in_loop_home_invalid_role",
                "registered_main_checkout",
            }:
                raise ValueError(
                    f"XXN_LOOP_SESSION_ROOT={raw_sr!r} 不在合法 Loop 角色目录或已登记主检出目录下，禁止切入 {eff_cwd!r} 写入（I5）"
                )
            return cwd_ctx

        active_loop_home()
        return classify_path_context(eff_cwd, config=config)
    finally:
        if use_patched and prev_env is not None:
            os.environ.clear()
            os.environ.update(prev_env)


def require_partner_or_outside_session(
    *,
    action_label: str,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    error_cls: type[Exception] = ValueError,
) -> Literal["搭档", "registered_main_checkout", "outside_loop_home"]:
    """Allow legacy `搭档`, `registered_main_checkout` (with `user_authorized=False`), or non-worktree `unclaimed_outside`."""
    try:
        ctx = resolve_session_context(cwd=cwd, env=env, config=config, require_cwd_in_session_root=False)
    except ValueError as exc:
        raise error_cls(f"{exc}，禁止执行 {action_label}") from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label=action_label))
    if ctx.kind == "registered_main_checkout":
        return "registered_main_checkout"
    if ctx.kind == "unclaimed_outside":
        return "outside_loop_home"
    if ctx.kind == "legacy_role" and ctx.role == "搭档":
        return "搭档"
    role_label = ctx.role if ctx.role is not None else "未识别角色"
    raise error_cls(f"受管会话/目录（{role_label}）禁止执行 {action_label}，仅搭档会话或主检出/Loop 外终端允许（I5）")


def resolve_retro_redact_session(
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    error_cls: type[Exception] = ValueError,
) -> tuple[str, Path | None]:
    """Resolve caller role & session root for `loop retro redact --out`; reject linked worktrees."""
    try:
        ctx = resolve_session_context(cwd=cwd, env=env, config=config, require_cwd_in_session_root=False)
    except ValueError as exc:
        raise error_cls(str(exc)) from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label="loop retro redact --out"))
    if ctx.kind == "registered_main_checkout":
        return "搭档", None
    if ctx.kind == "unclaimed_outside":
        return "outside_loop_home", None
    if ctx.kind in {"legacy_role", "legacy_unit"} and ctx.role is not None:
        root_str = ctx.session_root_path if ctx.session_root_path is not None else ctx.path
        return ctx.role, Path(os.path.realpath(root_str))
    raise error_cls("当前目录位于 Loop 根目录内但非合法角色目录，拒绝操作")


def resolve_follow_session(
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    action_label: str = "loop follow",
) -> tuple[str, WorkdirContext | None, str]:
    """Resolve caller context for `loop follow` write/send/media operations; reject linked worktrees."""
    try:
        ctx = resolve_session_context(
            cwd=cwd,
            env=env,
            config=config,
            require_cwd_in_session_root=True,
            require_session_root_in_loop=False,
        )
    except ValueError as exc:
        return "invalid", None, str(exc)

    if ctx.kind in _WORKTREE_KINDS:
        return "invalid", None, format_worktree_refusal(ctx, action_label=action_label)
    if ctx.kind == "registered_main_checkout":
        return (
            "valid_role",
            WorkdirContext(
                role="搭档",
                rel_path="",
                unit_id=None,
                attempt=None,
                issue_ref=None,
                part_repo=ctx.part_repo,
                is_windows=ctx.is_windows,
            ),
            "",
        )
    if ctx.kind == "unclaimed_outside":
        return "outside_loop_home", None, ""
    if ctx.kind in {"legacy_role", "legacy_unit"} and ctx.workdir_ctx is not None:
        return "valid_role", ctx.workdir_ctx, ""
    return "invalid", None, "当前目录位于 Loop 根目录内但非合法角色目录（I5）"


def resolve_management_caller_ctx(
    cwd: str,
    *,
    config: Mapping[str, Any] | None,
    command: str,
    variant: str | None = None,
    action: str | None = None,
    kind: str | None = None,
    result: str | None = None,
    cleanup_obsolete_prs: bool = False,
    adopt_log: bool = False,
    release: bool = False,
    claim: str | None = None,
    action_label: str = "管理命令",
    env: Mapping[str, str] | None = None,
    error_cls: type[Exception] = ValueError,
) -> tuple[WorkdirContext, SessionContext]:
    """D2.2 & D2.3: Resolve management caller context across legacy roles AND `registered_main_checkout`.

    - Legacy `<loop_home>/roles/*` and `<loop_home>/work/*` keep exact existing semantics.
    - Linked worktrees are ALWAYS refused with main-checkout guidance.
    - `registered_main_checkout` (`_repos_source == 'explicit'` + registered `repos`/`local_path`)
      infers its management role ONLY from the static `MAIN_CHECKOUT_COMMAND_ROLE_TABLE` (D2.3),
      rejecting any unlisted combination, with `user_authorized=False`.
    - `unclaimed_outside` ALWAYS refuses writes.
    """
    try:
        ctx = resolve_session_context(
            cwd=cwd,
            env=env,
            config=config,
            require_cwd_in_session_root=True,
            require_session_root_in_loop=False,
        )
    except ValueError as exc:
        raise error_cls(str(exc)) from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label=action_label))
    if command == "merge" and variant == "to-test" and ctx.kind == "legacy_unit":
        raise error_cls("单元会话禁止合入测试分支（I5）")
    if ctx.kind in {"legacy_role", "legacy_unit"} and ctx.workdir_ctx is not None:
        return ctx.workdir_ctx, ctx
    if ctx.kind == "registered_main_checkout":
        inferred = resolve_main_checkout_command_role(
            command,
            variant=variant,
            action=action,
            kind=kind,
            result=result,
            cleanup_obsolete_prs=cleanup_obsolete_prs,
            adopt_log=adopt_log,
            release=release,
            claim=claim,
        )
        if inferred is None:
            raise error_cls(
                f"命令 `{command}` 的当前参数组合不在已登记主检出静态角色表中，拒绝执行 {action_label}（D2.3/I5）"
            )
        wctx = WorkdirContext(
            role=inferred,
            rel_path="",
            unit_id=None,
            attempt=None,
            issue_ref=None,
            part_repo=ctx.part_repo,
            is_windows=ctx.is_windows,
        )
        return wctx, ctx
    raise error_cls(
        f"工作目录 {cwd!r} 既不在 ~/.xxn-loop/ 合法角色目录下，也不是已显式登记的主检出目录（_repos_source='explicit'），拒绝写入（I5/D2.2）"
    )


def require_legacy_workdir_session(
    cwd: str,
    *,
    action_label: str = "写命令",
    env: Mapping[str, str] | None = None,
    error_cls: type[Exception] = ValueError,
) -> WorkdirContext:
    """PR-1.1a tighten-only guard for `_require_workdir_ctx`: still requires legacy roles/work,
    and reports explicit linked-worktree / claim-marker refusal with main checkout path."""
    try:
        ctx = resolve_session_context(
            cwd=cwd,
            env=env,
            require_cwd_in_session_root=True,
            require_session_root_in_loop=True,
        )
    except ValueError as exc:
        raise error_cls(str(exc)) from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label=action_label))
    if ctx.kind in {"legacy_role", "legacy_unit"} and ctx.workdir_ctx is not None:
        return ctx.workdir_ctx
    raise error_cls(
        f"工作目录 {cwd!r} 不在 ~/.xxn-loop/ 合法角色（roles/搭档、roles/调度、roles/巡检）或单元（work/...）目录下，拒绝写入（I5）"
    )
