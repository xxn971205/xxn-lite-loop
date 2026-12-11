"""Unified session context resolution (PR-1.1a: tighten-only over legacy roles/work + linked worktrees)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .claim_marker import WorktreeInspection, format_worktree_refusal_message, inspect_linked_worktree
from .paths import (
    WorkdirContext,
    _is_valid_abs_session_root_syntax,
    active_loop_home,
    classify_loop_workdir,
    is_path_within_session_root,
)

__all__ = [
    "SessionContext",
    "SessionContextKind",
    "classify_path_context",
    "format_worktree_refusal",
    "require_legacy_workdir_session",
    "require_partner_or_outside_session",
    "resolve_follow_session",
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


def classify_path_context(path: str | None) -> SessionContext:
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
    return SessionContext(
        kind="unclaimed_outside",
        path=raw_path,
        is_windows=(os.name == "nt"),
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
            sr_ctx = classify_path_context(raw_sr)
            cwd_ctx = classify_path_context(eff_cwd)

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

            # sr_ctx is unclaimed_outside: tighten with cwd_ctx
            if require_session_root_in_loop and cwd_ctx.kind not in _WORKTREE_KINDS:
                raise ValueError(f"XXN_LOOP_SESSION_ROOT={raw_sr!r} 不在合法 Loop 角色或单元目录下，拒绝写入（I5）")
            return cwd_ctx

        active_loop_home()
        return classify_path_context(eff_cwd)
    finally:
        if use_patched and prev_env is not None:
            os.environ.clear()
            os.environ.update(prev_env)


def require_partner_or_outside_session(
    *,
    action_label: str,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    error_cls: type[Exception] = ValueError,
) -> Literal["搭档", "outside_loop_home"]:
    """Allow only legacy `搭档` or non-worktree `unclaimed_outside`; reject all linked worktrees."""
    try:
        ctx = resolve_session_context(cwd=cwd, env=env, require_cwd_in_session_root=False)
    except ValueError as exc:
        raise error_cls(f"{exc}，禁止执行 {action_label}") from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label=action_label))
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
    error_cls: type[Exception] = ValueError,
) -> tuple[str, Path | None]:
    """Resolve caller role & session root for `loop retro redact --out`; reject linked worktrees."""
    try:
        ctx = resolve_session_context(cwd=cwd, env=env, require_cwd_in_session_root=False)
    except ValueError as exc:
        raise error_cls(str(exc)) from exc

    if ctx.kind in _WORKTREE_KINDS:
        raise error_cls(format_worktree_refusal(ctx, action_label="loop retro redact --out"))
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
    action_label: str = "loop follow",
) -> tuple[str, WorkdirContext | None, str]:
    """Resolve caller context for `loop follow` write/send/media operations; reject linked worktrees."""
    try:
        ctx = resolve_session_context(
            cwd=cwd,
            env=env,
            require_cwd_in_session_root=True,
            require_session_root_in_loop=False,
        )
    except ValueError as exc:
        return "invalid", None, str(exc)

    if ctx.kind in _WORKTREE_KINDS:
        return "invalid", None, format_worktree_refusal(ctx, action_label=action_label)
    if ctx.kind == "unclaimed_outside":
        return "outside_loop_home", None, ""
    if ctx.kind in {"legacy_role", "legacy_unit"} and ctx.workdir_ctx is not None:
        return "valid_role", ctx.workdir_ctx, ""
    return "invalid", None, "当前目录位于 Loop 根目录内但非合法角色目录（I5）"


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
