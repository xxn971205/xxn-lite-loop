"""Astra B3 4-state receipt-intent persistence, pending-item settlement, and trusted_inflight observation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .body_hash import (
    issue_body_matches_hash,
    issue_body_matches_sha256,
    issue_body_sha256,
)
from .engine import fold_issue, running_session_stop_reason
from .forge import ForgeNetworkError, ForgeRateLimitError
from .schema import ValidationError, parse_comment_record
from .forge import now_iso
from .write_log import (
    WriteLogStore,
    comment_semantic_hash,
    content_digest,
    find_verified_duplicate_cids,
    iter_issue_entries,
    resolve_loop_storage_dir,
    resolve_trusted_voided_ids,
)

DEFAULT_POST_SETTLE_SECONDS = 120
MAX_POST_SETTLE_SECONDS_EXCLUSIVE = 300
DEFAULT_RECEIPT_RESUME_GRACE_SECONDS = 300

_PENDING_ITEM_STATES = frozenset({"unsent", "not_delivered", "delivery_unknown", "landed_unlogged"})
_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _positive_finite_number(raw: Any, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValidationError(f"配置项 {name}={raw!r} 非法：必须为正数（B3）")
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValidationError(f"配置项 {name}={raw!r} 非法：必须大于 0（B3）")
    return val


def resolve_receipt_resume_grace_seconds(config: dict[str, Any] | None) -> float:
    """Resolve `receipt_resume_grace_seconds` (default 300, must be > 0)."""
    cfg = config or {}
    raw = cfg.get("receipt_resume_grace_seconds")
    return float(DEFAULT_RECEIPT_RESUME_GRACE_SECONDS) if raw is None else _positive_finite_number(raw, "receipt_resume_grace_seconds")


def resolve_post_settle_seconds(config: dict[str, Any] | None) -> float:
    """Resolve `post_settle_seconds` (default 120; hard bounds: 0 < val < 300 and val < receipt_resume_grace_seconds)."""
    grace = resolve_receipt_resume_grace_seconds(config)
    raw = (config or {}).get("post_settle_seconds")
    val = float(DEFAULT_POST_SETTLE_SECONDS) if raw is None else _positive_finite_number(raw, "post_settle_seconds")
    if val >= MAX_POST_SETTLE_SECONDS_EXCLUSIVE:
        raise ValidationError(f"配置项 post_settle_seconds={val:g} 非法：必须严格小于 {MAX_POST_SETTLE_SECONDS_EXCLUSIVE} 秒（B3）")
    if val >= grace:
        raise ValidationError(f"配置项 post_settle_seconds={val:g} 非法：必须严格小于 receipt_resume_grace_seconds={grace:g}（B3）")
    return val


def _safe_intent_filename(fq_brief: str) -> str:
    slug = _SLUG_UNSAFE_RE.sub("-", fq_brief).strip(".-")[:48] or "intent"
    digest = hashlib.sha256(fq_brief.encode("utf-8")).hexdigest()[:16]
    return f"{slug}-{digest}.json"


class ReceiptIntentStore:
    """Atomic disk persistence for `<loop_home>/receipt-intents/<slug>-<sha256[:16]>.json`."""

    def __init__(self, *, fallback_dir: Path | None = None) -> None:
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None

    @property
    def intents_dir(self) -> Path:
        return resolve_loop_storage_dir(fallback_dir=self.fallback_dir) / "receipt-intents"

    def path_for(self, fq_brief: str) -> Path:
        return self.intents_dir / _safe_intent_filename(fq_brief)

    def load(self, fq_brief: str) -> dict[str, Any] | None:
        direct = self.path_for(fq_brief)
        candidates = ([direct] if direct.is_file() else []) + (
            [p for p in sorted(self.intents_dir.glob("*.json")) if p != direct] if self.intents_dir.is_dir() else []
        )
        for path in candidates:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(data, dict) and data.get("fq_brief") == fq_brief:
                return data
        return None

    def save(self, intent: dict[str, Any]) -> Path:
        target = self.path_for(str(intent["fq_brief"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(intent, ensure_ascii=False, indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=str(target.parent), prefix=".intent-", suffix=".tmp", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return target

    def delete(self, fq_brief: str) -> bool:
        removed = False
        direct = self.path_for(fq_brief)
        if direct.exists():
            direct.unlink()
            removed = True
        if self.intents_dir.is_dir():
            for path in sorted(self.intents_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    continue
                if isinstance(data, dict) and data.get("fq_brief") == fq_brief:
                    path.unlink()
                    removed = True
        return removed

    def list_for_issue(self, issue_ref: str) -> list[dict[str, Any]]:
        if not self.intents_dir.is_dir():
            return []
        found: list[dict[str, Any]] = []
        for path in sorted(self.intents_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(data, dict) and data.get("issue") == issue_ref:
                found.append(data)
        return found


@dataclass
class SettleResult:
    issue: dict[str, Any]
    intent: dict[str, Any]
    changed: bool = False
    settle_wait_keys: list[str] = field(default_factory=list)
    resend_allowed_keys: list[str] = field(default_factory=list)
    exhausted_resend_keys: list[str] = field(default_factory=list)
    network_retry_keys: list[str] = field(default_factory=list)
    author_mismatch_items: list[dict[str, Any]] = field(default_factory=list)
    all_committed: bool = False


@dataclass
class TrustedInflightInfo:
    partial_cids: set[int] = field(default_factory=set)
    inflight_briefs: set[str] = field(default_factory=set)
    reconcile_cids: set[int] = field(default_factory=set)
    tampered_cids: set[int] = field(default_factory=set)
    inflight_body_hashes: set[str] = field(default_factory=set)
    verified_dup_cids: set[int] = field(default_factory=set)


def owner_voided_ids(
    issue: dict[str, Any],
    owner: str,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
) -> set[int]:
    voided, _ = resolve_trusted_voided_ids(
        issue,
        owner,
        logged_entries,
        require_logged=(logged_entries is not None),
    )
    return voided


def _same_brief_ref(ref: Any, local_brief: str, issue_ref: str) -> bool:
    return isinstance(ref, str) and ref in {local_brief, f"{issue_ref}:{local_brief}"}


def _entry_digest(entry: dict[str, Any]) -> str | None:
    for field_name in ("digest", "body_sha256", "sha256", "body_hash", "hash"):
        val = entry.get(field_name)
        if isinstance(val, str) and val:
            return val
    return None


def intent_body_mutated(intent: dict[str, Any] | None, issue: dict[str, Any]) -> bool:
    if not intent:
        return False
    if intent.get("body_updated") is True:
        return True
    body = str(issue.get("body") or "")
    raw_sha = content_digest(body)
    target_sha, old_sha = intent.get("target_body_sha256"), intent.get("expected_old_body_sha256")
    if isinstance(target_sha, str) and target_sha and isinstance(old_sha, str) and old_sha and target_sha != old_sha:
        if raw_sha == target_sha:
            return True
        if not issue_body_matches_sha256(body, old_sha) and issue_body_matches_sha256(body, target_sha):
            return True
    target_raw, old_raw = intent.get("target_body_raw_sha256"), intent.get("expected_old_body_raw_sha256")
    if isinstance(target_raw, str) and target_raw and isinstance(old_raw, str) and old_raw and target_raw != old_raw:
        return raw_sha != old_raw and issue_body_matches_sha256(body, target_raw)
    return False


def verify_intent_body_integrity(
    intent: dict[str, Any],
    issue: dict[str, Any],
    *,
    require_target: bool = False,
) -> tuple[bool, str]:
    """Verify issue body SHA-256 (and 12-char design hash) against an intent's design-update contract."""
    target_sha = intent.get("target_body_sha256")
    if not isinstance(target_sha, str) or not target_sha:
        return True, ""
    actual_body = str(issue.get("body") or "")
    actual_sha = issue_body_sha256(actual_body)
    design_short_hash = intent.get("design_short_hash")
    matches_target = issue_body_matches_sha256(actual_body, target_sha)
    if require_target:
        if not matches_target:
            return False, f"需求正文 64 位摘要与在途意图目标摘要不符（expected={target_sha[:12]}..., actual={actual_sha[:12]}...）"
        if design_short_hash and not issue_body_matches_hash(actual_body, design_short_hash):
            return False, f"需求正文 12 位设计摘要与在途意图不符（expected={design_short_hash}）"
        return True, ""
    old_sha = intent.get("expected_old_body_sha256")
    matches_old = issue_body_matches_sha256(actual_body, old_sha)
    if not (matches_old or matches_target):
        return False, f"中断期间需求正文被外部修改，与在途意图 64 位摘要不符（actual={actual_sha[:12]}...）"
    if matches_target and design_short_hash and not issue_body_matches_hash(actual_body, design_short_hash):
        return False, f"需求正文 12 位设计摘要与在途意图不符（expected={design_short_hash}）"
    return True, ""


def _validate_bound_comment(
    *,
    key: str,
    state: str,
    cid: Any,
    pre_max: int,
    sem_hash: str,
    target_c: dict[str, Any] | None,
    owner: str,
    voided_ids: set[int],
    logged: dict[int, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max:
        raise ValidationError(f"在途意图项 {key}（状态={state}）缺少合法 comment_id={cid!r}，拒绝跳过或重发（B3）")
    if cid in voided_ids:
        raise ValidationError(f"在途意图项 {key}（状态={state}）绑定的评论 #{cid} 已被作废，拒绝跳过或重发（B3）")
    if target_c is None:
        raise ValidationError(f"在途意图项 {key}（状态={state}）绑定的远端评论 #{cid} 在平台不存在，拒绝跳过或重发（B3）")
    if target_c.get("author") != owner:
        raise ValidationError(f"在途意图项 {key}（状态={state}）绑定的评论 #{cid} 作者非 owner，拒绝跳过或重发（B3）")
    rec = parse_comment_record(target_c)
    if not isinstance(rec, dict) or rec.get("key") != key:
        raise ValidationError(f"在途意图项 {key}（状态={state}）绑定的评论 #{cid} 结构化记录损坏或 key 不符，拒绝跳过或重发（B3）")
    if comment_semantic_hash(target_c) != sem_hash:
        raise ValidationError(f"在途意图项 {key}（状态={state}）绑定的评论 #{cid} 语义哈希与在途意图不符，拒绝跳过或重发（B3）")
    if state == "committed":
        log_entry = logged.get(cid)
        if (
            log_entry is None
            or log_entry.get("duplicate_delivery") is True
            or log_entry.get("digest") != content_digest(str(target_c.get("body", "")))
        ):
            raise ValidationError(f"在途意图已入账项 {key}（评论 #{cid}）与本机 write-log.jsonl 不符，拒绝跳过或重发（B3）")
    return target_c, rec


def _is_voided_author_mismatch_item(item: dict[str, Any], voided_ids: set[int]) -> bool:
    cid = item.get("comment_id")
    return (
        item.get("state") == "landed_unlogged"
        and item.get("attempt_outcome") == "author_mismatch"
        and isinstance(cid, int)
        and not isinstance(cid, bool)
        and cid in voided_ids
    )


def verify_intent_bound_items(
    intent: dict[str, Any],
    issue: dict[str, Any],
    owner: str,
    logged: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> None:
    """Verify every `committed` or `landed_unlogged` bound comment ID against raw platform comments and write-log."""
    pre_max = int(intent.get("pre_write_max_comment_id", 0))
    planned_keys: list[str] = list(intent.get("planned_keys") or [])
    planned_hashes: dict[str, str] = dict(intent.get("planned_semantic_hashes") or {})
    items: dict[str, Any] = intent.get("items") or {}
    comments_by_id = {
        c["id"]: c for c in issue.get("comments", []) if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
    }
    for key in planned_keys:
        item = items.get(key)
        sem_hash = planned_hashes.get(key)
        if not isinstance(item, dict) or not isinstance(sem_hash, str) or not sem_hash:
            continue
        state = item.get("state")
        if state in {"committed", "landed_unlogged"}:
            if _is_voided_author_mismatch_item(item, voided_ids):
                continue
            cid = item.get("comment_id")
            target_c = comments_by_id.get(cid) if isinstance(cid, int) and not isinstance(cid, bool) else None
            _validate_bound_comment(
                key=key, state=state, cid=cid, pre_max=pre_max, sem_hash=sem_hash,
                target_c=target_c, owner=owner, voided_ids=voided_ids, logged=logged,
            )


def _find_matching_intent_comments(
    issue: dict[str, Any], owner: str, *, key: str, expected_sem_hash: str, pre_max: int, voided_ids: set[int]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for c in sorted(issue.get("comments", []), key=lambda x: int(x.get("id", 0))):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max or cid in voided_ids or c.get("author") != owner:
            continue
        rec = parse_comment_record(c)
        if isinstance(rec, dict) and rec.get("key") == key and comment_semantic_hash(c) == expected_sem_hash:
            matches.append((c, rec))
    return matches


def _find_wrong_author_intent_comments(
    issue: dict[str, Any], owner: str, *, key: str, expected_sem_hash: str, pre_max: int, voided_ids: set[int]
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for c in sorted(issue.get("comments", []), key=lambda x: int(x.get("id", 0))):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max or cid in voided_ids or c.get("author") == owner:
            continue
        rec = parse_comment_record(c)
        if isinstance(rec, dict) and rec.get("key") == key and comment_semantic_hash(c) == expected_sem_hash:
            matches.append(c)
    return matches


def immediate_readback_match(
    forge: Any,
    issue_ref: str,
    owner: str,
    *,
    key: str,
    sem_hash: str,
    pre_max: int,
    logged_entries: Mapping[int, dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Single read-only refresh + scan after uncertain POST timeout or rate-limit."""
    try:
        forge.refresh()
        fresh = forge.get_issue(issue_ref)
    except (ForgeNetworkError, ForgeRateLimitError):
        return None
    matches = _find_matching_intent_comments(
        fresh,
        owner,
        key=key,
        expected_sem_hash=sem_hash,
        pre_max=pre_max,
        voided_ids=owner_voided_ids(fresh, owner, logged_entries),
    )
    return matches[0][0] if matches else None


def find_logged_terminal_receipt(
    issue: dict[str, Any],
    owner: str,
    receipt_key: str,
    intent: dict[str, Any],
    logged: dict[int, dict[str, Any]],
    voided_ids: set[int],
) -> dict[str, Any] | None:
    """Return the platform terminal receipt comment iff the entire planned bundle is already landed & logged."""
    planned_keys: list[str] = list(intent.get("planned_keys") or [])
    if receipt_key not in planned_keys:
        return None
    planned_hashes = intent.get("planned_semantic_hashes") or {}
    items = intent.get("items") or {}
    pre_max = int(intent.get("pre_write_max_comment_id", 0))
    logged_by_key: dict[str, dict[str, Any]] = {}
    for c in sorted(issue.get("comments", []), key=lambda x: int(x.get("id", 0))):
        cid = c.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max or cid in voided_ids or c.get("author") != owner:
            continue
        rec = parse_comment_record(c)
        if not isinstance(rec, dict):
            continue
        rkey = rec.get("key")
        if rkey not in planned_keys or rkey in logged_by_key:
            continue
        bound_cid = (items.get(rkey) or {}).get("comment_id")
        if isinstance(bound_cid, int) and not isinstance(bound_cid, bool) and bound_cid != cid:
            continue
        expected_sem = planned_hashes.get(rkey)
        if expected_sem and comment_semantic_hash(c) != expected_sem:
            continue
        log_entry = logged.get(cid)
        if log_entry and log_entry.get("duplicate_delivery") is not True and log_entry.get("digest") == content_digest(str(c.get("body", ""))):
            logged_by_key[rkey] = c
    if all(k in logged_by_key for k in planned_keys):
        return logged_by_key[receipt_key]
    return None


def _format_receipt_retry_cmd(args: Any) -> str:
    """Format a POSIX shell-quoted `loop receipt` retry command with shlex.quote and `--refs` passthrough."""
    parts = ["loop", "receipt", "--brief", shlex.quote(str(args.brief)), "--file", shlex.quote(str(args.file))]
    if getattr(args, "design_file", None):
        parts.extend(["--design-file", shlex.quote(str(args.design_file))])
    if getattr(args, "max_chars", None) is not None:
        parts.extend(["--max-chars", str(args.max_chars)])
    if getattr(args, "detail_link", None):
        parts.extend(["--detail-link", shlex.quote(str(args.detail_link))])
    if getattr(args, "companion_out", None):
        parts.extend(["--companion-out", shlex.quote(str(args.companion_out))])
    if getattr(args, "refs", None):
        parts.extend(["--refs", shlex.quote(str(args.refs))])
    return " ".join(parts)


def mark_author_mismatch_on_intent(
    intent_store: ReceiptIntentStore,
    intent: dict[str, Any],
    item: dict[str, Any],
    *,
    landed_comment_id: int | None,
    error_text: str,
) -> int | None:
    """Persist B7 author-mismatch state on an in-flight intent item and block automatic resend."""
    cid: int | None = None
    if landed_comment_id is not None:
        cid = int(landed_comment_id)
        item["state"] = "landed_unlogged"
        item["comment_id"] = cid
    else:
        item["state"] = "delivery_unknown"
    item["nonretryable_error"] = error_text
    item["attempt_outcome"] = "author_mismatch"
    item["resend_of"] = item.get("resend_of") or item.get("attempted_at") or now_iso()
    try:
        intent_store.save(intent)
    except OSError:
        pass
    return cid


def settle_pending_intent(
    forge: Any,
    write_log: WriteLogStore,
    intent_store: ReceiptIntentStore,
    intent: dict[str, Any],
    issue: dict[str, Any],
    owner: str,
    config: dict[str, Any] | None,
    *,
    allow_resend: bool = False,
    now: datetime | None = None,
) -> SettleResult:
    """Settle any `landed_unlogged` or `delivery_unknown` items in `intent` without premature POST."""
    issue_ref, fq_brief = str(intent["issue"]), str(intent["fq_brief"])
    pre_max = int(intent["pre_write_max_comment_id"])
    planned_keys: list[str] = list(intent.get("planned_keys") or [])
    planned_hashes: dict[str, str] = dict(intent.get("planned_semantic_hashes") or {})
    items: dict[str, dict[str, Any]] = intent.setdefault("items", {})
    post_settle_sec = resolve_post_settle_seconds(config) if allow_resend else float(DEFAULT_POST_SETTLE_SECONDS)
    now_dt = now or datetime.now(timezone.utc)
    curr_issue = issue
    result = SettleResult(issue=curr_issue, intent=intent)
    logged = write_log.load_issue_entries(issue_ref)

    def _commit_matches(key: str, item: dict[str, Any], matches: list[tuple[dict[str, Any], dict[str, Any]]], sem_hash: str) -> None:
        pri_c, pri_rec = matches[0]
        pri_cid = int(pri_c["id"])
        pri_digest = content_digest(str(pri_c.get("body", "")))
        ex = logged.get(pri_cid)
        if (
            ex is None
            or ex.get("digest") != pri_digest
            or ex.get("duplicate_delivery") is True
            or ex.get("pre_write_max_comment_id") is None
            or not ex.get("semantic_hash")
            or not ex.get("brief_key")
        ):
            extra: dict[str, Any] = {"pre_write_max_comment_id": pre_max, "semantic_hash": sem_hash, "brief_key": fq_brief}
            if item.get("resend_of"):
                extra["resend_of"] = item["resend_of"]
            try:
                logged[pri_cid] = write_log.append(issue_ref, pri_c, pri_rec, extra=extra)
            except OSError:
                item["state"], item["comment_id"] = "landed_unlogged", pri_cid
                try:
                    intent_store.save(intent)
                except OSError:
                    pass
                raise
        for dup_c, dup_rec in matches[1:]:
            dup_cid = int(dup_c["id"])
            dup_digest = content_digest(str(dup_c.get("body", "")))
            if logged.get(dup_cid, {}).get("digest") != dup_digest:
                logged[dup_cid] = write_log.append_entry({
                    "issue": issue_ref, "comment_id": dup_cid, "key": dup_rec["key"], "kind": dup_rec["kind"],
                    "digest": dup_digest, "duplicate_delivery": True, "primary_comment_id": pri_cid,
                    "semantic_hash": sem_hash, "at": now_iso(),
                })
        item["state"], item["comment_id"] = "committed", pri_cid
        intent_store.save(intent)
        result.changed = True

    def _check_body_for_key(key: str) -> None:
        if intent.get("target_body_sha256") and (key.startswith("design:") or key.startswith("receipt:")):
            ok_body, body_err = verify_intent_body_integrity(intent, curr_issue, require_target=True)
            if not ok_body:
                raise ValidationError(f"{body_err}，拒绝补账或续写（B3/B5）")

    def _record_wrong_author(key: str, item: dict[str, Any], wrong_author: list[dict[str, Any]], *, update_item: bool) -> None:
        if update_item:
            first_c = wrong_author[0]
            first_cid = int(first_c["id"])
            mark_author_mismatch_on_intent(
                intent_store, intent, item, landed_comment_id=first_cid,
                error_text=f"检测到作者不符的已落盘评论 #{first_cid}（actual={first_c.get('author')!r}, expected={owner!r}）",
            )
            result.changed = True
        for bad_c in wrong_author:
            result.author_mismatch_items.append(
                {"key": key, "comment_id": int(bad_c["id"]), "author": str(bad_c.get("author") or "")}
            )

    for key in planned_keys:
        item = items.get(key)
        sem_hash = planned_hashes.get(key)
        if not isinstance(item, dict) or not isinstance(sem_hash, str) or not sem_hash:
            continue
        state = item.get("state")
        if state in {"committed", "landed_unlogged"}:
            cid = item.get("comment_id")
            target_c = (
                next((c for c in curr_issue.get("comments", []) if c.get("id") == cid), None)
                if isinstance(cid, int) and not isinstance(cid, bool)
                else None
            )
            if target_c is None and isinstance(cid, int) and not isinstance(cid, bool):
                try:
                    forge.refresh()
                    curr_issue = forge.get_issue(issue_ref)
                    result.issue = curr_issue
                except (ForgeNetworkError, ForgeRateLimitError):
                    result.network_retry_keys.append(key)
                    continue
                target_c = next((c for c in curr_issue.get("comments", []) if c.get("id") == cid), None)
            voided = owner_voided_ids(curr_issue, owner, logged)
            if _is_voided_author_mismatch_item(item, voided):
                wrong_author = _find_wrong_author_intent_comments(
                    curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided
                )
                if wrong_author:
                    _record_wrong_author(key, item, wrong_author, update_item=False)
                    continue
                item["state"] = "unsent"
                item["comment_id"] = None
                item["attempted_at"] = None
                item["resend_of"] = None
                item.pop("nonretryable_error", None)
                item.pop("attempt_outcome", None)
                intent_store.save(intent)
                result.changed = True
                continue
            verified_c, verified_rec = _validate_bound_comment(
                key=key, state=state, cid=cid, pre_max=pre_max, sem_hash=sem_hash,
                target_c=target_c, owner=owner, voided_ids=voided, logged=logged,
            )
            _check_body_for_key(key)
            if state == "landed_unlogged":
                matches = _find_matching_intent_comments(
                    curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided
                )
                _commit_matches(key, item, [(verified_c, verified_rec)] + [(mc, mr) for mc, mr in matches if int(mc["id"]) != cid], sem_hash)

        elif state == "delivery_unknown" or item.get("resend_of"):
            try:
                forge.refresh()
                curr_issue = forge.get_issue(issue_ref)
                result.issue = curr_issue
            except (ForgeNetworkError, ForgeRateLimitError):
                result.network_retry_keys.append(key)
                continue
            voided = owner_voided_ids(curr_issue, owner, logged)
            verify_intent_bound_items(intent, curr_issue, owner, logged=logged, voided_ids=voided)
            matches = _find_matching_intent_comments(
                curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided
            )
            if matches:
                _check_body_for_key(key)
                _commit_matches(key, item, matches, sem_hash)
                continue
            wrong_author = _find_wrong_author_intent_comments(
                curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided
            )
            if wrong_author:
                _record_wrong_author(key, item, wrong_author, update_item=True)
                continue
            if not allow_resend:
                result.settle_wait_keys.append(key)
                continue
            if item.get("resend_of") and (state != "delivery_unknown" or item.get("nonretryable_error")):
                result.exhausted_resend_keys.append(key)
                continue
            if not item.get("nonretryable_error"):
                attempted_dt = _parse_iso_utc(item.get("attempted_at"))
                elapsed = (now_dt - attempted_dt).total_seconds() if attempted_dt is not None else 0.0
                if elapsed < post_settle_sec:
                    result.settle_wait_keys.append(key)
                    continue
            try:
                forge.refresh()
                curr_issue = forge.get_issue(issue_ref)
                result.issue = curr_issue
            except (ForgeNetworkError, ForgeRateLimitError):
                result.network_retry_keys.append(key)
                continue
            voided_after = owner_voided_ids(curr_issue, owner, logged)
            verify_intent_bound_items(intent, curr_issue, owner, logged=logged, voided_ids=voided_after)
            matches = _find_matching_intent_comments(
                curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided_after
            )
            if matches:
                _check_body_for_key(key)
                _commit_matches(key, item, matches, sem_hash)
                continue
            wrong_author_after = _find_wrong_author_intent_comments(
                curr_issue, owner, key=key, expected_sem_hash=sem_hash, pre_max=pre_max, voided_ids=voided_after
            )
            if wrong_author_after:
                _record_wrong_author(key, item, wrong_author_after, update_item=True)
            elif item.get("resend_of"):
                result.exhausted_resend_keys.append(key)
            else:
                result.resend_allowed_keys.append(key)

    result.all_committed = bool(planned_keys) and all(
        isinstance(items.get(k), dict) and items[k].get("state") == "committed" for k in planned_keys
    )
    return result


def _has_valid_intent_shape(intent: dict[str, Any], issue_ref: str) -> bool:
    unit, attempt, pre_max = str(intent.get("unit") or ""), intent.get("attempt"), intent.get("pre_write_max_comment_id")
    pkeys, phashes, items = intent.get("planned_keys"), intent.get("planned_semantic_hashes"), intent.get("items")
    return bool(
        intent.get("issue") == issue_ref
        and intent.get("aborted_by_stop_trigger") is not True
        and unit
        and isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 1
        and intent.get("fq_brief") == f"{issue_ref}:brief:{unit}#{attempt}"
        and isinstance(pre_max, int) and not isinstance(pre_max, bool) and pre_max >= 0
        and isinstance(pkeys, list) and pkeys and all(isinstance(k, str) and k for k in pkeys)
        and isinstance(phashes, dict) and set(pkeys).issubset(phashes.keys())
        and all(isinstance(phashes[k], str) and phashes[k].strip() for k in pkeys)
        and isinstance(items, dict)
    )


def _is_valid_inflight_intent(
    intent: dict[str, Any],
    issue_ref: str,
    issue: dict[str, Any],
    owner: str,
    config: dict[str, Any] | None,
    now_dt: datetime,
    *,
    voided_ids: set[int] | None = None,
) -> bool:
    if not _has_valid_intent_shape(intent, issue_ref):
        return False
    voided = voided_ids if voided_ids is not None else owner_voided_ids(issue, owner)
    if issue.get("state") == "closed":
        labels = set(issue.get("labels") or ())
        if "loop:已结束" in labels or str(intent.get("unit") or "") != "6":
            return False
        has_valid_close = any(
            c.get("author") == owner
            and c.get("id") not in voided
            and isinstance(r := parse_comment_record(c), dict)
            and r.get("kind") == "close"
            for c in issue.get("comments", [])
        )
        if not has_valid_close:
            return False
    created_dt = _parse_iso_utc(intent.get("created_at"))
    if created_dt is None:
        return False
    raw_ttl = (config or {}).get("receipt_resume_grace_seconds")
    raw_ttl = DEFAULT_RECEIPT_RESUME_GRACE_SECONDS if raw_ttl is None else raw_ttl
    if isinstance(raw_ttl, bool):
        return False
    try:
        ttl_s = float(raw_ttl)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(ttl_s) or ttl_s <= 0:
        return False
    age = (now_dt - created_dt).total_seconds()
    if age > ttl_s or age < -60.0:
        return False
    stopped_key = f"stopped:brief:{intent['unit']}#{intent['attempt']}"
    return not any(
        c.get("author") == owner
        and c.get("id") not in voided
        and isinstance(r := parse_comment_record(c), dict)
        and r.get("key") == stopped_key
        and r.get("kind") == "stopped"
        for c in issue.get("comments", [])
    )


def evaluate_trusted_inflight(
    issue_ref: str,
    issue: dict[str, Any],
    owner: str,
    intent_store: ReceiptIntentStore,
    write_log: WriteLogStore | None,
    config: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    verified_dup_cids: Iterable[int] | None = None,
) -> TrustedInflightInfo:
    """Read-only evaluation of valid in-flight receipt intents, tampered bindings, and verified duplicates."""
    info = TrustedInflightInfo()
    has_log_source = write_log is not None or write_log_entries is not None
    all_entries = (
        list(write_log_entries)
        if write_log_entries is not None
        else (write_log.load_all_entries() if write_log is not None else [])
    )
    voided, untrusted_void_cids = resolve_trusted_voided_ids(
        issue, owner, all_entries if has_log_source else None, require_logged=has_log_source
    )
    info.verified_dup_cids = (
        set(verified_dup_cids)
        if verified_dup_cids is not None
        else find_verified_duplicate_cids(issue, owner, all_entries, voided_ids=voided)
    )
    intents = intent_store.list_for_issue(issue_ref)
    if not intents:
        return info

    now_dt = now or datetime.now(timezone.utc)
    raw_comments_by_cid = {
        c["id"]: c for c in issue.get("comments", []) if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
    }
    issue_log_entries = list(iter_issue_entries(issue_ref, all_entries))

    for intent in intents:
        if not _has_valid_intent_shape(intent, issue_ref):
            continue
        unit, attempt, pre_max = str(intent["unit"]), int(intent["attempt"]), int(intent["pre_write_max_comment_id"])
        planned_keys, planned_hashes, items = intent["planned_keys"], intent["planned_semantic_hashes"], intent["items"]
        planned_key_set = set(planned_keys)
        brief_key, fq_brief = f"brief:{unit}#{attempt}", f"{issue_ref}:brief:{unit}#{attempt}"

        bound_targets: list[tuple[str | None, int, str | None]] = [
            (k, int(it["comment_id"]), None)
            for k in planned_keys
            if isinstance(it := items.get(k), dict) and isinstance(it.get("comment_id"), int) and not isinstance(it.get("comment_id"), bool)
        ]
        for e in issue_log_entries:
            e_cid = e.get("comment_id")
            if isinstance(e_cid, int) and not isinstance(e_cid, bool) and (e.get("key") in planned_key_set or e.get("brief_key") == fq_brief):
                bound_targets.append((e["key"] if isinstance(e.get("key"), str) else None, e_cid, _entry_digest(e)))

        intent_tampered = False
        for expected_key, expected_cid, expected_digest in bound_targets:
            if expected_cid in voided or expected_cid not in raw_comments_by_cid:
                continue
            if expected_cid <= pre_max:
                intent_tampered = True
                continue
            raw_c = raw_comments_by_cid[expected_cid]
            rec = parse_comment_record(raw_c) if raw_c.get("author") == owner else None
            rkey = rec.get("key") if isinstance(rec, dict) else None
            bad_rec = (
                raw_c.get("author") != owner
                or not isinstance(rec, dict)
                or rkey not in planned_key_set
                or (expected_key in planned_key_set and rkey != expected_key)
                or (str(rec.get("stage") or ""), rec.get("attempt")) != (unit, attempt)
                or (rec.get("kind") in {"design", "review", "problem"} and not any(_same_brief_ref(r, brief_key, issue_ref) for r in (rec.get("refs") or [])))
                or (expected_digest and (not isinstance(raw_c.get("body"), str) or content_digest(raw_c["body"]) != expected_digest))
                or comment_semantic_hash(raw_c) != planned_hashes.get(rkey)
            )
            if bad_rec:
                intent_tampered = True
                info.tampered_cids.add(expected_cid)
        if intent_tampered or not _is_valid_inflight_intent(intent, issue_ref, issue, owner, config, now_dt, voided_ids=voided):
            continue
        if not verify_intent_body_integrity(intent, issue, require_target=False)[0]:
            continue
        if not any(isinstance(items.get(k), dict) and items[k].get("state") in _PENDING_ITEM_STATES for k in planned_keys):
            continue

        candidate_partial_cids: set[int] = set()
        candidate_reconcile_cids: set[int] = set()
        bundle_all_cids: set[int] = set()
        comments_after_pre: dict[int, dict[str, Any]] = {}
        tampered = False
        for c in issue.get("comments", []):
            cid = c.get("id")
            if not isinstance(cid, int) or isinstance(cid, bool) or cid <= pre_max or cid in voided or c.get("author") != owner:
                continue
            comments_after_pre[cid] = c
            rec = parse_comment_record(c)
            if not isinstance(rec, dict) or rec.get("key") not in planned_key_set or (str(rec.get("stage") or ""), rec.get("attempt")) != (unit, attempt):
                continue
            rkey = rec["key"]
            if rec.get("kind") in {"design", "review", "problem"} and not any(_same_brief_ref(r, brief_key, issue_ref) for r in (rec.get("refs") or [])):
                continue
            if comment_semantic_hash(c) != planned_hashes.get(rkey):
                tampered = True
                info.tampered_cids.add(cid)
                break
            bundle_all_cids.add(cid)
            it = items.get(rkey)
            if not isinstance(it, dict) or it.get("state") not in {"delivery_unknown", "landed_unlogged", "committed"}:
                continue
            if it["state"] in {"landed_unlogged", "committed"} and it.get("comment_id") is not None and it.get("comment_id") != cid:
                continue
            if rec.get("kind") in {"design", "review", "problem"}:
                candidate_partial_cids.add(cid)
            if it["state"] in {"delivery_unknown", "landed_unlogged"}:
                candidate_reconcile_cids.add(cid)
        if not tampered:
            for k in planned_keys:
                it = items.get(k)
                if isinstance(it, dict) and isinstance(it.get("comment_id"), int) and it["comment_id"] in comments_after_pre and it["comment_id"] not in bundle_all_cids:
                    tampered = True
                    info.tampered_cids.add(int(it["comment_id"]))
                    break
        if tampered:
            continue

        base_folded = fold_issue(issue, owner, exclude_comment_ids=bundle_all_cids | info.verified_dup_cids | untrusted_void_cids)
        if issue.get("state") == "closed" and base_folded.close is None:
            continue
        att_obj = (base_folded.unit_attempts.get(unit) or {}).get(attempt)
        if base_folded.corrupted or att_obj is None or att_obj.brief is None or running_session_stop_reason(base_folded, unit, att_obj) is not None:
            continue

        info.partial_cids.update(candidate_partial_cids)
        info.inflight_briefs.add(brief_key)
        info.reconcile_cids.update(candidate_reconcile_cids)
        if isinstance(intent.get("target_body_sha256"), str) and intent["target_body_sha256"]:
            info.inflight_body_hashes.add(intent["target_body_sha256"])

    return info
