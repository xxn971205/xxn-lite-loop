"""Regression tests for Issue #164: zero-source-code public entry self-discovery & executable doc examples.

Verifies both presence AND live runtime acceptance (CLI parser, record submission,
FileHostSessionStore, loop help 4-situation host snapshot, guard stdin JSON parser,
and real packaged guard hook execution) so documented examples never drift from runtime.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for p in (str(TESTS_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from help_record_helpers import seed_record as _seed_record  # noqa: E402
from hooks_e2e_helpers import (  # noqa: E402
    POSIX_HOOK,
    PS_HOOK,
    available_posix_shells,
    available_powershell_shells,
    base_env,
    decode_utf8,
    resolve_loop_exe,
    run_posix_hook,
    run_ps_hook,
    setup_workspace_dirs,
)
from test_onboarding_docs import _INLINE_CLI_CMD_RE, parse_doc_cli_command  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.guard_hook import parse_hook_stdin_payload  # noqa: E402
from xxn_lite_loop.host_sessions import FileHostSessionStore  # noqa: E402
from xxn_lite_loop.skills_catalog import (  # noqa: E402
    METHODS_REPO_DIR,
    check_no_host_or_model_binding,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402

SKILL_PATH = REPO_ROOT / "SKILL.md"
TEMPLATES_DIR = SRC_DIR / "xxn_lite_loop" / "templates"
_VALID_SHELLS = frozenset({"auto", "posix", "powershell", "cmd"})
_INTERNAL_CODE_LEAK_RE = re.compile(
    r"(?:brief|ask|bell|confirm|ruling|patrol|receipt|stopped|void|plan|design):[^\s]+|loopwork/[^\s]+|\brun=(?:on|off)\b|\bH6\b",
    re.IGNORECASE,
)


def _run_cli(argv: list[str], *, cwd: Path, env_overrides: dict[str, str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {
            "LOOP_STORE",
            "LOOP_CONFIG",
            "LOOP_FORGE",
            "XXN_LOOP_SESSION_ROOT",
            "XXN_LOOP_SKILL_ROOTS",
            "XXN_LOOP_HOST_SESSIONS",
            "XXN_LOOP_HOST_TERMINATE_CMD",
        }
    }
    clean_env.update(env_overrides)
    prev_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = loop_mod.main(argv)
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _subcommand_help(name: str, subname: str | None = None) -> str:
    parser = loop_mod.build_parser()
    sub = parser._subparsers._group_actions[0].choices[name]
    if subname is not None:
        sub = sub._subparsers._group_actions[0].choices[subname]
    return sub.format_help()


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    """Extract every standalone top-level JSON object literal embedded in help text or markdown."""
    decoder = json.JSONDecoder()
    objs: list[dict[str, Any]] = []
    idx = 0
    n = len(text)
    while idx < n:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            val, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(val, dict):
            objs.append(val)
        idx = max(end, pos + 1)
    return objs


def _replace_path_placeholders(obj: Any, target_dir: str) -> Any:
    if isinstance(obj, str):
        if obj.startswith("/path/to/"):
            return target_dir
        return obj
    if isinstance(obj, list):
        return [_replace_path_placeholders(x, target_dir) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_path_placeholders(v, target_dir) for k, v in obj.items()}
    return obj


class TestP0RunStartSelfDiscovery(unittest.TestCase):
    def test_te9_patrol_json_and_receipt_design_guidance(self):
        self.assertIn("--json", _subcommand_help("patrol"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            config.write_text(json.dumps({"owner": "alice", "repos": ["team/api"]}), encoding="utf-8")
            patrol = root / "home" / "roles" / "巡检"
            patrol.mkdir(parents=True)
            env = {"XXN_LOOP_HOME": str(root / "home")}
            rc, out, err = _run_cli(
                ["--forge", "fake", "--store", str(root / "store.json"), "--config", str(config),
                 "patrol", "--dry-run", "--json"], cwd=patrol, env_overrides=env,
            )
            self.assertEqual(rc, 0, err)
            self.assertIsInstance(json.loads(out), dict)
            rc, template, err = _run_cli(["template", "receipt"], cwd=root, env_overrides=env)
            self.assertEqual(rc, 0, err)
            receipt = root / "receipt.md"
            receipt.write_text("---\nstatus: 完成\ndesign:\n  body: |\n正文漏缩进\n---\n", encoding="utf-8")
            rc, out, err = _run_cli(
                ["template", "receipt", "--validate", "--brief", "brief:2#1", "--file", str(receipt)],
                cwd=root, env_overrides=env,
            )
            self.assertEqual(rc, 1, err)
            for text in (template, _subcommand_help("receipt"), json.loads(out)["note"]):
                for term in ("--design-file", "优先", "YAML", "缩进"):
                    self.assertIn(term, text)

    def test_record_help_lists_kinds_examples_and_run_json_works_live(self) -> None:
        rec_help = _subcommand_help("record")
        self.assertEqual(check_no_host_or_model_binding(rec_help, label="loop record --help"), [])

        # All supported direct record kinds + dedicated-command pointers must be visible.
        for token in (
            "intake",
            "plan",
            "run",
            "confirm",
            "follow",
            "problem",
            "ask",
            "bell",
            "patrol",
            "receipt",
            "review",
            "ruling",
            "retro",
            "--file",
            "--body",
            "loop record run",
            "stopped -> `loop stop --action <动作key>`",
        ):
            self.assertIn(token, rec_help, f"loop record --help missing {token!r}")

        # Every dedicated subcommand referenced in `loop record --help` (explicit or `对应同名子命令`) must exist.
        valid_subcommands = set(loop_mod.build_parser()._subparsers._group_actions[0].choices.keys())
        same_name_match = re.search(r"-\s*([a-z0-9_/\s-]+?)\s*->\s*对应同名子命令", rec_help)
        self.assertIsNotNone(same_name_match, f"missing same-name mapping line in loop record --help:\n{rec_help}")
        same_name_cmds = [part.strip() for part in same_name_match.group(1).split("/") if part.strip()]
        self.assertTrue(same_name_cmds)
        for cmd_name in same_name_cmds:
            self.assertIn(
                cmd_name,
                valid_subcommands,
                f"loop record --help lists non-existent same-name subcommand {cmd_name!r}",
            )
        for ref_cmd in re.findall(r"`loop\s+([a-z][a-z0-9-]*)\b", rec_help):
            self.assertIn(
                ref_cmd,
                valid_subcommands,
                f"loop record --help references non-existent subcommand `loop {ref_cmd}`",
            )

        # Extract the documented JSON examples for `run` on & off and execute them live!
        objs = _extract_json_objects(rec_help)
        run_on = next((o for o in objs if o.get("state") == "on"), None)
        run_off = next((o for o in objs if o.get("state") == "off"), None)
        self.assertIsNotNone(run_on, f"loop record --help must include executable JSON example with state=on:\n{rec_help}")
        self.assertIsNotNone(run_off, f"loop record --help must include executable JSON example with state=off:\n{rec_help}")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            partner = home / "roles" / "搭档"
            partner.mkdir(parents=True)
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}
            base = ["--store", str(store_path), "--config", str(cfg_path)]

            ff = FakeForge(store_path)
            iss = ff.create_issue("o/r", "开工自发现验证", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            _seed_record(
                ff,
                ref,
                "alice",
                {
                    "v": 1,
                    "kind": "intake",
                    "key": "intake",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "at": "2026-12-01T10:00:00+08:00",
                    "owner": "alice",
                    "source": "用户",
                    "repos": ["o/r"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                write_log_home=home,
            )
            _seed_record(
                ff,
                ref,
                "alice",
                {
                    "v": 1,
                    "kind": "plan",
                    "key": "plan:v1",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "at": "2026-12-01T10:01:00+08:00",
                    "version": 1,
                    "tier": "直行",
                    "stages": [{"id": "3.1", "name": "交付", "task": "实现", "done_when": ["TE-1"]}],
                    "gates": {},
                },
                write_log_home=home,
            )

            on_file = root / "run-on.json"
            on_file.write_text(json.dumps(run_on, ensure_ascii=False), encoding="utf-8")
            rc_on, out_on, err_on = _run_cli(
                [*base, "record", "run", "--issue", ref, "--file", str(on_file), "--body", "确认开工", "--json"],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_on, 0, f"run on failed: {out_on}\n{err_on}")
            self.assertEqual(json.loads(out_on)["status"], "新记")

            rc_st1, out_st1, _ = _run_cli([*base, "status", "--issue", ref, "--json"], cwd=partner, env_overrides=env)
            self.assertEqual(rc_st1, 0)
            self.assertEqual(json.loads(out_st1)["issues"][0]["lifecycle"], "在跑")

            off_file = root / "run-off.json"
            off_file.write_text(json.dumps(run_off, ensure_ascii=False), encoding="utf-8")
            rc_off, out_off, err_off = _run_cli(
                [*base, "record", "run", "--issue", ref, "--file", str(off_file), "--json"],
                cwd=partner,
                env_overrides=env,
            )
            self.assertEqual(rc_off, 0, f"run off failed: {out_off}\n{err_off}")
            self.assertEqual(json.loads(out_off)["status"], "新记")

            rc_st2, out_st2, _ = _run_cli([*base, "status", "--issue", ref, "--json"], cwd=partner, env_overrides=env)
            self.assertEqual(rc_st2, 0)
            self.assertEqual(json.loads(out_st2)["issues"][0]["lifecycle"], "未开工/已停")

    def test_next_and_help_idle_state_guide_partner_to_run_command_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            work = root / "work"
            home.mkdir()
            work.mkdir()
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}
            base = ["--store", str(store_path), "--config", str(cfg_path)]

            ff = FakeForge(store_path)
            iss = ff.create_issue("o/r", "未开工指引验证", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            _seed_record(
                ff,
                ref,
                "alice",
                {
                    "v": 1,
                    "kind": "intake",
                    "key": "intake",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "at": "2026-12-01T10:00:00+08:00",
                    "owner": "alice",
                    "source": "用户",
                    "repos": ["o/r"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                write_log_home=home,
            )
            _seed_record(
                ff,
                ref,
                "alice",
                {
                    "v": 1,
                    "kind": "plan",
                    "key": "plan:v1",
                    "by": "搭档",
                    "stage": "",
                    "refs": [],
                    "at": "2026-12-01T10:01:00+08:00",
                    "version": 1,
                    "tier": "直行",
                    "stages": [{"id": "3.1", "name": "交付", "task": "实现", "done_when": ["TE-1"]}],
                    "gates": {},
                },
                write_log_home=home,
            )

            # 1) `loop next --issue ... --json` keeps exact JSON structure & guides to `loop record run`
            rc_nx, out_nx, err_nx = _run_cli([*base, "next", "--issue", ref, "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_nx, 0, err_nx)
            nx = json.loads(out_nx)
            self.assertEqual(set(nx.keys()), {"actions", "waiting", "idle", "patrol_needed"})
            self.assertTrue(nx["idle"])
            self.assertEqual(len(nx["waiting"]), 1)
            w0 = nx["waiting"][0]
            self.assertEqual(set(w0.keys()), {"issue", "on", "ref", "why"})
            self.assertTrue(w0["why"].startswith("需求未开工或已停，等搭档开工"), w0["why"])
            self.assertIn(f"loop record run --issue {ref}", w0["why"])
            self.assertIn("state", w0["why"])
            self.assertEqual(check_no_host_or_model_binding(w0["why"]), [])

            # 2) `loop help --issue ... --json` keeps schema & guides partner without leaking internal codes
            rc_hlp, out_hlp, err_hlp = _run_cli([*base, "help", "--issue", ref, "--json"], cwd=work, env_overrides=env)
            self.assertEqual(rc_hlp, 0, err_hlp)
            hlp = json.loads(out_hlp)
            self.assertEqual(hlp["schema_version"], 1)
            self.assertTrue(hlp["readonly"])
            self.assertEqual(hlp["topic"], "idle")
            self.assertEqual(hlp["work_state"], "idle")
            self.assertIn(f"loop record run --issue {ref}", hlp["plain_summary"])
            self.assertTrue(hlp["recommendations"])
            self.assertIn(f"loop record run --issue {ref}", hlp["recommendations"][0]["action"])
            self.assertEqual(hlp["recommendations"][0]["readonly_cmd_hint"], f"loop status --issue {ref} --json")

            texts = [hlp["plain_summary"]]
            for rec in hlp["recommendations"]:
                texts.extend(str(rec.get(k) or "") for k in ("situation", "action", "partner_prompt", "readonly_cmd_hint"))
            for t in texts:
                self.assertIsNone(_INTERNAL_CODE_LEAK_RE.search(t), f"Internal code leaked in help output: {t!r}")
                self.assertEqual(check_no_host_or_model_binding(t), [], f"Host/model binding leaked: {t!r}")


class TestP1MainChainDocsAndExternalProtocols(unittest.TestCase):
    def test_public_docs_and_cli_help_cover_full_main_chain_and_zero_host_binding(self) -> None:
        skill_text = SKILL_PATH.read_text(encoding="utf-8")
        partner_text = (METHODS_REPO_DIR / "partner.md").read_text(encoding="utf-8")
        scheduler_text = (METHODS_REPO_DIR / "scheduler.md").read_text(encoding="utf-8")
        delivery_text = (METHODS_REPO_DIR / "delivery.md").read_text(encoding="utf-8")
        receipt_tpl = (TEMPLATES_DIR / "receipt.md").read_text(encoding="utf-8")

        # Packaged docs explicitly document start/pause (`loop record run`) with on/off format.
        for label, text in (("SKILL.md", skill_text), ("methods/partner.md", partner_text)):
            self.assertIn("loop record run", text, f"{label} missing `loop record run`")
            self.assertIn('"state"', text, f"{label} missing JSON state example for run")
            self.assertIn("on", text)
            self.assertIn("off", text)

        # Full main-chain write commands & key fields in SKILL.md (packaged as assets/SKILL.md).
        for token in (
            "loop help --method",
            "loop new",
            "loop record plan",
            "loop design",
            "loop record run",
            "loop brief",
            "loop claim",
            "loop pr create",
            "loop receipt",
            "reviews",
            "delivery_pr",
            "loop ruling",
            "loop record confirm",
            "loop merge --action",
            "loop merge --mainline",
            "loop close",
            "--all-steps",
        ):
            self.assertIn(token, skill_text, f"SKILL.md missing main-chain token {token!r}")

        self.assertIn("delivery_pr", receipt_tpl, "templates/receipt.md missing delivery_pr guidance")
        self.assertIn("reviews", receipt_tpl, "templates/receipt.md missing reviews guidance")
        self.assertNotIn("PR 可合", delivery_text)
        self.assertIn("勿在交付会话内同步等待远端 PR CI", delivery_text)
        self.assertIn("--method", _subcommand_help("help"))

        self.assertIn("loop brief --action", scheduler_text)
        self.assertIn("loop merge --action", scheduler_text)

        # All major CLI subcommands `--help` pass zero-host-binding check and expose key guidance.
        for sub_name, sub_sub in (
            ("new", None),
            ("record", None),
            ("design", None),
            ("brief", None),
            ("claim", None),
            ("pr", "create"),
            ("receipt", None),
            ("ruling", None),
            ("merge", None),
            ("stop", None),
            ("close", None),
            ("help", None),
            ("patrol", None),
            ("guard", None),
        ):
            htext = _subcommand_help(sub_name, sub_sub)
            self.assertEqual(
                check_no_host_or_model_binding(htext, label=f"loop {sub_name} {sub_sub or ''} --help"),
                [],
                f"Host/model binding leaked in --help for {sub_name} {sub_sub or ''}",
            )

        self.assertIn("delivery_pr", _subcommand_help("receipt"))
        self.assertIn("reviews", _subcommand_help("receipt"))
        self.assertIn("--mainline", _subcommand_help("merge"))
        self.assertIn("--merge-method", _subcommand_help("merge"))
        self.assertIn("--all-steps", _subcommand_help("close"))

        # Every full inline `loop ...` command in updated management/common methods must parse cleanly.
        for fname in ("partner.md", "patrol.md", "common.md"):
            text = (METHODS_REPO_DIR / fname).read_text(encoding="utf-8")
            for raw_cmd in _INLINE_CLI_CMD_RE.findall(text):
                with self.subTest(method=fname, cmd=raw_cmd):
                    parse_doc_cli_command(raw_cmd)

        # Unit methods embedded in rendered briefs must NOT contain placeholder `--brief/--action/--ask <...>` (I6)
        # nor backticked `loop receipt ...` snippets that shadow section 7's exact receipt command in briefs.
        for fname in ("common.md", "delivery.md"):
            text = (METHODS_REPO_DIR / fname).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"--(?:brief|action|ask)\s+<", f"{fname} must not embed I6 placeholder keys")
            self.assertNotRegex(text, r"`loop receipt [^`]+`", f"{fname} must not shadow brief section 7 receipt command")

    def test_host_sessions_json_examples_are_documented_and_accepted_live(self) -> None:
        sources = {
            "SKILL.md": SKILL_PATH.read_text(encoding="utf-8"),
            "methods/patrol.md": (METHODS_REPO_DIR / "patrol.md").read_text(encoding="utf-8"),
            "loop help --help": _subcommand_help("help"),
            "loop patrol --help": _subcommand_help("patrol"),
        }

        # Ensure `methods/patrol.md` no longer has the broken `loop patrol --host-sessions` ordering.
        self.assertNotIn("loop patrol --host-sessions", sources["methods/patrol.md"])
        self.assertIn("loop --host-sessions", sources["methods/patrol.md"])

        extracted: dict[str, dict[str, Any]] = {}
        for label, text in sources.items():
            snap_obj = next(
                (o for o in _extract_json_objects(text) if o.get("v") == 1 and "sessions" in o and "trusted" in o),
                None,
            )
            self.assertIsNotNone(snap_obj, f"{label} missing neutral --host-sessions JSON snapshot example")
            extracted[label] = snap_obj

        # Live runtime validation via FileHostSessionStore AND real `loop --host-sessions <file> help --issue ... --json`
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "loop-home"
            work = root / "work"
            home.mkdir()
            work.mkdir()
            store_path = root / "store.json"
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"owner": "alice", "repos": ["o/r"]}), encoding="utf-8")
            env = {"XXN_LOOP_HOME": str(home), "HOME": str(root), "USERPROFILE": str(root)}

            ff = FakeForge(store_path)
            iss = ff.create_issue("o/r", "快照示例实测", "正文", "alice", labels=["loop"])
            ref = iss["ref"]
            for rec in (
                {
                    "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:00:00+08:00", "owner": "alice", "source": "用户", "repos": ["o/r"],
                    "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
                },
                {
                    "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:01:00+08:00", "version": 1, "tier": "直行",
                    "stages": [{"id": "3.1", "name": "交付", "task": "实现", "done_when": ["TE-1"]}],
                    "gates": {},
                },
                {
                    "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
                    "at": "2026-12-01T10:02:00+08:00", "state": "on",
                },
                {
                    "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
                    "refs": [], "at": "2026-12-01T10:03:00+08:00", "title": "交付", "session": "阶段", "done_when": ["TE-1"],
                },
            ):
                _seed_record(ff, ref, "alice", rec, write_log_home=home)

            fq_brief = f"{ref}:brief:3.1#1"
            for idx, (label, raw_obj) in enumerate(extracted.items()):
                snap_obj = json.loads(json.dumps(raw_obj))
                snap_obj["updated_at"] = now_iso
                first_sess_val = next(iter(snap_obj["sessions"].values()))
                snap_obj["sessions"] = {fq_brief: dict(first_sess_val)}
                if "last_activity_at" in snap_obj["sessions"][fq_brief]:
                    snap_obj["sessions"][fq_brief]["last_activity_at"] = now_iso

                snap_path = root / f"host-sessions-{idx}.json"
                snap_path.write_text(json.dumps(snap_obj, ensure_ascii=False), encoding="utf-8")

                hs = FileHostSessionStore(snap_path)
                parsed = hs.query_sessions()
                self.assertTrue(parsed.trusted, f"{label} example rejected by FileHostSessionStore: {parsed.error}")
                self.assertIn(fq_brief, parsed.sessions)

                # Feed directly to `loop --host-sessions <file> help` via real FileHostSessionStore
                from xxn_lite_loop import forge_factory as ff_mod

                orig_build_rt = ff_mod.build_cli_runtime

                def _build_with_file_hs(cli_args: Any, **kwargs: Any) -> Any:
                    rt = orig_build_rt(cli_args, **kwargs)
                    snap_arg = getattr(cli_args, "host_sessions", None)
                    assert snap_arg == str(snap_path), f"expected --host-sessions={snap_path}, got {snap_arg!r}"
                    return ff_mod.CliRuntime(
                        mode=rt.mode,
                        forge=rt.forge,
                        host_store=FileHostSessionStore(Path(snap_arg)),
                        config=rt.config,
                        write_log=rt.write_log,
                    )

                with mock.patch("xxn_lite_loop.loop_help.build_cli_runtime", side_effect=_build_with_file_hs):
                    rc_h, out_h, err_h = _run_cli(
                        [
                            "--host-sessions",
                            str(snap_path),
                            "--store",
                            str(store_path),
                            "--config",
                            str(cfg_path),
                            "help",
                            "--issue",
                            ref,
                            "--json",
                        ],
                        cwd=work,
                        env_overrides=env,
                    )
                self.assertEqual(rc_h, 0, f"{label}: {err_h}")
                h_payload = json.loads(out_h)
                self.assertEqual(h_payload["observations"][0]["situation"], "session_running")
                self.assertEqual(h_payload["observations"][0]["observed_source"], "host_snapshot")

                # Also verify `state: "exited"` transitions `loop help` cleanly to `session_exited_pending_patrol`
                snap_exited = json.loads(json.dumps(snap_obj))
                snap_exited["sessions"][fq_brief]["state"] = "exited"
                snap_path.write_text(json.dumps(snap_exited, ensure_ascii=False), encoding="utf-8")
                with mock.patch("xxn_lite_loop.loop_help.build_cli_runtime", side_effect=_build_with_file_hs):
                    rc_ex, out_ex, err_ex = _run_cli(
                        [
                            "--host-sessions",
                            str(snap_path),
                            "--store",
                            str(store_path),
                            "--config",
                            str(cfg_path),
                            "help",
                            "--issue",
                            ref,
                            "--json",
                        ],
                        cwd=work,
                        env_overrides=env,
                    )
                self.assertEqual(rc_ex, 0, f"{label} exited: {err_ex}")
                self.assertEqual(
                    json.loads(out_ex)["observations"][0]["situation"],
                    "session_exited_pending_patrol",
                )

    def test_guard_hook_stdin_json_examples_are_documented_and_accepted_live(self) -> None:
        sources = {
            "loop guard --help": _subcommand_help("guard"),
            "SKILL.md": SKILL_PATH.read_text(encoding="utf-8"),
        }

        help_text = sources["loop guard --help"]
        for term in ("Cwd", "cwd", "workdir", "working_directory", "冲突"):
            self.assertIn(term, help_text)
        self.assertEqual(sum("tool_input" in o or "toolCall" in o for o in _extract_json_objects(help_text)), 4)
        for label, text in sources.items():
            objs = _extract_json_objects(text)
            exit_code_objs = [o for o in objs if "hook_event_name" in o and "tool_input" in o]
            decision_objs = [o for o in objs if "toolCall" in o and "workspacePaths" in o]
            self.assertTrue(
                exit_code_objs,
                f"{label} missing host-neutral exit-code hook stdin JSON example",
            )
            self.assertTrue(
                decision_objs,
                f"{label} missing host-neutral decision-json hook stdin JSON example with workspacePaths",
            )
            for sample in (*exit_code_objs, *decision_objs):
                parsed = parse_hook_stdin_payload(json.dumps(sample, ensure_ascii=False), valid_shells=_VALID_SHELLS)
                self.assertEqual(parsed.kind, "command", f"{label} example did not parse as command: {sample}")
                self.assertTrue(parsed.command, f"{label} example missing command: {sample}")

        # Real packaged Hook execution check using the exact examples extracted from `loop guard --help`.
        help_objs = _extract_json_objects(sources["loop guard --help"])
        blocked_exit = next(
            o for o in help_objs if "hook_event_name" in o and "force" in json.dumps(o, ensure_ascii=False)
        )
        fast_exit = next(
            o for o in help_objs if "hook_event_name" in o and "workspacePaths" in o and "status" in json.dumps(o, ensure_ascii=False)
        )
        blocked_decision = next(
            o for o in help_objs if "toolCall" in o and "force" in json.dumps(o, ensure_ascii=False)
        )
        fast_decision = next(
            o for o in help_objs if "toolCall" in o and "workspacePaths" in o and "status" in json.dumps(o, ensure_ascii=False)
        )

        with tempfile.TemporaryDirectory() as td:
            dirs = setup_workspace_dirs(Path(td))
            loop_exe = resolve_loop_exe()
            env_managed = base_env(dirs["loop_home"], loop_bin=str(loop_exe))
            env_no_py = base_env(dirs["loop_home"], loop_bin=str(Path(td) / "definitely-missing-loop-bin"))

            managed_exit_payload = json.dumps(
                _replace_path_placeholders(blocked_exit, str(dirs["partner"])), ensure_ascii=False
            ).encode("utf-8")
            outside_exit_payload = json.dumps(
                _replace_path_placeholders(fast_exit, str(dirs["outside"])), ensure_ascii=False
            ).encode("utf-8")
            managed_decision_payload = json.dumps(
                _replace_path_placeholders(blocked_decision, str(dirs["partner"])), ensure_ascii=False
            ).encode("utf-8")
            outside_decision_payload = json.dumps(
                _replace_path_placeholders(fast_decision, str(dirs["outside"])), ensure_ascii=False
            ).encode("utf-8")

            posix_shells = available_posix_shells()
            if os.name != "nt" and posix_shells:
                _, sh_bin = posix_shells[0]
                p_blk = run_posix_hook(
                    sh_bin, POSIX_HOOK, ["--protocol", "exit-code"],
                    cwd=dirs["partner"], env=env_managed, stdin_bytes=managed_exit_payload,
                )
                self.assertEqual(p_blk.returncode, 2, decode_utf8(p_blk.stderr))
                self.assertEqual(decode_utf8(p_blk.stdout).strip(), "")

                p_fast_e = run_posix_hook(
                    sh_bin, POSIX_HOOK, ["--protocol", "exit-code"],
                    cwd=dirs["outside"], env=env_no_py, stdin_bytes=outside_exit_payload,
                )
                self.assertEqual(p_fast_e.returncode, 0, decode_utf8(p_fast_e.stderr))
                self.assertEqual(decode_utf8(p_fast_e.stdout).strip(), "")

                p_blk_d = run_posix_hook(
                    sh_bin, POSIX_HOOK, ["--protocol", "decision-json"],
                    cwd=dirs["partner"], env=env_managed, stdin_bytes=managed_decision_payload,
                )
                self.assertEqual(p_blk_d.returncode, 0, decode_utf8(p_blk_d.stderr))
                self.assertEqual(json.loads(decode_utf8(p_blk_d.stdout).strip())["decision"], "deny")

                p_fast_d = run_posix_hook(
                    sh_bin, POSIX_HOOK, ["--protocol", "decision-json"],
                    cwd=dirs["outside"], env=env_no_py, stdin_bytes=outside_decision_payload,
                )
                self.assertEqual(p_fast_d.returncode, 0, decode_utf8(p_fast_d.stderr))
                self.assertEqual(json.loads(decode_utf8(p_fast_d.stdout).strip()), {"decision": "allow"})

            ps_shells = available_powershell_shells()
            if os.name == "nt" and ps_shells:
                _, ps_bin = ps_shells[0]
                p_blk_ps = run_ps_hook(
                    ps_bin, PS_HOOK, ["--protocol", "exit-code"],
                    cwd=dirs["partner"], env=env_managed, stdin_bytes=managed_exit_payload,
                )
                self.assertEqual(p_blk_ps.returncode, 2, decode_utf8(p_blk_ps.stderr))

                p_fast_eps = run_ps_hook(
                    ps_bin, PS_HOOK, ["--protocol", "exit-code"],
                    cwd=dirs["outside"], env=env_no_py, stdin_bytes=outside_exit_payload,
                )
                self.assertEqual(p_fast_eps.returncode, 0, decode_utf8(p_fast_eps.stderr))

                p_blk_dps = run_ps_hook(
                    ps_bin, PS_HOOK, ["--protocol", "decision-json"],
                    cwd=dirs["partner"], env=env_managed, stdin_bytes=managed_decision_payload,
                )
                self.assertEqual(p_blk_dps.returncode, 0, decode_utf8(p_blk_dps.stderr))
                self.assertEqual(json.loads(decode_utf8(p_blk_dps.stdout).strip())["decision"], "deny")

                p_fast_dps = run_ps_hook(
                    ps_bin, PS_HOOK, ["--protocol", "decision-json"],
                    cwd=dirs["outside"], env=env_no_py, stdin_bytes=outside_decision_payload,
                )
                self.assertEqual(p_fast_dps.returncode, 0, decode_utf8(p_fast_dps.stderr))
                self.assertEqual(json.loads(decode_utf8(p_fast_dps.stdout).strip()), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
