"""Unified read-only reconciliation (`reconcile_issue`), write-entry duplicate commit, and `loop reconcile` CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .engine import (
    _host_contradictions_for_issue,
    _host_running_briefs_for_issue,
    fold_issue,
    is_mainline_unit,
)
from .receipt_intent import ReceiptIntentStore, TrustedInflightInfo, evaluate_trusted_inflight
from .store import issue_assignees
from .write_log import (
    WriteLogStore,
    analyze_issue_write_log,
    find_verified_duplicate_cids,
    resolve_write_log_store,
)
from .write_ops import CommitStageError, _resolve_fallback_dir

__all__ = [
    "ReconcileReport",
    "cmd_reconcile",
    "commit_pending_duplicates",
    "reconcile_issue",
]

_UNLOGGED_COMMENT_REASON = "评论 ID 不在本机写入日志中"


@dataclass(frozen=True)
class ReconcileReport:
    """Structured result of pure read-only issue reconciliation."""

    issue: str
    ok: bool
    snapshot_max_comment_id: int
    mismatches: list[dict[str, Any]]
    pending_duplicates: list[dict[str, Any]]
    checks: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "ok": self.ok,
            "snapshot_max_comment_id": self.snapshot_max_comment_id,
            "mismatches": [dict(m) for m in self.mismatches],
            "pending_duplicates": [dict(d) for d in self.pending_duplicates],
            "checks": dict(self.checks),
        }


def reconcile_issue(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    config: dict[str, Any] | None = None,
    intent_store: ReceiptIntentStore | None = None,
    host_sessions: dict[str, Any] | None = None,
    check_body: bool = True,
    check_host: bool = False,
    fallback_dir: Path | None = None,
) -> ReconcileReport:
    """Pure read-only reconciliation for a single issue (NEVER writes to disk or Git).

    Verifies:
    1) Bidirectional local write-log <-> platform comments (including Attack 1/2/3 & trusted void).
    2) Strictly narrowed in-flight exemption (only unlogged verified in-flight comments; never digests/tampers).
    3) Optional issue body 12-char SHA-256 design hash check (exempted only on exact 64-char in-flight match).
    4) Optional H6 host session contradictions (multi-mainline running & stopped/ghost contradictions).
    """
    issue_ref = str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    wl_store = resolve_write_log_store(write_log, forge=forge, fallback_dir=fallback_dir)

    # Interior corruption raises WriteLogCorruptedError immediately (fail-closed).
    all_entries = wl_store.load_all_entries()

    raw_mismatches, pending_duplicates, trusted_voided_ids, untrusted_void_cids = analyze_issue_write_log(
        issue,
        owner,
        write_log=wl_store,
        fallback_dir=fallback_dir,
        forge=forge,
    )
    verified_dup_cids = find_verified_duplicate_cids(issue, owner, all_entries, voided_ids=trusted_voided_ids)

    if intent_store is not None:
        inf_info = evaluate_trusted_inflight(
            issue_ref,
            issue,
            owner,
            intent_store,
            wl_store,
            config,
            write_log_entries=all_entries,
            verified_dup_cids=verified_dup_cids,
        )
    else:
        inf_info = TrustedInflightInfo(verified_dup_cids=verified_dup_cids)

    mismatches: list[dict[str, Any]] = []
    write_log_failed = False
    seen_bad_cids: set[int] = set()

    for m in raw_mismatches:
        cid = m.get("comment_id")
        reason = str(m.get("reason") or "")
        is_int_cid = isinstance(cid, int) and not isinstance(cid, bool)
        if (
            reason == _UNLOGGED_COMMENT_REASON
            and is_int_cid
            and cid in inf_info.reconcile_cids
            and cid not in inf_info.tampered_cids
        ):
            continue
        item = dict(m)
        item["category"] = "write_log"
        mismatches.append(item)
        write_log_failed = True
        if is_int_cid:
            seen_bad_cids.add(cid)

    for bad_cid in sorted(inf_info.tampered_cids):
        if bad_cid not in seen_bad_cids:
            mismatches.append(
                {
                    "category": "inflight_tamper",
                    "comment_id": bad_cid,
                    "reason": "在途评论标记或语义内容被篡改",
                }
            )
            write_log_failed = True
            seen_bad_cids.add(bad_cid)

    exclude_cids = inf_info.partial_cids | inf_info.verified_dup_cids | untrusted_void_cids
    folded = fold_issue(issue, owner, exclude_comment_ids=exclude_cids or None)

    body_check = "skipped"
    if check_body:
        body_check = "pass"
        if folded.design is not None:
            actual_body_full = hashlib.sha256(str(issue.get("body") or "").encode("utf-8")).hexdigest()
            actual_body_hash = actual_body_full[:12]
            if actual_body_hash != folded.design.get("hash") and actual_body_full not in inf_info.inflight_body_hashes:
                body_check = "fail"
                mismatches.append(
                    {
                        "category": "body_hash",
                        "target": "body",
                        "reason": f"issue 正文摘要（{actual_body_hash}）与最新有效设计记录（{folded.design.get('hash')}）不符",
                    }
                )

    host_check = "skipped"
    if check_host and host_sessions is not None:
        host_check = "pass"
        host_running = _host_running_briefs_for_issue(folded, host_sessions)
        running_mainline = [fq for fq, h_u, _ in host_running if is_mainline_unit(h_u)]
        if len(running_mainline) > 1:
            host_check = "fail"
            mismatches.append(
                {
                    "category": "host_contradiction",
                    "target": "host",
                    "reason": f"宿主同时运行多条主线会话：{running_mainline}",
                }
            )
        for c_u, c_a, c_msg in _host_contradictions_for_issue(folded, host_sessions):
            host_check = "fail"
            mismatches.append(
                {
                    "category": "host_contradiction",
                    "target": f"brief:{c_u}#{c_a}",
                    "reason": c_msg,
                }
            )

    snapshot_max_comment_id = max(
        (
            int(c["id"])
            for c in issue.get("comments", [])
            if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
        ),
        default=0,
    )
    checks: dict[str, str] = {
        "write_log": "fail" if write_log_failed else "pass",
        "body_hash": body_check,
        "host_contradiction": host_check,
        "baseline_commits": "skipped",
        "worktrees": "skipped",
    }
    return ReconcileReport(
        issue=issue_ref,
        ok=not mismatches,
        snapshot_max_comment_id=snapshot_max_comment_id,
        mismatches=mismatches,
        pending_duplicates=pending_duplicates,
        checks=checks,
    )


def commit_pending_duplicates(
    wl_store: WriteLogStore,
    pending_duplicates: Sequence[dict[str, Any]],
    *,
    issue_ref: str = "",
) -> list[int]:
    """Idempotently persist verified `pending_duplicates` under `wl_store.write_session()`.

    Callers MUST hold the outer per-issue lock (`issue_lock`) and have verified `report.ok`
    before calling. Lock ordering is strictly `issue_lock` -> `write_session`.
    """
    if not pending_duplicates:
        return []
    committed: list[int] = []
    with wl_store.write_session():
        existing_by_issue: dict[str, dict[int, dict[str, Any]]] = {}
        for entry in pending_duplicates:
            if not isinstance(entry, dict):
                continue
            target_issue = str(entry.get("issue") or issue_ref)
            cid = entry.get("comment_id")
            if not target_issue or not isinstance(cid, int) or isinstance(cid, bool):
                continue
            issue_entries = existing_by_issue.get(target_issue)
            if issue_entries is None:
                issue_entries = wl_store.load_issue_entries(target_issue)
                existing_by_issue[target_issue] = issue_entries
            existing = issue_entries.get(cid)
            if (
                existing is not None
                and existing.get("duplicate_delivery") is True
                and existing.get("digest") == entry.get("digest")
                and existing.get("primary_comment_id") == entry.get("primary_comment_id")
            ):
                continue
            try:
                saved = wl_store.append_entry(dict(entry))
            except OSError as exc:
                ref_label = target_issue or issue_ref or "unknown"
                recovery = f"修复磁盘或权限后由搭档或调度执行 `loop sync --issue {ref_label}` 补记重复投递写入日志"
                raise CommitStageError(
                    f"阶段 B 补记重复投递写入日志失败（{ref_label} 评论 #{cid}）：{exc}。补救路径：{recovery}",
                    exit_code=4,
                    stage="B",
                    issue_ref=ref_label,
                    landed_comment_ids=[cid],
                    recovery=recovery,
                    details={
                        "pending_duplicate_comment_id": cid,
                        "committed_duplicate_ids": list(committed),
                    },
                    cause=exc,
                ) from exc
            issue_entries[cid] = saved
            committed.append(cid)
    return committed


def _is_owned_loop_issue(issue: dict[str, Any], owner: str) -> bool:
    return owner in issue_assignees(issue) and "loop" in set(issue.get("labels", []))


def cmd_reconcile(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
) -> int:
    """Pure read-only diagnostic CLI `loop reconcile [--issue <repo>#<number>]` (zero disk/Git writes)."""
    owner = config["owner"]
    wl_store = resolve_write_log_store(write_log, forge=forge)
    wl_store.verify_writable()
    intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))

    has_ro_flag = hasattr(forge, "read_only")
    prev_ro = getattr(forge, "read_only", False) if has_ro_flag else False
    if has_ro_flag:
        forge.read_only = True
    try:
        explicit_issue = getattr(args, "issue", None)
        if explicit_issue:
            iss = forge.get_issue(explicit_issue)
            targets = [iss] if _is_owned_loop_issue(iss, owner) else []
        else:
            targets = list(forge.list_loop_issues(config.get("repos", []), owner))

        reports = [
            reconcile_issue(
                iss,
                owner,
                write_log=wl_store,
                forge=forge,
                config=config,
                intent_store=intent_store,
                check_body=True,
                check_host=False,
            )
            for iss in targets
        ]
    finally:
        if has_ro_flag:
            forge.read_only = prev_ro

    all_ok = all(r.ok for r in reports)
    print(
        json.dumps(
            {"ok": all_ok, "issues": [r.to_dict() for r in reports]},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if all_ok else 1
