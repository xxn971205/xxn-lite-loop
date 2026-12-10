"""Regression tests for Issue #82: canonical issue-body hashing across GitLab 14.0.12 trailing-newline stripping and CRLF."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_cli  # noqa: E402
from xxn_lite_loop import store as store_mod  # noqa: E402
from xxn_lite_loop.body_hash import (  # noqa: E402
    LEGACY_MAX_TRAILING_LF,
    canonicalize_issue_body,
    issue_body_matches_hash,
    issue_body_matches_sha256,
    issue_body_sha256,
)
from xxn_lite_loop.design_validate import (  # noqa: E402
    compute_design_hashes,
    resolve_design_hashes,
)
from xxn_lite_loop.engine import default_baseline_branch, default_work_branch, default_workdir, fold_issue  # noqa: E402
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.ledger_sync import build_expected_ledger_view  # noqa: E402
from xxn_lite_loop.receipt_bundle import _compute_bundle_digest  # noqa: E402
from xxn_lite_loop.receipt_intent import (  # noqa: E402
    ReceiptIntentStore,
    intent_body_mutated,
    verify_intent_body_integrity,
)
from xxn_lite_loop.reconcile import reconcile_issue  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, comment_semantic_hash  # noqa: E402

OWNER = "alice"
REPO = "org/app"

VALID_DESIGN_POSIX = """# 需求：GitLab 末尾换行兼容

## 需求目标
验证 GitLab 14.0.12 剥离正文末尾换行时不对账误报，同时保持真实篡改 100% 检出。

## 范围
### 做
- 统一规范化正文摘要计算与核对

### 不做
- 放宽任何非末尾换行的内容改动检测

## 验收标准
- AC-1 GitLab 剥离末尾换行后对账与合入正常通过

## 测试期望
| 编号 | 场景 | 输入或步骤 | 期望结果 | 在哪测 | 对应 AC |
| --- | --- | --- | --- | --- | --- |
| TE-1 | 末尾换行剥离与篡改反例 | 剥离末尾换行后执行对账；再做单字符改动 | 剥离通过、篡改必拦 | 单元测试 | AC-1 |

## 阶段拆分
| 编号 | 任务 | 完成判定 | 仓库 |
| --- | --- | --- | --- |
| S-1 | 统一正文规范化与回归验证 | 单测与门禁全绿 | org/app |

## 涉及仓库
- 主仓：org/app
"""


class GitLab14StripForge(FakeForge):
    """FakeForge simulating GitLab 14.0.12 PUT /issues/:iid silently stripping trailing LF."""

    def update_issue(self, issue_ref: str, *, body: str | None = None, **kwargs: Any) -> dict[str, Any]:
        stripped_body = body.rstrip("\n") if body is not None else None
        return super().update_issue(issue_ref, body=stripped_body, **kwargs)


class TestIssueBodyCanonicalization(unittest.TestCase):
    def test_canonicalize_and_hashes_handle_trailing_newlines_and_line_endings(self) -> None:
        base_no_nl = VALID_DESIGN_POSIX.rstrip("\n")
        variants = [
            base_no_nl,
            base_no_nl + "\n",
            base_no_nl + "\n\n\n",
            base_no_nl.replace("\n", "\r\n"),
            base_no_nl.replace("\n", "\r\n") + "\r\n",
            base_no_nl.replace("\n", "\r") + "\r",
            base_no_nl + "\r\n\n",
        ]
        expected_canon = base_no_nl
        expected_sha = hashlib.sha256(expected_canon.encode("utf-8")).hexdigest()
        expected_hashes = compute_design_hashes(expected_canon)

        for v in variants:
            self.assertEqual(canonicalize_issue_body(v), expected_canon)
            self.assertEqual(issue_body_sha256(v), expected_sha)
            self.assertEqual(compute_design_hashes(v), expected_hashes)
            self.assertTrue(issue_body_matches_sha256(v, expected_sha))
            self.assertTrue(issue_body_matches_hash(v, expected_hashes[0]))

        # Legacy trailing-LF digests (1..LEGACY_MAX_TRAILING_LF) still match stripped / CRLF variants
        for n_lf in range(1, LEGACY_MAX_TRAILING_LF + 1):
            legacy_sha = hashlib.sha256((base_no_nl + ("\n" * n_lf)).encode("utf-8")).hexdigest()
            for v in variants:
                self.assertTrue(issue_body_matches_sha256(v, legacy_sha))
                self.assertTrue(issue_body_matches_hash(v, legacy_sha[:12]))

    def test_real_tampering_always_changes_digest_and_fails_match(self) -> None:
        base_no_nl = VALID_DESIGN_POSIX.rstrip("\n")
        canonical_sha = issue_body_sha256(VALID_DESIGN_POSIX)
        legacy_sha = hashlib.sha256(VALID_DESIGN_POSIX.encode("utf-8")).hexdigest()

        tampered_cases = {
            "trailing_space_no_nl": base_no_nl + " ",
            "trailing_space_before_nl": base_no_nl + " \n",
            "trailing_tab": base_no_nl + "\t\n",
            "trailing_blank_line_with_space": base_no_nl + "\n \n",
            "leading_blank_line": "\n" + VALID_DESIGN_POSIX,
            "interior_blank_line": VALID_DESIGN_POSIX.replace("\n## 范围", "\n\n## 范围"),
            "punctuation_change": VALID_DESIGN_POSIX.replace("。", "."),
            "single_char_delete": VALID_DESIGN_POSIX.replace("AC-1", "AC-"),
            "appended_word": VALID_DESIGN_POSIX + "\n私改",
        }
        for label, tampered in tampered_cases.items():
            with self.subTest(tamper=label):
                self.assertNotEqual(issue_body_sha256(tampered), canonical_sha)
                self.assertFalse(issue_body_matches_sha256(tampered, canonical_sha))
                self.assertFalse(issue_body_matches_hash(tampered, canonical_sha[:12]))
                self.assertFalse(issue_body_matches_sha256(tampered, legacy_sha))
                self.assertFalse(issue_body_matches_hash(tampered, legacy_sha[:12]))

        # Invalid/malformed expected hashes fail closed
        for bad in (None, "", "short", "0" * 11, "0" * 13, "0" * 63, 123):
            self.assertFalse(issue_body_matches_hash(VALID_DESIGN_POSIX, bad))
            self.assertFalse(issue_body_matches_sha256(VALID_DESIGN_POSIX, bad))

    def test_body_hash_module_is_python311_syntax_compatible(self) -> None:
        src = (SRC_DIR / "xxn_lite_loop" / "body_hash.py").read_text(encoding="utf-8")
        ast.parse(src, filename="body_hash.py", feature_version=(3, 11))

    def test_resolve_design_hashes_preserves_legacy_split_hashes_across_trailing_lf_upgrade(self) -> None:
        legacy_raw_hash = hashlib.sha256(VALID_DESIGN_POSIX.encode("utf-8")).hexdigest()[:12]
        prev = {"hash": legacy_raw_hash, "design_hash": "1111aaaa2222", "te_hash": "3333bbbb4444"}
        canon_full = issue_body_sha256(VALID_DESIGN_POSIX)[:12]

        # Re-submitting identical body (or stripped / CRLF variant) upgrades full_hash and preserves split hashes
        for same_body in (
            VALID_DESIGN_POSIX,
            VALID_DESIGN_POSIX.rstrip("\n"),
            VALID_DESIGN_POSIX.replace("\n", "\r\n"),
        ):
            got_full, got_d, got_t = resolve_design_hashes(same_body, prev_design=prev)
            self.assertEqual((got_full, got_d, got_t), (canon_full, "1111aaaa2222", "3333bbbb4444"))

        # Real edit must NOT preserve legacy split hashes
        edited = VALID_DESIGN_POSIX + "\n新增一行\n"
        e_full, e_d, e_t = resolve_design_hashes(edited, prev_design=prev)
        self.assertEqual((e_full, e_d, e_t), compute_design_hashes(edited))
        self.assertNotEqual(e_d, "1111aaaa2222")


class TestGitLab14BodyHashEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "loop-home"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "forge.json"
        self.config_path = self.root / "config.json"
        self.config: dict[str, Any] = {"owner": OWNER, "repos": [REPO], "_repos_source": "explicit"}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.wl = JsonlWriteLogStore(path=self.home / "write-log.jsonl")
        self.forge = GitLab14StripForge(self.store_path)

    def _run_cli(self, argv: list[str], *, cwd: Path, forge_cls: type[FakeForge] = GitLab14StripForge) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf, err_buf = io.StringIO(), io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                with mock.patch.object(store_mod, "FakeForge", forge_cls):
                    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                        rc = loop_cli.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _seed_intake_issue(self, title: str, body: str = "初始草稿\n") -> str:
        iss = self.forge.create_issue(REPO, title, body, OWNER, labels=["loop"])
        ref = iss["ref"]
        rec = {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"},
            "at": "2026-04-01T00:00:00Z",
        }
        c = self.forge.add_comment(ref, render_record_comment(title, rec, "立项"), author=OWNER)
        self.wl.append(ref, c, rec)
        return ref

    def test_loop_design_and_reconcile_pass_when_gitlab14_strips_trailing_lf_and_catch_real_tamper(self) -> None:
        ref = self._seed_intake_issue("GitLab14Design")
        design_file = self.root / "design.md"
        design_file.write_text(VALID_DESIGN_POSIX, encoding="utf-8")

        rc, out, err = self._run_cli(
            ["design", "--issue", ref, "--file", str(design_file)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, err)
        res = json.loads(out)

        # Verify GitLab 14.0.12 actually stripped the trailing '\n'
        self.forge.refresh()
        iss = self.forge.get_issue(ref)
        self.assertEqual(len(iss["body"]), len(VALID_DESIGN_POSIX) - 1)
        self.assertFalse(iss["body"].endswith("\n"))
        self.assertEqual(res["hash"], issue_body_sha256(VALID_DESIGN_POSIX)[:12])

        # Ledger view body_hash matches canonical full_hash
        folded = fold_issue(iss, OWNER)
        _, ledger_rec, _, _, _ = build_expected_ledger_view(iss, folded, fallback_dir=self.home)
        self.assertEqual(ledger_rec["body_hash"], res["hash"])

        # Reconcile passes with body_hash=pass
        rep = reconcile_issue(iss, OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True)
        self.assertTrue(rep.ok, rep.mismatches)
        self.assertEqual(rep.checks["body_hash"], "pass")

        # Platform returning CRLF line endings also passes reconcile
        FakeForge(self.store_path).update_issue(ref, body=VALID_DESIGN_POSIX.replace("\n", "\r\n"))
        self.forge.refresh()
        iss_crlf = self.forge.get_issue(ref)
        rep_crlf = reconcile_issue(iss_crlf, OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True)
        self.assertTrue(rep_crlf.ok, rep_crlf.mismatches)
        self.assertEqual(rep_crlf.checks["body_hash"], "pass")

        # Real tampering (even a single trailing space or interior blank line) MUST fail body_hash!
        for label, tampered in (
            ("trailing_space", iss["body"] + " "),
            ("interior_blank_line", iss["body"].replace("\n## 范围", "\n\n## 范围")),
            ("punctuation_edit", iss["body"].replace("。", ".")),
        ):
            with self.subTest(tamper=label):
                FakeForge(self.store_path).update_issue(ref, body=tampered)
                iss_bad = FakeForge(self.store_path).get_issue(ref)
                rep_bad = reconcile_issue(iss_bad, OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True)
                self.assertFalse(rep_bad.ok)
                self.assertEqual(rep_bad.checks["body_hash"], "fail")
                self.assertTrue(any(m.get("category") == "body_hash" for m in rep_bad.mismatches))

    def test_legacy_pre_hotfix_gitlab14_issue_passes_reconcile_while_still_catching_tamper(self) -> None:
        """Exact reproduction of lite-loop-drill#2: legacy design:v1 hashed with trailing '\\n',
        while GitLab 14.0.12 stored body without trailing '\\n'."""
        stripped_body = VALID_DESIGN_POSIX.rstrip("\n")
        legacy_hash = hashlib.sha256(VALID_DESIGN_POSIX.encode("utf-8")).hexdigest()[:12]
        stripped_hash = hashlib.sha256(stripped_body.encode("utf-8")).hexdigest()[:12]
        self.assertNotEqual(legacy_hash, stripped_hash)

        ref = self._seed_intake_issue("LegacyGitLab14", body=stripped_body)
        d_rec = {
            "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "origin": "design.md", "hash": legacy_hash, "missing": [],
            "at": "2026-04-01T00:01:00Z",
        }
        c = self.forge.add_comment(ref, render_record_comment("LegacyGitLab14", d_rec, "设计 v1"), author=OWNER)
        self.wl.append(ref, c, d_rec)

        iss = self.forge.get_issue(ref)
        rep = reconcile_issue(iss, OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True)
        self.assertTrue(rep.ok, rep.mismatches)
        self.assertEqual(rep.checks["body_hash"], "pass")

        # Real tamper on the legacy issue MUST still fail body_hash!
        FakeForge(self.store_path).update_issue(ref, body=stripped_body + " ")
        rep_bad = reconcile_issue(
            FakeForge(self.store_path).get_issue(ref),
            OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True,
        )
        self.assertFalse(rep_bad.ok)
        self.assertEqual(rep_bad.checks["body_hash"], "fail")

    def test_receipt_resume_and_inflight_reconcile_under_gitlab14_trailing_lf_strip(self) -> None:
        old_design_body = "# 旧草稿\n"
        ref = self._seed_intake_issue("ReceiptResumeGL14", body=old_design_body)
        old_design_rec = {
            "v": 1, "kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "origin": "init.md", "hash": issue_body_sha256(old_design_body)[:12], "missing": ["需求目标"],
            "at": "2026-04-01T00:00:30Z",
        }
        c_d1 = self.forge.add_comment(ref, render_record_comment("ReceiptResumeGL14", old_design_rec, "设计 v1"), author=OWNER)
        self.wl.append(ref, c_d1, old_design_rec)
        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "定型", "stages": [
                {"id": "1", "name": "需求整理", "task": "整理需求并出设计", "done_when": ["C1"]},
                {"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]},
            ],
            "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False,
            "at": "2026-04-01T00:01:00Z",
        }
        c_plan = self.forge.add_comment(ref, render_record_comment("ReceiptResumeGL14", plan_rec, "规划"), author=OWNER)
        self.wl.append(ref, c_plan, plan_rec)
        run_rec = {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-04-01T00:02:00Z",
        }
        c_run = self.forge.add_comment(ref, render_record_comment("ReceiptResumeGL14", run_rec, "开工"), author=OWNER)
        self.wl.append(ref, c_run, run_rec)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            wd_str = default_workdir(self.forge.get_issue(ref), "1", 1)
        assert isinstance(wd_str, str)
        work_dir = Path(wd_str)
        work_dir.mkdir(parents=True, exist_ok=True)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
            "refs": [], "title": "ReceiptResumeGL14·需求整理", "session": "阶段",
            "workdir": str(work_dir), "done_when": ["C1"], "at": "2026-04-01T00:03:00Z",
        }
        c_brief = self.forge.add_comment(ref, render_record_comment("ReceiptResumeGL14", brief_rec, "简报"), author=OWNER)
        self.wl.append(ref, c_brief, brief_rec)

        design_file = work_dir / "design.md"
        design_file.write_text(VALID_DESIGN_POSIX, encoding="utf-8")
        rcpt_file = work_dir / "receipt.md"
        rcpt_file.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n阶段 1 完成\n",
            encoding="utf-8",
        )
        fq_brief = f"{ref}:brief:1#1"

        # Inject network failure right after body update (when posting design:v2 comment)
        self.forge.inject_fault("add_comment", error="network", sent=False, match_key="design:v2")
        rc1, _, err1 = self._run_cli(
            ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
            cwd=work_dir,
        )
        self.assertEqual(rc1, 3, err1)

        # Platform now stores stripped body while design:v2 has not landed yet
        self.forge.refresh()
        mid_issue = self.forge.get_issue(ref)
        self.assertEqual(mid_issue["body"], VALID_DESIGN_POSIX.rstrip("\n"))

        # In-flight reconcile with prior design:v1 must trust the stripped in-flight body
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            rep_inflight = reconcile_issue(
                mid_issue,
                OWNER,
                write_log=self.wl,
                forge=self.forge,
                config=self.config,
                intent_store=ReceiptIntentStore(fallback_dir=self.home),
                check_body=True,
            )
            intent_store = ReceiptIntentStore(fallback_dir=self.home)
            intent = intent_store.load(fq_brief)
        self.assertTrue(rep_inflight.ok, rep_inflight.mismatches)
        self.assertEqual(rep_inflight.checks["body_hash"], "pass")

        # Verify intent_body_mutated and verify_intent_body_integrity pass on stripped body
        assert intent is not None
        self.assertTrue(intent_body_mutated(intent, mid_issue))
        ok_int, err_int = verify_intent_body_integrity(intent, mid_issue, require_target=True)
        self.assertTrue(ok_int, err_int)

        # Even if tampered by 1 space during interruption, verify_intent_body_integrity MUST fail
        ok_bad, _ = verify_intent_body_integrity(intent, {**mid_issue, "body": mid_issue["body"] + " "}, require_target=True)
        self.assertFalse(ok_bad)

        # Resume completes cleanly with ZERO duplicate update_issue(body=...) calls!
        body_updates = {"n": 0}
        orig_update = GitLab14StripForge.update_issue

        def _counting_update(self_f: GitLab14StripForge, issue_ref: str, *, body: str | None = None, **kw: Any) -> dict[str, Any]:
            if body is not None:
                body_updates["n"] += 1
            return orig_update(self_f, issue_ref, body=body, **kw)

        with mock.patch.object(GitLab14StripForge, "update_issue", new=_counting_update):
            rc2, out2, err2 = self._run_cli(
                ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                cwd=work_dir,
            )
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(body_updates["n"], 0, "Resume must recognize GitLab-stripped body and avoid duplicate PUT")
        self.assertIn("新记", out2)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            self.assertIsNone(ReceiptIntentStore(fallback_dir=self.home).load(fq_brief))

        # Post-resume reconcile passes cleanly
        self.forge.refresh()
        final_issue = self.forge.get_issue(ref)
        rep = reconcile_issue(final_issue, OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True)
        self.assertTrue(rep.ok, rep.mismatches)
        self.assertEqual(rep.checks["body_hash"], "pass")

    def test_legacy_intent_compatibility_and_no_false_mutated_on_trailing_lf_only_diff(self) -> None:
        old_body = "# 旧正文\n"
        new_body = "# 新正文\n"
        legacy_old_sha = hashlib.sha256(old_body.encode("utf-8")).hexdigest()
        legacy_new_sha = hashlib.sha256(new_body.encode("utf-8")).hexdigest()

        legacy_intent = {
            "body_updated": False,
            "expected_old_body_sha256": legacy_old_sha,
            "target_body_sha256": legacy_new_sha,
            "design_short_hash": legacy_new_sha[:12],
        }
        # GitLab stripped trailing '\n' on platform -> still recognized as mutated & valid!
        stripped_new_issue = {"body": new_body.rstrip("\n")}
        self.assertTrue(intent_body_mutated(legacy_intent, stripped_new_issue))
        ok_leg, err_leg = verify_intent_body_integrity(legacy_intent, stripped_new_issue, require_target=True)
        self.assertTrue(ok_leg, err_leg)

        # Tampered body fails closed on legacy intent too
        ok_tamper, _ = verify_intent_body_integrity(legacy_intent, {"body": new_body.rstrip("\n") + " "}, require_target=True)
        self.assertFalse(ok_tamper)

        # If old_sha and target_sha differ ONLY by trailing newline while body_updated=False,
        # intent_body_mutated must NOT falsely report mutation!
        trailing_only_intent = {
            "body_updated": False,
            "expected_old_body_sha256": legacy_old_sha,
            "target_body_sha256": issue_body_sha256(old_body),
            "design_short_hash": issue_body_sha256(old_body)[:12],
        }
        self.assertFalse(intent_body_mutated(trailing_only_intent, {"body": old_body}))

    def _seed_stage1_for_receipt(self, title: str, initial_body: str) -> tuple[str, Path, Path, Path, str]:
        ref = self._seed_intake_issue(title, body=initial_body)
        plan_rec = {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "version": 1, "tier": "定型", "stages": [
                {"id": "1", "name": "需求整理", "task": "整理需求并出设计", "done_when": ["C1"]},
                {"id": "3.1", "name": "交付", "task": "交付", "done_when": ["C1"]},
            ],
            "gates": {"进入阶段交付": "自动"}, "confirm": {"确认开工": "关", "合并进基线": "关"}, "retro": False,
            "at": "2026-04-01T00:01:00Z",
        }
        c_plan = self.forge.add_comment(ref, render_record_comment(title, plan_rec, "规划"), author=OWNER)
        self.wl.append(ref, c_plan, plan_rec)
        run_rec = {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "state": "on", "at": "2026-04-01T00:02:00Z",
        }
        c_run = self.forge.add_comment(ref, render_record_comment(title, run_rec, "开工"), author=OWNER)
        self.wl.append(ref, c_run, run_rec)
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            wd_str = default_workdir(self.forge.get_issue(ref), "1", 1)
        assert isinstance(wd_str, str)
        work_dir = Path(wd_str)
        work_dir.mkdir(parents=True, exist_ok=True)
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1,
            "refs": [], "title": f"{title}·需求整理", "session": "阶段",
            "workdir": str(work_dir), "done_when": ["C1"], "at": "2026-04-01T00:03:00Z",
        }
        c_brief = self.forge.add_comment(ref, render_record_comment(title, brief_rec, "简报"), author=OWNER)
        self.wl.append(ref, c_brief, brief_rec)
        design_file = work_dir / "design.md"
        design_file.write_text(VALID_DESIGN_POSIX, encoding="utf-8")
        rcpt_file = work_dir / "receipt.md"
        rcpt_file.write_text(
            "---\nstatus: 完成\nchecks:\n  - id: C1\n    ok: true\n    evidence: ok\n---\n阶段 1 完成\n",
            encoding="utf-8",
        )
        return ref, work_dir, design_file, rcpt_file, f"{ref}:brief:1#1"

    def test_r1_b1_cross_version_legacy_inflight_receipt_resume_and_cleanup(self) -> None:
        """R1 B1: A pre-hotfix in-flight receipt intent (hashed with raw trailing LF) resumes and cleans up cleanly."""
        for label, forge_cls, stored_body in (
            ("gitlab14_stripped", GitLab14StripForge, VALID_DESIGN_POSIX.rstrip("\n")),
            ("github_preserved_lf", FakeForge, VALID_DESIGN_POSIX),
        ):
            with self.subTest(platform=label):
                title = f"LegacyResume-{label}"
                ref, work_dir, design_file, rcpt_file, fq_brief = self._seed_stage1_for_receipt(title, "# 旧草稿\n")
                iss_before = self.forge.get_issue(ref)
                pre_max = max(int(c["id"]) for c in iss_before["comments"])

                # Build exact pre-hotfix intent (raw SHA-256 with trailing LF)
                raw_old_sha = hashlib.sha256("# 旧草稿\n".encode("utf-8")).hexdigest()
                raw_target_sha = hashlib.sha256(VALID_DESIGN_POSIX.encode("utf-8")).hexdigest()
                _, d_h, t_h = compute_design_hashes(VALID_DESIGN_POSIX)
                legacy_short = raw_target_sha[:12]
                legacy_design_rec = {
                    "v": 1, "kind": "design", "by": "阶段", "at": "2026-04-01T00:04:00Z",
                    "key": "design:v1", "stage": "1", "attempt": 1, "refs": ["brief:1#1"],
                    "version": 1, "hash": legacy_short, "design_hash": d_h, "te_hash": t_h,
                    "origin": str(design_file), "missing": [],
                }
                legacy_design_msg = f"随阶段 1 回执更新设计文档 v1（hash={legacy_short}，missing=[]）"
                legacy_rcpt_rec = {
                    "v": 1, "kind": "receipt", "by": "阶段", "at": "2026-04-01T00:04:00Z",
                    "key": "receipt:1#1", "stage": "1", "attempt": 1, "refs": ["brief:1#1", "design:v1"],
                    "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                }
                legacy_comments = [(legacy_design_rec, legacy_design_msg), (legacy_rcpt_rec, "阶段 1 完成")]
                legacy_sem = {
                    rec["key"]: comment_semantic_hash({"body": render_record_comment(title, rec, msg)})
                    for rec, msg in legacy_comments
                }
                legacy_bundle_digest = _compute_bundle_digest(
                    comments=legacy_comments, target_body_sha256=raw_target_sha, extra_refs=[], is_late=False
                )

                FakeForge(self.store_path).update_issue(ref, body=stored_body)
                legacy_intent = {
                    "fq_brief": fq_brief, "issue": ref, "issue_title": title, "unit": "1", "attempt": 1,
                    "by": "阶段", "workdir": str(work_dir), "bundle_digest": legacy_bundle_digest,
                    "pre_write_max_comment_id": pre_max,
                    "expected_old_body_sha256": raw_old_sha, "target_body_sha256": raw_target_sha,
                    "design_short_hash": legacy_short, "body_updated": True,
                    "planned_keys": ["design:v1", "receipt:1#1"],
                    "planned_semantic_hashes": legacy_sem,
                    "items": {
                        "design:v1": {"state": "not_delivered", "attempted_at": None, "comment_id": None, "resend_of": None},
                        "receipt:1#1": {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None},
                    },
                    "created_at": "2026-04-01T00:04:00Z", "aborted_by_stop_trigger": False, "is_late": False,
                }
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    ReceiptIntentStore(fallback_dir=self.home).save(legacy_intent)

                # Tampered design input MUST still fail rc=1 even on legacy fallback path
                tampered_df = work_dir / "design_tampered.md"
                tampered_df.write_text(VALID_DESIGN_POSIX + "\n篡改行\n", encoding="utf-8")
                rc_bad, _, _ = self._run_cli(
                    ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(tampered_df)],
                    cwd=work_dir, forge_cls=forge_cls,
                )
                self.assertEqual(rc_bad, 1)

                # Exact same input resumes with rc=0 and ZERO duplicate body PUT
                body_puts = {"n": 0}
                orig_upd = forge_cls.update_issue

                def _spy_upd(self_f: FakeForge, issue_ref: str, *, body: str | None = None, **kw: Any) -> dict[str, Any]:
                    if body is not None:
                        body_puts["n"] += 1
                    return orig_upd(self_f, issue_ref, body=body, **kw)

                with mock.patch.object(forge_cls, "update_issue", new=_spy_upd):
                    rc_ok, out_ok, err_ok = self._run_cli(
                        ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                        cwd=work_dir, forge_cls=forge_cls,
                    )
                self.assertEqual(rc_ok, 0, err_ok)
                self.assertEqual(body_puts["n"], 0)
                self.assertIn("新记", out_ok)

                # Reconcile passes on the completed legacy-resumed issue
                self.forge.refresh()
                rep = reconcile_issue(
                    self.forge.get_issue(ref), OWNER, write_log=self.wl, forge=self.forge, config=self.config, check_body=True
                )
                self.assertTrue(rep.ok, rep.mismatches)
                self.assertEqual(rep.checks["body_hash"], "pass")

                # Terminal-receipt cleanup path also succeeds for a leftover legacy intent
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    ReceiptIntentStore(fallback_dir=self.home).save(legacy_intent)
                rc_cln, out_cln, err_cln = self._run_cli(
                    ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                    cwd=work_dir, forge_cls=forge_cls,
                )
                self.assertEqual(rc_cln, 0, err_cln)
                self.assertIn("已恢复", out_cln)
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
                    self.assertIsNone(ReceiptIntentStore(fallback_dir=self.home).load(fq_brief))

    def test_r1_b2_trailing_lf_only_body_update_with_save_failure_aborts_on_external_close(self) -> None:
        """R1/R2 B2: Trailing-LF-only body update + failed body_updated save + external close MUST abort rc=4
        for new intents (GitHub verbatim and GitLab 2-LF->1-LF->0-LF strip) and legacy pre-hotfix intents."""
        for label, init_body, forge_cls, expected_stored in (
            ("new_github_0lf_to_1lf", VALID_DESIGN_POSIX.rstrip("\n"), FakeForge, VALID_DESIGN_POSIX),
            ("new_gitlab14_2lf_to_1lf_stripped", VALID_DESIGN_POSIX.rstrip("\n") + "\n\n", GitLab14StripForge, VALID_DESIGN_POSIX.rstrip("\n")),
        ):
            with self.subTest(case=label):
                ref, work_dir, design_file, rcpt_file, fq_brief = self._seed_stage1_for_receipt(
                    f"TrailingLFClose-{label}", init_body
                )
                orig_save = ReceiptIntentStore.save
                failed_once = {"done": False}

                def _fail_body_updated_save(self_s: ReceiptIntentStore, intent_obj: dict[str, Any]) -> Path:
                    if not failed_once["done"] and intent_obj.get("body_updated") is True:
                        failed_once["done"] = True
                        raise OSError("disk full saving body_updated")
                    return orig_save(self_s, intent_obj)

                with mock.patch.object(ReceiptIntentStore, "save", new=_fail_body_updated_save):
                    rc1, _, err1 = self._run_cli(
                        ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                        cwd=work_dir, forge_cls=forge_cls,
                    )
                self.assertEqual(rc1, 4, err1)
                self.forge.refresh()
                self.assertEqual(self.forge.get_issue(ref)["body"], expected_stored)

                # Externally close the issue, then retry: MUST abort rc=4 and post ZERO comments
                FakeForge(self.store_path).update_issue(ref, state="closed")
                self.forge.refresh()
                pre_cnt = len(self.forge.get_issue(ref)["comments"])
                rc2, _, err2 = self._run_cli(
                    ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                    cwd=work_dir, forge_cls=forge_cls,
                )
                self.assertEqual(rc2, 4, err2)
                self.forge.refresh()
                self.assertEqual(len(self.forge.get_issue(ref)["comments"]), pre_cnt)

        # Cross-version legacy pre-hotfix intent (no *_raw_sha256 fields) with 0-LF -> 1-LF + body_updated=False
        title = "LegacyTrailingLFCloseAbort"
        no_lf = VALID_DESIGN_POSIX.rstrip("\n")
        ref, work_dir, design_file, rcpt_file, fq_brief = self._seed_stage1_for_receipt(title, no_lf)
        iss_before = self.forge.get_issue(ref)
        pre_max = max(int(c["id"]) for c in iss_before["comments"])
        raw_old_sha = hashlib.sha256(no_lf.encode("utf-8")).hexdigest()
        raw_target_sha = hashlib.sha256(VALID_DESIGN_POSIX.encode("utf-8")).hexdigest()
        _, d_h, t_h = compute_design_hashes(VALID_DESIGN_POSIX)
        legacy_short = raw_target_sha[:12]
        legacy_design_rec = {
            "v": 1, "kind": "design", "by": "阶段", "at": "2026-04-01T00:04:00Z",
            "key": "design:v1", "stage": "1", "attempt": 1, "refs": ["brief:1#1"],
            "version": 1, "hash": legacy_short, "design_hash": d_h, "te_hash": t_h,
            "origin": str(design_file), "missing": [],
        }
        legacy_design_msg = f"随阶段 1 回执更新设计文档 v1（hash={legacy_short}，missing=[]）"
        legacy_rcpt_rec = {
            "v": 1, "kind": "receipt", "by": "阶段", "at": "2026-04-01T00:04:00Z",
            "key": "receipt:1#1", "stage": "1", "attempt": 1, "refs": ["brief:1#1", "design:v1"],
            "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        }
        legacy_comments = [(legacy_design_rec, legacy_design_msg), (legacy_rcpt_rec, "阶段 1 完成")]
        legacy_sem = {
            rec["key"]: comment_semantic_hash({"body": render_record_comment(title, rec, msg)})
            for rec, msg in legacy_comments
        }
        legacy_intent = {
            "fq_brief": fq_brief, "issue": ref, "issue_title": title, "unit": "1", "attempt": 1,
            "by": "阶段", "workdir": str(work_dir),
            "bundle_digest": _compute_bundle_digest(comments=legacy_comments, target_body_sha256=raw_target_sha, extra_refs=[], is_late=False),
            "pre_write_max_comment_id": pre_max,
            "expected_old_body_sha256": raw_old_sha, "target_body_sha256": raw_target_sha,
            "design_short_hash": legacy_short, "body_updated": False,
            "planned_keys": ["design:v1", "receipt:1#1"], "planned_semantic_hashes": legacy_sem,
            "items": {
                "design:v1": {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None},
                "receipt:1#1": {"state": "unsent", "attempted_at": None, "comment_id": None, "resend_of": None},
            },
            "created_at": "2026-04-01T00:04:00Z", "aborted_by_stop_trigger": False, "is_late": False,
        }
        FakeForge(self.store_path).update_issue(ref, body=VALID_DESIGN_POSIX, state="closed")
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=False):
            ReceiptIntentStore(fallback_dir=self.home).save(legacy_intent)
        self.forge.refresh()
        pre_cnt = len(self.forge.get_issue(ref)["comments"])
        rc_leg, _, err_leg = self._run_cli(
            ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
            cwd=work_dir, forge_cls=FakeForge,
        )
        self.assertEqual(rc_leg, 4, err_leg)
        self.forge.refresh()
        self.assertEqual(len(self.forge.get_issue(ref)["comments"]), pre_cnt)

    def test_r1_b3_legacy_double_lf_and_real_loop_merge_cli_under_gitlab14_strip(self) -> None:
        """R1 B3 + merge CLI: Legacy 2-LF design stripped by GitLab 14.0.12 merges cleanly; trailing space blocks merge."""
        for label, body_on_platform, expect_merged in (
            ("legacy_2lf_stripped", VALID_DESIGN_POSIX.rstrip("\n"), True),
            ("legacy_2lf_tampered_trailing_space", VALID_DESIGN_POSIX.rstrip("\n") + " ", False),
        ):
            with self.subTest(case=label):
                legacy_2lf_hash = hashlib.sha256((VALID_DESIGN_POSIX.rstrip("\n") + "\n\n").encode("utf-8")).hexdigest()[:12]
                iss = self.forge.create_issue(REPO, f"MergeGL14-{label}", body_on_platform, OWNER, labels=["loop"])
                ref = iss["ref"]
                base_br = default_baseline_branch(iss)
                work_br = default_work_branch(iss, "3.1", 1)
                assert work_br is not None
                pr_id = f"{REPO}!4"
                head_sha = "b" * 40
                self.forge.set_pr(
                    ref, "3.1#1", repo=REPO, pr_id=pr_id, branch=work_br, base_branch=base_br,
                    head=head_sha, required_ci={"fast": "pass"},
                )

                def _add(rec: dict[str, Any], text: str, ts: str) -> None:
                    full = {"v": 1, "at": ts, **rec}
                    c = self.forge.add_comment(ref, render_record_comment(iss["title"], full, text), author=OWNER, created_at=ts)
                    self.wl.append(ref, c, full)

                _add({"kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [], "owner": OWNER, "source": "用户", "repos": [REPO], "brought": {"需求说明": "正文"}}, "立项", "2026-04-01T00:00:00Z")
                _add({"kind": "design", "key": "design:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "origin": "design.md", "hash": legacy_2lf_hash, "missing": []}, "设计 v1", "2026-04-01T00:01:00Z")
                _add({"kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "tier": "直行", "stages": [{"id": "3.1", "name": "交付", "kind": "交付"}], "gates": {}, "confirm": {"确认开工": "关", "合并进基线": "开"}, "review_limit": 3, "retro": False}, "规划", "2026-04-01T00:02:00Z")
                _add({"kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [], "state": "on"}, "开工", "2026-04-01T00:03:00Z")
                wd = str(self.home / "work" / "org+app-1" / "3.1#1" / "org+app")
                _add({"kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": [], "title": f"{iss['title']}·3.1", "session": "阶段", "workdir": wd, "done_when": ["C1"], "branch": work_br}, "简报", "2026-04-01T00:04:00Z")
                _add({"kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "round": 1, "pass": True, "blocking": 0}, "评审", "2026-04-01T00:05:00Z")
                _add({"kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                      "delivery_pr": {"pr": pr_id, "head": head_sha}}, "回执", "2026-04-01T00:06:00Z")
                _add({"kind": "stopped", "key": "stopped:brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["brief:3.1#1", "receipt:3.1#1"], "brief": "brief:3.1#1", "reason": "已交回"}, "停会话", "2026-04-01T00:06:10Z")
                ask_key = f"ask:合并进基线:3.1#1:{hashlib.sha256(pr_id.encode('utf-8')).hexdigest()[:8]}:{head_sha[:8]}"
                _add({"kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"], "topic": "合并进基线", "recommendation": "同意", "pr": pr_id, "head": head_sha}, "请确认合并", "2026-04-01T00:07:00Z")
                _add({"kind": "confirm", "key": f"confirm:{ask_key}", "by": "用户", "stage": "3.1", "attempt": 1, "refs": [ask_key], "decision": "同意", "answer": "同意合并", "pr": pr_id, "head": head_sha}, "同意合并", "2026-04-01T00:08:00Z")

                rc_m, out_m, err_m = self._run_cli(
                    ["merge", "--action", f"merge:{ref}:3.1#1"],
                    cwd=self.home / "roles" / "调度",
                )
                payload = json.loads(out_m)
                if expect_merged:
                    self.assertEqual(rc_m, 0, err_m)
                    self.assertTrue(payload["merged"], payload)
                else:
                    self.assertFalse(payload.get("merged", True), payload)
                    self.assertIn("body_hash", out_m + err_m)

    def test_put_response_lost_after_gitlab14_strip_resumes_with_single_put(self) -> None:
        """When PUT /issues/:iid writes stripped body on GitLab 14.0.12 but response times out (body_updated=False),
        retry recognizes the stripped body and completes with exactly 1 body PUT total."""
        ref, work_dir, design_file, rcpt_file, fq_brief = self._seed_stage1_for_receipt("PutLostGL14", "# 旧草稿\n")
        body_puts = {"n": 0}
        orig_upd = GitLab14StripForge.update_issue

        def _drop_first_put_response(self_f: GitLab14StripForge, issue_ref: str, *, body: str | None = None, **kw: Any) -> dict[str, Any]:
            if body is not None:
                body_puts["n"] += 1
                res = orig_upd(self_f, issue_ref, body=body, **kw)
                if body_puts["n"] == 1:
                    raise ForgeNetworkError("timeout after server persisted stripped body", sent=True)
                return res
            return orig_upd(self_f, issue_ref, body=body, **kw)

        with mock.patch.object(GitLab14StripForge, "update_issue", new=_drop_first_put_response):
            rc1, _, err1 = self._run_cli(
                ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                cwd=work_dir,
            )
            self.assertEqual(rc1, 3, err1)
            rc2, out2, err2 = self._run_cli(
                ["receipt", "--brief", fq_brief, "--file", str(rcpt_file), "--design-file", str(design_file)],
                cwd=work_dir,
            )
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(body_puts["n"], 1, "Must send exactly 1 body PUT across lost-response retry")
        self.assertIn("新记", out2)


if __name__ == "__main__":
    unittest.main()
