"""Unit tests for PR 2C: 5.4 host capability self-check (`loop doctor`), `host.yaml`, and `parse_yaml_document`."""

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
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import doctor as doctor_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import tooling as tooling_mod  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.doctor import (  # noqa: E402
    ALL_CAPABILITIES,
    CAPABILITY_LABELS,
    OPTIONAL_CAPABILITIES,
    REQUIRED_CAPABILITIES,
    check_write_host_yaml_permission,
    dump_host_yaml,
    evaluate_host_capabilities,
    format_doctor_text,
    load_capabilities_file,
    load_host_profile,
    parse_cap_override,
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


def _full_declared_caps(**overrides: bool | None) -> dict[str, bool | None]:
    caps: dict[str, bool | None] = {c: True for c in ALL_CAPABILITIES}
    caps.update(overrides)
    return caps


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

    def test_dump_host_yaml_lossless_roundtrip_with_windows_backslashes_colons_and_chinese(self) -> None:
        profile: dict[str, Any] = {
            "v": 1,
            "checked_at": "2026-12-06T16:30:00+08:00",
            "os": "windows",
            "default_shell": "powershell",
            "loop_home": {
                "raw": r"C:\Users\张新伟\.xxn-loop",
                "resolved": r"C:/Users/张新伟/.xxn-loop",
                "case_normalized": False,
                "case_sensitive": False,
            },
            "windows_long_path": {
                "applicable": True,
                "enabled": True,
                "helper_ok": True,
            },
            "cli_tools": {"git": True, "uv": True, "gh": False, "glab": True},
            "hooks": {
                "posix_script": r"C:\repo\src\xxn_lite_loop\hooks\loop-guard.sh",
                "powershell_script": r"C:\repo\src\xxn_lite_loop\hooks\loop-guard.ps1",
                "scripts_ready": True,
            },
            "capabilities": {
                "H1": {"supported": True, "source": "declared"},
                "H2": {"supported": True, "source": "declared"},
                "H3": {"supported": True, "source": "measured"},
                "H4": {"supported": True, "source": "declared"},
                "H5": {"supported": None, "source": "unknown"},
                "H6": {"supported": True, "source": "declared"},
                "H7": {"supported": False, "source": "declared"},
                "H8": {"supported": False, "source": "declared"},
                "H9": {"supported": True, "source": "declared"},
            },
            "host_status": "eligible",
            "host_eligible": True,
            "rejection_reasons": [],
            "unverified_optional_capabilities": ["H5"],
            "degradations": [
                {"level": "C", "missing": "H7", "effect": "查偏离只看 Git 与 PR"},
                {"level": "D", "missing": "H8", "effect": "脚本校验+分支保护+对账"},
            ],
        }
        yaml_text = dump_host_yaml(profile)
        self.assertEqual(parse_yaml_document(yaml_text), profile)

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


class TestHostCapabilitiesAndH3Probe(unittest.TestCase):
    def test_probe_cli_tools_uses_injected_probe(self) -> None:
        probed = probe_cli_tools(lambda tool: "/bin/x" if tool in {"git", "glab"} else None)
        self.assertEqual(probed, {"git": True, "uv": False, "gh": False, "glab": True})

    def test_h3_measured_failure_cannot_be_overridden_by_declared_true(self) -> None:
        # Missing git: even with declared H3=True -> H3={False, measured} & ineligible
        res_no_git = evaluate_host_capabilities(
            _full_declared_caps(H3=True),
            {"git": False, "uv": True, "gh": True, "glab": False},
        )
        self.assertEqual(res_no_git["capabilities"]["H3"], {"supported": False, "source": "measured"})
        self.assertEqual(res_no_git["host_status"], "ineligible")
        self.assertIs(res_no_git["host_eligible"], False)
        self.assertTrue(any("git" in r for r in res_no_git["rejection_reasons"]))

        # Missing both gh & glab: even with declared H3=True -> H3={False, measured} & ineligible
        res_no_forge = evaluate_host_capabilities(
            _full_declared_caps(H3=True),
            {"git": True, "uv": True, "gh": False, "glab": False},
        )
        self.assertEqual(res_no_forge["capabilities"]["H3"], {"supported": False, "source": "measured"})
        self.assertEqual(res_no_forge["host_status"], "ineligible")
        self.assertIs(res_no_forge["host_eligible"], False)
        self.assertTrue(any("gh/glab" in r for r in res_no_forge["rejection_reasons"]))

    def test_h3_measured_pass_allows_declared_false_and_otherwise_records_measured_true(self) -> None:
        tools = {"git": True, "uv": False, "gh": False, "glab": True}
        res_ok = evaluate_host_capabilities(_full_declared_caps(H3=None), tools)
        self.assertEqual(res_ok["capabilities"]["H3"], {"supported": True, "source": "measured"})
        self.assertEqual(res_ok["host_status"], "eligible")

        res_decl_false = evaluate_host_capabilities(_full_declared_caps(H3=False), tools)
        self.assertEqual(res_decl_false["capabilities"]["H3"], {"supported": False, "source": "declared"})
        self.assertEqual(res_decl_false["host_status"], "ineligible")
        self.assertIs(res_decl_false["host_eligible"], False)

    def test_each_required_capability_missing_and_h4_h5_both_missing_yield_ineligible(self) -> None:
        tools = {"git": True, "uv": True, "gh": True, "glab": False}
        for req in REQUIRED_CAPABILITIES:
            with self.subTest(missing_required=req):
                res = evaluate_host_capabilities(_full_declared_caps(**{req: False}), tools)
                self.assertEqual(res["host_status"], "ineligible")
                self.assertIs(res["host_eligible"], False)
                self.assertTrue(any(req in r for r in res["rejection_reasons"]))

        res_h4_h5 = evaluate_host_capabilities(_full_declared_caps(H4=False, H5=False), tools)
        self.assertEqual(res_h4_h5["host_status"], "ineligible")
        self.assertIs(res_h4_h5["host_eligible"], False)
        self.assertTrue(any("H4" in r and "H5" in r for r in res_h4_h5["rejection_reasons"]))

    def test_degradation_levels_a_to_d_and_unverified_optional_capabilities(self) -> None:
        tools = {"git": True, "uv": True, "gh": True, "glab": False}
        expected_map = {
            "H4": ("A", "改为定时查 Git"),
            "H5": ("B", "调度顺带巡检，群手动拉"),
            "H7": ("C", "查偏离只看 Git 与 PR"),
            "H8": ("D", "脚本校验+分支保护+对账"),
        }
        for opt, (level, effect) in expected_map.items():
            with self.subTest(missing_optional=opt):
                res = evaluate_host_capabilities(_full_declared_caps(**{opt: False}), tools)
                self.assertEqual(res["host_status"], "eligible")
                self.assertIs(res["host_eligible"], True)
                self.assertEqual(res["degradations"], [{"level": level, "missing": opt, "effect": effect}])
                self.assertEqual(res["unverified_optional_capabilities"], [])

        # Multi-degradation stays sorted A -> C -> D and surfaces unknown optional H5/H8 separately
        res_mix = evaluate_host_capabilities(
            _full_declared_caps(H4=False, H5=True, H7=False, H8=None),
            tools,
        )
        self.assertEqual(res_mix["host_status"], "eligible")
        self.assertEqual([d["level"] for d in res_mix["degradations"]], ["A", "C"])
        self.assertEqual(res_mix["unverified_optional_capabilities"], ["H8"])

    def test_three_state_strict_host_and_unverified_behavior(self) -> None:
        tools = {"git": True, "uv": True, "gh": True, "glab": False}
        res_basic = evaluate_host_capabilities({}, tools, strict_host=False)
        self.assertEqual(res_basic["host_status"], "unverified")
        self.assertIsNone(res_basic["host_eligible"])
        self.assertEqual(res_basic["unverified_optional_capabilities"], list(OPTIONAL_CAPABILITIES))

        res_strict = evaluate_host_capabilities({}, tools, strict_host=True)
        self.assertEqual(res_strict["host_status"], "ineligible")
        self.assertIs(res_strict["host_eligible"], False)
        self.assertTrue(any("H1" in r for r in res_strict["rejection_reasons"]))

        # All required true, H4=False, H5=unknown -> unverified in basic, ineligible in strict
        res_h5_unk_basic = evaluate_host_capabilities(
            {"H1": True, "H2": True, "H6": True, "H9": True, "H4": False},
            tools,
            strict_host=False,
        )
        self.assertEqual(res_h5_unk_basic["host_status"], "unverified")
        self.assertIsNone(res_h5_unk_basic["host_eligible"])
        self.assertEqual([d["level"] for d in res_h5_unk_basic["degradations"]], ["A"])

        res_h5_unk_strict = evaluate_host_capabilities(
            {"H1": True, "H2": True, "H6": True, "H9": True, "H4": False},
            tools,
            strict_host=True,
        )
        self.assertEqual(res_h5_unk_strict["host_status"], "ineligible")
        self.assertIs(res_h5_unk_strict["host_eligible"], False)

    def test_parse_cap_override_and_load_capabilities_file_validation(self) -> None:
        self.assertEqual(parse_cap_override("h1=TRUE"), ("H1", True))
        self.assertEqual(parse_cap_override(" H8 = False "), ("H8", False))
        self.assertEqual(parse_cap_override("h7=unknown"), ("H7", None))
        self.assertEqual(parse_cap_override("H4=null"), ("H4", None))
        for bad in ("H1", "H10=true", "X1=true", "H1=yes", "H1=1"):
            with self.subTest(bad_cap=bad):
                with self.assertRaises(ValidationError):
                    parse_cap_override(bad)

        with tempfile.TemporaryDirectory() as tmp:
            p_json = Path(tmp) / "caps.json"
            p_json.write_text(json.dumps({"H1": True, "H4": False, "H7": "unknown"}), encoding="utf-8")
            self.assertEqual(load_capabilities_file(p_json), {"H1": True, "H4": False, "H7": None})

            p_yaml = Path(tmp) / "caps.yaml"
            p_yaml.write_text("capabilities:\n  h1: true\n  H2: false\n  H8: null\n", encoding="utf-8")
            self.assertEqual(load_capabilities_file(p_yaml), {"H1": True, "H2": False, "H8": None})

            p_bad_key = Path(tmp) / "bad_key.yaml"
            p_bad_key.write_text("H1: true\nH99: true\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_capabilities_file(p_bad_key)

            p_bad_val = Path(tmp) / "bad_val.json"
            p_bad_val.write_text(json.dumps({"H1": "true"}), encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_capabilities_file(p_bad_val)

            p_bad_top = Path(tmp) / "bad_top.yaml"
            p_bad_top.write_text("capabilities:\n  H1: true\nextra: 1\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_capabilities_file(p_bad_top)

            p_bad_src_type = Path(tmp) / "bad_src_type.yaml"
            p_bad_src_type.write_text("H1:\n  supported: true\n  source: []\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_capabilities_file(p_bad_src_type)


class TestDoctorExecutionAndWritePermissions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.loop_home = self.root / "loop-home"
        self.outside_dir = self.root / "outside"
        self.outside_dir.mkdir(parents=True)
        self.dirs: dict[str, Path] = {
            "outside": self.outside_dir,
            "搭档": self.loop_home / "roles" / "搭档",
            "调度": self.loop_home / "roles" / "调度",
            "巡检": self.loop_home / "roles" / "巡检",
            "阶段": self.loop_home / "work" / "team+api-1" / "3.1#1" / "team+api",
            "修复": self.loop_home / "work" / "team+api-1" / "3.修-B1#1" / "team+api",
            "裁决": self.loop_home / "work" / "team+api-1" / "裁决+问题1#1" / "team+api",
            "跟进": self.loop_home / "work" / "team+api-1" / "跟进#1" / "team+api",
            "复盘": self.loop_home / "work" / "team+api-1" / "6#1" / "team+api",
            "invalid_root": self.loop_home,
            "invalid_sub": self.loop_home / "random_dir",
        }
        for d in self.dirs.values():
            d.mkdir(parents=True, exist_ok=True)
        self.missing_cfg = self.root / "no-config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        env["XXN_LOOP_HOME"] = str(self.loop_home)
        env.update(extra)
        return env

    def test_default_doctor_is_strictly_readonly_and_hooks_independent_of_h8(self) -> None:
        fresh_home = self.root / "never-created-home"
        env = self._clean_env(XXN_LOOP_HOME=str(fresh_home))
        with mock.patch.dict(os.environ, env, clear=True):
            rc, report = run_doctor(
                config_path=self.missing_cfg,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
        self.assertEqual(rc, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["host_status"], "unverified")
        self.assertIsNone(report["host_eligible"])
        self.assertFalse(report["host_yaml_written"])
        self.assertFalse(fresh_home.exists())
        self.assertTrue(report["hooks"]["scripts_ready"])
        self.assertEqual(report["capabilities"]["H8"], {"supported": None, "source": "unknown"})
        self.assertIsNone(load_host_profile(fresh_home))

    def test_unverified_host_yaml_persisted_keeps_basic_doctor_rc0_and_strict_rc1(self) -> None:
        env = self._clean_env()
        with mock.patch.dict(os.environ, env, clear=True):
            rc_w, rep_w = run_doctor(
                config_path=self.missing_cfg,
                cap_overrides=["H7=false"],
                write_host_yaml=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.dirs["搭档"]),
                env=env,
            )
            self.assertEqual(rc_w, 0)
            self.assertTrue(rep_w["host_yaml_written"])
            self.assertEqual(rep_w["host_status"], "unverified")
            self.assertEqual([d["level"] for d in rep_w["degradations"]], ["C"])

            # Repeat bare run without flags -> STILL unverified & rc=0, preserves declared H7=false!
            rc_r, rep_r = run_doctor(
                config_path=self.missing_cfg,
                tool_probe=_all_tools_ok,
                cwd=str(self.dirs["阶段"]),
                env=env,
            )
            self.assertEqual(rc_r, 0)
            self.assertTrue(rep_r["ok"])
            self.assertEqual(rep_r["host_status"], "unverified")
            self.assertIsNone(rep_r["host_eligible"])
            self.assertEqual([d["level"] for d in rep_r["degradations"]], ["C"])
            self.assertFalse(rep_r["host_yaml_written"])

            # Repeat with --strict-host -> rc=1 ineligible
            rc_s, rep_s = run_doctor(
                config_path=self.missing_cfg,
                strict_host=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.dirs["搭档"]),
                env=env,
            )
            self.assertEqual(rc_s, 1)
            self.assertFalse(rep_s["ok"])
            self.assertEqual(rep_s["host_status"], "ineligible")
            self.assertIs(rep_s["host_eligible"], False)

            loaded = load_host_profile(self.loop_home)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["v"], 1)
            self.assertEqual(loaded["host_status"], "unverified")
            self.assertEqual(loaded["capabilities"]["H7"], {"supported": False, "source": "declared"})

    def test_source_priority_and_corrupted_host_yaml_fail_closed(self) -> None:
        env = self._clean_env()
        caps_file = self.root / "caps.yaml"
        caps_file.write_text(
            "H1: true\nH2: true\nH4: false\nH5: true\nH6: true\nH7: false\nH8: true\nH9: true\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, env, clear=True):
            # Step 1: write initial profile with H7=false, H4=false
            rc1, _ = run_doctor(
                config_path=self.missing_cfg,
                capabilities_file=caps_file,
                write_host_yaml=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc1, 0)

            # Step 2: --cap overrides --capabilities and persisted host.yaml; real H3 probe beats --cap H3=true
            rc2, rep2 = run_doctor(
                config_path=self.missing_cfg,
                cap_overrides=["H4=true", "H7=unknown", "H3=true"],
                tool_probe=lambda t: "/bin/git" if t == "git" else None,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc2, 1)
            self.assertEqual(rep2["capabilities"]["H4"], {"supported": True, "source": "declared"})
            self.assertEqual(rep2["capabilities"]["H7"], {"supported": None, "source": "unknown"})
            self.assertEqual(rep2["capabilities"]["H3"], {"supported": False, "source": "measured"})
            self.assertEqual(rep2["host_status"], "ineligible")
            self.assertEqual(rep2["degradations"], [])

            # Step 3: Corrupted host.yaml must fail loudly (never silently swallowed)
            (self.loop_home / "host.yaml").write_text("v: 999\nbroken\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_host_profile(self.loop_home)
            with self.assertRaises(ValidationError):
                run_doctor(
                    config_path=self.missing_cfg,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )

    def test_write_host_yaml_permission_matrix_and_session_root_cd_escape_prevention(self) -> None:
        host_yaml = self.loop_home / "host.yaml"

        # 1. Allowed cases
        allowed_cases = [
            ("outside_no_sr", self.dirs["outside"], None),
            ("partner_no_sr", self.dirs["搭档"], None),
            ("partner_sr_partner_cwd", self.dirs["搭档"], str(self.dirs["搭档"])),
            ("partner_sr_outside_cwd", self.dirs["outside"], str(self.dirs["搭档"])),
            ("outside_sr_outside_cwd", self.dirs["outside"], str(self.dirs["outside"])),
            ("outside_sr_partner_cwd", self.dirs["搭档"], str(self.dirs["outside"])),
        ]
        for label, cwd, sr in allowed_cases:
            with self.subTest(allowed=label):
                env = self._clean_env()
                if sr is not None:
                    env["XXN_LOOP_SESSION_ROOT"] = sr
                with mock.patch.dict(os.environ, env, clear=True):
                    check_write_host_yaml_permission(cwd=str(cwd), env=env)

        # 2. Denied cases (ZERO disk write!)
        denied_roles = ("调度", "巡检", "阶段", "修复", "裁决", "跟进", "复盘", "invalid_root", "invalid_sub")
        for role_key in denied_roles:
            # 2a. No session root, cwd in non-partner role dir
            with self.subTest(denied_cwd=role_key):
                env = self._clean_env()
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValidationError):
                        run_doctor(
                            config_path=self.missing_cfg,
                            write_host_yaml=True,
                            tool_probe=_all_tools_ok,
                            cwd=str(self.dirs[role_key]),
                            env=env,
                        )
                self.assertFalse(host_yaml.exists())

            # 2b. Managed session root in non-partner role dir + cd /tmp escape!
            with self.subTest(denied_sr_cd_escape=role_key):
                env = self._clean_env(XXN_LOOP_SESSION_ROOT=str(self.dirs[role_key]))
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValidationError):
                        run_doctor(
                            config_path=self.missing_cfg,
                            write_host_yaml=True,
                            tool_probe=_all_tools_ok,
                            cwd=str(self.dirs["outside"]),
                            env=env,
                        )
                self.assertFalse(host_yaml.exists())

            # 2c. Managed session root in non-partner role dir + cd into roles/搭档 privilege escalation!
            with self.subTest(denied_sr_partner_escalation=role_key):
                env = self._clean_env(XXN_LOOP_SESSION_ROOT=str(self.dirs[role_key]))
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValidationError):
                        run_doctor(
                            config_path=self.missing_cfg,
                            write_host_yaml=True,
                            tool_probe=_all_tools_ok,
                            cwd=str(self.dirs["搭档"]),
                            env=env,
                        )
                self.assertFalse(host_yaml.exists())

        # 3. Explicit empty / whitespace / relative XXN_LOOP_SESSION_ROOT
        for bad_sr in ("", "   ", "roles/搭档", "../outside"):
            with self.subTest(bad_session_root=bad_sr):
                env = self._clean_env(XXN_LOOP_SESSION_ROOT=bad_sr)
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValidationError):
                        run_doctor(
                            config_path=self.missing_cfg,
                            write_host_yaml=True,
                            tool_probe=_all_tools_ok,
                            cwd=str(self.dirs["outside"]),
                            env=env,
                        )
                self.assertFalse(host_yaml.exists())

        # 4. Partner session root but cwd moved into 调度 dir -> denied
        env_cross = self._clean_env(XXN_LOOP_SESSION_ROOT=str(self.dirs["搭档"]))
        with mock.patch.dict(os.environ, env_cross, clear=True):
            with self.assertRaises(ValidationError):
                run_doctor(
                    config_path=self.missing_cfg,
                    write_host_yaml=True,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.dirs["调度"]),
                    env=env_cross,
                )
        self.assertFalse(host_yaml.exists())

        # 5. Invalid XXN_LOOP_HOME -> denied with zero write
        for bad_home in ("relative/home", "/"):
            with self.subTest(bad_home=bad_home):
                env_bad = self._clean_env(XXN_LOOP_HOME=bad_home)
                with mock.patch.dict(os.environ, env_bad, clear=True):
                    with self.assertRaises(ValidationError):
                        run_doctor(
                            config_path=self.missing_cfg,
                            write_host_yaml=True,
                            tool_probe=_all_tools_ok,
                            cwd=str(self.dirs["outside"]),
                            env=env_bad,
                        )

    def test_cli_parser_rejects_host_yaml_flag_and_supports_format_text(self) -> None:
        parser = loop_mod.build_parser()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            parser.parse_args(["doctor", "--host-yaml", str(self.root / "evil.yaml")])
        self.assertEqual(ctx.exception.code, 2)
        self.assertFalse((self.root / "evil.yaml").exists())

        # Verify allow_abbrev=False rejects prefix like --write-host
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx2:
            parser.parse_args(["doctor", "--write-host"])
        self.assertEqual(ctx2.exception.code, 2)

        # CLI --format text via loop.main
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        env = self._clean_env()
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.dirs["搭档"])
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(doctor_mod, "probe_cli_tools", return_value={"git": True, "uv": True, "gh": True, "glab": False}),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = loop_mod.main(
                    [
                        "--config",
                        str(self.missing_cfg),
                        "doctor",
                        "--cap",
                        "H1=true",
                        "--cap",
                        "H2=true",
                        "--cap",
                        "H4=true",
                        "--cap",
                        "H6=true",
                        "--cap",
                        "H7=false",
                        "--cap",
                        "H9=true",
                        "--strict-host",
                        "--write-host-yaml",
                        "--format",
                        "text",
                    ]
                )
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc, 0, err_buf.getvalue())
        text_out = out_buf.getvalue()
        self.assertIn("Loop 宿主自检：通过", text_out)
        self.assertIn("符合宿主条件", text_out)
        self.assertIn("降级 C", text_out)
        self.assertIn("已原子写入", text_out)
        for cap in ALL_CAPABILITIES:
            level_tag = "必须" if cap in REQUIRED_CAPABILITIES else "最好有"
            self.assertIn(f"  - {cap} [{level_tag}] {CAPABILITY_LABELS[cap]}：", text_out)
        self.assertTrue((self.loop_home / "host.yaml").is_file())

    def test_reexports_and_zero_host_brand_names_static_assertion(self) -> None:
        # Canonical module exports after removing dead re-export shells from tooling.py and loop.py
        for sym in ("cmd_doctor", "load_host_profile", "run_doctor", "dump_host_yaml", "evaluate_host_capabilities"):
            self.assertTrue(hasattr(doctor_mod, sym), f"doctor.py missing {sym}")
        self.assertTrue(hasattr(tooling_mod, "cmd_where"), "tooling.py missing cmd_where")
        self.assertTrue(hasattr(loop_mod, "main"), "loop.py missing main")

        doctor_src = (SRC_DIR / "xxn_lite_loop" / "doctor.py").read_text(encoding="utf-8")
        env = self._clean_env()
        with mock.patch.dict(os.environ, env, clear=True):
            _, report = run_doctor(
                config_path=self.missing_cfg,
                cap_overrides=["H1=true", "H2=true", "H4=true", "H6=true", "H7=false", "H9=true"],
                write_host_yaml=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
        yaml_text = (self.loop_home / "host.yaml").read_text(encoding="utf-8")
        text_out = format_doctor_text(report)

        forbidden_tokens = [base64.b64decode(b).decode("ascii") for b in _FORBIDDEN_BRAND_TOKENS_B64]
        for label, content in (
            ("doctor.py", doctor_src),
            ("host.yaml", yaml_text),
            ("text_output", text_out),
        ):
            self.assertEqual(check_no_host_call_table(content), [], f"Decision #18 violation in {label}")
            lowered = content.lower()
            for tok in forbidden_tokens:
                self.assertNotIn(tok, lowered, f"Forbidden host-specific token found in {label}")

    def test_b1_real_executable_h3_probe_rejects_broken_git_shim(self) -> None:
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir(parents=True)
        if os.name == "nt":
            (fake_bin / "git.cmd").write_text("@echo off\r\nexit /b 1\r\n", encoding="utf-8")
            (fake_bin / "gh.cmd").write_text("@echo off\r\necho gh 2.0\r\nexit /b 0\r\n", encoding="utf-8")
            sys_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
            fake_path = f"{fake_bin}{os.pathsep}{sys_root}\\System32"
        else:
            git_sh = fake_bin / "git"
            git_sh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            git_sh.chmod(0o755)
            gh_sh = fake_bin / "gh"
            gh_sh.write_text("#!/bin/sh\necho gh 2.0\nexit 0\n", encoding="utf-8")
            gh_sh.chmod(0o755)
            fake_path = str(fake_bin)

        env = self._clean_env(PATH=fake_path)
        with mock.patch.dict(os.environ, env, clear=True):
            rc, report = run_doctor(
                config_path=self.missing_cfg,
                cwd=str(self.outside_dir),
                env=env,
            )
        self.assertEqual(rc, 1)
        self.assertIs(report["cli_tools"]["git"], False)
        self.assertIs(report["cli_tools"]["gh"], True)
        self.assertEqual(report["capabilities"]["H3"], {"supported": False, "source": "measured"})
        self.assertEqual(report["host_status"], "ineligible")

        # Also verify timeout / OSError in subprocess probe returns False cleanly
        # and uses DEVNULL (never PIPE) so grandchild-inherited handles cannot hang on timeout (CPython #87512).
        seen_kwargs: list[dict[str, Any]] = []

        def _timeout_run(cmd: list[str], **kwargs: Any) -> Any:
            seen_kwargs.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)

        with (
            mock.patch.object(doctor_mod.shutil, "which", return_value="/fake/git"),
            mock.patch.object(doctor_mod.subprocess, "run", side_effect=_timeout_run),
        ):
            self.assertIs(probe_cli_tools()["git"], False)
        self.assertTrue(seen_kwargs)
        for kw in seen_kwargs:
            self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
            self.assertEqual(kw.get("stdout"), subprocess.DEVNULL)
            self.assertEqual(kw.get("stderr"), subprocess.DEVNULL)
            self.assertFalse(kw.get("capture_output", False))

    def test_b2_refresh_host_yaml_preserves_declared_h3_false_across_tool_outage(self) -> None:
        env = self._clean_env()
        base_caps = ["H1=true", "H2=true", "H4=true", "H6=true", "H9=true"]
        with mock.patch.dict(os.environ, env, clear=True):
            # Step 1: persist H3=false (source=declared)
            rc1, rep1 = run_doctor(
                config_path=self.missing_cfg,
                cap_overrides=[*base_caps, "H3=false"],
                write_host_yaml=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc1, 1)
            self.assertEqual(rep1["capabilities"]["H3"], {"supported": False, "source": "declared"})

            # Step 2: gh/glab temporarily unavailable, refresh with --write-host-yaml -> MUST preserve declared!
            rc2, rep2 = run_doctor(
                config_path=self.missing_cfg,
                write_host_yaml=True,
                tool_probe=lambda t: "/bin/git" if t == "git" else None,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc2, 1)
            self.assertEqual(rep2["capabilities"]["H3"], {"supported": False, "source": "declared"})
            loaded2 = load_host_profile(self.loop_home)
            assert loaded2 is not None
            self.assertEqual(loaded2["capabilities"]["H3"], {"supported": False, "source": "declared"})

            # Step 3: restore gh, run --strict-host -> MUST still see H3=false (declared) & ineligible rc=1!
            rc3, rep3 = run_doctor(
                config_path=self.missing_cfg,
                strict_host=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc3, 1)
            self.assertIs(rep3["capabilities"]["H3"]["supported"], False)
            self.assertEqual(rep3["capabilities"]["H3"]["source"], "declared")
            self.assertEqual(rep3["host_status"], "ineligible")

            # Step 4: explicit --cap H3=true / H3=unknown clears declared false when probe passes;
            # --cap H3=true when probe fails still triggers B-8 measured failure.
            for clear_cap in ("H3=true", "H3=unknown"):
                rc_clear, rep_clear = run_doctor(
                    config_path=self.missing_cfg,
                    cap_overrides=[clear_cap],
                    strict_host=True,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
                self.assertEqual(rc_clear, 0)
                self.assertEqual(rep_clear["capabilities"]["H3"], {"supported": True, "source": "measured"})
                self.assertEqual(rep_clear["host_status"], "eligible")

            rc_b8, rep_b8 = run_doctor(
                config_path=self.missing_cfg,
                cap_overrides=["H3=true"],
                tool_probe=lambda t: "/bin/git" if t == "git" else None,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc_b8, 1)
            self.assertEqual(rep_b8["capabilities"]["H3"], {"supported": False, "source": "measured"})

    @unittest.skipIf(os.name == "nt", "POSIX-only simulated Windows XXN_LOOP_HOME read-only check")
    def test_b3_readonly_doctor_on_posix_with_windows_loop_home_zero_gettempdir_and_zero_creat(self) -> None:
        import shutil as _shutil

        sim_win_home = rf"C:\Users\demo-{os.getpid()}-{id(self)}\.xxn-loop"
        env = self._clean_env(XXN_LOOP_HOME=sim_win_home)
        orig_os_open = os.open

        def _forbid_o_creat(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if flags & os.O_CREAT:
                raise AssertionError(f"readonly doctor must not O_CREAT: {path!r}")
            return orig_os_open(path, flags, *args, **kwargs)

        written_dir: Path | None = None
        try:
            # 1) Before any host.yaml exists: read-only doctor must NOT call gettempdir or O_CREAT
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("tempfile.gettempdir", side_effect=AssertionError("readonly doctor must not call gettempdir")),
                mock.patch("os.open", side_effect=_forbid_o_creat),
            ):
                rc0, report0 = run_doctor(
                    config_path=self.missing_cfg,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
                self.assertIsNone(load_host_profile())
            self.assertEqual(rc0, 0)
            self.assertTrue(report0["ok"])
            self.assertIsNotNone(report0["host_yaml_path"])
            self.assertFalse(report0["host_yaml_written"])

            # 2) Write H3=false to simulated Windows XXN_LOOP_HOME, then verify read-only doctor loads it
            with mock.patch.dict(os.environ, env, clear=True):
                rc_w1, rep_w1 = run_doctor(
                    config_path=self.missing_cfg,
                    cap_overrides=["H3=false"],
                    write_host_yaml=True,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
            self.assertEqual(rc_w1, 1)
            self.assertTrue(rep_w1["host_yaml_written"])
            written_dir = Path(rep_w1["host_yaml_path"]).parent
            self.assertEqual(rep_w1["host_yaml_path"], report0["host_yaml_path"])

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("tempfile.gettempdir", side_effect=AssertionError("readonly doctor must not call gettempdir")),
                mock.patch("os.open", side_effect=_forbid_o_creat),
            ):
                rc_r1, rep_r1 = run_doctor(
                    config_path=self.missing_cfg,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
                loaded = load_host_profile()
            self.assertEqual(rc_r1, 1)
            self.assertEqual(rep_r1["host_status"], "ineligible")
            self.assertEqual(rep_r1["capabilities"]["H3"], {"supported": False, "source": "declared"})
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["host_status"], "ineligible")

            # 3) Write eligible host.yaml, then verify read-only `--strict-host` succeeds without gettempdir/O_CREAT
            with mock.patch.dict(os.environ, env, clear=True):
                rc_w2, _ = run_doctor(
                    config_path=self.missing_cfg,
                    cap_overrides=[f"{c}=true" for c in ALL_CAPABILITIES],
                    write_host_yaml=True,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
            self.assertEqual(rc_w2, 0)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("tempfile.gettempdir", side_effect=AssertionError("readonly doctor must not call gettempdir")),
                mock.patch("os.open", side_effect=_forbid_o_creat),
            ):
                rc_strict, rep_strict = run_doctor(
                    config_path=self.missing_cfg,
                    strict_host=True,
                    tool_probe=_all_tools_ok,
                    cwd=str(self.outside_dir),
                    env=env,
                )
            self.assertEqual(rc_strict, 0)
            self.assertEqual(rep_strict["host_status"], "eligible")
        finally:
            if written_dir is not None and written_dir.exists():
                _shutil.rmtree(written_dir, ignore_errors=True)

    def test_b4_duplicate_keys_rejected_in_capabilities_yaml_inline_json_and_host_yaml(self) -> None:
        env = self._clean_env()
        cases = (
            ("yaml_block_dup", "dup_block.yaml", "H7: false\nH7: true\n"),
            ("yaml_inline_dup", "dup_inline.yaml", "{H7: false, H7: true}\n"),
            ("json_dup", "dup.json", '{"H7": false, "H7": true}\n'),
        )
        for label, fname, content in cases:
            with self.subTest(case=label):
                cap_path = self.root / fname
                cap_path.write_text(content, encoding="utf-8")
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(
                        doctor_mod,
                        "probe_cli_tools",
                        return_value={"git": True, "uv": True, "gh": True, "glab": False},
                    ),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = loop_mod.main(
                        ["--config", str(self.missing_cfg), "doctor", "--capabilities", str(cap_path)]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("duplicate", err_buf.getvalue().lower())

        # Duplicate keys inside persisted host.yaml (including sequence-item empty-value sibling duplicate) must fail closed
        dup_host_cases = (
            (
                "mapping_dup",
                "v: 1\ncapabilities:\n  H7: { supported: false, source: declared }\n  H7: { supported: true, source: declared }\n"
                "host_status: unverified\nhost_eligible: null\n",
            ),
            (
                "seq_item_empty_val_dup",
                "v: 1\ncapabilities:\n"
                + "\n".join(f"  {c}: {{ supported: true, source: declared }}" for c in ALL_CAPABILITIES)
                + "\nhost_status: eligible\nhost_eligible: true\nchecks:\n  - name:\n    name: loop_home\n",
            ),
            (
                "seq_item_nested_then_sibling_dup",
                "v: 1\ncapabilities:\n"
                + "\n".join(f"  {c}: {{ supported: true, source: declared }}" for c in ALL_CAPABILITIES)
                + "\nhost_status: eligible\nhost_eligible: true\nchecks:\n  - name:\n      nested: 1\n    name: loop_home\n",
            ),
        )
        for label, body in dup_host_cases:
            with self.subTest(host_yaml_dup=label):
                (self.loop_home / "host.yaml").write_text(body, encoding="utf-8")
                with self.assertRaises(ValidationError):
                    load_host_profile(self.loop_home)

        # Valid sequence-item nested mapping and same-indent nested sequence must still parse cleanly
        valid_seq_doc = parse_yaml_document(
            "checks:\n  - name:\n      nested: 1\n    ok: true\n  - tags:\n    - a\n    - b\n    ok: false\n",
            reject_duplicate_keys=True,
        )
        self.assertEqual(
            valid_seq_doc,
            {"checks": [{"name": {"nested": 1}, "ok": True}, {"tags": ["a", "b"], "ok": False}]},
        )

    def test_n1_load_host_profile_rejects_malformed_types_and_status_inconsistency(self) -> None:
        all_unknown_caps = "\n".join(
            f"  {c}: {{ supported: null, source: unknown }}" for c in ALL_CAPABILITIES
        )
        all_true_caps = "\n".join(
            f"  {c}: {{ supported: true, source: declared }}" for c in ALL_CAPABILITIES
        )
        h4_h5_false_caps = "\n".join(
            f"  {c}: {{ supported: {'false' if c in {'H4', 'H5'} else 'true'}, source: declared }}"
            for c in ALL_CAPABILITIES
        )
        h1_false_caps = "\n".join(
            f"  {c}: {{ supported: {'false' if c == 'H1' else 'null'}, source: {'declared' if c == 'H1' else 'unknown'} }}"
            for c in ALL_CAPABILITIES
        )
        bad_profiles = (
            ("host_status_list", f"v: 1\ncapabilities:\n{all_unknown_caps}\nhost_status: []\nhost_eligible: null\n"),
            ("source_list", "v: 1\ncapabilities:\n  H1: { supported: true, source: [] }\nhost_status: unverified\nhost_eligible: null\n"),
            ("supported_list", "v: 1\ncapabilities:\n  H1: { supported: [], source: declared }\nhost_status: unverified\nhost_eligible: null\n"),
            ("degradations_non_list", f"v: 1\ncapabilities:\n{all_unknown_caps}\nhost_status: unverified\nhost_eligible: null\ndegradations: bad\n"),
            ("all_unknown_claimed_eligible", f"v: 1\ncapabilities:\n{all_unknown_caps}\nhost_status: eligible\nhost_eligible: true\n"),
            ("h4_h5_both_false_claimed_eligible", f"v: 1\ncapabilities:\n{h4_h5_false_caps}\nhost_status: eligible\nhost_eligible: true\n"),
            ("h1_false_claimed_unverified", f"v: 1\ncapabilities:\n{h1_false_caps}\nhost_status: unverified\nhost_eligible: null\n"),
            ("all_true_claimed_ineligible", f"v: 1\ncapabilities:\n{all_true_caps}\nhost_status: ineligible\nhost_eligible: false\n"),
            ("all_true_claimed_unverified", f"v: 1\ncapabilities:\n{all_true_caps}\nhost_status: unverified\nhost_eligible: null\n"),
        )
        for label, body in bad_profiles:
            with self.subTest(malformed=label):
                case_dir = self.root / f"malformed-{label}"
                case_dir.mkdir(parents=True, exist_ok=True)
                (case_dir / "host.yaml").write_text(body, encoding="utf-8")
                with self.assertRaises(ValidationError):
                    load_host_profile(case_dir)

    def test_pr_b_format_text_next_step_lines_and_json_key_set_unchanged(self) -> None:
        fresh_home = self.root / "fresh-doc-home"
        env = self._clean_env(XXN_LOOP_HOME=str(fresh_home))
        expected_json_keys = {
            "ok", "platform", "os", "default_shell", "checked_at", "loop_home", "raw_loop_home",
            "windows_long_path", "cli_tools", "hooks", "capabilities", "host_status", "host_eligible",
            "rejection_reasons", "unverified_optional_capabilities", "degradations",
            "host_yaml_path", "host_yaml_written", "rule_isolation", "checks",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            # 1. Failed check -> fix and rerun hint
            rc_fail, rep_fail = run_doctor(
                config_path=self.missing_cfg,
                tool_probe=lambda _t: None,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(set(rep_fail.keys()), expected_json_keys)
            txt_fail = format_doctor_text(rep_fail)
            self.assertEqual(sum(1 for ln in txt_fail.splitlines() if ln.startswith("下一步：")), 1)
            self.assertEqual(txt_fail.splitlines()[-1], "下一步：按上方异常项修复后重跑本命令")

            # 2. Passed, unprofiled (no host.yaml yet) -> write-host-yaml hint
            rc_unprof, rep_unprof = run_doctor(
                config_path=self.missing_cfg,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc_unprof, 0)
            self.assertEqual(set(rep_unprof.keys()), expected_json_keys)
            txt_unprof = format_doctor_text(rep_unprof)
            for cap in ALL_CAPABILITIES:
                self.assertIn(CAPABILITY_LABELS[cap], txt_unprof)
            self.assertEqual(sum(1 for ln in txt_unprof.splitlines() if ln.startswith("下一步：")), 1)
            self.assertEqual(
                txt_unprof.splitlines()[-1],
                "下一步：loop doctor --write-host-yaml --format text（会写入 host.yaml）",
            )

            # 3. Passed and profiled -> loop help hint
            rc_prof, rep_prof = run_doctor(
                config_path=self.missing_cfg,
                write_host_yaml=True,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(rc_prof, 0)
            self.assertEqual(set(rep_prof.keys()), expected_json_keys)
            txt_prof = format_doctor_text(rep_prof)
            self.assertEqual(sum(1 for ln in txt_prof.splitlines() if ln.startswith("下一步：")), 1)
            self.assertEqual(txt_prof.splitlines()[-1], "下一步：loop help")

            # Readonly re-run after host.yaml exists also recommends loop help
            _, rep_prof_ro = run_doctor(
                config_path=self.missing_cfg,
                tool_probe=_all_tools_ok,
                cwd=str(self.outside_dir),
                env=env,
            )
            self.assertEqual(format_doctor_text(rep_prof_ro).splitlines()[-1], "下一步：loop help")


if __name__ == "__main__":
    unittest.main()
