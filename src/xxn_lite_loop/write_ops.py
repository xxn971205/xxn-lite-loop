"""Write-boundary operations: 3-stage commit error contract, write-log/lock helpers, action recheck, and record_entry."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, NoReturn, Sequence

from .action_recheck import (
    _deterministic_key,
    _is_late_before_delivery,
    _resolve_fq_record,
    fold_issue_for_command,
    hydrate_and_fold_issue,
)
from .engine import (
    _unresolved_reconcile_bell,
    compute_labels,
    plan_supports_back_to_planning,
    render_ledger_body,
    review_limit_exceeded,
    ruling_policy_for_unit,
)
from .forge import (
    ForgeAuthorMismatchError,
    ForgeError,
    ForgeNetworkError,
    ForgeRateLimitError,
)
from .pr_hydration import MergePendingStore
from .paths import (
    WorkdirContext,
    is_cwd_within_brief_workdir,
    is_path_within_session_root,
    parse_loop_workdir,
    resolve_ctx_unit_against_briefs,
)
from .schema import (
    DOWNGRADE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    TIER_ORDER,
    ValidationError,
    parse_comment_record,
    render_record_comment,
    validate_confirm_against_ask,
    validate_receipt_against_context,
    validate_record,
)
from .store import now_iso
from .write_log import (
    JsonlWriteLogStore,
    WriteLogStore,
    canonicalize_issue_ref,
    index_issue_entries,
    issue_lock,
    resolve_loop_storage_dir,
    resolve_write_log_store,
    write_log_path,
)

__all__ = [
    "CommitStageError",
    "MergePendingStore",
    "build_expected_ledger_view",
    "canonical_ledger_view_digest",
    "fold_issue_for_command",
    "format_void_recovery",
    "hydrate_and_fold_issue",
    "issue_anomaly_view_freeze_reason",
    "load_config",
    "raise_stage_b_author_mismatch_error",
    "raise_stage_b_partial_remote_error",
    "raise_stage_b_write_log_error",
    "record_entry",
    "_append_write_log",
    "_deterministic_key",
    "_is_late_before_delivery",
    "_issue_lock_for",
    "_load_write_log",
    "_record_reconcile_mismatch_bell",
    "_require_workdir_ctx",
    "_resolve_fallback_dir",
    "_resolve_fq_record",
    "_resolve_pending_store",
    "_resolve_write_log",
    "_sync_labels_and_ledger",
    "_try_nonfatal_sync",
    "_try_nonfatal_sync_detail",
    "_write_log_path",
]


# ---------------------------------------------------------------------------
# Three-Stage Commit Boundary & Exit Code Contract (Blueprint §2.2 / B6)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Config, Workdir, HostSessionStore, Storage & Lock Resolution
# ---------------------------------------------------------------------------

def load_config(config_path: str | Path) -> dict[str, Any]:
    p = Path(config_path)
    if not p.exists():
        raise FileNotFoundError(f"config file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _require_workdir_ctx(cwd: str) -> WorkdirContext:
    """5.1 I5 & 5.10 (R4-N9/N11): 工作目录只取真实 os.getcwd()（先 realpath），必须在 Loop 根目录内，
    且在设置 XXN_LOOP_SESSION_ROOT 时严格收紧在其子树与同一角色/单元上下文内（只收紧、绝不放宽）。"""
    if "XXN_LOOP_SESSION_ROOT" in os.environ and os.environ.get("XXN_LOOP_HOME") == "":
        raise ValidationError("已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串，拒绝写入（I5）")
    ctx = parse_loop_workdir(cwd)
    if ctx is None:
        raise ValidationError(
            f"工作目录 {cwd!r} 不在 ~/.xxn-loop/ 合法角色（roles/搭档、roles/调度、roles/巡检）或单元（work/...）目录下，拒绝写入（I5）"
        )
    raw_session_root = os.environ.get("XXN_LOOP_SESSION_ROOT")
    if raw_session_root is not None:
        ok, _, _, reason = is_path_within_session_root(cwd, raw_session_root, cwd_ctx=ctx)
        if not ok:
            raise ValidationError(reason)
    return ctx


def _resolve_fallback_dir(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
    if fallback_dir is not None:
        return Path(fallback_dir)
    if isinstance(write_log, JsonlWriteLogStore) and write_log.fallback_dir is not None:
        return write_log.fallback_dir
    if forge is not None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            candidate = getter()
            if candidate is not None:
                return Path(candidate)
    return None


def _resolve_write_log(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> WriteLogStore:
    return resolve_write_log_store(write_log, forge=forge, fallback_dir=fallback_dir)


def _resolve_pending_store(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> MergePendingStore:
    return MergePendingStore(
        fallback_dir=_resolve_fallback_dir(write_log, forge=forge, fallback_dir=fallback_dir)
    )


def _issue_lock_for(
    issue_ref: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
    timeout_seconds: float | None = None,
) -> AbstractContextManager[Path]:
    """Acquire cross-platform per-issue lock (B4) with consistent fallback_dir resolution.

    Lock ordering invariant: ALWAYS acquire `issue_lock` outside `write_log.write_session()`.
    """
    fb = _resolve_fallback_dir(write_log, forge=forge, fallback_dir=fallback_dir)
    if timeout_seconds is None:
        return issue_lock(issue_ref, fallback_dir=fb)
    return issue_lock(issue_ref, fallback_dir=fb, timeout_seconds=timeout_seconds)


def _write_log_path(*, fallback_dir: Path | None = None) -> Path:
    return write_log_path(fallback_dir=fallback_dir)


def _append_write_log(
    issue_ref: str,
    comment: dict[str, Any],
    rec: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    store = _resolve_write_log(write_log, forge=forge, fallback_dir=fallback_dir)
    return store.append(canonicalize_issue_ref(issue_ref), comment, rec, extra=extra)


def _load_write_log(
    issue_ref: str,
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
) -> dict[int, dict[str, Any]]:
    store = _resolve_write_log(write_log, forge=forge, fallback_dir=fallback_dir)
    return store.load_issue_entries(canonicalize_issue_ref(issue_ref))


# ---------------------------------------------------------------------------
# Derived View Sync (Stage C)
# ---------------------------------------------------------------------------

def _resolve_safe_ledger_comment_id(
    issue: dict[str, Any],
    owner: str,
    folded: Any,
    logged_issue: dict[int, dict[str, Any]],
) -> int | None:
    logged_process_cids = {cid for cid, entry in logged_issue.items() if entry.get("kind") != "ledger"}
    if folded.ledger_comment_id is not None and folded.ledger_comment_id not in logged_process_cids:
        return int(folded.ledger_comment_id)
    for c in reversed(issue.get("comments", [])):
        if c.get("author") != owner:
            continue
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            continue
        if cid in folded.voided_comment_ids or cid in logged_process_cids:
            continue
        parsed = parse_comment_record(c)
        if isinstance(parsed, dict) and parsed.get("kind") == "ledger":
            return cid
    return None


def canonical_ledger_view_digest(
    labels: Sequence[str],
    ledger_meta: dict[str, Any] | None,
    ledger_body: str,
) -> str:
    """Deterministic SHA-256 view digest over sorted labels, ledger metadata (excluding dynamic `at`), and body."""
    norm_labels = sorted({str(lb) for lb in (labels or []) if isinstance(lb, str) and lb})
    norm_meta: dict[str, Any] | None = None
    if isinstance(ledger_meta, dict):
        norm_meta = {k: v for k, v in ledger_meta.items() if k != "at"}
        if isinstance(norm_meta.get("labels"), list):
            norm_meta["labels"] = sorted({str(lb) for lb in norm_meta["labels"] if isinstance(lb, str) and lb})
        if isinstance(norm_meta.get("refs"), list):
            norm_meta["refs"] = sorted({str(r) for r in norm_meta["refs"] if isinstance(r, str) and r})
    payload = {
        "labels": norm_labels,
        "meta": norm_meta,
        "body": str(ledger_body or "").strip(),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_anomaly_view_freeze_reason(folded: Any) -> str | None:
    """Return non-empty reason when derived label/ledger writes MUST be frozen to preserve anomaly evidence."""
    if getattr(folded, "corrupted", None):
        first_bad = folded.corrupted[0]
        return f"存在未作废坏记录（评论 #{first_bad.comment_id}），冻结派生标签与台账覆盖写入"
    if getattr(folded, "reconcile_patrols", None):
        latest_rp = folded.reconcile_patrols[-1]
        return f"存在未作废对账不符巡检发现（{latest_rp['key']}），冻结派生标签与台账覆盖写入"
    rec_bell = _unresolved_reconcile_bell(folded)
    if rec_bell is not None:
        return f"存在未处理对账不符门铃（{rec_bell['key']}），冻结派生标签与台账覆盖写入"
    return None


def build_expected_ledger_view(
    issue: dict[str, Any],
    folded: Any,
    *,
    fallback_dir: Path | None = None,
    anchor_to_publish: tuple[str, str] | None = None,
    include_at: bool = False,
) -> tuple[list[str], dict[str, Any], str, str, bool]:
    """Single source of truth for expected derived labels, ledger metadata, body, and canonical digest."""
    from .baseline_integrity import (
        BASELINE_ANCHOR_REF_PREFIX,
        collect_issue_anchors,
        extract_trusted_remote_anchors,
    )

    remote_anchors = extract_trusted_remote_anchors(issue, folded)
    if anchor_to_publish is not None:
        repo, sha = anchor_to_publish
        if repo in remote_anchors:
            return list(issue.get("labels") or []), {}, "", "", True
        anchors_for_ledger = {**remote_anchors, repo: sha}
        labels = list(issue.get("labels") or [])
    else:
        labels = compute_labels(folded)
        anchors_for_ledger = collect_issue_anchors(issue, folded, fallback_dir=fallback_dir)
        anchors_for_ledger.update(remote_anchors)

    body_hash = hashlib.sha256((issue.get("body") or "").encode("utf-8")).hexdigest()[:12]
    ledger_refs = [f"{BASELINE_ANCHOR_REF_PREFIX}{r}:{sha}" for r, sha in sorted(anchors_for_ledger.items())]
    ledger_record: dict[str, Any] = {
        "v": 1,
        "kind": "ledger",
        "key": "ledger",
        "by": "调度",
        "stage": "",
        "refs": ledger_refs,
        "labels": labels,
        "body_hash": body_hash,
    }
    if include_at:
        ledger_record["at"] = now_iso()
    ledger_body = render_ledger_body(folded)
    view_digest = canonical_ledger_view_digest(labels, ledger_record, ledger_body)
    return labels, ledger_record, ledger_body, view_digest, False


def _persist_synced_view_digest(canonical_ref: str, view_digest: str, *, fallback_dir: Path | None = None) -> None:
    """Best-effort record of the latest clean synced view digest for patrol tamper vs lag distinction."""
    try:
        path = resolve_loop_storage_dir(fallback_dir=fallback_dir) / "state" / "patrol-runtime.json"
        data: dict[str, Any] = {"version": 1, "issues": {}, "reminded_bells": {}, "reminded_user_waits": {}}
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update({k: v for k, v in loaded.items() if k in data and isinstance(v, dict)})
        issues = data.setdefault("issues", {})
        cur = dict(issues.get(canonical_ref) or {}) if isinstance(issues.get(canonical_ref), dict) else {}
        cur.update({"last_synced_view_digest": view_digest, "pending_view_lag_rounds": 0, "pending_view_lag_expected_digest": ""})
        issues[canonical_ref] = cur
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        pass


def _sync_labels_and_ledger(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    anchor_to_publish: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Refresh derived views (frozen on active anomaly), or publish one pre-merge anchor without changing labels."""
    wl_store = _resolve_write_log(write_log, forge=forge)
    raw_issue = forge.get_issue(issue_ref)
    canonical_ref = canonicalize_issue_ref(str(raw_issue.get("ref") or f"{raw_issue['repo']}#{raw_issue['number']}"))
    try:
        all_entries = wl_store.load_all_entries()
    except OSError as exc:
        recovery = f"修复磁盘或权限后由搭档或调度重试 `loop sync --issue {canonical_ref}`"
        raise CommitStageError(
            f"阶段 B sync 读取本机 write-log.jsonl 失败，已跳过台账刷新以保护过程评论（{canonical_ref}）：{exc}。补救路径：{recovery}",
            exit_code=4, stage="B", issue_ref=canonical_ref, recovery=recovery, cause=exc,
        ) from exc
    logged_issue = index_issue_entries(canonical_ref, all_entries)
    issue, folded = hydrate_and_fold_issue(forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries)

    if anchor_to_publish is None:
        freeze_reason = issue_anomaly_view_freeze_reason(folded)
        if freeze_reason is not None:
            return {"synced": False, "view_sync_skipped_due_to_anomaly": True, "reason": freeze_reason}

    fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
    labels, ledger_record, ledger_body, view_digest, noop_anchor = build_expected_ledger_view(
        issue, folded, fallback_dir=fb_dir, anchor_to_publish=anchor_to_publish, include_at=True
    )
    if noop_anchor:
        return {"synced": False, "view_sync_skipped_due_to_anomaly": False}
    if anchor_to_publish is None:
        forge.update_issue(canonical_ref, labels=labels)

    rendered = render_record_comment(issue["title"], ledger_record, ledger_body)
    target_ledger_cid = _resolve_safe_ledger_comment_id(issue, owner, folded, logged_issue)
    try:
        if target_ledger_cid is not None:
            forge.update_comment(canonical_ref, target_ledger_cid, rendered)
        else:
            forge.add_comment(canonical_ref, rendered, author=owner)
    except ForgeError as exc:
        if anchor_to_publish is not None:
            raise
        code = 3 if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)) else 4
        recovery = f"需求 {canonical_ref} 标签已更新但台账评论刷新状态未确认或失败，请核对权限或状态后由搭档或调度重试 `loop sync --issue {canonical_ref}`"
        details: dict[str, Any] = {"labels_updated": True, "ledger_status": "unknown" if code == 3 else "failed"}
        if code == 4:
            details["ledger_updated"] = False
        raise CommitStageError(
            f"阶段 B sync 部分写入（{canonical_ref} 标签已更新，台账评论更新异常）：{exc}。补救路径：{recovery}",
            exit_code=code, stage="B", issue_ref=canonical_ref, recovery=recovery, details=details, cause=exc,
        ) from exc
    if anchor_to_publish is None:
        _persist_synced_view_digest(canonical_ref, view_digest, fallback_dir=fb_dir)
    return {"synced": True, "view_sync_skipped_due_to_anomaly": False, "view_digest": view_digest}


def _try_nonfatal_sync_detail(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Stage C: Best-effort derived view refresh returning `(warning_or_none, sync_status)`."""
    try:
        res = _sync_labels_and_ledger(forge, issue_ref, owner, write_log=write_log)
        return None, res if isinstance(res, dict) else {}
    except (ForgeError, CommitStageError) as exc:
        msg = f"派生视图刷新失败（不影响已提交结果），请由搭档或调度运行 `loop sync --issue {issue_ref}` 修复：{exc}"
        print(f"WARNING: {msg}", file=sys.stderr)
        return msg, {}


def _try_nonfatal_sync(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
) -> str | None:
    """Stage C: Best-effort derived view refresh after committed write (never masks committed success)."""
    return _try_nonfatal_sync_detail(forge, issue_ref, owner, write_log=write_log)[0]


# ---------------------------------------------------------------------------
# Core Record Entrypoint (with PR 2A Sec R3-B1 Dedup-Before-Lock & 3-Stage Commit)
# ---------------------------------------------------------------------------

def record_entry(
    forge: Any,
    config: dict[str, Any],
    issue_ref: str,
    kind: str,
    fields: dict[str, Any],
    body: str,
    *,
    cwd: str,
    allow_auto_pref: bool = False,
    allow_merge_cmd: bool = False,
    allow_reask_cmd: bool = False,
    allow_downgrade_ask_cmd: bool = False,
    allow_stop_cmd: bool = False,
    verified_brief_rec: dict[str, Any] | None = None,
    skip_sync: bool = False,
    dry_run: bool = False,
    write_log: WriteLogStore | None = None,
) -> dict[str, Any]:
    """Validate (I3, I5, R5-S1/H1, schema + contextual), dedup by key, append comment, log digest, nonfatal sync."""
    if kind == "ledger":
        raise ValidationError("ledger 由脚本自动重建，不对任何角色开放命令（5.1）")
    if kind == "merge" and not allow_merge_cmd:
        raise ValidationError("merge 失败记录只能由调度经 loop merge 写入（5.1 I5）")
    if kind == "stopped" and not allow_stop_cmd:
        raise ValidationError("stopped 记录只能由调度经 loop stop --action 写入（5.1 I5）")

    ctx = _require_workdir_ctx(cwd)
    if "by" in fields and fields["by"] is not None:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    owner = config["owner"]
    wl_store = _resolve_write_log(write_log, forge=forge)
    issue = forge.get_issue(issue_ref)
    owner_folded = fold_issue_for_command(issue, owner, write_log=wl_store, forge=forge)

    rec: dict[str, Any] = dict(fields)
    rec["v"] = 1
    rec["kind"] = kind

    # Resolve `by` strictly from workdir role (5.1 I5)
    if kind == "confirm":
        if ctx.role == "搭档":
            rec["by"] = "模拟用户" if config.get("drill") else "用户"
        elif ctx.role == "调度" and allow_auto_pref:
            rec["by"] = "偏好"
        else:
            raise ValidationError(
                f"confirm 只能由搭档（by=用户/模拟用户）或调度自动通过（by=偏好）写入，当前目录角色为 {ctx.role!r}（I5）"
            )
    else:
        rec["by"] = ctx.role

    if kind == "ask" and ctx.role == "搭档" and not (allow_reask_cmd or allow_downgrade_ask_cmd):
        raise ValidationError("搭档只能用 loop reask 重问入口卡点或用 loop ask-downgrade 发起降档确认（5.1 I5 / R5-P3）")
    if kind == "ask" and ctx.role == "裁决":
        raise ValidationError("裁决会话禁止自写 ask，待您裁决统一由调度按裁决内容代记（R5-S1 / I5）")

    rec.setdefault("stage", "")
    rec.setdefault("refs", [])
    rec.setdefault("at", now_iso())

    # Enforce unit-session issue_ref, stage == workdir unit (R4-N10/N12) & brief ownership (I5) & R5-H1 freeze
    if ctx.unit_id is not None:
        if ctx.issue_ref:
            issue_mismatch = (
                ctx.issue_ref.lower() != issue_ref.lower()
                if ctx.is_windows
                else ctx.issue_ref != issue_ref
            )
            if issue_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属需求为 {ctx.issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）"
                )
        canonical_unit, matched_brief = resolve_ctx_unit_against_briefs(ctx, owner_folded.by_key)
        assert canonical_unit is not None
        if verified_brief_rec is not None:
            vb_stage = verified_brief_rec.get("stage") or ""
            vb_mismatch = (
                vb_stage.lower() != ctx.unit_id.lower()
                if ctx.is_windows
                else vb_stage != ctx.unit_id
            )
            if vb_stage and vb_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {ctx.unit_id!r}，与简报 stage={vb_stage!r} 不匹配（I5 R4-N10）"
                )
            if vb_stage:
                canonical_unit = vb_stage
        if rec.get("stage"):
            stage_mismatch = (
                rec["stage"].lower() != canonical_unit.lower()
                if ctx.is_windows
                else rec["stage"] != canonical_unit
            )
            if stage_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {canonical_unit!r}，记录 stage={rec['stage']!r} 必须等于工作目录所属单元（I5 R4-N10）"
                )
        if rec.get("attempt") is not None and int(rec["attempt"]) != ctx.attempt:
            raise ValidationError(
                f"单元会话工作目录所属 attempt 为 {ctx.attempt}，记录 attempt={rec['attempt']} 不匹配（I5）"
            )
        rec["stage"] = canonical_unit
        rec["attempt"] = ctx.attempt

        # 5.1 & 5.2 I4 & R5-H1: 简报已记 stopped 或（非跟进会话）已交 receipt/ruling 后，立即冻结全部写权限
        own_stopped_key = f"stopped:brief:{canonical_unit}#{ctx.attempt}"
        if own_stopped_key in owner_folded.by_key:
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")
        if ctx.role != "跟进":
            if (
                f"receipt:{canonical_unit}#{ctx.attempt}" in owner_folded.by_key
                or f"ruling:{canonical_unit}#{ctx.attempt}" in owner_folded.by_key
            ):
                raise ValidationError(
                    f"简报 brief:{canonical_unit}#{ctx.attempt} 已交回执/裁决，写权限已冻结，拒收任何后续写入（R5-H1/R5-S1）"
                )

        if kind in {"receipt", "review", "problem", "ruling"}:
            if verified_brief_rec is None:
                verified_brief_rec = matched_brief
                if verified_brief_rec is None or verified_brief_rec.get("kind") != "brief":
                    bkey = f"brief:{canonical_unit}#{ctx.attempt}"
                    raise ValidationError(f"在 {issue_ref} 中未找到对应简报 {bkey}，拒绝写入（I5）")
            if not is_cwd_within_brief_workdir(cwd, verified_brief_rec.get("workdir")):
                raise ValidationError(
                    f"当前工作目录 {cwd!r} 不在简报 {verified_brief_rec['key']} 的 workdir {verified_brief_rec.get('workdir')!r} 内（I5）"
                )
        elif kind == "design" and ctx.role == "阶段":
            bkey = f"brief:{canonical_unit}#{ctx.attempt}"
            b_rec = verified_brief_rec or matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or not is_cwd_within_brief_workdir(cwd, b_rec.get("workdir")):
                raise ValidationError(f"阶段会话写 design 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")
        elif kind == "follow" and ctx.role == "跟进":
            bkey = f"brief:跟进#{ctx.attempt}"
            b_rec = matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or not is_cwd_within_brief_workdir(cwd, b_rec.get("workdir")):
                raise ValidationError(f"跟进会话写 follow 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")

    if not rec.get("key"):
        rec["key"] = _deterministic_key(kind, rec, owner_folded)

    # Inherit stage & attempt from referenced ask on user confirm (so unit/attempt linkage is preserved)
    if kind == "confirm":
        for rkey in rec.get("refs") or []:
            if rkey in owner_folded.asks:
                ref_ask = owner_folded.asks[rkey]
                if not rec.get("stage") and ref_ask.get("stage"):
                    rec["stage"] = ref_ask["stage"]
                if rec.get("attempt") is None and ref_ask.get("attempt") is not None:
                    rec["attempt"] = ref_ask["attempt"]
                break

    # R5-R6: Bind pr & head on user confirm for ask:合并进基线:<unit>#<att>:<pr_tok>:<head8> strictly from target_ask!
    if kind == "confirm" and rec.get("by") in {"用户", "模拟用户"}:
        for rkey in rec.get("refs") or []:
            m_ma = MERGE_ASK_KEY_RE.match(rkey)
            if m_ma:
                target_ask = owner_folded.asks.get(rkey)
                if target_ask is not None:
                    ask_pr = target_ask.get("pr")
                    ask_head = target_ask.get("head")
                    if ask_pr:
                        if not rec.get("pr"):
                            rec["pr"] = str(ask_pr)
                        elif str(rec["pr"]) != str(ask_pr):
                            raise ValidationError(
                                f"confirm.pr={rec['pr']!r} 与所答提问 {rkey} 绑定的 pr={ask_pr!r} 不一致（R5-R6）"
                            )
                    if ask_head:
                        if not rec.get("head"):
                            rec["head"] = str(ask_head)
                        elif str(rec["head"]) != str(ask_head):
                            raise ValidationError(
                                f"confirm.head={rec['head']!r} 与所答提问 {rkey} 绑定的 head={ask_head!r} 不一致（R5-R6）"
                            )
                break

    # R5-P3 & P-3: Inherit previous effective plan tier when optional `tier` is omitted on subsequent plans
    if kind == "plan" and owner_folded.plan is not None and rec.get("tier") is None:
        rec["tier"] = owner_folded.effective_plan_tier

    # Schema + I5 role validation
    validate_record(rec, body)

    # Contextual validation (I3 & 5.1/5.3)
    if kind == "confirm":
        target_ask = None
        for rkey in rec.get("refs") or []:
            if rkey in owner_folded.asks:
                target_ask = owner_folded.asks[rkey]
                break
        validate_confirm_against_ask(rec, target_ask)

    elif kind == "receipt":
        brief_rec = verified_brief_rec
        if brief_rec is None:
            for rkey in rec.get("refs") or []:
                if rkey in owner_folded.by_key and owner_folded.by_key[rkey]["kind"] == "brief":
                    brief_rec = owner_folded.by_key[rkey]
                    break
        if brief_rec is None and rec.get("stage") and rec.get("attempt") is not None:
            brief_rec = owner_folded.by_key.get(f"brief:{rec['stage']}#{rec['attempt']}")
        st = rec.get("stage") or ""
        att_n = rec.get("attempt")
        att_obj = (owner_folded.unit_attempts.get(st) or {}).get(att_n) if att_n is not None else None
        latest_rev = att_obj.reviews[-1] if (att_obj and att_obj.reviews) else None
        rev_lim_hit = review_limit_exceeded(owner_folded.plan, att_obj)
        validate_receipt_against_context(
            rec,
            brief_rec,
            owner_folded.pending_problems(),
            latest_review=latest_rev,
            review_limit_hit=rev_lim_hit,
        )

    elif kind == "ruling":
        ru_id = rec.get("stage") or ""
        policy = ruling_policy_for_unit(owner_folded, ru_id)
        if rec["outcome"] not in policy["allowed_outcomes"]:
            raise ValidationError(
                f"裁决越权（I3）：{ru_id} 只允许提交 {sorted(policy['allowed_outcomes'])}，收到 outcome={rec['outcome']!r}"
            )
        if rec["outcome"] == "问题分诊":
            tpid = policy["target_pid"]
            triage = rec.get("triage") or {}
            if tpid and tpid not in triage:
                raise ValidationError(f"问题分诊必须覆盖触发问题 {tpid}（收到 {sorted(triage.keys())}）（I3）")
        if rec.get("recommendation") is not None and rec["outcome"] == "超出授权":
            if rec["recommendation"] not in policy["ask_options"]:
                raise ValidationError(
                    f"ruling.recommendation={rec['recommendation']!r} 不在脚本固定选项 {policy['ask_options']} 中（R5-S1/I3）"
                )

    elif kind == "plan":
        approved_downgrade_tiers: set[str] = set()
        for rkey in rec.get("refs") or []:
            m_dg = DOWNGRADE_ASK_KEY_RE.match(rkey)
            if m_dg:
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf and (conf.get("choice") == "同意降档" or conf.get("decision") == "同意"):
                    approved_downgrade_tiers.add(m_dg.group(1))
                continue
            needs_2_4 = False
            if rkey.startswith("ask:改设计:"):
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf is None or conf.get("choice") == "回需求规划":
                    needs_2_4 = True
            elif rkey.startswith("ask:待您裁决:"):
                conf = owner_folded.confirms_by_ask.get(rkey)
                if conf and conf.get("choice") == "回需求规划":
                    needs_2_4 = True
            if needs_2_4:
                ok_bp, bp_err = plan_supports_back_to_planning(rec)
                if not ok_bp:
                    raise ValidationError(bp_err)

        if owner_folded.plan is not None:
            old_tier = owner_folded.effective_plan_tier
            new_tier = rec.get("tier")
            if old_tier in TIER_ORDER and new_tier in TIER_ORDER and TIER_ORDER[new_tier] < TIER_ORDER[old_tier]:
                if new_tier not in approved_downgrade_tiers:
                    raise ValidationError(
                        f"路线档位自动只升不降（当前 {old_tier!r} -> {new_tier!r}），降档必须先由用户同意 ask:降档:{new_tier}:*（R5-P3）"
                    )

    # Read-only log integrity check first (corrupted interior log rejects rc=1 even on replay/dry_run)
    wl_store.verify_writable()

    if dry_run:
        return {"url": "", "key": rec["key"], "status": "校验通过", "dedup": False, "record": rec}

    # PR 2A Sec R3-B1 closure: idempotent replay returns 已存在 BEFORE acquiring write-log lock!
    if rec["key"] in owner_folded.by_key:
        existing_url = owner_folded.comment_url_by_key[rec["key"]]
        return {
            "url": existing_url,
            "key": rec["key"],
            "status": "已存在",
            "dedup": True,
            "record": owner_folded.by_key[rec["key"]],
            "comment_id": owner_folded.comment_id_by_key.get(rec["key"]),
        }

    with wl_store.write_session():
        forge.refresh()
        fresh_issue = forge.get_issue(issue_ref)
        fresh_folded = fold_issue_for_command(fresh_issue, owner, write_log=wl_store, forge=forge)
        if rec["key"] in fresh_folded.by_key:
            existing_url = fresh_folded.comment_url_by_key[rec["key"]]
            return {
                "url": existing_url,
                "key": rec["key"],
                "status": "已存在",
                "dedup": True,
                "record": fresh_folded.by_key[rec["key"]],
                "comment_id": fresh_folded.comment_id_by_key.get(rec["key"]),
            }
        rendered = render_record_comment(fresh_issue["title"], rec, body)
        try:
            comment = forge.add_comment(issue_ref, rendered, author=owner)
        except ForgeAuthorMismatchError as exc:
            if exc.landed_comment_id is not None:
                cid = int(exc.landed_comment_id)
                raise_stage_b_author_mismatch_error(
                    issue_ref, f"阶段 B 写入 {rec['key']} 后检测到平台返回作者与 owner 不符：{exc}",
                    bad_comment_ids=[cid], details={"key": rec["key"]}, cause=exc,
                )
            raise
        try:
            _append_write_log(issue_ref, comment, rec, write_log=wl_store)
        except OSError as exc:
            raise_stage_b_write_log_error(issue_ref, [comment["id"]], exc)

    # Stage C: Non-fatal derived view refresh after primary comment + write-log committed
    sync_warn: str | None = None
    sync_status: dict[str, Any] = {}
    if not skip_sync:
        sync_warn, sync_status = _try_nonfatal_sync_detail(forge, issue_ref, owner, write_log=wl_store)

    result: dict[str, Any] = {
        "url": comment["url"],
        "key": rec["key"],
        "status": "新记",
        "dedup": False,
        "record": rec,
        "comment_id": comment["id"],
    }
    if sync_status.get("view_sync_skipped_due_to_anomaly"):
        result["view_sync_skipped_due_to_anomaly"] = True
    if sync_warn:
        result["sync_warning"] = sync_warn
    return result


def _format_reconcile_mismatch_tag(m: dict[str, Any]) -> str:
    cid = m.get("comment_id")
    if cid is not None:
        return str(cid)
    return str(m.get("target") or m.get("category") or "issue").replace(":", "_")


def _format_reconcile_mismatch_detail(m: dict[str, Any]) -> str:
    cid = m.get("comment_id")
    if cid is not None:
        return f"评论 #{cid}：{m['reason']}"
    target = m.get("target") or m.get("category") or "issue"
    return f"{target}：{m['reason']}"


def _record_reconcile_mismatch_bell(
    forge: Any,
    config: dict[str, Any],
    issue_ref: str,
    scope: str,
    mismatches: list[dict[str, Any]],
    cwd: str,
    *,
    write_log: WriteLogStore | None = None,
) -> dict[str, Any]:
    cids_tag = ",".join(_format_reconcile_mismatch_tag(m) for m in mismatches)
    action_tag = f"reconcile-mismatch:{issue_ref}:{scope}:{cids_tag}"
    detail = "；".join(_format_reconcile_mismatch_detail(m) for m in mismatches)
    fields = {
        "key": f"bell:{action_tag}",
        "stage": "",
        "refs": [],
        "to": "搭档",
        "for": action_tag,
    }
    return record_entry(
        forge,
        config,
        issue_ref,
        "bell",
        fields,
        f"对账不符（{scope}）：{detail}，已中止执行并敲搭档处理",
        cwd=cwd,
        write_log=write_log,
    )
