"""PR 2C contract tests: module split, zero forge.data/path, 3-stage exit codes (0/1/2/3/4), B4 issue_lock, and PR 2A stop-loss closures."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import write_ops as write_ops_mod  # noqa: E402
from xxn_lite_loop.engine import fold_issue  # noqa: E402
from xxn_lite_loop.forge import (  # noqa: E402
    ForgeAuthError,
    ForgeConflictError,
    ForgeNetworkError,
    ForgeRateLimitError,
    HostSessionSnapshot,
)
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import (  # noqa: E402
    JsonlWriteLogStore,
    file_lock as _orig_file_lock,
    issue_lock_path,
)


class _NoAttrForgeWrapper:
    """Protocol-only wrapper exposing Forge + HostSessionStore WITHOUT `.data` or `.path` attributes."""

    self_hydrated_prs = True

    def __init__(self, inner: FakeForge, fallback_dir: Path) -> None:
        self._inner = inner
        self._fallback_dir = fallback_dir

    def local_fallback_dir(self) -> Path:
        return self._fallback_dir

    def refresh(self) -> None:
        self._inner.refresh()

    def get_issue(self, issue_ref: str) -> dict[str, Any]:
        return self._inner.get_issue(issue_ref)

    def ensure_baseline_branch_result(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.ensure_baseline_branch_result(*args, **kwargs)

    def check_pr_required_ci_verdict(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.check_pr_required_ci_verdict(*args, **kwargs)

    def list_loop_issues_by_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.list_loop_issues_by_state(*args, **kwargs)

    def list_loop_issues(
        self, repos: Any, owner: str, *, include_ended: bool = False, include_comments: bool = True
    ) -> list[dict[str, Any]]:
        return self._inner.list_loop_issues(
            repos, owner, include_ended=include_ended, include_comments=include_comments
        )

    def add_comment(self, issue_ref: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._inner.add_comment(issue_ref, *args, **kwargs)

    def update_comment(self, issue_ref: str, comment_id: int, body: str) -> dict[str, Any]:
        return self._inner.update_comment(issue_ref, comment_id, body)

    def update_issue(self, issue_ref: str, **kwargs: Any) -> dict[str, Any]:
        return self._inner.update_issue(issue_ref, **kwargs)

    def query_sessions(self) -> HostSessionSnapshot:
        return self._inner.query_sessions()

    def get_session(self, fq_brief_key: str) -> dict[str, Any] | None:
        return self._inner.get_session(fq_brief_key)

    def is_session_running_on_host(self, fq_brief_key: str) -> bool:
        return self._inner.is_session_running_on_host(fq_brief_key)

    def terminate_session(self, fq_brief_key: str) -> bool:
        return self._inner.terminate_session(fq_brief_key)

    def merge_branch_to_test(self, repo, *, source_branch, test_branch, expected_source_sha):
        return self._inner.merge_branch_to_test(
            repo, source_branch=source_branch, test_branch=test_branch, expected_source_sha=expected_source_sha
        )

    def get_branch_head(self, repo: str, branch: str) -> str | None:
        return self._inner.get_branch_head(repo, branch)

    def ensure_baseline_branch(self, repo: str, branch: str, *, base_branch: str | None = None) -> bool:
        return self._inner.ensure_baseline_branch(repo, branch, base_branch=base_branch)

    def inspect_unmerged_default_branch_ancestor(
        self, repo: str, *, head_sha: str, base_branch: str,
        upstream_branches: Sequence[str] | None = None, accepted_branches: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return self._inner.inspect_unmerged_default_branch_ancestor(
            repo, head_sha=head_sha, base_branch=base_branch,
            upstream_branches=upstream_branches, accepted_branches=accepted_branches,
        )

    def inspect_baseline_integrity(
        self, repo: str, baseline_branch: str, *, anchor_sha: str | None = None,
        expected_commits: Any = (), expected_landed_commits: Any = (),
        require_anchor: bool = True, target_ref: str | None = None,
        base_branch: str | None = None, release_branch: str | None = None,
    ) -> dict[str, Any]:
        return self._inner.inspect_baseline_integrity(
            repo, baseline_branch, anchor_sha=anchor_sha, expected_commits=expected_commits,
            expected_landed_commits=expected_landed_commits, require_anchor=require_anchor, target_ref=target_ref,
            base_branch=base_branch, release_branch=release_branch,
        )

    def inspect_mainline_landing(
        self, repo: str, baseline_branch: str, *, anchor_sha: str | None = None,
        required_stage_commits: Any = (), latest_stage_merged_at: str | None = None,
        expected_baseline_tip: str | None = None,
        target_branch: str | None = None,
    ) -> dict[str, Any]:
        return self._inner.inspect_mainline_landing(
            repo, baseline_branch, anchor_sha=anchor_sha,
            required_stage_commits=required_stage_commits,
            latest_stage_merged_at=latest_stage_merged_at,
            expected_baseline_tip=expected_baseline_tip,
            target_branch=target_branch,
        )

    def check_pr_required_ci(
        self, issue_ref: str, unit_attempt_key: str, *, repo: str | None = None,
        branch: str | None = None, pr_id: str | None = None, allow_no_ci: bool | None = None,
    ) -> tuple[bool, str | None, str]:
        return self._inner.check_pr_required_ci(
            issue_ref, unit_attempt_key, repo=repo, branch=branch, pr_id=pr_id, allow_no_ci=allow_no_ci,
        )

    def create_mainline_pr(
        self, repo: str, *, head_branch: str, base_branch: str, title: str, body: str = "",
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        return self._inner.create_mainline_pr(
            repo, head_branch=head_branch, base_branch=base_branch, title=title, body=body,
            allowed_base_branch=allowed_base_branch,
        )

    def update_mainline_pr_branch(
        self, repo: str, pr_id: str, *, expected_head: str, expected_base_branch: str,
        allowed_base_branch: str | None = None,
    ) -> dict[str, Any]:
        return self._inner.update_mainline_pr_branch(
            repo, pr_id, expected_head=expected_head, expected_base_branch=expected_base_branch,
            allowed_base_branch=allowed_base_branch,
        )

    def merge_mainline_pr(
        self, issue_ref: str, *, repo: str, pr_id: str, expected_head: str, expected_base_branch: str,
        allow_auto_merge: bool = False, allow_merge_queue: bool = False,
        merge_method: str | None = None, confirm_cid: int | None = None,
        allowed_base_branch: str | None = None,
    ) -> Any:
        return self._inner.merge_mainline_pr(
            issue_ref, repo=repo, pr_id=pr_id, expected_head=expected_head,
            expected_base_branch=expected_base_branch, allow_auto_merge=allow_auto_merge,
            allow_merge_queue=allow_merge_queue, merge_method=merge_method, confirm_cid=confirm_cid,
            allowed_base_branch=allowed_base_branch,
        )


def _hold_lock_subprocess(lock_file: Path, hold_seconds: float, ready_file: Path) -> subprocess.Popen[str]:
    """Spawn an independent child process that holds a real cross-platform file lock on `lock_file`."""
    script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(SRC_DIR)!r})
from xxn_lite_loop.write_log import file_lock

target = Path({str(lock_file)!r})
with file_lock(target, timeout_seconds=5.0):
    Path({str(ready_file)!r}).write_text("LOCKED", encoding="utf-8")
    time.sleep({hold_seconds!r})
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while not ready_file.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f"Lock-holder child exited prematurely: {out} {err}")
        if time.monotonic() > deadline:
            proc.kill()
            raise TimeoutError("Timed out waiting for lock-holder child to acquire lock")
        time.sleep(0.01)
    return proc


class TestCliInvocationIsolation(unittest.TestCase):
    def test_repeated_main_uses_current_paths_and_fresh_options(self) -> None:
        with mock.patch.object(loop_mod, "_dispatch_offline_cmd", return_value=0) as dispatch:
            for prefix in ("first", "second"):
                store, config = f"{prefix}.store", f"{prefix}.json"
                with mock.patch.dict(os.environ, LOOP_STORE=store, LOOP_CONFIG=config):
                    loop_mod.main(["init"])
                    loop_mod.main(["--store", "override", "--config", "local", "init", "--extra-repo", "o/r"])
                    loop_mod.main(["init"])
                before, explicit, after = [call.args[0] for call in dispatch.call_args_list[-3:]]
                for args in (before, after):
                    self.assertEqual((args.store, args.config, args.extra_repo), (store, config, []))
                    self.assertFalse(args._store_explicit or args._config_explicit)
                self.assertEqual((explicit.store, explicit.config, explicit.extra_repo), ("override", "local", ["o/r"]))
                self.assertTrue(explicit._store_explicit and explicit._config_explicit)


class TestPR2CArchitectureAndStaticGuards(unittest.TestCase):
    def test_engine_consumers_do_not_read_folded_history(self) -> None:
        pkg = SRC_DIR / "xxn_lite_loop"
        controlled = {
            "records", "asks", "confirms", "confirms_by_ask", "problems", "unit_attempts",
            "by_key", "redo_cutoff", "plans", "active_unanswered_asks",
        }
        allowed = {("att", "asks"), ("derived", "problems")}
        violations = []
        for module in ("mainline", "unit_eval", "status", "actions", "render", "evaluate"):
            path = pkg / "engine" / f"{module}.py"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Attribute) and node.attr in controlled:
                    if (ast.unparse(node.value), node.attr) not in allowed:
                        violations.append(f"{path.name}:{node.lineno} {ast.unparse(node)}")
        self.assertEqual(violations, [])
        for file, name in (("messages.py", "load_hints"), ("engine/state.py", "bind_design_policies")):
            tree = ast.parse((pkg / file).read_text(encoding="utf-8"))
            self.assertNotIn(name, [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)])

    def test_ast_zero_cycles_no_reverse_loop_imports_and_zero_forge_internals(self) -> None:
        pkg_root = SRC_DIR / "xxn_lite_loop"
        py_files = sorted(pkg_root.rglob("*.py"))
        modules_by_name: dict[str, Path] = {}
        reverse_to_loop: list[str] = []

        for py in py_files:
            text = py.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"forge\.(?:data|path)\b", text),
                f"Forbidden forge.data / forge.path reference found in {py.relative_to(REPO_ROOT)}",
            )

            rel = py.relative_to(SRC_DIR).with_suffix("")
            mod_name = ".".join(rel.parts)
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[:-9]
            modules_by_name[mod_name] = py

        mods: dict[str, list[str]] = {}
        for mod_name, py in sorted(modules_by_name.items()):
            text = py.read_text(encoding="utf-8")
            pkg_parts = mod_name.split(".") if py.name == "__init__.py" else mod_name.split(".")[:-1]
            tree = ast.parse(text, filename=str(py))
            deps: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in modules_by_name and alias.name != mod_name:
                            deps.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                        target_base = ".".join(base_parts + ([node.module] if node.module else []))
                    else:
                        target_base = node.module or ""
                    if target_base in modules_by_name and target_base != mod_name:
                        deps.add(target_base)
                    for alias in node.names:
                        cand = f"{target_base}.{alias.name}" if target_base else alias.name
                        if cand in modules_by_name and cand != mod_name:
                            deps.add(cand)
            mods[mod_name] = sorted(deps)
            if mod_name not in {"xxn_lite_loop.cli", "xxn_lite_loop.__main__", "xxn_lite_loop.loop"}:
                if "xxn_lite_loop.loop" in deps:
                    reverse_to_loop.append(mod_name)

        self.assertEqual(reverse_to_loop, [], f"Reverse imports to loop.py detected: {reverse_to_loop}")

        visiting: set[str] = set()
        visited: set[str] = set()
        cycles: list[list[str]] = []

        def dfs(node_name: str, stack: list[str]) -> None:
            visiting.add(node_name)
            stack.append(node_name)
            for dep in mods.get(node_name, []):
                if dep in visiting:
                    cycles.append(stack[stack.index(dep) :] + [dep])
                elif dep not in visited:
                    dfs(dep, stack)
            stack.pop()
            visiting.remove(node_name)
            visited.add(node_name)

        for m in sorted(mods):
            if m not in visited:
                dfs(m, [])
        self.assertEqual(cycles, [], f"Circular imports detected: {cycles}")

        # Verify thin entrypoint on loop.py & canonical exports on defining modules
        for sym in ("build_parser", "main"):
            self.assertTrue(hasattr(loop_mod, sym), f"loop.py missing {sym}")
        self.assertEqual(set(loop_mod.__all__), {"build_parser", "main"})

        for sym in ("MergePendingStore", "record_entry", "CommitStageError", "load_config"):
            self.assertTrue(hasattr(write_ops_mod, sym), f"write_ops.py missing export {sym}")


class TestPR2CCommitStagesLocksAndStopLoss(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".xxn-loop"
        for role in ("搭档", "调度", "巡检"):
            (self.home / "roles" / role).mkdir(parents=True, exist_ok=True)
        self.store_path = self.root / "store.json"
        self.config_path = self.root / "config.json"
        self.config = {"owner": "alice", "repos": ["o/r"]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)
        self.wl_path = self.home / "write-log.jsonl"
        self.wl = JsonlWriteLogStore(self.wl_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path,
        forge_factory: Any | None = None,
    ) -> tuple[int, str, str]:
        full_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            os.chdir(cwd)
            env_patch = mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)})
            with env_patch, redirect_stdout(out_buf), redirect_stderr(err_buf):
                if forge_factory is not None:
                    with mock.patch("xxn_lite_loop.store.FakeForge", side_effect=forge_factory):
                        rc = loop_mod.main(full_argv)
                else:
                    rc = loop_mod.main(full_argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _create_issue(self, title: str = "Demo") -> str:
        intake_md = self.root / f"intake-{title}.md"
        intake_md.write_text(
            "---\nsource: 用户\nrepos:\n  - o/r\n---\n需求正文\n",
            encoding="utf-8",
        )
        rc, out, err = self._run_cli(
            ["new", "--repo", "o/r", "--title", title, "--file", str(intake_md)],
            cwd=self.home / "roles" / "搭档",
        )
        self.assertEqual(rc, 0, f"cmd_new failed: {err}")
        return json.loads(out)["issue"]

    def _track_plan(self, ref, bindings=None, *, version=1, stage_repo=None, error=None):
        stage = {"id": "3.1", "name": "实现", "task": "交付功能", "done_when": ["验证通过"]}
        if stage_repo:
            stage["repo"] = stage_repo
        plan = {"version": version, "gates": {}, "stages": [stage]}
        if bindings is not None:
            plan["repo_tracks"] = bindings
        path = self.root / "plan.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        before = self.store_path.read_bytes(), self.wl_path.read_bytes()
        rc, out, err = self._run_cli(
            ["record", "plan", "--issue", ref, "--file", str(path), "--json"], cwd=self.home / "roles" / "搭档"
        )
        if error:
            self.assertEqual(rc, 1, err)
            self.assertIn(error, err)
            self.assertEqual(before, (self.store_path.read_bytes(), self.wl_path.read_bytes()))
            return
        self.assertEqual(rc, 0, err)
        self.forge.refresh()
        folded = fold_issue(self.forge.get_issue(ref), "alice")
        self.assertEqual(folded.plan["version"], version)
        self.assertEqual(json.loads(out).get("repo_tracks"), folded.plan.get("repo_tracks"))
        return folded.plan.get("repo_tracks")

    def test_te3_single_defaults_and_disabled_test(self):
        ref = self._create_issue()
        self.config["repos_config"] = {"o/r": {"tracks": {"stable": {
            "base": "src/v1", "test": "qa/*", "default_test": "qa/v1",
        }}}}
        self.assertEqual(self._track_plan(ref), {"o/r": {
            "track": "stable", "base_branch": "src/v1", "test_branch": "qa/v1", "release_branch": "src/v1",
        }})
        self.assertIsNone(self._track_plan(ref, {"o/r": {"test_branch": None}}, version=2)["o/r"]["test_branch"])

    def test_te3_mixed_repos_and_cross_track_rejection(self):
        self.config["repos"] = ["o/r", "o/b", "o/plain"]
        self.config["repos_config"] = {
            "o/r": {"tracks": {"a": {"base": "src/*", "test": ["qa/*", "src/*", "out/*"],
                                      "release": "out/*", "default_release": "out/v1"},
                               "b": {"base": "alt", "test": "other", "release": "other-out"}}},
            "o/b": {"tracks": {"dev": {"base": "work"}}},
        }
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        intake = self.root / "multi.md"
        intake.write_text("---\nsource: 用户\nrepos: [o/r, o/plain]\n---\n多仓需求\n", encoding="utf-8")
        rc, out, err = self._run_cli(
            ["new", "--repo", "o/r", "--title", "multi", "--file", str(intake)], cwd=self.home / "roles" / "搭档"
        )
        self.assertEqual(rc, 0, err)
        ref = json.loads(out)["issue"]
        good = {"track": "a", "base_branch": "src/v1", "test_branch": "qa/v1"}
        for bad in [
            {}, {"o/r": good, "o/typo": {}}, {"o/r": good, "o/plain": {"track": "a"}}, {"o/r": {"track": "a"}},
            {"o/r": {"track": "missing"}}, {"o/r": {**good, "typo": True}},
            *({"o/r": {**good, key: value}} for key, value in [
                ("base_branch", "alt"), ("test_branch", "other"), ("release_branch", "other-out"),
                ("test_branch", "src/v1"), ("test_branch", "out/v1"), ("test_branch", []),
                ("base_branch", "src/*"), ("release_branch", None),
            ]),
        ]:
            with self.subTest(bad=bad):
                self._track_plan(ref, bad, stage_repo="o/b", error="repo_tracks")
        self.assertEqual(self._track_plan(ref, {"o/r": good}, stage_repo="o/b"), {
            "o/r": {**good, "release_branch": "out/v1"},
            "o/b": {"track": "dev", "base_branch": "work", "test_branch": None, "release_branch": "work"},
        })

    def test_te3_anchor_locks_only_start_even_on_config_drift(self):
        from xxn_lite_loop.baseline_integrity import BaselineAnchorStore
        from xxn_lite_loop.engine import default_baseline_branch

        ref = self._create_issue()
        spec = {"base": "src/*", "default_base": "src/v1", "test": "qa/*"}
        self.config["repos_config"] = {"o/r": {"tracks": {"a": spec}}}
        self._track_plan(ref)
        branch = default_baseline_branch(self.forge.get_issue(ref))
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            BaselineAnchorStore().record_anchor_immutable(ref, "o/r", branch, "1" * 40)
        self._track_plan(ref, {"o/r": {"base_branch": "src/v2"}}, version=2, error="已切基线")
        spec["default_base"] = "src/v2"
        self._track_plan(ref, version=2, error="已切基线")
        revised = {"base_branch": "src/v1", "test_branch": "qa/v2", "release_branch": "src/v3"}
        self.assertEqual(self._track_plan(ref, {"o/r": revised}, version=2)["o/r"], {"track": "a", **revised})
        self.config.pop("repos_config")
        self._track_plan(ref, version=3, error="已切基线")

    def test_te3_remote_baseline_and_read_failure(self):
        from xxn_lite_loop.forge import ForgeNotFoundError

        ref = self._create_issue()
        self.config["repos_config"] = {"o/r": {"tracks": {"a": {"base": "src/*", "default_base": "src/a"}}}}
        self._track_plan(ref)
        changed = {"o/r": {"base_branch": "src/b"}}
        for platform, endpoint, key in (
            ("github", "repos/o/r/branches/loop%2F", "sha"),
            ("gitlab", "projects/o%2Fr/repository/branches/loop%2F", "id"),
        ):
            with self.subTest(platform=platform), mock.patch.object(FakeForge, "_client", create=True) as client:
                client.platform = platform
                client.get_json.return_value = {"commit": {key: "a" * 40}}
                self._track_plan(ref, changed, version=2, error="已切基线")
                self.assertTrue(client.get_json.call_args.args[0].startswith(endpoint))
                client.get_json.side_effect = ForgeNetworkError("offline")
                self._track_plan(ref, changed, version=2, error="无法核验")
        with mock.patch.object(FakeForge, "_client", create=True) as client:
            client.platform = "github"
            client.get_json.side_effect = [ForgeNotFoundError("no branch"), {"default_branch": "trunk"}]
            self.assertEqual(self._track_plan(ref, changed, version=2)["o/r"]["base_branch"], "src/b")

    def _seed_delivery_brief(self, ref, repos):
        from xxn_lite_loop.forge import now_iso
        from xxn_lite_loop.schema import render_record_comment

        brief = {
            "v": 1, "kind": "brief", "key": "brief:3.1#1", "by": "调度", "stage": "3.1", "attempt": 1,
            "refs": [], "title": "交付", "session": "阶段", "repos": repos, "done_when": ["验证通过"], "at": now_iso(),
        }
        comment = self.forge.add_comment(ref, render_record_comment("Demo", brief, "交付"), author="alice")
        self.wl.append(ref, comment, brief)

    def test_te3_issued_brief_locks_start_without_anchor(self):
        ref = self._create_issue()
        self.config["repos_config"] = {"o/r": {"tracks": {"a": {"base": "src/*", "default_base": "src/a"}}}}
        self._track_plan(ref)
        self._seed_delivery_brief(ref, ["o/r"])
        self._track_plan(ref, {"o/r": {"base_branch": "src/b"}}, version=2, error="已切基线或发出")

    def test_te3_repo_case_aliases_share_one_binding_and_lock(self):
        from xxn_lite_loop.baseline_integrity import BaselineAnchorStore
        from xxn_lite_loop.engine import default_baseline_branch

        ref = self._create_issue()
        self.config["repos_config"] = {"O/R": {"tracks": {"dev": {"base": "src/*", "default_base": "src/a"}}}}
        for bindings in ({"o/r": {}, "O/R": {}}, {"o/r ": {}}):
            with self.subTest(bindings=bindings):
                self._track_plan(ref, bindings, stage_repo="O/R", error="repo_tracks")
        tracks = self._track_plan(ref, {"O/R": {"base_branch": "src/b"}}, stage_repo="O/R")
        self.assertEqual(list(tracks), ["o/r"])
        self.assertEqual(tracks["o/r"]["base_branch"], "src/b")
        branch = default_baseline_branch(self.forge.get_issue(ref))
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            BaselineAnchorStore().record_anchor_immutable(ref, "O/R", branch, "1" * 40)
        self._track_plan(ref, {"o/r": {"base_branch": "src/c"}}, version=2, error="已切基线")

    def test_te3_reassigned_stage_keeps_history_when_repo_returns(self):
        from xxn_lite_loop.forge import ForgeNotFoundError

        ref = self._create_issue()
        self.config["repos_config"] = {
            "o/b": {"tracks": {"dev": {"base": "src/*", "default_base": "src/a"}}},
            "o/c": {"tracks": {"dev": {"base": "work"}}},
        }
        original = self._track_plan(ref, stage_repo="o/b")
        self._seed_delivery_brief(ref, ["o/r", "o/b"])
        self._track_plan(ref, original, version=2, stage_repo="o/c", error="非参与仓")
        with mock.patch.object(FakeForge, "_client", create=True) as client:
            client.platform = "github"
            client.get_json.return_value = {"commit": {"sha": "a" * 40}}
            self._track_plan(ref, version=2, stage_repo="o/c", error="已切基线")
            client.get_json.side_effect = [ForgeNotFoundError("no branch"), {"default_branch": "trunk"}]
            self.assertEqual(list(self._track_plan(ref, version=2, stage_repo="o/c")), ["o/c"])
        self._track_plan(ref, {"O/B": {"base_branch": "src/b"}}, version=3, stage_repo="O/B", error="已切基线")
        self.assertEqual(self._track_plan(ref, version=3, stage_repo="o/b"), original)

    def test_te3_unregistered_repo_does_not_use_default_adapter(self):
        from xxn_lite_loop.forge import ForgeNotFoundError
        from xxn_lite_loop.forge_factory import MultiRepoForge
        from xxn_lite_loop.schema import ValidationError

        default = mock.Mock()
        default._client.platform = "github"
        default._client.get_json.side_effect = [ForgeNotFoundError("no branch"), {"default_branch": "trunk"}]
        router = MultiRepoForge(main_repo="o/r", default_adapter=default,
                                repo_adapters={"o/r": default}, repo_targets={})
        with self.assertRaises(ValidationError):
            write_ops_mod._remote_baseline_exists(router, "o/b", "loop/demo")
        default._client.get_json.assert_not_called()
        self.assertFalse(write_ops_mod._remote_baseline_exists(router, "O/R", "loop/demo"))
        self.assertEqual(default._client.get_json.call_args_list[0].args[0], "repos/o/r/branches/loop%2Fdemo")

    def test_three_stage_exit_codes_stage_a_guard_stage_b_retryable_stage_b_rc4_and_stage_c_nonfatal(self) -> None:
        issue_ref = self._create_issue("StageTest")
        partner_dir = self.home / "roles" / "搭档"
        run_md = self.root / "run.md"
        run_md.write_text("---\nstate: on\n---\n开始\n", encoding="utf-8")

        # 1. Stage A (rc=1): pre-write 403 auth error guarantees ZERO writes
        def _prewrite_403_forge(path: str) -> FakeForge:
            f = FakeForge(path)
            f.add_comment = mock.MagicMock(side_effect=ForgeAuthError("403 forbidden before write"))  # type: ignore[method-assign]
            return f

        before_cnt = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])
        before_log_lines = self.wl_path.read_text(encoding="utf-8").splitlines()
        rc_a, _, err_a = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
            cwd=partner_dir,
            forge_factory=_prewrite_403_forge,
        )
        self.assertEqual(rc_a, 1)
        self.assertIn("403 forbidden", err_a)
        self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), before_cnt)
        self.assertEqual(self.wl_path.read_text(encoding="utf-8").splitlines(), before_log_lines)

        # 2. Guard block (rc=2)
        rc_g, _, err_g = self._run_cli(["guard", "--", "gh", "issue", "comment", "1"], cwd=partner_dir)
        self.assertEqual(rc_g, 2)
        self.assertIn("GUARD BLOCKED", err_g)

        # 3. Stage B retryable network/rate-limit error (rc=3, clean ERROR without traceback)
        def _net_err_forge(path: str) -> FakeForge:
            f = FakeForge(path)
            f.add_comment = mock.MagicMock(side_effect=ForgeNetworkError("timeout sending comment", sent=True))  # type: ignore[method-assign]
            return f

        rc_b3, _, err_b3 = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
            cwd=partner_dir,
            forge_factory=_net_err_forge,
        )
        self.assertEqual(rc_b3, 3)
        self.assertIn("ERROR:", err_b3)
        self.assertNotIn("Traceback", err_b3)

        # 4. Stage B local write-log OSError after remote comment landed -> rc=4 with BOTH stderr & JSON stdout
        with mock.patch.object(JsonlWriteLogStore, "append", side_effect=OSError("No space left on device")):
            rc_b4, out_b4, err_b4 = self._run_cli(
                ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
                cwd=partner_dir,
            )
        self.assertEqual(rc_b4, 4)
        self.assertIn("No space left on device", err_b4)
        fresh_issue = FakeForge(self.store_path).get_issue(issue_ref)
        landed_cid = fresh_issue["comments"][-1]["id"]
        expected_void = f"loop void --issue {issue_ref} --comment {landed_cid} --reason <作废原因>"
        self.assertIn(expected_void, err_b4)
        self.assertNotIn("loop sync", err_b4)
        payload_b4 = json.loads(out_b4)
        self.assertEqual(payload_b4["exit_code"], 4)
        self.assertEqual(payload_b4["comment_id"], landed_cid)
        self.assertEqual(payload_b4["landed_comment_ids"], [landed_cid])
        self.assertIn(expected_void, payload_b4["recovery"])

        # 5. Stage B mid-flight non-retryable 409 in multi-write `cmd_design` after body update -> rc=4, NO bogus void
        design_md = self.root / "design.md"
        design_md.write_text("# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n", encoding="utf-8")

        def _midflight_403_design(path: str) -> FakeForge:
            f = FakeForge(path)
            f.add_comment = mock.MagicMock(side_effect=ForgeConflictError("409 conflict after body update"))  # type: ignore[method-assign]
            return f

        rc_des4, out_des4, err_des4 = self._run_cli(
            ["design", "--issue", issue_ref, "--file", str(design_md)],
            cwd=partner_dir,
            forge_factory=_midflight_403_design,
        )
        self.assertEqual(rc_des4, 4)
        self.assertIn("已更新需求正文", err_des4)
        self.assertNotIn("loop void --issue", err_des4)
        payload_des4 = json.loads(out_des4)
        self.assertEqual(payload_des4["exit_code"], 4)
        self.assertTrue(payload_des4["mutated_body"])
        self.assertNotIn("loop void --issue", payload_des4["recovery"])
        self.assertIn("loop design --issue", payload_des4["recovery"])

        # 6. Stage C derived sync failure (403 on update_issue labels) -> rc=0 + WARNING: + loop sync
        run2_md = self.root / "run2.md"
        run2_md.write_text("---\nstate: off\n---\n暂停\n", encoding="utf-8")

        def _stage_c_403_forge(path: str) -> FakeForge:
            f = FakeForge(path)
            f.update_issue = mock.MagicMock(side_effect=ForgeAuthError("403 label sync forbidden"))  # type: ignore[method-assign]
            return f

        rc_c, out_c, err_c = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--key", "run:2", "--file", str(run2_md)],
            cwd=partner_dir,
            forge_factory=_stage_c_403_forge,
        )
        self.assertEqual(rc_c, 0)
        self.assertIn("\t新记", out_c)
        self.assertIn("WARNING:", err_c)
        self.assertIn(f"loop sync --issue {issue_ref}", err_c)

    def test_pr2a_stoploss_sec_r3_b1_replay_succeeds_under_held_write_log_lock_while_corrupt_log_rejects(self) -> None:
        issue_ref = self._create_issue("ReplayLock")
        partner_dir = self.home / "roles" / "搭档"
        run_md = self.root / "run1.md"
        run_md.write_text("---\nstate: on\n---\n启动\n", encoding="utf-8")

        rc1, out1, err1 = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
            cwd=partner_dir,
        )
        self.assertEqual(rc1, 0, err1)
        self.assertIn("\t新记", out1)
        comments_before = len(FakeForge(self.store_path).get_issue(issue_ref)["comments"])
        log_before = self.wl_path.read_text(encoding="utf-8")

        # Hold the real write-log.jsonl.lock in another OS process and shorten lock timeout to 40ms
        lock_file = self.wl_path.parent / f"{self.wl_path.name}.lock"
        ready_file = self.root / "wl.ready"
        proc = _hold_lock_subprocess(lock_file, 0.8, ready_file)
        try:
            def _short_file_lock(lp: Path, *, timeout_seconds: float = 60.0) -> Any:
                return _orig_file_lock(lp, timeout_seconds=0.04)

            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_file_lock):
                rc2, out2, err2 = self._run_cli(
                    ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
                    cwd=partner_dir,
                )
        finally:
            proc.communicate(timeout=5)

        self.assertEqual(rc2, 0, f"Replay under held write-log lock must return rc=0, got err={err2}")
        self.assertIn("\t已存在", out2)
        self.assertEqual(len(FakeForge(self.store_path).get_issue(issue_ref)["comments"]), comments_before)
        self.assertEqual(self.wl_path.read_text(encoding="utf-8"), log_before)

        # Corrupt an interior line of write-log.jsonl -> replay MUST still fail rc=1 (WriteLogCorruptedError)
        lines = self.wl_path.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(lines), 2)
        corrupted = [lines[0], "{broken-interior-json", *lines[1:]]
        self.wl_path.write_text("\n".join(corrupted) + "\n", encoding="utf-8")

        rc3, _, err3 = self._run_cli(
            ["record", "run", "--issue", issue_ref, "--key", "run:1", "--file", str(run_md)],
            cwd=partner_dir,
        )
        self.assertEqual(rc3, 1)
        self.assertIn("损坏", err3)

    def test_pr2a_stoploss_qual_r3_b2_multi_issue_patrol_lock_timeout_exit_codes(self) -> None:
        iss1 = self._create_issue("PatrolOne")
        iss2 = self._create_issue("PatrolTwo")
        patrol_dir = self.home / "roles" / "巡检"

        # Seed a mismatch on both issues so patrol tries to write on iss1 and iss2
        f = FakeForge(self.store_path)
        for ref in (iss1, iss2):
            f.add_comment(
                ref,
                "alice",
                '手动插入未入账评论\n\n<!-- loop:v1\n{"v":1,"kind":"run","key":"run:99","by":"搭档","stage":"","refs":[],"state":"on","at":"2026-04-20T00:00:00Z"}\n-->',
            )

        def _short_file_lock(lp: Path, *, timeout_seconds: float = 60.0) -> Any:
            return _orig_file_lock(lp, timeout_seconds=0.04)

        # Case 1: Lock on iss1 held (0 writes committed) -> Stage A rc=1, zero patrol comments written
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            lock1 = issue_lock_path(iss1, fallback_dir=self.root)
            lock2 = issue_lock_path(iss2, fallback_dir=self.root)
        ready1 = self.root / "l1.ready"
        proc1 = _hold_lock_subprocess(lock1, 0.8, ready1)
        try:
            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_file_lock):
                rc_zero, _, err_zero = self._run_cli(["patrol"], cwd=patrol_dir)
        finally:
            proc1.communicate(timeout=5)
        self.assertEqual(rc_zero, 1, f"Zero-write patrol lock timeout must return rc=1, got {err_zero}")
        self.assertFalse(fold_issue(FakeForge(self.store_path).get_issue(iss1), "alice").reconcile_patrols)
        self.assertFalse(fold_issue(FakeForge(self.store_path).get_issue(iss2), "alice").reconcile_patrols)

        # Case 2: Lock on iss2 held while iss1 commits -> Stage B rc=3 (NEVER misleading rc=1!), iss1 finding kept
        ready2 = self.root / "l2.ready"
        proc2 = _hold_lock_subprocess(lock2, 0.8, ready2)
        try:
            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_file_lock):
                rc_partial, _, err_partial = self._run_cli(["patrol"], cwd=patrol_dir)
        finally:
            proc2.communicate(timeout=5)
        self.assertEqual(rc_partial, 3, f"Partial-commit patrol lock timeout must return rc=3, got {err_partial}")
        self.assertIn("已提交", err_partial)
        self.assertTrue(fold_issue(FakeForge(self.store_path).get_issue(iss1), "alice").reconcile_patrols)
        self.assertFalse(fold_issue(FakeForge(self.store_path).get_issue(iss2), "alice").reconcile_patrols)

    def test_b4_issue_lock_serializes_write_entrypoints_and_refreshes_inside_lock(self) -> None:
        issue_ref = self._create_issue("B4Lock")
        partner_dir = self.home / "roles" / "搭档"
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            lock_file = issue_lock_path(issue_ref, fallback_dir=self.root)

        def _short_file_lock(lp: Path, *, timeout_seconds: float = 60.0) -> Any:
            return _orig_file_lock(lp, timeout_seconds=0.04)

        # Hold per-issue lock and verify `cmd_ask_downgrade` & `cmd_void` respect B4 lock
        ready = self.root / "b4.ready"
        proc = _hold_lock_subprocess(lock_file, 0.8, ready)
        try:
            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_file_lock):
                rc_dg, _, err_dg = self._run_cli(
                    ["ask-downgrade", "--issue", issue_ref, "--to", "直行"],
                    cwd=partner_dir,
                )
                rc_vd, _, err_vd = self._run_cli(
                    ["void", "--issue", issue_ref, "--comment", "1", "--reason", "测试锁"],
                    cwd=partner_dir,
                )
        finally:
            proc.communicate(timeout=5)
        self.assertEqual(rc_dg, 1, err_dg)
        self.assertEqual(rc_vd, 1, err_vd)
        self.assertNotIn("ask:降档:直行:1", fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice").by_key)
        self.assertNotIn("void:1", fold_issue(FakeForge(self.store_path).get_issue(issue_ref), "alice").by_key)

        # After lock released, ask-downgrade succeeds cleanly
        rc_ok, out_ok, err_ok = self._run_cli(
            ["ask-downgrade", "--issue", issue_ref, "--to", "直行"],
            cwd=partner_dir,
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(json.loads(out_ok)["key"], "ask:降档:直行:1")

    def test_protocol_only_host_store_without_data_or_path_attrs_works_for_next_and_patrol(self) -> None:
        issue_ref = self._create_issue("ProtocolOnly")
        wrapped = _NoAttrForgeWrapper(FakeForge(self.store_path), self.root)
        self.assertFalse(hasattr(wrapped, "data"))
        self.assertFalse(hasattr(wrapped, "path"))

        out_next = io.StringIO()
        next_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "next", "--issue", issue_ref]
        )
        from xxn_lite_loop.commands_partner import cmd_next
        from xxn_lite_loop.patrol import cmd_patrol
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(out_next):
            rc_n = cmd_next(next_args, wrapped, self.config, host_store=wrapped)
        self.assertEqual(rc_n, 0)
        parsed = json.loads(out_next.getvalue())
        self.assertIn("actions", parsed)

        out_patrol = io.StringIO()
        patrol_args = loop_mod.build_parser().parse_args(
            ["--store", str(self.store_path), "--config", str(self.config_path), "patrol", "--issue", issue_ref]
        )
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.home / "roles" / "巡检")
            with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}), redirect_stdout(out_patrol):
                rc_p = cmd_patrol(patrol_args, wrapped, self.config, write_log=self.wl, host_store=wrapped)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(rc_p, 0)
        self.assertEqual(json.loads(out_patrol.getvalue())["findings"], [])

    def test_cmd_receipt_stage_b_partial_rc4_and_stage_c_nonfatal_warning(self) -> None:
        issue_ref = self._create_issue("ReceiptStages")
        partner_dir = self.home / "roles" / "搭档"
        sched_dir = self.home / "roles" / "调度"

        # Seed plan v1 + run=on + brief:1#1
        plan_md = self.root / "plan.md"
        plan_md.write_text(
            "---\nversion: 1\ntier: 定型\ngates: {}\nreview_limit: 3\nretro: false\nconfirm:\n  需求设计: 开\n  测试期望: 开\n  合并进基线: 开\n  合并主分支: 开\nstages:\n  - id: \"1\"\n    name: 需求分析\n    task: 需求澄清与拆解\n    done_when:\n      - 完成设计\n---\n路线 v1\n",
            encoding="utf-8",
        )
        rc_p, _, err_p = self._run_cli(["record", "plan", "--issue", issue_ref, "--file", str(plan_md)], cwd=partner_dir)
        self.assertEqual(rc_p, 0, err_p)
        rc_b, out_b, err_b = self._run_cli(
            ["brief", "--issue", issue_ref, "--stage", "1", "--attempt", "1", "--session", "阶段"],
            cwd=sched_dir,
        )
        self.assertEqual(rc_b, 0, err_b)
        binfo = json.loads(out_b)
        self.assertNotIn("workdir", binfo)
        fq_brief = binfo["fq_key"]
        repo_part, num_part = issue_ref.rsplit("#", 1)
        work_dir = self.home / "work" / f"{repo_part.replace('/', '+')}-{num_part}" / "1#1" / repo_part.replace("/", "+")
        work_dir.mkdir(parents=True, exist_ok=True)

        design_doc = work_dir / "design.md"
        design_doc.write_text("# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n", encoding="utf-8")
        checks_yaml = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 已验证"
            for i, dw in enumerate(binfo["done_when"])
        )
        rcpt_md = work_dir / "receipt.md"
        rcpt_md.write_text(
            f"---\nstatus: 完成\nchecks:\n{checks_yaml}\n---\n阶段 1 完成说明\n",
            encoding="utf-8",
        )

        # Case 1: Stage B mid-flight 403 after body + design comment landed -> rc=4 with landed design comment_id
        def _receipt_partial_403(path: str) -> FakeForge:
            f = FakeForge(path)
            orig_add = f.add_comment
            calls = {"n": 0}

            def _flaky_add(*args: Any, **kwargs: Any) -> dict[str, Any]:
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise ForgeAuthError("403 forbidden on receipt comment after design landed")
                return orig_add(*args, **kwargs)

            f.add_comment = _flaky_add  # type: ignore[method-assign]
            return f

        rc4, _, err4 = self._run_cli(
            ["receipt", "--brief", fq_brief, "--file", str(rcpt_md), "--design-file", str(design_doc)],
            cwd=work_dir,
            forge_factory=_receipt_partial_403,
        )
        self.assertEqual(rc4, 4, err4)
        self.assertIn("已更新需求正文", err4)
        landed_design_cid = FakeForge(self.store_path).get_issue(issue_ref)["comments"][-1]["id"]
        self.assertIn(f"loop void --issue {issue_ref} --comment {landed_design_cid} --reason <作废原因>", err4)

        # Case 2: Fresh issue where Stage C derived sync returns 403 -> rc=0 + WARNING:
        issue2 = self._create_issue("ReceiptStageC")
        self.assertEqual(
            self._run_cli(["record", "plan", "--issue", issue2, "--file", str(plan_md)], cwd=partner_dir)[0], 0
        )
        rc_b2, out_b2, err_b2 = self._run_cli(
            ["brief", "--issue", issue2, "--stage", "1", "--attempt", "1", "--session", "阶段"],
            cwd=sched_dir,
        )
        self.assertEqual(rc_b2, 0, err_b2)
        binfo2 = json.loads(out_b2)
        self.assertNotIn("workdir", binfo2)
        repo2, num2 = issue2.rsplit("#", 1)
        work_dir2 = self.home / "work" / f"{repo2.replace('/', '+')}-{num2}" / "1#1" / repo2.replace("/", "+")
        work_dir2.mkdir(parents=True, exist_ok=True)
        (work_dir2 / "receipt.md").write_text(rcpt_md.read_text(encoding="utf-8"), encoding="utf-8")

        def _stage_c_403(path: str) -> FakeForge:
            f = FakeForge(path)
            f.update_issue = mock.MagicMock(side_effect=ForgeAuthError("403 label sync forbidden"))  # type: ignore[method-assign]
            return f

        rc0, out0, err0 = self._run_cli(
            ["receipt", "--brief", binfo2["fq_key"], "--file", str(work_dir2 / "receipt.md")],
            cwd=work_dir2,
            forge_factory=_stage_c_403,
        )
        self.assertEqual(rc0, 0, err0)
        self.assertIn("\t新记", out0)
        self.assertIn("WARNING:", err0)
        self.assertIn(f"loop sync --issue {issue2}", err0)

    def test_pr2c_r1_regressions_fullwidth_lock_sync_partial_new_recovery_and_patrol_structured_output(self) -> None:
        partner_dir = self.home / "roles" / "搭档"
        patrol_dir = self.home / "roles" / "巡检"
        iss1 = self._create_issue("R1RegOne")
        iss2 = self._create_issue("R1RegTwo")

        # 1. Sec-B1: Full-width Unicode digits `o/r#１` MUST hash to the exact same issue_lock as `o/r#1`
        with mock.patch.dict(os.environ, {"XXN_LOOP_HOME": str(self.home)}):
            lock1 = issue_lock_path(iss1, fallback_dir=self.root)
            lock_fw = issue_lock_path("o/r#１", fallback_dir=self.root)
        self.assertEqual(lock1, lock_fw)

        def _short_file_lock(lp: Path, *, timeout_seconds: float = 60.0) -> Any:
            return _orig_file_lock(lp, timeout_seconds=0.04)

        ready_fw = self.root / "fw.ready"
        proc_fw = _hold_lock_subprocess(lock1, 0.8, ready_fw)
        try:
            with mock.patch("xxn_lite_loop.write_log.file_lock", side_effect=_short_file_lock):
                rc_fw, _, err_fw = self._run_cli(["sync", "--issue", "o/r#１"], cwd=partner_dir)
        finally:
            proc_fw.communicate(timeout=5)
        self.assertEqual(rc_fw, 1, f"Full-width issue ref must block on same issue_lock, got {err_fw}")

        # 2. Sec-B2: Single-issue `loop sync` where update_issue(labels) succeeds & ledger comment gets 403 -> rc=4
        def _sync_ledger_403(path: str) -> FakeForge:
            f = FakeForge(path)
            f.update_comment = mock.MagicMock(side_effect=ForgeAuthError("403 forbidden updating ledger"))  # type: ignore[method-assign]
            f.add_comment = mock.MagicMock(side_effect=ForgeAuthError("403 forbidden adding ledger"))  # type: ignore[method-assign]
            return f

        rc_syn, out_syn, err_syn = self._run_cli(
            ["sync", "--issue", iss1],
            cwd=partner_dir,
            forge_factory=_sync_ledger_403,
        )
        self.assertEqual(rc_syn, 4, err_syn)
        syn_payload = json.loads(out_syn)
        self.assertEqual(syn_payload["exit_code"], 4)
        self.assertTrue(syn_payload["labels_updated"])
        self.assertFalse(syn_payload["ledger_updated"])
        self.assertIn(f"loop sync --issue {iss1}", syn_payload["recovery"])

        # 3. Qual-B1: `loop new` after create_issue succeeds and intake comment hits network error -> rc=4 + created issue
        intake_md = self.root / "intake-netfail.md"
        intake_md.write_text("---\nsource: 用户\nrepos:\n  - o/r\n---\n新需求\n", encoding="utf-8")

        def _new_intake_net_fail(path: str) -> FakeForge:
            f = FakeForge(path)
            f.add_comment = mock.MagicMock(side_effect=ForgeNetworkError("connection dropped before intake", sent=False))  # type: ignore[method-assign]
            return f

        rc_new, out_new, err_new = self._run_cli(
            ["new", "--repo", "o/r", "--title", "PartialNew", "--file", str(intake_md)],
            cwd=partner_dir,
            forge_factory=_new_intake_net_fail,
        )
        self.assertEqual(rc_new, 4, err_new)
        new_payload = json.loads(out_new)
        self.assertEqual(new_payload["exit_code"], 4)
        self.assertTrue(new_payload["created_issue"])
        created_ref = new_payload["issue"]
        self.assertTrue(created_ref.startswith("o/r#"))
        self.assertIn("请勿原样重跑", new_payload["recovery"])
        self.assertIn(created_ref, new_payload["recovery"])
        self.assertIn("是否已有 intake 评论", new_payload["recovery"])
        # Structured JSON also present on stderr
        self.assertIn('"created_issue": true', err_new)
        # Executing the recovery command with the EXACT original intake file MUST succeed rc=0!
        rc_rec_intake, out_rec_intake, err_rec_intake = self._run_cli(
            ["record", "intake", "--issue", created_ref, "--file", str(intake_md)],
            cwd=partner_dir,
        )
        self.assertEqual(rc_rec_intake, 0, f"Recovery `loop record intake` with original file failed: {err_rec_intake}")
        self.assertIn("\t新记", out_rec_intake)
        self.assertIsNotNone(fold_issue(FakeForge(self.store_path).get_issue(created_ref), "alice").intake)

        # 3b. R2-B2: `loop receipt --design-file` body updated, first comment 409 -> rc=4 points to `loop receipt` (NOT `loop design`)
        plan_md = self.root / "plan-r2.md"
        plan_md.write_text(
            "---\nversion: 1\ntier: 定型\ngates: {}\nreview_limit: 3\nretro: false\nconfirm:\n  需求设计: 开\n  测试期望: 开\n  合并进基线: 开\n  合并主分支: 开\nstages:\n  - id: \"1\"\n    name: 需求分析\n    task: 需求澄清与拆解\n    done_when:\n      - 完成设计\n---\n路线 v1\n",
            encoding="utf-8",
        )
        self.assertEqual(self._run_cli(["record", "plan", "--issue", created_ref, "--file", str(plan_md)], cwd=partner_dir)[0], 0)
        rc_br, out_br, err_br = self._run_cli(
            ["brief", "--issue", created_ref, "--stage", "1", "--attempt", "1", "--session", "阶段"],
            cwd=self.home / "roles" / "调度",
        )
        self.assertEqual(rc_br, 0, err_br)
        binfo_r2 = json.loads(out_br)
        self.assertNotIn("workdir", binfo_r2)
        repo_r2, num_r2 = created_ref.rsplit("#", 1)
        wd_r2 = self.home / "work" / f"{repo_r2.replace('/', '+')}-{num_r2}" / "1#1" / repo_r2.replace("/", "+")
        wd_r2.mkdir(parents=True, exist_ok=True)
        dfile_r2 = wd_r2 / "design.md"
        dfile_r2.write_text("# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n", encoding="utf-8")
        checks_r2 = "\n".join(
            f"  - id: {dw['id'] if isinstance(dw, dict) else f'C{i + 1}'}\n    ok: true\n    evidence: 已验证"
            for i, dw in enumerate(binfo_r2["done_when"])
        )
        rfile_r2 = wd_r2 / "receipt.md"
        rfile_r2.write_text(f"---\nstatus: 完成\nchecks:\n{checks_r2}\n---\n阶段1完成\n", encoding="utf-8")

        def _receipt_body_update_409(path: str) -> FakeForge:
            live = FakeForge(path)
            live.update_issue = mock.MagicMock(side_effect=ForgeConflictError("409 on body update after design comment"))  # type: ignore[method-assign]
            return live

        rc_r4, out_r4, err_r4 = self._run_cli(
            ["receipt", "--brief", binfo_r2["fq_key"], "--file", str(rfile_r2), "--design-file", str(dfile_r2)],
            cwd=wd_r2,
            forge_factory=_receipt_body_update_409,
        )
        self.assertEqual(rc_r4, 4, err_r4)
        r4_payload = json.loads(out_r4)
        self.assertIn("loop receipt --brief", r4_payload["recovery"])
        self.assertNotIn("loop design", r4_payload["recovery"])
        # Re-running the suggested `loop receipt` succeeds rc=0!
        rc_r0, _, err_r0 = self._run_cli(
            ["receipt", "--brief", binfo_r2["fq_key"], "--file", str(rfile_r2), "--design-file", str(dfile_r2)],
            cwd=wd_r2,
        )
        self.assertEqual(rc_r0, 0, err_r0)

        # 4. Sec-B3 / Qual-B2 / R2-B3: Patrol commits iss1 (non-anomaly 失联 finding with Stage C sync 403), then hits 403 reading iss2
        # -> rc=4, preserves BOTH `committed_entries` (for iss1) AND `sync_warning` in stdout + stderr JSON!
        from xxn_lite_loop.schema import render_record_comment

        f = FakeForge(self.store_path)
        for ref in (iss1, iss2):
            iss_obj = f.get_issue(ref)
            for rec_body in (
                {"v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [], "version": 1, "stages": [{"id": "1", "name": "承接", "task": "承接", "done_when": ["C1"]}], "gates": {"进入需求规划": "自动"}, "at": "2026-04-20T00:00:00Z"},
                {"v": 1, "kind": "run", "key": "run:88", "by": "搭档", "stage": "", "refs": [], "state": "on", "at": "2026-04-20T00:00:01Z"},
                {"v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "refs": [], "title": "StageC", "session": "阶段", "done_when": ["C1"], "at": "2026-04-20T00:00:02Z"},
            ):
                c = f.add_comment(ref, render_record_comment(iss_obj["title"], rec_body, rec_body["kind"]), author="alice")
                self.wl.append(ref, c, rec_body)
            f.set_session(f"{ref}:brief:1#1", state="exited", exit_reason="crashed")

        def _patrol_sync403_then_second403(path: str) -> FakeForge:
            live = FakeForge(path)
            orig_get = live.get_issue

            def _get(ref: str) -> dict[str, Any]:
                if ref == iss2:
                    raise ForgeAuthError("403 forbidden reading second issue")
                return orig_get(ref)

            live.get_issue = _get  # type: ignore[method-assign]
            live.update_issue = mock.MagicMock(side_effect=ForgeAuthError("403 label sync forbidden on iss1"))  # type: ignore[method-assign]
            return live

        rc_p4, out_p4, err_p4 = self._run_cli(
            ["patrol"],
            cwd=patrol_dir,
            forge_factory=_patrol_sync403_then_second403,
        )
        self.assertEqual(rc_p4, 4, err_p4)
        p4_payload = json.loads(out_p4)
        self.assertEqual(p4_payload["exit_code"], 4)
        self.assertEqual(p4_payload["issue"], iss2)
        self.assertEqual(len(p4_payload["committed_entries"]), 1)
        self.assertEqual(p4_payload["committed_entries"][0]["issue"], iss1)
        self.assertIn("sync_warning", p4_payload)
        self.assertIn(f"loop sync --issue {iss1}", p4_payload["sync_warning"])
        self.assertNotIn(f"loop void --issue {iss2}", p4_payload["recovery"])
        self.assertIn("无需作废", p4_payload["recovery"])
        self.assertIn('"sync_warning"', err_p4)

        # 5. Sec-B4 / Qual-B3: Patrol Stage C sync 403 -> rc=0, WARNING on stderr AND `sync_warning` in JSON stdout
        def _patrol_stage_c_403(path: str) -> FakeForge:
            live = FakeForge(path)
            live.update_issue = mock.MagicMock(side_effect=ForgeAuthError("403 label sync forbidden on patrol"))  # type: ignore[method-assign]
            return live

        rc_pc, out_pc, err_pc = self._run_cli(
            ["patrol", "--issue", iss2],
            cwd=patrol_dir,
            forge_factory=_patrol_stage_c_403,
        )
        self.assertEqual(rc_pc, 0, err_pc)
        pc_payload = json.loads(out_pc)
        self.assertEqual(len(pc_payload["findings"]), 1)
        self.assertIn("sync_warning", pc_payload)
        self.assertIn(f"loop sync --issue {iss2}", pc_payload["sync_warning"])
        self.assertIn("WARNING:", err_pc)

        # 6. R2 Note: `sync` ledger network timeout returns rc=3 with ledger_status="unknown" (not ledger_updated=False)
        def _sync_ledger_net_timeout(path: str) -> FakeForge:
            live = FakeForge(path)
            live.update_comment = mock.MagicMock(side_effect=ForgeNetworkError("lost ledger response", sent=True))  # type: ignore[method-assign]
            live.add_comment = mock.MagicMock(side_effect=ForgeNetworkError("lost ledger response", sent=True))  # type: ignore[method-assign]
            return live

        rc_s3, out_s3, err_s3 = self._run_cli(
            ["sync", "--issue", iss1],
            cwd=partner_dir,
            forge_factory=_sync_ledger_net_timeout,
        )
        self.assertEqual(rc_s3, 3, err_s3)
        s3_payload = json.loads(out_s3)
        self.assertEqual(s3_payload["ledger_status"], "unknown")
        self.assertNotIn("ledger_updated", s3_payload)


if __name__ == "__main__":
    unittest.main()
