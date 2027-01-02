"""Unit and end-to-end tests for `update_check.py`, `installer.py` (`loop-install`), `loop --version`, and `loop help` update summary."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import __version__ as PKG_VERSION  # noqa: E402
from xxn_lite_loop import installer, loop as loop_mod, update_check  # noqa: E402
from xxn_lite_loop.skills_catalog import BUNDLED_MIT_SKILLS, check_no_host_or_model_binding  # noqa: E402


class _FakeHttpResponse:
    def __init__(self, payload: Any) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def _scrub_dynamic_skill_roots(text: str, roots: tuple[Path, ...]) -> str:
    tokens: list[str] = []
    for root in roots:
        for candidate in (str(root), str(root.resolve())):
            tokens.append(candidate)
            json_escaped = json.dumps(candidate, ensure_ascii=False)[1:-1]
            if json_escaped != candidate:
                tokens.append(json_escaped)
    cleaned = text
    for tok in sorted(set(tokens), key=len, reverse=True):
        cleaned = cleaned.replace(tok, "<SKILL_ROOT>")
    return cleaned


def _run_installer(
    argv: list[str],
    *,
    env: dict[str, str],
    runner: Any = None,
    opener: Any = None,
    which_fn: Any = None,
) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        try:
            rc = installer.main(argv, env=env, runner=runner, opener=opener, which_fn=which_fn)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _run_loop(argv: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    clean_env = {k: v for k, v in os.environ.items() if k not in {"LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "XXN_LOOP_SESSION_ROOT", "XXN_LOOP_SKILL_ROOTS"}}
    clean_env.update(env)
    prev_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                rc = loop_mod.main(argv)
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestSemVerChangelogAndUpdateCheck(unittest.TestCase):
    def test_semver_parsing_and_ordering_boundaries(self) -> None:
        v310 = update_check.parse_version("v3.1.0")
        v310_plain = update_check.parse_version("3.1.0")
        v320a1 = update_check.parse_version("3.2.0a1")
        v320rc1 = update_check.parse_version("3.2.0-rc.1")
        v320 = update_check.parse_version("3.2.0")
        v3100 = update_check.parse_version("3.10.0")
        self.assertIsNotNone(v310)
        self.assertEqual(v310, v310_plain)
        assert v310 and v320a1 and v320rc1 and v320 and v3100
        self.assertLess(v310, v320a1)
        self.assertLess(v320a1, v320rc1)
        self.assertLess(v320rc1, v320)
        self.assertLess(v320, v3100)

        self.assertTrue(update_check.is_newer_version("3.2.0a1", "3.1.0"))
        self.assertTrue(update_check.is_newer_version("3.2.0", "3.2.0a1"))
        self.assertTrue(update_check.is_newer_version("v3.10.0", "3.2.0"))
        self.assertFalse(update_check.is_newer_version("3.1.0", "v3.1.0"))
        self.assertFalse(update_check.is_newer_version("3.0.9", "3.1.0"))
        self.assertFalse(update_check.is_newer_version("invalid", "3.1.0"))
        for bad in ("", "3.1", "v3", "abc", "3.1.0.4"):
            self.assertIsNone(update_check.parse_version(bad), bad)

    def test_prerelease_semver_total_order_and_changelog_range_regression(self) -> None:
        rc_dot_1 = update_check.parse_version("3.2.0-rc.1")
        rc_1 = update_check.parse_version("3.2.0-rc1")
        assert rc_dot_1 is not None and rc_1 is not None

        self.assertLess(rc_dot_1, rc_1)
        self.assertGreater(rc_1, rc_dot_1)
        self.assertFalse(rc_dot_1 > rc_1)
        self.assertNotEqual(rc_dot_1, rc_1)
        self.assertFalse(update_check.is_newer_version("3.2.0-rc.1", "3.2.0-rc1"))
        self.assertTrue(update_check.is_newer_version("3.2.0-rc1", "3.2.0-rc.1"))

        # Trichotomy & hash/eq consistency across SemVer prerelease variants
        samples = [
            update_check.parse_version(v)
            for v in (
                "3.2.0-1", "3.2.0-2", "3.2.0-10", "3.2.0-alpha", "3.2.0-alpha.1",
                "3.2.0-rc.1", "3.2.0-RC.1", "3.2.0-rc.01", "3.2.0-rc.2", "3.2.0-rc.10",
                "3.2.0-rc1", "3.2.0",
            )
        ]
        parsed = [sv for sv in samples if sv is not None]
        self.assertEqual(len(parsed), len(samples))
        for a in parsed:
            for b in parsed:
                outcomes = [a < b, a == b, a > b]
                self.assertEqual(sum(bool(x) for x in outcomes), 1, f"trichotomy broken for {a!r} vs {b!r}: {outcomes}")
                if a == b:
                    self.assertEqual(hash(a), hash(b), f"hash mismatch for equal SemVer {a!r} vs {b!r}")

        entries = (
            update_check.ReleaseEntry("3.2.0", "2026-12-20", "final", None, "remote_release"),
            update_check.ReleaseEntry("3.2.0-rc1", "2026-12-18", "rc1", None, "remote_release"),
            update_check.ReleaseEntry("3.2.0-rc.1", "2026-12-16", "rc.1", None, "remote_release"),
        )
        self.assertEqual(update_check.filter_releases_range(entries, from_version="3.2.0-rc1", to_version="3.2.0-rc.1"), ())
        self.assertEqual(
            [e.version for e in update_check.filter_releases_range(entries, from_version="3.2.0-rc.1", to_version="3.2.0-rc1")],
            ["3.2.0-rc1"],
        )

        # CLI --changelog --from 3.2.0-rc1 --to 3.2.0-rc.1 must return empty list, never out-of-range 3.2.0-rc.1
        def _rc_releases(_req: Any, timeout: float = 4.0) -> _FakeHttpResponse:
            return _FakeHttpResponse([
                {"tag_name": "v3.2.0-rc1", "draft": False, "prerelease": False, "published_at": "2026-12-18T00:00:00Z", "body": "rc1", "html_url": "https://example.test/rc1"},
                {"tag_name": "v3.2.0-rc.1", "draft": False, "prerelease": False, "published_at": "2026-12-16T00:00:00Z", "body": "rc.1", "html_url": "https://example.test/rc.1"},
            ])

        rc_cl, out_cl, err_cl = _run_installer(
            ["--changelog", "--no-cache", "--from", "3.2.0-rc1", "--to", "3.2.0-rc.1", "--json"],
            env={},
            opener=_rc_releases,
        )
        self.assertEqual(rc_cl, 0, err_cl)
        self.assertEqual(json.loads(out_cl)["releases"], [])

    def test_repo_changelog_and_new_modules_pass_zero_host_binding_check(self) -> None:
        compat_probe_decl = '_COMPAT_SKILL_PARENT_DIRS: tuple[str, ...] = (".claude",)'
        for rel in ("CHANGELOG.md", "src/xxn_lite_loop/update_check.py", "src/xxn_lite_loop/installer.py"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            if rel == "src/xxn_lite_loop/update_check.py":
                self.assertEqual(text.count(compat_probe_decl), 1)
                text = text.replace(compat_probe_decl, "", 1)
            self.assertEqual(check_no_host_or_model_binding(text, label=rel), [], f"{rel} failed Decision #18 check")

        entries = update_check.load_bundled_changelog()
        versions = [e.version for e in entries]
        self.assertIn("4.4.0", versions)
        self.assertIn("4.3.1", versions)
        self.assertIn("4.3.0", versions)
        self.assertIn("4.2.0", versions)
        self.assertIn("4.1.2", versions)
        self.assertIn("4.1.1", versions)
        self.assertIn("4.1.0", versions)
        self.assertIn("4.0.0", versions)
        self.assertIn("3.3.1", versions)
        self.assertIn("3.3.0", versions)
        self.assertIn("3.2.1", versions)
        self.assertIn("3.2.0", versions)
        self.assertIn("3.1.0", versions)
        self.assertIn("3.0.0", versions)
        self.assertEqual(versions[0], "4.5.2")
        self.assertEqual(entries[0].source, "bundled_changelog")
        ranged_441 = update_check.filter_releases_range(entries, from_version="4.4.0", to_version="4.4.1")
        self.assertEqual([e.version for e in ranged_441], ["4.4.1"])
        self.assertIn("增量复验", ranged_441[0].summary_md)
        ranged_440 = update_check.filter_releases_range(entries, from_version="4.3.1", to_version="4.4.0")
        self.assertEqual([e.version for e in ranged_440], ["4.4.0"])
        self.assertIn("follow.mode", ranged_440[0].summary_md)
        ranged_431 = update_check.filter_releases_range(entries, from_version="4.3.0", to_version="4.3.1")
        self.assertEqual([e.version for e in ranged_431], ["4.3.1"])
        self.assertIn("验收环境", ranged_431[0].summary_md)
        ranged_430 = update_check.filter_releases_range(entries, from_version="4.2.0", to_version="4.3.0")
        self.assertEqual([e.version for e in ranged_430], ["4.3.0"])
        self.assertIn("list_loop_issues_by_state", ranged_430[0].summary_md)
        self.assertIn("is_agent", ranged_430[0].summary_md)
        ranged_420 = update_check.filter_releases_range(entries, from_version="4.1.2", to_version="4.2.0")
        self.assertEqual([e.version for e in ranged_420], ["4.2.0"])
        self.assertIn("desktop.v1", ranged_420[0].summary_md)
        self.assertIn("outbound_redact", ranged_420[0].summary_md)
        ranged_412 = update_check.filter_releases_range(entries, from_version="4.1.1", to_version="4.1.2")
        self.assertEqual([e.version for e in ranged_412], ["4.1.2"])
        self.assertIn("allow_offline", ranged_412[0].summary_md)
        self.assertIn("offline_skipped_repos", ranged_412[0].summary_md)
        ranged_411 = update_check.filter_releases_range(entries, from_version="4.1.0", to_version="4.1.1")
        self.assertEqual([e.version for e in ranged_411], ["4.1.1"])
        self.assertIn("hints.local.md", ranged_411[0].summary_md)
        self.assertIn("redact.yaml", ranged_411[0].summary_md)
        ranged_410 = update_check.filter_releases_range(entries, from_version="4.0.0", to_version="4.1.0")
        self.assertEqual([e.version for e in ranged_410], ["4.1.0"])
        self.assertIn("--to-test", ranged_410[0].summary_md)
        self.assertIn("compare_timeout", ranged_410[0].summary_md)
        ranged_400 = update_check.filter_releases_range(entries, from_version="3.3.1", to_version="4.0.0")
        self.assertEqual([e.version for e in ranged_400], ["4.0.0"])
        self.assertIn("loop claim", ranged_400[0].summary_md)
        self.assertIn("loop merge --mainline", ranged_400[0].summary_md)
        self.assertIn("loop close --all-steps", ranged_400[0].summary_md)
        ranged_331 = update_check.filter_releases_range(entries, from_version="3.3.0", to_version="3.3.1")
        self.assertEqual([e.version for e in ranged_331], ["3.3.1"])
        self.assertIn("--adopt-log", ranged_331[0].summary_md)
        self.assertIn("ci_pending_grace_seconds", ranged_331[0].summary_md)
        ranged_330 = update_check.filter_releases_range(entries, from_version="3.2.1", to_version="3.3.0")
        self.assertEqual([e.version for e in ranged_330], ["3.3.0"])
        self.assertIn("host_verified", ranged_330[0].summary_md)
        self.assertIn("delivery_pr", ranged_330[0].summary_md)
        ranged_321 = update_check.filter_releases_range(entries, from_version="3.2.0", to_version="3.2.1")
        self.assertEqual([e.version for e in ranged_321], ["3.2.1"])
        self.assertIn("loop pr create", ranged_321[0].summary_md)
        self.assertIn("--protocol", ranged_321[0].summary_md)
        ranged_320 = update_check.filter_releases_range(entries, from_version="3.1.0", to_version="3.2.0")
        self.assertEqual([e.version for e in ranged_320], ["3.2.0"])
        self.assertIn("loop-install", ranged_320[0].summary_md)
        self.assertIn("loop follow poll", ranged_320[0].summary_md)
        self.assertIn("loop follow fetch-media", ranged_320[0].summary_md)

        sample = (
            "# Changelog\n\n"
            "## [Unreleased]\n- wip\n\n"
            "## [3.3.0] - 2026-12-20\n- third\n\n"
            "## [v3.2.0] - 2026-12-15\n- second\n\n"
            "## [3.1.0] - 2026-12-09\n- first\n"
        )
        parsed = update_check.parse_changelog_md(sample)
        self.assertEqual([e.version for e in parsed], ["3.3.0", "3.2.0", "3.1.0"])
        self.assertEqual([e.version for e in update_check.filter_releases_range(parsed, from_version="3.1.0")], ["3.3.0", "3.2.0"])
        self.assertEqual(
            [e.version for e in update_check.filter_releases_range(parsed, from_version="3.1.0", to_version="3.2.0")],
            ["3.2.0"],
        )
        with self.assertRaises(ValueError):
            update_check.filter_releases_range(parsed, from_version="not-a-version")

    def test_offline_cache_missing_corrupt_stale_and_post_upgrade_clearing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "user-home"
            home.mkdir()
            loop_home = root / "missing-loop-home"
            env = {"HOME": str(home), "USERPROFILE": str(home), "XXN_LOOP_HOME": str(loop_home)}

            # Missing cache -> safe defaults, zero writes
            s_missing = update_check.read_update_summary(loop_home=loop_home, env=env, now=1_700_000_000.0)
            self.assertIsNone(s_missing.latest_version)
            self.assertFalse(s_missing.update_available)
            self.assertTrue(s_missing.cache_stale)
            self.assertFalse(loop_home.exists())
            self.assertEqual(update_check.format_update_notice_lines(s_missing), [])

            # Corrupt cache -> silently ignored, never raises, zero writes
            loop_home.mkdir()
            cache_file = loop_home / update_check.UPDATE_CACHE_FILENAME
            cache_file.write_text("{broken json", encoding="utf-8")
            s_corrupt = update_check.read_update_summary(loop_home=loop_home, env=env, now=1_700_000_000.0)
            self.assertIsNone(s_corrupt.latest_version)
            self.assertFalse(s_corrupt.update_available)
            self.assertEqual(cache_file.read_text(encoding="utf-8"), "{broken json")

            # Valid cache with 3.2.0: stale check + post-upgrade auto-clear
            entries = (
                update_check.ReleaseEntry("3.2.0", "2026-12-15", "- 新特性", "https://example.test/r/3.2.0", "remote_release"),
                update_check.ReleaseEntry("3.1.0", "2026-12-09", "- 当前版", "https://example.test/r/3.1.0", "remote_release"),
            )
            update_check.write_update_cache(entries, loop_home=loop_home, env=env, now=1_700_000_000.0)
            s_fresh = update_check.read_update_summary(loop_home=loop_home, cli_version="3.1.0", env=env, now=1_700_001_000.0)
            self.assertTrue(s_fresh.update_available)
            self.assertFalse(s_fresh.cache_stale)
            self.assertEqual(s_fresh.latest_version, "3.2.0")
            self.assertEqual([e.version for e in s_fresh.releases_since_current], ["3.2.0"])

            s_stale = update_check.read_update_summary(loop_home=loop_home, cli_version="3.1.0", env=env, now=1_700_100_000.0)
            self.assertTrue(s_stale.cache_stale)
            self.assertTrue(s_stale.update_available)

            # Once CLI upgrades to 3.2.0, old cache stops reporting update_available
            s_upgraded = update_check.read_update_summary(loop_home=loop_home, cli_version="3.2.0", env=env, now=1_700_001_000.0)
            self.assertFalse(s_upgraded.update_available)
            self.assertEqual(s_upgraded.releases_since_current, ())
            self.assertEqual(update_check.format_update_notice_lines(s_upgraded), [])

    def test_online_fetch_filters_draft_prerelease_handles_disable_and_errors(self) -> None:
        seen_urls: list[str] = []

        def _ok_opener(req: Any, timeout: float = 4.0) -> _FakeHttpResponse:
            seen_urls.append(req.full_url)
            return _FakeHttpResponse([
                {"tag_name": "v3.3.0-rc.1", "draft": False, "prerelease": True, "published_at": "2026-12-18T00:00:00Z", "body": "pre", "html_url": "https://example.test/pre"},
                {"tag_name": "v3.4.0", "draft": True, "prerelease": False, "published_at": "2026-12-19T00:00:00Z", "body": "draft", "html_url": "https://example.test/draft"},
                {"tag_name": "v3.2.0", "draft": False, "prerelease": False, "published_at": "2026-12-15T08:00:00Z", "body": "- 正式版", "html_url": "https://example.test/v3.2.0"},
                {"tag_name": "v3.1.0", "draft": False, "prerelease": False, "published_at": "2026-12-09T08:00:00Z", "body": "- 旧版", "html_url": "https://example.test/v3.1.0"},
            ])

        entries, warn = update_check.fetch_github_releases(
            opener=_ok_opener,
            env={update_check.ENV_UPDATE_API_URL: "https://api.example.test/releases"},
        )
        self.assertIsNone(warn)
        self.assertEqual(seen_urls, ["https://api.example.test/releases"])
        self.assertEqual([e.version for e in entries], ["3.2.0", "3.1.0"])
        self.assertEqual(entries[0].date, "2026-12-15")

        # XXN_LOOP_NO_UPDATE_CHECK=1 -> zero outbound calls
        called = {"n": 0}

        def _must_not_call(*_a: Any, **_kw: Any) -> Any:
            called["n"] += 1
            raise AssertionError("network must not be called when disabled")

        entries_dis, warn_dis = update_check.fetch_github_releases(
            opener=_must_not_call,
            env={update_check.ENV_NO_UPDATE_CHECK: "1"},
        )
        self.assertEqual(called["n"], 0)
        self.assertEqual(entries_dis, ())
        self.assertIsNotNone(warn_dis)

        # Network error -> graceful warning, never raises
        def _fail_opener(*_a: Any, **_kw: Any) -> Any:
            raise urllib.error.URLError("offline")

        entries_err, warn_err = update_check.fetch_github_releases(opener=_fail_opener, env={})
        self.assertEqual(entries_err, ())
        self.assertIsNotNone(warn_err)
        assert warn_err is not None
        self.assertIn("offline", warn_err)

    def test_skill_drift_detection_all_four_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r_ok = root / "r_ok"
            r_drift = root / "r_drift"
            r_missing = root / "r_missing"
            r_unknown = root / "r_unknown"
            for d in (r_ok / "xxn-lite-loop", r_drift / "xxn-lite-loop", r_unknown / "xxn-lite-loop"):
                d.mkdir(parents=True)
            (r_ok / "xxn-lite-loop" / "SKILL.md").write_text("---\nname: xxn-lite-loop\n---\n\n# xxn-lite-loop (v3.1.0)\n", encoding="utf-8")
            (r_drift / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
            (r_unknown / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop\n", encoding="utf-8")

            drifts = update_check.inspect_skill_drifts([r_ok, r_drift, r_missing, r_unknown], cli_version="3.1.0")
            self.assertEqual([(d.status, d.installed_version) for d in drifts], [
                ("ok", "3.1.0"),
                ("drift", "3.0.0"),
                ("missing", None),
                ("unknown", None),
            ])

            env_multi = {update_check.ENV_SKILL_ROOTS: os.pathsep.join([str(r_ok), str(r_drift)])}
            self.assertEqual(update_check.default_skill_roots(env=env_multi), (r_ok, r_drift))

    def test_default_skill_roots_dual_detection_overrides_and_helper_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_single = root / "home-single"
            home_single.mkdir()
            env_single = {"HOME": str(home_single), "USERPROFILE": str(home_single)}
            self.assertEqual(
                update_check.default_skill_roots(env=env_single),
                (home_single / ".agents" / "skills",),
            )

            home_file = root / "home-file"
            home_file.mkdir()
            (home_file / ".claude").write_text("not a dir\n", encoding="utf-8")
            env_file = {"HOME": str(home_file), "USERPROFILE": str(home_file)}
            self.assertEqual(
                update_check.default_skill_roots(env=env_file),
                (home_file / ".agents" / "skills",),
            )

            home_dual = root / "home-dual"
            (home_dual / ".claude").mkdir(parents=True)
            env_dual = {
                "HOME": str(home_dual),
                "USERPROFILE": str(home_dual),
                "XXN_LOOP_HOME": str(home_dual / ".xxn-loop"),
            }
            expected_dual = (home_dual / ".agents" / "skills", home_dual / ".claude" / "skills")
            self.assertEqual(update_check.default_skill_roots(env=env_dual), expected_dual)

            custom_env_root = root / "env-override"
            env_override = {**env_dual, update_check.ENV_SKILL_ROOTS: str(custom_env_root)}
            self.assertEqual(update_check.default_skill_roots(env=env_override), (custom_env_root,))

            explicit_target = root / "explicit-target"
            rc_t, out_t, err_t = _run_installer(["--target", str(explicit_target), "--json"], env=env_override)
            self.assertEqual(rc_t, 0, err_t)
            self.assertEqual(json.loads(out_t)["targets"], [str(explicit_target)])
            self.assertFalse((home_dual / ".agents" / "skills").exists())
            self.assertFalse((home_dual / ".claude" / "skills").exists())

            rc_d, out_d, err_d = _run_installer(["--with-helper-skills", "--json"], env=env_dual)
            self.assertEqual(rc_d, 0, err_d)
            payload_d = json.loads(out_d)
            self.assertEqual(payload_d["targets"], [str(p) for p in expected_dual])
            scrubbed_d = _scrub_dynamic_skill_roots(out_d, expected_dual)
            self.assertEqual(check_no_host_or_model_binding(scrubbed_d, label="dual install json"), [])
            on_disk_helpers = sorted(
                p.name
                for p in (REPO_ROOT / "src" / "xxn_lite_loop" / "skills").iterdir()
                if p.is_dir() and (p / "SKILL.md").is_file() and p.name not in installer.NATIVE_SKILLS
            )
            self.assertEqual(len(BUNDLED_MIT_SKILLS), 25)
            self.assertEqual(sorted(BUNDLED_MIT_SKILLS), on_disk_helpers)
            for target_root in expected_dual:
                self.assertTrue((target_root / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((target_root / "xxn-lite-loop-help" / "SKILL.md").is_file())
                self.assertTrue((target_root / "xxn-lite-loop-retro" / "SKILL.md").is_file())
                for helper in BUNDLED_MIT_SKILLS:
                    self.assertTrue((target_root / helper / "SKILL.md").is_file(), f"missing {helper} in {target_root}")

    def test_legacy_v2_detection_closure_protected_dirs_and_contract_18(self) -> None:
        self.assertIs(installer._LEGACY_V2_SUBDIRS, update_check.LEGACY_V2_SUBDIRS)
        self.assertEqual(update_check.LEGACY_V2_SUBDIRS, ("references", "scripts", "hooks"))
        self.assertNotEqual(check_no_host_or_model_binding("~/.claude/skills"), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r_unver = root / "legacy-unversioned"
            (r_unver / "xxn-lite-loop" / "references").mkdir(parents=True)
            (r_unver / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop\n", encoding="utf-8")

            r_v300 = root / "legacy-v300"
            (r_v300 / "xxn-lite-loop" / "scripts").mkdir(parents=True)
            (r_v300 / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")

            r_cur = root / "legacy-current"
            (r_cur / "xxn-lite-loop" / "hooks").mkdir(parents=True)
            (r_cur / "xxn-lite-loop" / "SKILL.md").write_text(f"# xxn-lite-loop (v{PKG_VERSION})\n", encoding="utf-8")

            r_noskill = root / "legacy-no-skill-md"
            (r_noskill / "xxn-lite-loop" / "references").mkdir(parents=True)

            drifts = update_check.inspect_skill_drifts([r_unver, r_v300, r_cur, r_noskill], cli_version=PKG_VERSION)
            self.assertEqual(
                [(d.status, d.installed_version, d.legacy_entries, d.manual_cleanup_reason) for d in drifts],
                [
                    ("legacy", None, ("references",), None),
                    ("legacy", "3.0.0", ("scripts",), None),
                    ("legacy", PKG_VERSION, ("hooks",), None),
                    ("legacy", None, ("references",), None),
                ],
            )

            fake_home = root / "home"
            agents_root = fake_home / ".agents" / "skills"
            compat_root = fake_home / ".claude" / "skills"
            for sub in ("references", "scripts", "hooks"):
                (agents_root / "xxn-lite-loop" / sub).mkdir(parents=True)
                (agents_root / "xxn-lite-loop" / sub / "legacy.txt").write_text("old\n", encoding="utf-8")
            (agents_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
            (compat_root / "xxn-lite-loop" / "scripts").mkdir(parents=True)
            (compat_root / "xxn-lite-loop" / "SKILL.md").write_text(f"# xxn-lite-loop (v{PKG_VERSION})\n", encoding="utf-8")
            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
                update_check.ENV_NO_UPDATE_CHECK: "1",
            }
            dyn_roots = update_check.default_skill_roots(env=env)
            self.assertEqual(dyn_roots, (agents_root, compat_root))

            rc_ck_j, out_ck_j, err_ck_j = _run_installer(["--check", "--no-cache", "--json"], env=env)
            self.assertEqual(rc_ck_j, 0, err_ck_j)
            p_ck = json.loads(out_ck_j)
            self.assertEqual([d["status"] for d in p_ck["update_summary"]["skill_drifts"]], ["legacy", "legacy"])
            self.assertIn(f"loop-install --target {agents_root}", p_ck["next_steps"])
            self.assertIn(f"loop-install --target {compat_root}", p_ck["next_steps"])
            self.assertEqual(
                check_no_host_or_model_binding(_scrub_dynamic_skill_roots(out_ck_j, dyn_roots), label="check legacy json"),
                [],
            )

            rc_ck_t, out_ck_t, err_ck_t = _run_installer(["--check", "--no-cache"], env=env)
            self.assertEqual(rc_ck_t, 0, err_ck_t)
            self.assertIn("旧版 v2 残留", out_ck_t)
            self.assertIn(f"loop-install --target {agents_root}", out_ck_t)
            self.assertIn(f"loop-install --target {compat_root}", out_ck_t)
            self.assertNotEqual(check_no_host_or_model_binding(out_ck_t), [])
            self.assertEqual(
                check_no_host_or_model_binding(_scrub_dynamic_skill_roots(out_ck_t, dyn_roots), label="check legacy text"),
                [],
            )

            rc_inst, _, err_inst = _run_installer(["--json"], env=env)
            self.assertEqual(rc_inst, 0, err_inst)
            for target_root in dyn_roots:
                for sub in update_check.LEGACY_V2_SUBDIRS:
                    self.assertFalse((target_root / "xxn-lite-loop" / sub).exists())

            rc_after, out_after, err_after = _run_installer(["--check", "--no-cache", "--json"], env=env)
            self.assertEqual(rc_after, 0, err_after)
            p_after = json.loads(out_after)
            self.assertEqual([d["status"] for d in p_after["update_summary"]["skill_drifts"]], ["ok", "ok"])
            self.assertEqual(p_after["next_steps"], [])

            git_root = root / "protected-git"
            (git_root / "xxn-lite-loop" / ".git").mkdir(parents=True)
            (git_root / "xxn-lite-loop" / "scripts").mkdir(parents=True)
            (git_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")

            git_file_root = root / "protected-git-file"
            (git_file_root / "xxn-lite-loop" / "hooks").mkdir(parents=True)
            (git_file_root / "xxn-lite-loop" / ".git").write_text("gitdir: /tmp/fake-wt\n", encoding="utf-8")
            (git_file_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop\n", encoding="utf-8")

            protected_cases: list[tuple[str, Path, str, str]] = [
                ("git-dir", git_root, "git_checkout", "scripts"),
                ("git-file", git_file_root, "git_checkout", "hooks"),
            ]
            if os.name != "nt":
                sym_root = root / "protected-sym"
                sym_root.mkdir()
                sym_target = root / "sym-real-v2"
                (sym_target / "references").mkdir(parents=True)
                (sym_target / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
                (sym_root / "xxn-lite-loop").symlink_to(sym_target, target_is_directory=True)
                protected_cases.append(("symlink", sym_root, "symlink", "references"))

            for label, prot_root, exp_reason, legacy_sub in protected_cases:
                with self.subTest(protected=label):
                    rc_pi, _, err_pi = _run_installer(["--target", str(prot_root)], env=env)
                    self.assertEqual(rc_pi, 0, err_pi)
                    self.assertIn("WARNING:", err_pi)
                    self.assertTrue((prot_root / "xxn-lite-loop" / legacy_sub).exists())

                    rc_pcj, out_pcj, err_pcj = _run_installer(
                        ["--check", "--no-cache", "--target", str(prot_root), "--json"], env=env
                    )
                    self.assertEqual(rc_pcj, 0, err_pcj)
                    p_pcj = json.loads(out_pcj)
                    drift_item = p_pcj["update_summary"]["skill_drifts"][0]
                    self.assertEqual(drift_item["status"], "legacy")
                    self.assertEqual(drift_item["manual_cleanup_reason"], exp_reason)
                    self.assertEqual(drift_item["legacy_entries"], [legacy_sub])
                    self.assertNotIn(f"loop-install --target {prot_root}", p_pcj["next_steps"])
                    self.assertTrue(any("手动" in step and "不会自动清理" in step for step in p_pcj["next_steps"]), p_pcj["next_steps"])

                    rc_pct, out_pct, err_pct = _run_installer(
                        ["--check", "--no-cache", "--target", str(prot_root)], env=env
                    )
                    self.assertEqual(rc_pct, 0, err_pct)
                    self.assertIn("旧版 v2 残留", out_pct)
                    self.assertIn("安装器不会自动清理", out_pct)
                    self.assertIn("手动", out_pct)
                    self.assertEqual(check_no_host_or_model_binding(out_pct, label=f"check protected {label}"), [])

                    notice_lines = update_check.format_update_notice_lines(p_pcj["update_summary"])
                    self.assertEqual(len(notice_lines), 1)
                    self.assertIn("安装器不会自动覆盖或清理", notice_lines[0])
                    self.assertIn("手动", notice_lines[0])
                    self.assertEqual(check_no_host_or_model_binding(notice_lines[0], label=f"notice {label}"), [])


class TestLoopInstallCLI(unittest.TestCase):
    def test_version_help_dry_run_multi_target_idempotent_v2_cleanup_and_helper_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            t1 = root / "skills-a"
            t2 = root / "skills-b"
            for sub in ("references", "scripts", "hooks"):
                (t1 / "xxn-lite-loop" / sub).mkdir(parents=True)
                (t1 / "xxn-lite-loop" / sub / "old.txt").write_text("legacy\n", encoding="utf-8")
            custom_how = t1 / "how"
            custom_how.mkdir(parents=True)
            (custom_how / "SKILL.md").write_text("USER_CUSTOM_HOW\n", encoding="utf-8")

            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            rc_v, out_v, err_v = _run_installer(["--version"], env=env)
            self.assertEqual(rc_v, 0, err_v)
            self.assertEqual(out_v.strip(), f"xxn-lite-loop {PKG_VERSION}")

            rc_h, out_h, _ = _run_installer(["--help"], env=env)
            self.assertEqual(rc_h, 0)
            self.assertIn(f"额外注册随包 {len(BUNDLED_MIT_SKILLS)} 个辅助技能", out_h)
            self.assertEqual(check_no_host_or_model_binding(out_h, label="loop-install --help"), [])

            # Dry-run writes zero files and preserves legacy dirs
            rc_dry, out_dry, err_dry = _run_installer(
                ["--dry-run", "--with-helper-skills", "--target", str(t1), "--target", str(t2)],
                env=env,
            )
            self.assertEqual(rc_dry, 0, err_dry)
            self.assertIn("[dry-run]", out_dry)
            self.assertEqual(check_no_host_or_model_binding(out_dry, label="dry-run"), [])
            self.assertTrue((t1 / "xxn-lite-loop" / "scripts").is_dir())
            self.assertFalse((t1 / "xxn-lite-loop" / "SKILL.md").exists())
            self.assertFalse(t2.exists())

            hooks = fake_home / ".xxn-loop" / "hooks"
            self.assertFalse(hooks.exists())
            # Real install across two targets + helper skills, then repeat for idempotency
            for _ in range(2):
                rc_go, out_go, err_go = _run_installer(
                    ["--with-helper-skills", "--target", str(t1), "--target", str(t2), "--json"],
                    env=env,
                )
                self.assertEqual(rc_go, 0, err_go)
                payload = json.loads(out_go)
                self.assertTrue(payload["ok"])
                self.assertEqual(check_no_host_or_model_binding(out_go, label="install json"), [])

            for name in ("loop-guard.sh", "loop-guard.ps1"):
                self.assertEqual((hooks / name).read_bytes(), (REPO_ROOT / "src/xxn_lite_loop/hooks" / name).read_bytes())
            for target in (t1, t2):
                self.assertTrue((target / "xxn-lite-loop" / "SKILL.md").is_file())
                self.assertTrue((target / "xxn-lite-loop" / "README.md").is_file())
                self.assertTrue((target / "xxn-lite-loop-help" / "SKILL.md").is_file())
                for helper in BUNDLED_MIT_SKILLS:
                    self.assertTrue((target / helper / "SKILL.md").is_file(), f"missing helper {helper} in {target}")
            for sub in ("references", "scripts", "hooks"):
                self.assertFalse((t1 / "xxn-lite-loop" / sub).exists())
            self.assertEqual((custom_how / "SKILL.md").read_text(encoding="utf-8"), "USER_CUSTOM_HOW\n")

    def test_legacy_loop_help_migration_safety_and_readonly_hardlink_atomic_replace(self) -> None:
        fixture_bytes = (REPO_ROOT / "gate" / "tests" / "fixtures" / "legacy_loop_help_v3_0_0_SKILL.md").read_bytes()
        crlf_bytes = fixture_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            loop_home = fake_home / ".xxn-loop"
            env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home), "XXN_LOOP_HOME": str(loop_home)}

            # 1. Exact LF & CRLF hash matches are cleaned only after xxn-lite-loop-help succeeds
            t_lf = root / "t-lf"
            t_crlf = root / "t-crlf"
            (t_lf / "loop-help").mkdir(parents=True)
            (t_crlf / "loop-help").mkdir(parents=True)
            (t_lf / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            (t_crlf / "loop-help" / "SKILL.md").write_bytes(crlf_bytes)

            rc_d, out_d, err_d = _run_installer(["--dry-run", "--target", str(t_lf), "--target", str(t_crlf)], env=env)
            self.assertEqual(rc_d, 0, err_d)
            self.assertIn("[dry-run] 将清理旧名托管技能目录", out_d)
            self.assertTrue((t_lf / "loop-help").is_dir())
            self.assertTrue((t_crlf / "loop-help").is_dir())

            rc_r, _, err_r = _run_installer(["--target", str(t_lf), "--target", str(t_crlf)], env=env)
            self.assertEqual(rc_r, 0, err_r)
            self.assertFalse((t_lf / "loop-help").exists())
            self.assertFalse((t_crlf / "loop-help").exists())
            self.assertTrue((t_lf / "xxn-lite-loop-help" / "SKILL.md").is_file())
            self.assertTrue((t_crlf / "xxn-lite-loop-help" / "SKILL.md").is_file())

            # 2. Protected non-managed cases must all survive with WARNING
            protected_cases: list[tuple[str, Path, Path]] = []

            t_mod = root / "t-mod"
            (t_mod / "loop-help").mkdir(parents=True)
            p_mod = t_mod / "loop-help" / "SKILL.md"
            p_mod.write_text("# user edited\n", encoding="utf-8")
            protected_cases.append(("modified", t_mod, p_mod))

            t_extra = root / "t-extra"
            (t_extra / "loop-help").mkdir(parents=True)
            (t_extra / "loop-help" / "SKILL.md").write_bytes(fixture_bytes)
            p_extra = t_extra / "loop-help" / "extra.md"
            p_extra.write_text("keep\n", encoding="utf-8")
            protected_cases.append(("extra-file", t_extra, p_extra))

            t_git = root / "t-git"
            (t_git / "loop-help" / ".git").mkdir(parents=True)
            p_git = t_git / "loop-help" / "SKILL.md"
            p_git.write_bytes(fixture_bytes)
            protected_cases.append(("git-checkout", t_git, p_git))

            personal_skills = loop_home / "skills"
            (personal_skills / "loop-help").mkdir(parents=True)
            p_personal = personal_skills / "loop-help" / "SKILL.md"
            p_personal.write_bytes(fixture_bytes)
            protected_cases.append(("personal-override", personal_skills, p_personal))

            if os.name != "nt":
                t_sym = root / "t-sym"
                t_sym.mkdir()
                ext_dir = root / "ext-legacy"
                ext_dir.mkdir()
                p_ext = ext_dir / "SKILL.md"
                p_ext.write_bytes(fixture_bytes)
                (t_sym / "loop-help").symlink_to(ext_dir, target_is_directory=True)
                protected_cases.append(("symlink-dir", t_sym, p_ext))

                # Symlink on new xxn-lite-loop-help -> managed loop-help skips cleanup
                t_skip = root / "t-skip-link"
                (t_skip / "loop-help").mkdir(parents=True)
                p_skip = t_skip / "loop-help" / "SKILL.md"
                p_skip.write_bytes(fixture_bytes)
                (t_skip / "xxn-lite-loop-help").symlink_to(t_skip / "loop-help", target_is_directory=True)
                protected_cases.append(("new-dir-symlink", t_skip, p_skip))

            for label, target_dir, must_survive in protected_cases:
                with self.subTest(case=label):
                    rc_p, _, err_p = _run_installer(["--target", str(target_dir)], env=env)
                    self.assertEqual(rc_p, 0, err_p)
                    self.assertIn("WARNING:", err_p, f"{label} missing WARNING")
                    self.assertTrue(must_survive.exists() or must_survive.is_symlink())
                    self.assertTrue((target_dir / "loop-help").exists() or (target_dir / "loop-help").is_symlink())

            # 3. Read-only hardlinked target replaced atomically without mutating original file
            t_hl = root / "t-hardlink"
            (t_hl / "loop-help").mkdir(parents=True)
            (t_hl / "xxn-lite-loop-help").mkdir(parents=True)
            old_file = t_hl / "loop-help" / "SKILL.md"
            new_file = t_hl / "xxn-lite-loop-help" / "SKILL.md"
            old_file.write_bytes(b"# USER_HARDLINK_ORIGINAL\n")
            os.link(old_file, new_file)
            old_file.chmod(0o444)
            try:
                rc_hl, _, err_hl = _run_installer(["--target", str(t_hl)], env=env)
                self.assertEqual(rc_hl, 0, err_hl)
                self.assertEqual(old_file.read_bytes(), b"# USER_HARDLINK_ORIGINAL\n")
                self.assertIn("name: xxn-lite-loop-help", new_file.read_text(encoding="utf-8"))
                self.assertFalse(os.path.samefile(old_file, new_file))
            finally:
                old_file.chmod(0o644)

    def test_te6_upgrade_timeouts(self):
        for step in range(3):
            calls = []

            def run(cmd, **kwargs):
                calls.append(kwargs.get("timeout"))
                if len(calls) == step + 1:
                    raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.subTest(step=step), tempfile.TemporaryDirectory() as home:
                rc, _, err = _run_installer(["--upgrade"], env={"HOME": home}, runner=run,
                                            which_fn=lambda name: name)
                self.assertEqual(calls, [180, 15, 180][:step + 1])
                self.assertEqual(rc, 1)
                self.assertIn("超时", err)

    def test_check_changelog_and_upgrade_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            loop_home = fake_home / ".xxn-loop"
            skills_root = fake_home / ".agents" / "skills"
            (skills_root / "xxn-lite-loop").mkdir(parents=True)
            (skills_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
            env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home), "XXN_LOOP_HOME": str(loop_home)}

            def _mock_releases(_req: Any, timeout: float = 4.0) -> _FakeHttpResponse:
                return _FakeHttpResponse([
                    {"tag_name": "v99.0.0", "draft": False, "prerelease": False, "published_at": "2026-12-20T00:00:00Z", "body": "- 后续版本特性", "html_url": "https://example.test/v99.0.0"},
                    {"tag_name": "v3.2.0", "draft": False, "prerelease": False, "published_at": "2026-12-09T00:00:00Z", "body": "- 零克隆安装入口与跟进升级", "html_url": "https://example.test/v3.2.0"},
                ])

            # --check --no-cache writes zero cache
            rc_nc, out_nc, err_nc = _run_installer(["--check", "--no-cache", "--json"], env=env, opener=_mock_releases)
            self.assertEqual(rc_nc, 0, err_nc)
            p_nc = json.loads(out_nc)
            self.assertTrue(p_nc["update_summary"]["update_available"])
            self.assertEqual(p_nc["update_summary"]["latest_version"], "99.0.0")
            self.assertEqual(p_nc["update_summary"]["skill_drifts"][0]["status"], "drift")
            self.assertFalse((loop_home / update_check.UPDATE_CACHE_FILENAME).exists())

            # --check writes cache & prints Chinese suggestions
            rc_ck, out_ck, err_ck = _run_installer(["--check"], env=env, opener=_mock_releases)
            self.assertEqual(rc_ck, 0, err_ck)
            self.assertIn("v99.0.0", out_ck)
            self.assertIn("loop-install --changelog", out_ck)
            self.assertIn("loop-install --upgrade --dry-run", out_ck)
            self.assertEqual(check_no_host_or_model_binding(out_ck, label="check text"), [])
            self.assertTrue((loop_home / update_check.UPDATE_CACHE_FILENAME).is_file())

            # --changelog online shows only versions newer than the installed one
            rc_cl, out_cl, err_cl = _run_installer(["--changelog", "--json"], env=env, opener=_mock_releases)
            self.assertEqual(rc_cl, 0, err_cl)
            p_cl = json.loads(out_cl)
            self.assertEqual(p_cl["source"], "remote_release")
            self.assertEqual([r["version"] for r in p_cl["releases"]], ["99.0.0"])

            # --changelog --offline falls back to bundled CHANGELOG.md and shows current version when none newer
            rc_off, out_off, err_off = _run_installer(["--changelog", "--offline", "--json"], env=env)
            self.assertEqual(rc_off, 0, err_off)
            p_off = json.loads(out_off)
            self.assertEqual(p_off["source"], "bundled_changelog")
            self.assertEqual([r["version"] for r in p_off["releases"]], [PKG_VERSION])

            # --changelog network failure falls back to bundled CHANGELOG.md with WARNING
            def _net_err(*_a: Any, **_kw: Any) -> Any:
                raise urllib.error.URLError("dns failed")

            rc_fb, out_fb, err_fb = _run_installer(["--changelog"], env=env, opener=_net_err)
            self.assertEqual(rc_fb, 0)
            self.assertIn("WARNING:", err_fb)
            self.assertIn("随包更新日志", out_fb)
            self.assertEqual(check_no_host_or_model_binding(out_fb, label="changelog fallback"), [])

            # --upgrade --dry-run invokes zero subprocesses and writes zero files
            calls: list[list[str]] = []

            def _fake_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            rc_ud, out_ud, err_ud = _run_installer(
                ["--upgrade", "--dry-run", "--target", str(skills_root), "--with-helper-skills"],
                env=env,
                runner=_fake_runner,
            )
            self.assertEqual(rc_ud, 0, err_ud)
            self.assertEqual(calls, [])
            self.assertIn("uv tool install --force --reinstall", out_ud)
            self.assertEqual(check_no_host_or_model_binding(out_ud, label="upgrade dry-run"), [])

            # --upgrade real with missing uv fails rc=1 cleanly
            rc_nouv, _, err_nouv = _run_installer(
                ["--upgrade"],
                env=env,
                runner=_fake_runner,
                which_fn=lambda _name: None,
            )
            self.assertEqual(rc_nouv, 1)
            self.assertIn("未找到 uv", err_nouv)

            # Empty --target or --source rejected cleanly with rc=1 and zero writes
            rc_bt, _, err_bt = _run_installer(["--target", "  "], env=env)
            self.assertEqual(rc_bt, 1)
            self.assertIn("--target", err_bt)
            rc_bs, _, err_bs = _run_installer(["--upgrade", "--source", "  "], env=env)
            self.assertEqual(rc_bs, 1)
            self.assertIn("--source", err_bs)

            # --upgrade real runs uv then refreshed loop-install with forwarded flags, and clears stale cache
            rc_up, out_up, err_up = _run_installer(
                ["--upgrade", "--source", "dist/pkg.whl", "--target", str(skills_root), "--with-helper-skills", "--json"],
                env=env,
                runner=_fake_runner,
                which_fn=lambda name: f"/fake/bin/{name}",
            )
            self.assertEqual(rc_up, 0, err_up)
            p_up = json.loads(out_up)
            self.assertTrue(p_up["ok"])
            self.assertTrue(p_up["cache_cleared"])
            self.assertEqual(p_up["warnings"], [])
            self.assertIsNone(p_up["sync_report"])
            self.assertIsNone(p_up["upgraded_version"])
            self.assertEqual(calls, [
                ["/fake/bin/uv", "tool", "install", "--force", "--reinstall", "dist/pkg.whl"],
                ["/fake/bin/uv", "tool", "dir", "--bin"],
                ["/fake/bin/loop-install", "--target", str(skills_root), "--with-helper-skills", "--json"],
            ])
            self.assertFalse((loop_home / update_check.UPDATE_CACHE_FILENAME).exists())

    def test_upgrade_prefers_uv_tool_bin_dir_and_warns_on_venv_path_shadowing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            skills_root = root / "skills"
            venv_bin = root / "old-venv" / ("Scripts" if os.name == "nt" else "bin")
            tool_bin = root / "uv-tool-bin"
            venv_bin.mkdir(parents=True)
            tool_bin.mkdir(parents=True)

            exe_suffix = ".exe" if os.name == "nt" else ""
            old_installer = venv_bin / f"loop-install{exe_suffix}"
            old_loop = venv_bin / f"loop{exe_suffix}"
            new_installer = tool_bin / f"loop-install{exe_suffix}"
            new_loop = tool_bin / f"loop{exe_suffix}"
            uv_fake = tool_bin / f"uv{exe_suffix}"
            for bin_path in (old_installer, old_loop, new_installer, new_loop, uv_fake):
                bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                if os.name != "nt":
                    bin_path.chmod(0o755)

            def _make_sync_json(ver: str) -> str:
                return json.dumps({
                    "ok": True,
                    "mode": "install",
                    "dry_run": False,
                    "version": ver,
                    "targets": [str(skills_root)],
                    "actions": [{"kind": "main_skill", "target": str(skills_root / "xxn-lite-loop"), "status": "installed", "detail": f"已注册 xxn-lite-loop -> {skills_root / 'xxn-lite-loop'}"}],
                    "warnings": [],
                }, ensure_ascii=False)

            norm_tool_bin = os.path.normcase(str(tool_bin))
            norm_old_loop = os.path.normcase(str(old_loop))
            norm_new_installer = os.path.normcase(str(new_installer))

            def _norm_calls(recorded: list[list[str]]) -> list[list[str]]:
                return [[os.path.normcase(cmd[0]), *cmd[1:]] if cmd else [] for cmd in recorded]

            # Case 1: UV_TOOL_BIN_DIR set, PATH prepends old venv -> calls tool_bin/loop-install & warns on PATH shadowing
            calls_env: list[list[str]] = []

            def _runner_env(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                calls_env.append(list(cmd))
                if os.path.normcase(cmd[0]) == norm_new_installer:
                    return subprocess.CompletedProcess(cmd, 0, stdout=_make_sync_json("3.1.1"), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            env_shadow = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
                "UV_TOOL_BIN_DIR": str(tool_bin),
                "PATH": os.pathsep.join([str(venv_bin), str(tool_bin)]),
            }
            if os.name == "nt":
                env_shadow["PATHEXT"] = ".EXE;.CMD;.BAT"

            rc_j, out_j, err_j = _run_installer(
                ["--upgrade", "--source", "dist/pkg-3.1.1.whl", "--target", str(skills_root), "--json"],
                env=env_shadow,
                runner=_runner_env,
            )
            self.assertEqual(rc_j, 0, err_j)
            p_j = json.loads(out_j)
            self.assertTrue(p_j["ok"])
            self.assertEqual(p_j["upgraded_version"], "3.1.1")
            self.assertEqual(_norm_calls(calls_env), _norm_calls([
                [str(uv_fake), "tool", "install", "--force", "--reinstall", "dist/pkg-3.1.1.whl"],
                [str(new_installer), "--target", str(skills_root), "--json"],
            ]))
            self.assertTrue(
                any(norm_tool_bin in os.path.normcase(w) and norm_old_loop in os.path.normcase(w) for w in p_j["warnings"]),
                p_j["warnings"],
            )
            self.assertIn("WARNING:", err_j)
            self.assertIn(norm_old_loop, os.path.normcase(err_j))
            self.assertEqual(check_no_host_or_model_binding(out_j, label="upgrade shadow json"), [])
            self.assertEqual(check_no_host_or_model_binding(err_j, label="upgrade shadow stderr"), [])

            # Case 2: UV_TOOL_BIN_DIR unset -> discovers tool_bin via `uv tool dir --bin`, still picks new installer & warns
            calls_dir: list[list[str]] = []

            def _runner_dir(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                calls_dir.append(list(cmd))
                if cmd[1:4] == ["tool", "dir", "--bin"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{tool_bin}\n", stderr="")
                if os.path.normcase(cmd[0]) == norm_new_installer:
                    return subprocess.CompletedProcess(cmd, 0, stdout=_make_sync_json("3.1.1"), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            env_dir = {k: v for k, v in env_shadow.items() if k != "UV_TOOL_BIN_DIR"}
            rc_t, out_t, err_t = _run_installer(
                ["--upgrade", "--source", "dist/pkg-3.1.1.whl", "--target", str(skills_root)],
                env=env_dir,
                runner=_runner_dir,
            )
            self.assertEqual(rc_t, 0, err_t)
            self.assertEqual(_norm_calls(calls_dir), _norm_calls([
                [str(uv_fake), "tool", "install", "--force", "--reinstall", "dist/pkg-3.1.1.whl"],
                [str(uv_fake), "tool", "dir", "--bin"],
                [str(new_installer), "--target", str(skills_root), "--json"],
            ]))
            self.assertIn("WARNING:", err_t)
            self.assertIn(norm_tool_bin, os.path.normcase(err_t))
            self.assertIn(norm_old_loop, os.path.normcase(err_t))
            self.assertIn("v3.1.1", out_t)
            self.assertNotIn('"mode": "install"', out_t)
            self.assertEqual(check_no_host_or_model_binding(out_t, label="upgrade dir text"), [])

            # Case 3: PATH points directly to tool_bin -> zero shadow warnings
            env_clean = {**env_shadow, "PATH": str(tool_bin)}
            rc_c, out_c, err_c = _run_installer(
                ["--upgrade", "--source", "dist/pkg-3.1.1.whl", "--target", str(skills_root), "--json"],
                env=env_clean,
                runner=_runner_env,
            )
            self.assertEqual(rc_c, 0, err_c)
            self.assertEqual(json.loads(out_c)["warnings"], [])
            self.assertEqual(err_c, "")

    def test_upgrade_surfaces_skill_sync_warnings_for_symlink_git_and_non_json_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
            }

            def _inprocess_upgrade_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                if cmd[0].endswith("uv"):
                    if cmd[1:4] == ["tool", "dir", "--bin"]:
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no tool bin")
                    return subprocess.CompletedProcess(cmd, 0, stdout="Installed\n", stderr="")
                rc_sub, sub_out, sub_err = _run_installer(cmd[1:], env=env)
                return subprocess.CompletedProcess(cmd, rc_sub, stdout=sub_out, stderr=sub_err)

            # 1. Symlink main skill directory must stay untouched AND surface WARNING in JSON & text --upgrade
            if os.name != "nt":
                skills_sym = root / "skills-sym"
                skills_sym.mkdir()
                pinned_310 = root / "pinned-v310"
                pinned_310.mkdir()
                pinned_md = pinned_310 / "SKILL.md"
                pinned_md.write_text("# xxn-lite-loop (v3.1.0)\nPINNED_SYMLINK\n", encoding="utf-8")
                (skills_sym / "xxn-lite-loop").symlink_to(pinned_310, target_is_directory=True)

                rc_sj, out_sj, err_sj = _run_installer(
                    ["--upgrade", "--source", "dist/pkg.whl", "--target", str(skills_sym), "--json"],
                    env=env,
                    runner=_inprocess_upgrade_runner,
                    which_fn=lambda name: f"/fake/bin/{name}",
                )
                self.assertEqual(rc_sj, 0, err_sj)
                self.assertTrue((skills_sym / "xxn-lite-loop").is_symlink())
                self.assertEqual(pinned_md.read_text(encoding="utf-8"), "# xxn-lite-loop (v3.1.0)\nPINNED_SYMLINK\n")
                p_sj = json.loads(out_sj)
                self.assertTrue(p_sj["ok"])
                self.assertEqual(p_sj["upgraded_version"], PKG_VERSION)
                self.assertIsInstance(p_sj["sync_report"], dict)
                self.assertTrue(any("符号链接" in w for w in p_sj["warnings"]), p_sj["warnings"])
                self.assertEqual(len(p_sj["warnings"]), len(set(p_sj["warnings"])))
                self.assertIn("WARNING:", err_sj)
                self.assertIn("符号链接", err_sj)

                rc_st, out_st, err_st = _run_installer(
                    ["--upgrade", "--source", "dist/pkg.whl", "--target", str(skills_sym)],
                    env=env,
                    runner=_inprocess_upgrade_runner,
                    which_fn=lambda name: f"/fake/bin/{name}",
                )
                self.assertEqual(rc_st, 0, err_st)
                self.assertIn("WARNING:", err_st)
                self.assertIn("符号链接", err_st)
                self.assertIn("告警", out_st)
                self.assertNotIn('"mode": "install"', out_st)
                self.assertEqual(check_no_host_or_model_binding(out_st, label="upgrade symlink text"), [])
                self.assertEqual(check_no_host_or_model_binding(err_st, label="upgrade symlink stderr"), [])

            # 2. .git checkout in main & help skill dirs records SyncReport warnings AND propagates through --upgrade
            skills_git = root / "skills-git"
            (skills_git / "xxn-lite-loop" / ".git").mkdir(parents=True)
            (skills_git / "xxn-lite-loop" / "SKILL.md").write_text("GIT_CHECKOUT_MAIN\n", encoding="utf-8")
            (skills_git / "xxn-lite-loop-help" / ".git").mkdir(parents=True)
            (skills_git / "xxn-lite-loop-help" / "SKILL.md").write_text("GIT_CHECKOUT_HELP\n", encoding="utf-8")

            rc_gj, out_gj, err_gj = _run_installer(
                ["--upgrade", "--source", "dist/pkg.whl", "--target", str(skills_git), "--json"],
                env=env,
                runner=_inprocess_upgrade_runner,
                which_fn=lambda name: f"/fake/bin/{name}",
            )
            self.assertEqual(rc_gj, 0, err_gj)
            self.assertEqual((skills_git / "xxn-lite-loop" / "SKILL.md").read_text(encoding="utf-8"), "GIT_CHECKOUT_MAIN\n")
            self.assertEqual((skills_git / "xxn-lite-loop-help" / "SKILL.md").read_text(encoding="utf-8"), "GIT_CHECKOUT_HELP\n")
            p_gj = json.loads(out_gj)
            self.assertEqual(len([w for w in p_gj["warnings"] if "Git 检出" in w]), 2, p_gj["warnings"])
            self.assertIn("WARNING:", err_gj)

            # 3. Non-JSON subprocess output safely falls back while still propagating stderr WARNING lines
            def _non_json_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                if cmd[0].endswith("uv"):
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="plain sync ok\n", stderr="WARNING: 自定义同步告警\n",
                )

            rc_nj, out_nj, err_nj = _run_installer(
                ["--upgrade", "--source", "dist/pkg.whl", "--target", str(skills_git), "--json"],
                env=env,
                runner=_non_json_runner,
                which_fn=lambda name: f"/fake/bin/{name}",
            )
            self.assertEqual(rc_nj, 0, err_nj)
            p_nj = json.loads(out_nj)
            self.assertIsNone(p_nj["sync_report"])
            self.assertIsNone(p_nj["upgraded_version"])
            self.assertEqual(p_nj["sync_stdout"], "plain sync ok")
            self.assertEqual(p_nj["warnings"], ["自定义同步告警"])
            self.assertIn("WARNING: 自定义同步告警", err_nj)


class TestLoopVersionAndHelpUpdateSummary(unittest.TestCase):
    def test_te5_version_skips_patrol_probe(self):
        with tempfile.TemporaryDirectory() as home:
            proc = subprocess.run(
                [sys.executable, "-X", "importtime", "-m", "xxn_lite_loop", "--version"],
                cwd=home, env={**os.environ, "PYTHONPATH": str(SRC_DIR), "XXN_LOOP_HOME": home},
                capture_output=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(b"xxn_lite_loop.loop", proc.stderr)
            self.assertNotIn(b"xxn_lite_loop.patrol_probe", proc.stderr)

    def test_loop_version_and_loop_help_readonly_update_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            loop_home = root / "loop-home"
            work = root / "work"
            work.mkdir()
            env = {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(loop_home),
            }

            rc_ver, out_ver, err_ver = _run_loop(["--version"], cwd=work, env=env)
            self.assertEqual(rc_ver, 0, err_ver)
            self.assertEqual(out_ver.strip(), f"xxn-lite-loop {PKG_VERSION}")

            # 1. No cache & no skill drift -> zero notice lines, zero writes
            rc_j1, out_j1, err_j1 = _run_loop(["help", "--json"], cwd=work, env=env)
            self.assertEqual(rc_j1, 0, err_j1)
            p1 = json.loads(out_j1)
            self.assertEqual(p1["schema_version"], 1)
            self.assertEqual(p1["update_summary"]["current_version"], PKG_VERSION)
            self.assertFalse(p1["update_summary"]["update_available"])
            self.assertFalse(loop_home.exists())

            rc_t1, out_t1, err_t1 = _run_loop(["help"], cwd=work, env=env)
            self.assertEqual(rc_t1, 0, err_t1)
            self.assertNotIn("提示：发现新版本", out_t1)
            self.assertNotIn("主技能版本", out_t1)
            self.assertFalse(loop_home.exists())

            # 2. Cached newer version + drifted skill -> surfaced in JSON & text with byte-level zero writes
            skills_root = fake_home / ".agents" / "skills"
            (skills_root / "xxn-lite-loop").mkdir(parents=True)
            (skills_root / "xxn-lite-loop" / "SKILL.md").write_text("# xxn-lite-loop (v3.0.0)\n", encoding="utf-8")
            loop_home.mkdir()
            cache_file = update_check.write_update_cache(
                (update_check.ReleaseEntry("99.0.0", "2026-12-20", "- 新特性", "https://example.test/v99.0.0", "remote_release"),),
                loop_home=loop_home,
                env=env,
            )
            assert cache_file is not None
            before_bytes = cache_file.read_bytes()
            before_files = sorted(p.relative_to(loop_home).as_posix() for p in loop_home.rglob("*"))

            rc_j2, out_j2, err_j2 = _run_loop(["help", "--json"], cwd=work, env=env)
            self.assertEqual(rc_j2, 0, err_j2)
            p2 = json.loads(out_j2)
            self.assertEqual(p2["schema_version"], 1)
            self.assertTrue(p2["update_summary"]["update_available"])
            self.assertEqual(p2["update_summary"]["latest_version"], "99.0.0")
            self.assertEqual(p2["update_summary"]["skill_drifts"][0]["status"], "drift")

            rc_t2, out_t2, err_t2 = _run_loop(["help"], cwd=work, env=env)
            self.assertEqual(rc_t2, 0, err_t2)
            self.assertIn("提示：发现新版本 v99.0.0", out_t2)
            self.assertIn("主技能版本（v3.0.0）与当前命令行版本", out_t2)
            scrubbed = out_t2.replace(str(root), "<TMP>").replace(str(root.resolve()), "<TMP>")
            self.assertEqual(check_no_host_or_model_binding(scrubbed, label="loop help update notice"), [])

            # Byte-level zero writes asserted
            self.assertEqual(cache_file.read_bytes(), before_bytes)
            self.assertEqual(sorted(p.relative_to(loop_home).as_posix() for p in loop_home.rglob("*")), before_files)
            self.assertEqual(list(work.iterdir()), [])

    def test_check_and_notice_quote_target_paths_with_spaces(self) -> None:
        import shlex

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spaced_root = root / "Application Support" / "my skills"
            legacy_main = spaced_root / "xxn-lite-loop"
            (legacy_main / "references").mkdir(parents=True)
            (legacy_main / "SKILL.md").write_text("# xxn-lite-loop\n", encoding="utf-8")
            env = {
                **os.environ,
                "HOME": str(root / "home"),
                "USERPROFILE": str(root / "home"),
                "XXN_LOOP_HOME": str(root / ".xxn-loop"),
                "XXN_LOOP_NO_UPDATE_CHECK": "1",
            }
            expected_cmd = update_check.format_install_target_command(str(spaced_root))
            self.assertNotEqual(expected_cmd, f"loop-install --target {spaced_root}")

            rc_chk, out_chk, err_chk = _run_installer(
                ["--check", "--no-cache", "--json", "--target", str(spaced_root)],
                env=env,
            )
            self.assertEqual(rc_chk, 0, err_chk)
            payload = json.loads(out_chk)
            self.assertEqual(payload["update_summary"]["skill_drifts"][0]["status"], "legacy")
            self.assertIn(expected_cmd, payload["next_steps"])

            notices = update_check.format_update_notice_lines(payload["update_summary"])
            self.assertTrue(any(expected_cmd in line for line in notices), notices)

            if os.name == "nt":
                self.assertEqual(expected_cmd, f'loop-install --target "{spaced_root}"')
                cli_args = ["--target", str(spaced_root)]
            else:
                tokens = shlex.split(expected_cmd, posix=True)
                self.assertEqual(tokens[0], "loop-install")
                cli_args = tokens[1:]
            rc_fix, out_fix, err_fix = _run_installer(cli_args, env=env)
            self.assertEqual(rc_fix, 0, err_fix + out_fix)
            self.assertFalse((legacy_main / "references").exists())

            rc_after, out_after, err_after = _run_installer(
                ["--check", "--no-cache", "--json", "--target", str(spaced_root)],
                env=env,
            )
            self.assertEqual(rc_after, 0, err_after)
            self.assertEqual(json.loads(out_after)["update_summary"]["skill_drifts"][0]["status"], "ok")

    def test_wheel_installed_loop_install_and_loop_version_work_without_repo(self) -> None:
        uv_bin = shutil.which("uv")
        if uv_bin is None:
            self.skipTest("uv binary not on PATH")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheel_dir = root / "dist"
            venv_dir = root / "venv"
            fake_home = root / "home"
            fake_home.mkdir()
            target_skills = root / "installed-skills"

            built = subprocess.run(
                [uv_bin, "build", "--wheel", "--offline", "--out-dir", str(wheel_dir)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            whls = sorted(wheel_dir.glob("xxn_lite_loop-*.whl"))
            self.assertEqual(len(whls), 1, whls)

            mk = subprocess.run(
                [uv_bin, "venv", "--offline", "--python", sys.executable, str(venv_dir)],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(mk.returncode, 0, mk.stderr)

            venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            venv_py = venv_bin / ("python.exe" if os.name == "nt" else "python")
            inst = subprocess.run(
                [uv_bin, "pip", "install", "--offline", "--no-deps", "--python", str(venv_py), str(whls[0])],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(inst.returncode, 0, inst.stderr)

            loop_bin = venv_bin / ("loop.exe" if os.name == "nt" else "loop")
            installer_bin = venv_bin / ("loop-install.exe" if os.name == "nt" else "loop-install")
            self.assertTrue(loop_bin.is_file(), f"Missing console script: {loop_bin}")
            self.assertTrue(installer_bin.is_file(), f"Missing console script: {installer_bin}")

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XXN_LOOP_HOME": str(fake_home / ".xxn-loop"),
                "PYTHONUTF8": "1",
            }
            v_loop = subprocess.run([str(loop_bin), "--version"], cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(v_loop.returncode, 0, v_loop.stderr)
            self.assertEqual(v_loop.stdout.strip(), f"xxn-lite-loop {PKG_VERSION}")

            v_inst = subprocess.run([str(installer_bin), "--target", str(target_skills), "--json"], cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(v_inst.returncode, 0, v_inst.stderr)
            self.assertTrue(json.loads(v_inst.stdout)["ok"])
            self.assertTrue((target_skills / "xxn-lite-loop" / "SKILL.md").is_file())
            self.assertTrue((target_skills / "xxn-lite-loop" / "README.md").is_file())
            self.assertTrue((target_skills / "xxn-lite-loop-help" / "SKILL.md").is_file())

            v_log = subprocess.run([str(installer_bin), "--changelog", "--offline", "--json"], cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(v_log.returncode, 0, v_log.stderr)
            log_payload = json.loads(v_log.stdout)
            self.assertEqual(log_payload["source"], "bundled_changelog")
            self.assertEqual([r["version"] for r in log_payload["releases"]], [PKG_VERSION])


if __name__ == "__main__":
    unittest.main()
