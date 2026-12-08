"""Load independent replay evidence, reconcile its sources, and run Gate-0."""
from collections import defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import NamedTuple

import indep_checker as checker


FULL = "full_5_12"
GITLAB = "gitlab_diff_pack"
HEX_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
SHA256 = re.compile(r"[a-f0-9]{64}")
GROUP_ID = re.compile(r"oc_[0-9a-f]{16,}", re.I)


class EvidenceGap(ValueError):
    """Required evidence is missing, malformed, or inconsistent."""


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


def evaluate(check, description):
    result = check()
    return result if isinstance(result, dict) else outcome(bool(result), description)


def mapping(value):
    if not isinstance(value, dict):
        raise EvidenceGap("expected a JSON object")
    return value


def rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise EvidenceGap("expected a JSON object array")
    return value


def fields(value, *names):
    obj = mapping(value)
    require(all(name in obj for name in names), f"expected evidence fields: {', '.join(names)}")
    return obj


def decode_json(text, name):
    try:
        return json.loads(text)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise EvidenceGap(f"invalid JSON in {name}") from exc


def platform_time(value):
    return timestamp(value).replace(microsecond=0)


def payload(frame):
    return checker._parse_stdout_json(frame) or {}


def command(frame):
    name, args = checker._extract_subcmd(frame["argv"])
    return name, checker._cli_action_and_flags(args)[0]


def topic(record, name):
    return any(name in str(record.get(field, "")) for field in ("key", "topic", "node", "refs"))


def git_issues(snapshot):
    result = {}
    for repo, data in mapping(fields(snapshot, "repos")["repos"]).items():
        for number, issue in mapping(fields(data, "issues")["issues"]).items():
            fields(issue, "comments", "labels", "state", "body", "title")
            require(isinstance(issue["labels"], list) and all(isinstance(label, str) for label in issue["labels"])
                    and all(isinstance(issue[key], str) for key in ("body", "title")), "invalid platform issue body, title or labels")
            ref = issue.get("ref", f"{repo}#{number}")
            require(ref == f"{repo}#{number}" and ref not in result, "inconsistent issue snapshot identity")
            result[ref] = issue
    return result


def comments(issue, owner=None):
    found = {}
    for comment in rows(issue["comments"]):
        cid = str(fields(comment, "id", "body", "author", "created_at")["id"])
        require(re.fullmatch(r"[1-9]\d*", cid) and cid not in found, "invalid or duplicate platform comment ID")
        require(isinstance(comment["body"], str) and isinstance(comment["author"], str), "invalid comment body or author")
        if owner is None or (comment["author"] == owner and "loop:v1" in comment["body"]):
            found[cid] = comment
    return found


def logged_comments(issue, owner):
    return {cid: c for cid, c in comments(issue, owner).items() if record_of(c).get("kind") != "ledger"}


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
    value = str(pr.get("pr") or pr.get("number") or pr.get("iid") or "")
    match = re.fullmatch(r".*[#!](\d+)", value)
    return match[1] if match else value


def is_merged(pr):
    return bool(HEX_OID.fullmatch(str(merge_sha(pr)))) and (
        pr.get("merged") is True or str(pr.get("state", "")).lower() == "merged"
    )


def root_prs(snapshot):
    source = snapshot.get("prs", {})
    return [mapping(pr) for pr in source.values()] if isinstance(source, dict) else rows(source)


def matching_prs(snapshot, ref, unit):
    issue = git_issues(snapshot).get(ref, {})
    hydrated = mapping(issue.get("prs", {}))
    yield from (mapping(pr) for key, pr in hydrated.items() if key == unit or key.split("#")[0] == unit)
    yield from (pr for pr in root_prs(snapshot) if pr.get("issue") == ref and
                (pr.get("unit") is None or pr.get("unit") == unit))


class MergeEvent(NamedTuple):
    issue_ref: str
    unit: str
    pr: str
    head: str
    seq: int
    observed_at: datetime


class Pack:
    def __init__(self, root):
        self.root = Path(root)
        self.manifest = fields(self.read("manifest.json"), "issues", "repo", "owner", "loop_home", "started_at", "finished_at")
        self.profile = self.manifest.get("pack_profile", FULL)
        require(self.profile in (FULL, GITLAB), "unknown pack_profile")
        require(self.manifest.get("schema_version") in (1, "evidence-pack.v1"), "unsupported evidence schema")
        self.refs = mapping(self.manifest["issues"])
        require(set(self.refs) == ({"R1", "R2", "R3", "R4"} if self.profile == FULL else {"R1", "R2"}),
                "incorrect issue bindings for pack_profile")
        self.repo = self.manifest["repo"]
        require(isinstance(self.repo, str) and all(isinstance(ref, str) for ref in self.refs.values())
                and len(set(self.refs.values())) == len(self.refs) and all(
            re.fullmatch(re.escape(self.repo) + r"#[1-9]\d*", ref) for ref in self.refs.values()
        ), "issue bindings must be unique and belong to the pack repository")
        self.owner = self.manifest["owner"]
        self.home = self.manifest["loop_home"]
        require(isinstance(self.owner, str) and bool(self.owner) and
                isinstance(self.home, str) and (Path(self.home).is_absolute() or re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", self.home)),
                "invalid owner or loop_home")
        self.started = timestamp(self.manifest["started_at"])
        self.finished = timestamp(self.manifest["finished_at"])
        require(self.started < self.finished, "invalid drill window")
        self.playbook = self.bound_file("playbook_snapshot.yaml", "playbook_sha256")
        self.e5 = (mapping(decode_json(self.bound_file("e5_message_map.json", "e5_map_sha256"), "e5_message_map.json"))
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
            self.chats = mapping(self.manifest.get("groups"))
            require(set(self.chats) == set(self.refs) and all(isinstance(chat, str) and GROUP_ID.fullmatch(chat) for chat in self.chats.values())
                    and len(set(self.chats.values())) == 4,
                    "invalid test group bindings")
            self.groups = {role: self.lines(f"groups/{chat}.jsonl") for role, chat in self.chats.items()}
            if self.manifest["repo_visibility"] == "public":
                self.leak_audit = self.lines("pre_publish_leak_audit.jsonl")
        self.writes = {}
        self.states = {}
        self.intervals = {}

    def file_bytes(self, name, *, optional=False):
        try:
            return (self.root / name).read_bytes()
        except FileNotFoundError as exc:
            if optional:
                return None
            raise EvidenceGap(f"missing {name}") from exc
        except OSError as exc:
            raise EvidenceGap(f"cannot read {name}: {exc}") from exc

    def text(self, name, *, optional=False):
        data = self.file_bytes(name, optional=optional)
        try:
            return data.decode("utf-8") if data is not None else None
        except UnicodeError as exc:
            raise EvidenceGap(f"invalid UTF-8 in {name}") from exc

    def read(self, name):
        return decode_json(self.text(name), name)

    def optional(self, name, *, jsonl=False):
        if jsonl:
            return self.lines(name, optional=True)
        content = self.text(name, optional=True)
        return {} if content is None else decode_json(content, name)

    def lines(self, name, *, optional=False):
        content = self.text(name, optional=optional)
        if content is None:
            return []
        if name == "write-log.jsonl":
            require(not content or content.endswith("\n"), "write-log.jsonl ends in an incomplete line")
        return rows([decode_json(line, name) for line in content.splitlines()])

    def bound_file(self, name, digest_field):
        data = self.file_bytes(name)
        require(bool(data) and hashlib.sha256(data).hexdigest() == self.manifest.get(digest_field),
                f"digest mismatch for {name}")
        try:
            return data.decode("utf-8")
        except UnicodeError as exc:
            raise EvidenceGap(f"invalid UTF-8 in {name}") from exc

    def prs(self, role=None):
        refs = [self.refs[role]] if role else self.refs.values()
        result = []
        for ref in refs:
            result.extend(mapping(self.issues[ref].get("prs", {})).values())
        result.extend(pr for pr in root_prs(self.final) if role is None or pr.get("issue") in refs)
        return [mapping(pr) for pr in result]

    def records(self, role, kind=None):
        return [r for r in self.states[role].records if kind is None or r["kind"] == kind]

    def comment_time(self, role, record):
        return timestamp(comments(self.issues[self.refs[role]])[str(record["_id"])]["created_at"])

    def issue_role(self, ref):
        return next((role for role, issue in self.refs.items() if issue == ref), None)

    def frame_issue(self, frame):
        argv = frame["argv"]
        brief = checker._arg_value(argv, "--brief") or ""
        return (checker._arg_value(argv, "--issue") or checker._key_issue(checker._arg_value(argv, "--action"))
                or (brief.split(":", 1)[0] if checker._FQ.fullmatch(brief) and ":brief:" in brief else None)
                or frame.get("issue"))

    def write_frame(self, role, record):
        return self.writes[(self.refs[role], str(record["_id"]))][0]

    def design_body(self, role, record):
        issue = git_issues(self.write_frame(role, record)["post_store_snapshot"])[self.refs[role]]
        return issue["body"]

    def successful_merges(self):
        for frame in self.frames:
            if command(frame)[0] != "merge" or frame["rc"] != 0:
                continue
            output = payload(frame)
            if output.get("merged") is not True:
                continue
            ref = self.frame_issue(frame)
            fields(output, "unit", "pr", "head", "base_branch")
            unit, head, base = output["unit"], output["head"], output["base_branch"]
            pr = pr_key(output)
            require(ref in self.refs.values() and isinstance(unit, str) and bool(unit)
                    and re.fullmatch(r"[1-9]\d*", pr) and HEX_OID.fullmatch(str(head))
                    and isinstance(base, str) and bool(base), "invalid successful merge identity")
            pre, post = ([row for row in matching_prs(frame[key], ref, unit) if pr_key(row) == pr]
                         for key in ("pre_store_snapshot", "post_store_snapshot"))
            require(any(head_sha(row) == head for row in pre) and not any(is_merged(row) for row in pre)
                    and any(head_sha(row) == head and base_ref(row) == base and is_merged(row) for row in post),
                    f"frame {frame['seq']}: missing PR merge transition")
            yield MergeEvent(ref, unit.split("#")[0], pr, head, frame["seq"], timestamp(frame.get("observed_at")))

    def continuity(self):
        require(bool(self.frames), "empty steps.jsonl")
        final_comments = {}
        for role, ref in self.refs.items():
            require(ref in self.issues, f"{role}: final issue missing")
            issue = self.issues[ref]
            require(checker._issues(self.final, self.owner, ref), f"{role}: final owner/loop label mismatch")
            final_comments.update({(ref, cid): c for cid, c in logged_comments(issue, self.owner).items()})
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
        previous_logged = {}
        for seq, frame in enumerate(self.frames, 1):
            require(type(frame.get("seq")) is int and frame["seq"] == seq, f"steps.jsonl sequence gap at {seq}")
            observed = timestamp(frame.get("observed_at"))
            require(previous_time <= observed <= self.finished, f"frame {seq}: observation out of order")
            previous_time = observed
            fields(frame, "write_log_lines", "log_delta", "kind", "rc", "argv", "cwd", "effective_config",
                   "disk_intents", "pre_store_snapshot", "post_store_snapshot", "written_records", "refs_snapshot")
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
                before_logged = logged_comments(pre[ref], self.owner) if ref in pre else {}
                after_logged = logged_comments(post[ref], self.owner) if ref in post else {}
                require(all((ref, cid) in self.writes for cid in before_logged),
                        f"frame {seq}: unrecorded comment in pre-snapshot")
                require(previous_logged.get(ref, set()) <= before_logged.keys() <= after_logged.keys(),
                        f"frame {seq}: logged comment disappeared or changed kind")
                additions.update({(ref, cid): after_logged[cid] for cid in after_logged.keys() - before_logged.keys()})
                previous_logged[ref] = set(after_logged)
                for current in (before, after):
                    last = previous_comments.get(ref, {})
                    require(set(last) <= set(current), f"frame {seq}: comment history regressed")
                    for cid, c in current.items():
                        if cid in last and c != last[cid]:
                            old = last[cid]
                            updated = timestamp(c.get("updated_at") or c["created_at"])
                            require(c["created_at"] == old["created_at"] and
                                    timestamp(old.get("updated_at") or old["created_at"]) <= updated and
                                    platform_time(updated) <= platform_time(observed),
                                    f"frame {seq}: comment edit timestamp regressed")
                    previous_comments[ref] = current
            recorded = set()
            for item in rows(frame["written_records"]):
                if mapping(item.get("record") or {}).get("kind") == "ledger":
                    continue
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
                key = (checker._log_issue(entry), str(entry.get("comment_id")))
                require(key in self.writes, f"frame {seq}: log entry predates its platform comment")
            previous_water = water
        require(previous_water == len(self.logs) and set(self.writes) == set(final_comments),
                "recorded writes or waterline do not cover the complete log")

        last = git_issues(self.frames[-1]["post_store_snapshot"])
        for role, ref in self.refs.items():
            require(ref in last and git_view(last[ref]) == git_view(self.issues[ref])
                    and last[ref].get("prs", {}) == self.issues[ref].get("prs", {}),
                    f"{role}: final Git state differs from last frame")
        for key, comment in final_comments.items():
            frame, original = self.writes[key]
            entry = logs[key]
            created = timestamp(comment["created_at"])
            updated = timestamp(comment.get("updated_at") or comment["created_at"])
            observation = platform_time(frame["observed_at"])
            require(platform_time(self.started) <= platform_time(created) <= observation
                    and created <= updated and platform_time(updated) <= platform_time(self.finished)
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
                require(platform_time(updated) >= observation and updated > created,
                        f"{key}: edit lacks a later platform timestamp")
        self.bind_sessions()

    def bind_sessions(self):
        events = defaultdict(list)
        seen_ids = {}
        previous = self.started
        self.first_exits = {}
        for event in self.timeline:
            at = timestamp(event.get("observed_at"))
            require(previous <= at <= self.finished, "host timeline is out of order")
            previous = at
            key, sid = event.get("brief_key"), event.get("session_id")
            require(isinstance(sid, str) and bool(sid) and event.get("state") in {"running", "exited"},
                    "invalid session observation")
            require(isinstance(event.get("title"), str) and (key is None or isinstance(key, str)),
                    "invalid host session title or brief key")
            if event["state"] == "exited":
                self.first_exits.setdefault(sid, event)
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
                key = f"{ref}:{checker._local(record.get('brief'), ref)}"
                require(key not in stops, f"{key}: repeated stopped")
                stops[key] = comment
        require({key for key in events if not key.startswith("support:")} == set(briefs),
                "host session timeline and recorded briefs differ")
        for key, history in events.items():
            start, end = history[0], history[-1]
            require(start["state"] == "running", f"{key}: missing running observation")
            if key in briefs:
                require(platform_time(briefs[key]["created_at"]) <= platform_time(start["observed_at"]),
                        f"{key}: host session predates brief")
                require((end["state"] == "exited") == (key in stops), f"{key}: missing exited or stopped evidence")
                if key in stops:
                    require(platform_time(self.first_exits[start["session_id"]]["observed_at"]) <=
                            platform_time(stops[key]["created_at"]),
                            f"{key}: stopped predates observed exit")
            self.intervals[key] = (timestamp(start["observed_at"]),
                                   timestamp(self.first_exits[start["session_id"]]["observed_at"])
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
            except checker.CheckerViolation as exc:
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


def group_binding(pack, role):
    state = pack.states[role]
    follow = next((r for r in reversed(state.records_of("follow")) if r.get("action") in {"开始", "停"}), {})
    return follow.get("group") or (state.effective_plan() or {}).get("follow_group")
