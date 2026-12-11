"""Unit tests for Issue #11 Phase 1 (PR 1A): two-factor XXN_LOOP_DRILL_SCOPE identity boundary."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import paths as paths_mod  # noqa: E402
from xxn_lite_loop.forge_factory import MultiRepoForge  # noqa: E402
from xxn_lite_loop.schema import ValidationError, parse_comment_record  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore  # noqa: E402
from xxn_lite_loop.write_ops import (  # noqa: E402
    _resolve_partner_confirm_by,
    record_entry,
)


def _create_loop_dirs(loop_home: Path, issue_slug: str = "owner+drill-repo-1", repo_slug: str = "owner+drill-repo") -> dict[str, Path]:
    dirs = {
        "partner": loop_home / "roles" / "搭档",
        "dispatch": loop_home / "roles" / "调度",
        "patrol": loop_home / "roles" / "巡检",
        "stage": loop_home / "work" / issue_slug / "1#1" / repo_slug,
        "follow": loop_home / "work" / issue_slug / "跟进#1" / repo_slug,
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def _seed_issue_with_ask(
    forge: FakeForge,
    wl: JsonlWriteLogStore,
    config: dict[str, object],
    repo: str,
    *,
    dispatch_dir: Path,
    loop_home: Path,
) -> tuple[str, str]:
    issue = forge.create_issue(
        repo=repo,
        title=f"Drill Scope Test {repo}",
        body="test demand",
        assignee=str(config["owner"]),
        labels=["loop"],
    )
    issue_ref = issue["ref"]
    ask_key = "ask:开干:1"
    partner_dir = loop_home / "roles" / "搭档"
    partner_dir.mkdir(parents=True, exist_ok=True)
    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}, clear=False):
        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
        os.environ.pop("XXN_LOOP_DRILL_SCOPE", None)
        record_entry(
            forge,
            dict(config),
            issue_ref,
            "intake",
            {
                "key": "intake",
                "owner": str(config["owner"]),
                "source": "用户",
                "repos": [repo],
                "brought": {"需求说明": "test demand", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            },
            "需求登记",
            cwd=str(partner_dir),
            skip_sync=True,
            write_log=wl,
        )
        record_entry(
            forge,
            dict(config),
            issue_ref,
            "ask",
            {"key": ask_key, "stage": "1", "topic": "开干"},
            "请确认开干",
            cwd=str(dispatch_dir),
            skip_sync=True,
            write_log=wl,
        )
    return issue_ref, ask_key


class TestDrillIdentityScope(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.drill_home = self.root / "drill-loop-home"
        self.daily_home = self.root / "daily-loop-home"
        self.outside_dir = self.root / "outside"
        self.outside_dir.mkdir(parents=True)

        self.drill_dirs = _create_loop_dirs(self.drill_home)
        self.daily_dirs = _create_loop_dirs(self.daily_home)

        self.store_path = self.root / "store.json"
        self.forge = FakeForge(self.store_path)
        self.drill_wl = JsonlWriteLogStore(self.drill_home / "write-log.jsonl")
        self.daily_wl = JsonlWriteLogStore(self.daily_home / "write-log.jsonl")
        self.config: dict[str, object] = {"owner": "alice", "repos": ["owner/drill-repo", "owner/prod-repo"]}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _confirm(
        self,
        issue_ref: str,
        ask_key: str,
        *,
        cwd: Path,
        loop_home: Path,
        wl: JsonlWriteLogStore,
        drill_scope: str | None = None,
        session_root: str | None = None,
        config: dict[str, object] | None = None,
        allow_auto_pref: bool = False,
        confirm_key: str = "confirm:开干:1",
    ) -> dict[str, object]:
        env_updates = {"XXN_LOOP_HOME": str(loop_home)}
        if drill_scope is not None:
            env_updates["XXN_LOOP_DRILL_SCOPE"] = drill_scope
        if session_root is not None:
            env_updates["XXN_LOOP_SESSION_ROOT"] = session_root
        with mock.patch.dict(os.environ, env_updates, clear=False):
            if session_root is None:
                os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            if drill_scope is None:
                os.environ.pop("XXN_LOOP_DRILL_SCOPE", None)
            return record_entry(
                self.forge,
                dict(self.config if config is None else config),
                issue_ref,
                "confirm",
                {"key": confirm_key, "refs": [ask_key], "decision": "同意"},
                "同意开干",
                cwd=str(cwd),
                allow_auto_pref=allow_auto_pref,
                skip_sync=True,
                write_log=wl,
            )

    def test_positive_isolated_home_and_repo_sets_simulated_user(self) -> None:
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        res = self._confirm(
            issue_ref,
            ask_key,
            cwd=self.drill_dirs["partner"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=f"{self.drill_home}|owner/drill-repo",
        )
        self.assertEqual(res["record"]["by"], "模拟用户")
        persisted = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(persisted["by"], "模拟用户")

        # Exact-case repo matching with leading-zero issue number normalization; different repo casing fails closed
        env_exact = {
            "XXN_LOOP_HOME": str(self.drill_home),
            "XXN_LOOP_DRILL_SCOPE": f"{self.drill_home}|owner/drill-repo",
        }
        self.assertEqual(
            _resolve_partner_confirm_by(str(self.drill_dirs["partner"]), "owner/drill-repo#01", env=env_exact),
            "模拟用户",
        )
        env_wrong_case = {
            "XXN_LOOP_HOME": str(self.drill_home),
            "XXN_LOOP_DRILL_SCOPE": f"{self.drill_home}|Owner/Drill-Repo",
        }
        self.assertEqual(
            _resolve_partner_confirm_by(str(self.drill_dirs["partner"]), "owner/drill-repo#01", env=env_wrong_case),
            "用户",
        )

        # macOS APFS case-insensitive path casing alignment
        if sys.platform == "darwin":
            upper_partner = self.drill_home / "ROLES" / "搭档"
            if upper_partner.exists():
                upper_home = str(self.drill_home).upper()
                if Path(upper_home).exists():
                    env_case = {
                        "XXN_LOOP_HOME": str(self.drill_home),
                        "XXN_LOOP_DRILL_SCOPE": f"{upper_home}|owner/drill-repo",
                    }
                    self.assertEqual(
                        _resolve_partner_confirm_by(str(upper_partner), issue_ref, env=env_case),
                        "模拟用户",
                    )

    def test_positive_symlink_partner_dir_and_gitlab_multilevel_group(self) -> None:
        gl_ref, gl_ask = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            {"owner": "alice", "repos": ["group/sub/drill"]},
            "group/sub/drill",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        gl_res = self._confirm(
            gl_ref,
            gl_ask,
            cwd=self.drill_dirs["partner"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=f"{self.drill_home}|group/sub/drill",
            confirm_key="confirm:开干:gl",
        )
        self.assertEqual(gl_res["record"]["by"], "模拟用户")

        if os.name != "nt":
            sym_partner = self.root / "partner-link"
            sym_partner.symlink_to(self.drill_dirs["partner"])
            sym_home = self.root / "drill-home-link"
            sym_home.symlink_to(self.drill_home)

            issue_ref, ask_key = _seed_issue_with_ask(
                self.forge,
                self.drill_wl,
                self.config,
                "owner/drill-repo",
                dispatch_dir=self.drill_dirs["dispatch"],
                loop_home=self.drill_home,
            )
            sym_res = self._confirm(
                issue_ref,
                ask_key,
                cwd=sym_partner,
                loop_home=self.drill_home,
                wl=self.drill_wl,
                drill_scope=f"{sym_home}|owner/drill-repo",
                confirm_key="confirm:开干:sym",
            )
            self.assertEqual(sym_res["record"]["by"], "模拟用户")

    def test_counterexample_cross_repo_no_leakage(self) -> None:
        prod_ref, prod_ask = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/prod-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        res = self._confirm(
            prod_ref,
            prod_ask,
            cwd=self.drill_dirs["partner"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=f"{self.drill_home}|owner/drill-repo",
        )
        self.assertEqual(res["record"]["by"], "用户")
        persisted_prod = parse_comment_record(self.forge.get_issue(prod_ref)["comments"][-1])
        self.assertIsNotNone(persisted_prod)
        assert persisted_prod is not None
        self.assertEqual(persisted_prod["by"], "用户")

    def test_counterexample_cross_loop_home_no_leakage(self) -> None:
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.daily_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.daily_dirs["dispatch"],
            loop_home=self.daily_home,
        )
        res = self._confirm(
            issue_ref,
            ask_key,
            cwd=self.daily_dirs["partner"],
            loop_home=self.daily_home,
            wl=self.daily_wl,
            drill_scope=f"{self.drill_home}|owner/drill-repo",
        )
        self.assertEqual(res["record"]["by"], "用户")
        persisted_daily = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted_daily)
        assert persisted_daily is not None
        self.assertEqual(persisted_daily["by"], "用户")

        # Direct check: active_loop_home matches scope_home, but cwd is in another loop_home or symlink escape
        env_matching_home = {
            "XXN_LOOP_HOME": str(self.drill_home),
            "XXN_LOOP_DRILL_SCOPE": f"{self.drill_home}|owner/drill-repo",
        }
        self.assertEqual(
            _resolve_partner_confirm_by(str(self.daily_dirs["partner"]), issue_ref, env=env_matching_home),
            "用户",
        )
        if os.name != "nt":
            sym_escape = self.drill_dirs["partner"] / "escape"
            sym_escape.symlink_to(self.outside_dir)
            self.assertEqual(
                _resolve_partner_confirm_by(str(sym_escape), issue_ref, env=env_matching_home),
                "用户",
            )

    def test_counterexample_legacy_config_drill_and_malformed_scope_and_prefix_collision(self) -> None:
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        legacy_cfg = {"owner": "alice", "repos": ["owner/drill-repo"], "drill": True}
        res_legacy = self._confirm(
            issue_ref,
            ask_key,
            cwd=self.drill_dirs["partner"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=None,
            config=legacy_cfg,
            confirm_key="confirm:开干:legacy",
        )
        self.assertEqual(res_legacy["record"]["by"], "用户")

        extra_ref, extra_ask = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            {"owner": "alice", "repos": ["owner/drill-repo-extra"]},
            "owner/drill-repo-extra",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        res_prefix = self._confirm(
            extra_ref,
            extra_ask,
            cwd=self.drill_dirs["partner"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=f"{self.drill_home}|owner/drill-repo",
            config={"owner": "alice", "repos": ["owner/drill-repo-extra"], "drill": True},
            confirm_key="confirm:开干:prefix",
        )
        self.assertEqual(res_prefix["record"]["by"], "用户")

        malformed_scopes = (
            "",
            str(self.drill_home),
            f"{self.drill_home}|owner/drill-repo|extra",
            "|owner/drill-repo",
            f"{self.drill_home}|",
            f" {self.drill_home}|owner/drill-repo",
            f"{self.drill_home} |owner/drill-repo",
            f"{self.drill_home}| owner/drill-repo",
            f"{self.drill_home}|owner/drill-repo ",
            "relative/drill-home|owner/drill-repo",
            "./drill-home|owner/drill-repo",
            "~/drill-home|owner/drill-repo",
            "/|owner/drill-repo",
            r"C:\|owner/drill-repo",
            f"{self.drill_home}-extra|owner/drill-repo",
            f"{self.drill_home}|drill-repo",
            f"{self.drill_home}|owner/drill-repo#1",
            f"{self.drill_home}|owner//drill-repo",
            f"{self.drill_home}|/owner/drill-repo",
            f"{self.drill_home}|owner/drill-repo/",
            f"{self.drill_home}|owner/..",
            f"{self.drill_home}|owner/drill repo",
        )
        for bad_scope in malformed_scopes:
            with self.subTest(bad_scope=bad_scope):
                env = {"XXN_LOOP_HOME": str(self.drill_home), "XXN_LOOP_DRILL_SCOPE": bad_scope}
                self.assertEqual(
                    _resolve_partner_confirm_by(str(self.drill_dirs["partner"]), issue_ref, env=env),
                    "用户",
                )

        valid_env = {
            "XXN_LOOP_HOME": str(self.drill_home),
            "XXN_LOOP_DRILL_SCOPE": f"{self.drill_home}|owner/drill-repo",
        }
        for bad_ref in (
            "",
            "owner/drill-repo",
            "owner/drill-repo#abc",
            "owner/drill-repo#0",
            "owner/drill-repo#1#2",
            " owner/drill-repo#1",
            "owner/drill-repo#1 ",
        ):
            with self.subTest(bad_ref=bad_ref):
                self.assertEqual(
                    _resolve_partner_confirm_by(str(self.drill_dirs["partner"]), bad_ref, env=valid_env),
                    "用户",
                )

    def test_counterexample_non_partner_i5_reject_and_dispatch_auto_pref_preserved(self) -> None:
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        matching_scope = f"{self.drill_home}|owner/drill-repo"

        for label, bad_dir in (
            ("阶段", self.drill_dirs["stage"]),
            ("跟进", self.drill_dirs["follow"]),
            ("巡检", self.drill_dirs["patrol"]),
            ("调度无auto_pref", self.drill_dirs["dispatch"]),
            ("根目录外", self.outside_dir),
        ):
            with self.subTest(role=label):
                with self.assertRaises(ValidationError) as ctx:
                    self._confirm(
                        issue_ref,
                        ask_key,
                        cwd=bad_dir,
                        loop_home=self.drill_home,
                        wl=self.drill_wl,
                        drill_scope=matching_scope,
                        allow_auto_pref=False,
                        confirm_key=f"confirm:开干:{label}",
                    )
                self.assertIn("I5", str(ctx.exception))

        # Dispatch auto-pref must stay "偏好" even when XXN_LOOP_DRILL_SCOPE matches
        pref_res = self._confirm(
            issue_ref,
            ask_key,
            cwd=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=matching_scope,
            allow_auto_pref=True,
            confirm_key="confirm:自动:开干:1",
        )
        self.assertEqual(pref_res["record"]["by"], "偏好")

        # Direct helper defense-in-depth on non-partner dirs
        env = {"XXN_LOOP_HOME": str(self.drill_home), "XXN_LOOP_DRILL_SCOPE": matching_scope}
        for non_partner in (self.drill_home, self.drill_dirs["dispatch"], self.drill_dirs["stage"]):
            self.assertEqual(_resolve_partner_confirm_by(str(non_partner), issue_ref, env=env), "用户")

    def test_windows_path_normalization_and_case_insensitivity(self) -> None:
        realpath_ctx = (
            mock.patch.object(paths_mod.os.path, "realpath", side_effect=lambda p: p)
            if os.name == "nt"
            else nullcontext()
        )
        phys_ctx = (
            mock.patch.object(paths_mod, "_windows_is_physical_subtree", return_value=True)
            if os.name == "nt"
            else nullcontext()
        )
        with realpath_ctx, phys_ctx:
            env_win = {
                "XXN_LOOP_HOME": r"c:\DrillLoop",
                "XXN_LOOP_DRILL_SCOPE": r"\\?\C:\DRILLLOOP|owner/drill-repo",
            }
            self.assertEqual(
                _resolve_partner_confirm_by(r"C:\drillloop\ROLES\搭档", "owner/drill-repo#7", env=env_win),
                "模拟用户",
            )
            self.assertEqual(
                _resolve_partner_confirm_by(r"C:\drillloop-other\roles\搭档", "owner/drill-repo#7", env=env_win),
                "用户",
            )
            self.assertEqual(
                _resolve_partner_confirm_by(r"C:\drillloop\roles\搭档", "owner/prod-repo#7", env=env_win),
                "用户",
            )

            env_unc = {
                "XXN_LOOP_HOME": r"\\server\share\drill",
                "XXN_LOOP_DRILL_SCOPE": r"\\?\UNC\SERVER\Share\Drill|group/sub/drill",
            }
            self.assertEqual(
                _resolve_partner_confirm_by(r"//server/share/DRILL/roles/搭档", "group/sub/drill#3", env=env_unc),
                "模拟用户",
            )

            for bad_win_scope in (
                r"%USERPROFILE%\.xxn-loop-drill|owner/drill-repo",
                r"\\.\C:\DrillLoop|owner/drill-repo",
                r"C:\|owner/drill-repo",
                r"\\server\share|owner/drill-repo",
            ):
                with self.subTest(bad_win_scope=bad_win_scope):
                    bad_env = {"XXN_LOOP_HOME": r"C:\DrillLoop", "XXN_LOOP_DRILL_SCOPE": bad_win_scope}
                    self.assertEqual(
                        _resolve_partner_confirm_by(r"C:\DrillLoop\roles\搭档", "owner/drill-repo#7", env=bad_env),
                        "用户",
                    )

    def test_r1_b1_windows_case_sensitive_ntfs_physical_directory_via_record_entry(self) -> None:
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )

        class _NtPathProxy:
            def __getattr__(self, name: str) -> object:
                if name == "realpath":
                    return lambda p: p
                return getattr(os.path, name)

        class _NtOsProxy:
            name = "nt"
            path = _NtPathProxy()

            def __getattr__(self, name: str) -> object:
                return getattr(os, name)

        def _case_sensitive_ntfs_subtree(cwd_norm: str, root_norm: str) -> bool:
            return cwd_norm == root_norm or cwd_norm.startswith(root_norm + "/")

        def _case_insensitive_ntfs_subtree(cwd_norm: str, root_norm: str) -> bool:
            c, r = cwd_norm.lower(), root_norm.lower()
            return c == r or c.startswith(r + "/")

        # Distinct physical directories on case-sensitive NTFS: C:\Loop != C:\loop -> must write by="用户"
        with (
            mock.patch.object(paths_mod, "os", _NtOsProxy()),
            mock.patch.object(paths_mod, "_windows_is_physical_subtree", side_effect=_case_sensitive_ntfs_subtree),
            mock.patch.dict(
                os.environ,
                {
                    "XXN_LOOP_HOME": r"C:\loop",
                    "XXN_LOOP_DRILL_SCOPE": r"C:\Loop|owner/drill-repo",
                },
                clear=False,
            ),
        ):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            res_diff = record_entry(
                self.forge,
                dict(self.config),
                issue_ref,
                "confirm",
                {"key": "confirm:开干:b1-diff", "refs": [ask_key], "decision": "同意"},
                "大小写敏感NTFS不同物理目录",
                cwd=r"C:\loop\roles\搭档",
                skip_sync=True,
                write_log=self.drill_wl,
            )
        self.assertEqual(res_diff["record"]["by"], "用户")
        persisted_diff = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted_diff)
        assert persisted_diff is not None
        self.assertEqual(persisted_diff["by"], "用户")

        # Same active_home & scope_home (C:\Loop), but cwd is in distinct physical dir C:\loop -> must write by="用户"
        with (
            mock.patch.object(paths_mod, "os", _NtOsProxy()),
            mock.patch.object(paths_mod, "_windows_is_physical_subtree", side_effect=_case_sensitive_ntfs_subtree),
            mock.patch.dict(
                os.environ,
                {
                    "XXN_LOOP_HOME": r"C:\Loop",
                    "XXN_LOOP_DRILL_SCOPE": r"C:\Loop|owner/drill-repo",
                },
                clear=False,
            ),
        ):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            res_cwd_diff = record_entry(
                self.forge,
                dict(self.config),
                issue_ref,
                "confirm",
                {"key": "confirm:开干:b1-cwd-diff", "refs": [ask_key], "decision": "同意"},
                "cwd位于不同物理目录",
                cwd=r"C:\loop\roles\搭档",
                skip_sync=True,
                write_log=self.drill_wl,
            )
        self.assertEqual(res_cwd_diff["record"]["by"], "用户")
        persisted_cwd_diff = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted_cwd_diff)
        assert persisted_cwd_diff is not None
        self.assertEqual(persisted_cwd_diff["by"], "用户")

        # Same physical directory on case-insensitive NTFS: C:\Loop == C:\loop -> writes by="模拟用户"
        with (
            mock.patch.object(paths_mod, "os", _NtOsProxy()),
            mock.patch.object(paths_mod, "_windows_is_physical_subtree", side_effect=_case_insensitive_ntfs_subtree),
            mock.patch.dict(
                os.environ,
                {
                    "XXN_LOOP_HOME": r"C:\loop",
                    "XXN_LOOP_DRILL_SCOPE": r"\\?\C:\Loop|owner/drill-repo",
                },
                clear=False,
            ),
        ):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            res_same = record_entry(
                self.forge,
                dict(self.config),
                issue_ref,
                "confirm",
                {"key": "confirm:开干:b1-same", "refs": [ask_key], "decision": "同意"},
                "同一物理目录确认",
                cwd=r"C:\loop\ROLES\搭档",
                skip_sync=True,
                write_log=self.drill_wl,
            )
        self.assertEqual(res_same["record"]["by"], "模拟用户")
        persisted_same = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted_same)
        assert persisted_same is not None
        self.assertEqual(persisted_same["by"], "模拟用户")

    def test_r1_b2_exact_case_multirepo_forge_routing_via_record_entry(self) -> None:
        drill_adapter = FakeForge(self.root / "drill-adapter.json")
        daily_adapter = FakeForge(self.root / "daily-adapter.json")
        multi_forge = MultiRepoForge(
            main_repo="owner/drill",
            default_adapter=drill_adapter,  # type: ignore[arg-type]
            repo_adapters={
                "owner/drill": drill_adapter,  # type: ignore[dict-item]
                "owner/Drill": daily_adapter,  # type: ignore[dict-item]
            },
            repo_targets={},
        )
        multi_cfg: dict[str, object] = {"owner": "alice", "repos": ["owner/drill", "owner/Drill"]}

        drill_ref, drill_ask = _seed_issue_with_ask(
            multi_forge,  # type: ignore[arg-type]
            self.drill_wl,
            multi_cfg,
            "owner/drill",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        daily_ref, daily_ask = _seed_issue_with_ask(
            multi_forge,  # type: ignore[arg-type]
            self.drill_wl,
            multi_cfg,
            "owner/Drill",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        self.assertEqual(multi_forge.get_issue(daily_ref)["repo"], "owner/Drill")
        self.assertEqual(multi_forge.get_issue(drill_ref)["repo"], "owner/drill")

        scope_val = f"{self.drill_home}|owner/drill"
        with mock.patch.dict(
            os.environ,
            {"XXN_LOOP_HOME": str(self.drill_home), "XXN_LOOP_DRILL_SCOPE": scope_val},
            clear=False,
        ):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            res_daily = record_entry(
                multi_forge,
                dict(multi_cfg),
                daily_ref,
                "confirm",
                {"key": "confirm:开干:daily", "refs": [daily_ask], "decision": "同意"},
                "确认日常仓",
                cwd=str(self.drill_dirs["partner"]),
                skip_sync=True,
                write_log=self.drill_wl,
            )
            res_drill = record_entry(
                multi_forge,
                dict(multi_cfg),
                drill_ref,
                "confirm",
                {"key": "confirm:开干:drill", "refs": [drill_ask], "decision": "同意"},
                "确认演练仓",
                cwd=str(self.drill_dirs["partner"]),
                skip_sync=True,
                write_log=self.drill_wl,
            )

        self.assertEqual(res_daily["record"]["by"], "用户")
        persisted_daily = parse_comment_record(multi_forge.get_issue(daily_ref)["comments"][-1])
        self.assertIsNotNone(persisted_daily)
        assert persisted_daily is not None
        self.assertEqual(persisted_daily["by"], "用户")

        self.assertEqual(res_drill["record"]["by"], "模拟用户")
        persisted_drill = parse_comment_record(multi_forge.get_issue(drill_ref)["comments"][-1])
        self.assertIsNotNone(persisted_drill)
        assert persisted_drill is not None
        self.assertEqual(persisted_drill["by"], "模拟用户")

        # Even if caller passes lowercase issue_ref, Forge-resolved issue["repo"] with different case must fail closed to "用户"
        class _CanonicalCaseMismatchForge(FakeForge):
            def get_issue(self, issue_ref: str) -> dict[str, object]:
                data = dict(super().get_issue(issue_ref))
                data["repo"] = "owner/Drill"
                return data

        mismatch_forge = _CanonicalCaseMismatchForge(self.root / "mismatch-forge.json")
        m_ref, m_ask = _seed_issue_with_ask(
            mismatch_forge,
            self.drill_wl,
            multi_cfg,
            "owner/drill",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        with mock.patch.dict(
            os.environ,
            {"XXN_LOOP_HOME": str(self.drill_home), "XXN_LOOP_DRILL_SCOPE": scope_val},
            clear=False,
        ):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            res_mismatch = record_entry(
                mismatch_forge,
                dict(multi_cfg),
                m_ref,
                "confirm",
                {"key": "confirm:开干:mismatch", "refs": [m_ask], "decision": "同意"},
                "远端解析repo大小写不符",
                cwd=str(self.drill_dirs["partner"]),
                skip_sync=True,
                write_log=self.drill_wl,
            )
        self.assertEqual(res_mismatch["record"]["by"], "用户")
        persisted_mismatch = parse_comment_record(mismatch_forge.get_issue(m_ref)["comments"][-1])
        self.assertIsNotNone(persisted_mismatch)
        assert persisted_mismatch is not None
        self.assertEqual(persisted_mismatch["by"], "用户")

    def test_r1_b3_fullwidth_space_partner_subdir_via_record_entry(self) -> None:
        fullwidth_subdir = self.drill_dirs["partner"] / "资料\u3000"
        fullwidth_subdir.mkdir(parents=True, exist_ok=True)
        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        res = self._confirm(
            issue_ref,
            ask_key,
            cwd=fullwidth_subdir,
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=f"{self.drill_home}|owner/drill-repo",
            session_root=str(self.drill_dirs["partner"]),
            confirm_key="confirm:开干:fullwidth",
        )
        self.assertEqual(res["record"]["by"], "模拟用户")
        persisted = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(persisted["by"], "模拟用户")

    def test_r1_n1_session_root_positive_and_escape_reject_zero_write(self) -> None:
        session_a = self.drill_dirs["partner"] / "session-a"
        session_a_child = session_a / "nested"
        session_b = self.drill_dirs["partner"] / "session-b"
        for d in (session_a_child, session_b):
            d.mkdir(parents=True, exist_ok=True)

        issue_ref, ask_key = _seed_issue_with_ask(
            self.forge,
            self.drill_wl,
            self.config,
            "owner/drill-repo",
            dispatch_dir=self.drill_dirs["dispatch"],
            loop_home=self.drill_home,
        )
        scope_val = f"{self.drill_home}|owner/drill-repo"

        # Escape outside XXN_LOOP_SESSION_ROOT (sibling & parent) -> I5 ValidationError and 0 writes
        comments_before = len(self.forge.get_issue(issue_ref)["comments"])
        wl_file = self.drill_home / "write-log.jsonl"
        wl_text_before = wl_file.read_text(encoding="utf-8")
        for label, bad_cwd in (("sibling", session_b), ("parent", self.drill_dirs["partner"])):
            with self.subTest(escape=label):
                with self.assertRaises(ValidationError) as ctx:
                    self._confirm(
                        issue_ref,
                        ask_key,
                        cwd=bad_cwd,
                        loop_home=self.drill_home,
                        wl=self.drill_wl,
                        drill_scope=scope_val,
                        session_root=str(session_a),
                        confirm_key=f"confirm:开干:escape-{label}",
                    )
                self.assertIn("I5", str(ctx.exception))
        self.assertEqual(len(self.forge.get_issue(issue_ref)["comments"]), comments_before)
        self.assertEqual(wl_file.read_text(encoding="utf-8"), wl_text_before)

        # Positive within XXN_LOOP_SESSION_ROOT subtree -> writes by="模拟用户"
        res_ok = self._confirm(
            issue_ref,
            ask_key,
            cwd=session_a_child,
            loop_home=self.drill_home,
            wl=self.drill_wl,
            drill_scope=scope_val,
            session_root=str(session_a),
            confirm_key="confirm:开干:session-ok",
        )
        self.assertEqual(res_ok["record"]["by"], "模拟用户")
        persisted_ok = parse_comment_record(self.forge.get_issue(issue_ref)["comments"][-1])
        self.assertIsNotNone(persisted_ok)
        assert persisted_ok is not None
        self.assertEqual(persisted_ok["by"], "模拟用户")


if __name__ == "__main__":
    unittest.main()
