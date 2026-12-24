"""Unit tests for gate/self_host_upgrade.py, AGENTS.md Section 8, and .xxn-loop/hints.md (TE-7, TE-8)."""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
for entry in (str(REPO_ROOT), str(SRC_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gate import self_host_upgrade as shu  # noqa: E402
from gate.tests.claim_git_helpers import GIT_COMMAND, IGNORE_GIT_MAINTENANCE, disable_auto_maintenance
from xxn_lite_loop import __version__ as LOOP_VERSION  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402

SCRIPT_PATH = REPO_ROOT / "gate" / "self_host_upgrade.py"
STDLIB_ALLOWED: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}

_PYPROJECT_TEMPLATE = """[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "xxn-lite-loop"
version = "4.1.2"
requires-python = ">=3.11"
dependencies = []

[tool.hatch.build.targets.wheel]
packages = ["src/xxn_lite_loop"]

[tool.hatch.build.targets.wheel.force-include]
"SKILL.md" = "xxn_lite_loop/assets/SKILL.md"
"README.md" = "xxn_lite_loop/assets/README.md"
"CHANGELOG.md" = "xxn_lite_loop/assets/CHANGELOG.md"
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [*GIT_COMMAND, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}")
    return proc.stdout.strip()


def _write_files(root: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _init_fixture_repo(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init")
    disable_auto_maintenance(repo)
    _git(repo, "checkout", "-B", "main")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "core.autocrlf", "false")

    v1_files = {
        "pyproject.toml": _PYPROJECT_TEMPLATE.encode("utf-8"),
        "SKILL.md": b"# Skill v1\n",
        "README.md": b"# Readme v1\n",
        "CHANGELOG.md": b"# Changelog v1\n",
        "src/xxn_lite_loop/__init__.py": b'__version__ = "4.1.2"\n',
        "src/xxn_lite_loop/cli.py": b'def main() -> int:\n    return 0\n',
        "src/xxn_lite_loop/methods/common.md": b"# Common v1\n",
    }
    _write_files(repo, v1_files)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v1")
    sha1 = _git(repo, "rev-parse", "main")

    v2_updates = {
        "CHANGELOG.md": b"# Changelog v2\n",
        "src/xxn_lite_loop/cli.py": b'def main() -> int:\n    return 0  # v2\n',
    }
    _write_files(repo, v2_updates)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v2")
    sha2 = _git(repo, "rev-parse", "main")
    return repo, sha1, sha2


def _materialize_manifest(repo: Path, ref: str, pkg_dir: Path) -> None:
    _, manifest = shu.load_expected_manifest(repo, ref)
    if pkg_dir.exists():
        for item in sorted(pkg_dir.rglob("*"), reverse=True):
            if item.is_file() or item.is_symlink():
                item.unlink()
            elif item.is_dir():
                item.rmdir()
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in manifest.items():
        target = pkg_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _idle_status_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "owner": "tester",
        "summary": {
            "total_issues": 0,
            "active_session_count": 0,
            "pending_action_count": 0,
            "idle": True,
            "patrol_needed": False,
        },
        "issues": [],
    }


def _make_status_runner(
    *,
    returncode: int = 0,
    stdout: str | None = None,
    stderr: str = "",
) -> object:
    real_run = subprocess.run

    def _runner(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
        if len(cmd) >= 3 and cmd[1:3] == ["status", "--json"]:
            out = json.dumps(_idle_status_payload()) if stdout is None else stdout
            return subprocess.CompletedProcess(cmd, returncode, out, stderr)
        return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

    return _runner


def _run_main_captured(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = shu.main(argv, **kwargs)  # type: ignore[arg-type]
    return rc, out_buf.getvalue(), err_buf.getvalue()


_PS_SINGLE_QUOTES = frozenset({"'", "\u2018", "\u2019", "\u201a", "\u201b"})
_PS_DOUBLE_QUOTES = frozenset({'"', "\u201c", "\u201d", "\u201e", "\u201f"})
_PS_UNQUOTED_META = frozenset({";", "|", "&", "(", ")", "{", "}", "<", ">", ",", "$", "`", "#", "@"})


def _parse_powershell_native_command(command: str) -> list[str]:
    """Tokenize a single-line command using PowerShell native argument quoting rules."""
    tokens: list[str] = []
    i = 0
    n = len(command)
    while i < n:
        while i < n and command[i].isspace():
            i += 1
        if i >= n:
            break
        ch = command[i]
        if ch in _PS_SINGLE_QUOTES:
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                if command[i] in _PS_SINGLE_QUOTES:
                    if i + 1 < n and command[i + 1] in _PS_SINGLE_QUOTES:
                        buf.append(command[i])
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                buf.append(command[i])
                i += 1
            if not closed:
                raise ValueError(f"unterminated PowerShell single-quoted string: {command!r}")
            tokens.append("".join(buf))
        elif ch in _PS_DOUBLE_QUOTES:
            i += 1
            buf = []
            closed = False
            while i < n:
                cur = command[i]
                if cur in ("$", "`"):
                    raise ValueError(f"unexpected expandable PowerShell char {cur!r} in double quotes: {command!r}")
                if cur in _PS_DOUBLE_QUOTES:
                    if i + 1 < n and command[i + 1] in _PS_DOUBLE_QUOTES:
                        buf.append(cur)
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise ValueError(f"unterminated PowerShell double-quoted string: {command!r}")
            tokens.append("".join(buf))
        else:
            start = i
            while i < n and not command[i].isspace():
                if command[i] in _PS_SINGLE_QUOTES or command[i] in _PS_DOUBLE_QUOTES:
                    raise ValueError(f"unexpected embedded quote in bareword token: {command[start:]!r}")
                if command[i] in _PS_UNQUOTED_META:
                    raise ValueError(f"unexpected unquoted PowerShell metacharacter {command[i]!r}: {command!r}")
                i += 1
            tokens.append(command[start:i])
    return tokens


def _host_shell_specs() -> list[tuple[str, list[str]]]:
    if os.name == "nt":
        specs: list[tuple[str, list[str]]] = []
        seen: set[str] = set()
        for name in ("pwsh", "powershell"):
            ps_bin = shutil.which(name)
            if not ps_bin:
                continue
            key = str(Path(ps_bin).resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            specs.append((name, [ps_bin, "-NoProfile", "-NonInteractive", "-Command"]))
        if not specs:
            raise AssertionError("PowerShell executable (pwsh/powershell) not found on Windows")
        return specs

    specs = [("/bin/sh", ["/bin/sh", "-c"])]
    pwsh_bin = shutil.which("pwsh")
    if pwsh_bin:
        specs.append(("pwsh", [pwsh_bin, "-NoProfile", "-NonInteractive", "-Command"]))
    return specs


def _run_recovery_in_shell(shell_argv: list[str], recovery_cmd: str) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [*shell_argv, recovery_cmd],
        cwd=str(REPO_ROOT),
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


class TestSelfHostUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.template, cls.sha1, cls.sha2 = _init_fixture_repo(root)

    def _copy_fixture_repo(self, root: Path) -> tuple[Path, str, str]:
        repo = shutil.copytree(self.template, root / "repo", ignore=IGNORE_GIT_MAINTENANCE)
        return repo, self.sha1, self.sha2

    def _assert_recovery_command_in_host_shells(
        self,
        recovery_cmd: str,
        *,
        history_path: Path,
        initial_bytes: bytes,
        expected_entries: list[dict[str, str]],
        context: str = "",
        shell_specs: list[tuple[str, list[str]]] | None = None,
    ) -> None:
        specs = _host_shell_specs() if shell_specs is None else shell_specs
        for shell_name, shell_argv in specs:
            subtest_kwargs: dict[str, str] = {"shell": shell_name}
            if context:
                subtest_kwargs["path_dir"] = context
            with self.subTest(**subtest_kwargs):
                history_path.write_bytes(initial_bytes)
                try:
                    shell_proc = _run_recovery_in_shell(shell_argv, recovery_cmd)
                    ctx_suffix = f" for {context!r}" if context else ""
                    self.assertEqual(
                        shell_proc.returncode,
                        0,
                        f"{shell_name} failed{ctx_suffix}: stderr={shell_proc.stderr!r}\n"
                        f"stdout={shell_proc.stdout!r}\ncmd={recovery_cmd}",
                    )
                    lines = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(lines, expected_entries)
                finally:
                    history_path.write_bytes(initial_bytes)

    def test_script_imports_only_python_stdlib(self) -> None:
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SCRIPT_PATH))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    self.assertIn(root, STDLIB_ALLOWED, f"forbidden non-stdlib import: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative import forbidden in standalone gate script")
                root = (node.module or "").split(".", 1)[0]
                self.assertIn(root, STDLIB_ALLOWED, f"forbidden non-stdlib from-import: {node.module}")

    def test_agents_section_8_hints_and_version_guardrails(self) -> None:
        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        hints_text = (REPO_ROOT / ".xxn-loop" / "hints.md").read_text(encoding="utf-8")
        script_text = SCRIPT_PATH.read_text(encoding="utf-8")

        self.assertEqual(LOOP_VERSION, "4.1.2")
        self.assertIn("## 8.", agents_text)
        for token in (
            "gate/self_host_upgrade.py upgrade",
            "gate/self_host_upgrade.py status",
            "cli-upgrade-history.jsonl",
            "released_at",
        ):
            self.assertIn(token, agents_text)

        nonempty_hints = [line for line in hints_text.splitlines() if line.strip()]
        self.assertLessEqual(len(nonempty_hints), 6)
        self.assertIn("AGENTS.md", hints_text)
        self.assertIn("gate/run.py", hints_text)
        self.assertIn("gate/self_host_upgrade.py", hints_text)

        for label, text in (
            ("AGENTS.md", agents_text),
            (".xxn-loop/hints.md", hints_text),
            ("gate/self_host_upgrade.py", script_text),
        ):
            self.assertEqual(check_no_host_call_table(text), [], f"{label} failed check_no_host_call_table")
            self.assertEqual(
                check_no_host_or_model_binding(text, label=label),
                [],
                f"{label} failed check_no_host_or_model_binding",
            )

    def test_status_aligned_includes_force_include_and_ignores_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, sha2 = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            loop_home = root / "loop-home"
            _materialize_manifest(repo, "main", pkg_dir)

            (pkg_dir / "__pycache__").mkdir()
            (pkg_dir / "__pycache__" / "cli.cpython-312.pyc").write_bytes(b"\x00\x01junk")
            (pkg_dir / "legacy.pyc").write_bytes(b"pyc")
            (pkg_dir / "legacy.pyo").write_bytes(b"pyo")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}")
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["aligned"])
            self.assertEqual(payload["main_sha"], sha2)
            self.assertEqual(payload["installed_sha"], sha2)
            self.assertEqual(payload["expected_file_count"], 6)
            self.assertEqual(payload["installed_file_count"], 6)
            self.assertEqual(payload["diff"], {"missing": [], "extra": [], "modified": []})
            self.assertEqual(payload["diff_files"], [])
            self.assertEqual(check_no_host_or_model_binding(proc.stdout, label="status json"), [])

    def test_status_detects_source_and_force_include_drift_and_history_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, sha2 = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            loop_home = root / "loop-home"
            _materialize_manifest(repo, sha1, pkg_dir)
            shu.append_upgrade_history(
                shu.resolve_history_path(loop_home),
                upgraded_at="2026-12-16T10:00:00+08:00",
                from_sha="unknown",
                to_sha=sha1,
            )

            rc, out, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc, 1)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["aligned"])
            self.assertEqual(payload["main_sha"], sha2)
            self.assertEqual(payload["installed_sha"], sha1)
            self.assertEqual(payload["diff"]["modified"], ["assets/CHANGELOG.md", "cli.py"])
            self.assertEqual(payload["diff"]["missing"], [])
            self.assertEqual(payload["diff"]["extra"], [])

            _materialize_manifest(repo, sha2, pkg_dir)
            (pkg_dir / "assets" / "SKILL.md").write_bytes(b"# Tampered Skill\n")
            rc_asset, out_asset, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc_asset, 1)
            asset_payload = json.loads(out_asset)
            self.assertEqual(asset_payload["diff"]["modified"], ["assets/SKILL.md"])
            self.assertIsNone(asset_payload["installed_sha"])

            (pkg_dir / "assets" / "README.md").unlink()
            (pkg_dir / "stray.py").write_bytes(b"# stray\n")
            rc_extra, out_extra, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc_extra, 1)
            extra_payload = json.loads(out_extra)
            self.assertEqual(extra_payload["diff"]["missing"], ["assets/README.md"])
            self.assertEqual(extra_payload["diff"]["extra"], ["stray.py"])

    def test_upgrade_blocks_fail_closed_on_status_faults_and_inflight_issues(self) -> None:
        cases: list[tuple[str, int, str]] = [
            ("nonzero_exit", 1, ""),
            ("invalid_json", 0, "{not-json"),
            ("offline_self", 0, json.dumps({**_idle_status_payload(), "offline_skipped_repos": [shu.SELF_REPO.upper()]})),
            ("offline_type", 0, json.dumps({**_idle_status_payload(), "offline_skipped_repos": "other/repo"})),
            ("offline_summary", 0, json.dumps({"issues": [], "summary": {
                **_idle_status_payload()["summary"], "offline_skipped_repos": [shu.SELF_REPO],
            }})),
            ("offline_item", 0, json.dumps({"issues": [], "summary": {
                **_idle_status_payload()["summary"], "offline_skipped_repos": [None],
            }})),
            ("non_dict_json", 0, "[]"),
            (
                "incomplete_repos",
                0,
                json.dumps({**_idle_status_payload(), "incomplete_repos": ["xxn971205/xxn-lite-loop"]}),
            ),
            (
                "total_issues_nonzero",
                0,
                json.dumps(
                    {
                        "summary": {"total_issues": 1, "active_session_count": 0},
                        "issues": [],
                    }
                ),
            ),
            (
                "active_session_nonzero",
                0,
                json.dumps(
                    {
                        "summary": {"total_issues": 0, "active_session_count": 1},
                        "issues": [],
                    }
                ),
            ),
            (
                "issues_nonempty",
                0,
                json.dumps(
                    {
                        "summary": {"total_issues": 0, "active_session_count": 0},
                        "issues": [{"issue": "owner/repo#189"}],
                    }
                ),
            ),
            (
                "bool_total_issues_rejected",
                0,
                json.dumps(
                    {
                        "summary": {"total_issues": True, "active_session_count": 0},
                        "issues": [],
                    }
                ),
            ),
            ("missing_summary", 0, json.dumps({"issues": []})),
        ]

        local = "xxn971205/xxn-lite-loop"
        for name, issue in (
            ("local", {"issue": f"{local}#1", "repos": [local]}),
            ("not_joined", {"issue": "owner/repo#1", "repos": ["owner/repo", local]}),
            ("old_unknown", {"issue": "owner/repo#1"}),
            ("paused_running", {"issue": f"{local}#1", "lifecycle": "未开工/已停", "active_sessions": [{}]}),
        ):
            item = {"lifecycle": "在跑", "active_sessions": [], **issue}
            cases.append((name, 0, json.dumps({
                "summary": {"total_issues": 1, "active_session_count": len(item["active_sessions"])},
                "issues": [item],
            })))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, _ = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            _materialize_manifest(repo, sha1, pkg_dir)
            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")

            for name, status_rc, status_out in cases:
                with self.subTest(case=name):
                    loop_home = root / f"home-{name}"
                    install_calls: list[tuple[Path, str]] = []
                    rc, out, _ = _run_main_captured(
                        [
                            "upgrade",
                            "--json",
                            "--repo-root",
                            str(repo),
                            "--loop-bin",
                            str(fake_loop),
                            "--package-dir",
                            str(pkg_dir),
                            "--loop-home",
                            str(loop_home),
                        ],
                        runner=_make_status_runner(returncode=status_rc, stdout=status_out, stderr="boom"),
                        install_fn=lambda r, sha: install_calls.append((r, sha)),
                    )
                    self.assertEqual(rc, 2, out)
                    payload = json.loads(out)
                    self.assertFalse(payload["ok"])
                    self.assertTrue(payload["blocked"])
                    self.assertEqual(payload["block_stage"], "status")
                    self.assertTrue(payload["reasons"])
                    self.assertEqual(install_calls, [])
                    self.assertFalse(shu.resolve_history_path(loop_home).exists())

    def test_upgrade_blocks_fail_closed_on_active_or_corrupt_claims(self) -> None:
        claim_cases: list[tuple[str, str]] = [
            (
                "released_at_null",
                json.dumps(
                    {
                        "v": 1,
                        "issue_ref": "xxn971205/xxn-lite-loop#189",
                        "fq_claim_id": "xxn971205/xxn-lite-loop#189:claim:3.4#1:1",
                        "released_at": None,
                    }
                ),
            ),
            (
                "released_at_blank",
                json.dumps({"v": 1, "issue_ref": "xxn971205/xxn-lite-loop#189", "released_at": "   "}),
            ),
            (
                "released_at_missing",
                json.dumps({"v": 1, "issue_ref": "xxn971205/xxn-lite-loop#189"}),
            ),
            ("local_join", json.dumps({"repo": "xxn971205/xxn-lite-loop", "issue_ref": "owner/repo#189"})),
            ("corrupt_json", "{corrupt"),
            ("non_dict_json", "[1, 2, 3]"),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, _ = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            _materialize_manifest(repo, sha1, pkg_dir)
            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")

            for name, raw_claim in claim_cases:
                with self.subTest(case=name):
                    loop_home = root / f"home-{name}"
                    claims_dir = loop_home / "claims"
                    claims_dir.mkdir(parents=True)
                    (claims_dir / "released.json").write_text(
                        json.dumps({"v": 1, "released_at": "2026-12-17T01:00:00+08:00"}),
                        encoding="utf-8",
                    )
                    (claims_dir / "problem.json").write_text(raw_claim, encoding="utf-8")

                    install_calls: list[tuple[Path, str]] = []
                    rc, out, _ = _run_main_captured(
                        [
                            "upgrade",
                            "--json",
                            "--repo-root",
                            str(repo),
                            "--loop-bin",
                            str(fake_loop),
                            "--package-dir",
                            str(pkg_dir),
                            "--loop-home",
                            str(loop_home),
                        ],
                        runner=_make_status_runner(returncode=0),
                        install_fn=lambda r, sha: install_calls.append((r, sha)),
                    )
                    self.assertEqual(rc, 2, out)
                    payload = json.loads(out)
                    self.assertFalse(payload["ok"])
                    self.assertTrue(payload["blocked"])
                    self.assertEqual(payload["block_stage"], "claims")
                    self.assertEqual(install_calls, [])
                    self.assertFalse(shu.resolve_history_path(loop_home).exists())

    def test_upgrade_allows_released_claims_reinstalls_verifies_and_appends_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, sha2 = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            loop_home = root / "loop-home"
            _materialize_manifest(repo, sha1, pkg_dir)

            claims_dir = loop_home / "claims"
            claims_dir.mkdir(parents=True)
            (claims_dir / "hist1.json").write_text(
                json.dumps({"v": 1, "released_at": "2026-12-16T10:00:00+08:00"}),
                encoding="utf-8",
            )
            (claims_dir / "hist2.json").write_text(
                json.dumps({"v": 1, "released_at": "2026-12-17T01:22:11+08:00"}),
                encoding="utf-8",
            )

            (claims_dir / "other.json").write_text(
                json.dumps({"repo": "owner/repo", "issue_ref": "owner/repo#1", "released_at": None}),
                encoding="utf-8",
            )
            status = {
                "summary": {"total_issues": 2, "active_session_count": 1},
                "incomplete_repos": ["other/repo"],
                "offline_skipped_repos": ["private/repo"],
                "issues": [
                    {"issue": "owner/repo#1", "lifecycle": "未开工/已停", "active_sessions": []},
                    {"issue": "owner/repo#2", "repos": ["owner/repo"], "lifecycle": "在跑", "active_sessions": [{}]},
                ],
            }
            history_path = shu.resolve_history_path(loop_home)
            shu.append_upgrade_history(
                history_path,
                upgraded_at="2026-12-16T10:00:00+08:00",
                from_sha="0" * 40,
                to_sha=sha1,
            )

            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")
            install_calls: list[tuple[Path, str]] = []

            def _fake_install(r: Path, target_sha: str) -> None:
                install_calls.append((r, target_sha))
                _materialize_manifest(r, target_sha, pkg_dir)

            rc, out, _ = _run_main_captured(
                [
                    "upgrade",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--loop-bin",
                    str(fake_loop),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ],
                runner=_make_status_runner(stdout=json.dumps(status)),
                install_fn=_fake_install,
                now_fn=lambda: "2026-12-17T04:40:00+08:00",
            )
            self.assertEqual(rc, 0, out)
            payload = json.loads(out)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["blocked"])
            self.assertEqual(payload["from_sha"], sha1)
            self.assertEqual(payload["to_sha"], sha2)
            self.assertTrue(payload["status_after"]["aligned"])
            self.assertEqual(install_calls, [(repo.resolve(), sha2)])
            self.assertEqual(check_no_host_or_model_binding(out, label="upgrade json"), [])

            rc_st, out_st, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc_st, 0, out_st)
            st_payload = json.loads(out_st)
            self.assertTrue(st_payload["aligned"])
            self.assertEqual(st_payload["installed_sha"], sha2)

            lines = history_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["to_sha"], sha1)
            self.assertEqual(
                json.loads(lines[1]),
                {
                    "upgraded_at": "2026-12-17T04:40:00+08:00",
                    "from_sha": sha1,
                    "to_sha": sha2,
                },
            )
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_upgrade_fails_without_history_when_post_verify_still_drifts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, _ = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            loop_home = root / "loop-home"
            _materialize_manifest(repo, sha1, pkg_dir)
            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")

            rc, out, _ = _run_main_captured(
                [
                    "upgrade",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--loop-bin",
                    str(fake_loop),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ],
                runner=_make_status_runner(returncode=0),
                install_fn=lambda _r, _sha: None,
            )
            self.assertEqual(rc, 1, out)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["blocked"])
            self.assertFalse(payload["status_after"]["aligned"])
            self.assertFalse(shu.resolve_history_path(loop_home).exists())

    def test_resolve_loop_executable_skips_repo_venv_and_parses_interpreters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            venv_bin = repo / ".venv" / ("Scripts" if os.name == "nt" else "bin")
            ext_bin = root / "ext-bin"
            venv_bin.mkdir(parents=True)
            ext_bin.mkdir(parents=True)

            exe_name = "loop.exe" if os.name == "nt" else "loop"
            venv_loop = venv_bin / exe_name
            ext_loop = ext_bin / exe_name
            venv_loop.write_text(f"#!{sys.executable}\n", encoding="utf-8")
            ext_loop.write_text(f"#!{sys.executable}\n", encoding="utf-8")
            if os.name != "nt":
                venv_loop.chmod(0o755)
                ext_loop.chmod(0o755)

            env = {
                "PATH": f"{venv_bin}{os.pathsep}{ext_bin}",
                "VIRTUAL_ENV": str(repo / ".venv"),
            }
            resolved = shu.resolve_loop_executable(repo_root=repo, env=env)
            self.assertEqual(resolved.resolve(), ext_loop.resolve())

            direct_script = root / "direct-loop"
            direct_script.write_text(f"#!{sys.executable}\nimport sys\n", encoding="utf-8")
            self.assertEqual(shu.resolve_bound_python(direct_script), Path(sys.executable))
            bound_py, discovered_pkg = shu.resolve_installed_package_dir(direct_script)
            self.assertEqual(bound_py, Path(sys.executable))
            self.assertTrue((discovered_pkg / "__init__.py").is_file())

            if Path("/bin/sh").is_file():
                sh_script = root / "sh-loop"
                sh_script.write_text(
                    f"#!/bin/sh\n'''exec' '{sys.executable}' \"$0\" \"$@\"\n' '''\n",
                    encoding="utf-8",
                )
                self.assertEqual(shu.resolve_bound_python(sh_script), Path(sys.executable))

                plain_sh = root / "plain-sh"
                plain_sh.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
                self.assertIsNone(shu._parse_shebang_interpreter(plain_sh, env_map={}, which_fn=None))

            fake_win_py = root / "python.exe"
            fake_win_py.write_bytes(b"MZ")
            fake_win_exe = root / "launcher.exe"
            fake_win_exe.write_bytes(b"MZ\x90\x00" + f"#!{fake_win_py}\r\n".encode("utf-8") + b"PK\x05\x06")
            self.assertEqual(shu._parse_windows_embedded_python(fake_win_exe), fake_win_py)

    def test_os_home_ignores_profile_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp).resolve()
            with mock.patch.dict(os.environ, HOME=tmp, USERPROFILE=tmp):
                actual = shu._resolve_real_os_home()
                self.assertTrue(actual.is_absolute())
                self.assertFalse(actual.samefile(fake))
                if os.name != "nt":
                    import pwd

                    self.assertTrue(actual.samefile(pwd.getpwuid(os.getuid()).pw_dir))
                    with mock.patch.object(pwd, "getpwuid", side_effect=KeyError):
                        with self.assertRaises(RuntimeError):
                            shu._resolve_real_os_home()

    def test_host_probe_removes_path_overrides_case_insensitively(self) -> None:
        keys = (
            "XXN_LOOP_HOME", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "HOME", "USERPROFILE", "HOMEDRIVE",
            "HOMEPATH", "LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME", "XDG_BIN_HOME", "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME", "UV_CONFIG_FILE",
        )
        env = {key.title(): "override" for key in keys}
        self.assertEqual(shu._strip_host_override_env(env | {"PATH": "keep"}), {"PATH": "keep"})

    def test_upgrade_checks_real_home_before_reinstall(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo, _, _ = self._copy_fixture_repo(root)
        host = root / "Host"
        home = host / ".xxn-loop"
        fake_home = root / "empty"
        for directory in (home, fake_home):
            (directory / "claims").mkdir(parents=True)
        tools = host / ".local/share/uv/tools"
        bins = host / ".local/bin"
        package = tools / "xxn-lite-loop/pkg"
        package.mkdir(parents=True)
        bins.mkdir()
        launcher = bins / ("loop.exe" if os.name == "nt" else "loop")
        launcher.touch()
        self.enterContext(mock.patch.object(shu, "REPO_ROOT", repo))
        os_home = self.enterContext(mock.patch.object(shu, "_resolve_real_os_home", return_value=host))
        installed = self.enterContext(mock.patch.object(shu, "resolve_installed_package_dir",
                                                         return_value=(None, package)))
        install = self.enterContext(mock.patch.object(shu, "reinstall_from_commit",
                                                      side_effect=RuntimeError("fixture stop")))
        status = _make_status_runner()
        probes = []

        def runner(cmd, **kwargs):
            if cmd[0] != "fixture-uv":
                return status(cmd, **kwargs)
            self.assertEqual(cmd[1:3], ["tool", "dir"])
            settings = kwargs["env"]
            probes.append(settings)
            target = bins if "--bin" in cmd else tools
            if "UserProfile" in settings:
                target = root / "decoy" / target.name
            return subprocess.CompletedProcess(cmd, 0, str(target), "")

        def upgrade(env, *args):
            install.reset_mock()
            probes.clear()
            rc, out, _ = _run_main_captured(
                ["upgrade", "--loop-bin", str(launcher), "--package-dir", str(package), "--json", *args],
                env=env, which_fn=lambda _: "fixture-uv", runner=runner,
            )
            self.assertEqual(rc, 1, out)
            for directory in (home, fake_home):
                self.assertFalse(shu.resolve_history_path(directory).exists())
            return json.loads(out)["error"]

        redirects = {"XXN_LOOP_HOME": str(fake_home)}
        upgrade(redirects)
        install.assert_not_called()
        upgrade(redirects, "--loop-home", str(home))
        install.assert_not_called()
        upgrade({"Xxn_Loop_Home": str(fake_home)}, "--loop-home", str(home))
        install.assert_not_called()

        mixed = {key: str(fake_home) for key in (
            "Home", "UserProfile", "HomeDrive", "HomePath", "LocalAppData", "AppData",
            "Xdg_Data_Home", "Xdg_Bin_Home", "Xdg_Config_Home", "Xdg_Cache_Home", "Uv_Config_File",
        )}
        isolated = {"UV_TOOL_DIR": str(root / "tools"), "UV_TOOL_BIN_DIR": str(root / "bin")}
        for key in isolated:
            for path in (host / ".local", host, Path(host.anchor), tools, bins / "sub", tools.parent):
                with self.subTest(key=key, path=path):
                    upgrade(redirects | mixed | isolated | {key: str(path)})
                    install.assert_not_called()

        if (host / ".LOCAL").exists() or os.name == "nt":
            for path in (bins.with_name("BIN"), bins.with_name("BIN") / "sub"):
                upgrade(redirects | isolated | {"UV_TOOL_BIN_DIR": str(path)})
                install.assert_not_called()
        for key, target in (("XDG_DATA_HOME", "uv/tools"), ("XDG_BIN_HOME", "")):
            upgrade(redirects | isolated | {key: str(root / "custom"), "UV_TOOL_DIR": str(root / "custom" / target)})
            install.assert_not_called()

        self.assertEqual(upgrade(redirects | mixed | isolated), "fixture stop")
        self.assertEqual(install.call_args.kwargs["env"]["UV_TOOL_DIR"], isolated["UV_TOOL_DIR"])
        self.assertIn({}, probes)
        self.assertEqual(upgrade({"XXN_LOOP_HOME": str(home), "HOME": str(host), "PATH": "keep"}), "fixture stop")
        self.assertEqual(installed.call_args.kwargs["env"], {"PATH": "keep"})
        self.assertEqual(install.call_args.kwargs["env"], {"PATH": "keep"})
        os_home.side_effect = RuntimeError("no profile")
        self.assertIn("no profile", upgrade(redirects | isolated))
        install.assert_not_called()

    def test_physical_overlap_checks_missing_suffix_and_directory_aliases(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        local = root / ".local"
        local.mkdir()
        bins = local / "bin"
        insensitive = (root / ".LOCAL").exists() or os.name == "nt"
        for existing in (False, True):
            if existing:
                bins.mkdir()
            for path, expected in (
                (bins, True), (bins / "sub", True), (local / "binary", False),
                (local / "BIN", insensitive), (local / "BIN/sub", insensitive),
            ):
                with self.subTest(path=path, existing=existing):
                    self.assertEqual(shu._paths_overlap_physical(bins, path), expected)
                    self.assertEqual(shu._paths_overlap_physical(path, bins), expected)
        if os.name != "nt":
            alias = root / "alias"
            alias.symlink_to(local, target_is_directory=True)
            self.assertTrue(shu._paths_overlap_physical(alias, bins))
            self.assertTrue(shu._paths_overlap_physical(bins, alias / "bin/sub"))

    def test_upgrade_refuses_custom_paths_without_both_isolated_uv_dirs(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo, _, _ = self._copy_fixture_repo(root)
        self.enterContext(mock.patch.object(shu, "_resolve_real_os_home", return_value=root / "host"))
        fake_loop = root / "loop"
        fake_loop.touch()
        status = _make_status_runner(stdout=json.dumps({
            "summary": {"total_issues": 1, "active_session_count": 1},
            "issues": [{"issue": "other/app#1", "repos": ["other/app"], "active_sessions": ["s"]}],
        }))
        uv = str(root / "uv")
        calls = []

        def runner(cmd, **kwargs):
            if cmd[0] != uv:
                return status(cmd, **kwargs)
            if cmd[1:3] == ["tool", "dir"]:
                name = "bin" if "--bin" in cmd else "tools"
                home = Path(kwargs["env"].get("HOME", root / "host"))
                return subprocess.CompletedProcess(cmd, 0, str(home / name), "")
            calls.append(cmd[1:3])
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected uv invocation")

        env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_TOOL_", "XDG_"))}
        env["HOME"] = str(root / "host")
        for overrides in (
            {"HOME": str(root / "fake-home"), "UV_TOOL_DIR": str(root / "host/tools"),
             "UV_TOOL_BIN_DIR": str(root / "host/bin")},
            {"UV_TOOL_DIR": str(root / "host/tools/sub"), "UV_TOOL_BIN_DIR": str(root / "bin")},
            {}, {"UV_TOOL_DIR": str(root / "tools")}, {"UV_TOOL_BIN_DIR": str(root / "bin")},
            {"UV_TOOL_DIR": str(root / "host/tools"), "UV_TOOL_BIN_DIR": str(root / "bin")},
            {"UV_TOOL_DIR": str(root / "tools"), "UV_TOOL_BIN_DIR": str(root / "host/bin")},
        ):
            with self.subTest(overrides=overrides):
                calls.clear()
                rc, out, _ = _run_main_captured(
                    ["upgrade", "--repo-root", str(repo), "--loop-bin", str(fake_loop),
                     "--loop-home", str(root / "home"), "--package-dir", str(root), "--json"],
                    env=env | overrides, which_fn=lambda _: uv, runner=runner,
                )
                self.assertEqual(calls, [])
                self.assertEqual(rc, 1)
                self.assertIn("UV_TOOL_DIR", json.loads(out)["error"])
                self.assertFalse(shu.resolve_history_path(root / "home").exists())

    def test_reinstall_from_commit_uses_clean_git_archive_not_dirty_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, sha2 = self._copy_fixture_repo(root)

            (repo / "src" / "xxn_lite_loop" / "cli.py").write_bytes(b"# DIRTY WORKTREE\n")
            (repo / "UNTRACKED.txt").write_text("dirty", encoding="utf-8")

            observed_archive_cli: list[bytes] = []
            observed_has_git: list[bool] = []
            observed_has_skill: list[bool] = []
            installed = []
            entry = "xxn_lite_loop.cli:main"

            def _capture_runner(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
                if cmd[0] != "fixture-uv":
                    return subprocess.run(cmd, *args, **kwargs)
                self.assertIn("--offline", cmd)
                if cmd[1:3] == ["tool", "install"]:
                    installed.append(Path(cmd[-1]).name)
                    return subprocess.CompletedProcess(cmd, 0, "installed", "")
                self.assertEqual(cmd[1], "build")
                src_dir = Path(cmd[-1])
                cli = (src_dir / "src" / "xxn_lite_loop" / "cli.py").read_bytes()
                observed_archive_cli.append(cli)
                observed_has_git.append((src_dir / ".git").exists())
                observed_has_skill.append((src_dir / "SKILL.md").is_file())
                if entry is None:
                    return subprocess.CompletedProcess(cmd, 1, "", "build failed")
                wheel = Path(cmd[cmd.index("--out-dir") + 1]) / "xxn_lite_loop-4.1.2-py3-none-any.whl"
                with zipfile.ZipFile(wheel, "w") as archive:
                    archive.writestr("xxn_lite_loop/__init__.py", "")
                    archive.writestr("xxn_lite_loop/cli.py", cli)
                    info = "xxn_lite_loop-4.1.2.dist-info"
                    archive.writestr(f"{info}/METADATA", "Name: xxn-lite-loop\nVersion: 4.1.2\n")
                    if entry:
                        archive.writestr(f"{info}/entry_points.txt", f"[console_scripts]\nloop = {entry}\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            def reinstall():
                shu.reinstall_from_commit(repo, sha2, which_fn=lambda _: "fixture-uv", runner=_capture_runner)

            reinstall()
            self.assertEqual(installed, ["xxn_lite_loop-4.1.2-py3-none-any.whl"])
            self.assertEqual(observed_archive_cli, [b'def main() -> int:\n    return 0  # v2\n'])
            self.assertEqual(observed_has_git, [False])
            self.assertEqual(observed_has_skill, [True])
            self.assertEqual((repo / "src" / "xxn_lite_loop" / "cli.py").read_bytes(), b"# DIRTY WORKTREE\n")
            self.assertTrue((repo / "UNTRACKED.txt").is_file())

            installed.clear()
            for entry in (None, "", "xxn_lite_loop.cli:missing"):
                with self.subTest(entry=entry), self.assertRaises(RuntimeError):
                    reinstall()
                self.assertEqual(installed, [])

    def test_upgrade_blocks_fail_closed_when_claims_dir_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, _ = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            _materialize_manifest(repo, sha1, pkg_dir)
            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")

            loop_home = root / "loop-home"
            claims_dir = loop_home / "claims"
            claims_dir.mkdir(parents=True)
            (claims_dir / "active.json").write_text(
                json.dumps({"v": 1, "released_at": None}),
                encoding="utf-8",
            )

            install_calls: list[tuple[Path, str]] = []
            with mock.patch("gate.self_host_upgrade.os.scandir", side_effect=PermissionError("denied")):
                rc, out, _ = _run_main_captured(
                    [
                        "upgrade",
                        "--json",
                        "--repo-root",
                        str(repo),
                        "--loop-bin",
                        str(fake_loop),
                        "--package-dir",
                        str(pkg_dir),
                        "--loop-home",
                        str(loop_home),
                    ],
                    runner=_make_status_runner(returncode=0),
                    install_fn=lambda r, sha: install_calls.append((r, sha)),
                )
            self.assertEqual(rc, 2, out)
            payload = json.loads(out)
            self.assertTrue(payload["blocked"])
            self.assertEqual(payload["block_stage"], "claims")
            self.assertEqual(install_calls, [])

            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
                try:
                    claims_dir.chmod(0o000)
                    rc_perm, out_perm, _ = _run_main_captured(
                        [
                            "upgrade",
                            "--json",
                            "--repo-root",
                            str(repo),
                            "--loop-bin",
                            str(fake_loop),
                            "--package-dir",
                            str(pkg_dir),
                            "--loop-home",
                            str(loop_home),
                        ],
                        runner=_make_status_runner(returncode=0),
                        install_fn=lambda r, sha: install_calls.append((r, sha)),
                    )
                finally:
                    claims_dir.chmod(0o700)
                self.assertEqual(rc_perm, 2, out_perm)
                self.assertEqual(json.loads(out_perm)["block_stage"], "claims")
                self.assertEqual(install_calls, [])

    def test_upgrade_history_failure_stage_a_rejects_and_stage_b_returns_rc4_with_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, sha2 = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            _materialize_manifest(repo, sha1, pkg_dir)
            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")

            loop_home_a = root / "home-stage-a"
            history_a = shu.resolve_history_path(loop_home_a)
            history_a.parent.mkdir(parents=True)
            history_a.mkdir()

            stage_a_calls: list[tuple[Path, str]] = []
            rc_a, out_a, _ = _run_main_captured(
                [
                    "upgrade",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--loop-bin",
                    str(fake_loop),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home_a),
                ],
                runner=_make_status_runner(returncode=0),
                install_fn=lambda r, sha: stage_a_calls.append((r, sha)),
            )
            self.assertEqual(rc_a, 1, out_a)
            self.assertEqual(stage_a_calls, [])

            loop_home_b = root / "home stage b"
            history_b = shu.resolve_history_path(loop_home_b)
            initial_entry = shu.append_upgrade_history(
                history_b,
                upgraded_at="2026-12-16T10:00:00+08:00",
                from_sha="0" * 40,
                to_sha=sha1,
            )
            initial_bytes = history_b.read_bytes()

            lock_path = history_b.parent / shu.HISTORY_LOCK_NAME
            with shu._exclusive_lock(lock_path):
                with mock.patch.dict(shu._acquire_file_lock.__kwdefaults__, {"timeout_seconds": 0.15}):
                    rc_b, out_b, _ = _run_main_captured(
                        [
                            "upgrade",
                            "--json",
                            "--repo-root",
                            str(repo),
                            "--loop-bin",
                            str(fake_loop),
                            "--package-dir",
                            str(pkg_dir),
                            "--loop-home",
                            str(loop_home_b),
                        ],
                        runner=_make_status_runner(returncode=0),
                        install_fn=lambda r, target_sha: _materialize_manifest(r, target_sha, pkg_dir),
                        now_fn=lambda: "2026-12-17T04:55:00+08:00",
                    )
            self.assertEqual(rc_b, 4, out_b)
            self.assertEqual(history_b.read_bytes(), initial_bytes)
            payload_b = json.loads(out_b)
            self.assertFalse(payload_b["ok"])
            self.assertFalse(payload_b["blocked"])
            self.assertEqual(payload_b["exit_code"], 4)
            self.assertEqual(payload_b["from_sha"], sha1)
            self.assertEqual(payload_b["to_sha"], sha2)
            self.assertTrue(payload_b["status_after"]["aligned"])
            recovery_cmd = payload_b["recovery_command"]
            self.assertIsInstance(recovery_cmd, str)
            self.assertEqual(check_no_host_or_model_binding(out_b, label="upgrade rc4 json"), [])

            ps_tokens = _parse_powershell_native_command(recovery_cmd)
            self.assertEqual(ps_tokens[:4], ["uv", "run", "--locked", "python"])
            ps_proc = subprocess.run(
                [sys.executable, *ps_tokens[4:]],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(
                ps_proc.returncode,
                0,
                f"PowerShell-parsed recovery failed: stderr={ps_proc.stderr!r}\nstdout={ps_proc.stdout!r}\ncmd={recovery_cmd}",
            )
            self.assertNotIn(" -c ", recovery_cmd)
            self.assertNotIn("'\"'\"'", recovery_cmd)
            recovered_lines = [json.loads(line) for line in history_b.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                recovered_lines,
                [
                    initial_entry,
                    {
                        "upgraded_at": "2026-12-17T04:55:00+08:00",
                        "from_sha": sha1,
                        "to_sha": sha2,
                    },
                ],
            )

            self._assert_recovery_command_in_host_shells(
                recovery_cmd,
                history_path=history_b,
                initial_bytes=initial_bytes,
                expected_entries=[
                    initial_entry,
                    {
                        "upgraded_at": "2026-12-17T04:55:00+08:00",
                        "from_sha": sha1,
                        "to_sha": sha2,
                    },
                ],
            )

    def test_recovery_command_cross_platform_quoting_and_record_history_subcommand(self) -> None:
        sha1 = "a" * 40
        sha2 = "b" * 40
        ts = "2026-12-17T05:30:00+08:00"

        cross_cases: list[tuple[str, type[PurePath], str, bool]] = [
            ("posix_simple", PurePosixPath, "/tmp/loop-home/state/cli-upgrade-history.jsonl", False),
            (
                "posix_space_and_meta",
                PurePosixPath,
                "/tmp/home with space & $VAR (1)/state/cli-upgrade-history.jsonl",
                False,
            ),
            ("posix_apostrophe", PurePosixPath, "/tmp/o'brien/state/cli-upgrade-history.jsonl", False),
            (
                "posix_apostrophe_and_dollar",
                PurePosixPath,
                "/tmp/O'Brien $HOME/state/cli-upgrade-history.jsonl",
                True,
            ),
            ("posix_double_quote", PurePosixPath, '/tmp/foo "bar"/state/cli-upgrade-history.jsonl', True),
            (
                "win_space",
                PureWindowsPath,
                r"C:\Users\Alice Smith\.xxn-loop\state\cli-upgrade-history.jsonl",
                False,
            ),
            (
                "win_apostrophe",
                PureWindowsPath,
                r"C:\Users\O'Brien\.xxn-loop\state\cli-upgrade-history.jsonl",
                True,
            ),
            (
                "win_apostrophe_and_dollar",
                PureWindowsPath,
                r"C:\Users\O'Brien $HOME\.xxn-loop\state\cli-upgrade-history.jsonl",
                True,
            ),
        ]
        for label, path_cls, raw_path, uses_b64 in cross_cases:
            with self.subTest(case=label):
                cmd = shu.build_recovery_command(
                    path_cls(raw_path),
                    upgraded_at=ts,
                    from_sha=sha1,
                    to_sha=sha2,
                )
                self.assertNotIn(" -c ", cmd)
                self.assertNotIn("'\"'\"'", cmd)
                ps_tokens = _parse_powershell_native_command(cmd)
                sh_tokens = shlex.split(cmd)
                self.assertEqual(ps_tokens, sh_tokens)
                self.assertEqual(
                    ps_tokens[:6],
                    ["uv", "run", "--locked", "python", "gate/self_host_upgrade.py", "record-history"],
                )
                if uses_b64:
                    self.assertEqual(ps_tokens[6], "--history-path-b64")
                    self.assertEqual(shu._decode_b64_arg(ps_tokens[7]), raw_path)
                else:
                    self.assertEqual(ps_tokens[6], "--history-path")
                    self.assertEqual(ps_tokens[7], raw_path)
                self.assertEqual(
                    ps_tokens[8:],
                    ["--upgraded-at", ts, "--from-sha", sha1, "--to-sha", sha2],
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for dir_name in ("o'brien home", "O'Brien $HOME"):
                with self.subTest(path_dir=dir_name):
                    target_history = root / dir_name / "state" / "cli-upgrade-history.jsonl"
                    first_entry = shu.append_upgrade_history(
                        target_history,
                        upgraded_at="2026-12-16T10:00:00+08:00",
                        from_sha="unknown",
                        to_sha=sha1,
                    )
                    initial_bytes = target_history.read_bytes()
                    cmd = shu.build_recovery_command(
                        target_history,
                        upgraded_at=ts,
                        from_sha=sha1,
                        to_sha=sha2,
                    )
                    ps_tokens = _parse_powershell_native_command(cmd)
                    ps_proc = subprocess.run(
                        [sys.executable, *ps_tokens[4:]],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    self.assertEqual(
                        ps_proc.returncode,
                        0,
                        f"PowerShell-parsed execution failed for {dir_name!r}: stderr={ps_proc.stderr!r}\ncmd={cmd}",
                    )
                    self.assertEqual(
                        [json.loads(line) for line in target_history.read_text(encoding="utf-8").splitlines()],
                        [first_entry, {"upgraded_at": ts, "from_sha": sha1, "to_sha": sha2}],
                    )
                    self._assert_recovery_command_in_host_shells(
                        cmd,
                        history_path=target_history,
                        initial_bytes=initial_bytes,
                        expected_entries=[first_entry, {"upgraded_at": ts, "from_sha": sha1, "to_sha": sha2}],
                        context=dir_name,
                    )

            base_specs = _host_shell_specs()
            if len(base_specs) < 2:
                multi_specs = [
                    (f"{base_specs[0][0]}#1", base_specs[0][1]),
                    (f"{base_specs[0][0]}#2", base_specs[0][1]),
                ]
                apos_path = root / "o'brien home" / "state" / "cli-upgrade-history.jsonl"
                apos_initial = apos_path.read_bytes()
                apos_first = json.loads(apos_initial.decode("utf-8").splitlines()[0])
                apos_cmd = shu.build_recovery_command(
                    apos_path,
                    upgraded_at=ts,
                    from_sha=sha1,
                    to_sha=sha2,
                )
                self._assert_recovery_command_in_host_shells(
                    apos_cmd,
                    history_path=apos_path,
                    initial_bytes=apos_initial,
                    expected_entries=[apos_first, {"upgraded_at": ts, "from_sha": sha1, "to_sha": sha2}],
                    context="multi_shell_isolation",
                    shell_specs=multi_specs,
                )

            apos_history = root / "o'brien home" / "state" / "cli-upgrade-history.jsonl"

            rc_blank, out_blank, _ = _run_main_captured(
                [
                    "record-history",
                    "--json",
                    "--history-path",
                    str(apos_history),
                    "--upgraded-at",
                    "   ",
                    "--from-sha",
                    sha1,
                    "--to-sha",
                    sha2,
                ]
            )
            self.assertEqual(rc_blank, 1, out_blank)
            self.assertFalse(json.loads(out_blank)["ok"])

            rc_bad_b64, out_bad_b64, _ = _run_main_captured(
                [
                    "record-history",
                    "--json",
                    "--history-path-b64",
                    "!!!not-base64!!!",
                    "--upgraded-at",
                    ts,
                    "--from-sha",
                    sha1,
                    "--to-sha",
                    sha2,
                ]
            )
            self.assertEqual(rc_bad_b64, 1, out_bad_b64)
            self.assertFalse(json.loads(out_bad_b64)["ok"])

            lock_path = apos_history.parent / shu.HISTORY_LOCK_NAME
            with shu._exclusive_lock(lock_path):
                with mock.patch.dict(shu._acquire_file_lock.__kwdefaults__, {"timeout_seconds": 0.1}):
                    rc_locked, out_locked, _ = _run_main_captured(
                        [
                            "record-history",
                            "--json",
                            "--history-path",
                            str(apos_history),
                            "--upgraded-at",
                            ts,
                            "--from-sha",
                            sha1,
                            "--to-sha",
                            sha2,
                        ]
                    )
            self.assertEqual(rc_locked, 1, out_locked)
            self.assertFalse(json.loads(out_locked)["ok"])
            self.assertEqual(len(apos_history.read_text(encoding="utf-8").splitlines()), 1)

            rc_ok, out_ok, _ = _run_main_captured(
                [
                    "record-history",
                    "--json",
                    "--history-path",
                    str(apos_history),
                    "--upgraded-at",
                    ts,
                    "--from-sha",
                    sha1,
                    "--to-sha",
                    sha2,
                ]
            )
            self.assertEqual(rc_ok, 0, out_ok)
            ok_payload = json.loads(out_ok)
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["mode"], "record-history")
            self.assertEqual(ok_payload["history_entry"], {"upgraded_at": ts, "from_sha": sha1, "to_sha": sha2})
            self.assertEqual(check_no_host_or_model_binding(out_ok, label="record-history json"), [])

            home_for_flag = root / "loop-home-flag"
            rc_lh, out_lh, _ = _run_main_captured(
                [
                    "record-history",
                    "--json",
                    "--loop-home",
                    str(home_for_flag),
                    "--upgraded-at",
                    ts,
                    "--from-sha",
                    "unknown",
                    "--to-sha",
                    sha2,
                ]
            )
            self.assertEqual(rc_lh, 0, out_lh)
            self.assertEqual(
                json.loads(shu.resolve_history_path(home_for_flag).read_text(encoding="utf-8").strip()),
                {"upgraded_at": ts, "from_sha": "unknown", "to_sha": sha2},
            )

    def test_unverified_or_mismatched_history_sha_never_claimed_as_installed_or_from_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, sha1, sha2 = self._copy_fixture_repo(root)
            pkg_dir = root / "installed" / "xxn_lite_loop"
            loop_home = root / "loop-home"
            _materialize_manifest(repo, sha1, pkg_dir)
            history_path = shu.resolve_history_path(loop_home)
            shu.append_upgrade_history(
                history_path,
                upgraded_at="2026-12-16T10:00:00+08:00",
                from_sha="unknown",
                to_sha="not-a-commit",
            )

            rc_bad, out_bad, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc_bad, 1, out_bad)
            self.assertIsNone(json.loads(out_bad)["installed_sha"])

            history_path.unlink()
            shu.append_upgrade_history(
                history_path,
                upgraded_at="2026-12-16T10:00:00+08:00",
                from_sha="unknown",
                to_sha=sha1,
            )
            (pkg_dir / "cli.py").write_bytes(b"# tampered beyond sha1 and sha2\n")

            rc_tamper, out_tamper, _ = _run_main_captured(
                [
                    "status",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ]
            )
            self.assertEqual(rc_tamper, 1, out_tamper)
            self.assertIsNone(json.loads(out_tamper)["installed_sha"])

            fake_loop = root / "fake-loop"
            fake_loop.write_text("#!/bin/sh\n", encoding="utf-8")
            rc_up, out_up, _ = _run_main_captured(
                [
                    "upgrade",
                    "--json",
                    "--repo-root",
                    str(repo),
                    "--loop-bin",
                    str(fake_loop),
                    "--package-dir",
                    str(pkg_dir),
                    "--loop-home",
                    str(loop_home),
                ],
                runner=_make_status_runner(returncode=0),
                install_fn=lambda r, target_sha: _materialize_manifest(r, target_sha, pkg_dir),
                now_fn=lambda: "2026-12-17T04:56:00+08:00",
            )
            self.assertEqual(rc_up, 0, out_up)
            up_payload = json.loads(out_up)
            self.assertEqual(up_payload["from_sha"], "unknown")
            self.assertEqual(up_payload["to_sha"], sha2)
            lines = history_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(json.loads(lines[-1])["from_sha"], "unknown")
            self.assertEqual(json.loads(lines[-1])["to_sha"], sha2)


if __name__ == "__main__":
    unittest.main()
