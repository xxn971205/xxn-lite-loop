"""TE-B1: Exhaustive truth table & single-source-of-truth tests for `onboarding.py`."""

from __future__ import annotations

import ast
import inspect
import itertools
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop import loop_help  # noqa: E402
from xxn_lite_loop import onboarding  # noqa: E402
from xxn_lite_loop.onboarding import (  # noqa: E402
    ENTRY_MODES,
    ONBOARDING_STATES,
    VERIFY_BEGIN,
    VERIFY_END,
    WORK_STATES,
    WORK_STATE_PRIORITY,
    MachineFacts,
    RepoFacts,
    RepoRegistration,
    bootstrap_machine_card,
    classify_repo_registration,
    derive_entry,
    detect_ci_files,
    format_next_steps_lines,
    help_error_next_step,
    machine_next_step_lines,
    next_steps_for,
    onboard_repo_card,
    read_verify_hint,
)
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402


def _expected_decision(
    ready: bool,
    profiled: bool,
    reg_count: int,
    reg: str,
    team_hints: bool,
    work: str,
    explicit_target: bool,
    retired: tuple[str, ...],
) -> tuple[str, str, str, tuple[str, ...]]:
    first_run = (not profiled) and (reg_count == 0) and (not explicit_target)
    if (not ready) or first_run:
        ob = "machine_cold"
    elif reg == "unbound" or (reg == "unregistered" and team_hints):
        ob = "repo_half_configured"
    elif reg == "unregistered":
        ob = "repo_unregistered"
    elif reg == "not_applicable" and reg_count == 0 and (not explicit_target):
        ob = "repo_unregistered"
    else:
        ob = "ready"

    if not ready:
        mode = "bootstrap_machine"
    elif work in ("waiting_user", "blocked"):
        mode = "attend_work"
    elif ob == "machine_cold":
        mode = "bootstrap_machine"
    elif ob in ("repo_unregistered", "repo_half_configured"):
        mode = "onboard_repo"
    else:
        mode = "fast_lane"

    pending: list[str] = []
    if ob == "machine_cold" and mode != "bootstrap_machine":
        pending.append("bootstrap_machine")
    if ob in ("repo_unregistered", "repo_half_configured") and mode != "onboard_repo":
        pending.append("onboard_repo")
    if retired:
        pending.append("rename_skill_override")
    return ob, work, mode, tuple(pending)


class TestOnboardingEntryModel(unittest.TestCase):
    def test_exhaustive_truth_table_all_fact_combinations(self) -> None:
        registrations: tuple[RepoRegistration, ...] = ("registered", "unbound", "unregistered", "not_applicable")
        total = 0
        for ready, profiled, reg_count, reg, team_hints, work, explicit_target, retired in itertools.product(
            (False, True),
            (False, True),
            (0, 1),
            registrations,
            (False, True),
            WORK_STATES,
            (False, True),
            ((), ("/tmp/home/skills/retired-override",)),
        ):
            total += 1
            m = MachineFacts(
                ready=ready,
                profiled=profiled,
                registered_repo_count=reg_count,
                retired_skill_overrides=retired,
            )
            r = (
                RepoFacts.not_applicable()
                if reg == "not_applicable"
                else RepoFacts(
                    registration=reg,
                    in_git_repo=True,
                    slug="acme/demo",
                    forge="github",
                    host="github.com",
                    repo_dir="/tmp/demo",
                    team_hints=team_hints,
                    known_verify_cmd="uv run pytest" if team_hints else None,
                    has_ci=True,
                )
            )
            decision = derive_entry(m, r, work, explicit_target=explicit_target)
            exp_ob, exp_work, exp_mode, exp_pending = _expected_decision(
                ready, profiled, reg_count, reg, team_hints, work, explicit_target, retired
            )
            self.assertIn(decision.onboarding_state, ONBOARDING_STATES)
            self.assertIn(decision.work_state, WORK_STATES)
            self.assertIn(decision.entry_mode, ENTRY_MODES)
            self.assertEqual(
                (decision.onboarding_state, decision.work_state, decision.entry_mode, decision.pending_setup),
                (exp_ob, exp_work, exp_mode, exp_pending),
            )
        self.assertEqual(total, 2 * 2 * 2 * 4 * 2 * 6 * 2 * 2)

    def test_curated_priority_cases(self) -> None:
        # 1. Machine failure beats waiting_user
        d_broken = derive_entry(
            MachineFacts(ready=False, profiled=True, registered_repo_count=2),
            RepoFacts.not_applicable(),
            "waiting_user",
            explicit_target=False,
        )
        self.assertEqual((d_broken.onboarding_state, d_broken.entry_mode, d_broken.pending_setup), ("machine_cold", "bootstrap_machine", ()))

        # 2. waiting_user beats first-run cold machine and records bootstrap_machine in pending_setup
        d_wait_cold = derive_entry(
            MachineFacts(ready=True, profiled=False, registered_repo_count=0),
            RepoFacts("unregistered", True, "acme/demo", "github", "github.com", "/tmp/demo", False, None, False),
            "waiting_user",
            explicit_target=False,
        )
        self.assertEqual(
            (d_wait_cold.onboarding_state, d_wait_cold.entry_mode, d_wait_cold.pending_setup),
            ("machine_cold", "attend_work", ("bootstrap_machine",)),
        )

        # 3. blocked beats onboard_repo and records onboard_repo in pending_setup
        d_blk_unreg = derive_entry(
            MachineFacts(ready=True, profiled=True, registered_repo_count=1),
            RepoFacts("unregistered", True, "acme/new", "github", "github.com", "/tmp/new", False, None, True),
            "blocked",
            explicit_target=False,
        )
        self.assertEqual(
            (d_blk_unreg.onboarding_state, d_blk_unreg.entry_mode, d_blk_unreg.pending_setup),
            ("repo_unregistered", "attend_work", ("onboard_repo",)),
        )

        # 4. Registered repo + idle -> fast_lane
        d_fast = derive_entry(
            MachineFacts(ready=True, profiled=False, registered_repo_count=1),
            RepoFacts("registered", True, "acme/demo", "github", "github.com", "/tmp/demo", True, "pytest", True),
            "idle",
            explicit_target=False,
        )
        self.assertEqual((d_fast.onboarding_state, d_fast.entry_mode, d_fast.pending_setup), ("ready", "fast_lane", ()))

    def test_work_state_priority_is_single_source_of_truth_and_leaf_is_pure_stdlib(self) -> None:
        self.assertIs(loop_help.WORK_STATE_PRIORITY, WORK_STATE_PRIORITY)
        self.assertEqual(WORK_STATE_PRIORITY, ("waiting_user", "blocked", "retro", "running"))

        # AST check: _select_topic references WORK_STATE_PRIORITY and has no duplicate literal tuple
        src = inspect.getsource(loop_help._select_topic)
        tree = ast.parse(src)
        referenced_names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertIn("WORK_STATE_PRIORITY", referenced_names)
        for node in ast.walk(tree):
            if isinstance(node, ast.Tuple) and len(node.elts) == 4:
                vals = tuple(e.value for e in node.elts if isinstance(e, ast.Constant))
                self.assertNotEqual(vals, WORK_STATE_PRIORITY, "_select_topic must not duplicate WORK_STATE_PRIORITY literal")

        # Pure stdlib leaf check for onboarding.py
        ob_tree = ast.parse((SRC_DIR / "xxn_lite_loop" / "onboarding.py").read_text(encoding="utf-8"))
        for node in ast.walk(ob_tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "onboarding.py must not use relative imports")
                self.assertFalse((node.module or "").startswith("xxn_lite_loop"))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("xxn_lite_loop"))

    def test_registration_classifier_hints_ci_and_cards_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            other = root / "other"
            repo.mkdir()
            other.mkdir()

            self.assertEqual(
                classify_repo_registration(None, repo_dir=repo, registered_repos=["acme/demo"]),
                "not_applicable",
            )
            self.assertEqual(
                classify_repo_registration("acme/demo", repo_dir=repo, registered_repos=["acme/other"]),
                "unregistered",
            )
            self.assertEqual(
                classify_repo_registration("ACME/DEMO", repo_dir=repo, registered_repos=["acme/demo"], repos_config={}),
                "unbound",
            )
            self.assertEqual(
                classify_repo_registration(
                    "acme/demo",
                    repo_dir=repo,
                    registered_repos=["acme/demo"],
                    repos_config={"acme/demo": {"local_path": str(other)}},
                ),
                "unbound",
            )
            self.assertEqual(
                classify_repo_registration(
                    "ACME/DEMO",
                    repo_dir=repo,
                    registered_repos=["acme/demo"],
                    repos_config={"acme/demo": {"local_path": str(repo)}},
                ),
                "registered",
            )

            hints = repo / ".xxn-loop" / "hints.md"
            self.assertIsNone(read_verify_hint(hints))
            hints.parent.mkdir(parents=True)
            hints.write_text("# Team Hints\n- keep clean\n", encoding="utf-8")
            self.assertIsNone(read_verify_hint(hints))
            hints.write_text(
                f"# Team Hints\n\n{VERIFY_BEGIN}\n- 本地验证命令：`uv run pytest -q`\n{VERIFY_END}\n",
                encoding="utf-8",
            )
            self.assertEqual(read_verify_hint(hints), "uv run pytest -q")

            self.assertEqual(detect_ci_files(repo), [])
            wf = repo / ".github" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True)
            wf.write_text("name: CI\n", encoding="utf-8")
            (repo / ".gitlab-ci.yml").write_text("stages: [test]\n", encoding="utf-8")
            self.assertEqual(detect_ci_files(repo), [".github/workflows/ci.yml", ".gitlab-ci.yml"])

            # Every next_steps cmd parses with loop.build_parser() and all human text is clean
            parser = loop_mod.build_parser()
            samples = [
                (MachineFacts(False, False, 0), RepoFacts.not_applicable(), "unknown", None),
                (MachineFacts(True, False, 0), RepoFacts.not_applicable(), "unknown", None),
                (MachineFacts(True, True, 0), RepoFacts.not_applicable(), "unknown", None),
                (MachineFacts(True, True, 1), RepoFacts("unregistered", True, "a/b", "github", "github.com", str(repo), False, None, False), "idle", None),
                (MachineFacts(True, True, 1), RepoFacts("unregistered", True, "a/b", "github", "github.com", str(repo), True, "uv run pytest", True), "idle", None),
                (MachineFacts(True, True, 1), RepoFacts("unbound", True, "a/b", "github", "github.com", str(repo), False, None, True), "idle", None),
                (MachineFacts(True, False, 0, ("/tmp/old",)), RepoFacts("unregistered", True, "a/b", "github", "github.com", str(repo), False, None, False), "waiting_user", "a/b#1"),
                (MachineFacts(True, True, 1), RepoFacts("registered", True, "a/b", "github", "github.com", str(repo), False, None, True), "running", "a/b#2"),
                (MachineFacts(True, True, 1), RepoFacts("registered", True, "a/b", "github", "github.com", str(repo), False, None, True), "idle", None),
            ]
            for m, r, wk, iss in samples:
                d = derive_entry(m, r, wk, explicit_target=False)
                steps = next_steps_for(d, r, machine_ready=m.ready, primary_issue=iss)
                self.assertTrue(steps)
                for step in steps:
                    tokens = shlex.split(step["cmd"])
                    self.assertEqual(tokens[0], "loop")
                    parser.parse_args(tokens[1:])
                    self.assertEqual(check_no_host_or_model_binding(step["why"]), [])
                    self.assertIsNone(loop_help._INTERNAL_CODE_RE.search(step["why"]))
                rendered = format_next_steps_lines(steps)
                self.assertEqual(sum(1 for ln in rendered if ln.startswith("下一步：")), 1)
                for ln in rendered:
                    self.assertEqual(check_no_host_or_model_binding(ln), [])

                if d.entry_mode == "bootstrap_machine":
                    summary, card = bootstrap_machine_card(machine_ready=m.ready)
                elif d.entry_mode == "onboard_repo":
                    summary, card = onboard_repo_card(d, r)
                else:
                    continue
                for txt in (summary, *card.values()):
                    self.assertEqual(check_no_host_or_model_binding(txt), [])
                    self.assertIsNone(loop_help._INTERNAL_CODE_RE.search(txt))

            for ok_flag, prof_flag in ((False, False), (True, False), (True, True)):
                lines = machine_next_step_lines(ok_flag, prof_flag)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("下一步："))
                self.assertEqual(check_no_host_or_model_binding(lines[0]), [])

            for msg, is_auth in (("401 unauthorized", True), ("已改名为 xxn-lite-loop-help", False), ("other error", False)):
                hint = help_error_next_step(msg, is_auth=is_auth)
                self.assertTrue(hint.startswith("下一步："))
                self.assertEqual(check_no_host_or_model_binding(hint), [])

            self.assertEqual(
                RepoFacts.not_applicable().to_dict(),
                {
                    "registration": "not_applicable", "in_git_repo": None, "slug": None, "forge": None,
                    "host": None, "repo_dir": None, "team_hints": None, "known_verify_cmd": None, "has_ci": None,
                },
            )


if __name__ == "__main__":
    unittest.main()
