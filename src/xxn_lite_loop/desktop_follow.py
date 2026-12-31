"""Project follow ownership without exposing host or claim identifiers."""

from .follow_session import matches_start, open_follows, pending_release


def follow_status(folded, snap, fresh, home):
    toggle = folded.latest_follow_toggle()
    live = open_follows(folded)
    if not (toggle or live or folded.follows or (folded.plan or {}).get("follow_group")):
        return None
    start = next((r for r in reversed(folded.follows) if r["action"] == "开始"), {})
    requested = start.get("mode")
    latest = folded.effective_latest_attempt("跟进")
    attempt = latest if latest and latest.first_idx > folded.record_index.get(start.get("key"), -1) else None

    def status(state, reason="", actual=None):
        return dict(
            requested_mode=requested,
            actual_mode=actual,
            state=state,
            reason=reason,
            attempt=attempt.attempt if attempt else None,
        )

    prefix = folded.ref + ":brief:跟进#"
    running = [k for k, row in snap.sessions.items() if k.startswith(prefix) and row["state"] == "running"]
    if len(live) > 1 or len(running) > 1:
        return status("冲突待回收", "有多份跟进任务")
    closed = folded.close or folded.issue["state"] == "closed" or "loop:已结束" in folded.issue["labels"]
    stopped = toggle and toggle["action"] == "停"
    releasing = pending_release(folded, loop_home=home)
    if closed or stopped:
        pending = (
            live or running or releasing or (latest and latest.stop_unverified and not (fresh and snap.trusted))
        )
        return status(("已关单" if closed else "已停跟") + (" · 待回收" if pending else ""))
    if releasing or (live and (live[0] is not attempt or not matches_start(folded, attempt))):
        return status("冲突待回收", "旧任务或认领尚未回收")
    if (folded.run or {}).get("state") == "off" or "loop:已停" in folded.issue["labels"]:
        return status("已暂停")
    if not toggle:
        if running:
            return status("冲突待回收")
        return (
            status("已绑定未开始")
            if (folded.plan or {}).get("follow_group")
            else status("接手未核实", "缺少开停记录")
        )
    if not requested:
        return status("接手未核实", "旧记录未声明执行方式")
    if not attempt:
        return status("接手未核实", "宿主与台账不一致") if running else status("等待接手")
    if attempt.stopped and not attempt.stop_unverified and not running:
        return status("已退出待接手")
    if not attempt.brief or not attempt.brief.get("follow_mode"):
        return status("接手未核实", "简报未声明执行方式")
    if not fresh or not snap.trusted:
        return status("接手未核实", "宿主快照缺失、过期或不可信")
    key = f"{folded.ref}:{attempt.brief['key']}"
    entry = snap.sessions.get(key, {})
    root = attempt.active_root_claim
    if not root and not attempt.had_any_claim and not running and not entry:
        return status("等待接手")
    if (
        not root
        or attempt.stopped
        or entry.get("follow_mode") != requested
        or entry.get("fq_claim_id") != f"{folded.ref}:{root['key']}"
        or (running and running != [key])
    ):
        return status("接手未核实", "宿主、执行方式或认领证据不完整或不一致")
    if entry["state"] == "exited":
        return status("已退出待接手")
    return status("外部已接手" if requested == "external" else "原生已接手", actual=requested)
