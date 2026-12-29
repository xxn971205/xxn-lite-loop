"""Stage C derived ledger view & label synchronization with anomaly freeze protection."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .action_recheck import hydrate_and_fold_issue, query_host_sessions_for_eval
from .claim_store import list_unreleased_claim_issue_refs
from .host_sessions import resolve_host_session_store
from .pr_hydration import _resolve_hydration_fold
from .engine.state import _extract_comment_human_body, is_merge_unit
from .body_hash import issue_body_sha256, issue_body_matches_hash
from .commit_errors import CommitStageError
from .engine import _unresolved_reconcile_bell, compute_labels, render_ledger_body, resolve_issue_participating_repos
from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError, UnavailableHostSessionStore, now_iso
from .patrol_store import PatrolRuntimeStore, _is_ended_label_legitimate, build_ended_anchor
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks
from .schema import ValidationError, parse_comment_record, render_record_comment
from .write_log import (
    WriteLogStore,
    WriteLogCorruptedError,
    find_verified_duplicate_cids,
    has_non_takeover_void_issue_log,
    analyze_issue_write_log,
    find_residual_receipt_intents,
    canonicalize_issue_ref,
    index_issue_entries,
    is_issue_takeover_pending,
    resolve_compat_fallback_dir,
    resolve_write_log_store,
)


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


def ledger_anchor_refs(anchors: dict[str, str]) -> list[str]:
    from .baseline_integrity import BASELINE_ANCHOR_REF_PREFIX

    return [f"{BASELINE_ANCHOR_REF_PREFIX}{repo}:{sha}" for repo, sha in sorted(anchors.items())]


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
        if "loop:已结束" not in labels:
            anchors_for_ledger.update(remote_anchors)

    body_hash = issue_body_sha256(issue.get("body"))[:12]
    ledger_refs = ledger_anchor_refs(anchors_for_ledger)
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


def actual_ledger(issue, folded):
    for comment in issue.get("comments") or []:
        if comment.get("id") == folded.ledger_comment_id:
            meta = parse_comment_record(comment)
            if isinstance(meta, dict) and meta.get("kind") == "ledger":
                return meta, _extract_comment_human_body(comment["body"])
    return None, ""


def ended_view_digest(issue, folded, fallback_dir):
    """Validate the rendered ledger, allowing only progress fields that depend on remote merges."""
    labels, meta, body, _, _ = build_expected_ledger_view(issue, folded, fallback_dir=fallback_dir)
    actual, text = actual_ledger(issue, folded)
    if (sorted(issue.get("labels") or []) != labels or not actual
            or {k: v for k, v in actual.items() if k != "at"} != meta):
        return None
    expected, lines = body.splitlines(), text.splitlines()
    if len(lines) != len(expected) or not lines[0].startswith("- 生命周期：已结束 | "):
        return None
    stages = folded.plan["stages"] if folded.plan else []
    complete = folded.close["result"] == "完成"
    if stages and (complete or any(is_merge_unit(st["id"]) for st in stages)):
        prefix = expected[0].partition(" | 当前阶段：")[0] + " | 当前阶段："
        allowed = {"全部完成"}
        if not complete:
            allowed.update(f"{st['id']} {st['name']}" for st in stages)
        if lines[0] not in {prefix + name for name in allowed}:
            return None
        expected[0] = lines[0]
        after_merge = False
        for index, stage in enumerate(stages, start=len(lines) - len(stages)):
            after_merge = after_merge or is_merge_unit(stage["id"])
            if complete or after_merge:
                prefix = expected[index].rpartition("：")[0] + "："
                if lines[index] not in ({prefix + "已完成"} if complete else {prefix + "已完成", prefix + "未完成"}):
                    return None
                expected[index] = lines[index]
    return canonical_ledger_view_digest(labels, actual, text) if lines == expected else None


def _verified_close_anchor(forge, ref, owner, wl_store, config, fb_dir, rendered):
    issue = forge.get_issue(ref)
    entries = wl_store.load_all_entries()
    analysis = analyze_issue_write_log(issue, owner, logged_entries=entries)
    if (analysis.mismatches or analysis.untrusted_void_cids or not has_non_takeover_void_issue_log(ref, entries)
            or getattr(wl_store, "last_warnings", None)):
        return None
    folded, _ = _resolve_hydration_fold(
        issue, owner, verified_dup_cids=find_verified_duplicate_cids(issue, owner, entries), untrusted_void_cids=set(),
    )
    claims, degraded = list_unreleased_claim_issue_refs([issue["repo"]], write_log=wl_store)
    host = resolve_host_session_store(None, config or {})
    if isinstance(host, UnavailableHostSessionStore):
        host = forge
    sessions = query_host_sessions_for_eval(host)
    if (degraded or ref in claims or find_residual_receipt_intents(issue_ref=ref, write_log=wl_store)
            or (sessions is None and host is not forge)
            or "loop:已结束" not in issue.get("labels", [])
            or not _is_ended_label_legitimate(issue, folded, sessions)
            or issue_anomaly_view_freeze_reason(folded)
            or (folded.design and not issue_body_matches_hash(issue.get("body"), folded.design["hash"]))
            or not any(c.get("id") == folded.ledger_comment_id and c.get("body") == rendered
                       for c in issue.get("comments", []))
            or not ended_view_digest(issue, folded, fb_dir)):
        return
    return build_ended_anchor(issue, ref, entries, verified_at=now_iso())


def _persist_synced_view_digest(
    canonical_ref: str, view_digest: str, *, fallback_dir: Path | None = None, anchor: dict[str, Any] | None = None,
) -> None:
    """Best-effort locked record of the latest clean synced view digest via shared `PatrolRuntimeStore`."""
    try:
        PatrolRuntimeStore(fallback_dir=fallback_dir).update(
            issue_updates={
                canonical_ref: {
                    **({"ended_anchor": anchor, "unsettled_closed": None, "takeover_fingerprint": None} if anchor else {}),
                    "last_synced_view_digest": view_digest,
                    "pending_view_lag_rounds": 0,
                    "pending_view_lag_expected_digest": "",
                }
            }
        )
    except (OSError, ValueError, TypeError) as exc:
        print(f"WARNING: patrol-runtime.json 更新失败：{exc}", file=sys.stderr)


def _sync_labels_and_ledger(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    config: dict[str, Any] | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    anchor_to_publish: tuple[str, str] | None = None,
    preflight_only: bool = False,
) -> dict[str, Any]:
    """Refresh derived views (frozen on active anomaly), or publish one pre-merge anchor without changing labels."""
    wl_store = resolve_write_log_store(write_log, forge=forge)
    raw_issue = forge.get_issue(issue_ref)
    canonical_ref = canonicalize_issue_ref(str(raw_issue.get("ref") or f"{raw_issue['repo']}#{raw_issue['number']}"))
    if write_log_entries is not None:
        all_entries = list(write_log_entries)
    else:
        try:
            all_entries = wl_store.load_all_entries()
        except OSError as exc:
            recovery = f"修复磁盘或权限后由搭档或调度重试 `loop sync --issue {canonical_ref}`"
            raise CommitStageError(
                f"阶段 B sync 读取本机 write-log.jsonl 失败，已跳过台账刷新以保护过程评论（{canonical_ref}）：{exc}。补救路径：{recovery}",
                exit_code=4, stage="B", issue_ref=canonical_ref, recovery=recovery, cause=exc,
            ) from exc
    logged_issue = index_issue_entries(canonical_ref, all_entries)
    if is_issue_takeover_pending(raw_issue, owner, all_entries):
        return {
            "synced": False,
            "view_sync_skipped_due_to_anomaly": True,
            "skipped_takeover_pending": True,
            "reason": f"需求 {canonical_ref} 处于待接管状态，禁止覆盖派生标签与台账评论",
        }
    issue, folded = hydrate_and_fold_issue(forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries)

    guard = outbound_guard(config or {}, canonical_ref, participants=resolve_issue_participating_repos(folded))
    if preflight_only and not folded.intake:
        return {}
    if anchor_to_publish is None:
        freeze_reason = issue_anomaly_view_freeze_reason(folded)
        if freeze_reason is not None:
            return {"synced": False, "view_sync_skipped_due_to_anomaly": True, "reason": freeze_reason}

    fb_dir = resolve_compat_fallback_dir(None, forge=forge, write_log=wl_store)
    labels, ledger_record, ledger_body, view_digest, noop_anchor = build_expected_ledger_view(
        issue, folded, fallback_dir=fb_dir, anchor_to_publish=anchor_to_publish, include_at=True
    )
    if noop_anchor:
        return {"synced": False, "view_sync_skipped_due_to_anomaly": False}
    rendered = render_record_comment(issue["title"], ledger_record, ledger_body)
    preflight_payloads: dict[str, Any] = {"ledger_comment": rendered}
    if anchor_to_publish is None:
        preflight_payloads["labels"] = labels
    assert_no_remote_local_path_leaks(preflight_payloads, context=f"同步台账 {canonical_ref}", guard=guard)
    if preflight_only:
        return {}
    if anchor_to_publish is None:
        forge.update_issue(canonical_ref, labels=labels)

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
        anchor = None
        if "loop:已结束" in labels:
            try:
                anchor = _verified_close_anchor(forge, canonical_ref, owner, wl_store, config, fb_dir, rendered)
            except (ForgeError, OSError, ValueError, ValidationError, WriteLogCorruptedError) as exc:
                print(f"WARNING: {canonical_ref} 结单锚点回读失败：{exc}", file=sys.stderr)
        _persist_synced_view_digest(canonical_ref, view_digest, fallback_dir=fb_dir, anchor=anchor)
    return {"synced": True, "view_sync_skipped_due_to_anomaly": False, "view_digest": view_digest}


def _try_nonfatal_sync_detail(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    config: dict[str, Any] | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Stage C: Best-effort derived view refresh returning `(warning_or_none, sync_status)`."""
    try:
        res = _sync_labels_and_ledger(
            forge,
            issue_ref,
            owner,
            config=config, write_log=write_log,
            write_log_entries=write_log_entries,
        )
        return None, res if isinstance(res, dict) else {}
    except (ForgeError, CommitStageError, ValidationError) as exc:
        msg = f"派生视图刷新失败（不影响已提交结果），请由搭档或调度运行 `loop sync --issue {issue_ref}` 修复：{exc}"
        print(f"WARNING: {msg}", file=sys.stderr)
        return msg, {}


def _try_nonfatal_sync(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    config: dict[str, Any] | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
) -> str | None:
    """Stage C: Best-effort derived view refresh after committed write (never masks committed success)."""
    return _try_nonfatal_sync_detail(
        forge,
        issue_ref,
        owner,
        config=config, write_log=write_log,
        write_log_entries=write_log_entries,
    )[0]
