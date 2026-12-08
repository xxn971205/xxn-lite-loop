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
    with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(loop_home)}, clear=False):
        os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
        os.environ.pop("XXN_LOOP_DRILL_SCOPE", None)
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
        config: dict[str, object] | None = None,
        allow_auto_pref: bool = False,
        confirm_key: str = "confirm:开干:1",
    ) -> dict[str, object]:
        env_updates = {"XXN_LOOP_HOME": str(loop_home)}
        if drill_scope is not None:
            env_updates["XXN_LOOP_DRILL_SCOPE"] = drill_scope
        with mock.patch.dict(os.environ, env_updates, clear=False):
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

        # Case-insensitive repo normalization and leading-zero issue number match
        env = {
            "XXN_LOOP_HOME": str(self.drill_home),
            "XXN_LOOP_DRILL_SCOPE": f"{self.drill_home}|Owner/Drill-Repo",
        }
        self.assertEqual(
            _resolve_partner_confirm_by(str(self.drill_dirs["partner"]), "owner/drill-repo#01", env=env),
            "模拟用户",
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
            drill_scope=f"{self.drill_home}|Group/Sub/Drill",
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
        with realpath_ctx:
            env_win = {
                "XXN_LOOP_HOME": r"c:\DrillLoop",
                "XXN_LOOP_DRILL_SCOPE": r"\\?\C:\DRILLLOOP|Owner/Drill-Repo",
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


if __name__ == "__main__":
    unittest.main()
