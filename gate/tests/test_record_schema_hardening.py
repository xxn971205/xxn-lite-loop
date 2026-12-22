"""Tests for layered record core schema validation hardening (Issue #111 PR-1b-1)."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from xxn_lite_loop.action_recheck import collect_eval_inputs
from xxn_lite_loop.body_hash import issue_body_sha256
from xxn_lite_loop.engine import fold_issue, loop_next, loop_status
from xxn_lite_loop.paths import encode_repo_path, encode_unit_dir_segment
from xxn_lite_loop.reconcile import reconcile_issue
from xxn_lite_loop.schema import (
    COMMON_FIELDS,
    KIND_SCHEMAS,
    CorruptedRecord,
    parse_comment_record,
    validate_record_core_schema,
    validate_unit_brief_refs,
)
from xxn_lite_loop.write_log_reconcile import (
    content_digest,
    derive_write_log_inflight,
)

OWNER = "alice"
REPO = "team/api"
ISSUE_REF = "team/api#1"
TS = "2026-06-01T00:00:00Z"

MUTATION_MISSING = object()
MUTATION_VALUES: tuple[Any, ...] = (MUTATION_MISSING, None, 123, True, "", "invalid-str", [], {})


def make_unit_workdir(home: Path, number: int, unit_id: str, attempt: int) -> Path:
    """Build a Windows-safe workdir path using `encode_unit_dir_segment` (no `:` segments)."""
    return home / "work" / f"{encode_repo_path(REPO)}-{number}" / f"{encode_unit_dir_segment(unit_id)}-a{attempt}"


def make_mutation_base_records(home: Path, *, number: int = 1) -> list[tuple[str, dict[str, Any]]]:
    """Build a valid multi-record baseline covering all 18 non-ledger record kinds.

    Shared by both PR-1b-1 (hot/voided/reconcile) and PR-1b-2 (cold/adopt-log) mutation suites.
    """
    wd_31 = str(make_unit_workdir(home, number, "3.1", 1))
    wd_4 = str(make_unit_workdir(home, number, "4", 1))
    wd_r = str(make_unit_workdir(home, number, "裁决:3.1#1", 1))
    wd_f = str(make_unit_workdir(home, number, "跟进", 1))
    dh = issue_body_sha256("body")[:12]
    return [
        (
            "intake",
            {
                "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "",
                "refs": [], "at": TS, "owner": OWNER, "source": "用户", "repos": [REPO],
                "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            },
        ),
        (
            "design",
            {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "",
                "refs": [], "at": TS, "version": 1, "hash": dh, "design_hash": dh,
                "te_hash": dh, "origin": "issue", "missing": [],
            },
        ),
        (
            "plan",
            {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": TS, "version": 1, "tier": "定型", "review_limit": 2, "retro": False,
                "prod_verify": False, "follow_group": "g1", "follow_interval_minutes": 10, "redo": [],
                "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"},
                "stages": [
                    {"id": "3.1", "name": "交付1", "task": "实现1", "done_when": ["C1"]},
                    {"id": "4", "name": "验环", "task": "验证", "done_when": ["C1"]},
                ],
            },
        ),
        (
            "run",
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
        ),
        (
            "brief",
            {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": [], "at": TS, "title": "t", "session": "阶段", "workdir": wd_31,
                "done_when": ["C1"], "problems": [], "branch": f"loopwork/team+api-{number}-3.1",
            },
        ),
        (
            "claim",
            {
                "v": 1, "kind": "claim", "key": "claim:3.1#1:1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": TS, "brief": "brief:3.1#1", "mode": "worktree",
                "repo": REPO, "seq": 1,
            },
        ),
        (
            "review",
            {
                "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": TS, "round": 1, "pass": True, "blocking": 0,
            },
        ),
        (
            "receipt",
            {
                "v": 1, "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": TS, "status": "完成", "reason": "失败", "result": "通过",
                "after_confirm": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                "outputs": ["done"], "fixes": {}, "question": "q?", "options": ["A"], "late": False,
                "delivery_pr": {"pr": "team/api#10", "head": "a" * 40},
            },
        ),
        (
            "stopped",
            {
                "v": 1, "kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": TS, "brief": "brief:3.1#1", "reason": "已交回",
                "note": "n", "host_verified": False,
            },
        ),
        (
            "merge",
            {
                "v": 1, "kind": "merge", "key": "merge:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["receipt:3.1#1"], "at": TS, "unit": "3.1", "pr": "team/api#10", "reason": "CI 不过",
            },
        ),
        (
            "brief_4",
            {
                "v": 1, "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
                "refs": [], "at": TS, "title": "s4", "session": "阶段", "workdir": wd_4, "done_when": ["C1"],
            },
        ),
        (
            "problem",
            {
                "v": 1, "kind": "problem", "key": "problem:P1", "by": "阶段", "stage": "4", "attempt": 1,
                "refs": ["brief:4#1"], "at": TS, "pid": "P1", "triage": "修", "state": "待修",
                "baseline": f"loop/team-api-{number}", "repro": "steps",
            },
        ),
        (
            "receipt_4",
            {
                "v": 1, "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
                "refs": ["brief:4#1"], "at": TS, "status": "完成", "result": "有问题",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            },
        ),
        (
            "brief_ruling",
            {
                "v": 1, "kind": "brief", "key": "brief:裁决:3.1#1#1", "by": "调度", "stage": "裁决:3.1#1", "attempt": 1,
                "refs": [], "at": TS, "title": "rul", "session": "裁决", "workdir": wd_r, "done_when": ["交回裁决记录"],
            },
        ),
        (
            "ruling",
            {
                "v": 1, "kind": "ruling", "key": "ruling:裁决:3.1#1#1", "by": "裁决", "stage": "裁决:3.1#1", "attempt": 1,
                "refs": ["brief:裁决:3.1#1#1"], "at": TS, "outcome": "返工", "instructions": "retry",
                "triage": {"P1": "修"}, "recommendation": "返工", "late": False,
            },
        ),
        (
            "ask",
            {
                "v": 1, "kind": "ask", "key": "ask:入口:进入阶段交付:p1:r1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": [], "at": TS, "topic": "进入阶段交付", "options": ["同意", "拒绝"],
                "recommendation": "同意", "pr": "team/api#10", "head": "a" * 40,
            },
        ),
        (
            "confirm",
            {
                "v": 1, "kind": "confirm", "key": "confirm:ask:入口:进入阶段交付:p1:r1", "by": "用户", "stage": "3.1",
                "attempt": 1, "refs": ["ask:入口:进入阶段交付:p1:r1"], "at": TS, "decision": "同意", "choice": "同意",
                "answer": "ok", "pr": "team/api#10", "head": "a" * 40, "reset": False,
            },
        ),
        (
            "follow",
            {
                "v": 1, "kind": "follow", "key": "follow:1", "by": "搭档", "stage": "", "refs": [],
                "at": TS, "action": "开始", "group": "g1", "items": ["i1"], "cursor": "c1",
                "commitment": "c", "priority": "normal", "msg_id": "m1", "interval_minutes": 10,
            },
        ),
        (
            "brief_follow",
            {
                "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
                "refs": ["follow:1"], "at": TS, "title": "fol", "session": "跟进", "workdir": wd_f, "done_when": ["跟进"],
            },
        ),
        (
            "patrol",
            {
                "v": 1, "kind": "patrol", "key": "patrol:3.1#1:1", "by": "巡检", "stage": "3.1", "attempt": 1,
                "refs": ["brief:3.1#1"], "at": TS, "finding": "轮数过多", "target": "brief:3.1#1", "evidence": "ev",
            },
        ),
        (
            "bell",
            {
                "v": 1, "kind": "bell", "key": "bell:corrupt:team/api#1:1", "by": "调度", "stage": "",
                "refs": [], "at": TS, "to": "搭档", "for": "corrupt:team/api#1:1",
            },
        ),
        (
            "void",
            {
                "v": 1, "kind": "void", "key": "void:999", "by": "搭档", "stage": "",
                "refs": [], "at": TS, "comment": 999, "reason": "cleanup",
            },
        ),
        (
            "close",
            {
                "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "",
                "refs": [], "at": TS, "result": "暂停", "reason": "hold", "at_stage": "3.1",
            },
        ),
    ]


def iter_field_mutations(
    base_records: Sequence[tuple[str, dict[str, Any]]],
) -> Iterator[tuple[int, dict[str, Any], str]]:
    """Yield `(record_index, mutated_record, description)` across all 18 non-ledger kinds."""
    all_non_ledger_kinds = sorted(k for k in KIND_SCHEMAS if k != "ledger")
    target_indices: dict[str, int] = {}
    for idx, (label, _rec) in enumerate(base_records):
        if label in KIND_SCHEMAS:
            target_indices[label] = idx
    base_dicts = [rec for _, rec in base_records]

    for kind in all_non_ledger_kinds:
        idx = target_indices[kind]
        orig = base_dicts[idx]
        fields = sorted(COMMON_FIELDS | KIND_SCHEMAS[kind]["required"] | KIND_SCHEMAS[kind]["optional"])
        for fname in fields:
            for mv in MUTATION_VALUES:
                mrec = copy.deepcopy(orig)
                if mv is MUTATION_MISSING:
                    mrec.pop(fname, None)
                else:
                    mrec[fname] = copy.deepcopy(mv)
                yield idx, mrec, f"{kind}.{fname}={mv!r}"
        if kind == "plan":
            for subf in ("id", "name", "task", "done_when"):
                for mv in MUTATION_VALUES:
                    mrec = copy.deepcopy(orig)
                    if mv is MUTATION_MISSING:
                        mrec["stages"][0].pop(subf, None)
                    else:
                        mrec["stages"][0][subf] = copy.deepcopy(mv)
                    yield idx, mrec, f"plan.stages[0].{subf}={mv!r}"
        if kind == "receipt":
            for mv in MUTATION_VALUES:
                mrec = copy.deepcopy(orig)
                if mv is MUTATION_MISSING:
                    mrec["checks"][0].pop("id", None)
                else:
                    mrec["checks"][0]["id"] = copy.deepcopy(mv)
                yield idx, mrec, f"receipt.checks[0].id={mv!r}"


def make_issue_and_write_log(
    records_list: Sequence[dict[str, Any]],
    *,
    issue_ref: str = ISSUE_REF,
    repo: str = REPO,
    number: int = 1,
    owner: str = OWNER,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    comments: list[dict[str, Any]] = []
    wl_entries: list[dict[str, Any]] = []
    for i, rec in enumerate(records_list, start=1):
        body = f"**【Loop】测试**\n\n<!-- loop:v1\n{json.dumps(rec, ensure_ascii=False)}\n-->"
        comments.append({"id": i, "author": owner, "body": body, "url": f"u/{i}", "created_at": TS})
        wl_entries.append({
            "issue": issue_ref,
            "comment_id": i,
            "key": str(rec.get("key", f"k{i}")),
            "kind": str(rec.get("kind", "")),
            "digest": content_digest(body),
            "at": TS,
        })
    issue = {
        "ref": issue_ref,
        "repo": repo,
        "number": number,
        "title": "MutDemo",
        "body": "body",
        "state": "open",
        "assignees": [owner],
        "labels": ["loop"],
        "comments": comments,
        "prs": {},
        "merged_prs": {},
    }
    return issue, wl_entries


class _InMemForge:
    def __init__(self, issue_obj: dict[str, Any]) -> None:
        self._issue = issue_obj

    def refresh(self) -> None:
        pass

    def list_loop_issues(
        self,
        repos: list[str],
        owner: str,
        *,
        include_closed: bool = False,
        include_ended: bool = False,
    ) -> list[dict[str, Any]]:
        return [self._issue]

    def list_issues(
        self, repos: list[str], *, state: str = "all", labels: list[str] | None = None
    ) -> list[dict[str, Any]]:
        return [self._issue]

    def get_issue(self, ref: str) -> dict[str, Any]:
        return self._issue

    def list_prs(self, repo: str, *, state: str = "all") -> list[dict[str, Any]]:
        return []

    def get_pr(self, *args: Any, **kwargs: Any) -> None:
        return None

    def get_pr_by_id(self, *args: Any, **kwargs: Any) -> None:
        return None

    def find_prs_by_head(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    def list_sessions(self) -> dict[str, Any]:
        return {}

    def get_host_sessions(self) -> dict[str, Any]:
        return {}


class _InMemWriteLog:
    def __init__(self, entries: Sequence[dict[str, Any]]) -> None:
        self._entries = list(entries)

    def load_all_entries(self) -> list[dict[str, Any]]:
        return list(self._entries)


class TestRecordSchemaHardening(unittest.TestCase):
    def test_conflict_fields_and_confirm_exception(self):
        from xxn_lite_loop.schema import ValidationError, validate_record, validate_confirm_against_ask

        records = dict(make_mutation_base_records(Path("home")))
        for kind in ("brief", "ask", "problem"):
            record = dict(records[kind], repo="o/lib")
            record.pop("problems", None)
            if kind == "problem":
                record["smoke_repro"] = "run smoke"
            validate_record(record, "说明")
            for field in ("repo", "smoke_repro") if kind == "problem" else ("repo",):
                with self.assertRaises(ValidationError):
                    validate_record({**record, field: []}, "说明")
        conflict = dict(mainline_conflict=True, conflict_files=["a.py"], conflict_repo="o/lib")
        fourth = dict(records["receipt_4"], **conflict)
        fifth = dict(fourth, stage="5", key="receipt:5#1", refs=["brief:5#1"], status="卡住", reason="卡住")
        del fifth["result"]
        for valid in (fourth, fifth):
            validate_record(valid, "已尝试合并")
        for bad in (dict(records["receipt"], **conflict), dict(fifth, reason="争议"), dict(fifth, reason="失败"),
                    dict(fourth, conflict_files=[1]), dict(fourth, conflict_repo=1), dict(fourth, mainline_conflict=1)):
            self.assertIsNotNone(validate_record_core_schema(bad))
            with self.assertRaises(ValidationError):
                validate_record(bad, "已尝试合并")
        ask = dict(topic="主干合并冲突", key="ask:主干合并冲突:5:lib:abcd1234", options=["转入3.修解冲突", "改计划"])
        answer = dict(choice=ask["options"][0], decision="拒绝")
        validate_confirm_against_ask(answer, ask)
        for reply, target in ((dict(answer, choice="改计划"), ask), (dict(answer, decision="同意"), ask),
                              (answer, dict(ask, topic="普通")), (answer, dict(ask, key="ask:普通"))):
            with self.assertRaises(ValidationError):
                validate_confirm_against_ask(reply, target)

    def test_plan_gates_and_confirm_truth_table_both_strict_modes(self) -> None:
        base_plan: dict[str, Any] = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "at": TS, "version": 1,
            "stages": [{"id": "3.1", "name": "交付1", "task": "实现1", "done_when": ["C1"]}],
        }

        gates_cases: list[tuple[str, Any, bool]] = [
            ("missing", MUTATION_MISSING, True),
            ("null", None, False),
            ("empty_dict", {}, True),
            ("dict", {"进入阶段交付": "自动"}, True),
            ("int", 123, False),
            ("bool", True, False),
            ("empty_str", "", False),
            ("str", "自动", False),
            ("list", [], False),
        ]
        confirm_cases: list[tuple[str, Any, bool]] = [
            ("missing", MUTATION_MISSING, True),
            ("null", None, True),
            ("empty_dict", {}, True),
            ("dict", {"确认开工": "关"}, True),
            ("int", 123, False),
            ("bool", True, False),
            ("empty_str", "", False),
            ("str", "关", False),
            ("list", [], False),
        ]

        for strict in (False, True):
            for label, val, expect_ok in gates_cases:
                rec = copy.deepcopy(base_plan)
                if val is not MUTATION_MISSING:
                    rec["gates"] = copy.deepcopy(val)
                err = validate_record_core_schema(rec, strict=strict)
                if expect_ok:
                    self.assertIsNone(err, f"gates={label} strict={strict} got err={err}")
                else:
                    self.assertIsNotNone(err, f"gates={label} strict={strict} should be rejected")
                    self.assertIn("plan.gates", err or "")

            for label, val, expect_ok in confirm_cases:
                rec = copy.deepcopy(base_plan)
                if val is not MUTATION_MISSING:
                    rec["confirm"] = copy.deepcopy(val)
                err = validate_record_core_schema(rec, strict=strict)
                if expect_ok:
                    self.assertIsNone(err, f"confirm={label} strict={strict} got err={err}")
                else:
                    self.assertIsNotNone(err, f"confirm={label} strict={strict} should be rejected")
                    self.assertIn("plan.confirm", err or "")

        # Verify runtime fold/next/status/reconcile accept `confirm: null` and reject `gates: null`
        intake = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "at": TS, "repos": [REPO]}
        design = {"v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "at": TS, "version": 1, "hash": issue_body_sha256("body")[:12], "missing": []}
        run_on = {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"}

        plan_confirm_null = copy.deepcopy(base_plan)
        plan_confirm_null["confirm"] = None
        iss_ok, wl_ok = make_issue_and_write_log([intake, design, plan_confirm_null, run_on])
        folded_ok = fold_issue(iss_ok, OWNER)
        self.assertEqual(folded_ok.corrupted, [])
        cfg = {"owner": OWNER, "repos": [REPO]}
        issues_ok, inf_ok, hs_ok = collect_eval_inputs(_InMemForge(iss_ok), cfg, write_log=_InMemWriteLog(wl_ok))
        nx_ok = loop_next(issues_ok, cfg, host_sessions=hs_ok, inflight_by_issue=inf_ok)
        self.assertIsInstance(nx_ok["actions"], list)
        loop_status(issues_ok, cfg, host_sessions=hs_ok, inflight_by_issue=inf_ok)
        rep_ok = reconcile_issue(iss_ok, OWNER, write_log=_InMemWriteLog(wl_ok), check_body=False, check_worktrees=False)
        self.assertTrue(rep_ok.ok, rep_ok.to_dict())

        plan_gates_null = copy.deepcopy(base_plan)
        plan_gates_null["gates"] = None
        iss_bad, _ = make_issue_and_write_log([intake, design, plan_gates_null, run_on])
        folded_bad = fold_issue(iss_bad, OWNER)
        self.assertEqual(len(folded_bad.corrupted), 1)
        self.assertIn("plan.gates", folded_bad.corrupted[0].error)

    def test_te5_cached_body_isolation(self):
        from xxn_lite_loop.schema_core import _parse_comment_body

        body = '<!-- loop:v1\n{"v":1,"kind":"plan","key":"plan:v1","refs":[{"x":1}]}\n-->'
        parse_comment_record({"body": body})["refs"][0]["x"] = 2
        before = _parse_comment_body.cache_info()
        self.assertEqual(parse_comment_record({"body": body})["refs"], [{"x": 1}])
        self.assertEqual(_parse_comment_body.cache_info().hits, before.hits + 1)
        self.assertEqual(before.maxsize, 4096)
        for i in (1, 2):
            bad = parse_comment_record({"body": "<!-- loop:v1 invalid -->", "id": i, "url": str(i)})
            self.assertEqual((bad.comment_id, bad.url), (i, str(i)))

    def test_fold_and_parser_return_independent_nested_records(self):
        records = [rec for _, rec in make_mutation_base_records(Path("temp"))[:3]]
        issue, _ = make_issue_and_write_log(records)
        first = fold_issue(issue, OWNER)
        first.by_key["plan:v1"]["stages"][0]["done_when"].clear()
        self.assertEqual(parse_comment_record(issue["comments"][2]), records[2])
        self.assertEqual(fold_issue(issue, OWNER).by_key["plan:v1"], records[2])

    def test_parse_comment_record_hardening(self) -> None:
        self.assertIsNone(parse_comment_record({"id": 1, "body": None}))
        self.assertIsNone(parse_comment_record({"id": 2, "body": 123}))
        unclosed = parse_comment_record({"id": 3, "body": '<!-- loop:v1\n{"v":1,"kind":"plan"'})
        self.assertIsInstance(unclosed, CorruptedRecord)
        self.assertIn("unclosed", unclosed.error)

        for payload in (
            {"v": True, "kind": "intake", "key": "intake"},
            {"v": "1", "kind": "intake", "key": "intake"},
            {"v": 1, "kind": 123, "key": "intake"},
            {"v": 1, "kind": "   ", "key": "intake"},
            {"v": 1, "kind": "intake", "key": ["k"]},
            {"v": 1, "kind": "intake", "key": "  "},
        ):
            res = parse_comment_record({"id": 4, "body": f"<!-- loop:v1\n{json.dumps(payload)}\n-->"})
            self.assertIsInstance(res, CorruptedRecord, f"expected CorruptedRecord for {payload!r}")

    def test_strict_mode_required_fields_and_enums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = dict(make_mutation_base_records(Path(td)))

        # Baseline passes strict=True for every record
        for label, rec in base.items():
            self.assertIsNone(validate_record_core_schema(rec, strict=True), f"baseline {label} failed strict")

        # Strict-only rejections (accepted on strict=False for legacy compatibility)
        intake_no_repos = copy.deepcopy(base["intake"])
        intake_no_repos.pop("repos")
        self.assertIsNone(validate_record_core_schema(intake_no_repos, strict=False))
        self.assertIsNotNone(validate_record_core_schema(intake_no_repos, strict=True))

        plan_legacy_stage = copy.deepcopy(base["plan"])
        plan_legacy_stage["stages"] = [{"id": "3.1"}]
        self.assertIsNone(validate_record_core_schema(plan_legacy_stage, strict=False))
        self.assertIsNotNone(validate_record_core_schema(plan_legacy_stage, strict=True))

        brief_legacy = copy.deepcopy(base["brief"])
        brief_legacy.pop("session")
        brief_legacy.pop("done_when")
        self.assertIsNone(validate_record_core_schema(brief_legacy, strict=False))
        self.assertIsNotNone(validate_record_core_schema(brief_legacy, strict=True))

        brief_str_dw = copy.deepcopy(base["brief"])
        brief_str_dw["done_when"] = "legacy-string"
        self.assertIsNone(validate_record_core_schema(brief_str_dw, strict=False))
        self.assertIsNotNone(validate_record_core_schema(brief_str_dw, strict=True))

        # Enum checks enforced under strict=True across ALL ENUM_RULES entries,
        # while fold (strict=False) only checks types and does NOT prematurely reject unknown enum strings.
        for kind, field, bad_val in (
            ("intake", "source", "未知来源"),
            ("plan", "tier", "未知档位"),
            ("run", "state", "invalid-str"),
            ("brief", "session", "未知会话"),
            ("receipt", "status", "未知状态"),
            ("receipt", "reason", "未知原因"),
            ("receipt", "result", "未知结果"),
            ("receipt", "after_confirm", "未知后续"),
            ("problem", "triage", "invalid-str"),
            ("problem", "state", "invalid-str"),
            ("ruling", "outcome", "未知裁决"),
            ("confirm", "decision", "未知决定"),
            ("follow", "action", "未知动作"),
            ("follow", "priority", "invalid-str"),
            ("patrol", "finding", "未知发现"),
            ("merge", "reason", "未知合并原因"),
            ("close", "result", "未知关闭结果"),
        ):
            bad_rec = copy.deepcopy(base[kind])
            bad_rec[field] = bad_val
            self.assertIsNone(validate_record_core_schema(bad_rec, strict=False), f"{kind}.{field} fold should allow")
            self.assertIsNotNone(validate_record_core_schema(bad_rec, strict=True), f"{kind}.{field} strict should reject")

        # Every KIND_SCHEMAS required field (except plan.gates per Ruling 7611617727 §3.1) is enforced under strict=True
        for kind, schema in KIND_SCHEMAS.items():
            if kind == "ledger":
                continue
            for req_f in sorted(schema["required"]):
                if kind == "plan" and req_f == "gates":
                    continue
                missing_rec = copy.deepcopy(base[kind])
                missing_rec.pop(req_f, None)
                self.assertIsNotNone(
                    validate_record_core_schema(missing_rec, strict=True),
                    f"{kind} missing required {req_f} must be rejected under strict=True",
                )

        # Verify fold_issue does not flag string-typed unknown enum values on run.state / problem.triage / problem.state
        bad_enum_run = copy.deepcopy(base["run"])
        bad_enum_run["state"] = "invalid-str"
        bad_enum_prob = copy.deepcopy(base["problem"])
        bad_enum_prob["triage"] = "invalid-str"
        bad_enum_prob["state"] = "invalid-str"
        iss_enum, wl_enum = make_issue_and_write_log([
            base["intake"], base["design"], base["plan"], bad_enum_run,
            base["brief_4"], bad_enum_prob, base["receipt_4"],
        ])
        self.assertEqual(fold_issue(iss_enum, OWNER).corrupted, [])
        cfg = {"owner": OWNER, "repos": [REPO]}
        issues_e, inf_e, hs_e = collect_eval_inputs(_InMemForge(iss_enum), cfg, write_log=_InMemWriteLog(wl_enum))
        loop_next(issues_e, cfg, host_sessions=hs_e, inflight_by_issue=inf_e)
        loop_status(issues_e, cfg, host_sessions=hs_e, inflight_by_issue=inf_e)
        reconcile_issue(iss_enum, OWNER, write_log=_InMemWriteLog(wl_enum), check_body=False, check_worktrees=False)

        # Follow missing required group & invalid priority (regression for verifier finding)
        follow_no_group = copy.deepcopy(base["follow"])
        follow_no_group.pop("group")
        self.assertIsNone(validate_record_core_schema(follow_no_group, strict=False))
        self.assertIsNotNone(validate_record_core_schema(follow_no_group, strict=True))

        merge_no_unit = copy.deepcopy(base["merge"])
        merge_no_unit.pop("unit")
        self.assertIsNone(validate_record_core_schema(merge_no_unit, strict=False))
        self.assertIsNotNone(validate_record_core_schema(merge_no_unit, strict=True))

        ask_no_topic = copy.deepcopy(base["ask"])
        ask_no_topic.pop("topic")
        self.assertIsNone(validate_record_core_schema(ask_no_topic, strict=False))
        self.assertIsNotNone(validate_record_core_schema(ask_no_topic, strict=True))

        stopped_no_reason = copy.deepcopy(base["stopped"])
        stopped_no_reason.pop("reason")
        self.assertIsNone(validate_record_core_schema(stopped_no_reason, strict=False))
        self.assertIsNotNone(validate_record_core_schema(stopped_no_reason, strict=True))

        stopped_host_true = copy.deepcopy(base["stopped"])
        stopped_host_true["host_verified"] = True
        self.assertIsNotNone(validate_record_core_schema(stopped_host_true, strict=False))
        self.assertIsNotNone(validate_record_core_schema(stopped_host_true, strict=True))

    def test_validate_unit_brief_refs_and_derive_write_log_inflight_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wd_31 = str(make_unit_workdir(home, 1, "3.1", 1))
            wd_4 = str(make_unit_workdir(home, 1, "4", 1))

        intake = {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "at": TS, "repos": [REPO]}
        brief_31 = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "at": TS, "title": "t", "session": "阶段", "workdir": wd_31, "done_when": ["C1"],
        }
        brief_4 = {
            "v": 1, "kind": "brief", "key": "brief:4#1", "by": "调度", "stage": "4", "attempt": 1,
            "refs": [], "at": TS, "title": "s4", "session": "阶段", "workdir": wd_4, "done_when": ["C1"],
        }
        cross_rev = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1", "other/repo#99:brief:3.1#1"], "at": TS,
            "round": 1, "pass": True, "blocking": 0,
        }
        wrong_role_rev = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r2", "by": "修复", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "at": TS, "round": 2, "pass": True, "blocking": 0,
        }
        bad_schema_rev = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r3", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "at": TS, "round": "bad", "pass": True, "blocking": 0,
        }
        bad_pid_prob = {
            "v": 1, "kind": "problem", "key": "problem:BAD", "by": "阶段", "stage": "4", "attempt": 1,
            "refs": ["brief:4#1"], "at": TS, "pid": "../bad", "triage": "修", "state": "待修",
            "baseline": "loop/team-api-1",
        }
        good_rev = {
            "v": 1, "kind": "review", "key": "review:3.1#1-r4", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "at": TS, "round": 4, "pass": True, "blocking": 0,
        }

        self.assertIn("跨需求", validate_unit_brief_refs(cross_rev, ISSUE_REF, {"brief:3.1#1": brief_31}) or "")
        self.assertIsNone(validate_unit_brief_refs(good_rev, ISSUE_REF, {"brief:3.1#1": brief_31}))

        records = [intake, brief_31, brief_4, cross_rev, wrong_role_rev, bad_schema_rev, bad_pid_prob, good_rev]
        iss, wl = make_issue_and_write_log(records)
        for entry in wl:
            if entry["kind"] == "review":
                entry["brief_key"] = "brief:3.1#1"
            elif entry["kind"] == "problem":
                entry["brief_key"] = "brief:4#1"

        inflight = derive_write_log_inflight(iss, OWNER, wl)
        # Only `good_rev` (comment_id=8) qualifies as valid in-flight sub-comment
        self.assertEqual(inflight.partial_cids, {8})

        folded = fold_issue(iss, OWNER, exclude_comment_ids=inflight.partial_cids)
        corrupted_ids = {c.comment_id for c in folded.corrupted}
        self.assertEqual(corrupted_ids, {4, 5, 6, 7})

    def test_legacy_plan_and_brief_not_misclassified_on_hot_machine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wd = str(make_unit_workdir(Path(td), 1, "3.1", 1))

        records = [
            {"v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "at": TS, "repos": [REPO]},
            {
                "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
                "at": TS, "version": 1, "hash": issue_body_sha256("body")[:12], "missing": [],
            },
            # Legacy plan missing name, task, done_when
            {
                "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                "at": TS, "version": 1, "stages": [{"id": "3.1"}], "gates": {},
            },
            {"v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "at": TS, "state": "on"},
            # Legacy brief missing done_when & session
            {
                "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                "refs": ["plan:v1"], "at": TS, "workdir": wd,
            },
        ]
        iss, wl = make_issue_and_write_log(records)
        folded = fold_issue(iss, OWNER)
        self.assertEqual(folded.corrupted, [])

        cfg = {"owner": OWNER, "repos": [REPO]}
        issues, inf, hs = collect_eval_inputs(_InMemForge(iss), cfg, write_log=_InMemWriteLog(wl))
        nx = loop_next(issues, cfg, host_sessions=hs, inflight_by_issue=inf)
        self.assertIsInstance(nx["waiting"], list)

        st = loop_status(issues, cfg, host_sessions=hs, inflight_by_issue=inf)["issues"][0]
        self.assertFalse(any(b["kind"] == "corrupted_record" for b in st["blockers"]))
        self.assertEqual(st["active_sessions"][0]["session"], "")

        rep = reconcile_issue(iss, OWNER, write_log=_InMemWriteLog(wl), check_body=False, check_worktrees=False)
        self.assertTrue(rep.ok, rep.to_dict())

    def test_all_non_ledger_field_mutation_matrix_hot_voided_and_reconcile_zero_crashes(self) -> None:
        cfg = {"owner": OWNER, "repos": [REPO]}
        all_non_ledger_kinds = sorted(k for k in KIND_SCHEMAS if k != "ledger")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            base_records = make_mutation_base_records(home)
            present_kinds = sorted({label for label, _ in base_records if label in KIND_SCHEMAS})
            self.assertEqual(present_kinds, all_non_ledger_kinds)

            # Verify no generated workdir contains an unencoded ':' segment
            for _label, rec in base_records:
                wd = rec.get("workdir")
                if isinstance(wd, str):
                    rel = Path(wd).relative_to(home)
                    for part in rel.parts:
                        self.assertNotIn(":", part, f"workdir segment must not contain ':': {wd}")

            base_dicts = [rec for _, rec in base_records]

            # Baseline sanity: clean fold, next, status, reconcile
            iss_base, wl_base = make_issue_and_write_log(base_dicts)
            self.assertEqual(fold_issue(iss_base, OWNER).corrupted, [])
            issues_b, inf_b, hs_b = collect_eval_inputs(_InMemForge(iss_base), cfg, write_log=_InMemWriteLog(wl_base))
            loop_next(issues_b, cfg, host_sessions=hs_b, inflight_by_issue=inf_b)
            loop_status(issues_b, cfg, host_sessions=hs_b, inflight_by_issue=inf_b)
            rep_base = reconcile_issue(
                iss_base, OWNER, write_log=_InMemWriteLog(wl_base), check_body=False, check_worktrees=False
            )
            self.assertTrue(rep_base.ok, rep_base.to_dict())

            tested_variants = 0
            for mut_idx, mutated_rec, _desc in iter_field_mutations(base_records):
                tested_variants += 1
                recs = list(base_dicts)
                recs[mut_idx] = mutated_rec
                target_cid = mut_idx + 1

                # 1) Hot machine: next + status + reconcile must not crash
                iss_hot, wl_hot = make_issue_and_write_log(recs)
                w_hot = _InMemWriteLog(wl_hot)
                issues_h, inf_h, hs_h = collect_eval_inputs(_InMemForge(iss_hot), cfg, write_log=w_hot)
                loop_next(issues_h, cfg, host_sessions=hs_h, inflight_by_issue=inf_h)
                loop_status(issues_h, cfg, host_sessions=hs_h, inflight_by_issue=inf_h)
                reconcile_issue(iss_hot, OWNER, write_log=w_hot, check_body=False, check_worktrees=False)

                # 2) Voided: void the mutated comment -> next + status + reconcile must not crash
                void_rec = {
                    "v": 1, "kind": "void", "key": f"void:{target_cid}", "by": "搭档",
                    "stage": "", "refs": [], "at": TS, "comment": target_cid, "reason": "void-mut",
                }
                iss_v, wl_v = make_issue_and_write_log([*recs, void_rec])
                w_v = _InMemWriteLog(wl_v)
                issues_v, inf_v, hs_v = collect_eval_inputs(_InMemForge(iss_v), cfg, write_log=w_v)
                loop_next(issues_v, cfg, host_sessions=hs_v, inflight_by_issue=inf_v)
                loop_status(issues_v, cfg, host_sessions=hs_v, inflight_by_issue=inf_v)
                reconcile_issue(iss_v, OWNER, write_log=w_v, check_body=False, check_worktrees=False)

        self.assertGreater(tested_variants, 1800)


if __name__ == "__main__":
    unittest.main()
