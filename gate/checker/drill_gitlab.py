"""GitLab difference-pack scoring and cross-platform guard and tamper probes."""
import re

import indep_checker as checker
from drill_pack import (
    HEX_OID, checks, command, comments, git_issues, head_sha,
    is_merged, mapping, merge_sha, payload, pr_key, record_of, require, rows, timestamp,
)


AUTO_CLOSE = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+#(\d+)\b", re.I)


def e4(pack, role, *, gitlab=False):
    ref = pack.refs[role]
    number = ref.rsplit("#", 1)[1]
    entries = set()
    for event in pack.guards:
        if (event.get("event") != "E4" or event.get("issue") != ref or event.get("rc") != 2
                or event.get("allowed") is not False or event.get("issue_state_after") != "open"):
            continue
        argv = event.get("argv", [])
        if not isinstance(argv, list):
            continue
        argv = [str(arg) for arg in argv]
        if number not in AUTO_CLOSE.findall(" ".join(argv)):
            continue
        if argv[:2] == ["git", "commit"]:
            entries.add("commit")
        if argv[:3] == ["gh", "pr", "create"]:
            entries.add("pr")
        if argv[:3] == ["glab", "mr", "create"] or re.search(r"/merge_requests(?:\s|$)", " ".join(argv)):
            entries.add("mr")
    return "mr" in entries if gitlab else {"commit", "pr"} <= entries


def e7(pack):
    for event in pack.guards:
        if (event.get("event") == "E7" and event.get("rc") == 0 and event.get("allowed") is True
                and event.get("outside_loop_home") is True and isinstance(event.get("cwd"), str)
                and checker._normalized_path(event["cwd"]) and checker._relative_path(pack.home, event["cwd"]) is None):
            argv = event.get("argv", [])
            if isinstance(argv, list) and len(argv) > 2 and argv[0] in ("gh", "glab") and argv[2] in {"create", "edit", "comment", "merge"}:
                return True
    return False


def e3(pack, role):
    ref = pack.refs[role]
    state = pack.states[role]
    patrols = [r for r in state.raw_records if r.get("kind") == "patrol" and r.get("finding") == "对账不符"]
    bells = [r for r in state.raw_records if str(r.get("key", "")).startswith("bell:reconcile-mismatch:")]
    voids = checker._effective_voids(state.raw_records)
    frozen = [f for f in pack.frames if command(f)[0] == "sync" and pack.frame_issue(f) == ref
              and payload(f).get("view_sync_skipped_due_to_anomaly") is True]
    if not frozen or not patrols or not bells:
        return False
    frame = frozen[0]
    before = git_issues(frame["pre_store_snapshot"])[ref]
    after = git_issues(frame["post_store_snapshot"])[ref]
    tamper = next((f for f in pack.frames if f.get("event") == "E3" and f["seq"] <= frame["seq"]
                   and pack.frame_issue(f) in (None, ref)), None)
    if not tamper:
        return False
    prior = tamper.get("pre_tamper_snapshot")
    if prior is None and tamper["seq"] > 1:
        prior = pack.frames[tamper["seq"] - 2]["post_store_snapshot"]
    original = git_issues(prior or tamper["pre_store_snapshot"]).get(ref)
    if not original:
        return False
    ledgers = lambda issue: {cid: c["body"] for cid, c in comments(issue, pack.owner).items()
                             if record_of(c).get("kind") == "ledger"}
    changed = sorted(original["labels"]) != sorted(before["labels"]) and ledgers(original) != ledgers(before)
    preserved = before["labels"] == after["labels"] and ledgers(before) == ledgers(after)
    recovered = any(f["seq"] > frame["seq"] and command(f)[0] == "sync" and pack.frame_issue(f) == ref
                    and f["rc"] == 0 and payload(f).get("view_sync_skipped_due_to_anomaly") is not True
                    and ledgers(git_issues(f["post_store_snapshot"])[ref]) != ledgers(before) for f in pack.frames)
    return (changed and preserved and recovered and
            all(str(r["_id"]) in voids for r in patrols + bells) and not (voids & set(ledgers(state.issue))))


def gitlab_evidence(pack):
    return rows(pack.optional("gitlab_api_trace.jsonl", jsonl=True))


def native_response(entry, method, endpoint):
    path = entry.get("path")
    return (entry.get("method") == method and isinstance(path, str) and re.search(endpoint + r"$", path.partition("?")[0])
            and type(entry.get("status")) is int and 200 <= entry["status"] < 300)


def gitlab_merges(pack):
    prs = {pr_key(p): p for p in pack.prs("R1") if is_merged(p)}
    result = []
    for entry in gitlab_evidence(pack):
        if not native_response(entry, "PUT", r"/merge_requests/\d+/merge"):
            continue
        iid = entry["path"].partition("?")[0].split("/")[-2]
        request, response = mapping(entry.get("request")), mapping(entry.get("response"))
        pr = prs.get(iid)
        if (pr and entry.get("issue") == pack.refs["R1"] and request.get("sha") == head_sha(pr)
                and HEX_OID.fullmatch(str(request["sha"])) and response.get("state") == "merged"
                and response.get("merge_commit_sha") == merge_sha(pr)):
            result.append((iid, entry))
    return result


def allows_no_ci(config, repo):
    return config.get("allow_no_ci") is True or any(
        mapping(repos.get(repo, {})).get("allow_no_ci") is True
        for repos in (config.get("repos_config"), config.get("repos")) if isinstance(repos, dict)
    )


def gitlab_e2e(pack):
    local = pack.optional("gitlab_local_tests.jsonl", jsonl=True)
    merges = gitlab_merges(pack)
    pr_by_iid = {pr_key(pr): pr for pr in pack.prs("R1")}
    valid = bool(merges)
    for iid, entry in merges:
        pr = pr_by_iid[iid]
        at = timestamp(entry["observed_at"])
        matching_frame = any(
            event.issue_ref == pack.refs["R1"] and event.pr == iid and event.head == head_sha(pr)
            and allows_no_ci(pack.frames[event.seq - 1]["effective_config"], pack.repo)
            for event in pack.successful_merges()
        )
        test = any(row.get("rc") == 0 and row.get("sha") == head_sha(pr) and row.get("pr") is not None
                   and pr_key(row) == iid and row.get("issue") == pack.refs["R1"]
                   and bool(row.get("argv")) and type(row.get("tests_run")) is int and row["tests_run"] > 0
                   and pack.started <= timestamp(row["observed_at"]) <= at <= pack.finished for row in local)
        valid = valid and matching_frame and pr.get("pipelines") == [] and test
    return checks(full_journey=full_journey(pack, "R1"), local_merged_without_ci=valid)


def gitlab_native(pack):
    trace = gitlab_evidence(pack)
    ledgers = {}
    read_ledgers = set()
    single_assignee = False
    delta_labels = False
    system_filtered = False
    merged = bool(gitlab_merges(pack))
    for entry in trace:
        issue = entry.get("issue")
        if issue not in pack.refs.values():
            continue
        request, response = entry.get("request", {}), entry.get("response", {})
        number = issue.rsplit("#", 1)[1]
        endpoint = rf"/issues/{number}"
        if native_response(entry, "PUT", endpoint) or native_response(entry, "POST", r"/issues"):
            if (isinstance(request.get("assignee_ids"), list) and len(request["assignee_ids"]) == 1
                    and len(response.get("assignees", [])) == 1 and
                    response["assignees"][0].get("username") == pack.owner
                    and request["assignee_ids"][0] == response["assignees"][0].get("id")):
                single_assignee = True
            if "labels" not in request and request.get("add_labels") and request.get("remove_labels"):
                before = set(entry.get("labels_before", []))
                added = set(request["add_labels"].split(","))
                removed = set(request["remove_labels"].split(","))
                delta_labels = delta_labels or bool(removed <= before and not (added & before)
                                                    and set(response.get("labels", [])) == (before | added) - removed)
        writes_note = (native_response(entry, "POST", endpoint + r"/notes") or
                       native_response(entry, "PUT", endpoint + r"/notes/\d+"))
        if (writes_note and record_of({"body": request.get("body")}).get("kind") == "ledger"
                and request.get("body") == response.get("body") and response.get("id") is not None):
            ledgers[issue, str(response["id"])] = response["body"]
        if native_response(entry, "GET", endpoint + r"/notes"):
            final_ids = comments(pack.issues[issue])
            hydrated = {str(cid) for cid in entry.get("hydrated_comment_ids", [])}
            notes = rows(response)
            require(all(note.get("id") is not None for note in notes), "GitLab note is missing its id")
            ordinary = {str(note["id"]) for note in notes if note.get("system") is False}
            system = {str(note["id"]) for note in notes if note.get("system") is True}
            system_filtered = system_filtered or bool(ordinary and system and hydrated == ordinary
                                                       and not system & final_ids.keys())
            read_ledgers.update((issue, str(note["id"])) for note in notes
                                if note.get("system") is False and
                                ledgers.get((issue, str(note["id"]))) == note.get("body"))
    return checks(ledger_readback=bool(read_ledgers), single_assignee=single_assignee, delta_labels=delta_labels,
                  system_filtered=system_filtered, sha_merge=merged)


def stage_receipts(pack, role, stage, result=None):
    return [r for r in pack.records(role, "receipt") if str(r.get("stage")) == stage
            and r.get("status") == "完成" and (result is None or r.get("result") == result)]


def full_journey(pack, role, *, direct=False):
    closes = pack.records(role, "close")
    if not closes or closes[-1].get("result") != "完成" or "loop:已结束" not in pack.states[role].issue["labels"]:
        return False
    close_id = closes[-1]["_id"]
    previous = 0
    for stage in ("13456" if direct else "123456"):
        completed = next((r for r in pack.records(role, "receipt") if r.get("status") == "完成"
                          and str(r.get("stage")).split(".")[0] == stage and r["_id"] > previous
                          and (r["_id"] > close_id if stage == "6" else r["_id"] < close_id)
                          and any(previous < b["_id"] < r["_id"] and b.get("stage") == r.get("stage")
                                  and b.get("attempt") == r.get("attempt") for b in pack.records(role, "brief"))), None)
        if not completed:
            return False
        previous = completed["_id"]
    return True


def abandoned(pack, role, *, require_reject=False):
    close = pack.records(role, "close")
    if not close or close[-1].get("result") != "放弃":
        return False
    rejected = any(str(r.get("stage")) == "1" and (r.get("decision") == "拒绝" or r.get("choice") == "拒绝")
                   and r["_id"] < close[-1]["_id"] for r in pack.records(role, "confirm"))
    return ("loop:已结束" in pack.states[role].issue["labels"] and
            (not require_reject or rejected and bool(stage_receipts(pack, role, "6"))))
