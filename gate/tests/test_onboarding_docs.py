"""TE-C1..TE-C4: Anti-drift tests for onboarding docs, bootstrap prompt, and startup protocol."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath, PureWindowsPath

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import installer as installer_mod  # noqa: E402
from xxn_lite_loop import loop as loop_mod  # noqa: E402
from xxn_lite_loop.config_schema import MODEL_ROLE_KEYS  # noqa: E402
from xxn_lite_loop.design_validate import check_no_host_call_table  # noqa: E402
from xxn_lite_loop.onboarding import ENTRY_MODES, ONBOARDING_STATES, WORK_STATES  # noqa: E402
from xxn_lite_loop.skills_catalog import check_no_host_or_model_binding  # noqa: E402

BOOTSTRAP_BEGIN = "<!-- xxn-lite-loop:bootstrap-prompt:begin -->"
BOOTSTRAP_END = "<!-- xxn-lite-loop:bootstrap-prompt:end -->"

README_PATH = REPO_ROOT / "README.md"
SKILL_PATH = REPO_ROOT / "SKILL.md"
TRY_IT_PATH = REPO_ROOT / "docs" / "try-it.md"
HELP_SKILL_PATH = REPO_ROOT / "src" / "xxn_lite_loop" / "skills" / "xxn-lite-loop-help" / "SKILL.md"

_INLINE_CLI_CMD_RE = re.compile(r"(?<!`)`(loop [^`\r\n]+|loop-install(?: [^`\r\n]+)?)`(?!`)")
_ANGLE_PLACEHOLDER_RE = re.compile(r"<([^>\r\n]+)>")
_EXIT_ZERO_FLAGS = frozenset({"-h", "--help", "--version"})


def extract_bootstrap_prompt(readme_text: str) -> str:
    """Extract the fenced bootstrap prompt block delimited by begin/end markers."""
    begin_count = readme_text.count(BOOTSTRAP_BEGIN)
    end_count = readme_text.count(BOOTSTRAP_END)
    if begin_count != 1 or end_count != 1:
        raise AssertionError(
            f"Expected exactly one bootstrap prompt marker pair, got begin={begin_count}, end={end_count}"
        )
    start = readme_text.index(BOOTSTRAP_BEGIN) + len(BOOTSTRAP_BEGIN)
    end = readme_text.index(BOOTSTRAP_END)
    if start >= end:
        raise AssertionError("Bootstrap prompt begin marker must precede end marker")
    block = readme_text[start:end].strip()
    if not block:
        raise AssertionError("Bootstrap prompt block must not be empty")
    return block


def expand_doc_loop_commands(raw_cmd: str) -> list[list[str]]:
    """Normalize placeholders and expand every `|` alternative in a documented `loop ...` command."""
    cleaned = raw_cmd.strip().replace("\\|", "|")

    def _replace_angle(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if "=" in inner:
            _, _, rhs = inner.partition("=")
            if "|" in rhs:
                return "H1=" + "|".join(p.strip() for p in rhs.split("|"))
            return "H1=true"
        if "|" in inner:
            return "|".join(p.strip() for p in inner.split("|"))
        return "placeholder"

    cleaned = _ANGLE_PLACEHOLDER_RE.sub(_replace_angle, cleaned)
    cleaned = re.sub(r"[…]+|\.{3,}", " ", cleaned)

    tokens = shlex.split(cleaned)
    slot_options: list[list[str]] = []
    for tok in tokens:
        if not tok or tok in {"...", "…"}:
            continue
        if "|" in tok:
            if "=" in tok:
                lhs, _, rhs = tok.partition("=")
                opts = [f"{lhs}={alt}" for alt in rhs.split("|")] if "|" in rhs else [tok]
            else:
                opts = tok.split("|")
            slot_options.append(opts)
        else:
            slot_options.append([tok])

    if not slot_options:
        return []
    base = [opts[0] for opts in slot_options]
    variants: list[list[str]] = [base]
    for idx, opts in enumerate(slot_options):
        for alt in opts[1:]:
            variants.append([*base[:idx], alt, *base[idx + 1 :]])
    return variants


def parse_doc_cli_command(raw_cmd: str) -> list[list[str]]:
    """Parse every expanded variant of a documented `loop` or `loop-install` command."""
    variants = expand_doc_loop_commands(raw_cmd)
    if not variants:
        raise AssertionError(f"Expected non-empty CLI command, got {variants!r} from {raw_cmd!r}")

    parsers = {
        "loop": loop_mod.build_parser(),
        "loop-install": installer_mod.build_parser(),
    }
    for tokens in variants:
        if not tokens or tokens[0] not in parsers:
            raise AssertionError(f"Expected command starting with 'loop' or 'loop-install', got {tokens!r} from {raw_cmd!r}")
        parser = parsers[tokens[0]]
        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                parser.parse_args(tokens[1:])
        except SystemExit as exc:
            if exc.code == 0 and any(flag in _EXIT_ZERO_FLAGS for flag in tokens[1:]):
                continue
            raise AssertionError(
                f"CLI parse failed (exit={exc.code}) for {raw_cmd!r} -> {tokens!r}: {err_buf.getvalue().strip()}"
            ) from exc
    return variants


def extract_fenced_bash_cli_commands(md_text: str) -> list[str]:
    """Extract standalone `loop ...` and `loop-install ...` lines from fenced bash/sh/shell blocks."""
    cmds: list[str] = []
    in_bash_fence = False
    for raw_line in md_text.splitlines():
        stripped = raw_line.strip()
        if not in_bash_fence:
            if stripped.startswith("```") and stripped[3:].strip().lower() in {"bash", "sh", "shell"}:
                in_bash_fence = True
            continue
        if stripped.startswith("```"):
            in_bash_fence = False
            continue
        if stripped.startswith("loop ") or stripped == "loop-install" or stripped.startswith("loop-install "):
            cmds.append(stripped)
    return cmds


class TestOnboardingDocsContract(unittest.TestCase):
    def test_command_client_guard_examples(self) -> None:
        guide = TRY_IT_PATH.read_text(encoding="utf-8")
        section = guide.split("### 2. 环境体检与守门脚本", 1)[1].split("\n### ", 1)[0]
        for term in ("Cwd", "cwd", "workdir", "working_directory", "hooks.json", "config.toml"):
            self.assertIn(f"`{term}`", section)
        self.assertIn("冲突", section)
        self.assertEqual(check_no_host_call_table(section), [])

        commands = []
        for block in re.findall(r"```json\n(.*?)\n```", section, re.S):
            hook = json.loads(block)["hooks"]["PreToolUse"][0]["hooks"][0]
            self.assertEqual(hook["type"], "command")
            args = shlex.split(hook["command"])
            self.assertEqual(args[-2:], ["--protocol", "exit-code"])
            commands.append(args[:-2])

        posix, windows = commands
        [script] = posix
        self.assertTrue(PurePosixPath(script).is_absolute())
        self.assertEqual(PurePosixPath(script).name, "loop-guard.sh")
        self.assertEqual(windows[:-1], ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
        self.assertTrue(PureWindowsPath(windows[-1]).is_absolute())
        self.assertEqual(PureWindowsPath(windows[-1]).name, "loop-guard.ps1")

        [config] = re.findall(r"```toml\n(.*?)\n```", section, re.S)
        settings = tomllib.loads(config)
        self.assertIs(settings["features"]["hooks"], True)
        self.assertGreaterEqual(settings["agents"]["max_depth"], 2)

    def test_native_retro_and_config_guidance(self) -> None:
        features = README_PATH.read_text(encoding="utf-8").split("## 核心特性")[1].split("\n## ")[0]
        self.assertIn("xxn-lite-loop-retro", features)
        section = TRY_IT_PATH.read_text(encoding="utf-8").split("## Day-N")[1].split("### 2.")[1].split("### ")[0]
        heading, body = section.split("\n", 1)
        self.assertIn("xxn-lite-loop-retro", heading)
        self.assertRegex(body, r"xxn-lite-loop-retro.+复盘")
        help_skill = HELP_SKILL_PATH.read_text(encoding="utf-8")
        for token in ("models_overview", "deprecation_notices", "optional_suggestions", "allow_mainline_merge",
                      "preferences.yaml", "repos_config", "LOOP_CONFIG"):
            self.assertIn(token, help_skill)

    def test_te_c1_readme_bootstrap_prompt_contract(self) -> None:
        readme_text = README_PATH.read_text(encoding="utf-8")
        self.assertLess(
            readme_text.index("## 让 Agent 帮你装（可直接复制）"),
            readme_text.index("## 快速安装"),
            "Bootstrap prompt section must appear before quick install section",
        )
        block = extract_bootstrap_prompt(readme_text)

        self.assertEqual(check_no_host_call_table(block), [], "Bootstrap prompt failed check_no_host_call_table")
        self.assertEqual(
            check_no_host_or_model_binding(block, label="README.md:bootstrap-prompt"),
            [],
            "Bootstrap prompt failed strong host/model binding check",
        )

        role_pattern = r"models[^\n]*?" + r"[^\w]+".join(re.escape(role) for role in MODEL_ROLE_KEYS)
        self.assertRegex(
            block,
            role_pattern,
            f"Bootstrap prompt must list MODEL_ROLE_KEYS in exact order: {MODEL_ROLE_KEYS}",
        )

        self.assertIn("uv tool install", block)
        self.assertIn("loop-install --dry-run", block)
        self.assertIn("`loop-install`", block)
        self.assertIn("install.sh", block)
        self.assertIn("install.ps1", block)

        self.assertEqual(
            MODEL_ROLE_KEYS,
            (
                "stage",
                "intake",
                "planning",
                "delivery",
                "verification",
                "release",
                "fix",
                "ruling",
                "follow",
                "retro",
                "patrol",
                "scheduler",
                "subagent",
            ),
        )
        self.assertIn("loop doctor --format text", block)
        self.assertNotIn("--write-host-yaml", block)
        self.assertNotIn("host.yaml", block)
        self.assertIn("大白话", block)
        self.assertIn("候选池", block)

    def test_te_c2_docs_pass_strong_host_and_model_binding_check(self) -> None:
        targets = (
            ("README.md", README_PATH),
            ("SKILL.md", SKILL_PATH),
            ("docs/try-it.md", TRY_IT_PATH),
            ("src/xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md", HELP_SKILL_PATH),
            ("xxn-lite-loop-retro/SKILL.md", HELP_SKILL_PATH.parents[1] / "xxn-lite-loop-retro/SKILL.md"),
        )
        for label, path in targets:
            with self.subTest(doc=label):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(
                    check_no_host_or_model_binding(text, label=label),
                    [],
                    f"{label} failed strong check_no_host_or_model_binding",
                )

        for label, path in (("docs/try-it.md", TRY_IT_PATH), ("xxn-lite-loop-help/SKILL.md", HELP_SKILL_PATH)):
            with self.subTest(additive_contract=label):
                text = path.read_text(encoding="utf-8")
                self.assertIn("schema_version=1", text)
                self.assertIn("忽略未知字段", text)

    def test_te_c3_entry_modes_covered_in_skill_and_help_docs(self) -> None:
        skill_text = SKILL_PATH.read_text(encoding="utf-8")
        help_text = HELP_SKILL_PATH.read_text(encoding="utf-8")

        self.assertLess(
            skill_text.index("## 启动协议"),
            skill_text.index("## 三档与适用边界"),
            "Startup protocol must appear before tier boundary section in SKILL.md",
        )

        for mode in ENTRY_MODES:
            with self.subTest(entry_mode=mode):
                self.assertIn(mode, skill_text, f"SKILL.md missing entry_mode {mode!r}")
                self.assertIn(mode, help_text, f"xxn-lite-loop-help/SKILL.md missing entry_mode {mode!r}")

        self.assertIn("pending_setup", skill_text)
        self.assertIn("loop init --dry-run --json --repo-dir", skill_text)
        self.assertIn("pending_setup", help_text)
        for token in ("update_summary", "update_available", "skill_drifts", "loop-install --changelog"):
            with self.subTest(update_protocol_token=token):
                self.assertIn(token, skill_text, f"SKILL.md missing update protocol token {token!r}")
                self.assertIn(token, help_text, f"xxn-lite-loop-help/SKILL.md missing update protocol token {token!r}")
        for state in ONBOARDING_STATES:
            self.assertIn(state, help_text, f"xxn-lite-loop-help/SKILL.md missing onboarding_state {state!r}")
        for state in WORK_STATES:
            self.assertIn(state, help_text, f"xxn-lite-loop-help/SKILL.md missing work_state {state!r}")
        self.assertIn("next_steps", help_text)

    def test_te_c4_documented_loop_commands_parse_cleanly(self) -> None:
        readme_text = README_PATH.read_text(encoding="utf-8")
        readme_block = extract_bootstrap_prompt(readme_text)
        sources: tuple[tuple[str, str, bool], ...] = (
            ("README.md:bootstrap-prompt", readme_block, False),
            ("README.md", readme_text, True),
            ("SKILL.md", SKILL_PATH.read_text(encoding="utf-8"), False),
            ("docs/try-it.md", TRY_IT_PATH.read_text(encoding="utf-8"), True),
            ("src/xxn_lite_loop/skills/xxn-lite-loop-help/SKILL.md", HELP_SKILL_PATH.read_text(encoding="utf-8"), False),
        )

        parsed_counts = {"loop": 0, "loop-install": 0}
        for label, text, also_scan_bash_fences in sources:
            inline_cmds = _INLINE_CLI_CMD_RE.findall(text)
            self.assertGreater(len(inline_cmds), 0, f"{label} yielded zero inline backtick CLI commands")
            all_cmds = list(inline_cmds)
            if also_scan_bash_fences:
                fenced_cmds = extract_fenced_bash_cli_commands(text)
                self.assertGreater(len(fenced_cmds), 0, f"{label} yielded zero fenced bash CLI commands")
                all_cmds.extend(fenced_cmds)

            doc_programs: set[str] = set()
            for raw_cmd in all_cmds:
                with self.subTest(doc=label, cmd=raw_cmd):
                    variants = parse_doc_cli_command(raw_cmd)
                    prog = variants[0][0]
                    parsed_counts[prog] += 1
                    doc_programs.add(prog)
            self.assertEqual(
                doc_programs,
                {"loop", "loop-install"},
                f"{label} expected both `loop` and `loop-install` commands, got {sorted(doc_programs)}",
            )

        self.assertGreater(parsed_counts["loop"], 0)
        self.assertGreater(parsed_counts["loop-install"], 0)

    def test_te_c4_parser_helper_accepts_version_and_rejects_invalid_commands(self) -> None:
        for good_cmd in (
            "loop --version",
            "loop-install",
            "loop-install --version",
            "loop-install --changelog --from <旧版本> --to <新版本> --offline --json",
            "loop-install --upgrade --dry-run --target <目录>",
        ):
            with self.subTest(good_cmd=good_cmd):
                parse_doc_cli_command(good_cmd)

        for bad_cmd in (
            "loop nonexistent-subcmd",
            "loop retro validate",
            "loop help --unknown-flag",
            "loop template invalid_tpl",
            "loop help --topic auto|not-a-real-topic --json",
            "loop help --topic=auto|not-a-real-topic --json",
            "loop template <design|invalid_tpl>",
            "loop-install --unknown-flag",
            "loop-install --check --upgrade",
            "loop-install --check --changelog",
            "loop-install --from",
            "loop-install --target",
            "other-cli --help",
        ):
            with self.subTest(bad_cmd=bad_cmd):
                with self.assertRaises(AssertionError):
                    parse_doc_cli_command(bad_cmd)


if __name__ == "__main__":
    unittest.main()
