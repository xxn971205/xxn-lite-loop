"""Keep repository policy out of portable assets and role instructions in sync."""

import ast
import re
import unittest
from collections import Counter
from pathlib import Path

from xxn_lite_loop.follow_reply import SCENARIO_FALLBACK_PHRASES, check_follow_reply
from xxn_lite_loop.wakeup import build_wakeup_signals

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src/xxn_lite_loop"
LOCAL_ONLY = re.compile(
    r"Fast Gate|Full Gate(?: - Exhaustive| - Scenarios)?|Wheel Cleanroom|CI Result|Detect Changes|tier=loop|"
    r"fast-gate-(?:macos|windows|ubuntu)|wheel-cleanroom|full-gate-(?:scenarios|exhaustive)|"
    r"ci-result|gate[/\\](?:[\w.-]+[/\\])*[\w.-]+\.py", re.I,
)
HEALTH_STANDARD_REFERENCES = Counter({
    "gate/health_gate.py": 9, "gate/run.py": 2, "gate/checker/indep_checker.py": 1,
    "Fast Gate": 7, "fast gate": 3, "CI Result": 2,
})


def private_terms(path, text):
    hits = Counter(LOCAL_ONLY.findall(text))
    if path == "docs/testing-health-standard.md":
        hits -= HEALTH_STANDARD_REFERENCES
    violations = set(hits)
    if "FakeForge" not in text:
        return violations
    if path.startswith(("methods/", "templates/", "skills/", "docs/")) or path in ("README.md", "SKILL.md"):
        violations.add("FakeForge")
    elif path in ("doctor.py", "loop_help.py", "wakeup.py", "config_schema.py") or path.startswith("init_"):
        nodes = ast.parse(text).body
        if path == "config_schema.py":
            nodes = [n for n in nodes if isinstance(n, (ast.Assign, ast.AnnAssign))
                     and any(isinstance(t, ast.Name) and t.id == "CONFIG_LOCATION_HINT"
                             for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))]
        if any(isinstance(n, ast.Constant) and "FakeForge" in str(n.value) for node in nodes for n in ast.walk(node)):
            violations.add("FakeForge")
    return violations


def idle_policy(text):
    blocks = re.split(r"\n(?:[ \t]*\n|(?=[ \t]*(?:[-*+] |\d+\. |#)))", text)
    text = "\n".join("".join(line.strip() for line in block.splitlines()) for block in blocks)
    if re.search(r"(?:空闲|无变化|无待办|退场|idle=true)[^。\n]*(?:一律|无论如何|必须|始终)[^。\n]*(?:汇总|汇报)", text):
        return False
    policies = [block for block in text.splitlines() if "idle=true" in block]
    return bool(policies) and all(block.count("idle=true") == 1 and re.search(
        r"全仓.*loop next --json.*idle=true.*复查一次.*在途会话.*0 条状态变更.*且待用户确认"
        r".*(?:无变化|没有变化).*则静默退场.*(?:否则|其余情况).*搭档.*单次结构化业务汇总", block
    ) for block in policies)


def partner_only(text):
    instructions = re.sub(r'(?m)^\s*reask_cmd = f"loop reask --ask [^"]+"$', "", text)
    required = "仅搭档可执行 `loop reask"
    return required in instructions and "loop reask" not in instructions.replace(required, "")


class PortableProtocol(unittest.TestCase):
    def test_free_private_repo_example_is_neutral(self):
        source = (ROOT / "gate/tests/test_forge_github.py").read_text(encoding="utf-8")
        examples = re.findall(r"GitHub Free private repo \+ official plan 403 \+ allow_no_ci=True \((.*?)\)", source)
        self.assertEqual(examples, ["free-private-repo mode"])

    def test_product_and_docs(self):
        for base in (PACKAGE, ROOT / "docs"):
            for file in base.rglob("*"):
                if file.is_file() and "__pycache__" not in file.parts:
                    name = file.relative_to(PACKAGE if base == PACKAGE else ROOT).as_posix()
                    if file.parent == ROOT / "docs/images" and file.suffix == ".png":
                        with file.open("rb") as image:
                            self.assertEqual(image.read(8), b"\x89PNG\r\n\x1a\n", name)
                        continue
                    self.assertFalse(private_terms(name, file.read_text(encoding="utf-8")), name)
        for name in ("SKILL.md", "README.md"):
            self.assertFalse(private_terms(name, (ROOT / name).read_text(encoding="utf-8")), name)

    def test_private_terms_distinguish_user_copy_and_internal_code(self):
        for name in ("methods/planning.md", "templates/confirm.md", "skills/help/SKILL.md",
                     "docs/forge-adapters.md", "README.md", "SKILL.md"):
            self.assertEqual(private_terms(name, "请先配置 FakeForge"), {"FakeForge"}, name)
        for name in ("loop_help.py", "init_merge.py", "doctor.py", "wakeup.py", "config_schema.py"):
            self.assertEqual(private_terms(name, 'CONFIG_LOCATION_HINT = "请配置 FakeForge"'), {"FakeForge"}, name)
        for name in ("store.py", "loop_help.py"):
            self.assertFalse(private_terms(name, "class FakeForge: pass"))
        for term in ("Full Gate - Exhaustive", "fast-gate-macos", "gate/run.py"):
            for name in ("store.py", "docs/guide.md"):
                self.assertEqual(private_terms(name, f"# 运行 {term}"), {term})
        standard = "docs/testing-health-standard.md"
        text = (ROOT / standard).read_text(encoding="utf-8")
        self.assertEqual(private_terms(standard, text + "Full Gate - Exhaustive"), {"Full Gate - Exhaustive"})

    def test_scheduler_exit(self):
        for name, text in (
            ("wakeup", build_wakeup_signals()["scheduler"]["first_message"]),
            ("scheduler", (PACKAGE / "methods/scheduler.md").read_text(encoding="utf-8")),
            ("skill", (ROOT / "SKILL.md").read_text(encoding="utf-8")),
        ):
            self.assertTrue(idle_policy(text), name)
            self.assertTrue(idle_policy(text.replace("则静默退场", "\n则静默退场")), name)
            self.assertFalse(idle_policy(text.replace("则静默退场", "\n\n则静默退场")), name)
            self.assertFalse(idle_policy(text.replace("则静默退场", "则必须汇报后退场")), name)
            self.assertFalse(idle_policy(text + "\n当 idle=true 时一律汇报。"), name)
            self.assertFalse(idle_policy(text + "\n当 idle=true 时跳过复查。"), name)
            self.assertFalse(idle_policy(text + "\n空闲退场必须发送汇总。"), name)
            self.assertFalse(idle_policy(text + "\n空闲退场必须\n  发送汇总。"), name)

    def test_only_partner_can_reask(self):
        for name in ("methods/release.md", "commands_merge_mainline.py"):
            text = (PACKAGE / name).read_text(encoding="utf-8")
            self.assertTrue(partner_only(text), name)
            self.assertFalse(partner_only(text.replace("仅搭档可执行", "调度可执行", 1)), name)

    def test_follow_fallback_matches_validator(self):
        text = (PACKAGE / "methods/follow.md").read_text(encoding="utf-8")
        self.assertIn("正文必须与规定话术严格相等，不得追加说明", text)
        phrases = dict(re.findall(r"`([a-z-]+)`[^\n]*正文为「([^」]+)」", text))
        self.assertEqual(phrases, SCENARIO_FALLBACK_PHRASES)
        for scenario, phrase in phrases.items():
            for body in (phrase, "明天上线。" + phrase, phrase + "明天上线。"):
                result = check_follow_reply(f"【订单】12月1日上午 {body}", issue_title="订单", scenario=scenario)
                self.assertEqual(result["ok"], body == phrase, result)
