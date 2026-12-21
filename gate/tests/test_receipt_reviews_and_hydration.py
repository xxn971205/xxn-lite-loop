from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import messages  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, default_workdir, fold_issue  # noqa: E402
from xxn_lite_loop.record_validate import validate_receipt_against_context  # noqa: E402
from xxn_lite_loop.write_ops import record_entry
from xxn_lite_loop.schema import ValidationError, parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402

OWNER = "alice"
REPO = "org/app"


def _run_cli(
    cwd: Path,
    store_path: Path,
    config_path: Path,
    argv: list[str],
    *,
    env_home: str,
) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    prev_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with (
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": env_home}, clear=False),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = loop_mod.main(["--store", str(store_path), "--config", str(config_path), *argv])
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _receipt_md(
    *,
    unit_id: str,
    status: str = "完成",
    after_confirm: str | None = None,
    reviews: list[dict[str, Any]] | None = None,
    fixes: dict[str, str] | None = None,
    late: bool | None = None,
) -> str:
    lines = ["---", f"status: {status}"]
    if late is not None:
        lines.append(f"late: {'true' if late else 'false'}")
    if after_confirm:
        lines.extend(["question: 请确认", 'options: ["是", "否"]', f"after_confirm: {after_confirm}"])
    if unit_id.startswith("3.修-"):
        lines.extend(
            [
                "checks:",
                '  - {id: C1, ok: true, evidence: "pytest 12 passed"}',
                '  - {id: C2, ok: true, evidence: "TE-4 verified"}',
            ]
        )
        eff_fixes = fixes if fixes is not None else {"P1": "修好"}
        lines.append(f"fixes: {json.dumps(eff_fixes, ensure_ascii=False)}")
    else:
        lines.extend(["checks:", '  - {id: C1, ok: true, evidence: "pytest 12 passed"}'])
    if reviews is not None:
        lines.append(f"reviews: {json.dumps(reviews, ensure_ascii=False)}")
    lines.extend(["---", "交付完成说明"])
    return "\n".join(lines) + "\n"


def _seed_unit_brief(
    root: Path,
    *,
    unit_id: str,
    review_limit: int | None = 2,
    mark_late_patrol: bool = False,
    planned_stage: str = "3.1",
) -> tuple[FakeForge, JsonlWriteLogStore, Path, Path, str, str, Path]:
    home = root / "home"
    (home / "roles" / "搭档").mkdir(parents=True, exist_ok=True)
    (home / "roles" / "调度").mkdir(parents=True, exist_ok=True)
    (home / "roles" / "巡检").mkdir(parents=True, exist_ok=True)
    store_path = root / "forge.json"
    config_path = root / "config.json"
    config_path.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}, ensure_ascii=False), encoding="utf-8")

    forge = FakeForge(store_path, default_author=OWNER)
    iss = forge.create_issue(REPO, f"TE4-{unit_id}", "body", OWNER, labels=["loop"])
    ref = iss["ref"]
    wl = JsonlWriteLogStore(path=home / "write-log.jsonl")

    def _add(rec: dict[str, Any], at: str) -> int:
        full = {"v": 1, "at": at, **rec}
        body = render_record_comment(f"TE4-{unit_id}", full, rec["kind"])
        c = forge.add_comment(ref, body, author=OWNER, created_at=at)
        wl.append(ref, {"id": c["id"], "body": body, "author": OWNER}, full)
        return int(c["id"])

    _add(
        {
            "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": OWNER, "source": "用户", "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        },
        "2026-12-15T01:00:00Z",
    )
    plan_rec: dict[str, Any] = {
        "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
        "version": 1, "tier": "定型",
        "stages": [{"id": planned_stage, "name": "交付", "task": "t", "done_when": ["C1"], "repo": REPO}],
        "gates": {"进入阶段交付": "自动"},
        "confirm": {"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
        "retro": False,
    }
    if review_limit is not None:
        plan_rec["review_limit"] = review_limit
    _add(plan_rec, "2026-12-15T01:00:01Z")
    _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "2026-12-15T01:00:02Z")

    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
        wd = Path(default_workdir(iss, unit_id, 1))
    wd.mkdir(parents=True, exist_ok=True)

    is_fix = unit_id.startswith("3.修-")
    if is_fix:
        _add(
            {
                "kind": "problem", "key": "problem:P1:1", "by": "搭档", "stage": "", "refs": [],
                "pid": "P1", "triage": "修", "state": "待修", "baseline": "a" * 40, "repro": "repro",
            },
            "2026-12-15T01:00:03Z",
        )
    bkey = f"brief:{unit_id}#1"
    brief_rec: dict[str, Any] = {
        "kind": "brief",
        "key": bkey,
        "by": "调度",
        "stage": unit_id,
        "attempt": 1,
        "refs": [],
        "title": f"unit-{unit_id}",
        "session": "修复" if is_fix else "阶段",
        "repo": REPO,
        "workdir": str(wd),
        "done_when": ["C1", "C2"] if is_fix else ["C1"],
    }
    if is_fix:
        brief_rec["problems"] = ["P1"]
    _add(brief_rec, "2026-12-15T01:00:04Z")

    base_branch = default_baseline_branch(iss)
    forge.set_pr(
        ref, f"{unit_id}#1", pr_id=f"{REPO}#88", repo=REPO,
        head="b" * 40, base_branch=base_branch, state="open", ci="pass",
    )
    if mark_late_patrol:
        fq_b = f"{ref}:{bkey}"
        (home / "preferences.yaml").write_text("patrol:\n  unit_context_pct: 70\n", encoding="utf-8")
        forge.set_session(fq_b, state="running", context_pct=92, turns=30)
        rc_p, out_p, err_p = _run_cli(
            home / "roles" / "巡检",
            store_path,
            config_path,
            ["patrol", "--issue", ref],
            env_home=str(home),
        )
        assert rc_p == 0, (out_p, err_p)
        forge.reload()
    return forge, wl, store_path, config_path, ref, f"{ref}:{bkey}", wd


BAD_EVIDENCE = (["TODO"], "- TODO", "TBD", "待补充", "", "1. TODO", "- [ ] TODO", "- TODO\n- TBD",
                "> 1) [x] 待补充", "* [] TBD", {"text": "ok"}, 5, True)
GOOD_EVIDENCE = ("- OK", "1. pass", "- 2.0 passed", "2.0", "- TODO\n- 实跑 12 项全绿")


class TestTE4ReceiptReviewsParityAndBackfill(unittest.TestCase):
    def test_preflight_combines_errors_and_closes_checks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        forge, _, store, cfg, ref, brief, wd = _seed_unit_brief(root, unit_id="3.1")
        before = forge.get_issue(ref)["comments"]
        file = wd / "receipt.md"
        for ids, fields, expected in [
            (["C1"], {"by": "阶段"}, "by"), (["C1"], {"delivery_pr": None}, "delivery_pr"),
            (["C1"], {"unit": "4"}, "unit"), (["C1", "C2"], {}, "C2"), (["C2"], {}, "C1"),
            (["C1", "C1"], {}, "重复"), ([" "], {}, "非空"),
        ]:
            checks = [dict(id=cid, ok=True, evidence="实跑通过") for cid in ids]
            meta = dict(status="完成", checks=checks, reviews=[{"round": 1, "pass": True, "blocking": 0}], **fields)
            file.write_text("---\n" + json.dumps(meta, ensure_ascii=False) + "\n---\n/tmp/private", encoding="utf-8")
            for prefix in (["template", "receipt", "--validate"], ["receipt"]):
                rc, out, err = _run_cli(wd, store, cfg, [*prefix, "--brief", brief, "--file", str(file)],
                                        env_home=str(root / "home"))
                self.assertEqual(rc, 1, (out, err))
                self.assertIn(expected, out + err)
                self.assertIn("远端零写入", out + err)
        forge.reload()
        self.assertEqual(forge.get_issue(ref)["comments"], before)

    def test_stage4_problem_smoke_and_repo_round_trip(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        forge, _, store, cfg, ref, brief, wd = _seed_unit_brief(root, unit_id="4", planned_stage="4")
        file = wd / "receipt.md"
        problem = dict(pid="P1", triage="修", state="待修", baseline="v1", repro="full", repo=REPO)
        for smoke in (123, "quick"):
            payload = json.dumps([{**problem, "smoke_repro": smoke}], ensure_ascii=False)
            text = _receipt_md(unit_id="4").replace("checks:", f"result: 有问题\nproblems: {payload}\nchecks:")
            file.write_text(text, encoding="utf-8")
            for prefix in (["template", "receipt", "--validate"], ["receipt"]):
                rc, out, err = _run_cli(wd, store, cfg, [*prefix, "--brief", brief, "--file", str(file)],
                                        env_home=str(root / "home"))
                self.assertEqual(rc, 0 if smoke == "quick" else 1, (out, err))
        forge.reload()
        records = [parse_comment_record(c) for c in forge.get_issue(ref)["comments"]]
        self.assertEqual([(r["smoke_repro"], r["repo"]) for r in records if r and r["kind"] == "problem"],
                         [("quick", REPO)])

    def test_claim_snapshot_closes_fixes_without_store(self):
        from gate.tests.claim_git_helpers import init_offline_repo, run_git

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        unit = "3.修-B1"
        _, _, store, cfg, _, brief, _ = _seed_unit_brief(root, unit_id=unit)
        main, _ = init_offline_repo(root, "repo", remote_url="https://github.com/org/app.git",
                                    baseline_branch="loop/org+app-1-main")
        wd = root / "wt"
        run_git(main, "worktree", "add", "-b", "work", str(wd))
        home = str(root / "home")
        rc, out, err = _run_cli(wd, store, cfg, ["claim", "--brief", brief, "--json"], env_home=home)
        self.assertEqual(rc, 0, err)
        claim = json.loads(out)
        for key in ("index_path", "marker_path"):
            snapshot = json.loads(Path(claim[key]).read_text(encoding="utf-8"))["brief_snapshot"]
            self.assertEqual(snapshot["problems"], ["P1"])
            self.assertEqual(len(snapshot["done_when"]), 2)
        file = wd / "receipt.md"
        text = _receipt_md(unit_id=unit, reviews=[{"round": 1, "pass": True, "blocking": 0}], fixes={"P2": "修好"})
        file.write_text(text, encoding="utf-8")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": home}), contextlib.chdir(wd):
            args = ["template", "receipt", "--validate", "--brief", brief, "--file", str(file)]
            with contextlib.redirect_stdout(io.StringIO()) as capture:
                self.assertEqual(loop_mod.main(args), 1)
            self.assertIn("P1", capture.getvalue())
            Path(claim["index_path"]).unlink()
            file.write_text(text.replace("id: C2", "id: C3"), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as capture:
                self.assertEqual(loop_mod.main(["--forge", "fake", *args]), 1)
            self.assertIn("C2", capture.getvalue())
            Path(claim["marker_path"]).unlink()
            with contextlib.redirect_stdout(io.StringIO()) as capture:
                self.assertEqual(loop_mod.main(["--forge", "fake", *args]), 0)
            self.assertIn("未验", json.loads(capture.getvalue())["note"])

    def test_direct_receipt_evidence(self):
        for unit in ("2", "3.1", "4"):
            with self.subTest(unit=unit), tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"XXN_LOOP_HOME": str(Path(td) / "home")}
            ):
                forge, wl, _, cfg, ref, _, wd = _seed_unit_brief(Path(td), unit_id=unit)
                before = forge.get_issue(ref)["comments"]
                fields = {"key": f"receipt:{unit}#1", "stage": unit, "attempt": 1,
                          "refs": [f"brief:{unit}#1"], "status": "完成"}
                if unit == "4":
                    fields["result"] = "通过"
                issue = forge.get_issue(ref)
                folded = fold_issue(issue, OWNER)
                if unit == "3.1":
                    folded.unit_attempts[unit][1].reviews.append({"round": 1, "pass": True, "blocking": 0})

                def submit(value, dry_run=False):
                    fields["checks"] = [{"id": "C1", "ok": True, "evidence": value}]
                    return record_entry(forge, json.loads(cfg.read_text(encoding="utf-8")), ref, "receipt",
                                        fields, "实证", cwd=str(wd), write_log=wl, dry_run=dry_run,
                                        pre_folded=(issue, folded))

                for value in BAD_EVIDENCE:
                    with self.subTest(value=value), self.assertRaisesRegex(ValidationError, "evidence"):
                        submit(value)
                self.assertEqual(forge.get_issue(ref)["comments"], before)
                for value in GOOD_EVIDENCE:
                    submit(value, dry_run=True)

    def test_placeholder_evidence_rejected_before_write(self):
        for unit, late in (("2", False), ("3.1", False), ("3.1", True), ("4", False)):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, _, store, cfg, ref, brief, wd = _seed_unit_brief(root, unit_id=unit, mark_late_patrol=late)
                before = forge.get_issue(ref)["comments"]
                md = _receipt_md(unit_id=unit, reviews=None if unit != "3.1" else [
                    {"round": 1, "pass": True, "blocking": 0, "summary": "ok"}])
                if unit == "4":
                    md = md.replace("checks:", "result: 通过\nchecks:")
                for value in BAD_EVIDENCE:
                    file = wd / "bad.md"
                    file.write_text(md.replace('"pytest 12 passed"', json.dumps(value, ensure_ascii=False)), encoding="utf-8")
                    for prefix in (["template", "receipt", "--validate"], ["receipt"]):
                        rc, out, err = _run_cli(wd, store, cfg, [*prefix, "--brief", brief, "--file", str(file)],
                                                env_home=str(root / "home"))
                        self.assertEqual(rc, 1, (unit, late, value, out, err))
                        self.assertIn("evidence", out + err)
                forge.reload()
                self.assertEqual(forge.get_issue(ref)["comments"], before)

                file.write_text(md.replace("pytest 12 passed", "- 2.0 passed"), encoding="utf-8")
                for prefix in (["template", "receipt", "--validate"], ["receipt"]):
                    rc, out, err = _run_cli(wd, store, cfg, [*prefix, "--brief", brief, "--file", str(file)],
                                            env_home=str(root / "home"))
                    self.assertEqual(rc, 0, (out, err))

    def test_te4_cases_1_2_4_5_6_offline_and_online_parity(self) -> None:
        pass_rev = {"round": 1, "pass": True, "blocking": 0, "summary": "非作者独立实证验收通过"}
        fail_rev = {
            "round": 1,
            "pass": False,
            "blocking": 1,
            "blocking_items": [{"anchor": "AC-1", "trigger_surface": "public_cli_or_api", "scope_origin": "r1_initial"}],
            "summary": "存在阻塞项",
        }
        two_pass = [
            {"round": 1, "pass": True, "blocking": 0, "summary": "r1 ok"},
            {"round": 2, "pass": True, "blocking": 0, "summary": "r2 ok"},
        ]

        for unit_id in ("3.1", "3.修-B1"):
            with self.subTest(unit_id=unit_id):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    forge, _, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(root, unit_id=unit_id)
                    home_str = str(root / "home")
                    missing_md = _receipt_md(unit_id=unit_id, reviews=None)
                    rf_missing = wd / "missing.md"
                    rf_missing.write_text(missing_md, encoding="utf-8")

                    rc_off, out_off, err_off = _run_cli(
                        wd, store_path, config_path,
                        ["template", "receipt", "--validate", "--brief", fq_brief, "--file", str(rf_missing)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_off, 1, (out_off, err_off))
                    off_payload = json.loads(out_off)
                    self.assertFalse(off_payload["ok"])
                    self.assertIn("review_limit", off_payload.get("note", ""))
                    self.assertIn("在线", off_payload.get("note", ""))
                    self.assertTrue(any("reviews" in e for e in off_payload["errors"]), off_payload)

                    rf_forged_late = wd / "forged_late.md"
                    rf_forged_late.write_text(_receipt_md(unit_id=unit_id, reviews=None, late=True), encoding="utf-8")
                    rc_fl, out_fl, err_fl = _run_cli(
                        wd, store_path, config_path,
                        ["template", "receipt", "--validate", "--brief", fq_brief, "--file", str(rf_forged_late)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_fl, 1, (out_fl, err_fl))
                    self.assertFalse(json.loads(out_fl)["ok"])

                    pre_comments = len(forge.get_issue(ref)["comments"])
                    rc_on, _, err_on = _run_cli(
                        wd, store_path, config_path,
                        ["receipt", "--brief", fq_brief, "--file", str(rf_missing)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_on, 1, err_on)
                    self.assertIn("reviews", err_on)
                    forge.reload()
                    self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)

                self.assertEqual(
                    messages.validate_receipt_markdown(missing_md, unit_id=unit_id, latest_review=pass_rev),
                    [],
                )
                role = "修复" if unit_id.startswith("3.修-") else "阶段"
                rec_obj: dict[str, Any] = {
                    "v": 1, "kind": "receipt", "key": f"receipt:{unit_id}#1", "by": role,
                    "stage": unit_id, "attempt": 1, "refs": [f"brief:{unit_id}#1"], "status": "完成",
                    "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                    "at": "2026-12-15T01:00:00Z",
                }
                if unit_id.startswith("3.修-"):
                    rec_obj["fixes"] = {"P1": "修好"}
                validate_receipt_against_context(rec_obj, None, [], latest_review=pass_rev)

                fail_md = _receipt_md(unit_id=unit_id, reviews=[fail_rev])
                errs_override = messages.validate_receipt_markdown(fail_md, unit_id=unit_id, latest_review=pass_rev)
                self.assertNotEqual(errs_override, [], "newly attached failing review must override passed latest_review")

                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    forge, _, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(root, unit_id=unit_id)
                    home_str = str(root / "home")
                    rf_fail = wd / "fail_rev.md"
                    rf_fail.write_text(fail_md, encoding="utf-8")
                    pre_comments = len(forge.get_issue(ref)["comments"])
                    rc_f, _, err_f = _run_cli(
                        wd, store_path, config_path,
                        ["receipt", "--brief", fq_brief, "--file", str(rf_fail)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_f, 1, err_f)
                    forge.reload()
                    self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)

                two_md = _receipt_md(unit_id=unit_id, reviews=two_pass)
                self.assertNotEqual(
                    messages.validate_receipt_markdown(two_md, unit_id=unit_id, review_limit=1),
                    [],
                    "offline validate_receipt_markdown(review_limit=1) must reject 2 rounds",
                )
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    forge, _, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(
                        root, unit_id=unit_id, review_limit=1,
                    )
                    home_str = str(root / "home")
                    rf_two = wd / "two_rev.md"
                    rf_two.write_text(two_md, encoding="utf-8")

                    rc_cli_off, out_cli_off, err_cli_off = _run_cli(
                        wd, store_path, config_path,
                        ["template", "receipt", "--validate", "--brief", fq_brief, "--file", str(rf_two)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_cli_off, 0, (out_cli_off, err_cli_off))
                    cli_off_obj = json.loads(out_cli_off)
                    self.assertTrue(cli_off_obj["ok"])
                    self.assertIn("review_limit", cli_off_obj.get("note", ""))

                    pre_comments = len(forge.get_issue(ref)["comments"])
                    rc_cli_on, _, err_cli_on = _run_cli(
                        wd, store_path, config_path,
                        ["receipt", "--brief", fq_brief, "--file", str(rf_two)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_cli_on, 1, err_cli_on)
                    forge.reload()
                    self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_comments)

                one_md = _receipt_md(unit_id=unit_id, reviews=[pass_rev])
                self.assertEqual(messages.validate_receipt_markdown(one_md, unit_id=unit_id, review_limit=1), [])
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    forge, _, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(
                        root, unit_id=unit_id, review_limit=1,
                    )
                    home_str = str(root / "home")
                    rf_one = wd / "one_rev.md"
                    rf_one.write_text(one_md, encoding="utf-8")
                    rc_ok, out_ok, err_ok = _run_cli(
                        wd, store_path, config_path,
                        ["receipt", "--brief", fq_brief, "--file", str(rf_one)],
                        env_home=home_str,
                    )
                    self.assertEqual(rc_ok, 0, (out_ok, err_ok))
                    self.assertIn("\t新记", out_ok)

    def test_te4_case3_inflight_resume_verbatim_vs_stripped_reviews_tamper(self) -> None:
        pass_rev = {"round": 1, "pass": True, "blocking": 0, "summary": "非作者独立实证验收通过"}
        for unit_id in ("3.1", "3.修-B1"):
            with self.subTest(unit_id=unit_id), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, wl, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(root, unit_id=unit_id)
                home_str = str(root / "home")
                rf_orig = wd / "orig.md"
                rf_orig.write_text(_receipt_md(unit_id=unit_id, reviews=[pass_rev]), encoding="utf-8")
                rf_stripped = wd / "stripped.md"
                rf_stripped.write_text(_receipt_md(unit_id=unit_id, reviews=None), encoding="utf-8")

                forge.inject_fault(
                    "add_comment", error="network", sent=False,
                    match_issue=ref, match_key=f"receipt:{unit_id}#1", message="drop terminal receipt",
                )
                rc_drop, _, _ = _run_cli(
                    wd, store_path, config_path,
                    ["receipt", "--brief", fq_brief, "--file", str(rf_orig)],
                    env_home=home_str,
                )
                self.assertEqual(rc_drop, 3)

                forge.reload()
                review_key = f"review:{unit_id}#1-r1"
                landed_rev_comments = [
                    c for c in forge.get_issue(ref)["comments"]
                    if (parse_comment_record(c) or {}).get("key") == review_key
                ]
                self.assertEqual(len(landed_rev_comments), 1)
                logged_issue = wl.load_issue_entries(ref)
                self.assertIn(int(landed_rev_comments[0]["id"]), logged_issue)
                pre_c = len(forge.get_issue(ref)["comments"])

                rc_tamper, _, err_tamper = _run_cli(
                    wd, store_path, config_path,
                    ["receipt", "--brief", fq_brief, "--file", str(rf_stripped)],
                    env_home=home_str,
                )
                self.assertEqual(rc_tamper, 1, err_tamper)
                forge.reload()
                self.assertEqual(len(forge.get_issue(ref)["comments"]), pre_c)

                rc_resume, out_resume, err_resume = _run_cli(
                    wd, store_path, config_path,
                    ["receipt", "--brief", fq_brief, "--file", str(rf_orig)],
                    env_home=home_str,
                )
                self.assertEqual(rc_resume, 0, (out_resume, err_resume))

    def test_te4_case7_late_receipt_without_reviews_allowed_without_subcomments(self) -> None:
        for unit_id in ("3.1", "3.修-B1"):
            with self.subTest(unit_id=unit_id), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, _, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(
                    root, unit_id=unit_id, mark_late_patrol=True,
                )
                home_str = str(root / "home")
                rf_late = wd / "late.md"
                rf_late.write_text(_receipt_md(unit_id=unit_id, reviews=None), encoding="utf-8")

                rc_late, out_late, err_late = _run_cli(
                    wd, store_path, config_path,
                    ["receipt", "--brief", fq_brief, "--file", str(rf_late)],
                    env_home=home_str,
                )
                self.assertEqual(rc_late, 0, (out_late, err_late))
                forge.reload()
                folded = fold_issue(forge.get_issue(ref), OWNER)
                att = folded.unit_attempts[unit_id][1]
                self.assertIsNotNone(att.receipt)
                self.assertIs(att.receipt.get("late"), True)
                self.assertEqual(att.reviews, [])

    def test_stage4_old_receipt_replays_without_live_evidence_rules(self):
        for result, evidence in (("通过", ""), ("通过", ["TODO"]), ("通过", "1. TODO"), ("有问题", "1. TODO")):
            with self.subTest(result=result, evidence=evidence), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, wl, store, cfg, ref, brief, wd = _seed_unit_brief(root, unit_id="4")
                if result == "有问题":
                    problem = {"v": 1, "kind": "problem", "key": "problem:P1:1", "by": "搭档", "stage": "",
                               "refs": [], "pid": "P1", "triage": "修", "state": "待修", "baseline": "a" * 40,
                               "repro": "超时", "at": "2026-12-15T01:00:05Z"}
                    body = render_record_comment("TE4-4", problem, "超时")
                    comment = forge.add_comment(ref, body, author=OWNER, created_at=problem["at"])
                    wl.append(ref, comment, problem)
                fields = {"status": "完成", "result": result,
                          "checks": [{"id": "C1", "ok": result == "通过", "evidence": evidence}]}
                record = {**fields, "v": 1, "kind": "receipt", "key": "receipt:4#1", "by": "阶段",
                          "stage": "4", "attempt": 1, "refs": ["brief:4#1"], "at": "2026-12-15T01:01:00Z"}
                body = render_record_comment("TE4-4", record, "验证结果")
                receipt = forge.add_comment(ref, body, author=OWNER, created_at=record["at"])
                self.assertFalse(fold_issue(forge.get_issue(ref), OWNER).corrupted)
                file = wd / "old.md"
                file.write_text("---\n" + json.dumps(fields, ensure_ascii=False) + "\n---\n验证结果", encoding="utf-8")
                rc, out, err = _run_cli(wd, store, cfg, ["receipt", "--brief", brief, "--file", str(file)],
                                        env_home=str(root / "home"))
                self.assertEqual(rc, 0, (out, err))
                self.assertIn("已恢复", out)
                self.assertIn(receipt["id"], wl.load_issue_entries(ref))

    def test_te4_case8_cross_upgrade_unlogged_legacy_receipt_pure_backfill_and_history_fold(self) -> None:
        for unit_id in ("3.1", "3.修-B1"):
            with self.subTest(unit_id=unit_id), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                forge, wl, store_path, config_path, ref, fq_brief, wd = _seed_unit_brief(root, unit_id=unit_id)
                home_str = str(root / "home")
                legacy_md = _receipt_md(unit_id=unit_id, reviews=None)
                rf_legacy = wd / "legacy.md"
                rf_legacy.write_text(legacy_md, encoding="utf-8")

                role = "修复" if unit_id.startswith("3.修-") else "阶段"
                checks = (
                    [
                        {"id": "C1", "ok": True, "evidence": "pytest 12 passed"},
                        {"id": "C2", "ok": True, "evidence": "TE-4 verified"},
                    ]
                    if unit_id.startswith("3.修-")
                    else [{"id": "C1", "ok": True, "evidence": "pytest 12 passed"}]
                )
                legacy_rec: dict[str, Any] = {
                    "v": 1,
                    "kind": "receipt",
                    "key": f"receipt:{unit_id}#1",
                    "by": role,
                    "stage": unit_id,
                    "attempt": 1,
                    "refs": [f"brief:{unit_id}#1"],
                    "status": "完成",
                    "checks": checks,
                    "delivery_pr": {"pr": f"{REPO}#88", "head": "b" * 40},
                    "at": "2026-12-15T01:01:00Z",
                }
                if unit_id.startswith("3.修-"):
                    legacy_rec["fixes"] = {"P1": "修好"}
                rendered_legacy = render_record_comment(f"TE4-{unit_id}", legacy_rec, "交付完成说明")
                forge.add_comment(ref, rendered_legacy, author=OWNER, created_at="2026-12-15T01:01:00Z")

                pre_non_ledger = [
                    c["id"]
                    for c in forge.get_issue(ref)["comments"]
                    if (parse_comment_record(c) or {}).get("kind") != "ledger"
                ]

                rc_bf, out_bf, err_bf = _run_cli(
                    wd, store_path, config_path,
                    ["receipt", "--brief", fq_brief, "--file", str(rf_legacy)],
                    env_home=home_str,
                )
                self.assertEqual(rc_bf, 0, (out_bf, err_bf))
                self.assertIn("\t已恢复", out_bf)

                forge.reload()
                post_non_ledger = [
                    c["id"]
                    for c in forge.get_issue(ref)["comments"]
                    if (parse_comment_record(c) or {}).get("kind") != "ledger"
                ]
                self.assertEqual(post_non_ledger, pre_non_ledger, "pure backfill must add zero process record comments")

                folded = fold_issue(forge.get_issue(ref), OWNER, write_log_entries=wl.load_all_entries())
                self.assertEqual(folded.corrupted, [])
                att = folded.unit_attempts[unit_id][1]
                self.assertIsNotNone(att.receipt)
                self.assertEqual(att.receipt.get("status"), "完成")
                self.assertEqual(att.reviews, [])


if __name__ == "__main__":
    unittest.main()
