"""Three-stage commit error contract and structured Stage B recovery helpers (Blueprint §2.2 / B6)."""

from __future__ import annotations

from typing import Any, NoReturn, Sequence

from .forge import ForgeNetworkError, ForgeRateLimitError


class CommitStageError(RuntimeError):
    """Structured stage-aware write error mapping strictly to exit codes 1 / 3 / 4."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int,
        stage: str,
        issue_ref: str = "",
        landed_comment_ids: Sequence[int] | None = None,
        recovery: str = "",
        details: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.stage = stage
        self.issue_ref = issue_ref
        self.landed_comment_ids = [int(c) for c in (landed_comment_ids or [])]
        self.recovery = recovery
        self.details = dict(details or {})
        self.cause = cause


def format_void_recovery(issue_ref: str, comment_ids: Sequence[int]) -> str:
    """Format exact executable `loop void` recovery commands with mandatory `--reason` (B6)."""
    cmds = [
        f"loop void --issue {issue_ref} --comment {int(cid)} --reason <作废原因>"
        for cid in comment_ids
    ]
    if not cmds:
        return f"请核对需求 {issue_ref} 上已落盘的远端变更状态后再按需处理"
    return "由搭档经用户确认执行 " + " ; ".join(cmds) + " 作废缺账评论后重记"


def format_takeover_recovery_guidance(
    issue_ref: str,
    comment_ids: Sequence[int] = (),
    *,
    has_intake: bool,
) -> str:
    """Shared recovery guidance for cold-machine takeover rejections, branched strictly by valid `intake` (Ruling 7610805999 §三)."""
    cids = sorted({int(c) for c in comment_ids})
    if has_intake:
        if cids:
            cmds = "；".join(
                f"`loop void --issue {issue_ref} --comment {cid} --reason <原因>`"
                for cid in cids
            )
            return (
                f"请先经用户确认后由搭档作废异常评论（{cmds}）再重跑 `loop sync --adopt-log --issue {issue_ref}`，"
                "或从旧机 write-log.jsonl 整体拷入该需求的全部条目"
            )
        return (
            f"请从旧机 write-log.jsonl 整体拷入该需求的全部条目，"
            f"或先处理异常评论后再重跑 `loop sync --adopt-log --issue {issue_ref}`"
        )
    cids_note = f"（涉及评论 {', '.join(f'#{cid}' for cid in cids)}）" if cids else ""
    return (
        f"当前需求缺少有效 intake，无法直接作废异常评论{cids_note}，请按以下顺序恢复"
        "（顺序不可颠倒：先改平台评论再拷旧日志会因摘要不符对账失败）："
        f"1）先从旧机 write-log.jsonl 整体拷入该需求的全部条目，再执行 `loop record intake --issue {issue_ref}`，之后才可作废坏评论；"
        "2）确认旧机日志无法取得后，由用户本人在平台编辑异常评论（若 intake 被改坏请按编辑历史恢复原文；"
        "其他异常评论请删掉整段 `<!-- loop:v1 ... -->` 并保留其余文字，请勿删除整条评论）；"
        f"3）重跑 `loop sync --adopt-log --issue {issue_ref}`，成功后执行 `loop record intake --issue {issue_ref}`"
        f"（若提示没有可接管记录，直接执行 `loop record intake --issue {issue_ref}`）；"
        "4）注意顺序不可颠倒：先改平台评论再拷旧日志会因摘要不符对账失败"
    )


def raise_stage_b_author_mismatch_error(
    issue_ref: str,
    message: str,
    *,
    bad_comment_ids: Sequence[int],
    landed_comment_ids: Sequence[int] | None = None,
    details: dict[str, Any] | None = None,
    cause: BaseException | None = None,
) -> NoReturn:
    """Stage B post-write author mismatch (B7) -> rc=4 with void recovery scoped ONLY to mismatched comments."""
    bad_cids = [int(c) for c in bad_comment_ids]
    all_landed = [int(c) for c in (landed_comment_ids if landed_comment_ids is not None else bad_cids)]
    recovery = (
        format_void_recovery(issue_ref, bad_cids)
        if bad_cids
        else f"请核查需求 {issue_ref} 平台评论作者归属后再按需处理（勿盲目重发）"
    )
    payload_details = {"author_mismatch": True, **(details or {})}
    raise CommitStageError(
        message,
        exit_code=4,
        stage="B",
        issue_ref=issue_ref,
        landed_comment_ids=all_landed,
        recovery=recovery,
        details=payload_details,
        cause=cause,
    ) from cause


def raise_stage_b_write_log_error(
    issue_ref: str,
    comment_ids: Sequence[int],
    exc: BaseException,
) -> NoReturn:
    """Stage B local write-log persistence failure after remote comment(s) already landed -> rc=4."""
    cids = [int(c) for c in comment_ids]
    cids_label = ", ".join(f"#{c}" for c in cids) if cids else "<unknown>"
    recovery = format_void_recovery(issue_ref, cids)
    msg = (
        f"阶段 B 本机 write-log.jsonl 持久化失败（远端评论 {cids_label} 已落盘于 {issue_ref}）：{exc}。"
        f"补救路径：{recovery}"
    )
    raise CommitStageError(
        msg,
        exit_code=4,
        stage="B",
        issue_ref=issue_ref,
        landed_comment_ids=cids,
        recovery=recovery,
        cause=exc,
    ) from exc


def raise_stage_b_partial_remote_error(
    issue_ref: str,
    comment_ids: Sequence[int],
    exc: BaseException,
    *,
    mutated_body: bool = False,
    created_issue: bool = False,
    recovery_override: str | None = None,
) -> NoReturn:
    """Stage B error occurring after at least one remote mutation already landed -> rc=3 (retryable) or rc=4."""
    cids = [int(c) for c in comment_ids]
    cids_label = ", ".join(f"#{c}" for c in cids) if cids else ""
    parts = []
    if created_issue:
        parts.append(f"已创建需求 {issue_ref}")
    if mutated_body:
        parts.append("已更新需求正文")
    if cids:
        parts.append(f"已落盘评论 {cids_label}")
    landed_desc = "、".join(parts) if parts else f"已发生远端写入（{issue_ref}）"

    # Created-issue failure (`loop new` after create_issue): NEVER suggest verbatim `loop new` retry (would duplicate issue)!
    if created_issue and not cids:
        recovery = (
            f"需求 {issue_ref} 已创建，但 intake 评论提交失败或响应未确认，请勿原样重跑 `loop new`（避免重复建单）；"
            f"请先核对 {issue_ref} 是否已有 intake 评论，若尚无则执行 `loop record intake --issue {issue_ref} --file <原建单文件>` 补记，若无需保留请手动关闭 {issue_ref}"
        )
        msg = f"阶段 B 建单后中断（{landed_desc}）：{exc}。补救路径：{recovery}"
        raise CommitStageError(
            msg,
            exit_code=4,
            stage="B",
            issue_ref=issue_ref,
            landed_comment_ids=[],
            recovery=recovery,
            details={"created_issue": True},
            cause=exc,
        ) from exc

    if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)):
        if recovery_override and not cids:
            recovery = recovery_override
        elif mutated_body and not cids:
            recovery = f"需求 {issue_ref} 正文已更新但设计记录评论未落盘，请核对正文后重新执行 `loop design --issue {issue_ref} --file <文件>`"
        else:
            recovery = "保留现场后原样重试；若持续失败请核对远端状态"
        msg = f"阶段 B 可重试传输/限流中断（{landed_desc}）：{exc}。补救路径：{recovery}"
        raise CommitStageError(
            msg,
            exit_code=3,
            stage="B",
            issue_ref=issue_ref,
            landed_comment_ids=cids,
            recovery=recovery,
            details={"mutated_body": mutated_body} if mutated_body else None,
            cause=exc,
        ) from exc

    if cids:
        recovery = format_void_recovery(issue_ref, cids)
    elif recovery_override:
        recovery = recovery_override
    elif mutated_body:
        recovery = (
            f"需求 {issue_ref} 正文已更新但设计记录评论未落盘，请核对并按需恢复正文后重新执行 "
            f"`loop design --issue {issue_ref} --file <文件>` 补齐设计记录"
        )
    else:
        recovery = format_void_recovery(issue_ref, cids)

    msg = f"阶段 B 中途不可重试失败（{landed_desc}）：{exc}。补救路径：{recovery}"
    raise CommitStageError(
        msg,
        exit_code=4,
        stage="B",
        issue_ref=issue_ref,
        landed_comment_ids=cids,
        recovery=recovery,
        details={"mutated_body": mutated_body} if mutated_body else None,
        cause=exc,
    ) from exc
