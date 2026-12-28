"""Offline checks for the desktop.v1 directory. Never dispatch a tool example."""

import argparse
import contextlib
import io
import json
import unittest
from collections import Counter
from pathlib import Path

from xxn_lite_loop import __version__, config_schema, guard, installer, loop, role_table

ARGS = ["desktop", "capabilities", "--schema", "desktop.v1", "--json"]
READ = "capabilities repos init-preview observe issue-read config-read config-preview retro-inventory retro-reports retro-report".split()


def children(parser):
    return next((a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {})


class DesktopDirectory(unittest.TestCase):
    def directory(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(loop.main(ARGS), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["schema"], result["engine_version"]), ("desktop.v1", __version__))
        return result

    def test_every_example_parses_and_has_a_destination(self):
        data = self.directory()
        cli, install = loop.build_parser(), installer.build_parser()
        tools = data["tools"]
        self.assertEqual(len({t["route"] for t in tools}), 84)
        self.assertEqual(Counter(t["example_effect"] for t in tools), {"read": 43, "preview": 4, "help": 37})
        commands = {"desktop"}
        for tool in tools:
            with self.subTest(example=tool["cmd"]):
                binary, *args = tool["cmd"].split()
                parser = {"loop": cli, "loop-install": install}[binary]
                if binary == "loop" and args[0] != "--version":
                    commands.add(args[0])
                with contextlib.redirect_stdout(io.StringIO()):
                    if args[-1] in ("--help", "--version"):
                        with self.assertRaises(SystemExit) as exit_code:
                            parser.parse_args(args)
                        self.assertEqual(exit_code.exception.code, 0)
                    else:
                        parser.parse_args(args)
                for key in ("operation_effects", "authorization", "directory", "recovery", "help"):
                    self.assertTrue(tool[key])
                self.assertFalse(tool["executable"])
        retired = {t["cmd"].split()[1] for t in data["retired"]}
        self.assertEqual(retired, {"ask", "problem"})
        self.assertEqual(retired, role_table.MAIN_CHECKOUT_FORBIDDEN_COMMANDS)
        self.assertTrue(commands.isdisjoint(retired))
        self.assertEqual(set(children(cli)), commands | retired)
        self.assertEqual(len(commands), 32)

    def test_operation_permissions_do_not_follow_help_permissions(self):
        by_command = {t["cmd"]: t for t in self.directory()["tools"]}
        receipt = by_command["loop receipt --help"]
        for role in ("阶段", "修复", "复盘", "跟进", "调度", "搭档", "巡检", "裁决"):
            self.assertTrue(guard.evaluate_guard_command(receipt["cmd"], role)[0])
            self.assertEqual(role in receipt["authorization"], guard.evaluate_guard_command("loop receipt", role)[0])
        for command in ("new", "design", "reask", "void", "brief", "stop", "ask-downgrade"):
            tool = by_command[f"loop {command} --help"]
            self.assertEqual(tool["authorization"], role_table.resolve_main_checkout_command_role(command))
            self.assertEqual(tool["operation_effects"], ["write"])

    def test_protocol_and_guard(self):
        data = self.directory()
        verbs = {v["verb"]: v for v in data["protocol"]}
        self.assertEqual(set(verbs), set(READ + ["config-apply"]))
        self.assertEqual(set(children(children(loop.build_parser())["desktop"])), set(verbs))
        self.assertEqual([k for k, v in verbs.items() if v["available"]], ["capabilities", "repos", "observe", "issue-read", "config-read", "init-preview", "config-preview", "config-apply"])
        self.assertEqual(verbs["capabilities"]["help"], "loop desktop capabilities --help")
        self.assertEqual(verbs["config-apply"]["role"], "搭档")
        for key, spec in verbs.items():
            expected = "write" if key == "config-apply" else "preview" if key.endswith("-preview") else "read"
            self.assertEqual(spec["effect"], expected, key)
        self.assertNotIn("desktop", guard._LOOP_READONLY_CMDS)
        self.assertEqual(role_table.resolve_main_checkout_command_role("desktop", variant="config-apply"), "搭档")
        for role in ("阶段", "修复", "裁决", "复盘", "调度", "巡检", "跟进", "搭档", None):
            for verb in [*READ, "config-apply", "future"]:
                with self.subTest(role=role, verb=verb):
                    args = ["desktop", verb]
                    self.assertEqual(guard._evaluate_loop_cli(args + ARGS[2:], 0, role)[0],
                                     verb in READ or (verb == "config-apply" and role == "搭档"))
                    self.assertEqual(guard._evaluate_loop_cli(args + ["--help"], 0, role)[0], verb != "future")
        with contextlib.redirect_stderr(io.StringIO()):
            for verb in set(verbs) - {"capabilities", "repos", "observe", "issue-read", "config-read", "init-preview", "config-preview", "config-apply"}:
                self.assertEqual(loop.main(["desktop", verb, *ARGS[2:]]), 1)
            with self.assertRaises(SystemExit):
                loop.main(["desktop", "capabilities", "--schema", "desktop.v2", "--json"])

    def test_field_scope_and_default(self):
        fields = {f["key"]: f for f in self.directory()["fields"]}
        self.assertEqual(len(fields), 45)
        defaults = config_schema.EffectivePreferences().to_dict()
        self.assertEqual(set(defaults), config_schema.PERSONAL_TOP_LEVEL_KEYS)
        expected = set()
        for group, value in defaults.items():
            for leaf, default in (value.items() if isinstance(value, dict) else [("", value)]):
                key = group + "." + leaf if leaf else group
                expected.add(key)
                with self.subTest(key=key):
                    field = fields[key]
                    self.assertEqual(field["default"], default)
                    allowed = ["personal", "repo"] if group in config_schema.REPO_TOP_LEVEL_KEYS else ["personal"]
                    self.assertEqual(field["layers"], allowed)
                    self.assertEqual(bool(field["lock"]), key == "confirm.合并主分支")
                    if field["nullable"]:
                        config_schema.validate_preferences_mapping({group: {leaf: None} if leaf else None})
        self.assertEqual(set(fields) - expected, {"allow_offline", "allow_no_ci", "allow_mainline_merge", "default_track"})
        for key in set(fields) - expected:
            self.assertEqual(fields[key]["layers"], ["registration"])

    def test_parser_variants_match_reviewed_inventory(self):
        baseline = Path(__file__).with_name("fixtures") / "desktop_cli.txt"
        expected = set()
        for row in baseline.read_text(encoding="utf-8").splitlines():
            command, options = row.split(" | ")
            expected.update(f"{command} {flag}" for flag in options.split())
        cli = loop.build_parser()
        actual = set(variants(cli)) | set(variants(installer.build_parser()))
        self.assertSetEqual(expected, actual)
        children(cli)["merge"].add_argument("--new-mode", action="store_true")
        self.assertEqual(set(variants(cli)) - expected, {"loop merge --new-mode"})

    def test_role_and_field_inventories(self):
        data = self.directory()
        keys = {f["key"] for f in data["fields"]}
        for group, names in {
            "models": config_schema.VALID_MODEL_ROLES,
            "concurrency": config_schema.CONCURRENCY_FIELDS,
            "patrol": config_schema.PATROL_FIELDS,
            "follow": config_schema.FOLLOW_FIELDS,
            "confirm": set(config_schema.VALID_CONFIRM_NODES) - config_schema.DEPRECATED_CONFIRM_NODES,
            "gates": config_schema.VALID_GATES,
        }.items():
            self.assertEqual({k.split(".")[1] for k in keys if k.startswith(group + ".")}, set(names))
        record_kinds = {t["cmd"].split()[2] for t in data["tools"] if t["cmd"].startswith("loop record ")}
        self.assertEqual(record_kinds, guard._LOOP_PUBLIC_HELP_SUBACTIONS["record"])
        self.assertTrue(record_kinds <= set(data["record_kinds"]))
        self.assertEqual({(r["command"], r["variant"]): r["role"] for r in data["main_checkout_roles"]},
                         role_table.MAIN_CHECKOUT_COMMAND_ROLE_TABLE)


def variants(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from variants(child)
            continue
        for flag in action.option_strings or [action.dest]:
            if flag not in ("--help", "-h"):
                yield f"{parser.prog} {flag}"
                for choice in action.choices or ():
                    yield f"{parser.prog} {flag}={choice}"
