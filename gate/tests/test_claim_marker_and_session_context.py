"""Unit tests for PR-1.1a: linked-worktree detection, claim marker parsing, session context tightening, and Python Guard."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.claim_marker import (  # noqa: E402
    MARKER_FILENAME,
    WorktreeInspection,
    format_worktree_refusal_message,
    inspect_linked_worktree,
    main_checkout_hint,
    parse_claim_marker_file,
)
from xxn_lite_loop.commands_template import _forbid_follow_role_file_write  # noqa: E402
from xxn_lite_loop.design_validate import ValidationError  # noqa: E402
from xxn_lite_loop.follow_state import _check_follow_writer_permission  # noqa: E402
from xxn_lite_loop.guard import cmd_guard  # noqa: E402
from xxn_lite_loop.guard_hook import resolve_guard_scope  # noqa: E402
from xxn_lite_loop.init_wizard import run_init  # noqa: E402
from xxn_lite_loop.paths import require_partner_or_outside_permission  # noqa: E402
from xxn_lite_loop.retro_preflight import check_retro_apply_permission  # noqa: E402
from xxn_lite_loop.retro_redact import validate_redact_out_path  # noqa: E402
from xxn_lite_loop.session_context import (  # noqa: E402
    classify_path_context,
    require_partner_or_outside_session,
)
from xxn_lite_loop.write_ops import _require_workdir_ctx  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_main_repo(repo_dir: Path, *, remote_url: str = "https://github.com/team/api.git") -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    (repo_dir / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "init")
    _git(repo_dir, "remote", "add", "origin", remote_url)
    return repo_dir


def _add_worktree(main_repo: Path, wt_dir: Path, branch: str) -> Path:
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(main_repo, "worktree", "add", "-b", branch, str(wt_dir), "HEAD")
    return wt_dir


def _worktree_git_dir(wt_dir: Path) -> Path:
    raw = (wt_dir / ".git").read_text(encoding="utf-8").splitlines()[0].strip()
    assert raw.startswith("gitdir:")
    target = Path(raw[len("gitdir:") :].strip())
    if not target.is_absolute():
        target = wt_dir / target
    return Path(os.path.realpath(target))


def _valid_marker_dict(
    *,
    issue_ref: str = "team/api#12",
    unit_id: str = "3.1",
    attempt: int = 1,
    seq: int = 1,
    role: str = "阶段",
    repo: str = "team/api",
    fq: bool = False,
    parent_claim: str | None = None,
) -> dict[str, object]:
    claim_id = f"{issue_ref}:claim:{unit_id}#{attempt}:{seq}" if fq else f"claim:{unit_id}#{attempt}:{seq}"
    brief_key = f"{issue_ref}:brief:{unit_id}#{attempt}" if fq else f"brief:{unit_id}#{attempt}"
    payload: dict[str, object] = {
        "v": 1,
        "claim_id": claim_id,
        "issue_ref": issue_ref,
        "brief_key": brief_key,
        "unit_id": unit_id,
        "attempt": attempt,
        "seq": seq,
        "role": role,
        "repo": repo,
        "mode": "worktree",
    }
    if parent_claim is not None:
        payload["parent_claim"] = parent_claim
    return payload


def _write_marker(wt_dir: Path, payload: dict[str, object] | str) -> Path:
    marker_path = _worktree_git_dir(wt_dir) / MARKER_FILENAME
    if isinstance(payload, str):
        marker_path.write_text(payload, encoding="utf-8")
    else:
        marker_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return marker_path


class TestClaimMarkerDetection(unittest.TestCase):
    def test_d21_linked_worktree_vs_main_submodule_and_separate_git_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = _init_main_repo(root / "main-repo")
            wt_dir = _add_worktree(main_repo, root / "wt-1", "feat/wt-1")
            wt_sub = wt_dir / "pkg" / "deep"
            wt_sub.mkdir(parents=True)

            # Main checkout -> not_linked_worktree
            self.assertEqual(inspect_linked_worktree(main_repo).state, "not_linked_worktree")
            self.assertEqual(inspect_linked_worktree(main_repo / "README.md").state, "not_linked_worktree")

            # Linked worktree & nested subdir -> unclaimed_linked_worktree with main_checkout
            insp_wt = inspect_linked_worktree(wt_dir)
            self.assertEqual(insp_wt.state, "unclaimed_linked_worktree")
            self.assertEqual(Path(insp_wt.worktree_root or "").resolve(), wt_dir.resolve())
            self.assertEqual(Path(insp_wt.main_checkout or "").resolve(), main_repo.resolve())

            insp_sub = inspect_linked_worktree(wt_sub)
            self.assertEqual(insp_sub.state, "unclaimed_linked_worktree")
            self.assertEqual(Path(insp_sub.worktree_root or "").resolve(), wt_dir.resolve())
            self.assertEqual(Path(insp_sub.main_checkout or "").resolve(), main_repo.resolve())

            # Submodule-style `.git` file without commondir -> NOT misclassified as linked worktree
            submod_dir = root / "submodule-sim"
            submod_gitdir = main_repo / ".git" / "modules" / "submod"
            submod_dir.mkdir(parents=True)
            submod_gitdir.mkdir(parents=True)
            (submod_gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (submod_dir / ".git").write_text(f"gitdir: {submod_gitdir}\n", encoding="utf-8")
            self.assertEqual(inspect_linked_worktree(submod_dir).state, "not_linked_worktree")

            # `--separate-git-dir` repo (`.git` file without commondir) -> NOT misclassified
            sep_repo = root / "sep-repo"
            sep_gitdir = root / "sep-gitdir"
            sep_repo.mkdir()
            _git(sep_repo, "init", "-b", "main", "--separate-git-dir", str(sep_gitdir))
            (sep_repo / "README.md").write_text("# sep\n", encoding="utf-8")
            _git(sep_repo, "add", "README.md")
            _git(sep_repo, "commit", "-m", "init")
            self.assertTrue((sep_repo / ".git").is_file())
            self.assertFalse((sep_gitdir / "commondir").exists())
            self.assertEqual(inspect_linked_worktree(sep_repo).state, "not_linked_worktree")

            # Linked worktree created from `--separate-git-dir` repo:
            # without `core.worktree`, NEVER report the Git data dir (`sep_gitdir`) as `main_checkout`
            sep_wt = _add_worktree(sep_repo, root / "sep-wt", "feat/sep-wt")
            insp_sep_wt = inspect_linked_worktree(sep_wt)
            self.assertEqual(insp_sep_wt.state, "unclaimed_linked_worktree")
            self.assertIsNone(insp_sep_wt.main_checkout)

            # With `core.worktree` explicitly set via `git config`, resolve true main checkout
            _git(sep_repo, "config", "core.worktree", str(sep_repo))
            insp_sep_wt_cfg = inspect_linked_worktree(sep_wt)
            self.assertEqual(insp_sep_wt_cfg.state, "unclaimed_linked_worktree")
            self.assertEqual(Path(insp_sep_wt_cfg.main_checkout or "").resolve(), sep_repo.resolve())

    def test_ruling_7630176066_separate_dot_git_with_core_worktree_and_bare_dot_git(self) -> None:
        """Ruling #7630176066 item 4: read `core.worktree` and `bare = true` BEFORE `.git` parent fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Case 1: `--separate-git-dir=<x>/.git` with explicit `core.worktree = <actual_repo>`
            actual_repo = root / "actual-repo"
            sep_data_parent = root / "external-data"
            sep_dot_git = sep_data_parent / ".git"
            actual_repo.mkdir()
            sep_data_parent.mkdir()
            _git(actual_repo, "init", "-b", "main", "--separate-git-dir", str(sep_dot_git))
            (actual_repo / "README.md").write_text("# sep dot-git\n", encoding="utf-8")
            _git(actual_repo, "add", "README.md")
            _git(actual_repo, "commit", "-m", "init")
            _git(actual_repo, "config", "core.worktree", str(actual_repo))
            sep_wt = _add_worktree(actual_repo, root / "sep-dot-git-wt", "feat/sep-dot-git")
            insp_sep = inspect_linked_worktree(sep_wt)
            self.assertEqual(insp_sep.state, "unclaimed_linked_worktree")
            self.assertEqual(
                Path(insp_sep.main_checkout or "").resolve(),
                actual_repo.resolve(),
                "must resolve `core.worktree` instead of `sep_dot_git.parent`",
            )
            self.assertNotEqual(Path(insp_sep.main_checkout or "").resolve(), sep_data_parent.resolve())

            # Case 2: `bare = true` repository whose directory is literally named `.git`
            bare_parent = root / "bare-holder"
            bare_dot_git = bare_parent / ".git"
            bare_dot_git.mkdir(parents=True)
            _git(bare_dot_git, "init", "--bare", "-b", "main")
            # Seed a commit via a temporary clone so `git worktree add` can attach a linked worktree
            seed_repo = root / "seed-repo"
            _init_main_repo(seed_repo, remote_url=str(bare_dot_git))
            _git(seed_repo, "push", "origin", "main")
            bare_wt = root / "bare-dot-git-wt"
            _git(bare_dot_git, "worktree", "add", "-b", "feat/bare-wt", str(bare_wt), "main")
            insp_bare = inspect_linked_worktree(bare_wt)
            self.assertEqual(insp_bare.state, "unclaimed_linked_worktree")
            self.assertIsNone(
                insp_bare.main_checkout,
                "`bare = true` repo named `.git` must report main_checkout=None, never its parent dir",
            )

            # Case 3: Git-escaped quotes & Windows double-backslash paths in `core.worktree` decode cleanly
            from xxn_lite_loop.claim_marker import _parse_git_config_value

            self.assertEqual(
                _parse_git_config_value(r'"/tmp/repo \"quoted\" \\dir" # trailing comment'),
                '/tmp/repo "quoted" \\dir',
            )
            self.assertEqual(
                _parse_git_config_value(r'"C:\\Users\\runneradmin\\AppData\\Local\\Temp\\tmph95\\sep-repo"'),
                r"C:\Users\runneradmin\AppData\Local\Temp\tmph95\sep-repo",
            )

    def test_main_checkout_hint_known_and_fallback(self) -> None:
        fallback = "无法从独立或裸 Git 数据目录确定主检出路径，请手动切回仓库主检出目录或搭档/调度角色目录"
        self.assertEqual(main_checkout_hint(None), fallback)
        self.assertEqual(main_checkout_hint(""), fallback)
        self.assertEqual(
            main_checkout_hint("/tmp/main-repo"),
            "请切回主检出目录 /tmp/main-repo 或搭档/调度角色目录",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = _init_main_repo(root / "main-repo")
            wt_dir = _add_worktree(main_repo, root / "wt-1", "feat/wt-1")
            _write_marker(wt_dir, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))
            insp = inspect_linked_worktree(wt_dir)
            self.assertEqual(
                format_worktree_refusal_message(insp, action_label="loop merge"),
                (
                    f"已认领的单元 worktree（角色=阶段，认领=claim:3.1#1:1，目录={insp.worktree_root}）"
                    f"禁止执行 loop merge；请切回主检出目录 {insp.main_checkout} 或搭档/调度角色目录（I5）"
                ),
            )
            insp_no_main = WorktreeInspection(
                state="claimed_worktree",
                worktree_root=insp.worktree_root,
                git_dir=insp.git_dir,
                common_dir=insp.common_dir,
                main_checkout=None,
                marker=insp.marker,
                marker_path=insp.marker_path,
            )
            self.assertEqual(
                format_worktree_refusal_message(insp_no_main, action_label="loop merge"),
                (
                    f"已认领的单元 worktree（角色=阶段，认领=claim:3.1#1:1，目录={insp.worktree_root}）"
                    f"禁止执行 loop merge；{fallback}（I5）"
                ),
            )

    def test_claimed_worktree_ancestor_walk_and_nearest_marker_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = _init_main_repo(root / "main-repo")
            outer_wt = _add_worktree(main_repo, root / "outer-wt", "feat/outer")
            _write_marker(outer_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段", fq=True))

            # Nested unclaimed worktree inside outer claimed worktree -> outer claimed wins!
            inner_unclaimed = _add_worktree(main_repo, outer_wt / "nested" / "inner-unclaimed", "feat/inner-u")
            insp_u = inspect_linked_worktree(inner_unclaimed)
            self.assertEqual(insp_u.state, "claimed_worktree")
            assert insp_u.marker is not None
            self.assertEqual(insp_u.marker.claim_id, "team/api#12:claim:3.1#1:1")
            self.assertEqual(insp_u.marker.unit_id, "3.1")
            self.assertEqual(Path(insp_u.worktree_root or "").resolve(), outer_wt.resolve())

            # Nested normal `git init` repo inside outer claimed worktree -> outer claimed still detected!
            inner_plain_repo = _init_main_repo(outer_wt / "plain-subrepo")
            insp_plain = inspect_linked_worktree(inner_plain_repo)
            self.assertEqual(insp_plain.state, "claimed_worktree")
            assert insp_plain.marker is not None
            self.assertEqual(insp_plain.marker.claim_id, "team/api#12:claim:3.1#1:1")

            # Nested claimed worktree inside outer claimed worktree -> nearest (inner) marker wins!
            inner_claimed = _add_worktree(main_repo, outer_wt / "nested" / "inner-claimed", "feat/inner-c")
            _write_marker(
                inner_claimed,
                _valid_marker_dict(unit_id="3.修-B1", attempt=2, seq=3, role="修复", parent_claim="claim:3.修-B1#2:1"),
            )
            insp_c = inspect_linked_worktree(inner_claimed)
            self.assertEqual(insp_c.state, "claimed_worktree")
            assert insp_c.marker is not None
            self.assertEqual(insp_c.marker.claim_id, "claim:3.修-B1#2:3")
            self.assertEqual(insp_c.marker.role, "修复")
            self.assertEqual(insp_c.marker.seq, 3)
            self.assertEqual(insp_c.marker.parent_claim, "claim:3.修-B1#2:1")
            self.assertEqual(Path(insp_c.worktree_root or "").resolve(), inner_claimed.resolve())

    def test_corrupt_claim_markers_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = _init_main_repo(root / "main-repo")
            wt = _add_worktree(main_repo, root / "wt-corrupt", "feat/corrupt")
            marker_path = _worktree_git_dir(wt) / MARKER_FILENAME

            bad_payloads: list[tuple[str, dict[str, object] | str]] = [
                ("broken-json", "{not-json"),
                ("non-dict", json.dumps(["list"])),
                ("deprecated-gen", {**_valid_marker_dict(), "gen": 1}),
                ("wrong-version", {**_valid_marker_dict(), "v": 2}),
                ("bool-version", {**_valid_marker_dict(), "v": True}),
                ("bad-role", {**_valid_marker_dict(), "role": "搭档"}),
                ("role-unit-mismatch", {**_valid_marker_dict(unit_id="3.1"), "role": "跟进"}),
                ("unit-whitespace", {**_valid_marker_dict(), "unit_id": " 3.1 "}),
                ("repo-whitespace", {**_valid_marker_dict(), "repo": " team/api "}),
                ("bad-parent-claim", {**_valid_marker_dict(), "parent_claim": "not-a-claim"}),
                ("parent-claim-unit-mismatch", _valid_marker_dict(unit_id="3.1", attempt=1, seq=2, parent_claim="claim:3.2#1:1")),
                ("parent-claim-attempt-mismatch", _valid_marker_dict(unit_id="3.1", attempt=1, seq=2, parent_claim="claim:3.1#2:1")),
                ("parent-claim-self-ref", _valid_marker_dict(unit_id="3.1", attempt=1, seq=2, parent_claim="claim:3.1#1:2")),
                ("parent-claim-future-seq", _valid_marker_dict(unit_id="3.1", attempt=1, seq=2, parent_claim="claim:3.1#1:3")),
                ("bad-mode", {**_valid_marker_dict(), "mode": "light"}),
                ("bad-repo-no-slash", {**_valid_marker_dict(), "repo": "onlyname"}),
                ("bad-repo-dotdot", {**_valid_marker_dict(), "repo": "team/../api"}),
                ("claim-unit-mismatch", {**_valid_marker_dict(unit_id="3.1"), "claim_id": "claim:3.2#1:1"}),
                ("claim-seq-mismatch", {**_valid_marker_dict(seq=1), "seq": 2}),
                ("brief-mismatch", {**_valid_marker_dict(unit_id="3.1"), "brief_key": "brief:3.2#1"}),
                ("issue-prefix-mismatch", {**_valid_marker_dict(issue_ref="team/api#12"), "claim_id": "team/other#99:claim:3.1#1:1"}),
                ("bool-attempt", {**_valid_marker_dict(), "attempt": True}),
            ]
            for label, payload in bad_payloads:
                with self.subTest(case=label):
                    _write_marker(wt, payload)
                    insp = inspect_linked_worktree(wt)
                    self.assertEqual(insp.state, "corrupt_claim_marker", f"{label}: {insp}")
                    self.assertTrue(insp.error)
                    self.assertEqual(Path(insp.main_checkout or "").resolve(), main_repo.resolve())

            # Directory named xxn-loop.json -> corrupt
            marker_path.unlink()
            marker_path.mkdir()
            self.assertEqual(inspect_linked_worktree(wt).state, "corrupt_claim_marker")
            marker_path.rmdir()

            # Symlink to valid JSON and dangling symlink -> corrupt (POSIX)
            if os.name != "nt":
                real_valid = root / "real-valid.json"
                real_valid.write_text(json.dumps(_valid_marker_dict()), encoding="utf-8")
                os.symlink(real_valid, marker_path)
                insp_sym = inspect_linked_worktree(wt)
                self.assertEqual(insp_sym.state, "corrupt_claim_marker")
                self.assertIn("符号链接", insp_sym.error or "")
                marker_path.unlink()

                os.symlink(root / "does-not-exist.json", marker_path)
                insp_dangling = inspect_linked_worktree(wt)
                self.assertEqual(insp_dangling.state, "corrupt_claim_marker")
                marker_path.unlink()

                # Unreadable file -> corrupt (skip if root ignores chmod 0o000)
                _write_marker(wt, _valid_marker_dict())
                os.chmod(marker_path, 0o000)
                try:
                    if os.geteuid() != 0:
                        marker_obj, err = parse_claim_marker_file(
                            marker_path,
                            git_dir=_worktree_git_dir(wt),
                            worktree_root=wt,
                            main_checkout=str(main_repo),
                        )
                        self.assertIsNone(marker_obj)
                        self.assertIsNotNone(err)
                finally:
                    os.chmod(marker_path, 0o600)


class TestCLITighteningAndLegacyPrecedence(unittest.TestCase):
    def test_legacy_loop_home_worktree_keeps_legacy_unit_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            main_repo = _init_main_repo(root / "main-repo")
            legacy_unit_wt = _add_worktree(
                main_repo,
                home / "work" / "team+api-12" / "3.1#1" / "team+api",
                "feat/legacy-unit",
            )
            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)
            with mock.patch.dict(os.environ, env, clear=True):
                ctx = classify_path_context(str(legacy_unit_wt))
                self.assertEqual(ctx.kind, "legacy_unit")
                self.assertEqual(ctx.role, "阶段")
                self.assertEqual(ctx.unit_id, "3.1")
                self.assertEqual(ctx.attempt, 1)
                wctx = _require_workdir_ctx(str(legacy_unit_wt))
                self.assertEqual(wctx.role, "阶段")
                self.assertEqual(wctx.unit_id, "3.1")

    def test_cli_entrypoints_reject_unclaimed_claimed_and_corrupt_worktrees_with_main_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            partner_dir = home / "roles" / "搭档"
            partner_dir.mkdir(parents=True)
            main_repo = _init_main_repo(root / "main-repo")
            unclaimed_wt = _add_worktree(main_repo, root / "wt-unclaimed", "feat/unclaimed")
            claimed_wt = _add_worktree(main_repo, root / "wt-claimed", "feat/claimed")
            _write_marker(claimed_wt, _valid_marker_dict(unit_id="3.1", role="阶段"))
            corrupt_wt = _add_worktree(main_repo, root / "wt-corrupt", "feat/corrupt")
            _write_marker(corrupt_wt, "{corrupt")

            base_env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            base_env.pop("XXN_LOOP_SESSION_ROOT", None)
            main_real = str(main_repo.resolve())

            # Main checkout remains allowed for outside_loop_home management boundaries
            with mock.patch.dict(os.environ, base_env, clear=True):
                self.assertEqual(
                    require_partner_or_outside_permission(action_label="demo", cwd=str(main_repo), error_cls=ValidationError),
                    "outside_loop_home",
                )
                self.assertEqual(check_retro_apply_permission(cwd=str(main_repo)), "outside_loop_home")
                out_path = validate_redact_out_path(main_repo / "draft.md", cwd=str(main_repo))
                self.assertEqual(out_path.name, "draft.md")
                ok_follow, err_follow = _check_follow_writer_permission(
                    canonical_ref="team/api#12", folded=None, cwd=str(main_repo), action_label="loop follow send"
                )
                self.assertTrue(ok_follow, err_follow)

            # All 3 worktree states MUST be rejected across all tightened CLI entrypoints with main_checkout path
            for label, target_wt in (
                ("unclaimed", unclaimed_wt),
                ("claimed", claimed_wt),
                ("corrupt", corrupt_wt),
            ):
                with self.subTest(worktree=label), mock.patch.dict(os.environ, base_env, clear=True):
                    with self.assertRaises(ValidationError) as exc_ctx:
                        _require_workdir_ctx(str(target_wt))
                    self.assertIn(main_real, str(exc_ctx.exception))

                    with self.assertRaises(ValidationError) as exc_perm:
                        require_partner_or_outside_permission(
                            action_label="demo-op", cwd=str(target_wt), error_cls=ValidationError
                        )
                    self.assertIn(main_real, str(exc_perm.exception))

                    with self.assertRaises(ValidationError) as exc_sess:
                        require_partner_or_outside_session(
                            action_label="demo-op", cwd=str(target_wt), error_cls=ValidationError
                        )
                    self.assertIn(main_real, str(exc_sess.exception))

                    with self.assertRaises(ValidationError) as exc_retro:
                        check_retro_apply_permission(cwd=str(target_wt))
                    self.assertIn(main_real, str(exc_retro.exception))

                    with self.assertRaises(ValidationError) as exc_init:
                        run_init(
                            repo_dir=main_repo,
                            mode="single",
                            allow_no_ci="no",
                            verify_cmd="",
                            confirm=True,
                            interactive=False,
                            cwd=target_wt,
                        )
                    self.assertIn(main_real, str(exc_init.exception))

                    with self.assertRaises(ValidationError) as exc_redact:
                        validate_redact_out_path(target_wt / "draft.md", cwd=str(target_wt))
                    self.assertIn(main_real, str(exc_redact.exception))

                    ok_f, err_f = _check_follow_writer_permission(
                        canonical_ref="team/api#12", folded=None, cwd=str(target_wt), action_label="loop follow send"
                    )
                    self.assertFalse(ok_f)
                    self.assertIn(main_real, err_f)

            # Double-layer XXN_LOOP_SESSION_ROOT tightening (partner session cd'd into worktree, or worktree session cd'd into partner/main)
            with mock.patch.dict(os.environ, {**base_env, "XXN_LOOP_SESSION_ROOT": str(partner_dir)}, clear=True):
                with self.assertRaises(ValidationError) as exc_sr1:
                    check_retro_apply_permission(cwd=str(unclaimed_wt))
                self.assertIn(main_real, str(exc_sr1.exception))
                with self.assertRaises(ValidationError) as exc_sr2:
                    require_partner_or_outside_permission(action_label="demo", cwd=str(claimed_wt), error_cls=ValidationError)
                self.assertIn(main_real, str(exc_sr2.exception))

            with mock.patch.dict(os.environ, {**base_env, "XXN_LOOP_SESSION_ROOT": str(unclaimed_wt)}, clear=True):
                with self.assertRaises(ValidationError) as exc_sr3:
                    check_retro_apply_permission(cwd=str(partner_dir))
                self.assertIn(main_real, str(exc_sr3.exception))
                with self.assertRaises(ValidationError) as exc_sr4:
                    require_partner_or_outside_permission(action_label="demo", cwd=str(main_repo), error_cls=ValidationError)
                self.assertIn(main_real, str(exc_sr4.exception))
                # Regression: unclaimed worktree session root cd'ing into a legacy unit dir MUST NOT escalate to legacy_unit!
                legacy_unit_dir = home / "work" / "team+api-12" / "3.1#1" / "team+api"
                legacy_unit_dir.mkdir(parents=True)
                with self.assertRaises(ValidationError) as exc_sr5:
                    _require_workdir_ctx(str(legacy_unit_dir))
                self.assertIn(main_real, str(exc_sr5.exception))

            # Regression (Finding 5): claimed worktree session root cd'ing into legacy unit dir MUST include main_checkout!
            with mock.patch.dict(os.environ, {**base_env, "XXN_LOOP_SESSION_ROOT": str(claimed_wt)}, clear=True):
                with self.assertRaises(ValidationError) as exc_cl_init:
                    run_init(
                        repo_dir=main_repo, mode="single", allow_no_ci="no", verify_cmd="",
                        confirm=True, interactive=False, cwd=legacy_unit_dir,
                    )
                self.assertIn(main_real, str(exc_cl_init.exception))
                with self.assertRaises(ValidationError) as exc_cl_wd:
                    _require_workdir_ctx(str(legacy_unit_dir))
                self.assertIn(main_real, str(exc_cl_wd.exception))
                with chdir(legacy_unit_dir), self.assertRaises(ValidationError) as exc_cl_tmpl:
                    _forbid_follow_role_file_write("design-convert", ["out.md"])
                self.assertIn(main_real, str(exc_cl_tmpl.exception))

            # Regression (Finding 4): separate-git-dir linked worktree refusal MUST NOT point to git data dir!
            sep_repo = root / "sep-main"
            sep_gitdir = root / "sep-gitdata"
            sep_repo.mkdir()
            _git(sep_repo, "init", "-b", "main", "--separate-git-dir", str(sep_gitdir))
            (sep_repo / "README.md").write_text("# sep\n", encoding="utf-8")
            _git(sep_repo, "add", "README.md")
            _git(sep_repo, "commit", "-m", "init")
            sep_wt = _add_worktree(sep_repo, root / "sep-wt", "feat/sep")
            with mock.patch.dict(os.environ, base_env, clear=True):
                with self.assertRaises(ValidationError) as exc_sep:
                    run_init(
                        repo_dir=sep_repo, mode="single", allow_no_ci="no", verify_cmd="",
                        confirm=True, interactive=False, cwd=sep_wt,
                    )
                self.assertNotIn(str(sep_gitdir.resolve()), str(exc_sep.exception))
                self.assertIn("无法从独立或裸 Git 数据目录确定主检出路径", str(exc_sep.exception))

    def test_commands_template_forbids_all_linked_worktrees_follow_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            main_repo = _init_main_repo(root / "main-repo")
            unclaimed_wt = _add_worktree(main_repo, root / "wt-unclaimed", "feat/u")
            follow_wt = _add_worktree(main_repo, root / "wt-follow", "feat/follow")
            _write_marker(follow_wt, _valid_marker_dict(unit_id="跟进", role="跟进"))
            stage_wt = _add_worktree(main_repo, root / "wt-stage", "feat/stage")
            _write_marker(stage_wt, _valid_marker_dict(unit_id="3.1", role="阶段"))
            corrupt_wt = _add_worktree(main_repo, root / "wt-corrupt", "feat/corrupt")
            _write_marker(corrupt_wt, "{bad")
            main_real = str(main_repo.resolve())

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)
            with mock.patch.dict(os.environ, env, clear=True):
                # Main checkout remains allowed for offline design file writes
                with chdir(main_repo):
                    _forbid_follow_role_file_write("design-convert", ["out.md"])
                    _forbid_follow_role_file_write("design-split", ["body.md"])
                # All 3 worktree states (unclaimed, claimed stage/follow, corrupt) MUST be rejected with main_checkout
                for wt in (unclaimed_wt, stage_wt, follow_wt, corrupt_wt):
                    for subcmd in ("design-convert", "design-split"):
                        with chdir(wt), self.assertRaises(ValidationError) as exc_wt:
                            _forbid_follow_role_file_write(subcmd, ["out.md"])
                        self.assertIn(main_real, str(exc_wt.exception))
                # Regression: conflicting XXN_LOOP_SESSION_ROOT vs legacy 跟进 dir MUST fail closed (never swallow ValueError)
                partner_dir = home / "roles" / "搭档"
                legacy_follow = home / "work" / "team+api-12" / "跟进#1" / "team+api"
                partner_dir.mkdir(parents=True)
                legacy_follow.mkdir(parents=True)
                with (
                    mock.patch.dict(os.environ, {**env, "XXN_LOOP_SESSION_ROOT": str(partner_dir)}, clear=True),
                    chdir(legacy_follow),
                    self.assertRaises(ValidationError),
                ):
                    _forbid_follow_role_file_write("design-split", ["body.md"])
                with (
                    mock.patch.dict(os.environ, {**env, "XXN_LOOP_SESSION_ROOT": str(unclaimed_wt)}, clear=True),
                    chdir(legacy_follow),
                    self.assertRaises(ValidationError),
                ):
                    _forbid_follow_role_file_write("design-split", ["body.md"])

    def test_claimed_worktree_record_confirm_refusal_includes_main_checkout_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            legacy_stage = home / "work" / "team+api-12" / "3.1#1" / "team+api"
            legacy_stage.mkdir(parents=True)
            outside_dir = root / "outside"
            outside_dir.mkdir()
            store_path = root / "store.json"
            store_path.write_text(json.dumps({"issues": {}}, ensure_ascii=False), encoding="utf-8")
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"owner": "tester", "repos": ["team/api"]}), encoding="utf-8")

            main_repo = _init_main_repo(root / "main-repo")
            stage_wt = _add_worktree(main_repo, root / "wt-stage", "feat/stage")
            _write_marker(stage_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))
            follow_wt = _add_worktree(main_repo, root / "wt-follow", "feat/follow")
            _write_marker(follow_wt, _valid_marker_dict(unit_id="跟进", attempt=1, seq=1, role="跟进"))

            sep_repo = root / "sep-main"
            sep_gitdir = root / "sep-gitdata"
            sep_repo.mkdir()
            _git(sep_repo, "init", "-b", "main", "--separate-git-dir", str(sep_gitdir))
            (sep_repo / "README.md").write_text("# sep\n", encoding="utf-8")
            _git(sep_repo, "add", "README.md")
            _git(sep_repo, "commit", "-m", "init")
            sep_wt = _add_worktree(sep_repo, root / "sep-wt", "feat/sep")
            _write_marker(sep_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)
            main_real = str(main_repo.resolve())

            def _run_record(cwd: Path, extra_args: list[str] | None = None) -> tuple[int, str, str]:
                argv = [
                    "--store",
                    str(store_path),
                    "--config",
                    str(cfg_path),
                    "record",
                    "confirm",
                    "--issue",
                    "team/api#12",
                    *(extra_args or []),
                ]
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with (
                    chdir(cwd),
                    mock.patch.dict(os.environ, env, clear=True),
                    redirect_stdout(out_buf),
                    redirect_stderr(err_buf),
                ):
                    rc = loop_mod.main(argv)
                return rc, out_buf.getvalue(), err_buf.getvalue()

            rc_stage, _out_s, err_stage = _run_record(stage_wt)
            self.assertEqual(rc_stage, 1)
            self.assertIn(f"（R5-S1/I5）；请切回主检出目录 {main_real} 或搭档/调度角色目录", err_stage)

            rc_follow, _out_f, err_follow = _run_record(follow_wt)
            self.assertEqual(rc_follow, 1)
            self.assertIn(f"（R5-S1/I5）；请切回主检出目录 {main_real} 或搭档/调度角色目录", err_follow)

            rc_sep, _out_sep, err_sep = _run_record(sep_wt)
            self.assertEqual(rc_sep, 1)
            self.assertIn(
                "（R5-S1/I5）；无法从独立或裸 Git 数据目录确定主检出路径，请手动切回仓库主检出目录或搭档/调度角色目录",
                err_sep,
            )

            rc_outside, _out_o, err_outside = _run_record(outside_dir, ["--claim", "team/api#12:claim:3.1#1:1"])
            self.assertEqual(rc_outside, 1)
            self.assertEqual(
                err_outside.strip(),
                "ERROR: 阶段会话禁止直接调用 loop record confirm，工作会话全周期只允许调用一次 loop receipt / loop ruling（R5-S1/I5）",
            )

            rc_legacy, _out_l, err_legacy = _run_record(legacy_stage)
            self.assertEqual(rc_legacy, 1)
            self.assertEqual(
                err_legacy.strip(),
                "ERROR: 阶段会话禁止直接调用 loop record confirm，工作会话全周期只允许调用一次 loop receipt / loop ruling（R5-S1/I5）",
            )


class TestPythonGuardClaimedWorktrees(unittest.TestCase):
    def _run_cmd_guard(
        self,
        *,
        cwd: Path,
        env: dict[str, str],
        command: str | None = None,
        stdin_payload: dict[str, object] | None = None,
        protocol: str | None = None,
        session_root: str | None = None,
    ) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        args = Namespace(
            print_hook_paths=False,
            stdin_json=(stdin_payload is not None),
            json=False,
            protocol=protocol,
            shell="posix",
            command=[command] if command is not None else [],
            session_root=session_root,
            require_session_root=False,
        )
        fake_stdin = io.StringIO(json.dumps(stdin_payload, ensure_ascii=False)) if stdin_payload is not None else io.StringIO("")
        with (
            chdir(cwd),
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "stdin", fake_stdin),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            rc = cmd_guard(args)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_unclaimed_worktree_allowed_zero_interference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            main_repo = _init_main_repo(root / "main-repo")
            unclaimed_wt = _add_worktree(main_repo, root / "wt-unclaimed", "feat/u")
            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)

            with mock.patch.dict(os.environ, env, clear=True):
                scope = resolve_guard_scope(cwd=str(unclaimed_wt))
                self.assertTrue(scope.outside_loop_home)
                self.assertEqual(scope.state, "outside_loop_home")

            for cmd in ("loop init --confirm", "gh issue comment 1 --body hi", "git push origin main"):
                rc, stdout, stderr = self._run_cmd_guard(cwd=unclaimed_wt, env=env, command=cmd, protocol="cli")
                self.assertEqual(rc, 0, stderr)
                self.assertTrue(json.loads(stdout)["outside_loop_home"])

            rc_dj, out_dj, err_dj = self._run_cmd_guard(
                cwd=unclaimed_wt,
                env=env,
                stdin_payload={"hookEventName": "pre_run_command", "toolCall": {"args": {"CommandLine": "gh pr merge 1", "Cwd": str(unclaimed_wt)}}},
            )
            self.assertEqual(rc_dj, 0, err_dj)
            self.assertEqual(json.loads(out_dj)["decision"], "allow")

    def test_claimed_worktree_blocks_management_commands_and_allows_unit_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            main_repo = _init_main_repo(root / "main-repo")
            stage_wt = _add_worktree(main_repo, root / "wt-stage", "feat/stage")
            _write_marker(stage_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))
            ruling_wt = _add_worktree(main_repo, root / "wt-ruling", "feat/ruling")
            _write_marker(ruling_wt, _valid_marker_dict(unit_id="裁决:3.1", attempt=1, seq=1, role="裁决"))
            follow_wt = _add_worktree(main_repo, root / "wt-follow", "feat/follow")
            _write_marker(follow_wt, _valid_marker_dict(unit_id="跟进", attempt=1, seq=1, role="跟进"))

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)

            with mock.patch.dict(os.environ, env, clear=True):
                scope = resolve_guard_scope(cwd=str(stage_wt))
                self.assertFalse(scope.outside_loop_home)
                self.assertEqual(scope.state, "claimed_worktree")
                self.assertEqual(scope.role, "阶段")
                self.assertEqual(scope.unit_id, "3.1")
                self.assertEqual(scope.claim_id, "claim:3.1#1:1")

            blocked_cmds = (
                "loop brief --issue team/api#12 --unit 3.1",
                "loop merge --issue team/api#12 --unit 3.1",
                "loop stop --brief team/api#12:brief:3.1#1",
                "loop close --issue team/api#12",
                "loop void --issue team/api#12 --comment 1",
                "loop new --title demo",
                "loop init --confirm",
                "loop patrol",
                "loop sync --issue team/api#12",
                "loop record plan --issue team/api#12",
                "loop retro apply --plan p.json --approval a.json",
                "gh issue comment 12 --body hi",
                "git push origin main",
                "lark-cli im +messages-send --chat-id oc_1 --text hi",
            )
            for cmd in blocked_cmds:
                with self.subTest(blocked_cmd=cmd):
                    rc, stdout, _stderr = self._run_cmd_guard(cwd=stage_wt, env=env, command=cmd, protocol="cli")
                    self.assertEqual(rc, 2, stdout)
                    data = json.loads(stdout)
                    self.assertFalse(data["allowed"])
                    self.assertEqual(data["role"], "阶段")

            # Legitimate unit commands are allowed according to claimed role
            for target_wt, ok_cmd in (
                (stage_wt, "loop receipt --brief team/api#12:brief:3.1#1 --file r.md"),
                (stage_wt, "loop pr create --brief team/api#12:brief:3.1#1"),
                (stage_wt, "loop status --json"),
                (ruling_wt, "loop ruling --brief team/api#12:brief:裁决:3.1#1 --file r.md"),
                (follow_wt, "loop record follow --issue team/api#12"),
            ):
                with self.subTest(ok_cmd=ok_cmd):
                    rc, _stdout, stderr = self._run_cmd_guard(cwd=target_wt, env=env, command=ok_cmd, protocol="cli")
                    self.assertEqual(rc, 0, stderr)

            # Session root pinned to claimed worktree cannot escape by cd'ing to main_repo
            env_sr = {**env, "XXN_LOOP_SESSION_ROOT": str(stage_wt)}
            rc_esc, out_esc, _err_esc = self._run_cmd_guard(
                cwd=main_repo, env=env_sr, command="loop merge --issue team/api#12 --unit 3.1", protocol="cli"
            )
            self.assertEqual(rc_esc, 2, out_esc)

            # Conflict checks: outside explicit session root vs claimed stdin.cwd, and claimed A vs claimed B
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    resolve_guard_scope(arg_session_root=str(main_repo), top_cwd=str(stage_wt))
                with self.assertRaises(ValueError):
                    resolve_guard_scope(arg_session_root=str(stage_wt), top_cwd=str(ruling_wt))
                wp_scope = resolve_guard_scope(cwd=str(main_repo), workspace_paths=[str(stage_wt)])
                self.assertFalse(wp_scope.outside_loop_home)
                self.assertEqual(wp_scope.state, "in_loop_home_invalid_role")

    def test_corrupt_claim_marker_guard_fails_closed_all_protocols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            main_repo = _init_main_repo(root / "main-repo")
            corrupt_wt = _add_worktree(main_repo, root / "wt-corrupt", "feat/corrupt")
            _write_marker(corrupt_wt, "{not-valid-json")

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)

            with mock.patch.dict(os.environ, env, clear=True):
                scope = resolve_guard_scope(cwd=str(corrupt_wt))
                self.assertFalse(scope.outside_loop_home)
                self.assertEqual(scope.state, "corrupt_claim_marker")
                self.assertTrue(scope.error)

            # cli protocol -> rc=2, allowed=False even on harmless command
            rc_cli, out_cli, err_cli = self._run_cmd_guard(cwd=corrupt_wt, env=env, command="echo hi", protocol="cli")
            self.assertEqual(rc_cli, 2)
            self.assertFalse(json.loads(out_cli)["allowed"])
            self.assertIn("损坏的认领标记", err_cli)

            # exit-code protocol -> rc=2
            rc_ec, _out_ec, err_ec = self._run_cmd_guard(
                cwd=corrupt_wt,
                env=env,
                stdin_payload={"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(corrupt_wt), "tool_input": {"command": "echo hi"}},
            )
            self.assertEqual(rc_ec, 2)
            self.assertIn("损坏的认领标记", err_ec)

            # decision-json protocol -> rc=0 with {"decision":"deny", ...}
            rc_dj, out_dj, _err_dj = self._run_cmd_guard(
                cwd=corrupt_wt,
                env=env,
                stdin_payload={"hookEventName": "pre_run_command", "toolCall": {"args": {"CommandLine": "echo hi", "Cwd": str(corrupt_wt)}}},
            )
            self.assertEqual(rc_dj, 0)
            dj_data = json.loads(out_dj)
            self.assertEqual(dj_data["decision"], "deny")
            self.assertIn("损坏的认领标记", dj_data["reason"])

            # Regression (Finding 2): workspacePaths fallback MUST treat corrupt marker identically regardless of order
            claimed_wt = _add_worktree(main_repo, root / "wt-claimed-wp", "feat/wp-claimed")
            _write_marker(claimed_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))
            for order in ([str(claimed_wt), str(corrupt_wt)], [str(corrupt_wt), str(claimed_wt)]):
                with self.subTest(workspace_paths=order):
                    rc_wp, out_wp, _err_wp = self._run_cmd_guard(
                        cwd=main_repo,
                        env=env,
                        stdin_payload={
                            "hookEventName": "pre_run_command",
                            "workspacePaths": order,
                            "toolCall": {"args": {"CommandLine": "echo hi"}},
                        },
                    )
                    self.assertEqual(rc_wp, 0)
                    wp_data = json.loads(out_wp)
                    self.assertEqual(wp_data["decision"], "deny")
                    self.assertIn("损坏的认领标记", wp_data["reason"])

            # Non-command tool call remains allowed so user/agent can inspect the corrupt file
            rc_nc, out_nc, err_nc = self._run_cmd_guard(
                cwd=corrupt_wt,
                env=env,
                stdin_payload={"hookEventName": "pre_read_file", "cwd": str(corrupt_wt), "toolCall": {"name": "read_file", "args": {"path": "README.md"}}},
            )
            self.assertEqual(rc_nc, 0, err_nc)
            self.assertEqual(json.loads(out_nc)["decision"], "allow")

    def test_claimed_worktree_guard_refusal_includes_main_checkout_and_git_push_excludes_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "loop-home"
            home.mkdir()
            main_repo = _init_main_repo(root / "main-repo")
            stage_wt = _add_worktree(main_repo, root / "wt-stage", "feat/stage")
            (stage_wt / "sub").mkdir()
            _write_marker(stage_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))
            ruling_wt = _add_worktree(main_repo, root / "wt-ruling", "feat/ruling")
            _write_marker(ruling_wt, _valid_marker_dict(unit_id="裁决:3.1", attempt=1, seq=1, role="裁决"))
            follow_wt = _add_worktree(main_repo, root / "wt-follow", "feat/follow")
            _write_marker(follow_wt, _valid_marker_dict(unit_id="跟进", attempt=1, seq=1, role="跟进"))

            sep_repo = root / "sep-main"
            sep_gitdir = root / "sep-gitdata"
            sep_repo.mkdir()
            _git(sep_repo, "init", "-b", "main", "--separate-git-dir", str(sep_gitdir))
            (sep_repo / "README.md").write_text("# sep\n", encoding="utf-8")
            _git(sep_repo, "add", "README.md")
            _git(sep_repo, "commit", "-m", "init")
            sep_wt = _add_worktree(sep_repo, root / "sep-wt", "feat/sep")
            _write_marker(sep_wt, _valid_marker_dict(unit_id="3.1", attempt=1, seq=1, role="阶段"))

            env = {**os.environ, "XXN_LOOP_HOME": str(home)}
            env.pop("XXN_LOOP_SESSION_ROOT", None)
            main_real = str(main_repo.resolve())
            expected_hint_suffix = f"；请切回主检出目录 {main_real} 或搭档/调度角色目录"

            with mock.patch.dict(os.environ, env, clear=True):
                scope = resolve_guard_scope(cwd=str(stage_wt))
                self.assertEqual(scope.state, "claimed_worktree")
                self.assertEqual(scope.main_checkout, main_real)

            wrapped_role_refusals = (
                (stage_wt, "loop merge --issue team/api#12 --unit 3.1"),
                (stage_wt, "loop close --issue team/api#12"),
                (stage_wt, "cd sub && loop merge --issue team/api#12 --unit 3.1"),
                (stage_wt, "rtk loop close --issue team/api#12"),
                (stage_wt, "rtk bypass loop merge --issue team/api#12 --unit 3.1"),
                (stage_wt, "uv run --locked loop merge --issue team/api#12 --unit 3.1"),
                (stage_wt, "uv run --locked -- python3 -m xxn_lite_loop close --issue team/api#12"),
                (stage_wt, "GIT_DIR=/tmp/fake.git loop close --issue team/api#12"),
                (ruling_wt, "loop close --issue team/api#12"),
                (follow_wt, "loop merge --issue team/api#12 --unit 3.1"),
            )
            for wt, cmd in wrapped_role_refusals:
                with self.subTest(wt=wt.name, cmd=cmd):
                    rc, stdout, stderr = self._run_cmd_guard(cwd=wt, env=env, command=cmd, protocol="cli")
                    self.assertEqual(rc, 2, stdout)
                    data = json.loads(stdout)
                    self.assertFalse(data["allowed"])
                    self.assertTrue(data["hint"].endswith(expected_hint_suffix), data["hint"])
                    self.assertIn(expected_hint_suffix, stderr)

            rc_sep, out_sep, err_sep = self._run_cmd_guard(
                cwd=sep_wt, env=env, command="loop close --issue team/api#12", protocol="cli"
            )
            self.assertEqual(rc_sep, 2, out_sep)
            self.assertIn(
                "；无法从独立或裸 Git 数据目录确定主检出路径，请手动切回仓库主检出目录或搭档/调度角色目录",
                json.loads(out_sep)["hint"],
            )
            self.assertIn("无法从独立或裸 Git 数据目录确定主检出路径", err_sep)

            for push_cmd in (
                "git push origin main",
                "rtk git push origin main",
                "cd sub && git push origin main",
            ):
                with self.subTest(push_cmd=push_cmd):
                    rc_p, out_p, err_p = self._run_cmd_guard(cwd=stage_wt, env=env, command=push_cmd, protocol="cli")
                    self.assertEqual(rc_p, 2, out_p)
                    data_p = json.loads(out_p)
                    self.assertFalse(data_p["allowed"])
                    self.assertNotIn("主检出", data_p["hint"])
                    self.assertNotIn("主检出", err_p)
                    self.assertNotIn(main_real, data_p["hint"])
                    self.assertNotIn(main_real, err_p)


if __name__ == "__main__":
    unittest.main()
