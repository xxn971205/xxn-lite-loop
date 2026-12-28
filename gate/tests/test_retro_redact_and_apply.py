"""High-risk security & anti-escalation tests for PR 2B: retro_redact and retro_apply (High-risk scope #5)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.action_recheck import fold_issue_for_command  # noqa: E402
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.forge_factory import MultiRepoForge, RepoTargetConfig  # noqa: E402
from xxn_lite_loop.forge_github import GitHubForge  # noqa: E402
from xxn_lite_loop.forge_gitlab import GitLabForge  # noqa: E402
from xxn_lite_loop.retro_apply import (  # noqa: E402
    apply_retro_plan,
    build_approval_template,
    check_retro_apply_permission,
    compute_plan_sha256,
)
from xxn_lite_loop.retro_redact import (  # noqa: E402
    RedactionBlockedError,
    extract_sensitive_terms,
    load_redact_yaml_union,
    parse_redact_yaml_text,
    redact_text,
    validate_redact_out_path,
    verify_redacted_for_outbound,
)
from xxn_lite_loop.schema import ValidationError, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, WriteLogCorruptedError  # noqa: E402
from xxn_lite_loop.write_ops import CommitStageError  # noqa: E402


def _init_git_repo(path: Path, slug: str, host: str = "fake.local") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://{host}/{slug}.git"], check=True)
    return path


def _add_rec(forge: FakeForge, ref: str, rec: dict[str, Any], human: str = "测试", author: str = "alice") -> dict[str, Any]:
    return forge.add_comment(ref, render_record_comment("需求", rec, human), author=author, created_at=rec.get("at"))


def _seed_source_issue(forge: FakeForge, repo: str, title: str, group_name: str, internal_domain: str) -> str:
    iss = forge.create_issue(repo=repo, title=title, body="init", assignee="alice", labels=["loop"])
    ref = iss["ref"]
    _add_rec(
        forge,
        ref,
        {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "at": "2026-12-01T00:00:00+00:00",
            "owner": "alice", "source": "用户", "repos": [repo], "brought": ["一句话"],
        },
        human=f"来自内网服务 {internal_domain} 的订单需求",
    )
    _add_rec(
        forge,
        ref,
        {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "at": "2026-12-01T00:05:00+00:00",
            "version": 1, "tier": "定型", "stages": [{"id": "3.1", "name": "交付"}],
            "gates": {"进入需求规划": "自动", "进入阶段交付": "停", "进入环境验证": "停", "进入上线准备": "停"},
            "follow_group": group_name, "retro": True,
        },
    )
    return ref


class TestRetroCliOwner(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        partner = self.home / "roles" / "搭档"
        partner.mkdir(parents=True)
        self.enterContext(chdir(partner))
        self.enterContext(mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}, clear=True))
        store = FakeForge(self.home / "issues.json")
        self.ref = _seed_source_issue(store, "org/repo", "复盘", "联调群", "service.example.test")
        _add_rec(store, self.ref, {
            "v": 1, "kind": "close", "key": "close", "by": "搭档", "at": "2026-12-06T00:00:00+00:00",
            "result": "完成", "reason": "上线完成",
        })
        self.enterContext(mock.patch.object(GitHubForge, "authenticated_user", return_value="alice"))
        self.enterContext(mock.patch.object(GitHubForge, "get_issue", side_effect=store.get_issue))

    def _run(self, *args):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            rc = loop_mod.main(["--forge", "github", *args, "--issue", self.ref])
        return rc, out.getvalue(), err.getvalue()

    def test_zero_config_retro_uses_signed_in_owner_outside_git(self):
        Path("draft.md").write_text("联调群", encoding="utf-8")
        with self.subTest("redact"):
            rc, out, err = self._run("retro", "redact", "--file", "draft.md", "--json")
            self.assertEqual(rc, 0, err)
            self.assertNotIn("联调群", json.loads(out)["redacted_text"])
        with self.subTest("metrics"):
            rc, out, err = self._run("retro", "metrics", "--json")
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["close_result"], "完成")

    def test_explicit_reads_reject_cross_host_without_owner(self):
        config = {"owner": "alice", "repos": ["org/main"], "repos_config": {
            "org/repo": {"forge": "github", "host": "git.example.test"},
        }}
        (self.home / ".loop-config.json").write_text(json.dumps(config), encoding="utf-8")
        for args in [("where",), ("retro", "metrics", "--json")]:
            with self.subTest(args=args):
                rc, out, err = self._run(*args)
                self.assertEqual(rc, 1, out)
                self.assertIn("B7", err)
                self.assertEqual(out, "")


class TestRetroRedactSecurity(unittest.TestCase):
    def test_te7_tracks_and_config_outbound(self):
        with tempfile.TemporaryDirectory() as tmp:
            forge = FakeForge(Path(tmp) / "store.json")
            ref = _seed_source_issue(forge, "team/app", "订单处理", "研发群", "internal.test")
            folded = fold_issue_for_command(forge.get_issue(ref), "alice", forge=forge)
            folded.plan["repo_tracks"] = {"team/app": {"test_branch": "int/atlas"}}
            vocab = extract_sensitive_terms([folded], config={
                "groups": {"north-group": ["team/app"]}, "ssh_host": "ssh.private.test",
                "tracks": {"g": {"base": "main", "release": ["rel/north", "master"]}},
                "repo_dirs": {"team/app": "/mnt/private/project"},
                "repos_config": {"team/app": {"local_path": "/opt/private/app", "ssh_host": "build.private.test",
                    "tracks": {"r": {"base": "develop", "test": "qa/blue"}}}},
            })
            for value in ("int/atlas", "north-group", "ssh.private.test", "rel/north", "qa/blue",
                          "/opt/private/app", "/mnt/private/project", "build.private.test"):
                with self.subTest(value=value):
                    self.assertFalse(verify_redacted_for_outbound(value, vocab).ok)
                    self.assertNotIn(value, redact_text(value, vocab).redacted_text)
            self.assertTrue(verify_redacted_for_outbound("main master develop", vocab).ok)
            for value in ("t3_thread_read", "gpt-example"):
                self.assertFalse(verify_redacted_for_outbound(value, vocab).ok)

    def test_six_category_extraction_multi_source_union_and_deterministic_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop_home = root / "loop-home"
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            (loop_home).mkdir()
            (repo_a / ".xxn-loop").mkdir(parents=True)
            (repo_b / ".xxn-loop").mkdir(parents=True)

            (loop_home / "redact.yaml").write_text(
                "v: 1\nterms:\n  - 机密项目代号X\npeople:\n  - zhangsan\nregex:\n  - 'PROJ-[0-9]{4}'\n",
                encoding="utf-8",
            )
            (repo_a / ".xxn-loop" / "redact.yaml").write_text(
                "v: 1\nterms:\n  - 仓A核心表\ndomains:\n  - pay.corp.local\n",
                encoding="utf-8",
            )
            (repo_b / ".xxn-loop" / "redact.yaml").write_text(
                "v: 1\nterms:\n  - 仓B结算价\n",
                encoding="utf-8",
            )

            forge = FakeForge(root / "store.json")
            ref1 = _seed_source_issue(forge, "acme/store-pay", "门店结算大促导出", "店务大促群", "https://erp.acme-os.cn/v1")
            folded1 = fold_issue_for_command(forge.get_issue(ref1), "alice", forge=forge)
            cfg = {"owner": "alice", "repos": ["acme/store-pay"], "repos_config": {"acme/store-pay": {"host": "gitlab.acme-os.cn"}}}

            union_cfg = load_redact_yaml_union(loop_home=loop_home, repo_dirs=[repo_a, repo_b])
            vocab = extract_sensitive_terms([folded1], config=cfg, redact_cfg=union_cfg)

            sample = (
                "负责人员 alice 与 zhangsan 在 acme/store-pay（组织 acme）处理门店结算大促导出，\n"
                "群名：店务大促群，服务地址 https://erp.acme-os.cn/v1 与 pay.corp.local，内网 10.20.30.40。\n"
                "代号 机密项目代号X / 仓A核心表 / 仓B结算价 / 工单 PROJ-8899。\n"
                "令牌 ghp_1234567890abcdef123456 路径 /Users/alice/work/app.py 邮箱 bob@corp.local。\n"
                "```python\ndef secret_calc(x):\n    return x * 2\n```\n"
            )
            r1 = redact_text(sample, vocab)
            r2 = redact_text(sample, vocab)
            self.assertEqual(r1.sha256, r2.sha256)
            self.assertEqual(r1.redacted_text, r2.redacted_text)
            self.assertGreater(r1.replacements_count, 10)
            for forbidden in (
                "alice", "zhangsan", "acme/store-pay", "门店结算大促导出", "店务大促群",
                "erp.acme-os.cn", "erp.", "pay.corp.local", "10.20.30.40", "机密项目代号X",
                "仓A核心表", "仓B结算价", "PROJ-8899", "ghp_1234567890abcdef123456",
                "/Users/alice/work/app.py", "bob@corp.local", "secret_calc", "```",
            ):
                self.assertNotIn(forbidden, r1.redacted_text)

            chk = verify_redacted_for_outbound(r1.redacted_text, vocab)
            self.assertTrue(chk.ok, chk.violations)

    def test_source_host_collection_and_preflight_boundaries(self) -> None:
        from xxn_lite_loop.retro_domains import forge_private_hosts, normalize_host

        # 1) Non-public URL hosts (ASCII, IDN, underscore, userinfo, issue body) in source issues are auto-captured
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(
                forge, "team/orders", "订单同步", "订单群",
                "https://erp.acme-cloud.cn/v1、https://账户.技术.cn/v1、https://finance_api.acme-cloud.cn/v1、"
                "https://user+build@pay.acme-cloud.cn/v1、https://ops(build)@billing.acme-cloud.cn/v1",
            )
            forge.add_comment(ref, "补充说明：见 https://notes.acme-cloud.cn/doc超时", author="bob")
            folded = fold_issue_for_command(forge.get_issue(ref), "alice", forge=forge)
            folded.issue["body"] = "初始化背景 https://body.acme-cloud.cn/v1"
            vocab_zero_host = extract_sensitive_terms([folded], config={"owner": "alice", "repos": ["team/orders"]})
            for expected_host in (
                "erp.acme-cloud.cn", "账户.技术.cn", "finance_api.acme-cloud.cn",
                "pay.acme-cloud.cn", "billing.acme-cloud.cn", "notes.acme-cloud.cn", "body.acme-cloud.cn",
            ):
                self.assertIn(expected_host, vocab_zero_host.terms_by_category["domain"])
                chk_leak = verify_redacted_for_outbound(f"排查 https://{expected_host}/v1 超时", vocab_zero_host)
                self.assertFalse(chk_leak.ok, expected_host)
                self.assertIn("vocab_domain", {v["rule"] for v in chk_leak.violations})
                red_u = redact_text(f"排查 https://{expected_host}/v1 与 {expected_host}", vocab_zero_host)
                self.assertNotIn(expected_host, red_u.redacted_text)
                self.assertTrue(verify_redacted_for_outbound(red_u.redacted_text, vocab_zero_host).ok)

            # Real MultiRepoForge + RepoTargetConfig private hosts are collected without config.host
            gh = GitHubForge(host="github.com", base_env={})
            gl_runtime = GitLabForge(host="gitlab.runtime-corp.cn:8443", resolve_token=False, base_env={})
            multi = MultiRepoForge(
                main_repo="team/main",
                default_adapter=gh,
                repo_adapters={"team/main": gh, "team/runtime": gl_runtime},
                repo_targets={
                    "team/main": RepoTargetConfig("team/main", "github", "github.com", "https", "alice", {}),
                    "team/runtime": RepoTargetConfig(
                        "team/runtime", "gitlab", "gitlab.runtime-corp.cn:8443", "https", "alice", {}
                    ),
                    "team/partner": RepoTargetConfig(
                        "team/partner", "gitlab", "git.partner-corp.cn", "https", "alice", {}
                    ),
                },
            )
            self.assertEqual(forge_private_hosts(multi), ("gitlab.runtime-corp.cn", "git.partner-corp.cn"))

            # End-to-end apply_retro_plan preflight blocks source-issue URL with zero config.host / redact.yaml
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            partner_root.mkdir(parents=True)
            repo_dir = _init_git_repo(root / "repo-orders", "team/orders")
            env = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}
            leak_item = {
                "id": "R-URL",
                "metric_evidence": "ci=0",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "方法论指引",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "改进提示",
                "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                "outbound_title": "提示优化",
                "outbound_body": "排查 https://billing.acme-cloud.cn/v1 超时",
            }
            plan = {"v": 1, "plan_id": "plan-url", "source_issues": [ref], "items": [leak_item]}
            approval = {
                "v": 1,
                "plan_id": "plan-url",
                "plan_sha256": compute_plan_sha256(plan),
                "items": [{
                    "id": "R-URL",
                    "approved": True,
                    "user_reviewed_redacted": True,
                }],
            }
            snapshot = (root / "store.json").read_bytes()
            with self.assertRaises(RedactionBlockedError) as blocked:
                apply_retro_plan(
                    plan, approval, forge=forge, config={"owner": "alice", "repos": ["team/orders"]},
                    cwd=str(partner_root), env=env, cli_issues=[ref], repo_dirs={"team/orders": repo_dir},
                )
            self.assertIn("vocab_domain", {v["rule"] for v in blocked.exception.violations})
            self.assertEqual((root / "store.json").read_bytes(), snapshot)

        # 2) Never guess parent domains (co.nz / ghe.com) and exclude IPv4/IPv6 from domain vocab
        for non_domain in ("[::ffff:127.0.0.1]:8443", "10.0.0.1:8080", "2001:db8::1"):
            self.assertIsNone(normalize_host(non_domain), non_domain)
        vocab_no_strip = extract_sensitive_terms(
            [],
            config={
                "owner": "alice",
                "repos_config": {
                    "org/a": {"host": "gitlab.aurora.co.nz"},
                    "org/b": {"host": "team-a.ghe.com"},
                    "org/c": {"host": "[::ffff:127.0.0.1]:8443"},
                    "org/d": {"host": "10.0.0.1:8080"},
                },
            },
        )
        self.assertEqual(vocab_no_strip.terms_by_category["domain"], ("gitlab.aurora.co.nz", "team-a.ghe.com"))
        self.assertTrue(verify_redacted_for_outbound("参考 https://www.rnz.co.nz 与 https://team-b.ghe.com", vocab_no_strip).ok)
        self.assertFalse(verify_redacted_for_outbound("访问 https://gitlab.aurora.co.nz/a", vocab_no_strip).ok)
        self.assertFalse(verify_redacted_for_outbound("访问 https://team-a.ghe.com/b", vocab_no_strip).ok)

        # 3) redact.yaml domains with leading dot or port cover both literal and canonical host
        host = "gitlab.northstar-tech.com.cn"
        for entry in (f"{host}:8443", f".{host}"):
            cfg = parse_redact_yaml_text(f"v: 1\ndomains:\n  - {entry}\n")
            vocab = extract_sensitive_terms([], config=None, redact_cfg=cfg)
            for sample in (entry, f"https://{host}:8443/v1", f"Cookie Domain=.{host}", host):
                with self.subTest(entry=entry, sample=sample):
                    self.assertFalse(verify_redacted_for_outbound(sample, vocab).ok)
                    redacted = redact_text(sample, vocab).redacted_text
                    self.assertNotIn(host, redacted)
                    self.assertTrue(verify_redacted_for_outbound(redacted, vocab).ok)

    def test_source_url_adjacent_punctuation_email_and_userinfo_collection(self) -> None:
        from xxn_lite_loop.retro_domains import scan_source_hosts

        cases = (
            ("cjk_comma_email", "访问 https://billing.acme-cloud.cn，联系alice@example.com。", "billing.acme-cloud.cn"),
            ("paren_comma_email", "(https://billing.acme-cloud.cn),联系alice@example.com", "billing.acme-cloud.cn"),
            ("smart_quote_email", "“https://billing.acme-cloud.cn”alice@example.com", "billing.acme-cloud.cn"),
            ("pipe_space_email", "https://billing.acme-cloud.cn|echo alice@example.com", "billing.acme-cloud.cn"),
            ("pipe_tight_email", "https://billing.acme-cloud.cn|alice@example.com", "billing.acme-cloud.cn"),
            ("userinfo_user_pass", "https://user:pass@billing.acme-cloud.cn/v1", "billing.acme-cloud.cn"),
            ("userinfo_empty_pass", "https://user:@billing.acme-cloud.cn/v1", "billing.acme-cloud.cn"),
            ("userinfo_ssh_git", "ssh://git@git.acme-cloud.cn/org/repo.git", "git.acme-cloud.cn"),
            ("host_with_port", "https://billing.acme-cloud.cn:8443/v1", "billing.acme-cloud.cn"),
            ("idn_host", "https://账户.技术.cn/v1", "账户.技术.cn"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, source_comment, expected_host in cases:
                with self.subTest(case=label):
                    self.assertIn(expected_host, scan_source_hosts(source_comment))
                    forge = FakeForge(root / f"{label}.json")
                    iss = forge.create_issue(
                        repo="team/orders", title="来源工单", body="init", assignee="alice", labels=["loop"]
                    )
                    forge.add_comment(iss["ref"], source_comment, author="bob")
                    folded = fold_issue_for_command(forge.get_issue(iss["ref"]), "alice", forge=forge)
                    vocab = extract_sensitive_terms([folded], config={"owner": "alice", "repos": ["team/orders"]})
                    self.assertIn(expected_host, vocab.terms_by_category["domain"])
                    outbound = f"排查 https://{expected_host}/v1 超时"
                    chk_leak = verify_redacted_for_outbound(outbound, vocab)
                    self.assertFalse(chk_leak.ok, label)
                    self.assertIn("vocab_domain", {v["rule"] for v in chk_leak.violations})
                    red = redact_text(outbound, vocab)
                    self.assertNotIn(expected_host, red.redacted_text)
                    self.assertTrue(verify_redacted_for_outbound(red.redacted_text, vocab).ok)

    def test_p1_1_and_p1_2_outbound_literal_domain_and_email_boundaries(self) -> None:
        host = "gitlab.northstar-tech.com.cn"
        vocab = extract_sensitive_terms([], config={"host": host})

        # P1-1: smart quotes, CJK adjacency, shell pipes/ampersands, punctuation, malformed authorities, emails
        for sample in (
            f"“https://{host}”",
            f"访问https://{host}超时",
            f"curl https://{host}|grep x&& echo https://{host}&x=1",
            f"(https://{host}),联系alice@example.com",
            f"curl https://{host}; done",
            f"(https://ops(build)@{host})",
            f"https://ops%40build@{host}:65535/v1",
            f"https://{host}!,",
            f"https://user@@{host}/v1",
            f"https://{host}:bad/v1",
            f"https://{host}:" + "9" * 4400,
        ):
            with self.subTest(p1_1=sample[:90]):
                check = verify_redacted_for_outbound(sample, vocab)
                self.assertIn("vocab_domain", {v["rule"] for v in check.violations})
                redacted = redact_text(sample, vocab).redacted_text
                self.assertNotIn(host, redacted)
                self.assertNotIn("alice@example.com", redacted)
                self.assertTrue(verify_redacted_for_outbound(redacted, vocab).ok)

        self.assertEqual(
            redact_text(f"curl https://{host}; done", vocab).redacted_text,
            "curl https://[已脱敏-域名-1]; done",
        )
        # Sentence-ending period after email must still be detected and redacted
        dot_email = "联系 alice@example.com."
        chk_email = verify_redacted_for_outbound(dot_email, vocab)
        self.assertIn("email", {v["rule"] for v in chk_email.violations})
        red_email = redact_text(dot_email, vocab).redacted_text
        self.assertEqual(red_email, "联系 [已脱敏邮箱].")
        self.assertTrue(verify_redacted_for_outbound(red_email, vocab).ok)

        # P1-2: leading hyphen, host-to-host, date-prefixed & subdomain log filenames
        for sample in (
            f"-{host}",
            f"{host}-to-{host}",
            f"见 2026.12.09-{host}-timeout.log",
            f"见 finance_api.{host}-timeout.log",
        ):
            with self.subTest(p1_2=sample):
                check = verify_redacted_for_outbound(sample, vocab)
                self.assertIn("vocab_domain", {v["rule"] for v in check.violations})
                redacted = redact_text(sample, vocab).redacted_text
                self.assertNotIn(host, redacted)
                self.assertNotIn("finance_api.", redacted)
                self.assertTrue(verify_redacted_for_outbound(redacted, vocab).ok)

        self.assertEqual(redact_text(f"{host}-to-{host}", vocab).redacted_text, "[已脱敏-域名-1]-to-[已脱敏-域名-1]")
        red_sub_log = redact_text(f"见 finance_api.{host}-timeout.log", vocab).redacted_text
        self.assertEqual(red_sub_log, "见 [已脱敏-域名-1]-timeout.log")

        # IDN Unicode <-> Punycode aliases and CJK adjacency
        unicode_host, ascii_host = "账户.技术.cn", "xn--zouq96g.xn--2qu37h.cn"
        for source in (unicode_host, ascii_host):
            idn_vocab = extract_sensitive_terms([], config={"host": source})
            for spelling in (unicode_host, ascii_host):
                for sample in (f"访问{spelling}超时", f"https://sub.{spelling}/v1", f"（sub.{spelling}）"):
                    with self.subTest(source=source, sample=sample):
                        self.assertFalse(verify_redacted_for_outbound(sample, idn_vocab).ok)
                        redacted = redact_text(sample, idn_vocab).redacted_text
                        self.assertNotIn(spelling, redacted)
                        if "sub." in sample:
                            self.assertNotIn("sub.", redacted)
                        self.assertTrue(verify_redacted_for_outbound(redacted, idn_vocab).ok)

        # Custom replacement on a domain key still gets subdomain prefix matching
        cfg_repl = parse_redact_yaml_text(
            "v: 1\ndomains:\n  - northstar-tech.com.cn\nreplacements:\n  northstar-tech.com.cn: '[公司域]'\n"
        )
        vocab_repl = extract_sensitive_terms([], config=None, redact_cfg=cfg_repl)
        self.assertEqual(
            redact_text("接口 https://finance_api.northstar-tech.com.cn/v1", vocab_repl).redacted_text,
            "接口 https://[公司域]/v1",
        )

    def test_p1_3_internal_suffix_fallback_and_public_host_safety(self) -> None:
        empty_vocab = extract_sensitive_terms([], config=None)
        for internal_case, leaked_token in (
            ("https://ops.%69nternal/x", "%69nternal"),
            ("访问账户.internal超时", "账户.internal"),
            ("http://user@host.internal/x", "host.internal"),
            ("http://user:@host.internal/x", "host.internal"),
            ("服务api.ops.internal超时", "api.ops.internal"),
            ("见 api.ops.internal-timeout.log", "api.ops.internal"),
            ("Cookie Domain=.api.ops.internal", "api.ops.internal"),
            ("服务地址 pay.internal 与 ops.corp 未脱敏", "pay.internal"),
        ):
            with self.subTest(internal=internal_case):
                chk = verify_redacted_for_outbound(internal_case, empty_vocab)
                self.assertFalse(chk.ok, internal_case)
                self.assertIn("internal_domain", {v["rule"] for v in chk.violations})
                red = redact_text(internal_case, empty_vocab)
                self.assertGreaterEqual(red.replacements_count, 1)
                self.assertNotIn(leaked_token, red.redacted_text)
                if "-timeout.log" in internal_case:
                    self.assertIn("-timeout.log", red.redacted_text)
                self.assertTrue(verify_redacted_for_outbound(red.redacted_text, empty_vocab).ok)
        self.assertEqual(
            redact_text("http://user:@host.internal/x", empty_vocab).redacted_text,
            "http://user:@[已脱敏内网域名]/x",
        )

        # Public hosts (even with internal-like labels or adjacent CJK) remain untouched
        for public_case in (
            "参考 docs.internal-tools.github.com 说明",
            "参考docs.internal-tools.github.com说明",
            "https://example.com",
        ):
            with self.subTest(public=public_case):
                self.assertTrue(verify_redacted_for_outbound(public_case, empty_vocab).ok)
                red = redact_text(public_case, empty_vocab)
                self.assertEqual(red.redacted_text, public_case)
                self.assertEqual(red.replacements_count, 0)

    def test_outbound_check_and_redact_linear_performance(self) -> None:
        host = "gitlab.northstar-tech.com.cn"
        vocab = extract_sensitive_terms([], config={"host": host})
        row = f"curl https://{host}/v1 https://example.net/v1 status=200\n"
        verify_redacted_for_outbound(row * 1000, vocab)
        timings = []
        for count in (1000, 8000):
            log = row * count
            samples = []
            for _ in range(3):
                start = perf_counter()
                check = verify_redacted_for_outbound(log, vocab)
                samples.append(perf_counter() - start)
                self.assertEqual([(v["rule"], v["line"]) for v in check.violations], [("vocab_domain", 1)])
            timings.append(min(samples))
        small, large = timings
        self.assertLess(large, 14 * small + 0.04, f"URL log scan regressed ({small:.3f}s -> {large:.3f}s)")

        # Quadratic ReDoS guards on 200k-char dot, hyphen, and percent-encoded inputs
        for label, payload in (
            ("dots", "a." * 100_000),
            ("hyphens", "a-" * 100_000),
            ("percent", "%41" * 67_000),
        ):
            with self.subTest(payload=label):
                t0 = perf_counter()
                res = redact_text(payload, vocab)
                chk = verify_redacted_for_outbound(res.redacted_text, vocab)
                elapsed = perf_counter() - t0
                self.assertTrue(chk.ok, chk.violations)
                self.assertLess(elapsed, 4.0, f"200k {label} scan regressed ({elapsed:.3f}s)")

        from xxn_lite_loop.retro_domains import scan_source_hosts

        for label, payload in (
            ("url_no_at", "https://" + "a" * 200_000),
            ("url_parens_no_at", "https://" + "a(b)" * 50_000),
        ):
            with self.subTest(source_url_payload=label):
                t0 = perf_counter()
                self.assertEqual(scan_source_hosts(payload), [])
                elapsed = perf_counter() - t0
                self.assertLess(elapsed, 2.0, f"200k {label} source URL scan regressed ({elapsed:.3f}s)")

    def test_invalid_redact_yaml_fails_closed(self) -> None:
        # Unknown allowlist key -> fail closed
        with self.assertRaises(ValidationError):
            parse_redact_yaml_text("v: 1\nallowlist:\n  - foo\n")
        # Duplicate key -> fail closed
        with self.assertRaises(ValidationError):
            parse_redact_yaml_text("v: 1\nterms:\n  - a\nterms:\n  - b\n")
        # Empty-matching regex -> fail closed
        for bad_re in (".*", "^", "a*", "(|foo)"):
            with self.subTest(bad_re=bad_re):
                with self.assertRaises(ValidationError):
                    parse_redact_yaml_text(f"v: 1\nregex:\n  - '{bad_re}'\n")
        # Non-existent repo_dir -> fail closed
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValidationError):
                load_redact_yaml_union(loop_home=tmp, repo_dirs=[Path(tmp) / "missing-repo"])

    def test_outbound_code_and_sql_hard_blocker_with_safe_loop_tokens_allowed(self) -> None:
        vocab = extract_sensitive_terms([], config=None)
        safe_md = (
            "建议在 `methods/delivery.md` 中补充说明，运行 `loop retro redact --check` 后再提交。\n"
            "涉及验收点 `AC-1` 与 `TE-2`，参考 `preferences.yaml` 和 `redact.yaml`。\n"
            "[已脱敏代码块-1]\n"
        )
        self.assertTrue(verify_redacted_for_outbound(safe_md, vocab).ok)

        bad_cases = [
            "残留围栏：\n```python\nprint(1)\n```\n",
            "行内函数调用 `calcTotal(order_id, price)` 泄漏",
            "行内赋值与运算 `discount = rate >= 0.8` 泄漏",
            "裸 SQL：SELECT id, amount FROM billing_orders WHERE status = 1",
            "裸代码行：\ndef compute_rebate(user_id):\n    return 0\n",
            "链式调用：\norderService.settleBalance(req);\n",
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad[:30]):
                res = verify_redacted_for_outbound(bad, vocab)
                self.assertFalse(res.ok, f"expected block for {bad!r}")
                self.assertTrue(any(v["rule"] == "code_block_not_redacted" for v in res.violations))

    def test_outbound_select_survives_apostrophes_and_unfinished_quotes(self) -> None:
        vocab = extract_sensitive_terms([], config=None)
        for text in (
            "-- select user's records\nSELECT id, amount FROM billing_orders WHERE status = 'paid'",
            "We select the repo's branch.\n\nSELECT id, total FROM order_ledger WHERE state = 'open'",
            "We select Bob's item; SELECT id FROM orders WHERE status = 'ok'",
            "We select it's mode.\nSELECT 'a;b' FROM orders",
            'select "foo\nSELECT id FROM orders WHERE name = "bar"',
        ):
            with self.subTest(text=text):
                result = verify_redacted_for_outbound(text, vocab)
                self.assertFalse(result.ok)
                self.assertTrue(any(v["rule"] == "code_block_not_redacted" for v in result.violations))
        for text in ("We select the repo's branch for review.", "已脱敏的复盘正文，建议补充验收说明。"):
            with self.subTest(text=text):
                self.assertTrue(verify_redacted_for_outbound(text, vocab).ok)

    def test_validate_redact_out_path_whitelist_and_symlink_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            retro_root = home / "work" / "team+api-1" / "6#1" / "team+api"
            partner_root = home / "roles" / "搭档"
            stage_root = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            handoff_dir = home / "handoff"
            outside_dir = root / "outside"
            for d in (retro_root, partner_root, stage_root, handoff_dir, outside_dir):
                d.mkdir(parents=True)

            env_base = {**os.environ, "XXN_LOOP_HOME": str(home)}

            # 1) 复盘 session: ONLY inside its own session root, non-hidden text file
            env_retro = {**env_base, "XXN_LOOP_SESSION_ROOT": str(retro_root)}
            ok_p = validate_redact_out_path("draft.md", cwd=str(retro_root), env=env_retro)
            self.assertEqual(ok_p, Path(os.path.realpath(str(retro_root))) / "draft.md")
            # Even if cd'd outside, 复盘 cannot write outside its session root or to <loop_home> configs
            for bad_out in (
                str(outside_dir / "escape.md"),
                str(home / ".loop-config.json"),
                str(home / "preferences.yaml"),
                str(handoff_dir / "x.md"),
                str(retro_root / ".git" / "config.md"),
                str(retro_root / ".hidden.md"),
                str(retro_root / "run.sh"),
            ):
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(bad_out, cwd=str(outside_dir), env=env_retro)

            # 2) 搭档 session: inside <loop_home>, ONLY <loop_home>/handoff/ allowed
            env_partner = {**env_base, "XXN_LOOP_SESSION_ROOT": str(partner_root)}
            ok_h = validate_redact_out_path(handoff_dir / "out.md", cwd=str(partner_root), env=env_partner)
            self.assertEqual(ok_h.name, "out.md")
            for forbidden in (
                home / ".loop-config.json",
                home / "preferences.yaml",
                home / "redact.yaml",
                home / "host.yaml",
                home / "receipt-intents" / "x.json",
                home / "write-log.json",
                partner_root / "leak.md",
            ):
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(forbidden, cwd=str(partner_root), env=env_partner)

            # 3) Symlink target escape -> blocked
            if os.name != "nt":
                sym_file = retro_root / "link.md"
                sym_file.symlink_to(home / "preferences.yaml")
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(sym_file, cwd=str(retro_root), env=env_retro)

            # 4) 阶段 / other managed roles -> always denied --out
            env_stage = {**env_base, "XXN_LOOP_SESSION_ROOT": str(stage_root)}
            with self.assertRaises(ValidationError):
                validate_redact_out_path(stage_root / "draft.md", cwd=str(stage_root), env=env_stage)


class TestRetroApplyAntiEscalation(unittest.TestCase):
    def _make_plan_and_approval(self, source_ref: str, items: list[dict[str, Any]], approvals: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
        plan = {
            "v": 1,
            "plan_id": "retro-2026-12-07-v1",
            "source_issues": [source_ref],
            "items": items,
        }
        return plan, {
            "v": 1,
            "plan_id": plan["plan_id"],
            "plan_sha256": compute_plan_sha256(plan),
            "items": [dict(a) for a in approvals],
        }

    def test_double_layer_session_root_lock_blocks_retro_session_even_after_cd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            retro_root = home / "work" / "team+api-1" / "6#1" / "team+api"
            partner_root = home / "roles" / "搭档"
            outside = root / "tmp-outside"
            for d in (retro_root, partner_root, outside):
                d.mkdir(parents=True)

            env_retro = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(retro_root)}
            with self.assertRaises(ValidationError):
                check_retro_apply_permission(cwd=str(outside), env=env_retro)

            env_partner = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}
            self.assertEqual(check_retro_apply_permission(cwd=str(partner_root), env=env_partner), "搭档")

            env_out = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env_out["XXN_LOOP_HOME"] = str(home)
            self.assertEqual(check_retro_apply_permission(cwd=str(outside), env=env_out), "outside_loop_home")

    def test_all_or_nothing_preflight_and_fingerprint_tamper_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            partner_root.mkdir(parents=True)
            env = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}

            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "acme/store-pay", "门店秘密项目", "机密群", "erp.acme-os.cn")
            cfg = {"owner": "alice", "repos": ["acme/store-pay"]}

            item_personal = {
                "id": "R-1",
                "metric_evidence": "reopen=2",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "硬配置",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "更新个人偏好",
                "target": {"file": "preferences.yaml"},
                "content": "confirm:\n  合并进基线: 开\n",
            }
            item_loop_leaking = {
                "id": "R-2",
                "metric_evidence": "ci=0",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "方法论指引",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "改进复盘提示",
                "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                "outbound_title": "复盘提示改进",
                "outbound_body": "这里意外泄漏了 acme/store-pay 和 门店秘密项目",
            }
            plan, approval = self._make_plan_and_approval(
                ref,
                [item_personal, item_loop_leaking],
                [
                    {"id": "R-1", "approved": True},
                    {"id": "R-2", "approved": True, "user_reviewed_redacted": True},
                ],
            )
            # 1) Missing cli_issues / repo_dirs on Loop item fails closed; with valid bindings, leaking body blocks all-or-nothing
            repo_a = _init_git_repo(root / "repo-store-pay", "acme/store-pay")
            for app_arg, is_dry in ((approval, False), (approval, True), (None, True)):
                with self.assertRaises(RedactionBlockedError):
                    apply_retro_plan(
                        plan, app_arg, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                        cli_issues=[ref], repo_dirs={"acme/store-pay": repo_a}, dry_run=is_dry,
                    )
                self.assertFalse((home / "preferences.yaml").exists())

            update = dict(item_personal, target={"file": "redact.yaml"},
                          content="v: 1\npublic_only:\n  regex: ['^PRJ-[0-9]+']")
            loop_item = dict(item_loop_leaking, outbound_body="PRJ-123 正文")
            eng_item = dict(loop_item, destination="工程", root_cause_category="工程规范与基建",
                            fix_layer="工程结构/校验/CI", title="工程任务", body="PRJ-123 正文",
                            target={"forge_kind": "fake", "host": "fake.local", "repo": "acme/store-pay"})
            for key in ("outbound_body", "outbound_title", "why_not_hardened"):
                del eng_item[key]
            repo_rules = repo_a / ".xxn-loop" / "redact.yaml"
            repo_rules.parent.mkdir(exist_ok=True)
            for item in (loop_item, eng_item, dict(eng_item, delivery_mode="new_loop_demand")):
                batch, consent = self._make_plan_and_approval(ref, [update, item], approval["items"])
                before = (root / "store.json").read_bytes()
                with self.assertRaises(ValidationError) as error:
                    apply_retro_plan(batch, consent, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                                     cli_issues=[ref], repo_dirs={"acme/store-pay": repo_a})
                if item["destination"] == "Loop":
                    self.assertIsInstance(error.exception, RedactionBlockedError)
                    self.assertIn("outbound_body", str(error.exception.violations))
                else:
                    self.assertIn("public_only.regex#1", str(error.exception))
                    repo_rules.write_text("v: 1\nterms: [正文]", encoding="utf-8")
                    with self.assertRaisesRegex(ValidationError, "<repo>/.xxn-loop/redact.yaml"):
                        apply_retro_plan(batch, consent, forge=forge, config={**cfg, "outbound_redact": "repo_only"},
                                         cwd=str(partner_root), env=env, repo_dirs={"acme/store-pay": repo_a})
                    repo_rules.unlink()
                    for policy in ("internal", "repo_only"):
                        preview = apply_retro_plan(batch, consent, forge=forge, config={**cfg, "outbound_redact": policy},
                                                   cwd=str(partner_root), env=env, dry_run=True)
                        self.assertTrue(preview["preflight_ok"])
                self.assertNotIn("PRJ-", str(error.exception))
                self.assertFalse((home / "redact.yaml").exists())
                self.assertEqual(before, (root / "store.json").read_bytes())

            # 2) `--dry-run` without approval emits fail-closed approval template (all flags default false);
            #    non-dry-run without approval fails closed; tampering plan.json invalidates plan_sha256 with 0 writes
            clean_loop = dict(item_loop_leaking, outbound_body="已脱敏通用改进建议")
            plan_clean = {"v": 1, "plan_id": "retro-clean", "source_issues": [ref], "items": [dict(item_personal), clean_loop]}
            with self.assertRaisesRegex(ValidationError, "审批单"):
                apply_retro_plan(
                    plan_clean, None, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"acme/store-pay": repo_a}, dry_run=False,
                )
            dry_res = apply_retro_plan(
                plan_clean, None, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                cli_issues=[ref], repo_dirs={"acme/store-pay": repo_a}, dry_run=True,
            )
            self.assertTrue(dry_res["dry_run"] and dry_res["preflight_ok"])
            tmpl = dry_res["approval_template"]
            self.assertEqual(tmpl, build_approval_template(plan_clean))
            self.assertEqual(tmpl["plan_sha256"], compute_plan_sha256(plan_clean))
            self.assertFalse(tmpl["items"][0]["approved"])
            self.assertFalse(tmpl["items"][1]["approved"])
            self.assertFalse(tmpl["items"][1]["user_reviewed_redacted"])
            self.assertEqual(dry_res["item_previews"][1]["outbound_body"], "已脱敏通用改进建议")
            self.assertFalse((home / "preferences.yaml").exists())

            # Tampering item content after approval -> top-level plan_sha256 mismatch fails closed with 0 writes
            plan_ok, approval_ok = self._make_plan_and_approval(
                ref, [dict(item_personal)], [{"id": "R-1", "approved": True}]
            )
            plan_ok["items"][0]["content"] = "confirm:\n  合并进基线: 关\n"
            with self.assertRaisesRegex(ValidationError, "plan_sha256"):
                apply_retro_plan(plan_ok, approval_ok, forge=forge, config=cfg, cwd=str(partner_root), env=env)
            self.assertFalse((home / "preferences.yaml").exists())

            # Attempting to disable confirm.合并主分支 -> rejected by parse_preferences_yaml
            bad_pref = dict(item_personal, content="confirm:\n  合并主分支: 关\n")
            plan_bad_pref, app_bad_pref = self._make_plan_and_approval(
                ref, [bad_pref], [{"id": "R-1", "approved": True}]
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(plan_bad_pref, app_bad_pref, forge=forge, config=cfg, cwd=str(partner_root), env=env)
            self.assertFalse((home / "preferences.yaml").exists())

    def test_three_destinations_apply_new_loop_demand_rc4_and_independent_loop_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            outside = root / "outside"
            partner_root.mkdir(parents=True)
            outside.mkdir(parents=True)
            env_partner = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}
            env_out = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env_out["XXN_LOOP_HOME"] = str(home)

            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "team/api", "订单导出重构", "订单跟进群", "api.corp.local")
            cfg = {"owner": "alice", "repos": ["team/api"]}

            # 1) Engineering branch_pr: missing explicit_direct_edit_approved or main branch -> rejected
            item_bpr = {
                "id": "R-BPR",
                "metric_evidence": "ci=0.5",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "branch_pr",
                "proposal": "补充单测脚本",
                "target": {"forge_kind": " FAKE ", "host": " FaKe.Local ", "repo": "team/api", "target_branch": "feat/add-tests"},
                "title": "补单测",
                "body": "详情",
            }
            p_bpr, a_bpr_no_flag = self._make_plan_and_approval(ref, [item_bpr], [{"id": "R-BPR", "approved": True}])
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_bpr, a_bpr_no_flag, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)

            item_bpr_main = dict(item_bpr, target={**item_bpr["target"], "target_branch": "main"})
            p_main, a_main = self._make_plan_and_approval(
                ref, [item_bpr_main], [{"id": "R-BPR", "approved": True, "explicit_direct_edit_approved": True}]
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_main, a_main, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)

            # Compliant branch_pr + personal + eng issue + new_loop_demand + Loop fork_pr (selective approval skips R-SKIP)
            item_personal = {
                "id": "R-PER",
                "metric_evidence": "wait=4d",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "硬配置",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "开启自动合并进基线",
                "target": {"file": "preferences.yaml"},
                "content": "confirm:\n  合并进基线: 关\n",
            }
            item_eng_issue = {
                "id": "R-ENG",
                "metric_evidence": "ci=0",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "补契约测试",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": "team/api"},
                "title": "补齐接口契约测试",
                "body": "基于复盘指标数据建议补充契约测试",
                "labels": ["tech-debt"],
            }
            item_new_demand = {
                "id": "R-NEW",
                "metric_evidence": "escape=2",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "new_loop_demand",
                "proposal": "发起环境验证自动化需求",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": "team/api"},
                "title": "环境验证自动化补齐",
                "body": "需求说明：补齐阶段 4 验证脚本。",
            }
            item_loop_fork = {
                "id": "R-LOOP",
                "metric_evidence": "noncompliance=2",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "语义指引无法静态检查",
                "destination": "Loop",
                "delivery_mode": "fork_pr",
                "proposal": "补充方法论反例",
                "target": {
                    "forge_kind": "fake",
                    "host": "github.com",
                    "loop_repo": "xxn971205/xxn-lite-loop",
                    "fork_repo": "someone/xxn-lite-loop",
                    "head_branch": "docs/retro-tip",
                },
                "outbound_title": "在通用方法论补充前置复述提醒",
                "outbound_body": "已脱敏建议正文，不含任何业务仓和凭据信息。",
                "counterexample_summary": "某次短需求未先复述目标即直接改代码。",
            }
            item_skip = dict(item_eng_issue, id="R-SKIP", title="未勾选不应创建")

            # new_loop_demand outside 搭档 dir MUST be rejected
            p_nd, a_nd = self._make_plan_and_approval(ref, [item_new_demand], [{"id": "R-NEW", "approved": True}])
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_nd, a_nd, forge=forge, config=cfg, cwd=str(outside), env=env_out)

            plan_all, app_all = self._make_plan_and_approval(
                ref,
                [item_personal, item_eng_issue, item_new_demand, item_bpr, item_loop_fork, item_skip],
                [
                    {"id": "R-PER", "approved": True},
                    {"id": "R-ENG", "approved": True},
                    {"id": "R-NEW", "approved": True},
                    {"id": "R-BPR", "approved": True, "explicit_direct_edit_approved": True},
                    {"id": "R-LOOP", "approved": True, "user_reviewed_redacted": True},
                    {"id": "R-SKIP", "approved": False},
                ],
            )
            # Template generated for mixed destinations defaults all confirmation flags to false
            mixed_tmpl = build_approval_template(plan_all)
            tmpl_by_id = {x["id"]: x for x in mixed_tmpl["items"]}
            self.assertFalse(tmpl_by_id["R-BPR"]["explicit_direct_edit_approved"])
            self.assertFalse(tmpl_by_id["R-LOOP"]["user_reviewed_redacted"])
            self.assertTrue(all(x["approved"] is False for x in mixed_tmpl["items"]))
            repo_api = _init_git_repo(root / "repo-api", "team/api")
            res = apply_retro_plan(
                plan_all, app_all, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                cli_issues=[ref], repo_dirs={"team/api": repo_api},
            )
            self.assertEqual(res["skipped_ids"], ["R-SKIP"])
            by_id = {r["id"]: r for r in res["results"]}
            self.assertEqual(by_id["R-PER"]["execution_status"], "applied")
            self.assertTrue((home / "preferences.yaml").is_file())
            self.assertEqual(by_id["R-ENG"]["execution_status"], "applied")
            self.assertEqual(by_id["R-NEW"]["execution_status"], "applied")
            # Verify new_loop_demand created a genuine Loop issue with intake comment
            new_iss = forge.get_issue(by_id["R-NEW"]["issue"])
            self.assertIn("loop", new_iss["labels"])
            self.assertTrue(any('"kind":"intake"' in c["body"] for c in new_iss["comments"]))
            # Verify branch_pr and fork_pr honestly report prepared_bundle, preserve forge_kind/host, and exclude audit_map
            self.assertEqual(by_id["R-BPR"]["execution_status"], "prepared_bundle")
            bpr_doc = json.loads(Path(by_id["R-BPR"]["bundle_path"]).read_text(encoding="utf-8"))
            self.assertEqual(bpr_doc["forge_kind"], "fake")
            self.assertEqual(bpr_doc["host"], "fake.local")
            for adapter, kind, supplied_host, expected_host in (
                (GitHubForge(host="github.com", base_env={}), "github", " API.GitHub.COM ", "github.com"),
                (GitLabForge(host="gitlab.corp.local", base_env={}), "gitlab", " GitLab.Corp.Local ", "gitlab.corp.local"),
            ):
                with self.subTest(kind=kind):
                    item_real_bpr = dict(item_bpr, target={
                        "forge_kind": kind.upper(), "host": supplied_host,
                        "repo": " team/api ", "target_branch": " feat/add-tests ",
                    })
                    p_real, a_real = self._make_plan_and_approval(
                        ref, [item_real_bpr], [{"id": "R-BPR", "approved": True, "explicit_direct_edit_approved": True}]
                    )
                    with mock.patch.object(adapter, "create_issue") as create_issue:
                        real_res = apply_retro_plan(
                            p_real, a_real, forge=adapter, config=cfg, cwd=str(partner_root), env=env_partner,
                        )
                    create_issue.assert_not_called()
                    doc = json.loads(Path(real_res["results"][0]["bundle_path"]).read_text(encoding="utf-8"))
                    self.assertEqual(
                        (doc["forge_kind"], doc["host"], doc["repo"], doc["target_branch"]),
                        (kind, expected_host, "team/api", "feat/add-tests"),
                    )
            self.assertEqual(by_id["R-LOOP"]["execution_status"], "prepared_bundle")
            fork_doc = json.loads(Path(by_id["R-LOOP"]["bundle_path"]).read_text(encoding="utf-8"))
            self.assertNotIn("audit_map", fork_doc)
            self.assertEqual(fork_doc["forge_kind"], "fake")
            self.assertEqual(fork_doc["host"], "github.com")
            # Skipped item never created
            all_titles = [
                forge.get_issue(f"team/api#{n}")["title"] for n in (1, 2, 3)
            ]
            self.assertNotIn("未勾选不应创建", all_titles)

            # 2) Stage B interruption on new_loop_demand propagates CommitStageError(exit_code=4) & aborts rest
            class _StageBFailFakeForge(FakeForge):
                def add_comment(self, issue_ref: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
                    raise ForgeNetworkError("Stage B intake write failed", sent=True)

            ff_fail = _StageBFailFakeForge(root / "store.json")
            item_after = dict(item_eng_issue, id="R-AFTER", title="中止后绝不执行")
            p_rc4, a_rc4 = self._make_plan_and_approval(
                ref,
                [item_new_demand, item_after],
                [{"id": "R-NEW", "approved": True}, {"id": "R-AFTER", "approved": True}],
            )
            with self.assertRaises(CommitStageError) as ctx_err:
                apply_retro_plan(p_rc4, a_rc4, forge=ff_fail, config=cfg, cwd=str(partner_root), env=env_partner)
            self.assertEqual(ctx_err.exception.exit_code, 4)
            self.assertTrue(ctx_err.exception.issue_ref.startswith("team/api#"))
            self.assertTrue(ctx_err.exception.recovery)

    def test_loop_destination_never_falls_back_to_business_gitlab_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            outside = root / "outside"
            home.mkdir()
            outside.mkdir()
            env_out = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env_out["XXN_LOOP_HOME"] = str(home)

            # Business forge is MultiRepoForge backed by GitLabForge (must NEVER receive Loop create_issue!)
            gl = GitLabForge(host="gitlab.corp.local", pinned_token="tok", runner=mock.MagicMock(), base_env={})
            gl.create_issue = mock.MagicMock(side_effect=AssertionError("MUST NOT route Loop issue to business GitLab!"))
            gl.get_issue = mock.MagicMock(
                return_value={
                    "repo": "corp/app", "number": 1, "ref": "corp/app#1", "title": "内部改造",
                    "assignee": "alice", "assignees": ["alice"], "labels": ["loop"], "state": "open", "comments": [],
                }
            )
            multi = MultiRepoForge(
                main_repo="corp/app",
                default_adapter=gl,
                repo_adapters={"corp/app": gl},
                repo_targets={
                    "corp/app": RepoTargetConfig(
                        repo="corp/app", forge="gitlab", host="gitlab.corp.local", scheme="https", owner="alice", repo_config={}
                    )
                },
            )

            item_loop = {
                "id": "R-LOOP-GH",
                "metric_evidence": "noncompliance=3",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "提示词规范",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "补充方法论",
                "target": {"forge_kind": "github", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                "outbound_title": "方法论补充说明",
                "outbound_body": "已彻底脱敏的通用建议正文。",
            }
            plan, approval = self._make_plan_and_approval(
                "corp/app#1",
                [item_loop],
                [{"id": "R-LOOP-GH", "approved": True, "user_reviewed_redacted": True}],
            )
            dedicated_gh = mock.MagicMock()
            dedicated_gh.create_issue.return_value = {"ref": "xxn971205/xxn-lite-loop#99", "url": "https://github.com/xxn971205/xxn-lite-loop/issues/99"}

            called_factory: list[tuple[str, str]] = []

            def _factory(fk: str, host: str) -> Any:
                called_factory.append((fk, host))
                return dedicated_gh

            corp_repo = _init_git_repo(root / "corp-app", "corp/app", host="gitlab.corp.local")
            res = apply_retro_plan(
                plan, approval, forge=multi, config={"owner": "alice", "repos": ["corp/app"]},
                cwd=str(outside), env=env_out, cli_issues=["corp/app#1"],
                repo_dirs={"corp/app": corp_repo}, loop_forge_factory=_factory,
            )
            self.assertEqual(called_factory, [("github", "github.com")])
            dedicated_gh.create_issue.assert_called_once()
            # Ensure assignee="" so company username is not leaked to public Loop repo
            _, kwargs = dedicated_gh.create_issue.call_args
            self.assertEqual(kwargs["assignee"], "")
            self.assertEqual(kwargs["repo"], "xxn971205/xxn-lite-loop")
            gl.create_issue.assert_not_called()
            self.assertEqual(res["results"][0]["execution_status"], "applied")

    def test_loop_source_host_matches_direct_and_default_read_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = FakeForge(root / "source.json")
            ref = _seed_source_issue(source, "corp/app", "内部改造", "业务群", "app.corp.local")
            home = root / "loop-home"
            env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            env["XXN_LOOP_HOME"] = str(home)
            item = {
                "id": "R-HOST",
                "metric_evidence": "noncompliance=1",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "语义指引",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "补充说明",
                "target": {"forge_kind": "github", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                "outbound_title": "通用建议",
                "outbound_body": "已脱敏的正文。",
            }
            plan, approval = self._make_plan_and_approval(ref, [item], [{
                "id": "R-HOST", "approved": True, "user_reviewed_redacted": True,
            }])
            wrong_dir = _init_git_repo(root / "wrong", "corp/app", host="unrelated.example.net")
            for adapter, good_host in (
                (GitHubForge(host="GitHub.COM", base_env={}), "API.GitHub.COM"),
                (GitLabForge(host="GitLab.Corp.Local", base_env={}), "gitlab.corp.local"),
            ):
                good_dir = _init_git_repo(root / type(adapter).__name__, "corp/app", host=good_host)
                fallback = MultiRepoForge(
                    main_repo="corp/main", default_adapter=adapter, repo_adapters={}, repo_targets={},
                )
                for forge in (adapter, fallback):
                    with self.subTest(adapter=type(adapter).__name__, routed=forge is fallback):
                        loop_factory = mock.Mock()
                        kwargs = {
                            "forge": forge, "config": {"owner": "alice"}, "cwd": str(root), "env": env,
                            "cli_issues": [ref],
                            "loop_forge_factory": loop_factory, "dry_run": True,
                        }
                        with mock.patch.object(adapter, "get_issue", wraps=source.get_issue) as get_issue:
                            with self.assertRaisesRegex(ValidationError, "仓名/主机不匹配"):
                                apply_retro_plan(plan, approval, repo_dirs={"corp/app": wrong_dir}, **kwargs)
                            get_issue.assert_called_once_with(ref)
                            loop_factory.assert_not_called()
                            result = apply_retro_plan(plan, approval, repo_dirs={"corp/app": good_dir}, **kwargs)
                            self.assertTrue(result["preflight_ok"])
                        loop_factory.assert_called_once_with("github", "github.com")
                        loop_factory.return_value.create_issue.assert_not_called()

    def test_loop_five_locks_envelope_tamper_missing_repo_dir_counterexample_leak_and_symlink_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            repo_a = _init_git_repo(root / "repo-a", "team/api")
            outside = root / "outside"
            for d in (partner_root, outside):
                d.mkdir(parents=True)
            env = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}

            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "team/api", "门店核心账单", "财务群", "bill.corp.local")
            cfg = {"owner": "alice", "repos": ["team/api"]}

            base_loop = {
                "id": "R-L1",
                "metric_evidence": "noncompliance=2",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "语义指引",
                "destination": "Loop",
                "delivery_mode": "fork_pr",
                "proposal": "补充反例",
                "target": {
                    "forge_kind": "fake",
                    "host": "github.com",
                    "loop_repo": "xxn971205/xxn-lite-loop",
                    "fork_repo": "alice-fork/xxn-lite-loop",
                    "head_branch": "docs/tip",
                },
                "outbound_title": "脱敏标题",
                "outbound_body": "脱敏正文",
                "counterexample_summary": "脱敏反例摘要",
            }
            # 1) Missing user_reviewed_redacted -> rejected
            p1, a1 = self._make_plan_and_approval(
                ref, [base_loop], [{"id": "R-L1", "approved": True}]
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(
                    p1, a1, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"team/api": repo_a},
                )

            # 2) Tampered host / loop_repo with stale top-level plan_sha256 -> rejected
            p_orig, a_orig = self._make_plan_and_approval(
                ref, [base_loop],
                [{"id": "R-L1", "approved": True, "user_reviewed_redacted": True}],
            )
            tampered_host = dict(base_loop, target={**base_loop["target"], "host": "evil.example.org"})
            p2 = dict(p_orig, items=[tampered_host])
            with self.assertRaisesRegex(ValidationError, "plan_sha256"):
                apply_retro_plan(
                    p2, a_orig, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"team/api": repo_a},
                )

            # 3) Clean body, but counterexample_summary leaks business term -> RedactionBlockedError
            leaked_ce = dict(base_loop, counterexample_summary="某次在 team/api 的 门店核心账单 漏校验")
            p3, a3 = self._make_plan_and_approval(
                ref, [leaked_ce],
                [{"id": "R-L1", "approved": True, "user_reviewed_redacted": True}],
            )
            with self.assertRaises(RedactionBlockedError):
                apply_retro_plan(
                    p3, a3, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"team/api": repo_a},
                )

            for field in ("outbound_body", "outbound_title", "counterexample_summary"):
                plan, approval = self._make_plan_and_approval(
                    ref, [dict(base_loop, **{field: "gpt-example"})],
                    [{"id": "R-L1", "approved": True, "user_reviewed_redacted": True}],
                )
                with self.subTest(field=field), self.assertRaises(RedactionBlockedError):
                    apply_retro_plan(plan, approval, forge=forge, config=cfg, cwd=str(partner_root),
                                     env=env, cli_issues=[ref], repo_dirs={"team/api": repo_a})

            # 4) Directory coverage and input shapes are checked before outbound delivery.
            p4, a4 = self._make_plan_and_approval(
                ref, [base_loop],
                [{"id": "R-L1", "approved": True, "user_reviewed_redacted": True}],
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(
                    p4, a4, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"other/repo": repo_a},
                )
            valid_dirs = {"team/api": repo_a}
            with mock.patch.object(forge, "get_issue", wraps=forge.get_issue) as get_issue:
                for bad_issues in (None, [], ref, ref.encode(), {ref: True}, [[ref]], [42], [ref, " "], ["team/api#2"]):
                    with self.subTest(cli_issues=bad_issues), self.assertRaisesRegex(ValidationError, "--issue"):
                        apply_retro_plan(
                            p4, a4, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                            cli_issues=bad_issues, repo_dirs=valid_dirs,
                        )
                for bad_dirs in (None, [repo_a], {**valid_dirs, 1: repo_a}, {" ": repo_a}, {"team/api": " "}, {"team/api": 42}):
                    with self.subTest(repo_dirs=bad_dirs), self.assertRaisesRegex(ValidationError, "repo_dirs|本地目录映射"):
                        apply_retro_plan(
                            p4, a4, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                            cli_issues=[ref], repo_dirs=bad_dirs,
                        )
                get_issue.assert_not_called()
            for issue_container in ([f" {ref} ", ref], (ref,), {ref}, frozenset({ref})):
                with self.subTest(cli_issues=issue_container):
                    result = apply_retro_plan(
                        p4, a4, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                        cli_issues=issue_container, repo_dirs=valid_dirs, dry_run=True,
                    )
                    self.assertTrue(result["preflight_ok"])

            # 5) fork_repo == loop_repo, head_branch == main, OR gitlab forge_kind on fork_pr -> rejected
            for bad_tgt in (
                {**base_loop["target"], "fork_repo": "xxn971205/xxn-lite-loop"},
                {**base_loop["target"], "head_branch": "main"},
                {**base_loop["target"], "forge_kind": "gitlab", "host": "gitlab.corp.local"},
            ):
                bad_item = dict(base_loop, target=bad_tgt)
                p5, a5 = self._make_plan_and_approval(
                    ref, [bad_item],
                    [{"id": "R-L1", "approved": True, "user_reviewed_redacted": True}],
                )
                with self.assertRaises(ValidationError):
                    apply_retro_plan(
                        p5, a5, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                        cli_issues=[ref], repo_dirs={"team/api": repo_a},
                    )

            # 6) Path traversal in item.id -> rejected
            bad_id_item = dict(base_loop, id="../escape")
            p6, a6 = self._make_plan_and_approval(
                ref, [bad_id_item],
                [{"id": "../escape", "approved": True, "user_reviewed_redacted": True}],
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(
                    p6, a6, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                    cli_issues=[ref], repo_dirs={"team/api": repo_a},
                )

            # 7) Symlink <loop_home>/handoff -> blocked for both redact --out and retro apply bundle
            if os.name != "nt":
                (home / "handoff").symlink_to(outside)
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(home / "handoff" / "draft.md", cwd=str(partner_root), env=env)
                with self.assertRaises(ValidationError):
                    apply_retro_plan(
                        p4, a4, forge=forge, config=cfg, cwd=str(partner_root), env=env,
                        cli_issues=[ref], repo_dirs={"team/api": repo_a},
                    )

    def test_r1_security_and_quality_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "Loop-Home"
            partner_root = home / "roles" / "搭档"
            outside = root / "outside"
            repo_a = root / "repo-a"
            for d in (partner_root, outside, repo_a):
                d.mkdir(parents=True)
            env_partner = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}

            # R1-B3: quoted SQL, multiline SQL, and blockquoted markdown fences MUST be blocked
            vocab_empty = extract_sensitive_terms([], config=None)
            for leaky in (
                'SELECT id FROM "billing_orders" WHERE status = 1',
                "SELECT id, amount\nFROM public.orders\nWHERE active = true",
                "> ```python\n> secret_fn(1)\n> ```",
            ):
                with self.subTest(leaky=leaky[:24]):
                    res = verify_redacted_for_outbound(leaky, vocab_empty)
                    self.assertFalse(res.ok)
                    self.assertTrue(any(v["rule"] == "code_block_not_redacted" for v in res.violations))

            # R1-Note: zero-width lookahead regex, dangling symlink redact.yaml, explicit single-char person, ordinary comment author
            with self.assertRaises(ValidationError):
                parse_redact_yaml_text("v: 1\nregex:\n  - '(?=a)'\n")
            if os.name != "nt":
                dangling_dir = root / "dangling-home"
                dangling_dir.mkdir()
                (dangling_dir / "redact.yaml").symlink_to(root / "nonexistent.yaml")
                with self.assertRaises(ValidationError):
                    load_redact_yaml_union(loop_home=dangling_dir)

            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "team/api", "对账中心", "对账群", "acc.corp.local")
            forge.add_comment(ref, "普通人类讨论评论", author="human_reviewer")
            folded = fold_issue_for_command(forge.get_issue(ref), "alice", forge=forge)
            single_person_cfg = parse_redact_yaml_text("v: 1\npeople:\n  - 王\n")
            vocab_p = extract_sensitive_terms([folded], config={"owner": "alice"}, redact_cfg=single_person_cfg)
            self.assertIn("human_reviewer", vocab_p.terms_by_category["person"])
            self.assertIn("王", vocab_p.terms_by_category["person"])

            # R1-B4: macOS case-alias path inside <loop_home> MUST NOT bypass whitelist
            if sys.platform == "darwin":
                lower_methods = Path(str(home).lower()) / "methods" / "evil.md"
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(lower_methods, cwd=str(outside), env={**os.environ, "XXN_LOOP_HOME": str(home)})
                lower_state = Path(str(home).lower()) / "state" / "bundle"
                from xxn_lite_loop.retro_redact import validate_out_dir_path
                with self.assertRaises(ValidationError):
                    validate_out_dir_path(lower_state, cwd=str(outside), env={**os.environ, "XXN_LOOP_HOME": str(home)})

            # R1-Q4: passing `env=os.environ` explicitly MUST preserve env & match omitted `env`
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                self.assertEqual(check_retro_apply_permission(cwd=str(partner_root), env=os.environ), "搭档")
                self.assertEqual(os.environ.get("XXN_LOOP_HOME"), str(home))

            # R1-B1 + B6: engineering issue targeting non-business repo OR comma-joined loop label MUST fail
            cfg = {"owner": "alice", "repos": ["team/api"]}
            bad_repo_issue = {
                "id": "R-BAD-REPO",
                "metric_evidence": "ci=0",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "跨仓误写",
                "target": {"forge_kind": "fake", "host": "github.com", "repo": "xxn971205/xxn-lite-loop"},
                "title": "业务机密",
                "body": "未脱敏业务内容",
            }
            p_br, a_br = self._make_plan_and_approval(ref, [bad_repo_issue], [{"id": "R-BAD-REPO", "approved": True}])
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_br, a_br, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)

            comma_loop_issue = dict(
                bad_repo_issue,
                id="R-COMMA",
                target={"forge_kind": "fake", "host": "fake.local", "repo": "team/api"},
                labels=["bug,loop"],
            )
            p_cl, a_cl = self._make_plan_and_approval(ref, [comma_loop_issue], [{"id": "R-COMMA", "approved": True}])
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_cl, a_cl, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)

            # R1-B5: invalid new_loop_demand frontmatter (empty repos) OR partner cd'd outside MUST block hints.md write
            item_hints = {
                "id": "R-HINTS",
                "metric_evidence": "reopen=2",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "个人习惯提示",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "写提示",
                "target": {"file": "hints.md"},
                "content": "# 个人提示\n先检查再提交。\n",
            }
            item_bad_new = {
                "id": "R-BAD-NEW",
                "metric_evidence": "escape=1",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "new_loop_demand",
                "proposal": "建单",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": "team/api"},
                "title": "新需求",
                "body": "---\nrepos: []\n---\n正文内容",
            }
            for newline in ("\n", "\r\n", "\r"):
                with self.subTest(newline=newline):
                    bad_new = dict(item_bad_new, body=item_bad_new["body"].replace("\n", newline))
                    p_b5, a_b5 = self._make_plan_and_approval(
                        ref, [item_hints, bad_new], [{"id": "R-HINTS", "approved": True}, {"id": "R-BAD-NEW", "approved": True}]
                    )
                    with self.assertRaises(ValidationError):
                        apply_retro_plan(p_b5, a_b5, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)
                    self.assertFalse((home / "hints.md").exists())

            # Partner session cd'd outside cannot pass new_loop_demand preflight either
            item_ok_new = dict(item_bad_new, body="合法需求正文")
            p_b5b, a_b5b = self._make_plan_and_approval(
                ref, [item_hints, item_ok_new], [{"id": "R-HINTS", "approved": True}, {"id": "R-BAD-NEW", "approved": True}]
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_b5b, a_b5b, forge=forge, config=cfg, cwd=str(outside), env=env_partner)
            self.assertFalse((home / "hints.md").exists())

            # R1-Q7: omitted `approved` key in approval item skips cleanly without failing batch
            p_q7, a_q7 = self._make_plan_and_approval(
                ref, [item_hints, item_ok_new], [{"id": "R-HINTS", "approved": True}, {"id": "R-BAD-NEW"}]
            )
            res_q7 = apply_retro_plan(p_q7, a_q7, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)
            self.assertEqual(res_q7["skipped_ids"], ["R-BAD-NEW"])
            self.assertTrue((home / "hints.md").is_file())

            # R1-B1 (MultiRepoForge): unowned cross-repo MUST fail preflight with ForgeAuthError; owned cross-repo uses sub-repo owner
            from xxn_lite_loop.forge import ForgeAuthError
            from xxn_lite_loop.retro_apply import _resolve_independent_loop_forge

            gl_main = GitLabForge(host="gitlab.corp.local", pinned_token="tok", runner=mock.MagicMock(), base_env={})
            gh_sub = GitHubForge(host="ghe.corp.local", pinned_token="tok2", runner=mock.MagicMock(), base_env={})
            gh_sub.create_issue = mock.MagicMock(
                return_value={"ref": "sub/svc#7", "url": "https://ghe.corp.local/sub/svc/issues/7"}
            )
            multi_unowned = MultiRepoForge(
                main_repo="corp/app",
                default_adapter=gl_main,
                repo_adapters={"corp/app": gl_main, "sub/svc": gh_sub},
                repo_targets={
                    "corp/app": RepoTargetConfig("corp/app", "gitlab", "gitlab.corp.local", "https", "alice", {}),
                    "sub/svc": RepoTargetConfig("sub/svc", "github", "ghe.corp.local", "https", None, {}),
                },
                unowned_cross_repos={"sub/svc"},
            )
            eng_sub_item = {
                "id": "R-SUB",
                "metric_evidence": "ci=0",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "issue",
                "proposal": "跨仓建议",
                "target": {"forge_kind": "github", "host": "ghe.corp.local", "repo": "sub/svc"},
                "title": "子仓建议",
                "body": "正文",
            }
            p_sub, a_sub = self._make_plan_and_approval("corp/app#1", [eng_sub_item], [{"id": "R-SUB", "approved": True}])
            sub_cfg = {"owner": "alice", "repos": ["corp/app", "sub/svc"]}
            with self.assertRaises(ForgeAuthError):
                apply_retro_plan(p_sub, a_sub, forge=multi_unowned, config=sub_cfg, cwd=str(partner_root), env=env_partner)
            gh_sub.create_issue.assert_not_called()

            multi_owned = MultiRepoForge(
                main_repo="corp/app",
                default_adapter=gl_main,
                repo_adapters={"corp/app": gl_main, "sub/svc": gh_sub},
                repo_targets={
                    "corp/app": RepoTargetConfig("corp/app", "gitlab", "gitlab.corp.local", "https", "alice", {}),
                    "sub/svc": RepoTargetConfig("sub/svc", "github", "ghe.corp.local", "https", "sub_owner", {}),
                },
            )
            res_sub = apply_retro_plan(p_sub, a_sub, forge=multi_owned, config=sub_cfg, cwd=str(partner_root), env=env_partner)
            self.assertEqual(res_sub["results"][0]["execution_status"], "applied")
            gh_sub.create_issue.assert_called_once_with("sub/svc", "子仓建议", "正文", "sub_owner", labels=[])

            # R1-B7: standalone Loop GitHubForge MUST scope env and strip GH_ENTERPRISE_TOKEN for github.com
            loop_gh = _resolve_independent_loop_forge(
                {"forge_kind": "github", "host": "github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                business_forge=multi_owned,
                env={"GH_TOKEN": "pub_tok", "GH_ENTERPRISE_TOKEN": "corp_ghe_tok", "GITLAB_TOKEN": "corp_gl_tok"},
            )
            self.assertIsInstance(loop_gh, GitHubForge)
            self.assertNotIn("GH_ENTERPRISE_TOKEN", loop_gh._client._base_env)
            self.assertNotIn("GITLAB_TOKEN", loop_gh._client._base_env)
            self.assertEqual(loop_gh._client._base_env.get("GH_TOKEN"), "pub_tok")

            # R1-B1 (branch_pr): engineering branch_pr targeting non-business Loop repo MUST also fail preflight
            bad_bpr = {
                "id": "R-BAD-BPR",
                "metric_evidence": "ci=0",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "branch_pr",
                "proposal": "误指公开仓",
                "target": {
                    "forge_kind": "fake",
                    "host": "fake.local",
                    "repo": "xxn971205/xxn-lite-loop",
                    "target_branch": "feat/x",
                },
            }
            p_bbpr, a_bbpr = self._make_plan_and_approval(
                ref, [bad_bpr], [{"id": "R-BAD-BPR", "approved": True, "explicit_direct_edit_approved": True}]
            )
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_bbpr, a_bbpr, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner)

    def test_r2_security_and_quality_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            outside = root / "outside"
            for d in (partner_root, outside):
                d.mkdir(parents=True)
            env_partner = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}

            # R2-B3: Chinese quoted SQL table name & >200-char multiline SELECT column list MUST be blocked
            vocab_empty = extract_sensitive_terms([], config=None)
            long_cols = ",\n  ".join(f"col_{i:02d}" for i in range(40))
            for leaky in (
                'SELECT id FROM "订单表"',
                "Select id fRoM `订单表`",
                "SELECT id FROM [订单表]",
                "SELECT id FROM 订单表",
                "SELECT 'a;b' FROM orders",
                "SELECT 'it''s;ok' FROM orders",
                'SELECT "a;b" FROM "订单表"',
                "SELECT 'a'';b'\nFROM orders",
                'SELECT "a"";b"\nFROM orders',
                f"SELECT\n  {long_cols}\nFROM public.orders\nWHERE active = true",
            ):
                with self.subTest(leaky=leaky[:28]):
                    res = verify_redacted_for_outbound(leaky, vocab_empty)
                    self.assertFalse(res.ok)
                    self.assertTrue(any(v["rule"] == "code_block_not_redacted" for v in res.violations))
            for clean in (
                "SELECT 'from example';",
                "SELECT " + "sample, " * 6250,
                "SELECT '" + "a;''b" * 10000,
                "SELECT " * 7143,
            ):
                with self.subTest(clean_prefix=clean[:28], size=len(clean)):
                    self.assertTrue(verify_redacted_for_outbound(clean, vocab_empty).ok)
            self.assertFalse(verify_redacted_for_outbound(
                "SELECT 'from example'; SELECT 'a;b' FROM orders", vocab_empty,
            ).ok)

            # R2-Notes: `(?=example)` zero-width regex & dangling `.xxn-loop` dir symlink MUST fail closed
            with self.assertRaises(ValidationError):
                parse_redact_yaml_text("v: 1\nregex:\n  - '(?=example)'\n")
            if os.name != "nt":
                dangling_repo = root / "dangling-repo"
                dangling_repo.mkdir()
                (dangling_repo / ".xxn-loop").symlink_to(root / "missing-loop-dir")
                with self.assertRaises(ValidationError):
                    load_redact_yaml_union(loop_home=home, repo_dirs=[dangling_repo])

            # R2-B2 (authors): ordinary comment authors `web` and `q` MUST be captured & blocked on outbound
            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "team/api", "财务结算", "财务群", "fin.corp.local")
            forge.add_comment(ref, "收到", author="web")
            forge.add_comment(ref, "好的", author="q")
            folded = fold_issue_for_command(forge.get_issue(ref), "alice", forge=forge)
            vocab_auth = extract_sensitive_terms([folded], config={"owner": "alice"})
            self.assertIn("web", vocab_auth.terms_by_category["person"])
            self.assertIn("q", vocab_auth.terms_by_category["person"])
            self.assertFalse(verify_redacted_for_outbound("联系 web 或 q 确认", vocab_auth).ok)

            # R2-B4 + Q3: symlink inside `<loop_home>/handoff` followed by `..` MUST be rejected;
            # existing regular file as `out_dir` MUST be rejected in dry_run & before writing hints.md
            from xxn_lite_loop.retro_redact import validate_out_dir_path

            if os.name != "nt":
                sub_out = outside / "sub"
                sub_out.mkdir()
                (home / "handoff").mkdir(parents=True)
                (home / "handoff" / "link_out").symlink_to(sub_out)
                escaped_file = home / "handoff" / "link_out" / ".." / "escape.md"
                with self.assertRaises(ValidationError):
                    validate_redact_out_path(escaped_file, cwd=str(partner_root), env=env_partner)
                with self.assertRaises(ValidationError):
                    validate_out_dir_path(home / "handoff" / "link_out" / ".." / "escape_dir", cwd=str(partner_root), env=env_partner)

            regular_file = outside / "not_a_dir.txt"
            regular_file.write_text("file", encoding="utf-8")
            with self.assertRaises(ValidationError):
                validate_out_dir_path(regular_file, cwd=str(partner_root), env=env_partner)
            with self.assertRaises(ValidationError):
                validate_out_dir_path(regular_file / "child", cwd=str(partner_root), env=env_partner)

            # R2-B7: `api.github.com` host alias MUST normalize to `github.com` & strip GH_ENTERPRISE_TOKEN
            from xxn_lite_loop.retro_apply import _resolve_independent_loop_forge

            gl_main = GitLabForge(host="gitlab.corp.local", pinned_token="tok", runner=mock.MagicMock(), base_env={})
            loop_gh = _resolve_independent_loop_forge(
                {"forge_kind": "github", "host": "api.github.com", "loop_repo": "xxn971205/xxn-lite-loop"},
                business_forge=gl_main,
                env={"GH_HOST": "api.github.com", "GH_ENTERPRISE_TOKEN": "corp_ghe_tok", "GH_TOKEN": "pub_tok"},
            )
            self.assertIsInstance(loop_gh, GitHubForge)
            self.assertEqual(loop_gh._client.host, "github.com")
            self.assertNotIn("GH_ENTERPRISE_TOKEN", loop_gh._client._base_env)
            self.assertNotIn("GH_HOST", loop_gh._client._base_env)

            # R2-B1/B5 + Q1: (a) env-scoped corrupted write_log fails dry_run & before hints.md;
            # (b) mismatched XXN_LOOP_SESSION_ROOT fails dry_run & before hints.md;
            # (c) a different sub-repo owner is accepted only for ordinary engineering issues.
            item_hints = {
                "id": "R-H",
                "metric_evidence": "reopen=1",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "提示",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "写提示",
                "target": {"file": "hints.md"},
                "content": "# 提示\n先检查。\n",
            }
            item_new = {
                "id": "R-N",
                "metric_evidence": "escape=1",
                "root_cause_category": "工程规范与基建",
                "fix_layer": "工程结构/校验/CI",
                "destination": "工程",
                "delivery_mode": "new_loop_demand",
                "proposal": "建新需求",
                "target": {"forge_kind": "fake", "host": "fake.local", "repo": "team/api"},
                "title": "新需求",
                "body": "需求正文",
            }
            p_wl, a_wl = self._make_plan_and_approval(
                ref, [item_hints, item_new], [{"id": "R-H", "approved": True}, {"id": "R-N", "approved": True}]
            )
            cfg = {"owner": "alice", "repos": ["team/api"]}
            # (a) Corrupt write-log under env XXN_LOOP_HOME (NOT process env)
            home_corrupt = root / "corrupt-home"
            corrupt_partner = home_corrupt / "roles" / "搭档"
            corrupt_partner.mkdir(parents=True)
            (home_corrupt / "write-log.jsonl").write_text("{corrupt json\n{\"v\": 1}\n", encoding="utf-8")
            env_corrupt = {**os.environ, "XXN_LOOP_HOME": str(home_corrupt), "XXN_LOOP_SESSION_ROOT": str(corrupt_partner)}
            # A real adapter resolves the default log through XXN_LOOP_HOME.
            gh_fake = GitHubForge(host="github.com", pinned_token="tok", runner=mock.MagicMock(), base_env={})
            item_new_gh = dict(item_new, target={"forge_kind": "github", "host": "github.com", "repo": "team/api"})
            p_wlg, a_wlg = self._make_plan_and_approval(
                ref, [item_hints, item_new_gh], [{"id": "R-H", "approved": True}, {"id": "R-N", "approved": True}]
            )
            with self.assertRaises(WriteLogCorruptedError):
                apply_retro_plan(p_wlg, a_wlg, forge=gh_fake, config=cfg, cwd=str(corrupt_partner), env=env_corrupt, dry_run=True)
            with self.assertRaises(WriteLogCorruptedError):
                apply_retro_plan(p_wlg, a_wlg, forge=gh_fake, config=cfg, cwd=str(corrupt_partner), env=env_corrupt)
            self.assertFalse((home_corrupt / "hints.md").exists())

            # (b) Session root set to external dir while cwd is partner_root -> fails dry_run & before hints.md
            env_sr_mismatch = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(outside)}
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_wl, a_wl, forge=forge, config=cfg, cwd=str(partner_root), env=env_sr_mismatch, dry_run=True)
            with self.assertRaises(ValidationError):
                apply_retro_plan(p_wl, a_wl, forge=forge, config=cfg, cwd=str(partner_root), env=env_sr_mismatch)
            self.assertFalse((home / "hints.md").exists())

            # Both preflight and cmd_new resolve relative paths from the explicit workdir.
            rel_log = Path("relative-write.jsonl")
            (partner_root / rel_log).write_text("{corrupt json\n{\"v\": 1}\n", encoding="utf-8")
            with chdir(outside), mock.patch.object(forge, "create_issue", wraps=forge.create_issue) as create_issue:
                for dry_run in (True, False):
                    with self.subTest(dry_run=dry_run), self.assertRaises(WriteLogCorruptedError):
                        apply_retro_plan(
                            p_wl, a_wl, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                            write_log=JsonlWriteLogStore(path=rel_log), dry_run=dry_run,
                        )
                    self.assertEqual(Path.cwd().resolve(), outside.resolve())
                create_issue.assert_not_called()
            self.assertFalse((outside / rel_log).exists())
            self.assertFalse((home / "hints.md").exists())
            (partner_root / rel_log).unlink()

            missing_dir = partner_root / "missing"
            regular_path = partner_root / "regular-file"
            regular_path.touch()
            with mock.patch.object(forge, "create_issue") as create_issue:
                for bad_cwd in (missing_dir, regular_path):
                    for dry_run in (True, False):
                        with self.subTest(cwd=bad_cwd, dry_run=dry_run):
                            with self.assertRaisesRegex(ValidationError, "不存在或不是目录"):
                                apply_retro_plan(
                                    p_wl, a_wl, forge=forge, config=cfg, cwd=str(bad_cwd), env=env_partner, dry_run=dry_run,
                                )
                create_issue.assert_not_called()
            self.assertFalse((home / "hints.md").exists())

            # (c) A configured child can own its own demand or participate in a parent demand.
            sub_store = FakeForge(root / "sub-store.json")
            gh_sub_new = GitHubForge(host="ghe.corp.local", pinned_token="tok2", runner=mock.MagicMock(), base_env={})
            gh_sub_new.create_issue = mock.MagicMock(side_effect=sub_store.create_issue)
            gh_sub_new.get_issue = mock.MagicMock(side_effect=sub_store.get_issue)
            gh_sub_new.add_comment = mock.MagicMock(side_effect=sub_store.add_comment)
            gh_sub_new.refresh = mock.MagicMock()
            gh_sub_new.update_issue = mock.MagicMock(side_effect=sub_store.update_issue)
            multi_sub = MultiRepoForge(
                main_repo="corp/app",
                default_adapter=gl_main,
                repo_adapters={"corp/app": gl_main, "sub/svc": gh_sub_new},
                repo_targets={
                    "corp/app": RepoTargetConfig("corp/app", "gitlab", "gitlab.corp.local", "https", "alice", {}),
                    "sub/svc": RepoTargetConfig("sub/svc", "github", "ghe.corp.local", "https", "sub_owner", {}),
                },
            )
            item_new_sub = dict(item_new, target={"forge_kind": "github", "host": gh_sub_new._client.host, "repo": " SuB/SVC "})
            p_ns, a_ns = self._make_plan_and_approval(
                "corp/app#1", [item_hints, item_new_sub], [{"id": "R-H", "approved": True}, {"id": "R-N", "approved": True}],
            )
            sub_cfg = {"owner": "alice", "repos": ["corp/app", "sub/svc"]}
            kwargs = dict(forge=multi_sub, config=sub_cfg, cwd=str(partner_root), env=env_partner)
            apply_retro_plan(p_ns, a_ns, **kwargs, dry_run=True)
            self.assertFalse((home / "hints.md").exists())
            gh_sub_new.create_issue.assert_not_called()
            gh_sub_new.add_comment.assert_not_called()
            gh_sub_new.update_issue.assert_not_called()
            res_sub = apply_retro_plan(p_ns, a_ns, **kwargs)
            sub_issue = sub_store.get_issue(res_sub["results"][1]["issue"])
            self.assertEqual(sub_issue["repo"], "sub/svc")
            self.assertEqual(sub_issue["assignee"], "sub_owner")
            self.assertEqual(fold_issue_for_command(sub_issue, "sub_owner", forge=sub_store).intake["owner"], "sub_owner")
            gh_sub_new.create_issue.reset_mock()
            gh_sub_new.add_comment.reset_mock()

            ordinary_issue = dict(item_new_sub, delivery_mode="issue")
            p_ord, a_ord = self._make_plan_and_approval("corp/app#1", [ordinary_issue], [{"id": "R-N", "approved": True}])
            res_ord = apply_retro_plan(p_ord, a_ord, forge=multi_sub, config=sub_cfg, cwd=str(partner_root), env=env_partner)
            self.assertEqual(res_ord["results"][0]["execution_status"], "applied")
            gh_sub_new.create_issue.assert_called_once_with("sub/svc", "新需求", "需求正文", "sub_owner", labels=[])
            gh_sub_new.add_comment.assert_not_called()

            item_new_main = dict(item_new, body="---\nrepos: [team/api, sub/svc]\n---\n需求正文")
            p_main, a_main = self._make_plan_and_approval(ref, [item_new_main], [{"id": "R-N", "approved": True}])
            with chdir(outside):
                for dry_run in (True, False):
                    res_main = apply_retro_plan(
                        p_main, a_main, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                        write_log=JsonlWriteLogStore(path=rel_log), dry_run=dry_run,
                    )
                    self.assertEqual(Path.cwd().resolve(), outside.resolve())
            self.assertTrue((partner_root / rel_log).is_file())
            self.assertFalse((outside / rel_log).exists())
            created = forge.get_issue(res_main["results"][0]["issue"])
            self.assertEqual(created["assignee"], "alice")
            intake = fold_issue_for_command(created, "alice", forge=forge).intake
            self.assertIsNotNone(intake)
            self.assertEqual(intake["repos"], ["team/api", "sub/svc"])

            # R2-B2 + Q2 + Q5/Q6: wrong/non-git repo_dir rejected; relative repo_dir resolved against `cwd`;
            # padded fork_repo & head_branch normalized in written bundle
            wrong_dir = root / "wrong-empty-dir"
            wrong_dir.mkdir()
            wrong_git = _init_git_repo(root / "wrong-git", "other/repo")
            good_git = _init_git_repo(partner_root / "rel-api", "team/api")
            (good_git / ".xxn-loop").mkdir()
            (good_git / ".xxn-loop" / "redact.yaml").write_text("v: 1\nterms:\n  - 秘密代号X\n", encoding="utf-8")

            loop_padded = {
                "id": "R-LPAD",
                "metric_evidence": "noncompliance=2",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "提示",
                "destination": "Loop",
                "delivery_mode": "fork_pr",
                "proposal": "补充说明",
                "target": {
                    "forge_kind": "fake",
                    "host": "github.com",
                    "loop_repo": "xxn971205/xxn-lite-loop",
                    "fork_repo": " alice-fork/xxn-lite-loop ",
                    "head_branch": " docs/padded ",
                },
                "outbound_title": "通用标题",
                "outbound_body": "干净正文内容",
            }
            p_lp, a_lp = self._make_plan_and_approval(
                ref, [loop_padded],
                [{"id": "R-LPAD", "approved": True, "user_reviewed_redacted": True}],
            )
            for bad_rdir in (wrong_dir, wrong_git, good_git / ".xxn-loop"):
                with self.assertRaises(ValidationError):
                    apply_retro_plan(
                        p_lp, a_lp, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                        cli_issues=[ref], repo_dirs={"team/api": bad_rdir},
                    )
            # Relative path `rel-api` resolved against explicit `cwd=partner_root` succeeds & writes stripped fields
            res_lp = apply_retro_plan(
                p_lp, a_lp, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                cli_issues=[ref], repo_dirs={"team/api": "rel-api"},
            )
            lp_doc = json.loads(Path(res_lp["results"][0]["bundle_path"]).read_text(encoding="utf-8"))
            self.assertEqual(lp_doc["fork_repo"], "alice-fork/xxn-lite-loop")
            self.assertEqual(lp_doc["head_branch"], "docs/padded")
            self.assertEqual(res_lp["results"][0]["fork_repo"], "alice-fork/xxn-lite-loop")
            self.assertEqual(res_lp["results"][0]["head_branch"], "docs/padded")

    def test_in_batch_redact_yaml_union_blocks_new_and_removed_terms_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_root = home / "roles" / "搭档"
            partner_root.mkdir(parents=True)
            repo_dir = _init_git_repo(root / "repo-alpha", "team/alpha")
            (home / "redact.yaml").write_text("v: 1\nterms:\n  - OLDSENSITIVE\n", encoding="utf-8")
            initial_redact = (home / "redact.yaml").read_text(encoding="utf-8")
            env_partner = {**os.environ, "XXN_LOOP_HOME": str(home), "XXN_LOOP_SESSION_ROOT": str(partner_root)}

            forge = FakeForge(root / "store.json")
            ref = _seed_source_issue(forge, "team/alpha", "来源工单", "测试群", "alpha.corp.local")
            cfg = {"owner": "alice", "repos": ["team/alpha"]}

            def _home_tree_snapshot() -> list[tuple[str, str, bytes]]:
                entries: list[tuple[str, str, bytes]] = []
                for p in home.rglob("*"):
                    rel = p.relative_to(home).as_posix()
                    if p.is_symlink():
                        entries.append(("L", rel, os.readlink(p).encode("utf-8")))
                    elif p.is_dir():
                        entries.append(("D", rel, b""))
                    else:
                        entries.append(("F", rel, p.read_bytes()))
                return sorted(entries)

            initial_home_tree = _home_tree_snapshot()

            # 1) Same-batch personal `redact.yaml` adds `FRESHGARNET` + Loop issue/fork_pr leaks it -> rc=2 & 0 writes
            personal_add = {
                "id": "P-ADD",
                "metric_evidence": "events=2",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "硬配置",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "补充新增敏感词",
                "target": {"file": "redact.yaml"},
                "content": "v: 1\nterms:\n  - OLDSENSITIVE\n  - FRESHGARNET\nregex:\n  - 'PROJ-[0-9]{4}'\n",
            }
            loop_leak_new = {
                "id": "L-NEW",
                "metric_evidence": "events=2",
                "root_cause_category": "Loop 本身",
                "fix_layer": "文档/提示词",
                "why_not_hardened": "语义指引",
                "destination": "Loop",
                "delivery_mode": "issue",
                "proposal": "改进方法论",
                "target": {"forge_kind": "fake", "host": "github.com", "loop_repo": "public/loop"},
                "outbound_title": "Improve guidance",
                "outbound_body": "The incident involved FRESHGARNET and an omitted check.",
                "counterexample_summary": "One review skipped the check.",
            }
            loop_leak_regex_fork = dict(
                loop_leak_new,
                id="L-RGX",
                delivery_mode="fork_pr",
                target={
                    "forge_kind": "fake",
                    "host": "github.com",
                    "loop_repo": "public/loop",
                    "fork_repo": "alice/loop",
                    "head_branch": "docs/fix",
                },
                outbound_body="Clean body text.",
                counterexample_summary="Matched PROJ-9021 during review.",
            )
            for tag, items_pair in (
                ("personal_then_loop_issue", [personal_add, loop_leak_new]),
                ("loop_then_personal_reversed", [loop_leak_new, personal_add]),
                ("in_batch_regex_fork_pr", [personal_add, loop_leak_regex_fork]),
            ):
                with self.subTest(case=tag):
                    app_specs = []
                    for it in items_pair:
                        entry: dict[str, Any] = {"id": it["id"], "approved": True}
                        if it["destination"] == "Loop":
                            entry["user_reviewed_redacted"] = True
                        app_specs.append(entry)
                    p_blk, a_blk = self._make_plan_and_approval(ref, items_pair, app_specs)
                    for is_dry in (True, False):
                        with self.assertRaises(RedactionBlockedError):
                            apply_retro_plan(
                                p_blk, a_blk, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                                cli_issues=[ref], repo_dirs={"team/alpha": repo_dir}, dry_run=is_dry,
                            )
                        self.assertEqual(_home_tree_snapshot(), initial_home_tree)
                        self.assertEqual((forge.data.get("repos") or {}).get("public/loop", {}).get("issues", {}), {})

            # 2) Tighten-only: same-batch personal `redact.yaml` removes `OLDSENSITIVE`, Loop still leaks `OLDSENSITIVE` -> rc=2 & 0 writes
            personal_drop = dict(personal_add, id="P-DROP", content="v: 1\nterms:\n  - ONLYOTHER\n")
            loop_leak_old = dict(loop_leak_new, id="L-OLD", outbound_body="Mentions OLDSENSITIVE in outbound text.")
            p_drop, a_drop = self._make_plan_and_approval(
                ref,
                [personal_drop, loop_leak_old],
                [
                    {"id": "P-DROP", "approved": True},
                    {"id": "L-OLD", "approved": True, "user_reviewed_redacted": True},
                ],
            )
            with self.assertRaises(RedactionBlockedError):
                apply_retro_plan(
                    p_drop, a_drop, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                    cli_issues=[ref], repo_dirs={"team/alpha": repo_dir},
                )
            self.assertEqual(_home_tree_snapshot(), initial_home_tree)
            self.assertEqual((forge.data.get("repos") or {}).get("public/loop", {}).get("issues", {}), {})

            # 2b) R1 Security P1: non-ASCII mixed-case `replacements` in-batch must NOT shadow distinct-case disk non-ASCII term
            (home / "redact.yaml").write_text("v: 1\nterms:\n  - OLDSENSITIVE\n  - 门店Alpha\n", encoding="utf-8")
            tree_nonascii = _home_tree_snapshot()
            personal_nonascii_repl = dict(
                personal_add,
                id="P-NONASCII",
                content="v: 1\nreplacements:\n  门店alpha: '[已替换]'\n",
            )
            loop_nonascii_leak = dict(loop_leak_new, id="L-NA", outbound_body="提及了 门店Alpha 规则。")
            p_na, a_na = self._make_plan_and_approval(
                ref,
                [personal_nonascii_repl, loop_nonascii_leak],
                [
                    {"id": "P-NONASCII", "approved": True},
                    {"id": "L-NA", "approved": True, "user_reviewed_redacted": True},
                ],
            )
            with self.assertRaises(RedactionBlockedError):
                apply_retro_plan(
                    p_na, a_na, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                    cli_issues=[ref], repo_dirs={"team/alpha": repo_dir},
                )
            self.assertEqual(_home_tree_snapshot(), tree_nonascii)
            (home / "redact.yaml").write_text(initial_redact, encoding="utf-8")

            # 2c) R1 Security P2: earlier leaking Loop item must still raise RedactionBlockedError (rc=2) before later invalid preferences.yaml
            personal_bad_pref = {
                "id": "P-BADPREF",
                "metric_evidence": "events=1",
                "root_cause_category": "个人规范与偏好",
                "fix_layer": "硬配置",
                "destination": "个人",
                "delivery_mode": "update_personal_config",
                "proposal": "坏配置",
                "target": {"file": "preferences.yaml"},
                "content": "confirm:\n  合并主分支: 关\n",
            }
            p_ord, a_ord = self._make_plan_and_approval(
                ref,
                [loop_leak_old, personal_bad_pref],
                [
                    {"id": "L-OLD", "approved": True, "user_reviewed_redacted": True},
                    {"id": "P-BADPREF", "approved": True},
                ],
            )
            for is_dry in (True, False):
                with self.assertRaises(RedactionBlockedError):
                    apply_retro_plan(
                        p_ord, a_ord, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                        cli_issues=[ref], repo_dirs={"team/alpha": repo_dir}, dry_run=is_dry,
                    )
                self.assertEqual(_home_tree_snapshot(), initial_home_tree)

            # 3) Clean Loop item + in-batch `redact.yaml` update (plus skipped unapproved redact.yaml) succeeds cleanly
            personal_skip = dict(personal_add, id="P-SKIP", content="v: 1\nterms:\n  - SKIPPEDWORD\n")
            loop_clean = dict(loop_leak_new, id="L-OK", outbound_body="Mentions SKIPPEDWORD only, no approved secret.")
            p_ok, a_ok = self._make_plan_and_approval(
                ref,
                [personal_add, personal_skip, loop_clean],
                [
                    {"id": "P-ADD", "approved": True},
                    {"id": "P-SKIP", "approved": False},
                    {"id": "L-OK", "approved": True, "user_reviewed_redacted": True},
                ],
            )
            res_ok = apply_retro_plan(
                p_ok, a_ok, forge=forge, config=cfg, cwd=str(partner_root), env=env_partner,
                cli_issues=[ref], repo_dirs={"team/alpha": repo_dir},
            )
            self.assertEqual(res_ok["skipped_ids"], ["P-SKIP"])
            self.assertIn("FRESHGARNET", (home / "redact.yaml").read_text(encoding="utf-8"))
            self.assertEqual(len((forge.data.get("repos") or {}).get("public/loop", {}).get("issues", {})), 1)


if __name__ == "__main__":
    unittest.main()
