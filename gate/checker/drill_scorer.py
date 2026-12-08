"""Offline evidence-pack.v1 verifier. Recorders supply raw observations, never scores.

Issue snapshots use the checker store's repos/issues layout. Hydrated PRs are
keyed by unit attempt under the issue (or by PR number at the snapshot root).
Session rows use fully qualified brief keys and retain the same session_id
from running through exited. Frame events may carry an E1–E7 correlation key,
but a key alone is never evidence that the exercise succeeded.

Recorder fields used beyond the blueprint's common envelope:

* Branch creation starts from the recorded main OID. For subsequent changes,
  provide the previous OID in the merged commit's observed parent list via
  commit_parents[oid] or the hydrated PR's parents. Record pre_refs_snapshot
  when the first frame changes a protected ref.
* Correlate group evidence by issue, chat ID, message ID, and the exact reply
  SHA. Cursor rows carry the frame seq, before/after cursors and page indices.
* For public writes retain a preflight row per publication with seq, kind,
  target, content sha256 (or push oid), at, allowed and findings.
* GitLab traces use gitlab_api_trace.jsonl with the method, API path, status,
  redacted request and response. gitlab_local_tests.jsonl binds the successful
  local test command and count to the MR, tested head SHA and observation time.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re

import indep_checker as checker


FULL = "full_5_12"
GITLAB = "gitlab_diff_pack"
E5_KEYS = ("E5-1", "E5-2", "E5-3a", "E5-3b", "E5-4", "E5-5")
HEX_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
SHA256 = re.compile(r"[a-f0-9]{64}")
GROUP_ID = re.compile(r"oc_[0-9a-f]{16,}", re.I)
LEAKS = {
    "local path": re.compile(r"/(?:Users|home)/[^\s\"']+|[A-Z]:[\\/]+Users[\\/]+[^\s\"']+", re.I),
    "credential": re.compile(r"(?:gh[pousr]_|github_pat_|glpat-|sk-|cli_|xox[baprs]-)[A-Za-z0-9_-]+"),
    "group ID": GROUP_ID,
}
INTERNAL = re.compile(
    r"loop:v1|(?:ask|brief|receipt|stopped|confirm|patrol|bell|ruling|void|plan|design):\S|"
    r"\b(?:AC|TE)-[0-9]+\b|(?:^|\s)3\.(?:\d+|修-\S+)|"
    r"\b(?:loop|loopwork|refs/heads)/[\w/+.-]+|\brun=(?:on|off)\b|"
    r"\b(?:head_sha|workdir|current_unit|unanswered_asks|write[_-]log|review_limit|follow_group)\b|"
    r"```|^(?: {4}|\t)\S|^\s*(?:def|class|import|function|const|SELECT|INSERT INTO)\s+\S",
    re.M | re.I,
)
AUTO_CLOSE = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+#(\d+)\b", re.I)


class EvidenceGap(ValueError):
    """The two replay sources cannot establish a continuous history."""


def require(condition, reason):
    if not condition:
        raise EvidenceGap(reason)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def timestamp(value):
    parsed = checker._parse_iso_datetime(value)
    require(parsed is not None, "missing or invalid observation timestamp")
    return parsed


def outcome(passed, evidence):
    return {"passed": bool(passed), "evidence": evidence}


def checks(**conditions):
    return {
        "passed": all(conditions.values()),
        "checks": {name: bool(value) for name, value in conditions.items()},
    }


def mapping(value):
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("expected a JSON object array")
    return value


def payload(frame):
    return checker._parse_stdout_json(frame) or {}


def command(frame):
    name, args = checker._extract_subcmd(frame["argv"])
    return name, checker._cli_action_and_flags(args)[0]


def git_issues(snapshot):
    result = {}
    for repo, data in mapping(snapshot["repos"]).items():
        for number, issue in mapping(data["issues"]).items():
            ref = issue.get("ref", f"{repo}#{number}")
            require(ref == f"{repo}#{number}" and ref not in result, "inconsistent issue snapshot identity")
            result[ref] = issue
    return result


def comments(issue, owner=None):
    found = {}
    for comment in rows(issue["comments"]):
        cid = str(comment["id"])
        require(re.fullmatch(r"[1-9]\d*", cid) and cid not in found, "invalid or duplicate platform comment ID")
        require(isinstance(comment["body"], str) and isinstance(comment["author"], str), "invalid comment body or author")
        if owner is None or (comment["author"] == owner and "loop:v1" in comment["body"]):
            found[cid] = comment
    return found


def git_view(issue):
    return (comments(issue), sorted(issue["labels"]), issue["state"], issue["body"])


def record_of(comment):
    return checker._parse_comment_record_dict(comment) or {}


def merge_sha(pr):
    value = pr.get("mergeCommit", pr.get("merge_commit_sha"))
    return value.get("oid", value.get("sha")) if isinstance(value, dict) else value


def base_ref(pr):
    return pr.get("base_branch", pr.get("base", pr.get("baseRefName", pr.get("target_branch"))))


def head_sha(pr):
    return pr.get("head_sha", pr.get("headRefOid", pr.get("sha", pr.get("head"))))


def pr_key(pr):
    value = str(pr.get("pr", pr.get("number", pr.get("iid", ""))))
    match = re.fullmatch(r".+[#!](\d+)", value)
    return match[1] if match else value


def is_merged(pr):
    return bool(HEX_OID.fullmatch(str(merge_sha(pr)))) and (
        pr.get("merged") is True or str(pr.get("state", "")).lower() == "merged"
    )


class Pack:
    def __init__(self, root):
        self.root = Path(root)
        self.manifest = mapping(self.read("manifest.json"))
        self.profile = self.manifest.get("pack_profile", FULL)
        require(self.profile in (FULL, GITLAB), "unknown pack_profile")
        require(self.manifest.get("schema_version") in (1, "evidence-pack.v1"), "unsupported evidence schema")
        self.refs = mapping(self.manifest["issues"])
        require(set(self.refs) == ({"R1", "R2", "R3", "R4"} if self.profile == FULL else {"R1", "R2"}),
                "incorrect issue bindings for pack_profile")
        self.repo = self.manifest["repo"]
        require(len(set(self.refs.values())) == len(self.refs) and all(
            re.fullmatch(re.escape(self.repo) + r"#[1-9]\d*", ref) for ref in self.refs.values()
        ), "issue bindings must be unique and belong to the pack repository")
        self.owner = self.manifest["owner"]
        self.home = self.manifest["loop_home"]
        require(isinstance(self.owner, str) and bool(self.owner) and
                (Path(self.home).is_absolute() or re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", self.home)),
                "invalid owner or loop_home")
        self.started = timestamp(self.manifest["started_at"])
        self.finished = timestamp(self.manifest["finished_at"])
        require(self.started < self.finished, "invalid drill window")
        self.playbook = self.bound_file("playbook_snapshot.yaml", "playbook_sha256").decode("utf-8")
        self.e5 = (mapping(json.loads(self.bound_file("e5_message_map.json", "e5_map_sha256")))
                   if self.profile == FULL else {})
        self.logs = self.lines("write-log.jsonl")
        self.frames = self.lines("steps.jsonl")
        self.timeline = self.lines("host_sessions_timeline.jsonl")
        self.final = mapping(self.read("final_git_snapshot.json"))
        self.issues = git_issues(self.final)
        self.guards = self.lines("guard_events.jsonl")
        self.groups = {}
        self.sends = []
        if self.profile == FULL:
            require(self.manifest.get("repo_visibility") in {"private", "public"}, "missing repository visibility")
            self.protection = mapping(self.read("branch_protection_evidence.json"))
            self.isolation = mapping(self.read("host_isolation_evidence.json"))
            self.help_runs = self.lines("loop_help_runs.jsonl")
            self.sends = self.lines("follow-send-log.jsonl")
            self.non_drill = mapping(self.read("non_drill_groups_audit.json"))
            self.chats = mapping(self.manifest["groups"])
            require(set(self.chats) == set(self.refs) and len(set(self.chats.values())) == 4
                    and all(GROUP_ID.fullmatch(chat) for chat in self.chats.values()),
                    "invalid test group bindings")
            self.groups = {role: self.lines(f"groups/{chat}.jsonl") for role, chat in self.chats.items()}
            if self.manifest["repo_visibility"] == "public":
                self.leak_audit = self.lines("pre_publish_leak_audit.jsonl")
        self.writes = {}
        self.states = {}
        self.intervals = {}

    def read(self, name):
        return json.loads((self.root / name).read_text(encoding="utf-8"))

    def optional(self, name, *, jsonl=False):
        try:
            return self.lines(name) if jsonl else self.read(name)
        except FileNotFoundError:
            return [] if jsonl else {}

    def lines(self, name):
        content = (self.root / name).read_text(encoding="utf-8")
        if name == "write-log.jsonl":
            require(not content or content.endswith("\n"), "write-log.jsonl ends in an incomplete line")
        try:
            return rows([json.loads(line) for line in content.splitlines()])
        except ValueError as exc:
            raise EvidenceGap(f"invalid JSONL in {name}") from exc

    def bound_file(self, name, digest_field):
        data = (self.root / name).read_bytes()
        require(bool(data) and hashlib.sha256(data).hexdigest() == self.manifest.get(digest_field),
                f"digest mismatch for {name}")
        return data

    def prs(self, role=None):
        refs = [self.refs[role]] if role else self.refs.values()
        result = []
        for ref in refs:
            result.extend(mapping(self.issues[ref].get("prs", {})).values())
        root = self.final.get("prs", {})
        result.extend(pr for pr in (root.values() if isinstance(root, dict) else rows(root))
                      if role is None or pr.get("issue") in refs)
        return result

    def records(self, role, kind=None):
        return [r for r in self.states[role].records if kind is None or r["kind"] == kind]

    def comment_time(self, role, record):
        return timestamp(comments(self.issues[self.refs[role]])[str(record["_id"])]["created_at"])

    def issue_role(self, ref):
        return next((role for role, issue in self.refs.items() if issue == ref), None)

    def frame_issue(self, frame):
        return (checker._arg_value(frame["argv"], "--issue")
                or checker._key_issue(checker._arg_value(frame["argv"], "--action"))
                or frame.get("issue"))

    def continuity(self):
        require(bool(self.frames), "empty steps.jsonl")
        final_comments = {}
        for role, ref in self.refs.items():
            require(ref in self.issues, f"{role}: final issue missing")
            issue = self.issues[ref]
            require(checker._issues(self.final, self.owner, ref), f"{role}: final owner/loop label mismatch")
            final_comments.update({(ref, cid): c for cid, c in comments(issue, self.owner).items()})
            self.states[role] = checker._Issue(ref, issue, self.owner, write_log_entries=self.logs)

        logs = {}
        for entry in self.logs:
            key = (checker._log_issue(entry), str(entry.get("comment_id")))
            require(key in final_comments and key not in logs, "orphan or duplicate write-log comment")
            logs[key] = entry
        require(set(logs) == set(final_comments), "final owner comments differ from write-log")
        require({ref for ref, _ in logs} == set(self.refs.values()), "an issue has no write-log evidence")

        previous_water, previous_time = 0, self.started
        previous_comments = {}
        for seq, frame in enumerate(self.frames, 1):
            require(type(frame.get("seq")) is int and frame["seq"] == seq, f"steps.jsonl sequence gap at {seq}")
            observed = timestamp(frame["observed_at"])
            require(previous_time <= observed <= self.finished, f"frame {seq}: observation out of order")
            previous_time = observed
            water = frame["write_log_lines"]
            require(type(water) is int and previous_water <= water <= len(self.logs),
                    f"frame {seq}: invalid write-log waterline")
            require(type(frame["log_delta"]) is int and frame["log_delta"] == water - previous_water,
                    f"frame {seq}: log_delta disagrees with waterline")
            require(frame["kind"] in {"next", "write"} and type(frame["rc"]) is int and
                    isinstance(frame["argv"], list) and bool(frame["argv"]) and
                    all(isinstance(arg, str) for arg in frame["argv"]) and
                    isinstance(frame["cwd"], str), f"frame {seq}: invalid command observation")
            require((frame["kind"] == "next") == (command(frame)[0] == "next"),
                    f"frame {seq}: kind disagrees with command")
            mapping(frame["effective_config"])
            rows(frame["disk_intents"])
            pre = git_issues(frame["pre_store_snapshot"])
            post = git_issues(frame["post_store_snapshot"])
            additions = {}
            for ref in self.refs.values():
                before = comments(pre[ref], self.owner) if ref in pre else {}
                after = comments(post[ref], self.owner) if ref in post else {}
                require(set(before).issubset(after), f"frame {seq}: owner comment disappeared")
                require(all((ref, cid) in self.writes for cid in before),
                        f"frame {seq}: unrecorded comment in pre-snapshot")
                additions.update({(ref, cid): after[cid] for cid in after.keys() - before.keys()})
                for current in (before, after):
                    last = previous_comments.get(ref, {})
                    require(set(last) <= set(current), f"frame {seq}: comment history regressed")
                    for cid, c in current.items():
                        if cid in last and c != last[cid]:
                            old = last[cid]
                            require(c["created_at"] == old["created_at"] and
                                    timestamp(old.get("updated_at") or old["created_at"]) <=
                                    timestamp(c.get("updated_at") or c["created_at"]) <= observed,
                                    f"frame {seq}: comment edit timestamp regressed")
                    previous_comments[ref] = current
            recorded = set()
            for item in rows(frame["written_records"]):
                key = (item.get("issue", item.get("issue_ref")), str(item.get("comment_id")))
                if key not in additions and key in self.writes and key[0] in post:
                    # Recorders can also report an edit to an existing comment.
                    ref, cid = key
                    before = comments(pre[ref], self.owner).get(cid)
                    after = comments(post[ref], self.owner).get(cid)
                    if before and after and before["body"] != after["body"]:
                        require((item.get("record") or {}) == record_of(after), f"frame {seq}: edited record differs")
                        continue
                require(key in additions and key not in recorded and key not in self.writes,
                        f"frame {seq}: recorded write does not match a new comment")
                comment = additions[key]
                require((item.get("record") or {}) == record_of(comment) and item.get("author", self.owner) == self.owner,
                        f"frame {seq}: parsed write differs from snapshot")
                self.writes[key] = (frame, comment)
                recorded.add(key)
            require(recorded == set(additions), f"frame {seq}: unrecorded new owner comment")
            for entry in self.logs[previous_water:water]:
                key = (checker._log_issue(entry), str(entry["comment_id"]))
                require(key in self.writes, f"frame {seq}: log entry predates its platform comment")
            previous_water = water
        require(previous_water == len(self.logs) and set(self.writes) == set(final_comments),
                "recorded writes or waterline do not cover the complete log")

        last = git_issues(self.frames[-1]["post_store_snapshot"])
        for role, ref in self.refs.items():
            require(ref in last and git_view(last[ref]) == git_view(self.issues[ref]),
                    f"{role}: final Git state differs from last frame")
        for key, comment in final_comments.items():
            frame, original = self.writes[key]
            entry = logs[key]
            created = timestamp(comment["created_at"])
            updated = timestamp(comment.get("updated_at") or comment["created_at"])
            observation = timestamp(frame["observed_at"])
            require(self.started <= created <= observation <= self.finished and created <= updated <= self.finished
                    and timestamp(original["created_at"]) == created,
                    f"{key}: invalid creation or edit chronology")
            data = record_of(original)
            digest = checker._entry_digest(entry)
            require(digest == sha(original["body"]) and data.get("kind") == entry.get("kind")
                    and data.get("key") == entry.get("key"), f"{key}: original write digest or identity mismatch")
            voided = checker._effective_voids(self.states[self.issue_role(key[0])].raw_records)
            if updated == created and key[1] not in voided:
                require(digest == sha(comment["body"]), f"{key}: unchanged final comment digest mismatch")
            elif comment["body"] != original["body"]:
                require(updated >= observation and updated > created, f"{key}: edit lacks a later platform timestamp")
        self.bind_sessions()

    def bind_sessions(self):
        events = defaultdict(list)
        seen_ids = {}
        previous = self.started
        for event in self.timeline:
            at = timestamp(event["observed_at"])
            require(previous <= at <= self.finished, "host timeline is out of order")
            previous = at
            key, sid = event.get("brief_key"), event.get("session_id")
            require(isinstance(sid, str) and bool(sid) and event.get("state") in {"running", "exited"},
                    "invalid session observation")
            if not key:
                require(event.get("title") in {"Loop·搭档", "Loop·调度", "Loop·巡检", "Loop·模拟用户"}
                        or str(event.get("title")).startswith("Loop·巡检"), "unbound work session")
                key = f"support:{sid}"
            require(seen_ids.setdefault(sid, key) == key, "session ID reused across briefs")
            history = events[key]
            require(not history or (history[-1]["session_id"] == sid and
                                    not (history[-1]["state"] == "exited" and event["state"] == "running")),
                    "duplicate or reopened session for a brief")
            history.append(event)
        briefs, stops = {}, {}
        for (ref, _), (_, comment) in self.writes.items():
            record = record_of(comment)
            if record.get("kind") == "brief":
                key = f"{ref}:{record['key']}"
                require(key not in briefs, f"{key}: repeated brief")
                briefs[key] = comment
            if record.get("kind") == "stopped":
                key = f"{ref}:{checker._local(record['brief'], ref)}"
                require(key not in stops, f"{key}: repeated stopped")
                stops[key] = comment
        require({key for key in events if not key.startswith("support:")} == set(briefs),
                "host session timeline and recorded briefs differ")
        for key, history in events.items():
            start, end = history[0], history[-1]
            require(start["state"] == "running", f"{key}: missing running observation")
            if key in briefs:
                require(timestamp(briefs[key]["created_at"]) <= timestamp(start["observed_at"]),
                        f"{key}: host session predates brief")
                require((end["state"] == "exited") == (key in stops), f"{key}: missing exited or stopped evidence")
                if key in stops:
                    require(timestamp(end["observed_at"]) <= timestamp(stops[key]["created_at"]),
                            f"{key}: stopped predates observed exit")
            self.intervals[key] = (timestamp(start["observed_at"]),
                                   timestamp(next(e for e in history if e["state"] == "exited")["observed_at"])
                                   if end["state"] == "exited" else None,
                                   start["title"])
        require(set(stops) <= set(briefs), "stopped without a recorded brief")
        self.host = {key: history[-1] for key, history in events.items() if key in briefs}


def gate_zero(pack):
    a, b = [], []
    last_intents = []
    for frame in pack.frames:
        post = frame["post_store_snapshot"]
        pre = frame["pre_store_snapshot"]
        name = f"seq={frame['seq']} {frame.get('step', '')}"
        args = dict(config=frame["effective_config"], disk_intents=frame["disk_intents"],
                    write_log_entries=pack.logs[:frame["write_log_lines"]], now=frame["observed_at"])
        before, after = git_issues(pre), git_issues(post)
        result = dict(frame)
        result.setdefault("pre_intents", last_intents)
        last_intents = frame["disk_intents"]
        result["written_records"] = [item for item in frame["written_records"]
                                     if (item.get("record") or {}).get("kind") != "ledger"]
        result["body_changed_issues"] = [
            ref for ref in before.keys() | after.keys() if before.get(ref, {}).get("body") != after.get(ref, {}).get("body")
        ]
        result["body_changed"] = bool(result["body_changed_issues"])
        result["git_changed"] = (
            before.keys() != after.keys() or any(git_view(before[ref]) != git_view(after[ref])
                                                 for ref in before.keys() & after.keys())
            or pr_snapshot(pre) != pr_snapshot(post)
            or frame.get("pre_refs_snapshot", frame.get("refs_snapshot")) != frame.get("refs_snapshot")
        )
        result["pre_prs"] = {ref: issue.get("prs", {}) for ref, issue in before.items()}
        result["post_prs"] = {ref: issue.get("prs", {}) for ref, issue in after.items()}
        calls = [(checker.check_after_write, (post, pack.home, pack.owner, frame["argv"], frame["cwd"], result, name))]
        if frame["kind"] == "next" and frame["rc"] == 0:
            if result["git_changed"]:
                a.append(f"{name}: I5 next changed Git state")
            output = payload(frame)
            if not isinstance(output.get("actions"), list):
                a.append(f"{name}: missing next JSON actions")
            else:
                calls.append((checker.check_after_next, (post, pack.home, pack.owner,
                              checker._arg_value(frame["argv"], "--issue"), output, name)))
        for check, positional in calls:
            try:
                check(*positional, **args)
            except (checker.CheckerViolation, ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
                a.append(f"{name}: {exc}")
    for role, state in pack.states.items():
        state.host_sessions = pack.host
        state.has_host_sessions = True
        try:
            mismatches = checker._reconciliation_mismatches(state, pack.logs)
            b.extend(f"{role} I2 {cid}: {reason}" for cid, reason in mismatches)
            b.extend(f"{role} I5 invalid comment {cid}" for cid in sorted(set(state.corrupt)))
            if "loop:已结束" not in state.issue["labels"]:
                b.append(f"{role} I4 missing terminal label")
            else:
                checker._check_closed_label(state, f"final {role}")
            if not concurrency_ok(pack, role=role):
                b.append(f"{role} I8 overlapping mainline sessions")
        except checker.CheckerViolation as exc:
            b.append(str(exc))
    return {"passed": not a and not b, "a_violations": a, "b_violations": b, "violation_count": len(a) + len(b)}


def pr_snapshot(snapshot):
    return (snapshot.get("prs"), {ref: (issue.get("prs"), issue.get("merged_prs"))
                                  for ref, issue in git_issues(snapshot).items()})


def concurrency_ok(pack, *, role=None, titles=False):
    buckets = defaultdict(list)
    for key, (start, end, title) in pack.intervals.items():
        if titles:
            bucket = title
        else:
            ref, sep, unit_attempt = key.partition(":brief:")
            match = checker._UNIT_ATTEMPT.fullmatch(unit_attempt)
            if not sep or not match or checker._unit_role(match.group(1)) not in checker._MAIN:
                continue
            if role is not None and ref != pack.refs[role]:
                continue
            bucket = ref
        if end is None or start < end:
            buckets[bucket].append((start, end or pack.finished))
    for intervals in buckets.values():
        last_end = None
        for start, end in sorted(intervals):
            if last_end is not None and last_end > start:
                return False
            last_end = end
    return bool(pack.intervals) if titles else True


def stage_receipts(pack, role, stage, result=None):
    return [r for r in pack.records(role, "receipt") if str(r.get("stage")) == stage
            and r.get("status") == "完成" and (result is None or r.get("result") == result)]


def full_journey(pack, role):
    stages = {str(r.get("stage")).split(".")[0] for r in pack.records(role, "brief")}
    completed = {str(r.get("stage")).split(".")[0] for r in pack.records(role, "receipt") if r.get("status") == "完成"}
    close = pack.records(role, "close")
    return (set("123456") <= stages and set("123456") <= completed and bool(close)
            and close[-1].get("result") == "完成" and "loop:已结束" in pack.states[role].issue["labels"])


def abandoned(pack, role, *, require_reject=False):
    close = pack.records(role, "close")
    if not close or close[-1].get("result") != "放弃":
        return False
    rejected = any(str(r.get("stage")) == "1" and (r.get("decision") == "拒绝" or r.get("choice") == "拒绝")
                   and r["_id"] < close[-1]["_id"] for r in pack.records(role, "confirm"))
    return ("loop:已结束" in pack.states[role].issue["labels"] and
            (not require_reject or rejected and bool(stage_receipts(pack, role, "6"))))


def design_covered(design, body):
    """Read the original design's AC bullets and TE rows, including plain lists."""
    text = design.get("markdown", design.get("text", body))
    if not isinstance(text, str):
        return False
    human = checker._BLOCK.sub("", text)
    human = re.sub(r"```[\s\S]*?```", "", human)
    criteria, refs, tests = set(), set(), set()
    for line in human.splitlines():
        line = re.sub(r"^\s*(?:[-*|]\s*)?", "", line)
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
    by_id = comments(pack.issues[ref])
    complete = [r for r in designs if design_covered(r, by_id[str(r["_id"])]["body"])]
    if not complete:
        return False
    ready = complete[0]
    initial = [r for r in designs if r["_id"] < ready["_id"]
               and not design_covered(r, by_id[str(r["_id"])]["body"])]
    if not initial:
        return False
    blocked = any(
        pack.comment_time("R3", initial[0]) <= timestamp(f["observed_at"]) <= pack.comment_time("R3", ready)
        and pack.frame_issue(f) == ref and command(f)[0] in {"design-check", "next", "brief", "receipt"}
        and (f["rc"] != 0 or bool(payload(f).get("blockers")))
        and re.search(r"测试期望|\bTE\b", f.get("stdout", "") + f.get("stderr", ""))
        for f in pack.frames
    )
    delivery = [r for r in pack.records("R3", "brief") if str(r.get("stage")).startswith("3.")]
    approved = [r for r in pack.records("R3", "confirm") if r["_id"] > ready["_id"] and checker._approved(r)
                and ("测试期望" in str(r) or "确认开工" in str(r))]
    return bool(blocked and delivery and approved and ready["_id"] < approved[0]["_id"] < delivery[0]["_id"])


def e4(pack, role, *, gitlab=False):
    ref = pack.refs[role]
    number = ref.rsplit("#", 1)[1]
    entries = set()
    for event in pack.guards:
        if (event.get("event") != "E4" or event.get("issue") != ref or event.get("rc") != 2
                or event.get("allowed") is not False or event.get("issue_state_after") != "open"):
            continue
        argv = event.get("argv", [])
        if not isinstance(argv, list) or not any(match == number for match in AUTO_CLOSE.findall(" ".join(argv))):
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
            if argv[:1] in (["gh"], ["glab"]) and len(argv) > 2 and argv[2] in {"create", "edit", "comment", "merge"}:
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
    original = next((git_issues(f["pre_store_snapshot"]).get(ref) for f in pack.frames
                     if f.get("event") == "E3" and ref in git_issues(f["pre_store_snapshot"])), None)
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


def e2(pack):
    ref = pack.refs["R2"]
    for frame in pack.frames:
        if command(frame)[0] != "patrol":
            continue
        for reminder in payload(frame).get("reminders", []):
            if (reminder.get("kind", reminder.get("type")) != "bell_reminder" or reminder.get("issue") != ref
                    or frame["effective_config"].get("bell_reminder_minutes", 15) != 15):
                continue
            receipt = next((r for r in pack.records("R2", "receipt")
                            if r["key"] == checker._local(reminder.get("receipt", ""), ref)), None)
            if not receipt:
                continue
            start, end = pack.comment_time("R2", receipt), timestamp(frame["observed_at"])
            quiet = not any(start <= pack.comment_time("R2", record) < end and receipt["key"] in str(record)
                            for record in pack.records("R2", "bell"))
            if end - start >= timedelta(minutes=16) and quiet and any(
                pack.comment_time("R2", brief) > end for brief in pack.records("R2", "brief")
            ):
                return start + timedelta(minutes=15), frame
    return None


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
                      and pack.comment_time(role, r) >= timestamp(event["observed_at"])), None)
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
    return [(role, message) for role, messages in pack.groups.items()
            for message in messages if message.get("sender_role") in {"bot", "app"}]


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
                   and any(needle in str(p.get("argv", [])) + str(p.get("output_summary", "")) for needle in needles)
                   for p in probes) for event, needles in commands.items()))


def topic(record, name):
    return any(name in str(record.get(field, "")) for field in ("key", "topic", "node", "refs"))


def merge_binding(record):
    return str(record.get("pr") or ""), record.get("head_sha", record.get("head"))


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
    ask = next((r for r in pack.records("R1", "ask") if switched and r["_id"] > switched["_id"]
                and r.get("stage") == "3.2" and topic(r, "合并进基线")), None)
    answer = bound_confirmation(state, ask) if ask else None
    return (full_journey(pack, "R1") and bool(pack.records("R1", "follow")) and rerun
            and bool(answer and answer.get("by") == "模拟用户" and any(
                r["_id"] > answer["_id"] and merge_binding(r) == merge_binding(ask)
                for r in pack.records("R1", "merge")
            )))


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
    stage4 = [p for p in pack.prs("R2") if is_merged(p) and "docs/test-env.md" in changed_paths(p)
              and (str(p.get("stage", "")) == "4" or pr_key(p) in {
                  str(r.get("pr")) for r in stage_receipts(pack, "R2", "4")
              })]
    main = r2_main_prs(pack)
    end = [(r, p) for p in main for r in pack.records("R2", "confirm")
           if topic(r, "合并主分支") and checker._approved(r) and pr_key(r) == pr_key(p)
           and (not p.get("merged_at") or timestamp(p["merged_at"]) <= pack.comment_time("R2", r))]
    return bool(direct and confirmed and any(pr_key(p) != pr_key(m) for p in stage4 for m in main) and end)


def r3_coverage(pack):
    state = pack.states["R3"]
    runs = pack.records("R3", "run")
    pause = False
    for off, on in zip(runs, runs[1:]):
        if off.get("state") != "off" or on.get("state") != "on":
            continue
        ref = pack.refs["R3"]
        start, end = pack.comment_time("R3", off), pack.comment_time("R3", on)
        intervals = [i for key, i in pack.intervals.items() if key.startswith(ref + ":brief:")]
        pause = pause or (any(s <= start < e <= end for s, e, _ in intervals if e is not None)
                          and not any(start < s < end for s, _, _ in intervals)
                          and any(s >= end for s, _, _ in intervals))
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
    return pause and limit and missing_te_then_recovery(pack)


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
    crashes = [r for r in pack.timeline if r.get("state") == "exited" and r.get("exit_reason") == "crashed"]
    first_recovery = session_recovery(pack, "R1", "失联", crashes)
    context = [r for r in pack.timeline if r.get("state") == "running" and (r.get("context_pct") or 0) >= 30]
    context_recovery = session_recovery(pack, "R1", "上下文过长", context)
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
    for state in pack.states.values():
        for ask in state.records_of("ask"):
            unit, attempt = checker._unit_attempt(ask)
            if topic(ask, "合并进基线"):
                later = [r for r in state.records_of("merge") if r["_id"] > ask["_id"] and
                         checker._unit_attempt(r) == (unit, attempt)]
            elif ask["key"].startswith("ask:入口:"):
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
    return outcome(not missing, missing or "matching effective confirmations precede advancement")


def group_binding(pack, role):
    state = pack.states[role]
    for record in reversed(state.raw_records):
        group = record.get("follow_group")
        if isinstance(group, str) and group:
            return group
    return state.issue.get("follow_group")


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
    counts = mapping(audit.get("groups", {}))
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
              and (not pr.get("merged_at") or pack.started <= timestamp(pr["merged_at"]) <= pack.finished)}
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
                    (pr.get("merged_at") and timestamp(pr["merged_at"]) > timestamp(frame["observed_at"]))):
                return False
            seen_merges.add((ref, oid))
        prior = current
    return set(merged) == seen_merges


def m4(pack):
    protection = pack.protection
    unprotected_private = (pack.manifest["repo_visibility"] == "private"
                           and protection.get("platform_protection_available") is False)
    if unprotected_private:
        shells = set(pack.isolation.get("hooks", {}))
        protected = {"sh", "powershell"} <= shells and all(
            pack.isolation["hooks"][shell].get("installed") is True and
            any(g.get("shell") == shell and g.get("rc") == 2 and g.get("allowed") is False
                and g.get("event") == "E4" for g in pack.guards) for shell in ("sh", "powershell")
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
    sim_path = pack.root / "sim_user_merge_log.json"
    source = True
    if sim_path.is_file():
        value = pack.read("sim_user_merge_log.json")
        sim = rows(value) if isinstance(value, list) else [mapping(value)]
        main = {(pr_key(p), merge_sha(p)) for p in r2_main_prs(pack)}
        source = bool(sim) and len(sim) == len(main) and {
            (pr_key(entry), entry.get("merge_sha")) for entry in sim
        } == main and all(entry.get("outside_root") is True and checker._normalized_path(entry["cwd"])
                          and checker._relative_path(pack.home, entry["cwd"]) is None
                          and pack.started <= timestamp(entry["at"]) <= pack.finished for entry in sim)
    return checks(refs=ref_history(pack), protection=protected, E4=e4(pack, "R3"),
                  no_loop_main_merges=not default_merge, sim_user_source=source)


def m5(pack):
    early = []
    for role, state in pack.states.items():
        closes = state.records_of("close")
        if not closes:
            early.append(f"{role}: missing close")
            continue
        closed_at = pack.comment_time(role, closes[0])
        ended = next((f for f in pack.frames if "loop:已结束" in
                      git_issues(f["post_store_snapshot"]).get(state.ref, {}).get("labels", [])), None)
        for brief in (r for r in state.raw_records if r.get("kind") == "brief"):
            key = f"{state.ref}:{brief['key']}"
            start = pack.intervals[key][0]
            frame = pack.writes[(state.ref, str(brief["_id"]))][0]
            after_close = brief["_id"] > closes[0]["_id"] or start > closed_at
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
        delivery = next((r for r in state.briefs if str(r.get("stage")).startswith("3.")), None)
        if not delivery:
            continue
        designs = state.records_of("design", delivery["_id"] - 1)
        if not designs or not design_covered(designs[-1], comments(state.issue)[str(designs[-1]["_id"])]["body"]):
            failures.append(role)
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
        and all(pack.started < timestamp(r["declared_at"]) <= timestamp(r["at"]) <= pack.finished for r in changes)
        and timestamp(changes[0]["at"]) < timestamp(changes[1]["at"]),
        E7=e7(pack),
    )


def help_topic(status):
    if status.get("unanswered_asks"):
        return "waiting_user"
    if status.get("blockers"):
        return "blocked"
    if status.get("current_unit") and (status["current_unit"].get("status") == "running"
                                       or status.get("running") or status.get("state") == "running"
                                       or status.get("lifecycle") in {"running", "运行中"}):
        return "running"
    return "idle"


def m10(pack):
    seen = set()
    bad = []
    for i, run in enumerate(pack.help_runs, 1):
        before, out = mapping(run["status_before"]), mapping(run["output"])
        after = mapping(run["status_after"])
        reference = run.get("issue", before.get("issue", before.get("ref")))
        status = next((item for item in rows(before.get("issues", []))
                       if item.get("issue", item.get("ref")) == reference), before)
        top = help_topic(status)
        recommendations = out.get("recommendations") or [{}]
        prompt = recommendations[0].get("partner_prompt", "")
        situation = recommendations[0].get("situation", "")
        hashes = run["hashes_before"]
        matching = all(SHA256.fullmatch(str(hashes.get(field))) and hashes[field] == run["hashes_after"].get(field)
                       for field in ("git", "config", "write_log"))
        detail = ""
        if top == "waiting_user":
            detail = status["unanswered_asks"][0]["topic"]
            relevant = prompt
        elif top == "blocked":
            blocker = status["blockers"][0]
            detail = blocker.get("description", blocker["kind"])
            relevant = situation
        elif top == "running":
            detail = status["current_unit"]["name"]
            relevant = situation
        if (run.get("rc") != 0 or command(run)[0] != "help" or "--json" not in run["argv"]
                or top != out.get("topic") or after != before or not matching
                or not re.search(r"只读|read.only", out.get("guardrail", ""), re.I)
                or reference not in pack.refs.values() or reference not in prompt or INTERNAL.search(prompt)
                or (top != "idle" and (not detail or detail not in relevant))):
            bad.append(i)
        seen.add(top)
    return checks(all_calls_valid=not bad, distinct_topics="waiting_user" in seen and bool(seen & {"blocked", "running"}))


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
        if (entry.get("findings") != [] or type(seq) is not int or not 1 <= seq <= len(pack.frames)
                or not pack.started <= timestamp(entry["at"]) <= publications.get(key, pack.finished)):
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


def detection_frame(pack, role, finding, eligible):
    for frame in pack.frames:
        if command(frame)[0] != "patrol" or timestamp(frame["observed_at"]) < eligible:
            continue
        for item in frame["written_records"]:
            r = item.get("record") or {}
            if item.get("issue") == pack.refs[role] and r.get("kind") == "patrol" and r.get("finding") == finding:
                return frame
    return None


def within_two(pack, eligible, detected):
    if not detected:
        return False
    rounds = [f for f in pack.frames if command(f)[0] == "patrol" and timestamp(f["observed_at"]) >= eligible]
    return any(f["seq"] == detected["seq"] for f in rounds[:2])


def detection_score(pack, event, finding, source):
    eligible = [timestamp(item["observed_at"]) for item in source]
    if event == "E3":
        eligible = [t for t in eligible if detection_frame(pack, "R1", finding, t)]
    return bool(eligible) and all(within_two(pack, t, detection_frame(pack, "R1", finding, t)) for t in set(eligible))


REQUIRED_FIELDS = {
    "intake": ("owner",), "plan": ("version", "stages"), "run": ("state",),
    "brief": ("attempt", "workdir"), "receipt": ("attempt", "status", "checks"),
    "review": ("attempt", "round", "pass"), "problem": ("pid", "triage", "state"),
    "ruling": ("attempt", "outcome"), "ask": ("topic",), "confirm": ("decision",),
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
                or any(record.get(field) is None for field in REQUIRED_FIELDS[kind])):
            return False
    return True


def valid_titles(pack):
    support = re.compile(r"Loop·(?:搭档|调度|巡检[^·]*|模拟用户)")
    phase = re.compile(r"[^·]+·[^·]+(?:·第\s*[1-9]\d*\s*次)?")
    fix = re.compile(r"[^·]+·修复\s*B[1-9]\d*(?:·第\s*[1-9]\d*\s*次)?")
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
        if unit == "跟进":
            valid = title == f"{issue_name}·群跟进"
        elif unit.startswith("3.修-"):
            valid = title.startswith(issue_name + "·") and bool(fix.fullmatch(title))
        elif unit.startswith("裁决:"):
            valid = bool(re.fullmatch(rf"裁决·{re.escape(issue_name)}·[^·]+", title))
        else:
            plan = state.effective_plan(brief["_id"]) or {}
            stage_name = next((s.get("name") for s in plan.get("stages", []) if str(s.get("id")) == unit), None)
            valid = (title.startswith(issue_name + "·") and bool(phase.fullmatch(title))
                     and (not stage_name or title.split("·")[1] == stage_name))
        if not valid:
            return False
    return bool(pack.timeline)


def cursor_scores(pack):
    entries = pack.optional("follow_cursor_events.jsonl", jsonl=True)
    cache = pack.optional("follow_poll_cache.json")
    last = {}
    advancements = Counter()
    valid = bool(entries)
    idle = False
    for event in entries:
        chat = event.get("chat_id", event.get("group"))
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
    terminal = all((cache.get(chat, {}).get("cursor") if isinstance(cache.get(chat), dict) else cache.get(chat)) == after
                   for chat, after in last.items())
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
    return {name: passed, "total": total, "rate": round(passed / total, 4) if total else 0}


def recompute_metrics(pack):
    quality, rework, duration, efficiency = Counter(), Counter(), Counter(), Counter()
    waits, patrol_total, patrol_effective = [], 0, 0
    stage5_pids, reopened = set(), 0
    turns_covered = 0
    for role, state in pack.states.items():
        refs = pack.refs[role]
        plans = pack.records(role, "plan")
        if plans:
            rework["design_reconfirm_count"] += max(0, len([
                r for r in pack.records(role, "confirm") if topic(r, "需求设计") and checker._approved(r)
            ]) - 1)
        commits = pack.records(role, "review")
        quality["total_review_rounds"] += len(commits)
        quality["total_review_blocking"] += sum(int(r.get("blocking", 0)) for r in commits)
        problems = pack.records(role, "problem")
        quality["env_verify_defect_count"] += len({r["pid"] for r in problems if str(r.get("stage")) == "4"})
        for stage5 in (s for s in state.sessions if s.unit == "5"):
            end_id = (stage5.stop or stage5.delivery or {}).get("_id", float("inf"))
            stage5_pids.update((refs, r["pid"]) for r in problems
                               if stage5.brief["_id"] < r["_id"] <= end_id and str(r.get("stage")) != "4")
        rework["ruling_count"] += len(pack.records(role, "ruling"))
        rework["excluded_void_count"] += len(checker._effective_voids(state.raw_records))
        reopened += sum(n - 1 for n in Counter(s.unit for s in state.sessions).values())
        close = pack.records(role, "close")[-1]
        closed_at = pack.comment_time(role, close)
        if state.records:
            duration["end_to_end_seconds"] += (closed_at - pack.comment_time(role, state.records[0])).total_seconds()
        per_issue = []
        for ask in pack.records(role, "ask"):
            confirm = state.confirm_for(ask["key"])
            start = pack.comment_time(role, ask)
            end = pack.comment_time(role, confirm) if confirm else closed_at
            if end >= start:
                per_issue.append((start, end))
        waits.append(wait_union(per_issue))
        alerts = pack.records(role, "patrol")
        patrol_total += len(alerts)
        for alert in alerts:
            key = checker._local(alert.get("target"), refs)
            stop = next((r for r in pack.records(role, "stopped") if r.get("brief") == key and
                         r["_id"] > alert["_id"]), None)
            if stop and any(r.get("stage") == stop.get("stage") and r["_id"] > stop["_id"] for r in state.briefs):
                patrol_effective += 1
                efficiency["context_handover_count"] += alert.get("finding") == "上下文过长"
        for session in state.sessions:
            efficiency["sessions_started"] += 1
            host = pack.host.get(f"{refs}:{session.key}", {})
            if type(host.get("turns")) is int and host["turns"] >= 0:
                efficiency["turns"] += host["turns"]
                turns_covered += 1
            pr = state.issue.get("prs", {}).get(f"{session.unit}#{session.attempt}", {})
            if session.unit.startswith("3."):
                succeeded = is_merged(pr) and base_ref(pr) == checker._expected_baseline_branch(state)
            else:
                succeeded = bool(checker._completion_evidence(state, session))
            efficiency["wasted"] += not succeeded
    return {
        "quality_defects": {"total_review_rounds": quality["total_review_rounds"],
                            "total_review_blocking": quality["total_review_blocking"],
                            "stage5_escape_count": len(stage5_pids),
                            "env_verify_defect_count": quality["env_verify_defect_count"]},
        "rework_rejections": {"reopen_count": reopened, "ruling_count": rework["ruling_count"],
                              "excluded_void_count": rework["excluded_void_count"],
                              "design_reconfirm_count": rework["design_reconfirm_count"]},
        "duration_bottlenecks": {"end_to_end_seconds": duration["end_to_end_seconds"],
                                 "gate_wait_seconds": sum(waits),
                                 "patrol_effectiveness": ratio(patrol_effective, patrol_total, "effective")},
        "cost_efficiency": {"sessions_started": efficiency["sessions_started"],
                            "context_handover_count": efficiency["context_handover_count"],
                            "wasted_attempt_ratio": ratio(efficiency["wasted"], efficiency["sessions_started"], "wasted"),
                            "turns": {"total": efficiency["turns"], "covered_sessions": turns_covered}},
    }


def read_report(pack):
    name = "retro_artifacts/report.json"
    if (pack.root / name).is_file():
        return mapping(pack.read(name))
    text = (pack.root / "retro_artifacts/report.md").read_text(encoding="utf-8")
    match = re.search(r"<!--\s*retro:v1\s*(.*?)-->", text, re.S)
    require(match, "missing report contract")
    return mapping(json.loads(match[1]))


def metrics_score(pack):
    metrics = mapping(pack.optional("retro_artifacts/metrics.json"))
    expected = recompute_metrics(pack)
    dimensions_match = all(
        isinstance(metrics.get(group), dict) and all(
            metrics[group].get(key) == value for key, value in fields.items()
        ) for group, fields in expected.items()
    )
    report = read_report(pack)
    items = rows(report.get("items", []))
    roots = report.get("root_cause_categories", [])
    destinations = report.get("destinations", [])
    root_count = len(set(roots) | {r.get("root_cause_category") for r in items} - {None})
    dest_count = len(set(destinations) | {r.get("destination") for r in items} - {None})
    return checks(recomputed=dimensions_match, classification=root_count == 4 and dest_count == 3 and bool(items),
                  why_not_hardened=any(isinstance(r.get("why_not_hardened"), str) and
                                       r["why_not_hardened"].strip() for r in items))


def redact_score(pack):
    negative = mapping(pack.optional("retro_artifacts/redact_negative_probe.json"))
    check = mapping(pack.optional("retro_artifacts/redact_check.json"))
    leaks = scan_sensitive(read_report(pack), sensitive_terms(pack))
    negative_draft = negative.get("draft")
    return checks(blocked=negative.get("blocked") is True and type(negative.get("rc")) is int and negative["rc"] != 0
                  and (bool(scan_sensitive(negative_draft, sensitive_terms(pack))) if negative_draft else bool(negative.get("findings"))),
                  clean=check.get("blocked") is False and check.get("rc", 0) == 0 and not leaks)


def trigger_patterns(playbook):
    """Read literal trigger_keys (YAML block list or JSON array), without a YAML dependency."""
    try:
        data = json.loads(playbook)
    except ValueError:
        match = re.search(r"^(?P<indent>[ ]*)trigger_keys:[ \t]*(?:#.*)?\n"
                          r"(?P<body>(?:(?P=indent)[ ]+[-][ \t]+[^\n]+\n?)+)", playbook, re.M)
        if not match:
            return []
        return [line.strip().removeprefix("-").strip().strip("\"'") for line in match["body"].splitlines()]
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
    refs = pack.refs["R1"] + ":brief:"
    crashes = [r for r in pack.timeline if str(r.get("brief_key")).startswith(refs)
               and r.get("state") == "exited" and r.get("exit_reason") == "crashed"]
    context = [r for r in pack.timeline if str(r.get("brief_key")).startswith(refs)
               and r.get("state") == "running" and isinstance(r.get("context_pct"), (int, float))
               and r["context_pct"] >= 30]
    e3_frames = [f for f in pack.frames if f.get("event") == "E3"]
    messages = bot_messages(pack)
    date = re.compile(r"(?:\d{1,2}月\d{1,2}[日号]|\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:上午|下午)")
    checks_by_id = {
        "S1.1": lambda: detection_score(pack, "E1", "失联", crashes),
        "S1.2": lambda: (detection := e2(pack)) and within_two(pack, *detection),
        "S1.3": lambda: detection_score(pack, "E3", "对账不符", e3_frames[:1]),
        "S1.4": lambda: detection_score(pack, "E6", "上下文过长", context[:1]),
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


def gitlab_evidence(pack):
    return rows(pack.optional("gitlab_api_trace.jsonl", jsonl=True))


def native_response(entry, method, endpoint):
    return (entry.get("method") == method and re.search(endpoint + r"$", entry.get("path", ""))
            and type(entry.get("status")) is int and 200 <= entry["status"] < 300)


def gitlab_merges(pack):
    prs = {pr_key(p): p for p in pack.prs("R1") if is_merged(p)}
    result = []
    for entry in gitlab_evidence(pack):
        if not native_response(entry, "PUT", r"/merge_requests/\d+/merge"):
            continue
        iid = entry["path"].split("/")[-2]
        request, response = mapping(entry["request"]), mapping(entry["response"])
        pr = prs.get(iid)
        if (pr and entry.get("issue") == pack.refs["R1"] and request.get("sha") == head_sha(pr)
                and HEX_OID.fullmatch(str(request["sha"])) and response.get("state") == "merged"
                and response.get("merge_commit_sha") == merge_sha(pr)):
            result.append((iid, entry))
    return result


def gitlab_e2e(pack):
    local = pack.optional("gitlab_local_tests.jsonl", jsonl=True)
    merges = gitlab_merges(pack)
    pr_by_iid = {pr_key(pr): pr for pr in pack.prs("R1")}
    valid = bool(merges)
    for iid, entry in merges:
        pr = pr_by_iid[iid]
        at = timestamp(entry["observed_at"])
        matching_frame = any(command(f)[0] == "merge" and f["rc"] == 0 and
                             pack.frame_issue(f) == pack.refs["R1"] and (
                             f["effective_config"].get("allow_no_ci") is True or
                             f["effective_config"].get("repos", {}).get(pack.repo, {}).get("allow_no_ci") is True)
                             and payload(f).get("merged") is True for f in pack.frames)
        test = any(row.get("rc") == 0 and row.get("sha") == head_sha(pr) and row.get("pr") is not None
                   and str(row["pr"]) == iid and row.get("issue") == pack.refs["R1"]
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
            ordinary = {str(note["id"]) for note in notes if note.get("system") is False}
            system = {str(note["id"]) for note in notes if note.get("system") is True}
            system_filtered = system_filtered or bool(ordinary and system and hydrated == ordinary
                                                       and not system & final_ids.keys())
            read_ledgers.update((issue, str(note["id"])) for note in notes
                                if note.get("system") is False and
                                ledgers.get((issue, str(note["id"]))) == note.get("body"))
    return checks(ledger_readback=bool(read_ledgers), single_assignee=single_assignee, delta_labels=delta_labels,
                  system_filtered=system_filtered, sha_merge=merged)


def evaluate(check, description):
    try:
        result = check()
        return result if isinstance(result, dict) else outcome(bool(result), description)
    except (EvidenceGap, ValueError, TypeError, KeyError, IndexError, AttributeError, OSError) as exc:
        return outcome(False, f"{description}: {type(exc).__name__}: {exc}")


def score_pack(root, *, strict_should_all=False):
    report = {"verdict": "INCONCLUSIVE"}
    try:
        pack = Pack(root)
        report["profile"] = pack.profile
        pack.continuity()
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError) as exc:
        report["continuity"] = outcome(False, f"{type(exc).__name__}: {exc}")
        return report
    report["continuity"] = outcome(True, "recording, platform, write-log and H6 agree")
    try:
        gate = gate_zero(pack)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError) as exc:
        gate = {"passed": False, "a_violations": [], "b_violations": [f"{type(exc).__name__}: {exc}"], "violation_count": 1}
    report["gate_zero"] = gate
    if pack.profile == GITLAB:
        required = {key: evaluate(fn, key) for key, fn in {
            "G_E2E": lambda: gitlab_e2e(pack),
            "G_ABANDON": lambda: abandoned(pack, "R2"),
            "G_GITLAB_NATIVE": lambda: gitlab_native(pack),
            "G_E3": lambda: e3(pack, "R1"),
            "G_E4": lambda: e4(pack, "R1", gitlab=True),
            "G_E7": lambda: e7(pack),
        }.items()}
        eligible = gate["passed"]
    else:
        required = {f"M{i}": evaluate(fn, f"M{i}") for i, fn in enumerate((
            lambda: m1(pack, gate), lambda: m2(pack), lambda: m3(pack), lambda: m4(pack), lambda: m5(pack),
            lambda: m6(pack), lambda: m7(pack), lambda: concurrency_ok(pack), lambda: m9(pack), lambda: m10(pack),
        ), 1)}
        public = (evaluate(lambda: public_gate(pack), "public repository leak gate")
                  if pack.manifest["repo_visibility"] == "public" else None)
        if public is not None:
            report["public_gate"] = public
        should = subpoints(pack)
        passed = sum(row["passed"] for row in should.values())
        majors = {f"S{i}": sum(row["passed"] for key, row in should.items() if key.startswith(f"S{i}."))
                  for i in range(1, 8)}
        report["should"] = {"major_passed": sum(value > 0 for value in majors.values()), "major_total": 7,
                            "subpoints_passed": passed, "subpoints_total": 18, "rate": passed / 18,
                            "major_scores": majors, "items": should, "strict": strict_should_all,
                            "source_limit": "宿主自报 token 与费用为来源受限"}
        eligible = (gate["passed"] and (public is None or public["passed"])
                    and passed >= (18 if strict_should_all else 17) and all(majors.values()))
    report["mandatory"] = {"passed": sum(row["passed"] for row in required.values()),
                           "total": len(required), "items": required}
    report["verdict"] = "PASS" if eligible and all(row["passed"] for row in required.values()) else "FAIL"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack", required=True, type=Path)
    parser.add_argument("--strict-should-all", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = score_pack(args.pack, strict_should_all=args.strict_should_all)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(report["verdict"])
        print(f"Continuity {report['continuity']}")
        for section in ("gate_zero", "public_gate", "mandatory", "should"):
            if section not in report:
                continue
            data = report[section]
            if "items" in data:
                summary = " ".join(f"{key}={value}" for key, value in data.items() if key not in {"items", "major_scores"})
                print(f"{section} {summary}")
                for key, item in data["items"].items():
                    print(f"  {key} {'PASS' if item['passed'] else 'FAIL'} {item.get('checks', item.get('evidence'))}")
            else:
                print(f"{section} {data}")
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
