"""Pure read-only write-log digest, void-chain, duplicate-delivery, and bidirectional reconciliation helpers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterable, Iterator, Mapping

from .forge import format_issue_ref, now_iso, parse_issue_ref
from .paths import is_delivery_substage, is_fix_batch_unit
from .schema_core import (
    LOOP_BLOCK_RE,
    CorruptedRecord,
    evaluate_void_chain,
    is_valid_pid,
    parse_comment_record_readonly,
    validate_record_core_schema,
    validate_unit_brief_refs,
)


def content_digest(body: str) -> str:
    """Return SHA-256 hex digest of a comment body."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def comment_semantic_hash(comment: dict[str, Any]) -> str | None:
    """Compute a 64-char SHA-256 hash over structured fields (excluding `at`) and human-readable body."""
    body = comment.get("body", "")
    return _semantic_hash_by_body(body) if isinstance(body, str) else None


@lru_cache(maxsize=8192)
def _semantic_hash_by_body(body: str) -> str | None:
    rec = parse_comment_record_readonly({"body": body})
    if not isinstance(rec, dict):
        return None
    canonical_rec = {k: v for k, v in rec.items() if k != "at"}
    human_body = LOOP_BLOCK_RE.sub("", body).strip()
    payload = json.dumps(
        {"record": canonical_rec, "body": human_body},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonicalize_issue_ref(ref: str) -> str:
    """Normalize an issue number with the same parser used by the forge."""
    try:
        return format_issue_ref(*parse_issue_ref(ref))
    except ValueError:
        return ref


def canonical_issue_lock_key(issue_ref: str) -> str:
    """Normalize an issue or merge request reference into a stable lock key."""
    compact = re.sub(r"\s+", "", issue_ref.strip()).lower()
    if "#" in compact:
        return canonicalize_issue_ref(compact)
    repo, _, number = compact.rpartition("!")
    if repo and number.isdecimal():
        return f"{repo}!{int(number)}"
    return compact


def iter_issue_entries(
    issue_ref: str, entries: Iterable[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    """Match historical issue aliases without altering the original log entries."""
    canonical_ref = canonicalize_issue_ref(issue_ref)
    for entry in entries:
        ref = entry.get("issue") if isinstance(entry, dict) else None
        if isinstance(ref, str) and canonicalize_issue_ref(ref) == canonical_ref:
            yield entry


def index_issue_entries(
    issue_ref: str, entries: Iterable[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Index an issue's latest log entry for each comment ID."""
    indexed: dict[int, dict[str, Any]] = {}
    for entry in iter_issue_entries(issue_ref, entries):
        cid = entry.get("comment_id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            indexed[cid] = entry
    return indexed


def _brief_key_matches_record(brief_key: str, rec: dict[str, Any]) -> bool:
    if not brief_key:
        return False
    local_brief = brief_key.rsplit(":brief:", 1)[-1]
    expected_local = f"brief:{local_brief}" if not local_brief.startswith("brief:") else local_brief
    refs = rec.get("refs") or []
    if isinstance(refs, list) and (brief_key in refs or expected_local in refs):
        return True
    stage = rec.get("stage")
    attempt = rec.get("attempt")
    if stage and attempt is not None and expected_local == f"brief:{stage}#{attempt}":
        return True
    return False


def _is_valid_duplicate_primary(
    comment: dict[str, Any],
    parsed: dict[str, Any],
    actual_sem_hash: str,
    primary_cid: int,
    entry: dict[str, Any],
    comments_by_id: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> bool:
    cid = comment.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool):
        return False
    if primary_cid == cid or primary_cid in voided_ids:
        return False
    if entry.get("duplicate_delivery") is True:
        return False
    if entry.get("key") != parsed.get("key"):
        return False
    primary_sem_hash = entry.get("semantic_hash")
    if not isinstance(primary_sem_hash, str) or primary_sem_hash != actual_sem_hash:
        return False
    pre_max = entry.get("pre_write_max_comment_id")
    if not isinstance(pre_max, int) or isinstance(pre_max, bool) or cid <= pre_max:
        return False
    brief_key = entry.get("brief_key")
    if not isinstance(brief_key, str) or not _brief_key_matches_record(brief_key, parsed):
        return False

    primary_comment = comments_by_id.get(primary_cid)
    if primary_comment is None or primary_comment.get("author") != comment.get("author"):
        return False
    if content_digest(str(primary_comment.get("body", ""))) != entry.get("digest"):
        return False
    primary_rec = parse_comment_record_readonly(primary_comment)
    if not isinstance(primary_rec, dict) or primary_rec.get("key") != parsed.get("key"):
        return False
    if comment_semantic_hash(primary_comment) != primary_sem_hash:
        return False
    return (
        parsed.get("by") == primary_rec.get("by")
        and parsed.get("stage") == primary_rec.get("stage")
        and parsed.get("attempt") == primary_rec.get("attempt")
        and parsed.get("refs") == primary_rec.get("refs")
    )


def _find_duplicate_delivery_primary(
    comment: dict[str, Any],
    parsed: dict[str, Any],
    logged: Mapping[int, dict[str, Any]],
    comments_by_id: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> int | None:
    """Return primary comment_id iff `comment` is a provable duplicate delivery of an already logged primary."""
    actual_sem_hash = comment_semantic_hash(comment)
    if not actual_sem_hash:
        return None
    for primary_cid, entry in sorted(logged.items()):
        if _is_valid_duplicate_primary(comment, parsed, actual_sem_hash, primary_cid, entry, comments_by_id, voided_ids):
            return primary_cid
    return None


def _index_issue_logged_entries(
    issue_ref: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    logged_by_cid: dict[int, dict[str, Any]] = {}
    dup_entries_by_cid: dict[int, list[dict[str, Any]]] = {}
    if logged_entries is None:
        return logged_by_cid, dup_entries_by_cid
    if isinstance(logged_entries, Mapping):
        for raw_cid, entry in logged_entries.items():
            if isinstance(raw_cid, int) and not isinstance(raw_cid, bool) and isinstance(entry, dict):
                logged_by_cid[raw_cid] = entry
                if entry.get("duplicate_delivery") is True:
                    dup_entries_by_cid.setdefault(raw_cid, []).append(entry)
    else:
        for entry in iter_issue_entries(issue_ref, logged_entries):
            raw_cid = entry.get("comment_id")
            if isinstance(raw_cid, int) and not isinstance(raw_cid, bool):
                logged_by_cid[raw_cid] = entry
                if entry.get("duplicate_delivery") is True:
                    dup_entries_by_cid.setdefault(raw_cid, []).append(entry)
    return logged_by_cid, dup_entries_by_cid


def resolve_trusted_voided_ids(
    issue: dict[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
    *,
    require_logged: bool = True,
) -> tuple[set[int], set[int]]:
    """Resolve trusted voided target comment IDs via reverse-chronological single-pass evaluation.

    When `require_logged=True`, each `void` comment itself must exist in `logged_entries` with
    `kind == "void"` and matching SHA-256 `digest` (the target comment is NOT required to be logged,
    preserving the R4-I3 recovery path where partner voids an unlogged bad comment).
    Returns `(trusted_voided_target_ids, untrusted_void_cids)`.
    """
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    logged_by_cid, _ = _index_issue_logged_entries(issue_ref, logged_entries) if require_logged else ({}, {})
    trusted_pairs: list[tuple[int, int]] = []
    untrusted_void_cids: set[int] = set()

    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        parsed = parse_comment_record_readonly(c)
        if not (isinstance(parsed, dict) and parsed.get("kind") == "void" and parsed.get("by") == "搭档"):
            continue
        v_cid = c.get("id")
        target_cid = parsed.get("comment")
        if not (
            isinstance(v_cid, int)
            and not isinstance(v_cid, bool)
            and isinstance(target_cid, int)
            and not isinstance(target_cid, bool)
        ):
            continue
        if require_logged:
            entry = logged_by_cid.get(v_cid)
            if (
                entry is None
                or entry.get("kind") != "void"
                or entry.get("digest") != content_digest(str(c.get("body", "")))
            ):
                untrusted_void_cids.add(v_cid)
                continue
        trusted_pairs.append((v_cid, target_cid))

    trusted_voided_targets, _ = evaluate_void_chain(trusted_pairs)
    return trusted_voided_targets, untrusted_void_cids


def find_verified_duplicate_cids(
    issue: dict[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]],
    voided_ids: set[int] | None = None,
) -> set[int]:
    """Read-only identification of verified `duplicate_delivery` comments:
    both entries already logged with `duplicate_delivery: true` and unlogged late duplicates
    verified against a logged primary entry."""
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    logged_by_cid, dup_entries_by_cid = _index_issue_logged_entries(issue_ref, logged_entries)
    if not logged_by_cid:
        return set()

    comments_by_id: dict[int, dict[str, Any]] = {}
    for c in issue.get("comments", []):
        cid = c.get("id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            comments_by_id[cid] = c
    if voided_ids is not None:
        computed_voided = set(voided_ids)
    else:
        computed_voided, _ = resolve_trusted_voided_ids(issue, owner, logged_by_cid, require_logged=True)

    verified: set[int] = set()
    for c in issue.get("comments", []):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid in computed_voided or c.get("author") != owner:
            continue
        parsed = parse_comment_record_readonly(c)
        if not isinstance(parsed, dict) or parsed.get("kind") == "ledger" or not isinstance(parsed.get("key"), str) or not parsed["key"]:
            continue
        actual_sem = comment_semantic_hash(c)
        if not actual_sem:
            continue
        log_entry = logged_by_cid.get(cid)
        if log_entry is None:
            if _find_duplicate_delivery_primary(c, parsed, logged_by_cid, comments_by_id, computed_voided) is not None:
                verified.add(cid)
            continue
        if log_entry.get("duplicate_delivery") is not True:
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        for de in dup_entries_by_cid.get(cid, [log_entry]):
            if de.get("digest") != actual_digest:
                continue
            if de.get("semantic_hash") is not None and de.get("semantic_hash") != actual_sem:
                continue
            pcid = de.get("primary_comment_id")
            if isinstance(pcid, int) and not isinstance(pcid, bool):
                p_entry = logged_by_cid.get(pcid)
                if p_entry is not None and _is_valid_duplicate_primary(
                    c, parsed, actual_sem, pcid, p_entry, comments_by_id, computed_voided
                ):
                    verified.add(cid)
                    break
    return verified


def is_takeover_void_entry(entry: Any) -> bool:
    """Return True iff a write-log entry was recorded by partner `loop void` during cold-machine takeover."""
    return isinstance(entry, Mapping) and entry.get("takeover_void") is True


def has_non_takeover_void_issue_log(
    issue_ref: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None,
) -> bool:
    """Return True iff `logged_entries` contains any non-`takeover_void` entry for `issue_ref`."""
    if logged_entries is None:
        return False
    if isinstance(logged_entries, Mapping):
        return any(
            isinstance(entry, Mapping) and not is_takeover_void_entry(entry)
            for entry in logged_entries.values()
        )
    return any(
        not is_takeover_void_entry(entry)
        for entry in iter_issue_entries(issue_ref, logged_entries)
    )


def issue_has_owner_non_ledger_records(issue: Mapping[str, Any], owner: str) -> bool:
    """Return True iff the platform issue has any owner-authored loop:v1 non-ledger (or malformed) comment."""
    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        parsed = parse_comment_record_readonly(c)
        if isinstance(parsed, CorruptedRecord):
            return True
        if isinstance(parsed, dict) and parsed.get("kind") != "ledger":
            return True
    return False


def is_issue_takeover_pending(
    issue: Mapping[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None,
) -> bool:
    """Return True iff this non-ended issue has platform Loop records but no non-`takeover_void` local log."""
    if logged_entries is None:
        return False
    if "loop:已结束" in (issue.get("labels") or []):
        return False
    issue_ref = canonicalize_issue_ref(str(issue.get("ref") or f"{issue['repo']}#{issue['number']}"))
    if has_non_takeover_void_issue_log(issue_ref, logged_entries):
        return False
    return issue_has_owner_non_ledger_records(issue, owner)


@dataclass(frozen=True)
class WriteLogAnalysis:
    mismatches: list[dict[str, Any]]
    pending_duplicates: list[dict[str, Any]]
    trusted_voided_ids: set[int]
    untrusted_void_cids: set[int]
    unlogged_cids: set[int]
    takeover_pending: bool = False


def _analyze_issue_write_log_entries(
    issue: dict[str, Any],
    owner: str,
    logged: dict[int, dict[str, Any]],
) -> WriteLogAnalysis:
    """Core pure read-only bidirectional analysis over an already-indexed `logged` mapping."""
    issue_ref = canonicalize_issue_ref(issue.get("ref") or f"{issue['repo']}#{issue['number']}")
    if is_issue_takeover_pending(issue, owner, logged):
        trusted_voided_ids, _ = resolve_trusted_voided_ids(issue, owner, logged, require_logged=False)
        return WriteLogAnalysis(
            mismatches=[],
            pending_duplicates=[],
            trusted_voided_ids=trusted_voided_ids,
            untrusted_void_cids=set(),
            unlogged_cids=set(),
            takeover_pending=True,
        )

    comments_by_id: dict[int, dict[str, Any]] = {}
    for c in issue.get("comments", []):
        cid_raw = c.get("id")
        if isinstance(cid_raw, int) and not isinstance(cid_raw, bool):
            comments_by_id[cid_raw] = c

    trusted_voided_ids, untrusted_void_cids = resolve_trusted_voided_ids(
        issue, owner, logged, require_logged=has_non_takeover_void_issue_log(issue_ref, logged)
    )
    effective_logged = dict(logged)
    mismatches: list[dict[str, Any]] = []
    pending_duplicates: list[dict[str, Any]] = []
    reported_cids: set[int] = set()
    unlogged_cids: set[int] = set()

    for c in issue.get("comments", []):
        if c.get("author") != owner:
            continue
        cid = c.get("id")
        if cid in trusted_voided_ids:
            continue
        parsed = parse_comment_record_readonly(c)
        if parsed is None or (isinstance(parsed, dict) and parsed.get("kind") == "ledger"):
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        log_entry = effective_logged.get(cid)
        is_int_cid = isinstance(cid, int) and not isinstance(cid, bool)
        if log_entry is None:
            if isinstance(parsed, dict):
                primary_cid = _find_duplicate_delivery_primary(c, parsed, effective_logged, comments_by_id, trusted_voided_ids)
                if primary_cid is not None:
                    dup_entry = {
                        "issue": issue_ref, "comment_id": int(cid), "key": parsed["key"], "kind": parsed["kind"],
                        "digest": actual_digest, "duplicate_delivery": True, "primary_comment_id": primary_cid,
                        "semantic_hash": comment_semantic_hash(c), "at": now_iso(),
                    }
                    pending_duplicates.append(dup_entry)
                    effective_logged[int(cid)] = dup_entry
                    continue
            mismatches.append({"comment_id": cid, "reason": "评论 ID 不在本机写入日志中"})
            if is_int_cid:
                reported_cids.add(cid)
                unlogged_cids.add(cid)
        elif log_entry.get("digest") != actual_digest:
            mismatches.append({"comment_id": cid, "reason": "评论内容与本机写入日志摘要不符"})
            if is_int_cid:
                reported_cids.add(cid)
        elif log_entry.get("duplicate_delivery") is True:
            primary_cid = (
                _find_duplicate_delivery_primary(c, parsed, effective_logged, comments_by_id, trusted_voided_ids)
                if isinstance(parsed, dict)
                else None
            )
            actual_sem = comment_semantic_hash(c)
            if (
                primary_cid is None
                or log_entry.get("primary_comment_id") != primary_cid
                or (log_entry.get("semantic_hash") is not None and log_entry.get("semantic_hash") != actual_sem)
            ):
                mismatches.append({"comment_id": cid, "reason": "duplicate_delivery 副本与主日志语义或水位不匹配"})
                if is_int_cid:
                    reported_cids.add(cid)

    for cid, entry in sorted(logged.items()):
        if cid in trusted_voided_ids or entry.get("kind") == "ledger" or cid in reported_cids:
            continue
        if cid not in comments_by_id:
            mismatches.append({"comment_id": cid, "reason": "平台上缺失本机已记录的评论"})
            continue
        c = comments_by_id[cid]
        if c.get("author") != owner:
            mismatches.append({"comment_id": cid, "reason": "平台评论作者与负责人不符"})
            continue
        actual_digest = content_digest(str(c.get("body", "")))
        parsed = parse_comment_record_readonly(c)
        stripped_or_ledger = parsed is None or (isinstance(parsed, dict) and parsed.get("kind") == "ledger")
        if actual_digest != entry.get("digest"):
            reason = (
                "评论内容与本机写入日志摘要不符（结构化记录被移除或改写为 ledger）"
                if stripped_or_ledger
                else "评论内容与本机写入日志摘要不符"
            )
            mismatches.append({"comment_id": cid, "reason": reason})
        elif stripped_or_ledger:
            mismatches.append({"comment_id": cid, "reason": "结构化记录被移除或改写为 ledger"})

    return WriteLogAnalysis(
        mismatches=mismatches,
        pending_duplicates=pending_duplicates,
        trusted_voided_ids=trusted_voided_ids,
        untrusted_void_cids=untrusted_void_cids,
        unlogged_cids=unlogged_cids,
    )


@dataclass(frozen=True)
class WriteLogInflightInfo:
    """In-flight receipt sub-comments derived strictly from verified write-log entries."""

    partial_cids: set[int]
    inflight_design_hashes: set[str]


def exact_brief_key_matches(raw_ref: Any, issue_ref: str, local_brief_key: str) -> bool:
    """Return True iff `raw_ref` refers to `local_brief_key` on `issue_ref` (rejects cross-issue refs)."""
    if not isinstance(raw_ref, str):
        return False
    text = raw_ref.strip()
    if not text:
        return False
    if text == local_brief_key:
        return True
    if ":brief:" in text:
        ref_issue, rest = text.split(":brief:", 1)
        return canonicalize_issue_ref(ref_issue) == canonicalize_issue_ref(issue_ref) and f"brief:{rest}" == local_brief_key
    return False


def _subcomment_role_and_unit_valid(by: Any, kind: str, unit: str) -> bool:
    if kind == "design":
        return by == "阶段" and unit in {"1", "2"}
    if kind == "review":
        if by == "阶段":
            return is_delivery_substage(unit)
        if by == "修复":
            return is_fix_batch_unit(unit)
        return False
    if kind == "problem":
        return by == "阶段" and unit == "4"
    return False


def derive_write_log_inflight(
    issue: Mapping[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]],
    *,
    voided_ids: set[int] | None = None,
) -> WriteLogInflightInfo:
    """Derive in-flight receipt sub-comments (`design`/`review`/`problem`) purely from `write-log`.

    Shared single source of truth for `next`, `patrol`, and `reconcile`:
    a sub-comment is in-flight iff author == owner, write-log digest matches, `brief_key` matches,
    and that attempt has neither an effective terminal receipt/ruling nor an effective `stopped`.
    """
    issue_ref = canonicalize_issue_ref(str(issue.get("ref") or f"{issue['repo']}#{issue['number']}"))
    nondup_logs: dict[int, list[dict[str, Any]]] = {}
    if isinstance(logged_entries, Mapping):
        for raw_cid, entry in logged_entries.items():
            if (
                isinstance(raw_cid, int)
                and not isinstance(raw_cid, bool)
                and isinstance(entry, dict)
                and entry.get("duplicate_delivery") is not True
            ):
                nondup_logs.setdefault(raw_cid, []).append(entry)
    else:
        for entry in iter_issue_entries(issue_ref, logged_entries):
            raw_cid = entry.get("comment_id")
            if (
                isinstance(raw_cid, int)
                and not isinstance(raw_cid, bool)
                and entry.get("duplicate_delivery") is not True
            ):
                nondup_logs.setdefault(raw_cid, []).append(entry)
    if not nondup_logs:
        return WriteLogInflightInfo(partial_cids=set(), inflight_design_hashes=set())

    if voided_ids is not None:
        trusted_voided = set(voided_ids)
    else:
        trusted_voided, _ = resolve_trusted_voided_ids(dict(issue), owner, logged_entries, require_logged=True)

    active: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for c in issue.get("comments", []):
        cid = c.get("id")
        if (
            not isinstance(cid, int)
            or isinstance(cid, bool)
            or cid in trusted_voided
            or c.get("author") != owner
        ):
            continue
        rec = parse_comment_record_readonly(c)
        if isinstance(rec, dict):
            active.append((cid, c, rec))
    active.sort(key=lambda item: item[0])

    briefs: dict[tuple[str, int], int] = {}
    terminal_attempts: set[tuple[str, int]] = set()
    for cid, _, rec in active:
        unit = str(rec.get("stage") or "")
        attempt = rec.get("attempt")
        if not unit or type(attempt) is not int or attempt < 1:
            continue
        kind = rec.get("kind")
        key = rec.get("key")
        bkey = f"brief:{unit}#{attempt}"
        if kind == "brief" and key == bkey and rec.get("by") == "调度":
            briefs.setdefault((unit, attempt), cid)
        if (kind == "stopped" and key == f"stopped:{bkey}") or (
            kind in {"receipt", "ruling"} and key == f"{kind}:{unit}#{attempt}"
        ):
            terminal_attempts.add((unit, attempt))

    partial_cids: set[int] = set()
    inflight_design_hashes: set[str] = set()
    for cid, comment, rec in active:
        candidates = nondup_logs.get(cid)
        if not candidates:
            continue
        if validate_record_core_schema(rec) is not None:
            continue
        if rec.get("by") not in {"阶段", "修复"}:
            continue
        kind = rec.get("kind")
        if kind not in {"design", "review", "problem"}:
            continue
        unit = str(rec.get("stage") or "")
        attempt = rec.get("attempt")
        if not unit or type(attempt) is not int or attempt < 1 or not _subcomment_role_and_unit_valid(rec.get("by"), kind, unit):
            continue
        if kind == "problem" and not is_valid_pid(rec.get("pid")):
            continue
        brief_id = briefs.get((unit, attempt))
        bkey = f"brief:{unit}#{attempt}"
        if brief_id is None or brief_id >= cid or (unit, attempt) in terminal_attempts:
            continue
        refs = rec.get("refs") or []
        if not isinstance(refs, list) or not any(exact_brief_key_matches(r, issue_ref, bkey) for r in refs):
            continue
        if validate_unit_brief_refs(rec, issue_ref, {f"brief:{u}#{a}": True for (u, a) in briefs}) is not None:
            continue
        body_digest = content_digest(str(comment.get("body", "")))
        sem_hash = comment_semantic_hash(comment)
        for entry in candidates:
            if entry.get("digest") != body_digest:
                continue
            if "author" in entry and entry["author"] != owner:
                continue
            if not exact_brief_key_matches(entry.get("brief_key"), issue_ref, bkey):
                continue
            if "key" in entry and entry["key"] != rec.get("key"):
                continue
            if "kind" in entry and entry["kind"] != kind:
                continue
            if "semantic_hash" in entry and entry["semantic_hash"] != sem_hash:
                continue
            if "pre_write_max_comment_id" in entry:
                pre_max = entry["pre_write_max_comment_id"]
                if type(pre_max) is not int or not (0 <= pre_max < cid):
                    continue
            partial_cids.add(cid)
            if kind == "design":
                dhash = rec.get("hash")
                if isinstance(dhash, str) and dhash.strip():
                    inflight_design_hashes.add(dhash.strip())
            break

    return WriteLogInflightInfo(partial_cids=partial_cids, inflight_design_hashes=inflight_design_hashes)
