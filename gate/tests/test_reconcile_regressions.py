from __future__ import annotations

import errno
import hashlib
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent
SRC_DIR = REPO_ROOT / "src"
for p in (str(TESTS_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_reconcile import DESIGN_MD, OWNER, REPO, ReconcileFixture, _receipt_done_md  # noqa: E402
from xxn_lite_loop.action_recheck import fold_issue_for_command  # noqa: E402
from xxn_lite_loop.receipt_intent import ReceiptIntentStore  # noqa: E402
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import parse_comment_record, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    find_verified_duplicate_cids,
    load_write_log_entries,
)
from xxn_lite_loop.write_ops import CommitStageError, _sync_labels_and_ledger  # noqa: E402


class TestReconcileRegressions(ReconcileFixture):
    def _add_late_receipt_duplicate(self, issue_ref: str) -> tuple[int, int]:
        forge = FakeForge(self.store_path)
        primary = next(
            c for c in forge.get_issue(issue_ref)["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "receipt:3.1#1"
        )
        record = parse_comment_record(primary)
        assert isinstance(record, dict)
        duplicate = forge.add_comment(
            issue_ref, OWNER, primary["body"].replace(record["at"], "2026-04-20T00:00:08+00:00")
        )
        return primary["id"], duplicate["id"]

    def _rewrite_log_issue_ref(self, comment_id: int, issue_ref: str) -> None:
        entries = self.wl.load_all_entries()
        entry = next(e for e in entries if e["comment_id"] == comment_id)
        entry["issue"] = issue_ref
        self.wl.path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")

    def test_log_store_normalizes_both_append_methods(self) -> None:
        alias_ref = "o/r#01"
        entry = self.wl.append(alias_ref, {"id": 1, "body": "开工"}, {"key": "run:1", "kind": "run"})
        saved = self.wl.append_entry({**entry, "issue": alias_ref, "comment_id": 2})
        self.assertEqual(entry["issue"], "o/r#1")
        self.assertEqual(saved["issue"], "o/r#1")
        self.assertEqual(self.wl.load_all_entries(), [entry, saved])

        opaque_entry = {**entry, "issue": "o/r#custom", "comment_id": 3}
        self.assertEqual(self.wl.append_entry(opaque_entry), opaque_entry)
        self.assertEqual(self.wl.load_issue_entries("o/r#custom"), {3: opaque_entry})

    def test_alias_record_and_close_preserve_canonical_and_historical_logged_comments(self) -> None:
        issue_ref = self._new_issue("AliasedLogWrites")
        self.assertEqual(issue_ref, "o/r#1")
        alias_ref = "o/r#01"
        partner_dir = self.home / "roles" / "搭档"
        patrol_dir = self.home / "roles" / "巡检"
        existing_cids = set(self.wl.load_issue_entries(issue_ref))
        run_md = self._write_md("run-alias", "---\nstate: off\n---\n暂停开工\n")
        for args in (
            ["record", "run", "--issue", alias_ref, "--file", str(run_md)],
            ["close", "--issue", alias_ref, "--result", "暂停", "--reason", "暂停开发"],
        ):
            rc, _, err = self._run_cli(args, cwd=partner_dir)
            self.assertEqual(rc, 0, err)

        new_entries = {e["kind"]: e for e in self.wl.load_all_entries() if e["comment_id"] not in existing_cids}
        self.assertEqual(set(new_entries), {"run", "close"})
        self.assertTrue(all(e["issue"] == issue_ref for e in new_entries.values()), new_entries)
        run_cid = new_entries["run"]["comment_id"]
        close_cid = new_entries["close"]["comment_id"]
        self._rewrite_log_issue_ref(run_cid, alias_ref)
        for ref in (alias_ref, issue_ref):
            entries = self.wl.load_issue_entries(ref)
            self.assertEqual(entries[run_cid]["issue"], alias_ref)
            self.assertEqual(entries[close_cid]["issue"], issue_ref)
            rc, out, err = self._run_cli(["reconcile", "--issue", ref], cwd=partner_dir)
            self.assertEqual(rc, 0, (out, err))
            self.assertEqual(json.loads(out)["issues"][0]["mismatches"], [])
        rc, out, err = self._run_cli(["patrol"], cwd=patrol_dir)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["findings"], [])

        forge = FakeForge(self.store_path)
        issue = forge.get_issue(issue_ref)
        target_cids = {run_cid, close_cid}
        rewritten_bodies = {}
        for comment in issue["comments"]:
            if comment["id"] in target_cids:
                record = parse_comment_record(comment)
                assert isinstance(record, dict)
                body = render_record_comment(issue["title"], {**record, "kind": "ledger", "key": "ledger"}, "台账")
                forge.update_comment(issue_ref, comment["id"], body)
                rewritten_bodies[comment["id"]] = body.encode("utf-8")

        for ref in (alias_ref, issue_ref):
            rc, out, err = self._run_cli(["sync", "--issue", ref], cwd=partner_dir)
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["synced"], [issue_ref])
            comments = FakeForge(self.store_path).get_issue(issue_ref)["comments"]
            self.assertEqual(
                {c["id"]: c["body"].encode("utf-8") for c in comments if c["id"] in target_cids},
                rewritten_bodies,
            )
            rc, out, err = self._run_cli(["reconcile", "--issue", ref], cwd=partner_dir)
            self.assertEqual(rc, 1, (out, err))
            mismatches = json.loads(out)["issues"][0]["mismatches"]
            self.assertCountEqual([m["comment_id"] for m in mismatches], target_cids)
            self.assertTrue(all("改写为 ledger" in m["reason"] for m in mismatches), mismatches)

        rc, out, err = self._run_cli(["patrol"], cwd=patrol_dir)
        self.assertEqual(rc, 0, err)
        finding, = json.loads(out)["findings"]
        self.assertEqual(finding["finding"], "对账不符")
        self.assertCountEqual([m["comment_id"] for m in finding["evidence"]], target_cids)
        comments = FakeForge(self.store_path).get_issue(issue_ref)["comments"]
        self.assertEqual(
            {c["id"]: c["body"].encode("utf-8") for c in comments if c["id"] in target_cids},
            rewritten_bodies,
        )

    def test_duplicate_delivery_uses_historical_alias_and_commits_canonical_ref(self) -> None:
        issue_ref = self._new_issue("AliasedDuplicateLog")
        alias_ref = "o/r#01"
        self._advance_to_close_ready(issue_ref)
        primary_cid, duplicate_cid = self._add_late_receipt_duplicate(issue_ref)
        self._rewrite_log_issue_ref(primary_cid, alias_ref)

        issue = FakeForge(self.store_path).get_issue(issue_ref)
        entries = self.wl.load_all_entries()
        for ref in (alias_ref, issue_ref):
            self.assertEqual(find_verified_duplicate_cids({**issue, "ref": ref}, OWNER, entries), {duplicate_cid})

        rc, out, err = self._run_cli(["patrol", "--issue", alias_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["findings"], [])
        duplicate_entry, = [e for e in self.wl.load_all_entries() if e["comment_id"] == duplicate_cid]
        self.assertEqual(duplicate_entry["issue"], issue_ref)
        self.assertIs(duplicate_entry["duplicate_delivery"], True)
        self.assertEqual(duplicate_entry["primary_comment_id"], primary_cid)

    def test_attack2_ledger_rewrite_is_preserved_byte_for_byte_after_patrol_sync(self) -> None:
        issue_ref = self._new_issue("Attack2Preserve")
        cid = self._tamper_issue(issue_ref, "attack2_ledger")
        assert cid is not None
        before_body = next(
            c["body"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if c["id"] == cid
        )

        rc_pat, out_pat, err_pat = self._run_cli(["patrol", "--issue", issue_ref], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc_pat, 0, err_pat)
        findings = json.loads(out_pat)["findings"]
        self.assertTrue(any(f.get("finding") == "对账不符" for f in findings), findings)

        after_body = next(
            c["body"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if c["id"] == cid
        )
        self.assertEqual(after_body, before_body)

    def test_attack2_preserved_on_leading_zero_alias_sync_and_write_log_oserror(self) -> None:
        issue_ref = self._new_issue("Attack2AliasRef")
        repo_name, num_str = issue_ref.split("#", 1)
        alias_ref = f"{repo_name}#0{num_str}"
        cid = self._tamper_issue(issue_ref, "attack2_ledger")
        assert cid is not None
        before_issue = FakeForge(self.store_path).get_issue(issue_ref)
        before_body = next(c["body"] for c in before_issue["comments"] if c["id"] == cid)
        before_labels = list(before_issue["labels"])

        rc_sync, out_sync, err_sync = self._run_cli(
            ["sync", "--issue", alias_ref], cwd=self.home / "roles" / "搭档"
        )
        self.assertEqual(rc_sync, 0, err_sync)
        self.assertEqual(json.loads(out_sync)["synced"], [issue_ref])
        after_alias_body = next(
            c["body"] for c in FakeForge(self.store_path).get_issue(issue_ref)["comments"] if c["id"] == cid
        )
        self.assertEqual(after_alias_body, before_body)

        with mock.patch.object(JsonlWriteLogStore, "load_all_entries", side_effect=OSError("EIO")):
            with self.assertRaises(CommitStageError) as ctx:
                _sync_labels_and_ledger(FakeForge(self.store_path), alias_ref, OWNER, write_log=self.wl)
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertEqual(ctx.exception.stage, "B")
        self.assertEqual(ctx.exception.issue_ref, issue_ref)

        with mock.patch.object(JsonlWriteLogStore, "load_all_entries", side_effect=OSError("EIO")):
            rc_err, _, err_msg = self._run_cli(["sync", "--issue", alias_ref], cwd=self.home / "roles" / "搭档")
        self.assertNotEqual(rc_err, 0)
        self.assertIn("EIO", err_msg)

        after_err_issue = FakeForge(self.store_path).get_issue(issue_ref)
        after_err_body = next(c["body"] for c in after_err_issue["comments"] if c["id"] == cid)
        self.assertEqual(after_err_body, before_body)
        self.assertEqual(after_err_issue["labels"], before_labels)

    def test_cmd_receipt_ignores_forged_unlogged_void_on_running_brief_and_stopped_record(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("ReceiptForgedVoidBrief")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info = json.loads(out)
        brief_dir = Path(brief_info["workdir"])
        brief_dir.mkdir(parents=True, exist_ok=True)
        fq_brief = f"{issue_ref}:{brief_info['key']}"

        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        brief_c = next(
            c
            for c in iss["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == brief_info["key"]
        )
        forged_void_brief = {
            "v": 1,
            "kind": "void",
            "key": f"void:{brief_c['id']}",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "comment": int(brief_c["id"]),
            "reason": "伪造作废简报",
            "at": "2026-01-01T00:00:00Z",
        }
        forge.add_comment(issue_ref, OWNER, render_record_comment("ReceiptForgedVoidBrief", forged_void_brief, "伪造"))

        rcpt_md = self._write_md("rcpt_forged_void_brief", _receipt_done_md())
        rc_r, _, err_r = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(rcpt_md)], cwd=brief_dir)
        self.assertEqual(rc_r, 0, err_r)
        fresh = FakeForge(self.store_path).get_issue(issue_ref)
        rcpt_rec = next(
            r
            for c in fresh["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "receipt:1#1"
        )
        self.assertNotEqual(rcpt_rec.get("late"), True)

        issue_ref2 = self._new_issue("ReceiptForgedVoidStopped")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref2, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act2 = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act2["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info2 = json.loads(out)
        brief_dir2 = Path(brief_info2["workdir"])
        brief_dir2.mkdir(parents=True, exist_ok=True)
        fq_brief2 = f"{issue_ref2}:{brief_info2['key']}"

        forge2 = FakeForge(self.store_path)
        forge2.set_session(fq_brief2, state="exited", exit_reason="crashed")
        rc, _, err = self._run_cli(["patrol", "--issue", issue_ref2, "--ignore-grace"], cwd=self.home / "roles" / "巡检")
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run_cli(["next", "--issue", issue_ref2, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        stop_act2 = next(a for a in json.loads(out)["actions"] if a["type"] == "结束会话")
        rc, _, err = self._run_cli(["stop", "--action", stop_act2["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)

        forge2 = FakeForge(self.store_path)
        iss2 = forge2.get_issue(issue_ref2)
        stopped_c = next(
            c
            for c in iss2["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("kind") == "stopped"
        )
        forged_void_stop = {
            "v": 1,
            "kind": "void",
            "key": f"void:{stopped_c['id']}",
            "by": "搭档",
            "stage": "",
            "refs": [],
            "comment": int(stopped_c["id"]),
            "reason": "伪造作废stopped",
            "at": "2026-01-01T00:00:00Z",
        }
        forge2.add_comment(issue_ref2, OWNER, render_record_comment("ReceiptForgedVoidStopped", forged_void_stop, "伪造"))

        rc_blocked, _, err_blocked = self._run_cli(
            ["receipt", "--brief", fq_brief2, "--file", str(rcpt_md)], cwd=brief_dir2
        )
        self.assertEqual(rc_blocked, 1)
        self.assertIn("stopped", err_blocked)

    def test_loop_reconcile_explicit_issue_without_loop_label_or_wrong_owner_fails(self) -> None:
        issue_ref = self._new_issue("ReconcileMissingLabel")
        self._tamper_issue(issue_ref, "attack1_strip")
        forge = FakeForge(self.store_path)
        iss_raw = forge.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        iss_raw["labels"] = [lb for lb in iss_raw["labels"] if lb != "loop"]
        forge.save()

        rc, out, err = self._run_cli(["reconcile", "--issue", issue_ref], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc, 1, err)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertEqual(data["skipped_issue"], issue_ref)

        issue_ref2 = self._new_issue("ReconcileWrongOwner")
        forge2 = FakeForge(self.store_path)
        iss_raw2 = forge2.data["repos"][REPO]["issues"][issue_ref2.split("#", 1)[1]]
        iss_raw2["assignees"] = ["bob"]
        forge2.save()

        rc2, out2, err2 = self._run_cli(["reconcile", "--issue", issue_ref2], cwd=self.home / "roles" / "搭档")
        self.assertEqual(rc2, 1, err2)
        data2 = json.loads(out2)
        self.assertFalse(data2["ok"])
        self.assertEqual(data2["skipped_issue"], issue_ref2)

    def test_patrol_deduplicates_pre_upgrade_reconcile_evidence_without_category(self) -> None:
        issue_ref = self._new_issue("PatrolDedupUpgrade")
        self._tamper_issue(issue_ref, "body_tamper")
        patrol_dir = self.home / "roles" / "巡检"
        forge = FakeForge(self.store_path)
        iss = forge.get_issue(issue_ref)
        actual_hash = hashlib.sha256(str(iss["body"]).encode("utf-8")).hexdigest()[:12]
        folded_pre = fold_issue_for_command(iss, OWNER, write_log=self.wl)
        assert folded_pre.design is not None
        legacy_evidence = [
            {
                "target": "body",
                "reason": f"issue 正文摘要（{actual_hash}）与最新有效设计记录（{folded_pre.design.get('hash')}）不符",
            }
        ]
        legacy_patrol = {
            "v": 1,
            "kind": "patrol",
            "key": "patrol:issue:对账不符:1",
            "by": "巡检",
            "stage": "",
            "refs": [],
            "finding": "对账不符",
            "target": "issue",
            "evidence": legacy_evidence,
            "at": "2026-01-01T00:00:00Z",
        }
        c_leg = forge.add_comment(issue_ref, OWNER, render_record_comment("PatrolDedupUpgrade", legacy_patrol, "旧版巡检"))
        self.wl.append(issue_ref, c_leg, legacy_patrol)

        rc, out, err = self._run_cli(["patrol", "--issue", issue_ref], cwd=patrol_dir)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["findings"], [])

    def test_ordinary_cmd_close_reports_duplicate_state_on_each_write_lock_failure(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("OrdinaryCloseLockErr")
        close_key = self._advance_to_close_ready(issue_ref)

        _, duplicate_cid = self._add_late_receipt_duplicate(issue_ref)
        cmd = ["close", "--action", close_key]
        real_write_session = JsonlWriteLogStore.write_session
        forge_before = self.store_path.read_bytes()

        for failed_session, expected_committed in ((1, []), (2, [duplicate_cid])):
            with self.subTest(failed_session=failed_session):
                calls = 0

                def fail_write_session(store: JsonlWriteLogStore):
                    nonlocal calls
                    calls += 1
                    if calls == failed_session:
                        raise PermissionError("lock denied")
                    return real_write_session(store)

                with mock.patch.object(JsonlWriteLogStore, "write_session", fail_write_session):
                    rc, out, err = self._run_cli(cmd, cwd=sched)
                self.assertEqual(calls, failed_session)
                self.assertEqual(rc, 4, err)
                payload = json.loads(out)
                self.assertEqual(payload["exit_code"], 4)
                self.assertEqual(payload["stage"], "B")
                self.assertEqual(payload["committed_duplicate_ids"], expected_committed)
                self.assertIn("lock denied", payload["error"])
                self.assertIn(f"loop sync --issue {issue_ref}", payload["recovery"])
                self.assertEqual(self.store_path.read_bytes(), forge_before)
                self.assertEqual(duplicate_cid in self.wl.load_issue_entries(issue_ref), bool(expected_committed))

        rc, _, err = self._run_cli(cmd, cwd=sched)
        self.assertEqual(rc, 0, err)
        entries = self.wl.load_all_entries()
        self.assertEqual(sum(e["comment_id"] == duplicate_cid for e in entries), 1)
        self.assertEqual(sum(e["kind"] == "close" for e in entries), 1)

    def test_close_step_commit_pending_duplicates_lock_oserror_returns_stage_b_rc4(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("CloseStepLockErr")
        close_key = self._advance_to_close_ready(issue_ref)
        rc, _, err = self._run_cli(["close", "--action", close_key], cwd=sched)
        self.assertEqual(rc, 0, err)

        self._add_late_receipt_duplicate(issue_ref)

        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        step_act = next(a for a in json.loads(out)["actions"] if a["type"] == "收尾步骤" and a["step"] == "close_issue")

        with mock.patch.object(JsonlWriteLogStore, "write_session", side_effect=PermissionError("lock denied")):
            rc_err, out_err, _ = self._run_cli(["close", "--action", step_act["key"]], cwd=sched)
        self.assertEqual(rc_err, 4)
        payload = json.loads(out_err)
        self.assertEqual(payload["exit_code"], 4)
        self.assertEqual(payload["stage"], "B")
        self.assertIn("loop sync --issue", payload["recovery"])
        self.assertEqual(FakeForge(self.store_path).get_issue(issue_ref)["state"], "open")

    def test_write_log_open_eio_is_not_mistaken_for_a_missing_log(self) -> None:
        self.assertEqual(self.wl.load_all_entries(), [])
        self.wl.verify_writable()
        issue_ref = self._new_issue("PatrolLogEIO")
        log_path = self.wl.path.resolve()
        original_open = Path.open
        original_exists = Path.exists
        eio = OSError(errno.EIO, "EIO", str(log_path))
        before = self.store_path.read_bytes()

        def open_with_eio(path: Path, *args: Any, **kwargs: Any):
            if path.resolve() == log_path:
                raise eio
            return original_open(path, *args, **kwargs)

        def exists_on_python_314(path: Path, *args: Any, **kwargs: Any) -> bool:
            return False if path.resolve() == log_path else original_exists(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "exists", exists_on_python_314),
            mock.patch.object(Path, "open", open_with_eio),
        ):
            for read_log in (
                self.wl.load_all_entries,
                self.wl.verify_writable,
                lambda: load_write_log_entries(write_log=self.wl),
            ):
                with self.assertRaises(OSError) as ctx:
                    read_log()
                self.assertIs(ctx.exception, eio)

            with self.assertRaises(CommitStageError) as ctx:
                _sync_labels_and_ledger(FakeForge(self.store_path), issue_ref, OWNER, write_log=self.wl)
            self.assertEqual(ctx.exception.exit_code, 4)
            self.assertEqual(ctx.exception.stage, "B")
            self.assertIs(ctx.exception.cause, eio)

            for cmd, role in (("patrol", "巡检"), ("sync", "搭档")):
                rc, _, err = self._run_cli([cmd, "--issue", issue_ref], cwd=self.home / "roles" / role)
                self.assertNotEqual(rc, 0)
                self.assertIn("EIO", err)
                if cmd == "patrol":
                    self.assertEqual(rc, 1, err)
        self.assertEqual(self.store_path.read_bytes(), before)

        rc_nx, out_nx, err_nx = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=self.home / "roles" / "调度")
        self.assertEqual(rc_nx, 0, err_nx)
        self.assertTrue(any(a["type"] == "开会话" for a in json.loads(out_nx)["actions"]))

    def test_cmd_receipt_uncertain_readback_write_log_oserror_returns_stage_b_rc4(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("ReceiptReadbackEIO")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info = json.loads(out)
        brief_dir = Path(brief_info["workdir"])
        brief_dir.mkdir(parents=True, exist_ok=True)
        fq_brief = f"{issue_ref}:{brief_info['key']}"

        rcpt_md = self._write_md("rcpt_readback_eio", _receipt_done_md())
        forge = FakeForge(self.store_path)
        forge.inject_fault("add_comment", error="network", sent=True, match_issue=issue_ref, match_key="receipt:1#1")

        orig_load_all = JsonlWriteLogStore.load_all_entries
        orig_add_comment = FakeForge.add_comment
        add_comment_attempted = {"flag": False}

        def _tracking_add_comment(self_forge: Any, *args: Any, **kwargs: Any) -> Any:
            add_comment_attempted["flag"] = True
            return orig_add_comment(self_forge, *args, **kwargs)

        def _failing_after_post(self_store: JsonlWriteLogStore) -> list[dict[str, Any]]:
            if add_comment_attempted["flag"]:
                raise OSError("EIO during readback")
            return orig_load_all(self_store)

        with mock.patch.object(FakeForge, "add_comment", _tracking_add_comment), mock.patch.object(
            JsonlWriteLogStore, "load_all_entries", _failing_after_post
        ):
            rc_err, out_err, _ = self._run_cli(["receipt", "--brief", fq_brief, "--file", str(rcpt_md)], cwd=brief_dir)

        self.assertTrue(add_comment_attempted["flag"])
        self.assertEqual(rc_err, 4)
        payload = json.loads(out_err)
        self.assertEqual(payload["exit_code"], 4)
        self.assertEqual(payload["stage"], "B")
        self.assertEqual(payload["state"], "delivery_unknown")
        self.assertIn("loop sync --issue", payload["recovery"])

    def test_real_receipt_intent_fault_injection_tampered_comment_never_exempted(self) -> None:
        sched = self.home / "roles" / "调度"
        issue_ref = self._new_issue("RealInflightTamper")
        rc, out, err = self._run_cli(["next", "--issue", issue_ref, "--json"], cwd=sched)
        self.assertEqual(rc, 0, err)
        open_act = next(a for a in json.loads(out)["actions"] if a["type"] == "开会话")
        rc, out, err = self._run_cli(["brief", "--action", open_act["key"]], cwd=sched)
        self.assertEqual(rc, 0, err)
        brief_info = json.loads(out)
        brief_dir = Path(brief_info["workdir"])
        brief_dir.mkdir(parents=True, exist_ok=True)
        fq_brief = f"{issue_ref}:{brief_info['key']}"

        rcpt_md = self._write_md("rcpt_real_inflight", _receipt_done_md())
        design_md = self._write_md("design_real_inflight", DESIGN_MD + "\n补充细节\n")
        forge = FakeForge(self.store_path)
        forge.inject_fault("add_comment", error="network", sent=True, match_issue=issue_ref, match_key="receipt:1#1")
        rc_int, _, _ = self._run_cli(
            ["receipt", "--brief", fq_brief, "--file", str(rcpt_md), "--design-file", str(design_md)],
            cwd=brief_dir,
        )
        self.assertEqual(rc_int, 3)

        forge2 = FakeForge(self.store_path)
        iss_raw = forge2.data["repos"][REPO]["issues"][issue_ref.split("#", 1)[1]]
        des_c = next(
            c
            for c in iss_raw["comments"]
            if isinstance(r := parse_comment_record(c), dict) and r.get("key") == "design:v2"
        )
        des_c["body"] += "\n外部篡改在途设计"
        forge2.save()

        intent_store = ReceiptIntentStore(fallback_dir=self.home)
        report = reconcile_issue(
            FakeForge(self.store_path).get_issue(issue_ref),
            OWNER,
            write_log=self.wl,
            forge=forge2,
            config=self.config,
            intent_store=intent_store,
            check_body=True,
        )
        self.assertFalse(report.ok)
        self.assertTrue(any(m.get("comment_id") == int(des_c["id"]) for m in report.mismatches), report.mismatches)


if __name__ == "__main__":
    unittest.main()
