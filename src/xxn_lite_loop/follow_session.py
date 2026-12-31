"""Authority of one group-follow run, derived from the existing issue ledger."""

from __future__ import annotations

from typing import Any

from .claim_store import find_claim_indices_for_issue
from .design_validate import ValidationError
from .host_sessions import FileHostSessionStore
from .paths import brief_legacy_workdir, is_cwd_within_brief_workdir


def open_follows(folded: Any) -> list[Any]:
    return [a for a in folded.unit_attempts.get("跟进", {}).values() if a.brief and not a.stopped]


def matches_start(folded, attempt) -> bool:
    start = folded.latest_follow_toggle()
    if not start or start["action"] != "开始":
        return False
    brief = attempt.brief
    if "follow_mode" in brief:
        return start["key"] in brief["refs"] and brief["follow_mode"] == start.get("mode", "native")
    return start.get("mode", "native") == "native" and attempt.first_idx > folded.record_index[start["key"]]


def obsolete_follows(folded):
    live = open_follows(folded)
    latest = folded.effective_latest_attempt("跟进")
    return [a for a in live if folded.close or a is not latest or not matches_start(folded, a)]


def pending_release(folded, *, forge=None, write_log=None, loop_home=None):
    if not any(a.stopped for a in folded.unit_attempts.get("跟进", {}).values()):
        return False
    return any(
        row.get("unit_id") == "跟进"
        and not row.get("released_at")
        and f"stopped:brief:跟进#{row.get('attempt')}" in folded.by_key
        for _, row in find_claim_indices_for_issue(
            folded.ref, forge=forge, write_log=write_log, loop_home=loop_home
        )
    )


def require_clear_follow(folded, forge, write_log, host_store):
    if open_follows(folded) or pending_release(folded, forge=forge, write_log=write_log):
        raise ValidationError("旧跟进尚未回收，请先按原简报验停并释放认领")
    if not folded.unit_attempts.get("跟进"):
        return
    host = host_store or forge
    snap = host.query_sessions()
    prefix = folded.ref + ":brief:跟进#"
    if snap.trusted and any(
        k.startswith(prefix) and v.get("state") == "running" for k, v in snap.sessions.items()
    ):
        raise ValidationError("宿主仍有跟进任务，请先按原简报验停")
    for attempt in folded.unit_attempts["跟进"].values():
        if attempt.stop_unverified and not verified_exit(attempt, host, snap):
            raise ValidationError("旧跟进未核实退出，请刷新可信宿主快照后重试")


def verified_exit(attempt, host, snap):
    if not snap.trusted:
        return False
    if isinstance(host, FileHostSessionStore):
        return (
            host.is_snapshot_fresh_for_stop(snap)[0]
            and host.is_snapshot_fresh_for_stop(snap, trigger_at=attempt.stopped["at"])[0]
        )
    return True


def external_follow(folded):
    return next((r.get("mode") == "external" for r in reversed(folded.follows) if r["action"] == "开始"), False)


def require_running_issue(folded):
    issue = folded.issue
    if (
        folded.close
        or (not folded.run and external_follow(folded))
        or str(issue.get("state")).lower() == "closed"
        or {"loop:已结束", "loop:已停"}.intersection(issue.get("labels") or ())
        or (folded.run or {}).get("state", "on") != "on"
    ):
        raise ValidationError("需求未开工、已暂停、已收尾或已关闭，禁止执行跟进")


def require_current_follow(folded, attempt, cwd, claim_id=None, *, acquiring=False):
    if f"stopped:brief:跟进#{attempt}" in folded.by_key:
        raise ValidationError("简报已记 stopped，禁止执行跟进（I5）")
    require_running_issue(folded)
    if (folded.latest_follow_toggle() or {}).get("action") != "开始":
        raise ValidationError("群跟进未处于开启状态，已停跟或尚未开启")
    live = open_follows(folded)
    if (
        len(live) != 1
        or live[0].attempt != attempt
        or live[0] is not folded.effective_latest_attempt("跟进")
        or not matches_start(folded, live[0])
    ):
        raise ValidationError("跟进已停止、冲突或与当前开始记录不符，禁止执行（I5）")
    active = live[0]
    if active.brief.get("follow_mode") == "external":
        if not is_cwd_within_brief_workdir(cwd, brief_legacy_workdir(folded.issue, active.brief)):
            raise ValidationError("外部跟进仅允许在对应简报受管目录执行（I5）")
        if not acquiring:
            root = active.active_root_claim
            if not root or claim_id != f"{folded.ref}:{root['key']}":
                raise ValidationError("外部跟进必须传入当前完整 fq_claim_id（I5）")
    return active
