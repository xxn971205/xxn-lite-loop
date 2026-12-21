"""Unit tests for read-only `loop doctor` diagnostics and standalone `parse_yaml_document`."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from gate.tests.hermetic_env import isolate_loop_environment as setUpModule
from xxn_lite_loop import doctor as doctor_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.doctor import (  # noqa: E402
    format_doctor_text,
    probe_cli_tools,
    run_doctor,
)
from xxn_lite_loop.schema import (  # noqa: E402
    ValidationError,
    parse_markdown_frontmatter,
    parse_yaml_document,
)

# Encoded tokens for decision #18 static hygiene checks without embedding literal names in tests.
_FORBIDDEN_BRAND_TOKENS_B64: tuple[str, ...] = (
    "Y2xhdWRl",
    "Y29kZXg=",
    "YW50aWdyYXZpdHk=",
    "dDNf",
    "dDMgY29kZQ==",
    "Y3Vyc29y",
    "d2luZHN1cmY=",
    "b3BlbmNsYXc=",
    "cHN0YWNr",
)


def _all_tools_ok(name: str) -> str | None:
    return f"/usr/bin/{name}"


class TestStandaloneYamlParser(unittest.TestCase):
    def test_parse_yaml_document_handles_bom_crlf_markers_comments_and_empty(self) -> None:
        self.assertEqual(parse_yaml_document(""), {})
        self.assertEqual(parse_yaml_document("\ufeff  # comment only\r\n\r\n"), {})
        self.assertEqual(parse_yaml_document("---\r\n# empty doc\r\n...\r\n"), {})

        raw = (
            "\ufeff---\r\n"
            "# header comment\r\n"
            "v: 1\r\n"
            "path: \"C:\\\\Users\\\\张\\\\loop\" # inline comment\r\n"
            "nested:\r\n"
            "  H1: { supported: true, source: declared }\r\n"
            "  H7: { supported: null, source: unknown }\r\n"
            "items:\r\n"
            "  - level: C\r\n"
            "    missing: H7\r\n"
            "    effect: \"查偏离只看 Git 与 PR\"\r\n"
            "...\r\n"
        )
        parsed = parse_yaml_document(raw)
        self.assertEqual(parsed["v"], 1)
        self.assertEqual(parsed["path"], "C:\\Users\\张\\loop")
        self.assertEqual(parsed["nested"]["H1"], {"supported": True, "source": "declared"})
        self.assertEqual(parsed["nested"]["H7"], {"supported": None, "source": "unknown"})
        self.assertEqual(
            parsed["items"],
            [{"level": "C", "missing": "H7", "effect": "查偏离只看 Git 与 PR"}],
        )

    def test_parse_yaml_document_rejects_non_mapping_and_malformed(self) -> None:
        for bad in (
            "- item1\n- item2\n",
            "just a scalar",
            "12345",
            "true",
            "[1, 2, 3]",
            "a: 1\n- stray\n",
            "  indented: 1\ntop: 2\n",
            'bad_quote: "unterminated\\x"',
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    parse_yaml_document(bad)

    def test_parse_markdown_frontmatter_reuses_yaml_parser(self) -> None:
        md = "\ufeff---\r\nv: 1\r\nkind: run\r\nstate: on\r\n---\r\n正文内容\r\n"
        fm, body = parse_markdown_frontmatter(md)
        self.assertEqual(fm, {"v": 1, "kind": "run", "state": "on"})
        self.assertEqual(body, "正文内容")

    def test_parse_yaml_document_reject_duplicate_keys_block_inline_and_list_item(self) -> None:
        block_dup = "H7: false\nH7: true\n"
        self.assertEqual(parse_yaml_document(block_dup), {"H7": True})
        with self.assertRaises(ValidationError):
            parse_yaml_document(block_dup, reject_duplicate_keys=True)

        inline_dup = "{H7: false, H7: true}\n"
        self.assertEqual(parse_yaml_document(inline_dup), {"H7": True})
        with self.assertRaises(ValidationError):
            parse_yaml_document(inline_dup, reject_duplicate_keys=True)

        nested_inline_dup = "capabilities:\n  H7: { supported: false, supported: true }\n"
        with self.assertRaises(ValidationError):
            parse_yaml_document(nested_inline_dup, reject_duplicate_keys=True)

        list_item_dup = "degradations:\n  - level: C\n    level: D\n"
        with self.assertRaises(ValidationError):
            parse_yaml_document(list_item_dup, reject_duplicate_keys=True)

    def test_parse_yaml_document_same_indent_lists_bare_key_consistency_and_unclosed_flow(self) -> None:
        same_indent = (
            "models:\n"
            "  delivery:\n"
            "  - model: m1\n"
            "    use: 复杂实现\n"
            "  - m2\n"
            "  fix: m-fix\n"
        )
        self.assertEqual(
            parse_yaml_document(same_indent, reject_duplicate_keys=True),
            {
                "models": {
                    "delivery": [{"model": "m1", "use": "复杂实现"}, "m2"],
                    "fix": "m-fix",
                }
            },
        )
        self.assertEqual(
            parse_yaml_document("items:\n  - use:\n    model: m1\n"),
            {"items": [{"use": "", "model": "m1"}]},
        )
        self.assertEqual(
            parse_yaml_document("items:\n  - model: m1\n    use:\n"),
            {"items": [{"model": "m1", "use": ""}]},
        )
        self.assertEqual(
            parse_yaml_document(
                "checks: [{id: C1, ok: true, evidence: reviewer's notes}]\n"
                "paths: [{model: m1, use: 'C:\\tmp\\'}, m2]\n"
                "note: 'C:\\tmp\\' # inline comment\n"
            ),
            {
                "checks": [{"id": "C1", "ok": True, "evidence": "reviewer's notes"}],
                "paths": [{"model": "m1", "use": "C:\\tmp\\"}, "m2"],
                "note": "C:\\tmp\\",
            },
        )
        for bad in (
            "a: [m1, m2\n",
            "a: [m1, {model: m2]\n",
            "a: {model: m1\n",
            "a: [m1], [m2]\n",
            'a: "unclosed\n',
            "a: 'unclosed\n",
            "a: ['m1, m2]\n",
            "items:\n  - model: m1\n    - stray\n",
            "a: 1\n- stray\n",
            "a: 1\n-\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    parse_yaml_document(bad, reject_duplicate_keys=True)


class TestReadonlyDoctor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.loop_home = self.root / "loop-home"
        self.outside = self.root / "outside"
        self.outside.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_readonly_doctor_ok_and_zero_disk_writes(self) -> None:
        env = {**os.environ, "XXN_LOOP_HOME": str(self.loop_home)}
        rc, report = run_doctor(
            config_path=self.outside / ".loop-config.json",
            tool_probe=_all_tools_ok,
            cwd=str(self.outside),
            env=env,
        )
        self.assertEqual(rc, 0, report)
        self.assertTrue(report["ok"])
        self.assertTrue(report["readonly"])
        self.assertFalse(self.loop_home.exists(), "read-only doctor must not create loop_home")
        self.assertTrue(report["hooks"]["scripts_ready"])
        self.assertEqual(report["cli_tools"], {"git": True, "uv": True, "gh": True, "glab": True})

        text = format_doctor_text(report)
        self.assertIn("Loop 环境自检：通过", text)
        self.assertEqual(text.splitlines()[-1], "下一步：loop help")
        self.assertEqual(check_no_host_call_table(text), [])
        low = text.lower()
        for tok_b64 in _FORBIDDEN_BRAND_TOKENS_B64:
            tok = base64.b64decode(tok_b64).decode("ascii")
            self.assertNotIn(tok, low, f"doctor text leaked host brand token: {tok!r}")

    def test_doctor_fails_when_required_cli_tools_missing(self) -> None:
        env = {**os.environ, "XXN_LOOP_HOME": str(self.loop_home)}

        rc_no_git, rep_no_git = run_doctor(
            config_path=self.outside / ".loop-config.json",
            tool_probe=lambda name: None if name == "git" else f"/usr/bin/{name}",
            cwd=str(self.outside),
            env=env,
        )
        self.assertEqual(rc_no_git, 1)
        self.assertFalse(rep_no_git["ok"])
        cli_chk = next(c for c in rep_no_git["checks"] if c["name"] == "cli_tools")
        self.assertFalse(cli_chk["ok"])
        self.assertIn("git", cli_chk["error"])

        rc_no_forge, rep_no_forge = run_doctor(
            config_path=self.outside / ".loop-config.json",
            tool_probe=lambda name: None if name in {"gh", "glab"} else f"/usr/bin/{name}",
            cwd=str(self.outside),
            env=env,
        )
        self.assertEqual(rc_no_forge, 1)
        self.assertFalse(rep_no_forge["ok"])
        cli_chk2 = next(c for c in rep_no_forge["checks"] if c["name"] == "cli_tools")
        self.assertFalse(cli_chk2["ok"])
        self.assertIn("gh/glab", cli_chk2["error"])

        text = format_doctor_text(rep_no_forge)
        self.assertIn("Loop 环境自检：失败", text)
        self.assertEqual(text.splitlines()[-1], "下一步：按上方异常项修复后重跑本命令")

    def test_doctor_reports_residual_legacy_json_preference_keys_without_crashing(self) -> None:
        cfg_path = self.outside / ".loop-config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "owner": "alice",
                    "repos": ["team/api"],
                    "models": {"stage": "legacy-stage"},
                    "retro": False,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        env = {**os.environ, "XXN_LOOP_HOME": str(self.loop_home)}
        rc, report = run_doctor(
            config_path=cfg_path,
            config_explicit=True,
            tool_probe=_all_tools_ok,
            cwd=str(self.outside),
            env=env,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        cfg_chk = next(c for c in report["checks"] if c["name"] == "config")
        self.assertFalse(cfg_chk["ok"])
        self.assertIn("models", cfg_chk["error"])
        self.assertIn("retro", cfg_chk["error"])
        self.assertIn("preferences.yaml", cfg_chk["error"])
        # Other checks still ran and reported cleanly.
        self.assertTrue(any(c["name"] == "cli_tools" and c["ok"] for c in report["checks"]))

    def test_doctor_cli_rejects_removed_write_host_yaml_and_cap_flags(self) -> None:
        parser = loop_mod.build_parser()
        for bad_argv in (
            ["doctor", "--write-host-yaml"],
            ["doctor", "--strict-host"],
            ["doctor", "--cap", "H1=true"],
            ["doctor", "--capabilities", "caps.yaml"],
        ):
            with self.subTest(argv=bad_argv):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(bad_argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_blank_refresh_env_uses_config(self):
        config_path = self.outside / ".loop-config.json"
        config = {"owner": "alice", "repos": ["team/api"], "host_refresh_cmd": [sys.executable, "-V"]}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        env = {"XXN_LOOP_HOME": str(self.loop_home), "XXN_LOOP_HOST_REFRESH_CMD": "   "}
        _, report = run_doctor(config_path=config_path, env=env, tool_probe=_all_tools_ok)
        self.assertTrue(report["zero_token_patrol"]["host_refresh_cmd"]["executable"])

    def test_wakeup_static_probe_never_runs_or_echoes_command(self) -> None:
        cfg = self.outside / ".loop-config.json"
        cfg.write_text(json.dumps({"owner": "alice", "repos": ["team/api"],
                                   "host_wakeup_cmd": [sys.executable, "private-hook"]}), encoding="utf-8")
        for command, executable in (("  ", True), ("missing-private-hook-282", False)):
            env = {"XXN_LOOP_HOME": str(self.loop_home), "XXN_LOOP_HOST_WAKEUP_CMD": command}
            for args in (["--json"], ["--format", "text"]):
                out = io.StringIO()
                with mock.patch.dict(os.environ, env), redirect_stdout(out), mock.patch("subprocess.run") as run, \
                        mock.patch.object(doctor_mod, "_default_tool_probe", return_value=True):
                    rc = loop_mod.main(["--config", str(cfg), "doctor", *args])
                    run.assert_not_called()
                self.assertEqual(rc, 0, out.getvalue())
                self.assertNotIn("private-hook", out.getvalue())
                if args == ["--json"]:
                    probe = json.loads(out.getvalue())["zero_token_patrol"]
                    self.assertIs(probe["host_wakeup_cmd"]["executable"], executable)
                    self.assertEqual(probe["mode"], "standard_fallback")
                else:
                    status = "可执行" if executable else "不可执行"
                    self.assertIn(f"host_wakeup_cmd（静态检查）：{status}", out.getvalue())

    def test_doctor_static_commands(self):
        env = {"XXN_LOOP_HOME": str(self.loop_home), "XXN_LOOP_HOST_REFRESH_CMD": f'"{sys.executable}" -V',
               "XXN_LOOP_HOST_TERMINATE_CMD": "missing-executable-261"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), mock.patch("subprocess.run") as run:
            loop_mod.main(["--host-terminate-cmd", f'"{sys.executable}" -V', "doctor", "--json"])
            run.assert_not_called()
        probe = json.loads(out.getvalue())["zero_token_patrol"]
        for name in ("host_refresh_cmd", "host_terminate_cmd"):
            self.assertTrue(probe[name]["executable"])
        self.assertEqual(probe["contract"]["snapshot_v1_extensions"]["rejected_scan_scopes"],
                         ["first_line_only", "partial"])

        tools = probe_cli_tools(lambda name: name in {"git", "gh"})
        self.assertEqual(tools, {"git": True, "uv": False, "gh": True, "glab": False})

    def test_doctor_cli_json_and_text_end_to_end(self) -> None:
        env = {**os.environ, "XXN_LOOP_HOME": str(self.loop_home)}
        out_buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            doctor_mod, "_default_tool_probe", side_effect=lambda name: True
        ), redirect_stdout(out_buf):
            rc = loop_mod.main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["readonly"])
        self.assertNotIn("host_yaml_path", payload)
        self.assertNotIn("capabilities", payload)
        self.assertIn("zero_token_patrol", payload)
        zt_chk = next(c for c in payload["checks"] if c["name"] == "zero_token_patrol")
        self.assertTrue(zt_chk["ok"])
        self.assertEqual(zt_chk["mode"], "standard_fallback")

    def test_doctor_zero_token_patrol_passes_cli_host_sessions_and_never_fails_ok(self) -> None:
        from datetime import datetime, timezone

        snap_path = self.root / "custom-sessions.json"
        snap_path.write_text(
            json.dumps(
                {
                    "v": 1,
                    "trusted": True,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "max_age_seconds": 300,
                    "sessions": {},
                }
            ),
            encoding="utf-8",
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "XXN_LOOP_HOME": str(self.loop_home),
            "XXN_LOOP_PATROL_PRESCREEN_CMD": str(self.root / "nonexistent-prescreen-bin"),
        }
        out_json = io.StringIO()
        out_txt = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            doctor_mod, "_default_tool_probe", side_effect=lambda name: True
        ):
            with redirect_stdout(out_json):
                rc_j = loop_mod.main(["--host-sessions", str(snap_path), "doctor", "--json"])
            with redirect_stdout(out_txt):
                rc_t = loop_mod.main(["--host-sessions", str(snap_path), "doctor", "--format", "text"])
        self.assertEqual(rc_j, 0)
        self.assertEqual(rc_t, 0)
        payload = json.loads(out_json.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["zero_token_patrol"]["mode"], "snapshot_only")
        self.assertEqual(payload["zero_token_patrol"]["snapshot"]["source"], "cli")
        self.assertTrue(payload["zero_token_patrol"]["snapshot"]["trusted"])
        self.assertFalse(payload["zero_token_patrol"]["prescreen"]["executable"])
        zt_chk = next(c for c in payload["checks"] if c["name"] == "zero_token_patrol")
        self.assertTrue(zt_chk["ok"])
        text = out_txt.getvalue()
        self.assertIn("0-Token 巡检探测：mode=snapshot_only", text)
        self.assertEqual(text.splitlines()[-1], "下一步：loop help")
        self.assertEqual(check_no_host_call_table(text), [])

    def test_doctor_relative_loop_home_win_style_zero_writes_and_prescreen_cmd_no_echo(self) -> None:
        from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding

        # Relative XXN_LOOP_HOME must still return a structured failure report instead of crashing.
        rc_rel, rep_rel = run_doctor(
            config_path=self.outside / ".loop-config.json",
            tool_probe=_all_tools_ok,
            cwd=str(self.outside),
            env={"PATH": os.environ.get("PATH", ""), "XXN_LOOP_HOME": "relative/loop-home"},
        )
        self.assertEqual(rc_rel, 1)
        self.assertFalse(rep_rel["ok"])
        self.assertEqual(rep_rel["zero_token_patrol"]["mode"], "standard_fallback")
        self.assertTrue(any(c["name"] == "loop_home" and not c["ok"] for c in rep_rel["checks"]))

        # Proprietary token in XXN_LOOP_PATROL_PRESCREEN_CMD must never echo into doctor JSON output.
        proprietary_tok = base64.b64decode("dDNfdGhyZWFkX2xhdW5jaA==").decode("ascii")
        rc_hyg, rep_hyg = run_doctor(
            config_path=self.outside / ".loop-config.json",
            tool_probe=_all_tools_ok,
            cwd=str(self.outside),
            env={
                "PATH": os.environ.get("PATH", ""),
                "XXN_LOOP_HOME": str(self.loop_home),
                "XXN_LOOP_PATROL_PRESCREEN_CMD": f"{proprietary_tok} --mode local",
            },
        )
        self.assertEqual(rc_hyg, 0)
        dumped = json.dumps(rep_hyg, ensure_ascii=False)
        self.assertNotIn(proprietary_tok, dumped)
        self.assertEqual(check_no_host_or_model_binding(dumped, label="doctor_json"), [])
        self.assertFalse(self.loop_home.exists())

        # On POSIX with Windows-style loop_home, doctor must not fall back to tempdir or touch disk.
        if os.name != "nt":
            rc_win, rep_win = run_doctor(
                config_path=self.outside / ".loop-config.json",
                tool_probe=_all_tools_ok,
                cwd=str(self.outside),
                env={"PATH": os.environ.get("PATH", ""), "XXN_LOOP_HOME": r"C:\Users\demo\.xxn-loop"},
            )
            self.assertEqual(rc_win, 0)
            self.assertEqual(rep_win["zero_token_patrol"]["snapshot"]["path"], None)

    def test_doctor_degrades_gracefully_on_unreadable_patrol_probe_paths(self) -> None:
        from contextlib import nullcontext
        from datetime import datetime, timezone
        import stat

        valid_snap = self.root / "valid-sessions.json"
        valid_snap.write_text(
            json.dumps(
                {
                    "v": 1,
                    "trusted": True,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "max_age_seconds": 300,
                    "sessions": {},
                }
            ),
            encoding="utf-8",
        )
        if os.name == "nt":
            valid_script = self.root / "valid-prescreen.cmd"
            valid_script.write_text("@echo off\r\nexit /b 10\r\n", encoding="utf-8")
        else:
            valid_script = self.root / "valid-prescreen.sh"
            valid_script.write_text("#!/bin/sh\nexit 10\n", encoding="utf-8")
            valid_script.chmod(valid_script.stat().st_mode | stat.S_IXUSR)

        locked_dir = self.root / "locked-dir"
        locked_dir.mkdir()
        locked_prescreen = locked_dir / "prescreen.sh"
        locked_snap = locked_dir / "host-sessions.json"
        locked_prescreen.write_text("#!/bin/sh\nexit 10\n", encoding="utf-8")
        locked_snap.write_text("{}", encoding="utf-8")

        can_chmod_lock = os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0)
        try:
            if can_chmod_lock:
                locked_dir.chmod(0o000)

            orig_is_file = Path.is_file

            def _is_file_with_locked_error(p: Path) -> bool:
                if p in {locked_prescreen, locked_snap}:
                    raise PermissionError(f"permission denied: {p}")
                return orig_is_file(p)

            patch_ctx = (
                nullcontext()
                if can_chmod_lock
                else mock.patch.object(Path, "is_file", autospec=True, side_effect=_is_file_with_locked_error)
            )
            with patch_ctx:
                # Case 1: unreadable prescreen path + valid snapshot -> rc=0, ok=True, snapshot_only.
                env1 = {
                    "PATH": os.environ.get("PATH", ""),
                    "XXN_LOOP_HOME": str(self.loop_home),
                    "XXN_LOOP_PATROL_PRESCREEN_CMD": str(locked_prescreen),
                }
                out1 = io.StringIO()
                err1 = io.StringIO()
                with mock.patch.dict(os.environ, env1, clear=True), mock.patch.object(
                    doctor_mod, "_default_tool_probe", side_effect=lambda _n: True
                ), redirect_stdout(out1), redirect_stderr(err1):
                    rc1 = loop_mod.main(["--host-sessions", str(valid_snap), "doctor", "--json"])
                self.assertEqual(rc1, 0, err1.getvalue())
                p1 = json.loads(out1.getvalue())
                self.assertTrue(p1["ok"])
                self.assertEqual(p1["zero_token_patrol"]["mode"], "snapshot_only")
                self.assertTrue(p1["zero_token_patrol"]["prescreen"]["configured"])
                self.assertFalse(p1["zero_token_patrol"]["prescreen"]["executable"])
                self.assertTrue(p1["zero_token_patrol"]["snapshot"]["trusted"])

                # Case 2: unreadable snapshot path + valid prescreen -> rc=0, ok=True, standard_fallback.
                env2 = {
                    "PATH": os.environ.get("PATH", ""),
                    "XXN_LOOP_HOME": str(self.loop_home),
                    "XXN_LOOP_PATROL_PRESCREEN_CMD": str(valid_script),
                }
                out2 = io.StringIO()
                err2 = io.StringIO()
                with mock.patch.dict(os.environ, env2, clear=True), mock.patch.object(
                    doctor_mod, "_default_tool_probe", side_effect=lambda _n: True
                ), redirect_stdout(out2), redirect_stderr(err2):
                    rc2 = loop_mod.main(["--host-sessions", str(locked_snap), "doctor", "--json"])
                self.assertEqual(rc2, 0, err2.getvalue())
                p2 = json.loads(out2.getvalue())
                self.assertTrue(p2["ok"])
                self.assertEqual(p2["zero_token_patrol"]["mode"], "standard_fallback")
                self.assertTrue(p2["zero_token_patrol"]["prescreen"]["executable"])
                self.assertFalse(p2["zero_token_patrol"]["snapshot"]["exists"])
                self.assertFalse(p2["zero_token_patrol"]["snapshot"]["trusted"])
                self.assertTrue(p2["zero_token_patrol"]["snapshot"]["error"])
        finally:
            if can_chmod_lock:
                locked_dir.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
