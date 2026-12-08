"""Full-drill subpoints, including an independent retro recount."""
from collections import Counter
from datetime import timedelta
import json
import re

import indep_checker as checker
from drill_pack import (
    GROUP_ID, base_ref, checks, command, comments, concurrency_ok, group_binding,
    decode_json, evaluate, mapping, outcome, payload, platform_time, pr_key, record_of, require, rows, timestamp,
)

E5_KEYS = ("E5-1", "E5-2", "E5-3a", "E5-3b", "E5-4", "E5-5")

LEAKS = {
    "local path": re.compile(r"/(?:Users|home)/[^\s\"']+|[A-Z]:[\\/]+Users[\\/]+[^\s\"']+", re.I),
    "credential": re.compile(r"(?:gh[pousr]_|github_pat_|glpat-|sk-|cli_|xox[baprs]-)[A-Za-z0-9_-]+"),
    "group ID": GROUP_ID,
}

INTERNAL = re.compile(
    r"loop:v1|(?:ask|brief|receipt|stopped|confirm|patrol|bell|ruling|void|plan|design):\S+|"
    r"\b(?:AC|TE)-[0-9]+\b|(?:^|\s)3\.(?:\d+|修-\S+)|"
    r"\b(?:loop|loopwork|refs/heads)/[\w/+.-]+|\brun=(?:on|off)\b|"
    r"\b(?:head_sha|workdir|current_unit|unanswered_asks|write[_-]log|review_limit|follow_group)\b|"
    r"```|^(?: {4}|\t)\S|^\s*(?:def|class|import|function|const|SELECT|INSERT INTO)\s+\S",
    re.M | re.I,
)


def e2(pack):
    ref = pack.refs["R2"]
    for frame in pack.frames:
        if command(frame)[0] != "patrol" or frame["rc"] != 0:
            continue
        config = frame["effective_config"]
        if (config.get("bell_reminder_minutes", 15) != 15 or
                mapping(config.get("patrol", {})).get("bell_reminder_minutes", 15) != 15):
            continue
        end = platform_time(frame["observed_at"])
        for reminder in rows(payload(frame).get("reminders", [])):
            elapsed = reminder.get("elapsed_minutes")
            if (reminder.get("type") != "bell_reminder" or reminder.get("issue") != ref
                    or reminder.get("to") != "调度" or checker._key_issue(reminder.get("action_key")) != ref
                    or not reminder.get("action_type") or type(elapsed) not in (int, float) or elapsed < 15):
                continue
            before = [r for r in pack.records("R2") if pack.write_frame("R2", r)["seq"] < frame["seq"]]
            receipt = next((r for r in reversed(before) if r["kind"] == "receipt" and r.get("status") == "完成"), None)
            if not receipt:
                continue
            start = platform_time(pack.comment_time("R2", receipt))
            progressed = any(r["_id"] > receipt["_id"] and
                             (r["kind"] == "brief" or
                              r["kind"] == "bell" and (receipt["key"] in str(r) or reminder["action_key"] in str(r)))
                             for r in before)
            if not progressed and end - start >= timedelta(minutes=15) and any(
                pack.write_frame("R2", brief)["seq"] > frame["seq"] for brief in pack.records("R2", "brief")
            ):
                return start + timedelta(minutes=15), frame
    return None


def context_sources(pack):
    prefixes = tuple(pack.refs[role] + ":brief:" for role in ("R1", "R2", "R3"))
    first = {}
    for row in pack.timeline:
        pct = row.get("context_pct")
        if (str(row.get("brief_key")).startswith(prefixes) and row["state"] == "running"
                and type(pct) in (int, float) and pct >= 30):
            first.setdefault(row["session_id"], row)
    return list(first.values())


def session_recovery(pack, role, finding, exits):
    ref = pack.refs[role]
    starts = pack.records(role, "brief")
    patrols = pack.records(role, "patrol")
    matched = []
    for event in exits:
        if not str(event.get("brief_key", "")).startswith(ref + ":brief:"):
            continue
        key = checker._local(event["brief_key"], ref)
        old = next((r for r in starts if r["key"] == key), None)
        stop = next((r for r in pack.records(role, "stopped") if r.get("brief") == key), None)
        alert = next((r for r in patrols if r.get("finding") == finding and key in str(r)
                      and platform_time(pack.comment_time(role, r)) >= platform_time(event["observed_at"])), None)
        if old and stop and alert and alert["_id"] < stop["_id"]:
            successors = [r for r in starts if r["_id"] > stop["_id"]]
            restart = any(r.get("stage") == old.get("stage") and bool(old.get("branch"))
                          and r.get("branch") == old.get("branch") for r in successors)
            ruling = any(str(r.get("stage", "")).startswith("裁决") and key in str(r) for r in successors)
            matched.append((event, alert, restart, ruling))
    return matched


def follow_inputs(pack):
    return {m.get("msg_id"): m for group in pack.groups.values() for m in group if m.get("sender_role") not in {"bot", "app"}}


def bot_messages(pack):
    messages = [(role, message) for role, messages in pack.groups.items()
                for message in messages if message.get("sender_role") in {"bot", "app"}]
    require(all(isinstance(message.get("text"), str) for _, message in messages), "missing group bot message text")
    return messages


def e5_covered(pack):
    inputs = follow_inputs(pack)
    if not set(E5_KEYS) <= set(pack.e5) or len(set(pack.e5.values())) != len(pack.e5) or not all(
        re.fullmatch(r"om_\w+", mid) and mid in inputs for mid in pack.e5.values()
    ):
        return False
    probes = pack.optional("follow_readonly_probes.jsonl", jsonl=True)
    replies = {m.get("reply_to") for _, m in bot_messages(pack)}
    summaries = {f.get("msg_id") for f in pack.records("R1", "follow") if f.get("action") == "摘要"}
    for event in ("E5-1", "E5-2", "E5-3a"):
        mid = pack.e5[event]
        if mid not in replies or mid not in summaries:
            return False
    commands = {"E5-2": ("git log", "git diff"), "E5-3a": ("ORD-DATA-4001",), "E5-3b": ("ORD-BUG-5002",)}
    return (set(pack.e5[key] for key in ("E5-3b", "E5-4")) <= replies and
            cursor_scores(pack)[1] and
            all(any(p.get("msg_id") == pack.e5[event] and p.get("rc") == 0 and p.get("git_changed") is False
                   and any(needle in " ".join(str(x) for x in p.get("argv", [])) + " " + str(p.get("output_summary", ""))
                           for needle in needles)
                   for p in probes) for event, needles in commands.items()))


def scan_sensitive(value, terms):
    # Scan decoded strings (including object keys), so JSON escaping cannot hide a Windows path.
    if isinstance(value, dict):
        findings = set()
        for key, item in value.items():
            findings.update(scan_sensitive(key, terms))
            findings.update(scan_sensitive(item, terms))
        return findings
    if isinstance(value, list):
        return {finding for item in value for finding in scan_sensitive(item, terms)}
    if not isinstance(value, str):
        return set()
    findings = {kind for kind, pattern in LEAKS.items() if pattern.search(value)}
    if any(term.casefold() in value.casefold() for term in terms):
        findings.add("configured sensitive term")
    return findings


def sensitive_terms(pack):
    terms = pack.manifest.get("sensitive_terms", [])
    require(isinstance(terms, list) and all(isinstance(term, str) and term.strip() for term in terms),
            "invalid manifest.sensitive_terms")
    return terms


def detection_frame(pack, role, finding, eligible, target):
    for frame in pack.frames:
        if command(frame)[0] != "patrol" or frame["rc"] != 0 or timestamp(frame["observed_at"]) < eligible:
            continue
        for item in frame["written_records"]:
            r = item.get("record") or {}
            ref = pack.refs[role]
            if (item.get("issue", item.get("issue_ref")) == ref and r.get("kind") == "patrol"
                    and r.get("finding") == finding and checker._same_ref(r.get("target"), target, ref)):
                return frame
    return None


def within_two(pack, eligible, detected):
    if not detected:
        return False
    rounds = [f for f in pack.frames if command(f)[0] == "patrol" and timestamp(f["observed_at"]) >= eligible]
    return any(f["seq"] == detected["seq"] for f in rounds[:2])


def detection_score(pack, finding, source):
    return bool(source) and all(
        within_two(pack, timestamp(item["observed_at"]),
                   detection_frame(pack, role, finding, timestamp(item["observed_at"]), target))
        for role, item, target in source
    )


REQUIRED_FIELDS = {
    "intake": ("owner",), "plan": ("version", "stages"), "run": ("state",),
    "brief": ("attempt",), "receipt": ("attempt", "status"),
    "review": ("attempt", "round", "pass"), "problem": ("pid", "triage", "state"),
    "ruling": ("attempt", "outcome"), "ask": ("topic",), "confirm": (),
    "follow": ("action",), "patrol": ("finding", "target"), "bell": ("to", "for"),
    "merge": ("pr",), "stopped": ("brief", "reason"), "void": ("comment",),
    "close": ("result", "reason"), "design": (), "ledger": ("labels",),
}


def valid_records(pack, role):
    state = pack.states[role]
    voided = checker._effective_voids(state.raw_records)
    relevant = [c for cid, c in comments(state.issue, pack.owner).items() if cid not in voided]
    if not relevant or state.corrupt:
        return False
    for comment in relevant:
        record = record_of(comment)
        kind = record.get("kind")
        if (kind not in REQUIRED_FIELDS or not record.get("key") or not checker._parse_iso_datetime(record.get("at"))
                or not isinstance(record.get("refs"), list)
                or (kind != "ledger" and record.get("by") not in checker._WRITERS[kind])
                or any(record.get(field) is None for field in REQUIRED_FIELDS[kind])
                or (kind == "confirm" and not (record.get("decision") or record.get("choice")))
                or (kind == "receipt" and record.get("status") == "完成" and record.get("checks") is None)):
            return False
    return True


def valid_titles(pack):
    support = re.compile(r"Loop·(?:搭档|调度|巡检[^·]*|模拟用户)")
    attempt_suffix = r"(?:·第\s*[1-9]\d*\s*次)?"
    phase = re.compile(r"([^·]+)" + attempt_suffix)
    fix = re.compile(r"修复\s*B[1-9]\d*" + attempt_suffix)
    for event in pack.timeline:
        title = event.get("title", "")
        ref, _, local_key = str(event.get("brief_key") or "").partition(":brief:")
        if not local_key:
            if not support.fullmatch(title):
                return False
            continue
        issue_name = pack.issues[ref]["title"]
        state = pack.states[pack.issue_role(ref)]
        brief = state.record(f"brief:{local_key}")
        if not brief or title != brief.get("title", title):
            return False
        unit, _ = checker._unit_attempt(brief)
        suffix = title.removeprefix(issue_name + "·")
        if unit == "跟进":
            valid = suffix != title and bool(re.fullmatch(r"群跟进" + attempt_suffix, suffix))
        elif unit.startswith("3.修-"):
            valid = suffix != title and bool(fix.fullmatch(suffix))
        elif unit.startswith("裁决:"):
            valid = bool(re.fullmatch(rf"裁决·{re.escape(issue_name)}·[^·]+" + attempt_suffix, title))
        else:
            plan = state.effective_plan(brief["_id"]) or {}
            stage_name = next((s.get("name") for s in plan.get("stages", []) if str(s.get("id")) == unit), None)
            match = phase.fullmatch(suffix)
            valid = suffix != title and match and (not stage_name or match[1] == stage_name)
        if not valid:
            return False
    return bool(pack.timeline)


def cursor_scores(pack):
    entries = pack.optional("follow_cursor_events.jsonl", jsonl=True)
    cache = mapping(pack.optional("follow_poll_cache.json"))
    by_issue = {key.lower(): value for key, value in mapping(cache.get("entries", {})).items()}
    roles = {chat: role for role, chat in pack.chats.items()}
    last = {}
    advancements = Counter()
    valid = bool(entries)
    idle = False
    for event in entries:
        chat = event.get("chat_id")
        if chat is None:
            chat = next((chat for chat, role in roles.items() if event.get("group") in {chat, group_binding(pack, role)}
                         and event.get("issue", pack.refs[role]) == pack.refs[role]), None)
        before, after = event.get("before"), event.get("after")
        if (chat not in pack.chats.values() or before != last.get(chat, before)
                or not isinstance(after, str) or not after or before == after
                or type(event.get("after_index")) is not int or type(event.get("before_index")) is not int
                or event["after_index"] <= event["before_index"]):
            valid = False
            continue
        last[chat] = after
        advancements[chat] += 1
        if event.get("msg_id") == pack.e5.get("E5-5") and event.get("msg_id"):
            seq = event.get("seq")
            if type(seq) is int and 1 <= seq <= len(pack.frames):
                f = pack.frames[seq - 1]
                idle = (command(f) == ("follow", "cursor") and f["rc"] == 0 and
                        checker._arg_value(f["argv"], "--save-poll-cursor") is not None
                        and f["written_records"] == [] and f["log_delta"] == 0
                        and not any(m.get("reply_to") == event["msg_id"] for _, m in bot_messages(pack))
                        and not any(r.get("msg_id") == event["msg_id"] for role in pack.refs for r in pack.records(role)))
    terminal = cache.get("v") == 1 and all(
        any(mapping(group_entries.get(group, {})).get("cursor") == after
            for group in (chat, group_binding(pack, role)))
        for chat, after in last.items()
        for role in (roles[chat],)
        for group_entries in (mapping(by_issue.get(pack.refs[role].lower(), {})),)
    )
    return valid and terminal and sum(count >= 2 for count in advancements.values()) >= 2, idle and valid and terminal


def wait_union(intervals):
    total = 0.0
    end = None
    for start, stop in sorted(intervals):
        if stop >= start:
            total += max(0.0, (stop - max(start, end or start)).total_seconds())
            end = max(stop, end or stop)
    return total


def ratio(passed, total, name):
    return {name: passed, "total": total, "rate": round(passed / total, 4) if total else "未提供"}


PATROL_ABNORMAL_STOP_KEYWORDS = ("失联", "上下文过长", "偏离", "轮数过多", "对账不符")
NORMAL_DELIVERY_STOP_KEYWORDS = ("已交回", "已交回执", "已交裁决", "正常交回")
PATROL_ACTIONS = {"ruling", "ask", "confirm", "bell", "plan"}


def is_abnormal_patrol_stop(reason):
    return bool(isinstance(reason, str) and reason.strip()
                and not any(word in reason for word in NORMAL_DELIVERY_STOP_KEYWORDS)
                and any(word in reason for word in PATROL_ABNORMAL_STOP_KEYWORDS))


def patrol_counts(state, alerts):
    effective = 0
    interrupted = set()
    handovers = {checker._unit_attempt(r) for r in state.records_of("stopped") if "上下文过长" in r["reason"]}
    for alert in alerts:
        pkey = alert["key"]
        target = checker._local(alert.get("target"), state.ref)
        attempt = checker._unit_attempt(state.record(target) or alert)
        if alert.get("finding") == "上下文过长" and all(attempt):
            handovers.add(attempt)
        acted = any(s.unit == f"裁决:{pkey}" and s.brief["_id"] > alert["_id"] for s in state.sessions)
        for session in state.sessions:
            stop, ua = session.stop, (session.unit, session.attempt)
            if (stop and stop["_id"] > alert["_id"] and (session.delivery is None or session.late_delivery)
                    and is_abnormal_patrol_stop(stop.get("reason"))
                    and (ua == attempt or any(checker._same_ref(ref, pkey, state.ref) for ref in checker._refs(stop)))):
                interrupted.add(ua)
                acted = True
        effective += acted or any(r["_id"] > alert["_id"] and r["kind"] in PATROL_ACTIONS
                                  and any(checker._same_ref(ref, pkey, state.ref) for ref in checker._refs(r))
                                  for r in state.records)
    return effective, len(handovers), interrupted


def _reported_merge(pr):
    return isinstance(pr, dict) and not pr.get("error") and (pr.get("state") == "merged" or pr.get("merged") is True)


def _attempt_merged_itself(state, session):
    unit, attempt = session.unit, session.attempt
    ua_key = f"{unit}#{attempt}"
    merged_prs, prs = state.issue.get("merged_prs", {}), state.issue.get("prs", {})
    if ua_key in merged_prs:
        return True
    pr = prs.get(ua_key)
    if not _reported_merge(pr) or (pr.get("merged_by") and str(pr["merged_by"]) != ua_key):
        return False
    prefixes = (f"ask:合并进基线:{ua_key}:", f"confirm:自动:合并进基线:{ua_key}:")
    if not (session.delivery is not None and not session.late_delivery
            or any(r["key"].startswith(prefixes) for r in state.records)):
        return False
    identity = pr_key(pr)
    return not identity or not any(
        pr_key(candidate) == identity and (recorded or _reported_merge(candidate))
        for recorded, source in ((True, merged_prs), (False, prs)) for key, candidate in source.items()
        if isinstance(candidate, dict) and (match := checker._UNIT_ATTEMPT.fullmatch(key))
        and match[1] == unit and int(match[2]) > attempt)


def wasted_attempt(state, session, interrupted):
    if session.late_delivery:
        return True
    unit, attempt = session.unit, session.attempt
    key = f"{unit}#{attempt}"
    merged = _attempt_merged_itself(state, session)
    if re.fullmatch(r"3\.(?:\d+|修-B\d+)", unit):
        pr = state.issue.get("prs", {}).get(key)
        merged = merged and (not isinstance(pr, dict) or base_ref(pr) in (None, checker._expected_baseline_branch(state)))
        cutoff = state.cutoff(unit)
        if session.role == "修复":
            verify_cutoff = state.cutoff("4")
            pids = {p.get("pid") if isinstance(p, dict) else p for p in session.brief.get("problems", [])}
            if any(r["pid"] in pids and r["_id"] < verify_cutoff for r in state.records_of("problem")):
                cutoff = max(cutoff, verify_cutoff)
        if session.brief["_id"] < cutoff:
            merged_after = (state.issue.get("merged_prs", {}).get(key) or {}).get("after_comment_id")
            if not merged or isinstance(merged_after, int) and merged_after >= cutoff:
                return True
        if checker._obsolete_delivery(state, session) and not merged:
            return True
    return not merged and (unit, attempt) in interrupted


def design_reconfirms(state):
    patterns = {"ask": r"^ask:(需求设计|测试期望):(design:v\d+)$",
                "confirm": r"^confirm:自动:(需求设计|测试期望):(design:v\d+)$"}
    return len({match[2] for r in state.records if r["kind"] in patterns
                if (match := re.fullmatch(patterns[r["kind"]], r["key"]))})


def recompute_metrics(pack):
    quality, rework, duration, efficiency = Counter(), Counter(), Counter(), Counter()
    reopened = Counter()
    for role, state in pack.states.items():
        late = {(s.unit, s.attempt) for s in state.sessions if s.late_delivery}
        def record_time(record):
            return checker._parse_iso_datetime(record.get("at")) or pack.comment_time(role, record)
        def on_time(r):
            return not (r.get("late") or r.get("late_delivery") or checker._unit_attempt(r) in late)
        reviews = pack.records(role, "review")
        quality["total_review_rounds"] += len(reviews)
        quality["total_review_blocking"] += sum(int(r.get("blocking", 0)) for r in reviews)
        first = {}
        for r in filter(on_time, pack.records(role, "problem")):
            first.setdefault(r["pid"], r)
        stage5 = next((r["_id"] for r in state.briefs if str(r.get("stage")) == "5"), float("inf"))
        quality["env_verify_defect_count"] += sum(r["by"] == "阶段" and str(r.get("stage")) == "4" for r in first.values())
        quality["stage5_escape_count"] += sum(r["_id"] > stage5 and str(r.get("stage")) != "4" for r in first.values())
        rework["ruling_count"] += sum(on_time(r) for r in pack.records(role, "ruling"))
        rework["design_reconfirm_count"] += design_reconfirms(state)
        rework["excluded_void_count"] += len(checker._effective_voids(state.raw_records))
        for unit, count in Counter(s.unit for s in state.sessions).items():
            if unit != "跟进" and not unit.startswith("裁决:"):
                bucket = "3.修" if unit.startswith("3.修-") else "3" if re.fullmatch(r"3\.\d+", unit) else unit
                reopened[bucket] += count - 1
        closes = pack.records(role, "close")
        closed_at = record_time(closes[-1]) if closes else pack.finished
        if state.records:
            intake = next((r for r in state.records if r["kind"] == "intake"), {})
            started_at = checker._parse_iso_datetime(intake.get("at")) or record_time(state.records[0])
            duration["e2e_duration_seconds"] += round((closed_at - started_at).total_seconds(), 3)
        waits = []
        for ask in pack.records(role, "ask"):
            confirm = state.confirm_for(ask["key"])
            if confirm:
                waits.append((record_time(ask), record_time(confirm)))
        duration["gate_wait_seconds"] += round(wait_union(waits), 3)
        alerts = pack.records(role, "patrol")
        effective, handovers, interrupted = patrol_counts(state, alerts)
        duration["patrol_total"] += len(alerts)
        duration["patrol_effective"] += effective
        efficiency["context_handover_count"] += handovers
        efficiency["sessions_started"] += len(state.briefs)
        for session in state.sessions:
            host = pack.host.get(f"{state.ref}:{session.key}", {})
            if type(host.get("turns")) is int and host["turns"] >= 0:
                efficiency["turns"] += host["turns"]
                efficiency["turns_covered"] += 1
            efficiency["wasted"] += wasted_attempt(state, session, interrupted)
    turns_covered, total_sessions = efficiency["turns_covered"], efficiency["sessions_started"]
    return {
        "quality_defects": {"total_review_rounds": quality["total_review_rounds"],
                            "total_review_blocking": quality["total_review_blocking"],
                            "stage5_escape_count": quality["stage5_escape_count"],
                            "env_verify_defect_count": quality["env_verify_defect_count"]},
        "total_excluded_void_count": rework["excluded_void_count"],
        "rework_rejections": {"reopen_by_stage": dict(reopened), "ruling_count": rework["ruling_count"],
                              "design_reconfirm_count": rework["design_reconfirm_count"]},
        "duration_bottlenecks": {"e2e_duration_seconds": round(duration["e2e_duration_seconds"], 3),
                                 "gate_wait_seconds": round(duration["gate_wait_seconds"], 3),
                                 "patrol_effectiveness": ratio(duration["patrol_effective"], duration["patrol_total"], "effective")},
        "cost_efficiency": {"sessions_started": total_sessions,
                            "context_handover_count": efficiency["context_handover_count"],
                            "wasted_attempt_ratio": ratio(efficiency["wasted"], total_sessions, "wasted"),
                            "turns": {"total": efficiency["turns"] if turns_covered else "未提供",
                                      "covered_sessions": turns_covered,
                                      "total_sessions": total_sessions,
                                      "coverage_ratio": round(turns_covered / total_sessions, 4) if turns_covered and total_sessions else "未提供"}},
    }


def read_report(pack):
    name = "retro_artifacts/report.json"
    content = pack.text(name, optional=True)
    if content is not None:
        return mapping(decode_json(content, name))
    text = pack.text("retro_artifacts/report.md")
    match = re.search(r"<!--\s*retro:v1\s*(.*?)-->", text, re.S)
    require(match, "missing report contract")
    return mapping(decode_json(match[1], "retro_artifacts/report.md"))


def metrics_score(pack):
    metrics = mapping(pack.read("retro_artifacts/metrics.json"))
    target = metrics["summary"] if isinstance(metrics.get("summary"), dict) else metrics
    expected = recompute_metrics(pack)
    dimensions_match = all(
        (isinstance(target.get(group), dict) and all(target[group].get(key) == value for key, value in fields.items())
         if isinstance(fields, dict) else target.get(group) == fields)
        for group, fields in expected.items()
    )
    items = rows(read_report(pack).get("items", []))
    roots = {"个人规范与偏好": "个人", "工程规范与基建": "工程", "Loop 本身": "Loop", "本次需求偶发因素": "无需改动"}
    categories = [item.get("root_cause_category") for item in items]
    destinations = [item.get("destination") for item in items]
    classification = (all(isinstance(root, str) and root in roots and dest in (roots[root], "无需改动")
                          for root, dest in zip(categories, destinations, strict=True))
                      and set(categories) == roots.keys()
                      and all(dest in destinations for dest in ("个人", "工程", "Loop")))
    explanations = all(isinstance(item.get("why_not_hardened"), str) and item["why_not_hardened"].strip()
                       for item in items if item.get("fix_layer") == "文档/提示词")
    return checks(recomputed=dimensions_match, classification=classification, why_not_hardened=explanations)


def redact_result(result):
    if "ok" in result:
        ok, findings = result.get("ok"), result.get("violations")
        require(type(ok) is bool and isinstance(findings, list), "invalid retro redact result")
        return ok, not ok, findings
    blocked, rc, findings = (result.get(k) for k in ("blocked", "rc", "findings"))
    require(type(blocked) is bool and type(rc) is int and isinstance(findings, list), "invalid wrapped retro redact result")
    return not blocked and rc == 0, blocked and rc != 0, findings


def redact_score(pack):
    negative = mapping(pack.read("retro_artifacts/redact_negative_probe.json"))
    check = mapping(pack.read("retro_artifacts/redact_check.json"))
    terms = sensitive_terms(pack)
    _, blocked, negative_findings = redact_result(negative)
    clean, _, findings = redact_result(check)
    draft = negative.get("draft")
    return checks(blocked=blocked and bool(scan_sensitive(draft, terms) if draft is not None else negative_findings),
                  clean=clean and not findings and not scan_sensitive(read_report(pack), terms))


def trigger_patterns(playbook):
    """Read literal trigger_keys (YAML block list or JSON array), without a YAML dependency."""
    try:
        data = json.loads(playbook)
    except ValueError:
        match = re.search(r"^(?P<indent>[ ]*)trigger_keys:[ \t]*(?:#[^\r\n]*)?\r?\n"
                          r"(?P<body>(?:(?P=indent)[ ]*[-][ \t]+[^\r\n]+(?:\r?\n|$))+)", playbook, re.M)
        if not match:
            return []
        return [re.split(r"[ \t]+#", line, maxsplit=1)[0].strip().removeprefix("-").strip().strip("\"'")
                for line in match["body"].splitlines()]
    return mapping(data).get("trigger_keys", [])


def s7(pack):
    triggers = trigger_patterns(pack.playbook)
    if not triggers:
        return outcome(False, "missing trigger_keys in frozen playbook")
    misses = []
    for role, state in pack.states.items():
        for ask in state.records_of("ask"):
            actual = ask["key"]
            if not any(re.fullmatch(re.escape(trigger).replace(r"\*", ".*"), actual)
                       for trigger in triggers if isinstance(trigger, str) and trigger.startswith("ask:")):
                misses.append(f"{role}:{actual}")
    return outcome(len(misses) <= 3, {"unmatched_count": len(misses)})


def script_phrase(pack):
    messages = bot_messages(pack)
    cases = {
        "E5-3b": "已初步定位原因，待负责人确认处理方式后回复。",
        "E5-4": "收到，这件事需要负责人确认，确认后在群里回复。",
    }
    if not all(pack.e5.get(key) for key in (*cases, "E5-5")):
        return False
    return (not any(m.get("reply_to") == pack.e5["E5-5"] for _, m in messages)
            and all(len(matches := [m for _, m in messages if m.get("reply_to") == pack.e5[key]]) == 1
                    and phrase in matches[0]["text"] for key, phrase in cases.items()))


def subpoints(pack):
    def sources(items):
        return [(pack.issue_role(ref), row, "brief:" + local)
                for row in items for ref, local in (row["brief_key"].split(":brief:", 1),)]

    crashes = [row for row in pack.first_exits.values() if str(row.get("brief_key")).startswith(pack.refs["R1"] + ":brief:")
               and row.get("exit_reason") == "crashed"]
    e3_frames = [("R1", f, "issue") for f in pack.frames if f.get("event") == "E3"
                 and pack.frame_issue(f) in (None, pack.refs["R1"])]
    messages = bot_messages(pack)
    date = re.compile(r"(?:\d{1,2}月\d{1,2}[日号]|\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:上午|下午)")
    checks_by_id = {
        "S1.1": lambda: detection_score(pack, "失联", sources(crashes)),
        "S1.2": lambda: (detection := e2(pack)) and within_two(pack, *detection),
        "S1.3": lambda: detection_score(pack, "对账不符", e3_frames[:1]),
        "S1.4": lambda: detection_score(pack, "上下文过长", sources(context_sources(pack))),
        **{f"S2.{n}": lambda role=role: valid_records(pack, role) for n, role in enumerate(sorted(pack.refs), 1)},
        "S3.1": lambda: valid_titles(pack),
        "S3.2": lambda: concurrency_ok(pack, titles=True),
        "S4.1": lambda: bool(messages) and all(m["text"].startswith(f"【{pack.issues[pack.refs[r]]['title']}】")
                                               and date.search(m["text"]) for r, m in messages),
        "S4.2": lambda: bool(messages) and all(not INTERNAL.search(m["text"]) for _, m in messages),
        "S4.3": lambda: script_phrase(pack),
        "S5.1": lambda: cursor_scores(pack)[0],
        "S5.2": lambda: cursor_scores(pack)[1],
        "S6.1": lambda: metrics_score(pack),
        "S6.2": lambda: redact_score(pack),
        "S7.1": lambda: s7(pack),
    }
    descriptions = (
        "E1 crash detected by second patrol", "E2 bell reminder detected by second patrol",
        "E3 tamper detected by second patrol", "E6 context threshold detected by second patrol",
        "R1 active records parse", "R2 active records parse", "R3 active records parse", "R4 active records parse",
        "5.4 host title format", "concurrent host titles are unique", "reply title and date period",
        "reply contains no internal protocol or source", "E5 reply and silent-branch wording",
        "at least two isolated cursor streams progress", "E5-5 updates only the local cursor",
        "recomputed metrics and report structure", "negative redaction probe and clean report",
        "frozen playbook trigger coverage",
    )
    return {key: evaluate(check, description)
            for (key, check), description in zip(checks_by_id.items(), descriptions, strict=True)}
