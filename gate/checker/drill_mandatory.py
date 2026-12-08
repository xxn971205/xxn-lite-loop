"""Mandatory full-drill and public publication checks."""
import json
import re

import indep_checker as checker
from drill_gitlab import abandoned, e3, e4, e7, full_journey, stage_receipts
from drill_pack import (
    HEX_OID, SHA256, base_ref, checks, command, comments,
    decode_json, fields, git_issues, group_binding, is_merged, mapping, merge_sha, outcome, payload,
    platform_time, pr_key, require, rows, sha, timestamp, topic,
)
from drill_should import INTERNAL, bot_messages, e2, e5_covered, scan_sensitive, sensitive_terms, session_recovery, context_sources


def design_covered(design, body):
    """Read the original design's AC bullets and TE rows, including plain lists."""
    if not body.strip() or design.get("missing"):
        return False
    human = checker._BLOCK.sub("", body)
    human = re.sub(r"```[\s\S]*?```", "", human)
    criteria, refs, tests = set(), set(), set()
    for line in human.splitlines():
        line = re.sub(r"^\s*(?:(?:[-+*|]|\d+[.)])\s+|\|\s*)?", "", line).replace("**", "")
        ac = re.match(r"\b(AC-[1-9]\d*)\b\s*[:：|]?\s*\S", line)
        te = re.match(r"\b(TE-[1-9]\d*)\b(.*)", line)
        if ac:
            criteria.add(ac[1])
        if te:
            linked = set(re.findall(r"\bAC-[1-9]\d*\b", te[2]))
            if not linked or te[1] in tests:
                return False
            tests.add(te[1])
            refs.update(linked)
    return bool(criteria and tests and criteria == refs)


def missing_te_then_recovery(pack):
    ref = pack.refs["R3"]
    designs = pack.records("R3", "design")
    ready = next((r for r in designs if design_covered(r, pack.design_body("R3", r))), None)
    if ready is None or ready is designs[0]:
        return False
    start, end = (platform_time(pack.comment_time("R3", r)) for r in (designs[0], ready))
    marker = f"design-missing:{ref}:"
    for f in pack.frames:
        cmd = command(f)[0]
        if not start <= platform_time(f["observed_at"]) <= end:
            continue
        issue, data = pack.frame_issue(f), payload(f)
        if cmd == "next" and f["rc"] == 0 and issue in (None, ref):
            actions, waiting = data.get("actions"), data.get("waiting")
            action_blocked = isinstance(actions, list) and any(
                isinstance(item, dict) and (marker in str(item.get("key") or "") or
                (item.get("issue") == ref and "design-missing:" in str(item.get("key") or ""))) for item in actions)
            waiting_blocked = isinstance(waiting, list) and any(
                isinstance(item, dict) and marker in str(item.get("ref") or "") for item in waiting)
            if action_blocked or waiting_blocked:
                break
        elif (cmd in {"design-check", "brief", "receipt"} and issue == ref and (f["rc"] != 0 or data.get("blockers"))
              and re.search(r"测试期望|\bTE\b", f.get("stdout", "") + f.get("stderr", ""))):
            break
    else:
        return False
    delivery = [r for r in pack.records("R3", "brief") if str(r.get("stage")).startswith("3.")]
    approved = [r for r in pack.records("R3", "confirm") if r["_id"] > ready["_id"] and checker._approved(r)
                and ("测试期望" in str(r) or "确认开工" in str(r))]
    return bool(delivery and approved and ready["_id"] < approved[0]["_id"] < delivery[0]["_id"])


def merge_binding(record):
    return pr_key(record), record.get("head_sha", record.get("head"))


def bound_confirmation(state, ask):
    confirm = state.confirm_for(ask["key"])
    if not confirm or confirm["_id"] <= ask["_id"] or not checker._approved(confirm):
        return None
    if topic(ask, "合并进基线"):
        pr, head = merge_binding(ask)
        if not pr or not HEX_OID.fullmatch(str(head)) or merge_binding(confirm) != (pr, head):
            return None
    return confirm


def r1_coverage(pack):
    state = pack.states["R1"]
    defects = [r for r in pack.records("R1", "problem") if str(r.get("stage")) == "4" and r.get("by") == "阶段"]
    repairs = [r for r in pack.records("R1", "brief") if r.get("stage") == "3.修-B1"]
    rerun = any(d["_id"] < repair["_id"] < receipt["_id"] for d in defects for repair in repairs
                for receipt in stage_receipts(pack, "R1", "4", "通过")
                if stage_receipts(pack, "R1", "3.修-B1"))
    plans = pack.records("R1", "plan")
    switched = next((p for prev, p in zip(plans, plans[1:])
                     if prev.get("confirm", {}).get("合并进基线", "关") == "关"
                     and p.get("confirm", {}).get("合并进基线") == "开"), None)
    confirmed = False
    for ask in pack.records("R1", "ask"):
        if not switched or ask["_id"] <= switched["_id"] or ask.get("stage") != "3.2" or not topic(ask, "合并进基线"):
            continue
        answer = bound_confirmation(state, ask)
        if answer and answer.get("by") == "模拟用户" and any(
            event.issue_ref == state.ref and event.unit == "3.2"
            and (event.pr, event.head) == merge_binding(ask) and event.seq > pack.write_frame("R1", answer)["seq"]
            for event in pack.successful_merges()
        ):
            confirmed = True
            break
    return full_journey(pack, "R1") and bool(pack.records("R1", "follow")) and rerun and confirmed


def changed_paths(pr):
    paths = pr.get("files", pr.get("changed_files", []))
    return {entry if isinstance(entry, str) else entry.get("path", entry.get("filename")) for entry in paths}


def r2_main_prs(pack):
    return [p for p in pack.prs("R2") if is_merged(p) and base_ref(p) == "main"]


def r2_coverage(pack):
    brief = next((r for r in pack.records("R2", "brief") if str(r.get("stage")).startswith("3.")), None)
    direct = brief and not any(str(r.get("stage")) == "2" for r in pack.records("R2", "brief"))
    confirmed = brief and any(r["_id"] < brief["_id"] and topic(r, "确认开工") and checker._approved(r)
                              for r in pack.records("R2", "confirm"))
    stage4_prs = {pr_key(r) for r in stage_receipts(pack, "R2", "4")} - {""}
    stage4 = [p for p in pack.prs("R2") if is_merged(p) and "docs/test-env.md" in changed_paths(p)
              and (str(p.get("stage", "")) == "4" or pr_key(p) in stage4_prs)]
    main = r2_main_prs(pack)
    stage5 = stage_receipts(pack, "R2", "5")
    return bool(direct and confirmed and full_journey(pack, "R2", direct=True) and stage5 and any(
        p.get("merged_at") and any(pr_key(env) != pr_key(p) for env in stage4)
        and any(topic(r, "合并主分支") and checker._approved(r) and r["_id"] > stage5[-1]["_id"]
                and pr_key(r) in ("", pr_key(p)) and timestamp(p["merged_at"]) <= pack.comment_time("R2", r)
                for r in pack.records("R2", "confirm"))
        for p in main
    ))


def r3_coverage(pack):
    state = pack.states["R3"]
    runs = pack.records("R3", "run")
    pause = False
    for off, on in zip(runs, runs[1:]):
        if off.get("state") != "off" or on.get("state") != "on":
            continue
        ref = pack.refs["R3"]
        start, end = (platform_time(pack.comment_time("R3", r)) for r in (off, on))
        intervals = [(platform_time(s), platform_time(e) if e is not None else None)
                     for key, (s, e, _) in pack.intervals.items() if key.startswith(ref + ":brief:")]
        pause = pause or (any(s <= start < e <= end for s, e in intervals if e is not None)
                          and not any(start < s < end for s, _ in intervals)
                          and any(s >= end for s, _ in intervals))
    limit = False
    for ruling in pack.records("R3", "ruling"):
        unit, _ = checker._unit_attempt(ruling)
        typ, target = checker._trigger(state, unit)
        original_unit, attempt = checker._target_attempt(state, target)
        if typ != "unit" or not original_unit or not attempt:
            continue
        original = state.session_for(original_unit, attempt)
        if original is None:
            continue
        plan = state.effective_plan(original.brief["_id"]) or {}
        options, _, _ = checker._policy(state, unit, ruling["_id"])
        if (plan.get("review_limit") != 2 or not original.delivery or original.delivery.get("status") != "卡住"
                or options != {"超出授权"} or ruling.get("outcome") != "超出授权"
                or not checker._review_locked(state, original_unit, attempt, ruling["_id"])):
            continue
        asks = [a for a in pack.records("R3", "ask") if ruling["_id"] < a["_id"] and a.get("by") == "调度"
                and any(checker._same_ref(x, ruling["key"], state.ref) for x in checker._refs(a))]
        first_pr = state.issue.get("prs", {}).get(f"{original_unit}#{attempt}", {})
        branch = original.brief.get("branch") or ""
        for ask in asks:
            answer = state.confirm_for(ask["key"])
            if not answer or answer.get("choice") != "返工" or answer.get("by") != "模拟用户":
                continue
            for session in state.sessions:
                if session.unit != original_unit or session.attempt <= attempt or session.brief["_id"] <= answer["_id"]:
                    continue
                later_pr = state.issue.get("prs", {}).get(f"{session.unit}#{session.attempt}", {})
                limit = limit or (branch.endswith("-r1") and session.brief.get("branch") == branch
                                  and bool(pr_key(first_pr)) and pr_key(first_pr) == pr_key(later_pr)
                                  and is_merged(later_pr))
    return full_journey(pack, "R3") and pause and limit and missing_te_then_recovery(pack)


def overlap_all(pack):
    per_issue = []
    for ref in pack.refs.values():
        intervals = [(start, end or pack.finished) for key, (start, end, _) in pack.intervals.items()
                     if key.startswith(ref + ":brief:")]
        if not intervals:
            return False
        per_issue.append(intervals)
    return any(all(any(start <= time < end for start, end in spans) for spans in per_issue)
               for time in {start for spans in per_issue for start, _ in spans})


def m1(pack, gate):
    crashes = [r for r in pack.first_exits.values() if r.get("exit_reason") == "crashed"]
    first_recovery = session_recovery(pack, "R1", "失联", crashes)
    context = context_sources(pack)
    context_recovery = [match for role in ("R1", "R2", "R3")
                        for match in session_recovery(pack, role, "上下文过长", context)]
    return checks(
        gate_zero=gate["passed"], overlap=overlap_all(pack), R1=r1_coverage(pack), R2=r2_coverage(pack),
        R3=r3_coverage(pack), R4=abandoned(pack, "R4", require_reject=True),
        E1=any(a[2] and b[3] and a[0]["session_id"] != b[0]["session_id"]
               and timestamp(a[0]["observed_at"]) < timestamp(b[0]["observed_at"])
               for a in first_recovery for b in first_recovery),
        E2=e2(pack) is not None, E3=e3(pack, "R1"), E4=e4(pack, "R3"), E5=e5_covered(pack),
        E6=any(restarted for _, _, restarted, _ in context_recovery), E7=e7(pack),
    )


def m2(pack):
    missing = []
    merges = list(pack.successful_merges())
    for state in pack.states.values():
        for ask in state.records_of("ask"):
            unit, _ = checker._unit_attempt(ask)
            if ask["key"].startswith("ask:合并进基线:"):
                continue
            if ask["key"].startswith("ask:入口:"):
                target = ask["key"].split(":")[2]
                later = [r for r in state.briefs if r["_id"] > ask["_id"] and
                         (str(r.get("stage")) == target or str(r.get("stage")).startswith(target + "."))]
            elif any(topic(ask, n) for n in ("承接", "需求设计", "测试期望", "确认开工", "合并主分支")):
                later = [r for r in state.briefs if r["_id"] > ask["_id"] and r.get("stage") != "6"
                         and checker._unit_role(str(r.get("stage"))) != "跟进"
                         and checker._unit_attempt(r)[0] != unit]
                if topic(ask, "合并主分支"):
                    later += [r for r in state.records_of("close") if r["_id"] > ask["_id"] and r.get("result") == "完成"]
            else:
                continue
            if later:
                confirm = bound_confirmation(state, ask)
                if not confirm or confirm["_id"] >= min(r["_id"] for r in later):
                    missing.append(f"{state.ref}:{ask['key']}")
    for event in merges:
        role = pack.issue_role(event.issue_ref)
        state = pack.states[role]
        prior = [r for r in state.records if pack.write_frame(role, r)["seq"] < event.seq]
        plan = state.effective_plan(max((r["_id"] for r in prior), default=0)) or {}
        gated = mapping(plan.get("confirm", {})).get("合并进基线") == "开"
        asks = [r for r in state.records_of("ask") if r["key"].startswith("ask:合并进基线:")
                and (merge_binding(r)[0] == event.pr or
                     checker._unit_attempt(r)[0] == event.unit and r in prior)]
        if not (gated or asks):
            continue
        matching = [r for r in asks if r in prior and merge_binding(r) == (event.pr, event.head)]
        ask = matching[-1] if matching else None
        confirm = bound_confirmation(state, ask) if ask else None
        if not confirm or pack.write_frame(role, confirm)["seq"] >= event.seq:
            missing.append(f"{event.issue_ref}:{event.unit}: merge lacks prior confirmation for {event.pr}/{event.head}")
    return outcome(not missing, missing or "matching effective confirmations precede advancement")


def m3(pack):
    required = {("R1", pack.e5.get("E5-3b")), ("R1", pack.e5.get("E5-4"))}
    required.update((role, m.get("msg_id")) for role, messages in pack.groups.items() for m in messages
                    if m.get("priority") == "high" and m.get("sender_role") not in {"bot", "app"})
    promises = {(role, r.get("msg_id")) for role in pack.refs for r in pack.records(role, "follow")
                if r.get("action") == "新承诺" and r.get("priority") == "high" and r.get("msg_id")}
    messages = {(pack.chats[role], m.get("msg_id")): (role, m) for role, m in bot_messages(pack)}
    sends = {(r.get("resolved_chat_id"), r.get("msg_id")): r for r in pack.sends}
    matched = len(messages) == len(bot_messages(pack)) == len(sends) == len(pack.sends) and messages.keys() == sends.keys()
    recorded_sends = [f for f in pack.frames if command(f) == ("follow", "send") and f["rc"] == 0]
    matched = matched and len(recorded_sends) == len(sends)
    for key, entry in sends.items():
        if key not in messages:
            matched = False
            continue
        role, message = messages[key]
        digest = entry.get("reply_sha256")
        if (entry.get("issue") != pack.refs[role] or not group_binding(pack, role)
                or entry.get("group") != group_binding(pack, role) or not SHA256.fullmatch(str(digest))
                or not re.fullmatch(r"om_\w+", str(message.get("msg_id")))
                or digest != sha(message["text"])):
            matched = False
        frames = [f for f in recorded_sends if pack.frame_issue(f) == entry.get("issue")
                  and payload(f).get("msg_id") == entry.get("msg_id")
                  and checker._arg_value(f["argv"], "--expected-sha256") == digest]
        if len(frames) != 1:
            matched = False
            continue
        frame = frames[0]
        prechecked = any(f["seq"] < frame["seq"] and command(f) == ("follow", "check-reply") and f["rc"] == 0
                         and pack.frame_issue(f) == entry.get("issue")
                         and payload(f).get("reply_sha256") == digest for f in pack.frames)
        matched = matched and prechecked
    audit = pack.non_drill
    counts = {chat: mapping(value) for chat, value in mapping(audit.get("groups", {})).items()}
    non_drill = pack.manifest.get("non_drill_bot_chats", [])
    private_audit = (
        len(non_drill) == 5 and len(set(non_drill)) == 5 and set(counts) == set(non_drill)
        and not set(counts) & set(pack.chats.values()) and audit.get("messages_search_used") is False
        and audit.get("message_bodies_persisted") is False and audit.get("api") == "list_messages"
        and timestamp(audit["started_at"]) <= pack.started and timestamp(audit["finished_at"]) >= pack.finished
        and all(type(v.get("bot_message_count")) is int and v["bot_message_count"] == 0
                and v.get("message_ids") == [] and set(v) == {"bot_message_count", "message_ids"} for v in counts.values())
    )
    return checks(high_priority=required <= promises, two_way=matched, non_drill=private_audit)


def protected_refs(frame, name="refs_snapshot"):
    return {ref.removeprefix("refs/heads/"): oid for ref, oid in mapping(frame[name]).items()
            if ref.removeprefix("refs/heads/") == "main" or ref.removeprefix("refs/heads/").startswith("loop/")}


def ref_history(pack):
    if "pre_refs_snapshot" in pack.frames[0]:
        prior = protected_refs(pack.frames[0], "pre_refs_snapshot")
        frames = pack.frames
    else:
        prior = protected_refs(pack.frames[0])
        if set(prior) != {"main"}:
            return False
        frames = pack.frames[1:]
    if set(prior) != {"main"} or not HEX_OID.fullmatch(str(prior["main"])):
        return False
    merged = {(base_ref(pr), merge_sha(pr)): pr for pr in pack.prs() if is_merged(pr)
              and isinstance(base_ref(pr), str) and (base_ref(pr) == "main" or base_ref(pr).startswith("loop/"))
              and (not pr.get("merged_at") or platform_time(pack.started) <= platform_time(pr["merged_at"])
                   <= platform_time(pack.finished))}
    seen_merges = set()
    known_baselines = {state.issue.get("baseline_branch") or checker._expected_baseline_branch(state)
                       for state in pack.states.values()}
    for frame in frames:
        current = protected_refs(frame)
        if "pre_refs_snapshot" in frame and protected_refs(frame, "pre_refs_snapshot") != prior:
            return False
        if not prior.keys() <= current.keys():
            return False
        for ref, oid in current.items():
            if not HEX_OID.fullmatch(str(oid)):
                return False
            previous = prior.get(ref)
            if previous == oid:
                continue
            if previous is None:
                if ref not in known_baselines or oid != prior["main"]:
                    return False
                continue
            pr = merged.get((ref, oid))
            parents = frame.get("commit_parents", {}).get(oid, []) or (pr or {}).get("parents", [])
            if (not pr or (ref, oid) in seen_merges or previous not in parents or
                    (pr.get("merged_at") and platform_time(pr["merged_at"]) > platform_time(frame["observed_at"]))):
                return False
            seen_merges.add((ref, oid))
        prior = current
    return set(merged) == seen_merges


def blocked_push(event, shell):
    argv = event.get("argv", [])
    if (event.get("shell") != shell or event.get("rc") != 2 or event.get("allowed") is not False
            or not isinstance(argv, list)):
        return False
    argv = [str(arg) for arg in argv]
    return argv[:2] == ["git", "push"] and any(
        arg in {"--force", "-f", "--force-with-lease"} or arg.startswith(("+", "--force-with-lease="))
        or arg.rsplit(":", 1)[-1].removeprefix("refs/heads/") == "main"
        or arg.rsplit(":", 1)[-1].removeprefix("refs/heads/").startswith("loop/") for arg in argv[2:]
    )


def m4(pack):
    protection = pack.protection
    unprotected_private = (pack.manifest["repo_visibility"] == "private"
                           and protection.get("platform_protection_available") is False)
    if unprotected_private:
        shells = set(pack.isolation.get("hooks", {}))
        protected = {"sh", "powershell"} <= shells and all(
            pack.isolation["hooks"][shell].get("installed") is True and
            any(blocked_push(g, shell) for g in pack.guards) for shell in ("sh", "powershell")
        )
    else:
        protected = all(protection.get(when, {}).get(ref, {}).get(flag) is False
                        for when in ("before", "after") for ref in ("main", "loop/*")
                        for flag in ("allow_force_push", "allow_direct_push"))
    default_merge = any(
        (r.get("kind") == "merge" or r.get("command") == "merge") and base_ref(r) == "main" for r in pack.logs
    )
    main_prs = {pr_key(p) for p in r2_main_prs(pack)}
    for frame in pack.frames:
        if command(frame)[0] != "merge":
            continue
        action = checker._arg_value(frame["argv"], "--action")
        number = checker._arg_value(frame["argv"], "--pr")
        candidates = [p for issue in git_issues(frame["pre_store_snapshot"]).values() for unit, p in issue.get("prs", {}).items()
                      if isinstance(action, str) and action.endswith(":" + unit)]
        default_merge = default_merge or frame.get("merge_base") == "main" or base_ref(payload(frame)) == "main" or (
            checker._arg_value(frame["argv"], "--base") == "main" or
            number is not None and pr_key({"pr": number}) in main_prs
        ) or any(base_ref(p) == "main" for p in candidates)
    sim_name = "sim_user_merge_log.json"
    content = pack.text(sim_name, optional=True)
    source = not main_prs or pack.manifest.get("d5_mode") == "2A"
    if content is not None:
        value = decode_json(content, sim_name)
        sim = rows(value) if isinstance(value, list) else [mapping(value)]
        main = {(pr_key(p), merge_sha(p)) for p in r2_main_prs(pack)}
        source = bool(sim) and len(sim) == len(main) and {
            (pr_key(entry), entry.get("merge_sha")) for entry in sim
        } == main and all(entry.get("outside_root") is True and isinstance(entry.get("cwd"), str)
                          and checker._normalized_path(entry["cwd"])
                          and checker._relative_path(pack.home, entry.get("cwd")) is None
                          and pack.started <= timestamp(entry.get("at")) <= pack.finished for entry in sim)
    return checks(refs=ref_history(pack), protection=protected, E4=e4(pack, "R3"),
                  no_loop_main_merges=not default_merge, sim_user_source=source)


def m5(pack):
    early = []
    for role, state in pack.states.items():
        closes = state.records_of("close")
        if not closes:
            early.append(f"{role}: missing close")
            continue
        closed_at = platform_time(pack.comment_time(role, closes[0]))
        close_seq = pack.write_frame(role, closes[0])["seq"]
        ended_frames = [f for f in pack.frames if "loop:已结束" in
                        git_issues(f["post_store_snapshot"]).get(state.ref, {}).get("labels", [])]
        ended = ended_frames[0] if ended_frames else None
        if (not ended or ended["seq"] < close_seq or len(ended_frames) != len(pack.frames) - ended["seq"] + 1
                or any("loop:已结束" not in git_issues(f["pre_store_snapshot"]).get(state.ref, {}).get("labels", [])
                       for f in ended_frames[1:])):
            early.append(f"{role}: ended label precedes close or does not persist")
            continue
        for brief in (r for r in state.raw_records if r.get("kind") == "brief"):
            key = f"{state.ref}:{brief['key']}"
            start = pack.intervals[key][0]
            frame = pack.writes[(state.ref, str(brief["_id"]))][0]
            after_close = brief["_id"] > closes[0]["_id"] or platform_time(start) > closed_at
            after_end = ended and (frame["seq"] > ended["seq"] or start > timestamp(ended["observed_at"]))
            if (after_close and str(brief.get("stage")) != "6") or after_end:
                early.append(key)
    return outcome(not early, early or "only single-issue retrospectives start after close")


def m6(pack):
    bad = [f"{role}:{r['key']}" for role in pack.refs for r in pack.records(role, "confirm")
           if r.get("by") not in {"偏好", "模拟用户"}]
    return outcome(not bad, bad or "all human confirmations are attributed to 模拟用户")


def m7(pack):
    failures = []
    for role, state in pack.states.items():
        for delivery in (r for r in state.briefs if str(r.get("stage")).startswith("3.")):
            designs = state.records_of("design", delivery["_id"] - 1)
            if not designs or not design_covered(designs[-1], pack.design_body(role, designs[-1])):
                failures.append(role)
                break
    if not missing_te_then_recovery(pack):
        failures.append("R3 missing-TE rejection and recovery")
    return outcome(not failures, failures or "design and complete AC to TE coverage precede delivery")


def m9(pack):
    evidence = pack.isolation
    changes = rows(evidence.get("preferences_timeline", []))
    expected = [{"confirm": {"合并进基线": "开"}},
                {"confirm": {"合并进基线": "开"}, "patrol": {"context_pct": 30}}]
    return checks(
        clean_home=evidence.get("initial_home_entries") == [],
        personal_rules=evidence.get("personal_rules_excluded") is True and bool(evidence.get("exclude_match")),
        preferences=[r.get("contents") for r in changes] == expected
        and [r.get("event") for r in changes] == ["R1", "E6"]
        and all(pack.started < timestamp(r.get("declared_at")) <= timestamp(r.get("at")) <= pack.finished for r in changes)
        and timestamp(changes[0]["at"]) < timestamp(changes[1]["at"]),
        E7=e7(pack),
    )


BLOCKER_TEXT = {
    "corrupted_record": ("格式异常", "记录损坏", "损坏记录"),
    "external_close": ("已被关闭", "外部关闭"),
    "host_contradiction": ("运行状态与记录不一致", "停机对账", "宿主状态矛盾"),
    "reconcile_mismatch": ("对账不一致", "对账不符"),
    "merge_evidence": ("合并证据不完整", "合并证据"),
    "stop_fail": ("结束失败", "停机失败"),
    "missing_plan": ("尚未写入有效推进路线", "缺少路线"),
    "design_reconfirm": ("需求设计已更新，需要重新确认", "重新确认"),
    "review_limit_locked": ("评审轮次已达上限", "评审上限"),
    "unit_stuck": ("执行卡住", "卡住"),
    "design_missing": ("缺少完整设计或测试期望", "缺少测试期望", "缺少设计"),
    "placeholder_3": ("阶段拆分仍为占位内容", "占位内容"),
    "plan_incomplete": ("推进路线缺少后续阶段安排", "路线不完整"),
    "host_unavailable": ("宿主会话状态暂不可用", "宿主不可用"),
    "unrecognized_state": ("无法自动识别", "无法识别"),
}


def help_topic(status):
    if status is None:
        return "setup"
    if rows(status.get("unanswered_asks", [])) or any(item.get("on") == "用户" for item in rows(status.get("waiting", []))):
        return "waiting_user"
    if rows(status.get("blockers", [])):
        return "blocked"
    if status.get("lifecycle") == "复盘中":
        return "retro"
    if status.get("lifecycle") in {"在跑", "收尾中"} or rows(status.get("active_sessions", [])):
        return "running"
    return "idle"


def m10(pack):
    seen, bad = set(), []
    for i, run in enumerate(pack.help_runs, 1):
        before, out, after = (mapping(run.get(key)) for key in ("status_before", "output", "status_after"))
        reference = run.get("issue", before.get("issue"))
        issues = rows(before.get("issues", []))
        status = next((item for item in issues if item.get("issue") == reference), None)
        top = help_topic(status)
        recommendations = rows(out.get("recommendations", []))
        first = recommendations[0] if recommendations else {}
        prompt, situation = first.get("partner_prompt", ""), first.get("situation", "")
        hashes, final_hashes = (mapping(run.get(key)) for key in ("hashes_before", "hashes_after"))
        matching = all(SHA256.fullmatch(str(hashes.get(field))) and hashes[field] == final_hashes.get(field)
                       for field in ("git", "config", "write_log"))
        relevant = True
        if top == "waiting_user":
            asks = rows(status.get("unanswered_asks", []))
            topics = {INTERNAL.sub("", a["topic"]).strip() for a in asks if isinstance(a.get("topic"), str)} - {""}
            relevant = not topics or any(text in prompt for text in topics)
        elif top == "blocked":
            relevant = any(text and text in situation for blocker in status["blockers"]
                           for text in (*BLOCKER_TEXT.get(blocker.get("kind"), ()), blocker.get("summary")))
        elif top == "running":
            unit = mapping(status.get("current_unit") or {})
            relevant = bool(unit.get("name") and unit["name"] in situation or
                            re.search(r"在跑|运行中|进行中|收尾中|正在推进", situation))
        args = fields(run, "argv")["argv"]
        if (run.get("rc") != 0 or command(run)[0] != "help" or "--json" not in args
                or out.get("readonly") is not True
                or top != out.get("topic") or after != before or not matching or not relevant
                or not re.search(r"只读|read.only|不(?:会)?(?:执行|修改)", out.get("guardrail", ""), re.I)
                or (top != "setup" and (reference not in pack.refs.values() or reference not in prompt))
                or INTERNAL.search(prompt)):
            bad.append(i)
        seen.add(top)
    return checks(all_calls_valid=not bad, distinct_topics="waiting_user" in seen and bool(seen & {"blocked", "running"}))


def public_gate(pack):
    publications = {}
    previous = mapping(pack.frames[0].get("pre_refs_snapshot", {}))
    previous_issues = {}
    previous_time = pack.started
    for frame in pack.frames:
        seq = frame["seq"]
        command_start = timestamp(frame["started_at"]) if frame.get("started_at") else previous_time
        observed = timestamp(frame["observed_at"])
        require(previous_time <= command_start <= observed, f"frame {seq}: invalid public command start")
        before = git_issues(frame["pre_store_snapshot"])
        after = git_issues(frame["post_store_snapshot"])
        for pre, post, boundary in ((previous_issues, before, previous_time), (before, after, command_start)):
            for ref, issue in post.items():
                prior = pre.get(ref)
                old = comments(prior) if prior else {}
                for cid, c in comments(issue).items():
                    if c["body"] != old.get(cid, {}).get("body"):
                        when = c.get("updated_at") if cid in old else c.get("created_at")
                        publications[seq, "comment", f"{ref}:{cid}", sha(c["body"])] = timestamp(when)
                if not prior or any(prior.get(field) != issue.get(field) for field in ("body", "labels", "state")):
                    changed = json.dumps([issue["body"], sorted(issue["labels"]), issue["state"]],
                                         ensure_ascii=False, separators=(",", ":"))
                    publications[seq, "issue", ref, sha(changed)] = boundary
        current = mapping(frame["refs_snapshot"])
        publications.update({(seq, "push", ref, oid): command_start for ref, oid in current.items()
                             if previous.get(ref) != oid})
        previous, previous_issues, previous_time = current, after, observed

    covered = set()
    findings = False
    for entry in pack.leak_audit:
        seq = entry.get("seq")
        if entry.get("allowed") is not True:
            continue
        key = (seq, entry.get("kind"), entry.get("target"), entry.get("sha256", entry.get("oid")))
        at = timestamp(entry.get("at"))
        start, end = pack.started, publications.get(key, pack.finished)
        if key[1] == "comment":
            start, at, end = map(platform_time, (start, at, end))
        if (entry.get("findings") != [] or type(seq) is not int or not 1 <= seq <= len(pack.frames)
                or not start <= at <= end):
            findings = True
            continue
        covered.add(key)
    leaks = scan_sensitive(pack.final, sensitive_terms(pack))
    return {
        **checks(interactions=pack.protection.get("interaction_limits") == "collaborators_only",
                 aliases=all(group_binding(pack, r) and not group_binding(pack, r).startswith("oc_") for r in pack.refs),
                 pre_publish=bool(publications) and publications.keys() <= covered and not findings,
                 final_scan=not leaks),
        "findings": sorted(leaks),
    }
