from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from gate.tests.claim_git_helpers import rewrite_pointer
from gate.tests.test_remote_path_sanitization import (
    _EnvGuard, _WriteSpyForge, _chdir, _git, _init_git_repo, _make_loop_env,
)
from xxn_lite_loop.loop import main
from xxn_lite_loop.retro_redact import (
    extract_sensitive_terms, parse_redact_yaml_text, verify_redacted_for_outbound,
)
from xxn_lite_loop.schema import ValidationError
from xxn_lite_loop.write_ops import create_demand_issue_with_intake


class TestOutboundRedact(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        forge, self.log, self.config, self.roles, env = _make_loop_env(self.root)
        self.spy = _WriteSpyForge(forge)
        self.enterContext(_EnvGuard({**env, "LOOP_CONFIG": None, "LOOP_FORGE": None}))
        self.enterContext(_chdir(self.root))
        self.home = Path(env["XXN_LOOP_HOME"])
        self.dictionary = self.home / "redact.yaml"
        self.log_path = self.home / "write-log.jsonl"

    def new(self, text):
        return create_demand_issue_with_intake(
            self.spy, self.config, repo="team/app", title="示例标题", raw_markdown=text,
            cwd=str(self.roles["搭档"]), write_log=self.log,
        )

    def blocked(self, text):
        self.spy.write_calls.clear()
        before = self.log_path.read_bytes() if self.log_path.exists() else None
        with self.assertRaises(ValidationError) as error:
            self.new(text)
        self.assertEqual(self.spy.write_calls, [])
        self.assertEqual(before, self.log_path.read_bytes() if self.log_path.exists() else None)
        return str(error.exception)

    def test_new_rejects_sensitive_body_before_creating_issue(self):
        self.dictionary.write_text("v: 1\nterms: [SUPER_SECRET_WORD]\n", encoding="utf-8")
        error = self.blocked("首行\nSUPER_SECRET_WORD")
        for part in ("team/app", "public", "body", "第2行", "terms#1", "17", "<loop_home>/redact.yaml"):
            self.assertIn(part, error)
        self.assertNotIn("SUPER_SECRET_WORD", error)

    def test_repo_name_can_itself_be_sensitive(self):
        self.dictionary.write_text("v: 1\nterms: [team/app]\n", encoding="utf-8")
        self.assertNotIn("team/app", self.blocked("普通文本"))

    def test_scopes_and_diagnostics(self):
        self.dictionary.write_text(
            "v: 1\npeople: [PRIV_PERSON]\nreplacements: {SECRET_ALIAS: 匿名}\n"
            "public_only:\n  terms: [CORP_TERM]\n  domains: [.intra.acme.example:443, 组织.example]\n"
            "  regex: ['(?i)^CORP_CODENAME_[0-9]+']\n", encoding="utf-8",
        )
        repo = self.root / "repo"
        (repo / ".xxn-loop").mkdir(parents=True)
        (repo / ".xxn-loop/redact.yaml").write_text("v: 1\nterms: [LOCAL_SECRET]", encoding="utf-8")
        entry = {"local_path": str(repo)}
        self.config["repos_config"] = {"Team/App": entry}
        public = ["CORP_TERM", "api.intra.acme.example", "组织.example".encode("idna").decode(), "CORP_CODENAME_42"]
        common = ["PRIV_PERSON", "SECRET_ALIAS"]
        for policy in ("public", "internal", "repo_only"):
            entry["outbound_redact"] = policy
            for word in [*public, *common, "LOCAL_SECRET"]:
                with self.subTest(policy=policy, word=word):
                    if word == "LOCAL_SECRET" or policy == "public" or (policy == "internal" and word in common):
                        error = self.blocked(word)
                        self.assertNotIn(word, error)
                        self.assertNotIn("CORP_CODENAME", error)
                        self.assertIn(policy, error)
                    else:
                        self.assertIn("issue", self.new(word))

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_invalid_dictionaries_and_policy_fail_closed_even_when_personal_skipped(self):
        draft = self.root / "draft.md"
        draft.write_text("干净内容", encoding="utf-8")
        for mode in ("public", "internal", "repo_only", False, "off", "PUBLIC"):
            self.config["outbound_redact"] = mode
            (self.home / ".loop-config.json").write_text(json.dumps({"outbound_redact": mode}), encoding="utf-8")
            invalid = ["", "# empty", "terms: [A]", "v: 1\nallowlist: []",
                       "v: 1\npublic_only: {exclude: []}", "v: 1\npublic_only: {terms: [], terms: []}",
                       "v: 1\npublic_only:\n  regex: ['a*']", "v: 1\nregex: ['(?i)BAD_SECRET[']",
                       "v: 1\nreplacements: {BAD_SECRET: a, BAD_SECRET: b}"]
            for doc in invalid if mode in ("public", "internal", "repo_only") else ["v: 1"]:
                with self.subTest(mode=mode, doc=doc):
                    self.dictionary.write_text(doc, encoding="utf-8")
                    self.assertNotIn("BAD_SECRET", self.blocked("普通文本"))
                    for args in (("config", "check", "--json"), ("doctor", "--json"),
                                 ("template", "design", "--validate", "--file", str(draft)),
                                 ("design-check", "--file", str(draft))):
                        rc, out, err = self.cli(*args)
                        self.assertEqual(rc, 1, (args, out, err))
                        self.assertNotIn("BAD_SECRET", out + err)
                        if args[0] == "doctor":
                            item = next(c for c in json.loads(out)["checks"] if c["name"] == "outbound_redact")
                            self.assertFalse(item["ok"])
                        elif args[0] == "config":
                            self.assertTrue(json.loads(out)["config_errors"])
                        else:
                            self.assertRegex(out + err, "redact.yaml|outbound_redact")

    def test_worktree_and_main_and_participating_repo(self):
        repo, linked, other = (self.root / name for name in ("repo", "linked", "other"))
        _init_git_repo(repo)
        _git(repo, "worktree", "add", "--detach", str(linked))
        for folder, word in ((repo, "MAIN_TERM"), (linked, "WT_TERM"), (other, "OTHER_TERM")):
            (folder / ".xxn-loop").mkdir(parents=True)
            (folder / ".xxn-loop/redact.yaml").write_text(f"v: 1\nterms: [{word}]", encoding="utf-8")
        self.config["repos_config"] = {"Team/App": {"local_path": str(repo)}, "team/lib": {"local_path": str(other)}}
        with _chdir(linked):
            for term in ("MAIN_TERM", "WT_TERM"):
                self.assertIn("<repo>/.xxn-loop/redact.yaml", self.blocked(term))
            self.blocked("---\nrepos: [team/app, team/lib]\n---\nOTHER_TERM")
            rewrite_pointer(linked / ".git", b"gitdir: missing\n")
            self.assertIn("无法确认工作树归属", self.blocked("安全文本"))

    def test_uncloned_and_damaged_paths(self):
        repo = self.root / "repo"
        self.config["repo_dirs"] = {"team/app": str(repo)}
        self.new("无词典时允许 SQL 和 `run()`")
        self.assertIn("本机", self.blocked("/tmp/private"))
        path = repo / ".xxn-loop" / "redact.yaml"
        path.mkdir(parents=True)
        self.blocked("无敏感词")
        path.rmdir()
        try:
            path.symlink_to(self.root / "missing")
        except OSError:
            self.skipTest("当前系统无法创建符号链接")
        self.blocked("无敏感词")

    def test_offline_and_self_checks_agree_on_source(self):
        self.dictionary.write_text("v: 1\npublic_only: {terms: [CORP_TERM]}", encoding="utf-8")
        local = self.root / ".loop-config.json"
        local.write_text('{"outbound_redact": "internal"}', encoding="utf-8")
        (self.home / local.name).write_text('{"outbound_redact": "public"}', encoding="utf-8")
        draft = self.root / "ruling.md"
        draft.write_text("---\noutcome: 返工\ninstructions: 修复\n---\nCORP_TERM", encoding="utf-8")
        for prefix, expected in (([], 1), (["--forge", "fake"], 0), (["--config", str(local)], 0)):
            args = ["template", "ruling", "--validate", "--file", str(draft)]
            rc, out, err = self.cli(*prefix, *args)
            self.assertEqual(rc, expected, (out, err))
            self.assertNotIn("CORP_TERM", out + err)
            for check in (["config", "check", "--json"], ["doctor", "--json"]):
                rc, out, err = self.cli(*prefix, *check)
                self.assertEqual(rc, 0, (out, err))
                self.assertEqual(bool(json.loads(out)["drift_warnings"]), "--config" not in prefix)

    def test_retro_violations_never_contain_code_or_pattern(self):
        cfg = parse_redact_yaml_text("v: 1\npublic_only: {regex: ['(?i)CODE_NAME_[0-9]+']}")
        vocab = extract_sensitive_terms([], redact_cfg=cfg)
        result = verify_redacted_for_outbound("`run(CODE_NAME_7)`\ndef CODE_NAME_8():", vocab)
        self.assertFalse(result.ok)
        self.assertNotIn("CODE_NAME", str(result.violations))
        self.assertIn("regex#1", str(result.violations))
        self.assertIn("code_block_not_redacted", str(result.violations))

    def test_partner_commands_and_batch_sync_preflight_before_first_write(self):
        from xxn_lite_loop.commands_partner import cmd_ask_downgrade, cmd_sync, cmd_void
        from xxn_lite_loop.commands_session import cmd_close
        from xxn_lite_loop.loop import build_parser

        self.new("第一单")
        ref = self.new("第二单")["issue"]
        self.spy.get_issue(ref)["labels"].append("PRIV_LABEL")
        self.spy.save()
        cid = self.spy.get_issue(ref)["comments"][0]["id"]
        self.dictionary.write_text("v: 1\nterms: [PRIV_LABEL, PRIVATE_NOTE, 维持原档位]", encoding="utf-8")
        cases = [
            (cmd_sync, ["sync"]),
            (cmd_sync, ["sync", "--issue", ref]),
            (cmd_void, ["void", "--issue", ref, "--comment", str(cid), "--reason", "PRIVATE_NOTE"]),
            (cmd_ask_downgrade, ["ask-downgrade", "--issue", ref, "--to", "直行"]),
        ]
        for flags in ([], ["--all-steps"]):
            cases.append((cmd_close, ["close", "--issue", ref, "--result", "放弃", "--reason", "撤销", *flags]))
        with _chdir(self.roles["搭档"]):
            for command, argv in cases:
                with self.subTest(argv=argv):
                    args = build_parser().parse_args(argv)
                    before = self.log_path.read_bytes()
                    self.spy.write_calls.clear()
                    with self.assertRaisesRegex(ValidationError, "外发敏感词"):
                        command(args, self.spy, self.config, write_log=self.log)
                    self.assertEqual(self.spy.write_calls, [])
                    self.assertEqual(before, self.log_path.read_bytes())

    def test_offline_receipt_checks_design_origin(self):
        from xxn_lite_loop.messages import validate_receipt_markdown

        self.dictionary.write_text("v: 1\nterms: [SECRET_ORIGIN]", encoding="utf-8")
        draft = self.root / "receipt.md"
        content = ("---\nstatus: 完成\nchecks: [{id: C1, ok: true, evidence: 已核验}]\n"
                   "design: {origin: SECRET_ORIGIN, body: 干净设计}\n---\n说明")
        draft.write_text(content, encoding="utf-8")
        rc, out, err = self.cli("template", "receipt", "--validate", "--unit", "1", "--file", str(draft))
        self.assertEqual(rc, 1, (out, err))
        for report in (out + err, str(validate_receipt_markdown(content, unit_id="1"))):
            self.assertIn("外发敏感词", report)
            self.assertNotIn("SECRET_ORIGIN", report)

    def test_runtime_repo_paths_survive_policy_selection(self):
        partner = self.roles["搭档"]
        repo = self.root / "app"
        (repo / ".xxn-loop").mkdir(parents=True)
        (repo / ".xxn-loop/redact.yaml").write_text("v: 1\nterms: [LOCAL_RULE]", encoding="utf-8")
        local = {"owner": "alice", "repos": ["team/app"],
                 "repos_config": {"Team/App": {"local_path": str(repo), "outbound_redact": "internal"}}}
        (partner / ".loop-config.json").write_text(json.dumps(local), encoding="utf-8")
        (self.home / ".loop-config.json").write_text('{"repos":["team/other"],"owner":"alice"}', encoding="utf-8")
        self.dictionary.write_text("v: 1\npublic_only: {terms: [PUBLIC_RULE]}", encoding="utf-8")
        draft = partner / "input.md"
        store = self.root / "test-store.json"
        with _chdir(partner):
            for word in ("LOCAL_RULE", "PUBLIC_RULE"):
                draft.write_text(word, encoding="utf-8")
                with self.subTest(word=word):
                    rc, out, err = self.cli("--store", str(store), "new", "--repo", "team/app",
                                            "--title", "测试", "--file", str(draft))
                    self.assertEqual(rc, 1, out + err)
                    self.assertIn("外发敏感词", err)
                    self.assertNotIn(word, err)
                    self.assertFalse(store.exists())
                    self.assertFalse(self.log_path.exists())

    def test_empty_batches_validate_the_dictionary(self):
        from xxn_lite_loop.commands_query import cmd_sync
        from xxn_lite_loop.loop import build_parser
        from xxn_lite_loop.patrol import cmd_patrol

        self.dictionary.write_text("v: 1\nregex: ['a*']", encoding="utf-8")
        for command, name, role in ((cmd_sync, "sync", "搭档"), (cmd_patrol, "patrol", "巡检")):
            with self.subTest(command=name), _chdir(self.roles[role]), self.assertRaisesRegex(ValidationError, "零宽"):
                command(build_parser().parse_args([name]), self.spy, self.config, write_log=self.log)
            self.assertEqual(self.spy.write_calls, [])
            self.assertFalse(self.log_path.exists())

    def test_patrol_records_blocked_refresh_and_continues(self):
        from xxn_lite_loop.loop import build_parser
        from xxn_lite_loop.patrol import cmd_patrol
        from xxn_lite_loop.write_ops import record_entry

        first = self.new("首单")["issue"]
        second = self.new("次单")["issue"]
        record_entry(
            self.spy, self.config, first, "plan",
            {"key": "plan:v1", "version": 1, "tier": "直行", "gates": {}, "refs": [],
             "confirm": {"合并进基线": "关", "合并主分支": "开"},
             "stages": [{"id": "1", "name": "需求整理", "task": "整理", "done_when": ["完成"], "repo": "team/app"}]},
            "路线", cwd=str(self.roles["搭档"]), write_log=self.log, skip_sync=True, management_command=("plan", None),
        )
        self.dictionary.write_text("v: 1\nterms: [示例标题]", encoding="utf-8")
        self.spy.write_calls.clear()
        out = io.StringIO()
        with _chdir(self.roles["巡检"]), redirect_stdout(out):
            rc = cmd_patrol(build_parser().parse_args(["patrol", "--json"]), self.spy, self.config, write_log=self.log)
        self.assertEqual(rc, 0)
        views = {v["issue"]: v for v in json.loads(out.getvalue())["view_sync"]}
        self.assertIn("外发敏感词", views[first]["refresh_error"])
        self.assertNotIn("示例标题", views[first]["refresh_error"])
        self.assertEqual(views[second]["status"], "in_sync")
        self.assertEqual(self.spy.write_calls, [])

    def test_new_intake_matches_preview_without_generated_issue_number(self):
        self.dictionary.write_text("v: 1\nregex: ['team/app#[1-9][0-9]*']", encoding="utf-8")
        ref = self.new("正常需求")["issue"]
        intake = self.spy.get_issue(ref)["comments"][0]["body"]
        self.assertIn("新建需求 team/app", intake)
        self.assertNotIn(ref, intake)
