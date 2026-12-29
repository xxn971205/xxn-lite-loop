"""Batch patrol's repository snapshot, local exceptions and closed-issue cursor."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .patrol_store import CLOSED_WATERMARK_LOOKBACK_SECONDS, _parse_iso_dt, log_digest
from .write_log import WriteLogStore, canonicalize_issue_ref, find_residual_receipt_intents

_LOOKBACK = timedelta(seconds=CLOSED_WATERMARK_LOOKBACK_SECONDS)


def repo_key(ref: str) -> str:
    return ref.rpartition("#")[0].casefold()


def residual_refs(write_log: WriteLogStore) -> tuple[set[str], bool]:
    refs = set()
    try:
        for path in find_residual_receipt_intents(write_log=write_log):
            data = json.loads(path.read_text(encoding="utf-8"))
            ref = data.get("issue") if isinstance(data, dict) else None
            if not isinstance(ref, str) or "#" not in ref:
                raise ValueError(f"invalid issue in {path}")
            refs.add(canonicalize_issue_ref(ref))
    except (ValueError, OSError) as exc:
        print(f"WARNING: receipt-intents 读取失败，回退全扫：{exc}", file=sys.stderr)
        return refs, True
    return refs, False


def settled_anchor(item: dict[str, Any]) -> datetime | None:
    anchor = item.get("ended_anchor")
    if (item.get("unsettled_closed") or item.get("takeover_fingerprint") or item.get("pending_view_lag_rounds")
            or not isinstance(anchor, dict) or anchor.get("state") != "closed"
            or type(anchor.get("comments_count")) is not int or not anchor.get("body_sha256")
            or not anchor.get("issue_write_log_sha256") or not anchor.get("verified_at")
            or not isinstance(anchor.get("labels"), list) or "loop:已结束" not in anchor["labels"]):
        return None
    return _parse_iso_dt(anchor.get("updated_at"))


@dataclass
class ClosedScan:
    started: datetime
    entries: list[dict[str, Any]]
    previous: datetime | None = None
    prefix: int = 0
    degraded: bool = False

    @classmethod
    def capture(cls, repo: str, started: datetime, entries: list[dict[str, Any]],
                watermark: dict[str, Any] | None) -> ClosedScan:
        scan = cls(started, [e for e in entries if repo_key(e.get("issue", "")) == repo])
        if not watermark:
            return scan
        previous = _parse_iso_dt(watermark["closed_verified_watermark_at"])
        count = watermark["write_log_count"]
        if (previous is None or previous > started + timedelta(seconds=60)
                or count > len(scan.entries) or log_digest(scan.entries[:count]) != watermark["write_log_prefix_sha256"]):
            print(f"WARNING: {repo} 巡检水位时间或 write-log.jsonl 前缀异常，回退全扫", file=sys.stderr)
            scan.degraded = True
            return scan
        scan.previous = previous
        scan.prefix = count
        return scan

    @property
    def since(self) -> datetime | None:
        return self.previous - _LOOKBACK if self.previous else None

    def appended_refs(self) -> set[str]:
        if self.previous is None:
            return set()
        return {canonicalize_issue_ref(e["issue"]) for e in self.entries[self.prefix:]}

    def advance(
        self, repo: str, issues: dict[str, Any], patches: dict[str, Any], active: set[str],
        closed_dates: list[datetime | None],
    ) -> tuple[dict[str, Any] | None, set[str]]:
        """Advance only over the prefix captured before any remote list or patrol write."""
        prune = set()
        for ref in issues.keys() | patches.keys():
            if repo_key(ref) != repo or ref in active:
                continue
            item = {**issues.get(ref, {}), **patches.get(ref, {})}
            updated = settled_anchor(item)
            if updated and updated < self.started - _LOOKBACK:
                prune.add(ref)
        if self.previous is not None:
            changed = any(dt >= self.previous for dt in closed_dates if dt is not None)
            cleanup = self.started - self.previous >= _LOOKBACK and (prune or len(self.entries) > self.prefix)
            if not changed and not cleanup:
                return None, set()
        return {
            "closed_verified_watermark_at": self.started.isoformat(),
            "lookback_seconds": CLOSED_WATERMARK_LOOKBACK_SECONDS,
            "write_log_count": len(self.entries),
            "write_log_prefix_sha256": log_digest(self.entries),
        }, prune
