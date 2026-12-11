"""Shared claim-based unit-session write authorization (PR-1.1b)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .claim_marker import inspect_linked_worktree
from .claim_store import load_claim_index, parse_local_claim_key
from .design_validate import ValidationError
from .paths import WorkdirContext
from .session_context import SessionContext, format_worktree_refusal, resolve_session_context
from .write_log import WriteLogStore, canonicalize_issue_ref

__all__ = [
    "UnitWriteAuth",
    "normalize_claim_arg",
    "resolve_unit_caller_context",
    "verify_active_claim_for_attempt",
]


@dataclass(frozen=True)
class UnitWriteAuth:
    source: Literal["legacy_unit", "claimed_worktree", "light_claim"]
    role: str
    unit_id: str
    attempt: int
    issue_ref: str
    repo: str | None = None
    claim_id: str | None = None
    claim_rec: dict[str, Any] | None = None
    worktree_root: str | None = None
    workdir_ctx: WorkdirContext | None = None
    is_windows: bool = False


def normalize_claim_arg(raw_claim: str | None, *, issue_ref: str | None = None) -> tuple[str | None, str | None]:
    """Parse optional `--claim` into `(scoped_issue_or_None, local_claim_id_or_None)`."""
    if raw_claim is None:
        return None, None
    if not isinstance(raw_claim, str) or not raw_claim.strip():
        raise ValidationError("--claim 必须为非空认领 ID")
    text = raw_claim.strip()
    scoped_issue: str | None = None
    local = text
    if ":claim:" in text and "#" in text.split(":", 1)[0]:
        scoped_issue, local = text.split(":", 1)
    if issue_ref and scoped_issue:
        if canonicalize_issue_ref(scoped_issue).lower() != canonicalize_issue_ref(issue_ref).lower():
            raise ValidationError(f"--claim 所属需求 {scoped_issue!r} 与目标需求 {issue_ref!r} 不一致（I5）")
    if parse_local_claim_key(local) is None:
        raise ValidationError(f"--claim 格式非法：{raw_claim!r}（应为 claim:<单元>#<尝试>:<序号> 或 <仓#号>:claim:...）")
    return scoped_issue, local


def resolve_unit_caller_context(
    cwd: str,
    *,
    claim_arg: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    action_label: str = "写命令",
) -> tuple[SessionContext, str | None]:
    """Resolve caller SessionContext and effective local claim ID (without loosening outside/main-checkout)."""
    try:
        ctx = resolve_session_context(
            cwd=cwd,
            env=env,
            config=config,
            require_cwd_in_session_root=False,
            require_session_root_in_loop=False,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    if ctx.kind == "corrupt_claim_marker":
        raise ValidationError(format_worktree_refusal(ctx, action_label=action_label))
    if ctx.kind == "unclaimed_linked_worktree":
        raise ValidationError(format_worktree_refusal(ctx, action_label=action_label))
    if ctx.kind == "in_loop_home_invalid_role":
        raise ValidationError(
            f"工作目录 {cwd!r} 位于 Loop 根目录内但不是合法角色或单元目录，拒绝执行 {action_label}（I5）"
        )

    if ctx.kind == "legacy_role":
        if claim_arg is not None:
            raise ValidationError(f"角色目录（{ctx.role}）不能借用单元认领 --claim 执行 {action_label}（I5）")
        return ctx, None

    if ctx.kind == "claimed_worktree":
        assert ctx.worktree is not None and ctx.worktree.marker is not None
        marker = ctx.worktree.marker
        _, marked_local = normalize_claim_arg(marker.claim_id, issue_ref=marker.issue_ref)
        assert marked_local is not None
        if claim_arg is not None:
            arg_issue, arg_local = normalize_claim_arg(claim_arg, issue_ref=marker.issue_ref)
            if arg_issue and canonicalize_issue_ref(arg_issue).lower() != canonicalize_issue_ref(marker.issue_ref).lower():
                raise ValidationError(f"--claim 所属需求 {arg_issue!r} 与当前 worktree 标记所属需求 {marker.issue_ref!r} 不一致（I5）")
            if arg_local != marked_local:
                raise ValidationError(
                    f"--claim ({arg_local}) 与当前 worktree 认领标记 ({marked_local}) 不一致（I5）"
                )
        return ctx, f"{marker.issue_ref}:{marked_local}"

    if ctx.kind == "legacy_unit":
        if claim_arg is not None:
            arg_issue, arg_local = normalize_claim_arg(claim_arg, issue_ref=ctx.issue_ref)
            assert arg_local is not None
            return ctx, (f"{arg_issue}:{arg_local}" if arg_issue else arg_local)
        return ctx, None

    # unclaimed_outside / registered_main_checkout
    if claim_arg is not None:
        arg_issue, arg_local = normalize_claim_arg(claim_arg)
        assert arg_local is not None
        return ctx, (f"{arg_issue}:{arg_local}" if arg_issue else arg_local)
    return ctx, None


def verify_active_claim_for_attempt(
    folded: Any,
    *,
    issue_ref: str,
    unit_id: str,
    attempt: int,
    claim_id: str,
    ctx: SessionContext,
    require_root: bool = False,
    require_mode: str | None = None,
    allow_delivered: bool = False,
    allow_stopped: bool = False,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
) -> dict[str, Any]:
    """Validate that `claim_id` is currently active on `folded` for `(unit_id, attempt)` and matches `ctx`."""
    scoped_issue, local_cid = normalize_claim_arg(claim_id, issue_ref=issue_ref)
    assert local_cid is not None
    if scoped_issue and canonicalize_issue_ref(scoped_issue).lower() != canonicalize_issue_ref(issue_ref).lower():
        raise ValidationError(f"认领 {claim_id!r} 不属于目标需求 {issue_ref!r}（I5）")

    ck = parse_local_claim_key(local_cid, issue_ref)
    if ck is None or ck[:2] != (unit_id, attempt):
        raise ValidationError(f"认领 {local_cid!r} 与目标简报单元 {unit_id}#{attempt} 不一致（I5）")

    bkey = f"brief:{unit_id}#{attempt}"
    ua = (getattr(folded, "unit_attempts", None) or {}).get(unit_id, {}).get(attempt)
    if ua is None or ua.brief is None:
        raise ValidationError(f"在 {issue_ref} 中未找到认领 {local_cid} 对应的有效简报 {bkey}（I5）")
    if not allow_stopped and (ua.stopped is not None or f"stopped:{bkey}" in (getattr(folded, "by_key", None) or {})):
        raise ValidationError(f"简报 {issue_ref}:{bkey} 已记 stopped，认领 {local_cid} 已失效（I4/I5）")
    if not allow_delivered and unit_id != "跟进" and (ua.receipt is not None or ua.ruling is not None):
        raise ValidationError(f"简报 {issue_ref}:{bkey} 已交回执/裁决，写权限已冻结（I5）")

    active_root = getattr(ua, "active_root_claim", None)
    active_claims = getattr(ua, "active_claims", None) or {}
    if active_root is None or local_cid not in active_claims:
        raise ValidationError(
            f"认领 {issue_ref}:{local_cid} 不是简报 {bkey} 的当前有效认领（可能已被更新的根认领覆盖或已作废，I5）"
        )

    claim_rec = active_claims[local_cid]
    if require_root and claim_rec.get("parent_claim") is not None:
        raise ValidationError(
            f"认领 {local_cid} 是通过 --join 加入的协作仓认领，不授予开 PR 权；请使用根认领 {active_root['key']}（I5）"
        )

    mode = str(claim_rec.get("mode") or "")
    if require_mode is not None and mode != require_mode:
        raise ValidationError(f"当前操作要求认领模式为 {require_mode!r}，但 {local_cid} 为 {mode!r}（I5）")

    if ctx.kind == "claimed_worktree":
        assert ctx.worktree is not None and ctx.worktree.marker is not None
        marker = ctx.worktree.marker
        if canonicalize_issue_ref(marker.issue_ref).lower() != canonicalize_issue_ref(issue_ref).lower():
            raise ValidationError(
                f"当前 worktree 认领标记所属需求为 {marker.issue_ref!r}，与目标需求 {issue_ref!r} 不一致（I5）"
            )
        if marker.unit_id != unit_id or marker.attempt != attempt:
            raise ValidationError(
                f"当前 worktree 认领标记单元为 {marker.unit_id}#{marker.attempt}，与目标 {unit_id}#{attempt} 不一致（I5）"
            )
        if mode != "worktree":
            raise ValidationError(f"worktree 标记指向非 worktree 模式认领 {local_cid}（mode={mode!r}），拒绝执行（I5）")
        if marker.repo != claim_rec.get("repo"):
            raise ValidationError(
                f"当前 worktree 认领标记仓库 ({marker.repo!r}) 与平台认领仓库 ({claim_rec.get('repo')!r}) 不一致（I5）"
            )
        if marker.role != claim_rec.get("by"):
            raise ValidationError(
                f"当前 worktree 认领标记角色 ({marker.role!r}) 与平台认领角色 ({claim_rec.get('by')!r}) 不一致（I5）"
            )
    elif ctx.kind == "unclaimed_outside":
        if mode != "light":
            raise ValidationError(
                f"认领 {local_cid} 为 worktree 模式，必须在已标记的 linked worktree 目录内执行，禁止在外部目录仅凭 --claim 执行（I5）"
            )
        idx_data = load_claim_index(issue_ref, local_cid, fallback_dir=fallback_dir, write_log=write_log, forge=forge)
        if isinstance(idx_data, dict) and idx_data.get("released_at"):
            raise ValidationError(f"认领 {local_cid} 在本机已释放（released_at={idx_data['released_at']}），拒绝写入（I5）")
    elif ctx.kind == "legacy_unit":
        if ctx.issue_ref and canonicalize_issue_ref(ctx.issue_ref).lower() != canonicalize_issue_ref(issue_ref).lower():
            raise ValidationError(f"传统单元目录所属需求 {ctx.issue_ref!r} 与认领所属需求 {issue_ref!r} 不一致（I5）")
        if ctx.unit_id != unit_id or ctx.attempt != attempt:
            raise ValidationError(
                f"传统单元目录 ({ctx.unit_id}#{ctx.attempt}) 与认领简报 ({unit_id}#{attempt}) 不一致（I5）"
            )
        if ctx.part_repo:
            same_repo = (
                ctx.part_repo.lower() == str(claim_rec.get("repo") or "").lower()
                if ctx.is_windows
                else ctx.part_repo == claim_rec.get("repo")
            )
            if not same_repo:
                raise ValidationError(
                    f"传统单元目录所属仓库 ({ctx.part_repo!r}) 与认领仓库 ({claim_rec.get('repo')!r}) 不一致（I5）"
                )
        if mode == "worktree":
            insp = inspect_linked_worktree(ctx.path)
            if insp.state != "claimed_worktree" or insp.marker is None:
                raise ValidationError(
                    f"认领 {local_cid} 为 worktree 模式，必须在已标记对应 xxn-loop.json 的 Git linked worktree 内执行，"
                    f"禁止在未标记目录仅凭 --claim 借用（I5）"
                )
            m = insp.marker
            _, m_local = normalize_claim_arg(m.claim_id, issue_ref=m.issue_ref)
            if (
                canonicalize_issue_ref(m.issue_ref).lower() != canonicalize_issue_ref(issue_ref).lower()
                or m_local != local_cid
                or m.unit_id != unit_id
                or m.attempt != attempt
                or m.repo != claim_rec.get("repo")
                or m.role != claim_rec.get("by")
            ):
                raise ValidationError(
                    f"当前目录认领标记 ({m.issue_ref}:{m.claim_id}) 与目标认领 ({issue_ref}:{local_cid}) 不一致（I5）"
                )
        else:
            idx_data = load_claim_index(issue_ref, local_cid, fallback_dir=fallback_dir, write_log=write_log, forge=forge)
            if isinstance(idx_data, dict) and idx_data.get("released_at"):
                raise ValidationError(f"认领 {local_cid} 在本机已释放（released_at={idx_data['released_at']}），拒绝写入（I5）")

    return claim_rec
