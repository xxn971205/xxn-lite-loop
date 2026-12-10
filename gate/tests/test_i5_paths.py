from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import paths as paths_mod  # noqa: E402
from xxn_lite_loop import schema as schema_mod  # noqa: E402
from xxn_lite_loop.forge import ForgeAuthError  # noqa: E402
from xxn_lite_loop.paths import (  # noqa: E402
    active_loop_home,
    canonicalize_posix_path,
    classify_loop_workdir,
    is_path_within_session_root,
    normalize_windows_abs_path,
    parse_loop_workdir,
    require_partner_or_outside_permission,
    to_windows_extended_path,
)
from xxn_lite_loop.schema import ValidationError  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import (  # noqa: E402
    CommitStageError,
    _require_workdir_ctx,
    _sync_labels_and_ledger,
    _try_nonfatal_sync,
)


def _create_windows_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"mklink /J failed: stdout={res.stdout!r} stderr={res.stderr!r}")


def _remove_windows_junction(link: Path) -> None:
    if os.path.lexists(link):
        os.rmdir(link)


class TestSchemaReexports(unittest.TestCase):
    def test_schema_reexports_all_paths_symbols_and_keeps_os_module(self) -> None:
        required = (
            "WINDOWS_RESERVED_NAMES",
            "ILLEGAL_FS_SEGMENT_CHARS",
            "WIN_DRIVE_RE",
            "WIN_EXT_DRIVE_RE",
            "WIN_EXT_UNC_RE",
            "WIN_UNC_RE",
            "WIN_USERPROFILE_RE",
            "DELIVERY_SUBSTAGE_RE",
            "FIX_BATCH_RE",
            "FIX_BATCH_CI_RE",
            "is_delivery_substage",
            "is_fix_batch_unit",
            "unit_to_session_role",
            "_is_windows_reserved_name",
            "_is_valid_fs_segment",
            "encode_unit_dir_segment",
            "decode_unit_dir_segment",
            "encode_repo_path",
            "decode_repo_path",
            "parse_issue_workdir_slug",
            "WorkdirContext",
            "WorkdirClassification",
            "resolve_ctx_unit_against_briefs",
            "is_windows_style_path",
            "_strip_win_ext_prefix",
            "normalize_windows_abs_path",
            "_normalize_userprofile_subpath",
            "to_windows_extended_path",
            "canonicalize_posix_path",
            "_resolve_loop_home",
            "active_loop_home",
            "_extract_loop_rel_with_platform",
            "parse_loop_workdir",
            "classify_loop_workdir",
            "is_cwd_within_brief_workdir",
            "is_cwd_within_exact_loop_home",
            "is_path_within_session_root",
            "require_partner_or_outside_permission",
        )
        for name in required:
            self.assertTrue(hasattr(paths_mod, name), f"paths.py missing {name}")
        for name in ("DELIVERY_SUBSTAGE_RE", "is_delivery_substage", "is_fix_batch_unit", "unit_to_session_role"):
            self.assertIs(getattr(schema_mod, name), getattr(paths_mod, name))


class TestPosixAndMacOSPaths(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX symlink and root tests")
    def test_posix_symlink_escape_and_cross_role_session_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "LoopHome"
            partner_dir = home / "roles" / "搭档"
            work_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            outside_dir = root / "OutsideDir"
            partner_dir.mkdir(parents=True)
            work_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)

            sym_escape = partner_dir / "escape"
            sym_escape.symlink_to(outside_dir)

            sym_cross_role = work_dir / "to_partner"
            sym_cross_role.symlink_to(partner_dir)

            sub_real = work_dir / "src"
            sub_real.mkdir()
            sym_inside = work_dir / "src_link"
            sym_inside.symlink_to(sub_real)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)

                self.assertIsNone(parse_loop_workdir(str(sym_escape)))
                cls_escape = classify_loop_workdir(str(sym_escape))
                self.assertEqual(cls_escape.state, "outside_loop_home")
                self.assertIsNone(cls_escape.context)
                with self.assertRaises(ValidationError):
                    _require_workdir_ctx(str(sym_escape))

                ctx_raw = parse_loop_workdir(str(sym_cross_role))
                self.assertIsNotNone(ctx_raw)
                assert ctx_raw is not None
                self.assertEqual(ctx_raw.role, "搭档")

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_dir)}):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(sym_cross_role))
                    ok, _, _, _ = is_path_within_session_root(str(sym_cross_role), str(work_dir))
                    self.assertFalse(ok)

                    ctx_in = _require_workdir_ctx(str(sym_inside))
                    self.assertEqual(ctx_in.role, "阶段")
                    self.assertEqual(ctx_in.unit_id, "3.1")

    @unittest.skipIf(os.name == "nt", "POSIX literal backslash directory test")
    def test_posix_literal_backslash_dir_cannot_spoof_role_or_session_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "LoopHome"
            partner_dir = home / "roles" / "搭档"
            spoof_sibling = root / r"LoopHome\roles\搭档"
            spoof_inside_home = home / r"roles\搭档"
            spoof_child = partner_dir / r"sub\nested"
            for d in (partner_dir, spoof_sibling, spoof_inside_home, spoof_child):
                d.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                self.assertIsNone(parse_loop_workdir(str(spoof_sibling)))
                self.assertEqual(classify_loop_workdir(str(spoof_sibling)).state, "outside_loop_home")
                self.assertIsNone(parse_loop_workdir(str(spoof_inside_home)))
                self.assertEqual(classify_loop_workdir(str(spoof_inside_home)).state, "in_loop_home_invalid_role")
                self.assertIsNone(parse_loop_workdir(str(spoof_child)))
                self.assertEqual(classify_loop_workdir(str(spoof_child)).state, "in_loop_home_invalid_role")
                for bad in (spoof_sibling, spoof_inside_home, spoof_child):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(bad))
                    with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(partner_dir)}):
                        ok, _, _, _ = is_path_within_session_root(str(bad), str(partner_dir))
                        self.assertFalse(ok)
                        with self.assertRaises(ValidationError):
                            _require_workdir_ctx(str(bad))

    @unittest.skipIf(os.name == "nt", "POSIX path tests")
    def test_posix_reject_bare_root_and_relative_home_and_classify_three_states(self) -> None:
        for bad_home in ("/", "/.", "/..", "///", "relative/loop", "./loop", "../loop", "  /tmp/loop", "/tmp/loop "):
            with self.subTest(bad_home=bad_home), mock.patch.dict(os.environ, {"XXN_LOOP_HOME": bad_home}):
                with self.assertRaises(ValueError):
                    active_loop_home()
                self.assertIsNone(parse_loop_workdir("/roles/搭档"))
                with self.assertRaises(ValueError):
                    classify_loop_workdir("/roles/搭档")

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": ""}):
            resolved = active_loop_home()
            self.assertTrue(resolved.endswith("/.xxn-loop"))

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": "/loop"}):
            self.assertTrue(active_loop_home().endswith("/loop"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "LoopHome"
            partner_dir = home / "roles" / "搭档"
            unknown_dir = home / "scratch"
            outside_dir = root / "other"
            partner_dir.mkdir(parents=True)
            unknown_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                c_out = classify_loop_workdir(str(outside_dir))
                self.assertEqual(c_out.state, "outside_loop_home")
                self.assertIsNone(c_out.context)
                self.assertIsNone(c_out.rel_path)

                c_root = classify_loop_workdir(str(home))
                self.assertEqual(c_root.state, "in_loop_home_invalid_role")
                self.assertIsNone(c_root.context)
                self.assertEqual(c_root.rel_path, "")

                c_unk = classify_loop_workdir(str(unknown_dir))
                self.assertEqual(c_unk.state, "in_loop_home_invalid_role")
                self.assertIsNone(c_unk.context)
                self.assertEqual(c_unk.rel_path, "scratch")

                c_bad_seg = classify_loop_workdir(str(partner_dir / "con.txt"))
                self.assertEqual(c_bad_seg.state, "in_loop_home_invalid_role")
                self.assertIsNone(c_bad_seg.context)
                self.assertIsNone(parse_loop_workdir(str(partner_dir / "con.txt")))

                c_ok = classify_loop_workdir(str(partner_dir))
                self.assertEqual(c_ok.state, "valid_role")
                self.assertIsNotNone(c_ok.context)
                assert c_ok.context is not None
                self.assertEqual(c_ok.context.role, "搭档")
                self.assertEqual(c_ok.rel_path, "roles/搭档")

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS on-disk casing test")
    def test_macos_apfs_on_disk_casing_without_lowercasing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "LoopHomeMixed"
            partner_dir = home / "roles" / "搭档"
            work_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            partner_dir.mkdir(parents=True)
            work_dir.mkdir(parents=True)

            upper_partner = home / "ROLES" / "搭档"
            if not upper_partner.exists():
                self.skipTest("Volume is case-sensitive")

            canon = canonicalize_posix_path(str(upper_partner))
            self.assertIn("LoopHomeMixed", canon)
            self.assertTrue(canon.endswith("/roles/搭档"))
            self.assertNotEqual(canon, canon.lower())

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                ctx_p = parse_loop_workdir(str(upper_partner))
                self.assertIsNotNone(ctx_p)
                assert ctx_p is not None
                self.assertEqual(ctx_p.role, "搭档")
                self.assertEqual(ctx_p.rel_path, "roles/搭档")

                upper_work = home / "WORK" / "TEAM+API-1" / "3.1#1" / "TEAM+API"
                ctx_w = parse_loop_workdir(str(upper_work))
                self.assertIsNotNone(ctx_w)
                assert ctx_w is not None
                self.assertEqual(ctx_w.role, "阶段")
                self.assertEqual(ctx_w.rel_path, "work/team+api-1/3.1#1/team+api")
                self.assertEqual(ctx_w.issue_ref, "team/api#1")

    def test_require_partner_or_outside_permission_shared_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "LoopHome"
            partner_dir = home / "roles" / "搭档"
            stage_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            outside_dir = root / "outside"
            for d in (partner_dir, stage_dir, outside_dir):
                d.mkdir(parents=True)

            base_env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
            base_env["XXN_LOOP_HOME"] = str(home)
            self.assertEqual(
                require_partner_or_outside_permission(action_label="demo", cwd=str(outside_dir), env=base_env),
                "outside_loop_home",
            )
            self.assertEqual(
                require_partner_or_outside_permission(action_label="demo", cwd=str(partner_dir), env=base_env),
                "搭档",
            )
            with self.assertRaises(ValidationError):
                require_partner_or_outside_permission(
                    action_label="demo", cwd=str(stage_dir), env=base_env, error_cls=ValidationError
                )
            with self.assertRaises(ValidationError):
                require_partner_or_outside_permission(
                    action_label="demo",
                    cwd=str(outside_dir),
                    env={**base_env, "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                    error_cls=ValidationError,
                )
            with self.assertRaisesRegex(ValidationError, "XXN_LOOP_HOME"):
                require_partner_or_outside_permission(
                    action_label="demo",
                    cwd=str(outside_dir),
                    env={"XXN_LOOP_HOME": "", "XXN_LOOP_SESSION_ROOT": str(stage_dir)},
                    error_cls=ValidationError,
                )

            with mock.patch.dict(
                os.environ,
                {"XXN_LOOP_HOME": r"C:\Users\Alice\.xxn-loop", "USERPROFILE": "relative/bad/path"},
                clear=False,
            ):
                logical = parse_loop_workdir(r"%USERPROFILE%\.xxn-loop\roles\搭档", allow_tilde_logical=True)
                self.assertIsNotNone(logical)
                assert logical is not None
                self.assertEqual(logical.role, "搭档")
                self.assertIsNone(parse_loop_workdir(r"%USERPROFILE%\.xxn-loop\roles\搭档", allow_tilde_logical=False))


class TestWindowsPathsCrossPlatformAndNative(unittest.TestCase):
    def test_windows_drive_unc_extended_accept_and_reject_matrix(self) -> None:
        realpath_ctx = (
            mock.patch.object(paths_mod.os.path, "realpath", side_effect=lambda p: p)
            if os.name == "nt"
            else nullcontext()
        )
        with realpath_ctx:
            for good_home, sample_cwd, expected_role in (
                (r"D:\loop", r"\\?\D:\loop\roles\搭档", "搭档"),
                (r"\\?\C:\Loop", r"C:\Loop\roles\调度", "调度"),
                (r"//server/share/loop", r"\\?\UNC\SERVER\Share\loop\roles\巡检", "巡检"),
                (r"\\?\UNC\server\share\loop", r"\\server\share\loop\work\team+api-2\3.1#1\team+api", "阶段"),
                ("C:\\\u0130\\loop", "C:\\\u0130\\loop\\roles\\搭档", "搭档"),
                ("\\\\server\\share\\\u0130\\loop", "\\\\SERVER\\SHARE\\\u0130\\loop\\roles\\巡检", "巡检"),
            ):
                with self.subTest(good_home=good_home, sample_cwd=sample_cwd):
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": good_home}):
                        resolved = active_loop_home()
                        self.assertTrue(bool(resolved))
                        ctx = parse_loop_workdir(sample_cwd)
                        self.assertIsNotNone(ctx)
                        assert ctx is not None
                        self.assertEqual(ctx.role, expected_role)
                        self.assertTrue(ctx.is_windows)

            rejected_homes = (
                "D:",
                r"\\?\D:",
                r"C:roles\搭档",
                r"\\.\C:\loop",
                "//./C:/loop",
                "//?/C:/loop",
                "C:\\",
                "C:/",
                "\\\\?\\C:\\",
                r"C:\a\..",
                r"\\server\share",
                "//server/share",
                r"\\?\UNC\server\share",
                r"\\server\share\a\..",
                "/",
                "///",
                "/a/..",
            )
            for bad_home in rejected_homes:
                with self.subTest(bad_home=bad_home), mock.patch.dict(os.environ, {"XXN_LOOP_HOME": bad_home}):
                    with self.assertRaises(ValueError):
                        active_loop_home()

            with mock.patch.object(paths_mod.os, "name", "nt"), mock.patch.object(
                paths_mod.os.path, "realpath", return_value="C:\\"
            ):
                for win_slash_root in ("/", "/a/..", "/link-to-drive-root"):
                    with self.subTest(win_slash_root=win_slash_root), mock.patch.dict(
                        os.environ, {"XXN_LOOP_HOME": win_slash_root}
                    ):
                        with self.assertRaises(ValueError):
                            active_loop_home()

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Loop"}):
                for bad_cwd in (
                    "D:",
                    r"\\?\D:",
                    r"C:roles\搭档",
                    r"\\.\C:\Loop\roles\搭档",
                    "//./C:/Loop/roles/搭档",
                    r"C:\Loop\roles\搭档\CON",
                    r"C:\Loop\roles\搭档\con.txt",
                    r"C:\Loop\roles\搭档\bad.",
                    r"C:\Loop\roles\搭档\bad ",
                ):
                    with self.subTest(bad_cwd=bad_cwd):
                        self.assertIsNone(parse_loop_workdir(bad_cwd))

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": "/tmp/loop"}):
                self.assertIsNone(parse_loop_workdir("//./C:/loop/roles/搭档"))
                self.assertIsNone(parse_loop_workdir("//?/C:/loop/roles/搭档"))
                self.assertEqual(classify_loop_workdir("//./C:/loop/roles/搭档").state, "outside_loop_home")

            for bad_ext in ("D:", r"C:roles\搭档", r"\\.\C:\loop", "//./C:/loop"):
                with self.subTest(bad_ext=bad_ext), self.assertRaises(ValueError):
                    to_windows_extended_path(bad_ext)

    def test_windows_nt_realpath_order_preserves_extended_prefix_and_long_paths_mocked(self) -> None:
        seen_calls: list[str] = []

        def fake_realpath(p: str) -> str:
            seen_calls.append(p)
            return p

        long_sub = "\\".join([f"seg{i:02d}_" + "a" * 30 for i in range(9)])
        long_path = f"C:\\Loop\\work\\team+api-1\\3.1#1\\team+api\\{long_sub}"
        self.assertGreater(len(long_path), 260)

        with mock.patch.object(paths_mod.os, "name", "nt"), mock.patch.object(
            paths_mod.os.path, "realpath", side_effect=fake_realpath
        ):
            seen_calls.clear()
            out1 = normalize_windows_abs_path(r"\\?\C:\Loop\roles\..\roles\搭档")
            self.assertEqual(out1, "C:/Loop/roles/搭档")
            self.assertEqual(seen_calls, [r"\\?\C:\Loop\roles\搭档"])

            seen_calls.clear()
            out1_unc = normalize_windows_abs_path(r"\\?\UNC\server\share\loop\roles\..\roles\巡检")
            self.assertEqual(out1_unc, "//server/share/loop/roles/巡检")
            self.assertEqual(seen_calls, [r"\\?\UNC\server\share\loop\roles\巡检"])

            seen_calls.clear()
            out2 = normalize_windows_abs_path(long_path)
            self.assertIsNotNone(out2)
            assert out2 is not None
            self.assertTrue(out2.startswith("C:/Loop/work/team+api-1/3.1#1/team+api/"))
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[0].startswith("\\\\?\\C:\\"))

            long_unc = f"\\\\server\\share\\loop\\work\\team+api-1\\3.1#1\\team+api\\{long_sub}"
            seen_calls.clear()
            out2_unc = normalize_windows_abs_path(long_unc)
            self.assertIsNotNone(out2_unc)
            assert out2_unc is not None
            self.assertTrue(out2_unc.startswith("//server/share/loop/work/team+api-1/3.1#1/team+api/"))
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[0].startswith("\\\\?\\UNC\\server\\share\\"))

            retry_calls: list[str] = []

            def flaky_realpath(p: str) -> str:
                retry_calls.append(p)
                if not p.startswith("\\\\?\\"):
                    raise OSError("path too long after junction expansion")
                return r"\\?\C:\Loop\roles\搭档"

            with mock.patch.object(paths_mod.os.path, "realpath", side_effect=flaky_realpath):
                out3 = normalize_windows_abs_path(r"C:\Loop\short_junc")
                self.assertEqual(out3, "C:/Loop/roles/搭档")
                self.assertEqual(retry_calls, [r"C:\Loop\short_junc", r"\\?\C:\Loop\short_junc"])

    @unittest.skipUnless(os.name == "nt", "Native Windows NTFS junction and >260 char long path tests")
    def test_native_windows_ntfs_junction_and_long_path_resolution(self) -> None:
        tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_obj.cleanup)
        root = Path(tmp_obj.name)
        home = root / "LoopHome"
        partner_dir = home / "roles" / "搭档"
        work_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
        outside_dir = root / "Outside"
        partner_dir.mkdir(parents=True)
        work_dir.mkdir(parents=True)
        outside_dir.mkdir(parents=True)

        junc_valid = root / "junc_to_partner"
        _create_windows_junction(junc_valid, partner_dir)
        self.addCleanup(_remove_windows_junction, junc_valid)

        junc_escape = partner_dir / "junc_escape"
        _create_windows_junction(junc_escape, outside_dir)
        self.addCleanup(_remove_windows_junction, junc_escape)

        junc_cross = work_dir / "junc_to_partner"
        _create_windows_junction(junc_cross, partner_dir)
        self.addCleanup(_remove_windows_junction, junc_cross)

        deep_rel_parts = [f"d{i:02d}_" + ("x" * 35) for i in range(8)]
        deep_win_path = os.path.join(str(work_dir), *deep_rel_parts)
        self.assertGreater(len(deep_win_path), 260)
        os.makedirs(to_windows_extended_path(deep_win_path), exist_ok=True)
        for depth in range(1, len(deep_rel_parts) + 1):
            target_dir = to_windows_extended_path(os.path.join(str(work_dir), *deep_rel_parts[:depth]))
            self.addCleanup(lambda p=target_dir: os.rmdir(p) if os.path.lexists(p) else None)

        junc_work = root / "junc_work"
        _create_windows_junction(junc_work, work_dir)
        self.addCleanup(_remove_windows_junction, junc_work)

        deep_via_junc = os.path.join(str(junc_work), *deep_rel_parts)
        self.assertGreater(len(deep_via_junc), 260)

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)

            ctx_valid = parse_loop_workdir(str(junc_valid))
            self.assertIsNotNone(ctx_valid)
            assert ctx_valid is not None
            self.assertEqual(ctx_valid.role, "搭档")
            self.assertTrue(ctx_valid.is_windows)

            self.assertIsNone(parse_loop_workdir(str(junc_escape)))
            self.assertEqual(classify_loop_workdir(str(junc_escape)).state, "outside_loop_home")
            with self.assertRaises(ValidationError):
                _require_workdir_ctx(str(junc_escape))

            with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_dir)}):
                with self.assertRaises(ValidationError):
                    _require_workdir_ctx(str(junc_cross))

            for candidate in (
                to_windows_extended_path(deep_win_path),
                deep_win_path,
                to_windows_extended_path(deep_via_junc),
                deep_via_junc,
            ):
                with self.subTest(candidate_len=len(candidate)):
                    ctx_long = parse_loop_workdir(candidate)
                    self.assertIsNotNone(ctx_long)
                    assert ctx_long is not None
                    self.assertEqual(ctx_long.role, "阶段")
                    self.assertEqual(ctx_long.unit_id, "3.1")
                    self.assertEqual(ctx_long.attempt, 1)
                    self.assertEqual(ctx_long.issue_ref, "team/api#1")
                    self.assertEqual(ctx_long.part_repo, "team/api")
                    self.assertTrue(ctx_long.rel_path.endswith(deep_rel_parts[-1]))


class TestSessionRootTightening(unittest.TestCase):
    def test_session_root_bidirectional_tightening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ".xxn-loop"
            partner_dir = home / "roles" / "搭档"
            work_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
            work_pkg = work_dir / "pkg"
            work_pkg_sub = work_pkg / "sub"
            sibling_repo = home / "work" / "team+api-1" / "3.1#1" / "team+api2"
            outside_dir = root / "outside"
            for d in (partner_dir, work_pkg_sub, sibling_repo, outside_dir):
                d.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}, clear=False):
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                ctx = _require_workdir_ctx(str(work_dir))
                self.assertEqual(ctx.role, "阶段")

                for bad_root in (
                    "",
                    "   ",
                    f" {work_dir}",
                    f"{work_dir} ",
                    "work/team+api-1/3.1#1/team+api",
                    "~/.xxn-loop/roles/搭档",
                    r"%USERPROFILE%\.xxn-loop\roles\搭档",
                    str(outside_dir),
                    str(home),
                ):
                    with self.subTest(bad_root=bad_root), mock.patch.dict(
                        os.environ, {"XXN_LOOP_SESSION_ROOT": bad_root}
                    ):
                        with self.assertRaises(ValidationError):
                            _require_workdir_ctx(str(work_dir))

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_dir)}):
                    self.assertEqual(_require_workdir_ctx(str(work_dir)).role, "阶段")
                    self.assertEqual(_require_workdir_ctx(str(work_pkg_sub)).role, "阶段")

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_pkg)}):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(work_dir))

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_dir)}):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(partner_dir))

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(work_dir)}):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(sibling_repo))

                with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": str(partner_dir)}):
                    with self.assertRaises(ValidationError):
                        _require_workdir_ctx(str(outside_dir))

    def test_session_root_windows_case_insensitive_simulation(self) -> None:
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / "Loop"
                root_dir = home / "work" / "team+api-1" / "3.1#1" / "team+api"
                sub_dir = root_dir / "src"
                partner_dir = home / "roles" / "搭档"
                sub_dir.mkdir(parents=True)
                partner_dir.mkdir(parents=True)
                sub_alias = to_windows_extended_path(
                    str(home).lower() + r"\WORK\TEAM+API-1\3.1#1\TEAM+API\src"
                )
                with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(home)}):
                    ok_sub, cwd_ctx, root_ctx, err = is_path_within_session_root(sub_alias, str(root_dir))
                    self.assertTrue(ok_sub, err)
                    assert cwd_ctx is not None and root_ctx is not None
                    self.assertEqual(cwd_ctx.role, "阶段")
                    self.assertEqual(root_ctx.role, "阶段")

                    ok_cross, _, _, _ = is_path_within_session_root(str(partner_dir), str(root_dir))
                    self.assertFalse(ok_cross)
            return

        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Loop"}):
            root_w = r"C:\Loop\work\team+api-1\3.1#1\team+api"
            sub_w = r"\\?\c:\loop\WORK\TEAM+API-1\3.1#1\TEAM+API\src"
            partner_w = r"C:\Loop\roles\搭档"

            ok_sub, cwd_ctx, root_ctx, err = is_path_within_session_root(sub_w, root_w)
            self.assertTrue(ok_sub, err)
            assert cwd_ctx is not None and root_ctx is not None
            self.assertEqual(cwd_ctx.role, "阶段")
            self.assertEqual(root_ctx.role, "阶段")

            ok_cross, _, _, _ = is_path_within_session_root(partner_w, root_w)
            self.assertFalse(ok_cross)

    def test_session_root_windows_per_dir_case_sensitive_physical_identity(self) -> None:
        class _FakeStat:
            def __init__(self, ino: int) -> None:
                self.st_dev = 7
                self.st_ino = ino

        inodes: dict[str, _FakeStat] = {
            r"C:\Loop": _FakeStat(1),
            r"C:\Loop\roles": _FakeStat(2),
            r"C:\Loop\roles\搭档": _FakeStat(3),
            r"C:\Loop\roles\搭档\API": _FakeStat(10),
            r"C:\Loop\roles\搭档\API\sub": _FakeStat(11),
            r"C:\Loop\roles\搭档\api": _FakeStat(20),
            r"C:\Loop\roles\搭档\api\sub": _FakeStat(21),
            r"C:\Loop\ROLES\搭档\API": _FakeStat(10),
        }

        def fake_lstat(p: str) -> _FakeStat:
            if p not in inodes:
                raise FileNotFoundError(p)
            return inodes[p]

        with (
            mock.patch.object(paths_mod.os, "name", "nt"),
            mock.patch.object(paths_mod.os.path, "realpath", side_effect=lambda p: p),
            mock.patch.object(paths_mod.os, "lstat", side_effect=fake_lstat),
            mock.patch.object(
                paths_mod.os.path,
                "samestat",
                side_effect=lambda a, b: a.st_dev == b.st_dev and a.st_ino == b.st_ino,
            ),
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": r"C:\Loop"}),
        ):
            root_api = r"C:\Loop\roles\搭档\API"
            ok_distinct, _, _, _ = is_path_within_session_root(r"C:\Loop\roles\搭档\api", root_api)
            self.assertFalse(ok_distinct)

            ok_distinct_sub, _, _, _ = is_path_within_session_root(r"C:\Loop\roles\搭档\api\sub", root_api)
            self.assertFalse(ok_distinct_sub)

            ok_alias, _, _, err_alias = is_path_within_session_root(r"C:\Loop\ROLES\搭档\API", root_api)
            self.assertTrue(ok_alias, err_alias)

            ok_real_sub, _, _, err_sub = is_path_within_session_root(r"C:\Loop\roles\搭档\API\sub", root_api)
            self.assertTrue(ok_real_sub, err_sub)

            inodes.pop(r"C:\Loop\roles\搭档\API")
            inodes.pop(r"C:\Loop\roles\搭档\API\sub")
            inodes.pop(r"C:\Loop\ROLES\搭档\API")
            ok_missing_root, _, _, _ = is_path_within_session_root(r"C:\Loop\roles\搭档\api", root_api)
            self.assertFalse(ok_missing_root)
            with mock.patch.dict(os.environ, {"XXN_LOOP_SESSION_ROOT": root_api}):
                with self.assertRaises(ValidationError):
                    _require_workdir_ctx(r"C:\Loop\roles\搭档\api")


class TestCmdSyncI5PermissionClosure(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".xxn-loop"
        self.partner_dir = self.home / "roles" / "搭档"
        self.dispatch_dir = self.home / "roles" / "调度"
        self.patrol_dir = self.home / "roles" / "巡检"
        self.stage_dir = self.home / "work" / "o+r-1" / "1#1" / "o+r"
        self.fix_dir = self.home / "work" / "o+r-1" / "3.修-B1#1" / "o+r"
        self.ruling_dir = self.home / "work" / "o+r-1" / "裁决+p1#1" / "o+r"
        self.follow_dir = self.home / "work" / "o+r-1" / "跟进#1" / "o+r"
        self.retro_dir = self.home / "work" / "o+r-1" / "6#1" / "o+r"
        self.outside_dir = self.root / "outside"
        for d in (
            self.partner_dir,
            self.dispatch_dir,
            self.patrol_dir,
            self.stage_dir,
            self.fix_dir,
            self.ruling_dir,
            self.follow_dir,
            self.retro_dir,
            self.outside_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config = {"owner": "alice", "repos": ["o/r"]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.wl_path = self.home / "write-log.jsonl"

        intake_md = self.root / "intake.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - o/r\n---\n需求正文\n", encoding="utf-8")
        rc, out, err = self._run_cli(
            ["new", "--repo", "o/r", "--title", "SyncAuth", "--file", str(intake_md)],
            cwd=self.partner_dir,
        )
        self.assertEqual(rc, 0, err)
        self.issue_ref = json.loads(out)["issue"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        env_updates = {"XXN_LOOP_HOME": str(self.home)}
        if extra_env:
            env_updates.update(extra_env)
        try:
            os.chdir(cwd)
            with mock.patch.dict(os.environ, env_updates, clear=False):
                if extra_env is None or "XXN_LOOP_SESSION_ROOT" not in extra_env:
                    os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_normal_sync_allows_only_partner_and_dispatch_and_rejects_others_with_zero_writes(self) -> None:
        for role_dir in (self.partner_dir, self.dispatch_dir):
            rc, out, err = self._run_cli(["sync", "--issue", self.issue_ref], cwd=role_dir)
            self.assertEqual(rc, 0, f"expected sync ok in {role_dir}: {err}")
            self.assertEqual(json.loads(out)["synced"], [self.issue_ref])

        forge = FakeForge(self.store_path)
        forge.update_issue(self.issue_ref, labels=["loop", "loop:drift-sentinel"])
        issue_before = forge.get_issue(self.issue_ref)
        comments_before = json.dumps(issue_before["comments"], ensure_ascii=False, sort_keys=True)
        labels_before = list(issue_before["labels"])
        self.assertIn("loop:drift-sentinel", labels_before)
        wl_before = self.wl_path.read_text(encoding="utf-8")

        disallowed_dirs = (
            ("阶段", self.stage_dir),
            ("修复", self.fix_dir),
            ("裁决", self.ruling_dir),
            ("跟进", self.follow_dir),
            ("复盘", self.retro_dir),
            ("巡检", self.patrol_dir),
            ("loop_home外", self.outside_dir),
        )
        for label, bad_dir in disallowed_dirs:
            with self.subTest(role=label):
                rc, _, err = self._run_cli(["sync", "--issue", self.issue_ref], cwd=bad_dir)
                self.assertEqual(rc, 1, f"{label} should be rejected")
                self.assertIn("I5", err)
                fresh = FakeForge(self.store_path).get_issue(self.issue_ref)
                self.assertEqual(fresh["labels"], labels_before)
                self.assertEqual(
                    json.dumps(fresh["comments"], ensure_ascii=False, sort_keys=True),
                    comments_before,
                )
                self.assertEqual(self.wl_path.read_text(encoding="utf-8"), wl_before)

        rc_cd, _, err_cd = self._run_cli(
            ["sync", "--issue", self.issue_ref],
            cwd=self.partner_dir,
            extra_env={"XXN_LOOP_SESSION_ROOT": str(self.stage_dir)},
        )
        self.assertEqual(rc_cd, 1)
        self.assertIn("I5", err_cd)
        self.assertEqual(FakeForge(self.store_path).get_issue(self.issue_ref)["labels"], labels_before)

        if os.name != "nt":
            spoof_dir = self.root / r".xxn-loop\roles\搭档"
            spoof_dir.mkdir(parents=True, exist_ok=True)
            rc_bs, _, err_bs = self._run_cli(["sync", "--issue", self.issue_ref], cwd=spoof_dir)
            self.assertEqual(rc_bs, 1)
            self.assertIn("I5", err_bs)
            self.assertEqual(FakeForge(self.store_path).get_issue(self.issue_ref)["labels"], labels_before)

    def test_cleanup_obsolete_prs_allows_only_dispatch(self) -> None:
        rc_ok, out_ok, err_ok = self._run_cli(
            ["sync", "--issue", self.issue_ref, "--cleanup-obsolete-prs"],
            cwd=self.dispatch_dir,
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(json.loads(out_ok)["synced"], [self.issue_ref])

        for bad_dir in (self.partner_dir, self.stage_dir, self.patrol_dir, self.outside_dir):
            with self.subTest(bad_dir=bad_dir):
                rc, _, err = self._run_cli(
                    ["sync", "--issue", self.issue_ref, "--cleanup-obsolete-prs"],
                    cwd=bad_dir,
                )
                self.assertEqual(rc, 1)
                self.assertIn("I5", err)

    def test_derived_sync_warning_copy_specifies_partner_or_dispatch(self) -> None:
        forge = FakeForge(self.store_path)
        wl = JsonlWriteLogStore(self.wl_path)
        with (
            mock.patch.object(forge, "update_comment", side_effect=ForgeAuthError("403 ledger forbidden")),
            mock.patch.object(forge, "add_comment", side_effect=ForgeAuthError("403 ledger forbidden")),
            mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}),
        ):
            with self.assertRaises(CommitStageError) as cm:
                _sync_labels_and_ledger(forge, self.issue_ref, "alice", write_log=wl)
            self.assertIn("搭档或调度", cm.exception.recovery)
            self.assertIn(f"`loop sync --issue {self.issue_ref}`", cm.exception.recovery)

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                warn_msg = _try_nonfatal_sync(forge, self.issue_ref, "alice", write_log=wl)
            self.assertIsNotNone(warn_msg)
            assert warn_msg is not None
            self.assertIn("搭档或调度", warn_msg)
            self.assertIn(f"`loop sync --issue {self.issue_ref}`", warn_msg)

    @unittest.skipIf(sys.platform != "darwin", "macOS F_GETPATH canonicalize_posix_path parity")
    def test_macos_canonicalize_posix_path_f_getpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mixed = root / "MiXeD_Dir" / "SubDir"
            mixed.mkdir(parents=True)
            case_sensitive = not os.path.lexists(root / "mixed_dir")
            real_mixed = paths_mod.canonicalize_posix_path(str(mixed))
            self.assertTrue(real_mixed.endswith("/MiXeD_Dir/SubDir"), real_mixed)

            # Existing path + nonexistent tail (case-folded lookup only on case-insensitive volume)
            probe_tail = (
                str(mixed / "NewTail" / "Leaf")
                if case_sensitive
                else str(root / "mixed_dir" / "subdir" / "NewTail" / "Leaf")
            )
            canon_tail = paths_mod.canonicalize_posix_path(probe_tail)
            self.assertEqual(canon_tail, f"{real_mixed}/NewTail/Leaf")

            # Symlink target resolution + casing
            target_file = mixed / "CaMeL.txt"
            target_file.write_text("ok", encoding="utf-8")
            link_path = root / "LinkToCamel"
            os.symlink(target_file, link_path)
            link_probe = str(link_path) if case_sensitive else str(root / "linktocamel")
            self.assertEqual(
                paths_mod.canonicalize_posix_path(link_probe),
                f"{real_mixed}/CaMeL.txt",
            )

            # FIFO does not block (O_NONBLOCK)
            fifo_path = mixed / "NamedPipe"
            os.mkfifo(fifo_path)
            fifo_probe = str(fifo_path) if case_sensitive else str(root / "mixed_dir" / "subdir" / "namedpipe")
            self.assertEqual(
                paths_mod.canonicalize_posix_path(fifo_probe),
                f"{real_mixed}/NamedPipe",
            )

            # Zero stale cross-call caching: recreate directory with different casing
            recreate = root / "ReCreate_A"
            recreate.mkdir()
            first_probe = str(recreate) if case_sensitive else str(root / "recreate_a")
            first = paths_mod.canonicalize_posix_path(first_probe)
            self.assertTrue(first.endswith("/ReCreate_A"), first)
            recreate.rmdir()
            recreate_b = root / "recreate_A"
            recreate_b.mkdir()
            second_probe = str(recreate_b) if case_sensitive else str(root / "RECREATE_A")
            second = paths_mod.canonicalize_posix_path(second_probe)
            self.assertTrue(second.endswith("/recreate_A"), second)

            # Traverse-only (0o111) and unreadable (0o000) Loop home with mismatched casing stays fail-closed
            if not case_sensitive:
                loop_home = root / "loop-home"
                stage_dir = loop_home / "work" / "team+api-1" / "3.1#1" / "team+api"
                stage_dir.mkdir(parents=True)
                alias_home = root / "LOOP-HOME"
                self.assertTrue(os.path.samefile(loop_home, alias_home))
                real_loop_home = paths_mod.canonicalize_posix_path(str(loop_home))

                os.chmod(loop_home, 0o111)
                try:
                    self.assertEqual(paths_mod.canonicalize_posix_path(str(alias_home)), real_loop_home)
                    env_111 = {
                        **os.environ,
                        "XXN_LOOP_HOME": str(alias_home),
                        "XXN_LOOP_SESSION_ROOT": str(stage_dir),
                    }
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(alias_home)}, clear=False):
                        cls_stage = classify_loop_workdir(str(stage_dir))
                    self.assertEqual(cls_stage.state, "valid_role")
                    self.assertIsNotNone(cls_stage.context)
                    assert cls_stage.context is not None
                    self.assertEqual(cls_stage.context.role, "阶段")
                    with self.assertRaises(ValidationError):
                        require_partner_or_outside_permission(
                            action_label="demo",
                            cwd=str(stage_dir),
                            env=env_111,
                            error_cls=ValidationError,
                        )
                finally:
                    os.chmod(loop_home, 0o700)

                os.chmod(loop_home, 0o000)
                try:
                    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(alias_home)}, clear=False):
                        cls_zero = classify_loop_workdir(str(loop_home))
                    self.assertEqual(cls_zero.state, "in_loop_home_invalid_role")
                finally:
                    os.chmod(loop_home, 0o700)


if __name__ == "__main__":
    unittest.main()
