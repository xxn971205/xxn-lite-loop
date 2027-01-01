"""CI anti-rot inventory guard tests (Milestone Checkup 1, Section 3).

Locks cross-module parity across four high-drift surfaces so any future addition
or signature change fails immediately in Fast Gate (`unit` lane) unless all
required consumers or explicit whitelists are updated in lockstep:
  1. CLI subcommands (`loop.build_parser`) <-> `guard.py` & runtime `loop.main` dispatch
  2. Engine/command action prefixes <-> `action_recheck.py` & `engine/status.py` blockers
  3. Record kinds (`schema.KIND_SCHEMAS`) <-> labels, role auth, `fold.py` Pass 1-3,
     `render_record_comment`, and `loop record` dedicated-command partition
  4. `Forge` & `HostSessionStore` Protocol signatures <-> all implementations & subclasses
"""

from __future__ import annotations

import ast
import contextlib
import importlib
import inspect
import pkgutil
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "xxn_lite_loop"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

import xxn_lite_loop  # noqa: E402
from xxn_lite_loop import (  # noqa: E402
    action_recheck,
    forge,
    forge_factory,
    forge_github,
    forge_gitlab,
    guard,
    host_sessions,
    loop,
    messages,
    schema,
    store,
)
from xxn_lite_loop.design_doc import ValidationError  # noqa: E402
from xxn_lite_loop.engine import fold as engine_fold  # noqa: E402
from xxn_lite_loop.engine import status as engine_status  # noqa: E402
from xxn_lite_loop.engine.state import FoldedIssue  # noqa: E402
from xxn_lite_loop.role_table import (  # noqa: E402
    MAIN_CHECKOUT_COMMAND_ROLE_TABLE,
    MAIN_CHECKOUT_FORBIDDEN_COMMANDS,
    MAIN_CHECKOUT_RECORD_ACTION_KINDS,
    MAIN_CHECKOUT_UNIT_ONLY_COMMANDS,
    resolve_main_checkout_command_role,
)
from xxn_lite_loop.write_ops import record_entry  # noqa: E402

ALL_GUARD_ROLES: tuple[str, ...] = ("搭档", "调度", "阶段", "修复", "复盘", "裁决", "跟进", "巡检")


def _parse_module(rel_path: str) -> ast.Module:
    path = SRC_ROOT / rel_path
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _find_func(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name!r} not found")


def _resolve_str_pieces(
    expr: ast.AST,
    env: dict[str, list[ast.AST]],
    seen: frozenset[str] = frozenset(),
) -> tuple[list[str], bool]:
    """Resolve leading static string prefixes from constants, f-strings, `+`, `IfExp`, and bindings.

    Returns `(pieces, all_branches_resolved)`. If any branch of a variable or conditional cannot be
    resolved to a static leading string, `all_branches_resolved` is `False` so unresolved branches
    cannot be masked by sibling static assignments.
    """
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value], True
    if isinstance(expr, ast.IfExp):
        b_pieces, b_ok = _resolve_str_pieces(expr.body, env, seen)
        e_pieces, e_ok = _resolve_str_pieces(expr.orelse, env, seen)
        return b_pieces + e_pieces, (b_ok and e_ok)
    if isinstance(expr, ast.Name):
        if expr.id in seen or expr.id not in env:
            return [], False
        next_seen = seen | {expr.id}
        out: list[str] = []
        all_ok = True
        for bound in env[expr.id]:
            pieces, ok = _resolve_str_pieces(bound, env, next_seen)
            out.extend(pieces)
            if not ok or not pieces:
                all_ok = False
        return out, all_ok
    if isinstance(expr, ast.JoinedStr) and expr.values:
        prefixes = [""]
        all_ok = True
        for val in expr.values:
            inner = val.value if isinstance(val, ast.FormattedValue) else val
            part_opts, part_ok = _resolve_str_pieces(inner, env, seen)
            if not part_ok or not part_opts:
                all_ok = False
                break
            prefixes = [p + opt for p in prefixes for opt in part_opts]
            if all(":" in p for p in prefixes):
                return prefixes, True
        valid = [p for p in prefixes if ":" in p]
        return valid, (all_ok and bool(valid) and len(valid) == len(prefixes))
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left_opts, left_ok = _resolve_str_pieces(expr.left, env, seen)
        if not left_ok or not left_opts:
            return [], False
        if all(":" in p for p in left_opts):
            return left_opts, True
        right_opts, right_ok = _resolve_str_pieces(expr.right, env, seen)
        if not right_ok or not right_opts:
            return [], False
        combined = [l + r for l in left_opts for r in right_opts]
        valid = [p for p in combined if ":" in p]
        return valid, (bool(valid) and len(valid) == len(combined))
    return [], False


def _extract_colon_prefixes(expr: ast.AST, env: dict[str, list[ast.AST]]) -> tuple[set[str], bool]:
    pieces, all_ok = _resolve_str_pieces(expr, env)
    if not pieces:
        return set(), False
    with_colon = [text.split(":", 1)[0] for text in pieces if ":" in text]
    if len(with_colon) != len(pieces):
        return set(with_colon), False
    return set(with_colon), all_ok


def _collect_bindings(stmts: list[ast.stmt]) -> dict[str, list[ast.AST]]:
    """Collect both plain `Assign` and annotated `AnnAssign` variable bindings in `stmts`."""
    bindings: dict[str, list[ast.AST]] = {}
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        bindings.setdefault(tgt.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                bindings.setdefault(node.target.id, []).append(node.value)
    return bindings


def _collect_local_bindings(fn: ast.FunctionDef, module_env: dict[str, list[ast.AST]] | None = None) -> dict[str, list[ast.AST]]:
    """Collect local variable bindings in `fn`, falling back to `module_env` for module-level constants."""
    local = _collect_bindings(fn.body)
    if not module_env:
        return local
    merged = {k: list(v) for k, v in module_env.items()}
    for k, vals in local.items():
        merged[k] = vals
    return merged


def _extract_compared_str_literals(
    root: ast.AST,
    *,
    var_names: set[str],
    subscript_key: str | None = None,
) -> set[str]:
    """Collect string literals compared with `==` or `in {...}` against `var` / `x[key]` / `x.get(key)`."""
    found: set[str] = set()

    def _matches_lhs(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name) and expr.id in var_names:
            return True
        if subscript_key is not None:
            if (
                isinstance(expr, ast.Subscript)
                and isinstance(expr.slice, ast.Constant)
                and expr.slice.value == subscript_key
            ):
                return True
            if (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "get"
                and expr.args
                and isinstance(expr.args[0], ast.Constant)
                and expr.args[0].value == subscript_key
            ):
                return True
        return False

    for node in ast.walk(root):
        if not isinstance(node, ast.Compare) or not _matches_lhs(node.left):
            continue
        for op, comp in zip(node.ops, node.comparators):
            if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                found.add(comp.value)
            elif isinstance(op, ast.In) and isinstance(comp, (ast.Set, ast.Tuple, ast.List)):
                for elt in comp.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        found.add(elt.value)
    return found


def _extract_parser_subcommands() -> set[str]:
    parser = loop.build_parser()
    subcmds: set[str] = set()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            subcmds.update(str(k) for k in choices.keys())
    return subcmds


def _extract_emitted_action_prefixes() -> tuple[set[str], list[str]]:
    """Extract all action key prefixes emitted in `engine/*.py` (excl. consumer `status.py`) + direct bells.

    Returns `(prefixes, unresolved_sites)` so any dynamic/unresolvable action key fails loudly
    instead of slipping through silently.
    """
    prefixes: set[str] = set()
    unresolved: list[str] = []

    for py_path in sorted((SRC_ROOT / "engine").glob("*.py")):
        if py_path.name == "status.py":
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        mod_env = _collect_bindings([s for s in tree.body if isinstance(s, (ast.Assign, ast.AnnAssign))])
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            env = _collect_local_bindings(fn, mod_env)
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_bell_action":
                    key_expr = next((kw.value for kw in node.keywords if kw.arg == "action_key"), None)
                    if (
                        key_expr is None
                        and len(node.args) >= 2
                        and not any(isinstance(a, ast.Starred) for a in node.args[:2])
                    ):
                        key_expr = node.args[1]
                    if key_expr is None:
                        unresolved.append(f"{py_path.name}:{node.lineno} (_bell_action missing static action_key)")
                    else:
                        found, ok = _extract_colon_prefixes(key_expr, env)
                        prefixes.update(found)
                        if not ok or not found:
                            unresolved.append(f"{py_path.name}:{node.lineno} (_bell_action)")
                elif isinstance(node, ast.Dict) and fn.name != "_bell_action":
                    has_unpack = any(k is None for k in node.keys)
                    kv = {
                        k.value: v
                        for k, v in zip(node.keys, node.values)
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "type" in kv and "key" in kv:
                        found, ok = _extract_colon_prefixes(kv["key"], env)
                        prefixes.update(found)
                        if not ok or not found:
                            unresolved.append(f"{py_path.name}:{node.lineno} (action dict)")
                    elif "type" in kv and has_unpack:
                        unresolved.append(f"{py_path.name}:{node.lineno} (action dict unpack)")

    for rel in ("commands_session.py", "write_ops.py"):
        tree = _parse_module(rel)
        mod_env = _collect_bindings([s for s in tree.body if isinstance(s, (ast.Assign, ast.AnnAssign))])
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            env = _collect_local_bindings(fn, mod_env)
            for node in ast.walk(fn):
                if isinstance(node, ast.Dict):
                    kv = {
                        k.value: v
                        for k, v in zip(node.keys, node.values)
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "for" in kv and "to" in kv and "key" in kv:
                        found, ok = _extract_colon_prefixes(kv["for"], env)
                        prefixes.update(found)
                        if not ok or not found:
                            unresolved.append(f"{rel}:{node.lineno} (direct bell dict)")
    return prefixes, unresolved


def _discover_production_subclasses_with_methods(
    marker_methods: set[str],
    *,
    exclude: set[str],
) -> set[type[Any]]:
    """Import all `xxn_lite_loop.*` modules and return every production class (including subclasses)
    whose full MRO provides all `marker_methods`."""
    for mod_info in pkgutil.walk_packages(xxn_lite_loop.__path__, prefix=f"{xxn_lite_loop.__name__}."):
        importlib.import_module(mod_info.name)

    discovered: set[type[Any]] = set()
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not (mod_name == "xxn_lite_loop" or mod_name.startswith("xxn_lite_loop.")):
            continue
        for _, obj in vars(mod).items():
            if not isinstance(obj, type):
                continue
            if not (obj.__module__ == "xxn_lite_loop" or obj.__module__.startswith("xxn_lite_loop.")):
                continue
            if obj.__name__ in exclude:
                continue
            if all(callable(getattr(obj, m, None)) for m in marker_methods):
                discovered.add(obj)

    # Also traverse live __subclasses__() defined inside xxn_lite_loop.* (e.g. dynamic/local subclasses)
    queue = list(discovered)
    while queue:
        cls = queue.pop()
        for sub in cls.__subclasses__():
            if not (sub.__module__ == "xxn_lite_loop" or sub.__module__.startswith("xxn_lite_loop.")):
                continue
            if sub.__name__ in exclude or sub in discovered:
                continue
            if all(callable(getattr(sub, m, None)) for m in marker_methods):
                discovered.add(sub)
                queue.append(sub)
    return discovered


class TestCliSubcommandInventory(unittest.TestCase):
    """Inventory 1: `loop.build_parser()` subcommands <-> `guard.py` & `loop.main` dispatch."""

    # R5-S1: kept in build_parser() only so direct calls produce a clear rc=1 ValidationError.
    FORBIDDEN_SUBCOMMANDS: frozenset[str] = frozenset({"problem", "ask"})
    HELP_TOKENS: frozenset[str] = frozenset({"--help", "-h"})

    # Every parser subcommand mapped to `(minimal valid argv, patch target path)` for real `loop.main` dispatch verification.
    CLI_DISPATCH_CASES: dict[str, tuple[list[str], str]] = {
        "desktop": (["desktop", "capabilities", "--schema", "desktop.v1", "--json"], "xxn_lite_loop.desktop_catalog.cmd_desktop"),
        "new": (["new", "--repo", "o/r", "--title", "t", "--file", "f.md"], "xxn_lite_loop.commands_partner.cmd_new"),
        "record": (["record", "plan", "--issue", "o/r#1"], "xxn_lite_loop.commands_partner.cmd_record"),
        "receipt": (["receipt", "--brief", "o/r#1:brief:1#1", "--file", "f.md"], "xxn_lite_loop.receipt.cmd_receipt"),
        "ruling": (["ruling", "--brief", "o/r#1:brief:裁决:1#1#1", "--file", "f.md"], "xxn_lite_loop.commands_session.cmd_ruling"),
        "claim": (["claim", "--brief", "o/r#1:brief:3.1#1"], "xxn_lite_loop.commands_claim.cmd_claim"),
        "problem": (["problem"], "xxn_lite_loop.commands_session.cmd_forbidden_session_cmd"),
        "ask": (["ask"], "xxn_lite_loop.commands_session.cmd_forbidden_session_cmd"),
        "stop": (["stop", "--action", "stop:o/r#1:1#1"], "xxn_lite_loop.commands_session.cmd_stop"),
        "patrol": (["patrol"], "xxn_lite_loop.patrol.cmd_patrol"),
        "reask": (["reask", "--ask", "o/r#1:ask:入口:1:p1:r1"], "xxn_lite_loop.commands_partner.cmd_reask"),
        "ask-downgrade": (["ask-downgrade", "--issue", "o/r#1", "--to", "直行"], "xxn_lite_loop.commands_partner.cmd_ask_downgrade"),
        "void": (["void", "--issue", "o/r#1", "--comment", "1", "--reason", "r"], "xxn_lite_loop.commands_partner.cmd_void"),
        "brief": (["brief", "--issue", "o/r#1"], "xxn_lite_loop.commands_session.cmd_brief"),
        "design": (["design", "--issue", "o/r#1", "--file", "f.md"], "xxn_lite_loop.commands_partner.cmd_design"),
        "merge": (["merge", "--action", "merge:o/r#1:3.1#1"], "xxn_lite_loop.commands_merge.cmd_merge"),
        "pr": (["pr", "create", "--brief", "o/r#1:brief:3.1#1", "--title", "t"], "xxn_lite_loop.commands_pr.cmd_pr"),
        "close": (["close", "--issue", "o/r#1"], "xxn_lite_loop.commands_session.cmd_close"),
        "sync": (["sync"], "xxn_lite_loop.commands_partner.cmd_sync"),
        "status": (["status", "--json"], "xxn_lite_loop.commands_partner.cmd_status"),
        "next": (["next", "--json"], "xxn_lite_loop.commands_partner.cmd_next"),
        "guard": (["guard", "--", "git status"], "xxn_lite_loop.guard.cmd_guard"),
        "where": (["where", "--issue", "o/r#1"], "xxn_lite_loop.tooling.cmd_where"),
        "reconcile": (["reconcile"], "xxn_lite_loop.reconcile.cmd_reconcile"),
        "doctor": (["doctor"], "xxn_lite_loop.doctor.cmd_doctor"),
        "config": (["config", "show", "--json"], "xxn_lite_loop.config_layers.cmd_config"),
        "init": (["init", "--env-only", "--dry-run", "--json"], "xxn_lite_loop.init_wizard.cmd_init"),
        "follow": (["follow", "cursor", "--issue", "o/r#1", "--json"], "xxn_lite_loop.follow.cmd_follow"),
        "design-check": (["design-check", "--file", "f.md"], "xxn_lite_loop.commands_template.cmd_design_check"),
        "design-convert": (["design-convert", "--file", "f.md", "--source-link", "https://example.com"], "xxn_lite_loop.commands_template.cmd_design_convert"),
        "design-split": (["design-split", "--file", "f.md", "--max-chars", "1000", "--detail-link", "https://example.com"], "xxn_lite_loop.commands_template.cmd_design_split"),
        "template": (["template", "design"], "xxn_lite_loop.commands_template.cmd_template"),
        "help": (["help", "--json"], "xxn_lite_loop.loop_help.cmd_help"),
        "retro": (["retro", "validate", "--file", "r.json"], "xxn_lite_loop.commands_retro.cmd_retro"),
    }

    def test_outbound_redact_help_inventory(self) -> None:
        parser = loop.build_parser()
        commands = next(action.choices for action in parser._actions if action.dest == "cmd")
        for name in ("config", "doctor"):
            with self.subTest(command=name):
                help_text = commands[name].format_help()
                for key in ("outbound_redact", "redact.yaml", "public_only", "internal", "repo_only"):
                    self.assertIn(key, help_text)

    def test_every_parser_subcommand_is_accounted_for_in_guard_matrix(self) -> None:
        parser_subcmds = _extract_parser_subcommands()
        self.assertGreaterEqual(len(parser_subcmds), 28, "parser subcommand extraction unexpectedly shrank")

        readonly_subcmds = set(guard._LOOP_READONLY_CMDS) - self.HELP_TOKENS
        stale_readonly = readonly_subcmds - parser_subcmds
        self.assertEqual(stale_readonly, set(), f"guard._LOOP_READONLY_CMDS contains unknown subcommands: {sorted(stale_readonly)}")

        write_allowed: set[str] = set()
        for subcmd in sorted(parser_subcmds - readonly_subcmds):
            if subcmd == "desktop":
                probe_tokens = ["desktop", "config-apply"]
            elif subcmd == "record":
                probe_tokens = ["record", "plan"]
            elif subcmd == "pr":
                probe_tokens = ["pr", "create"]
            elif subcmd == "claim":
                probe_tokens = ["claim", "--brief", "o/r#1:brief:3.1#1"]
            else:
                probe_tokens = [subcmd]
            ok_none, _, _ = guard._evaluate_loop_cli(probe_tokens, 0, None)
            self.assertFalse(ok_none, f"invalid role unexpectedly allowed to run `loop {subcmd}`")

            allowed_roles = [r for r in ALL_GUARD_ROLES if guard._evaluate_loop_cli(probe_tokens, 0, r)[0]]
            if allowed_roles:
                write_allowed.add(subcmd)

        self.assertEqual(readonly_subcmds & write_allowed, set())
        self.assertEqual(readonly_subcmds & self.FORBIDDEN_SUBCOMMANDS, set())
        self.assertEqual(write_allowed & self.FORBIDDEN_SUBCOMMANDS, set())
        covered = readonly_subcmds | write_allowed | self.FORBIDDEN_SUBCOMMANDS
        missing = parser_subcmds - covered
        extra = covered - parser_subcmds
        self.assertEqual(
            missing,
            set(),
            f"CLI subcommands missing from guard._LOOP_READONLY_CMDS / _evaluate_loop_cli: {sorted(missing)}",
        )
        self.assertEqual(extra, set(), f"stale CLI subcommands in guard whitelist: {sorted(extra)}")

    def test_forbidden_and_flagged_guard_special_cases(self) -> None:
        for forb in sorted(self.FORBIDDEN_SUBCOMMANDS):
            for role in ALL_GUARD_ROLES:
                ok, _, _ = guard._evaluate_loop_cli([forb], 0, role)
                self.assertFalse(ok, f"forbidden command `loop {forb}` must be denied for role={role}")

        for role in ALL_GUARD_ROLES:
            self.assertTrue(guard._evaluate_loop_cli(["follow", "cursor", "--issue", "o/r#1", "--json"], 0, role)[0])
            expected_cache_ok = role in {"跟进", "搭档"}
            self.assertEqual(
                guard._evaluate_loop_cli(["follow", "cursor", "--issue", "o/r#1", "--save-poll-cursor", "c1"], 0, role)[0],
                expected_cache_ok,
                f"follow --save-poll-cursor unexpected decision for role={role}",
            )

        for dcmd in ("design-convert", "design-split"):
            self.assertTrue(guard._evaluate_loop_cli([dcmd, "--file", "x.md"], 0, "跟进")[0])
            for flag in guard._DESIGN_WRITE_FLAGS:
                self.assertFalse(guard._evaluate_loop_cli([dcmd, flag, "out.md"], 0, "跟进")[0])

        self.assertTrue(guard._evaluate_loop_cli(["sync", "--cleanup-obsolete-prs"], 0, "调度")[0])
        self.assertFalse(guard._evaluate_loop_cli(["sync", "--cleanup-obsolete-prs"], 0, "搭档")[0])
        self.assertTrue(guard._evaluate_loop_cli(["sync", "--adopt-log", "--issue", "o/r#1"], 0, "搭档")[0])
        self.assertFalse(guard._evaluate_loop_cli(["sync", "--adopt-log", "--issue", "o/r#1"], 0, "调度")[0])
        self.assertFalse(
            guard._evaluate_loop_cli(
                ["sync", "--adopt-log", "--cleanup-obsolete-prs", "--issue", "o/r#1"], 0, "搭档"
            )[0]
        )
        for role in ALL_GUARD_ROLES:
            if role != "搭档":
                self.assertFalse(guard._evaluate_loop_cli(["sync", "--adopt-log", "--issue", "o/r#1"], 0, role)[0])

        self.assertTrue(guard._evaluate_loop_cli(["init", "--env-only", "--confirm"], 0, "搭档")[0])
        for role in ALL_GUARD_ROLES:
            if role != "搭档":
                self.assertFalse(guard._evaluate_loop_cli(["init", "--env-only", "--confirm"], 0, role)[0])

        for role in ALL_GUARD_ROLES:
            args = ["merge", "--to-test", "--issue", "o/r#1"]
            self.assertEqual(guard._evaluate_loop_cli(args, 0, role)[0], role in {"搭档", "调度"})
            for option in ("--mainline", "--action=x", "--update-branch", "--pr=1", "--merge-method=merge"):
                self.assertFalse(guard._evaluate_loop_cli([*args, option], 0, role)[0])

        # PR 3B: `loop merge --mainline` allowed for 搭档/调度, denied for 巡检/unit roles;
        # `loop merge --action` remains 调度-only; `--mainline` + `--action` mutually exclusive.
        for role in ALL_GUARD_ROLES:
            self.assertEqual(
                guard._evaluate_loop_cli(["merge", "--mainline", "--issue", "o/r#1"], 0, role)[0],
                role in {"搭档", "调度"},
                f"unexpected guard decision for merge --mainline role={role}",
            )
            self.assertEqual(
                guard._evaluate_loop_cli(["merge", "--action", "merge:o/r#1:3.1#1"], 0, role)[0],
                role == "调度",
                f"unexpected guard decision for merge --action role={role}",
            )
            self.assertFalse(
                guard._evaluate_loop_cli(["merge", "--mainline", "--action", "merge:o/r#1:3.1#1"], 0, role)[0],
                f"mutually exclusive merge --mainline --action must be denied for role={role}",
            )
            self.assertEqual(
                guard._evaluate_loop_cli(["merge", "--mainline", "--update-branch", "--issue", "o/r#1"], 0, role)[0],
                role in {"搭档", "调度"},
                f"unexpected guard decision for merge --mainline --update-branch role={role}",
            )
            self.assertFalse(
                guard._evaluate_loop_cli(["merge", "--update-branch", "--issue", "o/r#1"], 0, role)[0],
                f"merge --update-branch without --mainline must be denied for role={role}",
            )
            self.assertFalse(
                guard._evaluate_loop_cli(
                    ["merge", "--mainline", "--update-branch", "--action", "merge:o/r#1:3.1#1"], 0, role
                )[0],
                f"merge --mainline --update-branch --action must be denied for role={role}",
            )
            self.assertEqual(
                guard._evaluate_loop_cli(["close", "--issue", "o/r#1", "--result", "完成", "--reason", "ok", "--all-steps"], 0, role)[0],
                role in {"搭档", "调度"},
                f"unexpected guard decision for close --all-steps role={role}",
            )

    def test_claim_parser_dispatch_and_guard_full_matrix(self) -> None:
        parser = loop.build_parser()
        top_sub_action = next(
            a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict) and "claim" in a.choices
        )
        claim_parser = top_sub_action.choices["claim"]
        self.assertFalse(claim_parser.allow_abbrev, "`loop claim` parser must disable flag abbreviation")
        claim_opts = {opt for act in claim_parser._actions for opt in act.option_strings}
        self.assertNotIn(
            "--allow-main-checkout",
            claim_opts,
            "`loop claim` must NOT expose removed --allow-main-checkout (D1.4)",
        )
        self.assertTrue({"--brief", "--join", "--resume-claim", "--release", "--json"}.issubset(claim_opts))

        all_roles: tuple[str | None, ...] = (*ALL_GUARD_ROLES, None)
        unit_roles = {"阶段", "修复", "复盘", "裁决", "跟进"}
        global_prefixes: tuple[list[str], ...] = (
            [],
            ["--forge", "fake"],
            ["--store", "s.json", "--config", "c.json"],
        )
        for role in all_roles:
            for prefix in global_prefixes:
                for ro_cmd in (["claim"], ["claim", "-h"], ["claim", "--help"]):
                    ok, reason, _ = guard._evaluate_loop_cli([*prefix, *ro_cmd], 0, role)
                    self.assertTrue(ok, f"expected allow for role={role!r} cmd={prefix + ro_cmd}: {reason}")

                for rel_cmd in (
                    ["claim", "--release"],
                    ["claim", "--release", "--brief", "o/r#1:brief:3.1#1"],
                    ["claim", "--release", "--claim", "o/r#1:claim:3.1#1:1"],
                ):
                    ok_rel, reason_rel, _ = guard._evaluate_loop_cli([*prefix, *rel_cmd], 0, role)
                    self.assertEqual(
                        ok_rel,
                        role in {"搭档", "调度"},
                        f"unexpected guard decision for role={role!r} cmd={prefix + rel_cmd}: {reason_rel}",
                    )

                for claim_cmd in (
                    ["claim", "--brief", "o/r#1:brief:3.1#1"],
                    ["claim", "--brief", "o/r#1:brief:3.1#1", "--join", "claim:3.1#1:1"],
                    ["claim", "--resume-claim", "o/r#1:claim:3.1#1:1"],
                ):
                    ok_clm, reason_clm, _ = guard._evaluate_loop_cli([*prefix, *claim_cmd], 0, role)
                    self.assertEqual(
                        ok_clm,
                        role in unit_roles,
                        f"unexpected guard decision for role={role!r} cmd={prefix + claim_cmd}: {reason_clm}",
                    )

                for bad_cmd in (
                    ["claim", "--brief", "o/r#1:brief:3.1#1", "--allow-main-checkout"],
                    ["claim", "--release", "--resume-claim", "claim:3.1#1:1"],
                    ["claim", "--release", "--join", "claim:3.1#1:1"],
                    ["claim", "--json"],
                ):
                    ok_bad, _, _ = guard._evaluate_loop_cli([*prefix, *bad_cmd], 0, role)
                    self.assertFalse(ok_bad, f"forbidden claim combo {bad_cmd!r} must be denied for role={role!r}")

    def test_main_checkout_static_command_role_table_inventory(self) -> None:
        """PR-1.1c (D2.3): Lock static `(command + args) -> role` table across all CLI subcommands and record kinds."""
        parser_subcmds = _extract_parser_subcommands()
        readonly_subcmds = set(guard._LOOP_READONLY_CMDS) - self.HELP_TOKENS
        table_cmds = {cmd for cmd, _ in MAIN_CHECKOUT_COMMAND_ROLE_TABLE}

        # Every parser subcommand must be explicitly classified (zero unmapped subcommands)
        accounted = readonly_subcmds | MAIN_CHECKOUT_FORBIDDEN_COMMANDS | MAIN_CHECKOUT_UNIT_ONLY_COMMANDS | table_cmds
        self.assertEqual(
            parser_subcmds - accounted,
            set(),
            f"CLI subcommands missing from D2.3 static main-checkout role table/classification: {sorted(parser_subcmds - accounted)}",
        )
        self.assertEqual(
            accounted - parser_subcmds,
            set(),
            f"stale subcommands in D2.3 static main-checkout role table/classification: {sorted(accounted - parser_subcmds)}",
        )

        # Every value in the static table must be one of the 3 management roles
        self.assertEqual(set(MAIN_CHECKOUT_COMMAND_ROLE_TABLE.values()), {"搭档", "调度", "巡检"})

        # Exact D2.3 role assertions: 调度
        self.assertEqual(resolve_main_checkout_command_role("brief"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("stop"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("merge", variant="to-test"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("merge", to_test=True), "调度")
        self.assertIsNone(resolve_main_checkout_command_role("merge", to_test=True, mainline=True))
        self.assertEqual(resolve_main_checkout_command_role("merge"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("merge", action="merge:o/r#1:3.1#1"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("merge", mainline=True), "搭档")
        self.assertEqual(resolve_main_checkout_command_role("merge", mainline=True, update_branch=True), "搭档")
        self.assertIsNone(resolve_main_checkout_command_role("merge", update_branch=True))
        self.assertIsNone(resolve_main_checkout_command_role("merge", action="merge:o/r#1:3.1#1", update_branch=True))
        self.assertIsNone(resolve_main_checkout_command_role("merge", action="merge:o/r#1:3.1#1", mainline=True))
        self.assertEqual(resolve_main_checkout_command_role("close", action="close:o/r#1:label_done"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("record", kind="ask"), "调度")
        self.assertEqual(resolve_main_checkout_command_role("record", kind="bell"), "调度")
        for act_kind in sorted(MAIN_CHECKOUT_RECORD_ACTION_KINDS):
            self.assertEqual(
                resolve_main_checkout_command_role("record", kind=act_kind, action="act:o/r#1"),
                "调度",
                f"record {act_kind} --action must map to 调度",
            )
        self.assertEqual(resolve_main_checkout_command_role("sync", cleanup_obsolete_prs=True), "调度")
        self.assertEqual(resolve_main_checkout_command_role("claim", release=True), "调度")

        # Exact D2.3 role assertions: 巡检
        self.assertEqual(resolve_main_checkout_command_role("patrol"), "巡检")
        self.assertEqual(resolve_main_checkout_command_role("record", kind="patrol"), "巡检")

        # Exact D2.3 role assertions: 搭档
        for partner_cmd in ("new", "design", "reask", "ask-downgrade", "void", "init"):
            self.assertEqual(resolve_main_checkout_command_role(partner_cmd), "搭档")
        self.assertEqual(resolve_main_checkout_command_role("close", result="暂停"), "搭档")
        self.assertEqual(resolve_main_checkout_command_role("sync"), "搭档")
        self.assertEqual(resolve_main_checkout_command_role("sync", adopt_log=True), "搭档")
        for partner_kind in ("intake", "plan", "run", "confirm", "follow", "problem"):
            self.assertEqual(resolve_main_checkout_command_role("record", kind=partner_kind), "搭档")
        for follow_act in ("send", "cursor", "poll", "fetch-media"):
            self.assertEqual(resolve_main_checkout_command_role("follow", variant=follow_act), "搭档")
        for retro_act in ("redact", "apply", "notes"):
            self.assertEqual(resolve_main_checkout_command_role("retro", variant=retro_act), "搭档")

        # Every schema record kind must be cleanly partitioned between `record <kind>` in table vs dedicated/unit kinds
        table_record_kinds = {
            var for cmd, var in MAIN_CHECKOUT_COMMAND_ROLE_TABLE if cmd == "record" and var not in {None, "action"}
        }
        non_table_record_kinds = set(schema.KIND_SCHEMAS.keys()) - table_record_kinds
        self.assertEqual(
            non_table_record_kinds,
            {"brief", "claim", "close", "design", "ledger", "merge", "receipt", "review", "ruling", "stopped", "void"},
        )
        for bad_kind in sorted(non_table_record_kinds):
            self.assertIsNone(
                resolve_main_checkout_command_role("record", kind=bad_kind),
                f"non-management kind={bad_kind!r} must NOT be in static record table",
            )
            self.assertIsNone(
                resolve_main_checkout_command_role("record", kind=bad_kind, action="act:o/r#1"),
                f"non-action kind={bad_kind!r} with --action must be rejected",
            )

        # Table-outside, unit-only, forbidden, and conflicting flag combinations MUST all be rejected (None)
        rejected_cases = [
            ("receipt", {}),
            ("ruling", {}),
            ("pr", {}),
            ("pr", {"variant": "create"}),
            ("claim", {}),
            ("claim", {"release": True, "join": "claim:3.1#1:1"}),
            ("claim", {"release": True, "resume_claim": "claim:3.1#1:1"}),
            ("ask", {}),
            ("problem", {}),
            ("close", {}),
            ("close", {"action": "a", "result": "暂停"}),
            ("sync", {"cleanup_obsolete_prs": True, "adopt_log": True}),
            ("record", {}),
            ("record", {"kind": "plan", "action": "act:o/r#1"}),
            ("record", {"kind": "patrol", "action": "act:o/r#1"}),
            ("record", {"kind": "confirm", "claim": "o/r#1:claim:2#1:1"}),
            ("follow", {}),
            ("follow", {"variant": "unknown"}),
            ("retro", {}),
            ("retro", {"variant": "metrics"}),
            ("unknown-subcmd", {}),
        ]
        for cmd_name, kwargs in rejected_cases:
            self.assertIsNone(
                resolve_main_checkout_command_role(cmd_name, **kwargs),
                f"unlisted/conflicting combo ({cmd_name!r}, {kwargs!r}) must be rejected under D2.3",
            )

    def test_retro_five_subactions_parser_dispatch_and_guard_full_matrix(self) -> None:
        parser = loop.build_parser()
        self.assertFalse(parser.allow_abbrev, "top-level loop parser must disable flag abbreviation")
        top_sub_action = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict) and "retro" in a.choices)
        retro_parser = top_sub_action.choices["retro"]
        self.assertFalse(retro_parser.allow_abbrev, "`loop retro` parser must disable flag abbreviation")
        retro_sub_action = next(a for a in retro_parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        expected_actions = {"metrics", "validate", "redact", "apply", "notes"}
        self.assertEqual(set(retro_sub_action.choices.keys()), expected_actions)
        self.assertEqual(guard._LOOP_PUBLIC_HELP_SUBACTIONS["retro"], expected_actions)
        for act_name, sub_p in retro_sub_action.choices.items():
            self.assertFalse(sub_p.allow_abbrev, f"`loop retro {act_name}` parser must disable flag abbreviation")

        # Dispatch parity: every retro subaction dispatches via loop.main -> commands_retro.cmd_retro -> dedicated handler
        retro_dispatch_cases = {
            "metrics": (["retro", "metrics", "--issue", "o/r#1", "--json"], "xxn_lite_loop.commands_retro.cmd_retro_metrics"),
            "validate": (["retro", "validate", "--file", "r.json", "--json"], "xxn_lite_loop.commands_retro.cmd_retro_validate"),
            "redact": (["retro", "redact", "--file", "d.md", "--check", "--json"], "xxn_lite_loop.commands_retro.cmd_retro_redact"),
            "apply": (["retro", "apply", "--plan", "p.json", "--approval", "a.json", "--dry-run"], "xxn_lite_loop.commands_retro.cmd_retro_apply"),
            "notes": (["retro", "notes", "--json"], "xxn_lite_loop.commands_retro.cmd_retro_notes"),
        }
        self.assertEqual(set(retro_dispatch_cases.keys()), expected_actions)
        for idx, (act_name, (argv, target)) in enumerate(sorted(retro_dispatch_cases.items()), start=200):
            with self.subTest(retro_action=act_name):
                with mock.patch(target, return_value=idx) as patched:
                    rc = loop.main(argv)
                self.assertEqual(rc, idx)
                patched.assert_called_once()

        # Guard matrix across all 8 roles + None (in-loop-home invalid role)
        all_roles: tuple[str | None, ...] = (*ALL_GUARD_ROLES, None)
        global_prefixes: tuple[list[str], ...] = (
            [],
            ["--forge", "fake"],
            ["--forge=fake"],
            ["--host-sessions", "hs.json"],
            ["--host-terminate-cmd", "echo ok"],
            ["--store", "s.json", "--config", "c.json"],
        )
        for role in all_roles:
            for prefix in global_prefixes:
                # Read-only retro subactions: allowed for every role + None
                for ro_cmd in (
                    ["retro"],
                    ["retro", "--help"],
                    ["retro", "-h"],
                    ["retro", "metrics", "--issue", "o/r#1"],
                    ["retro", "validate", "--file", "r.json"],
                    ["retro", "redact", "--file", "d.md", "--check"],
                    ["retro", "notes"],
                    ["retro", "notes", "--help"],
                    ["retro", "notes", "--issue", "o/r#1", "--json"],
                    ["retro", "notes", "--dimension", "流程"],
                    ["retro", "metrics", "--all-ended", "--since-watermark"],
                    ["retro", "metrics", "--all-ended", "--since-issue", "o/r#1"],
                ):
                    ok, reason, _ = guard._evaluate_loop_cli([*prefix, *ro_cmd], 0, role)
                    self.assertTrue(ok, f"expected allow for role={role!r} cmd={prefix + ro_cmd}: {reason}")

                # `retro redact --out` / `--out=`: ONLY 复盘 & 搭档
                for out_cmd in (
                    ["retro", "redact", "--file", "d.md", "--out", "draft.md"],
                    ["retro", "redact", "--file", "d.md", "--out=draft.md"],
                ):
                    ok, reason, _ = guard._evaluate_loop_cli([*prefix, *out_cmd], 0, role)
                    self.assertEqual(
                        ok,
                        role in {"复盘", "搭档"},
                        f"unexpected guard decision for role={role!r} cmd={prefix + out_cmd}: {reason}",
                    )

                # `retro apply` & `retro notes --apply`: ONLY 搭档
                ok_app, reason_app, _ = guard._evaluate_loop_cli(
                    [*prefix, "retro", "apply", "--plan", "p.json", "--approval", "a.json"], 0, role
                )
                self.assertEqual(
                    ok_app,
                    role == "搭档",
                    f"unexpected guard decision for role={role!r} retro apply (prefix={prefix}): {reason_app}",
                )
                for notes_write_cmd in (
                    ["retro", "notes", "--apply"],
                    ["retro", "notes", "--resolve-id", "n-1234567890", "--apply", "--json"],
                    ["retro", "notes", "--add", "摩擦记录"],
                    ["retro", "notes", "--set-watermark", "o/r#2"],
                    ["retro", "notes", "--pending-issue=o/r#1"],
                    ["retro", "notes", "--add=摩擦记录", "--issue", "o/r#1", "--json"],
                ):
                    ok_na, reason_na, _ = guard._evaluate_loop_cli([*prefix, *notes_write_cmd], 0, role)
                    self.assertEqual(
                        ok_na,
                        role == "搭档",
                        f"unexpected guard decision for role={role!r} cmd={prefix + notes_write_cmd}: {reason_na}",
                    )

                # Unknown or abbreviated retro subactions: fail-closed for ALL roles + None
                for bad_sub in ("unknown", "app", "note", "--out"):
                    ok_bad, _, _ = guard._evaluate_loop_cli([*prefix, "retro", bad_sub], 0, role)
                    self.assertFalse(ok_bad, f"unknown retro subcommand {bad_sub!r} must be denied for role={role!r}")

    def test_template_names_match_parser_and_guard_help(self) -> None:
        parser = loop.build_parser()
        commands = next(a.choices for a in parser._actions if isinstance(a.choices, dict))
        names = next(a.choices for a in commands["template"]._actions if a.dest == "name")
        self.assertEqual(set(names), set(messages.TEMPLATE_NAMES))
        self.assertEqual(guard._LOOP_PUBLIC_HELP_SUBACTIONS["template"], set(names))

    def test_follow_five_subactions_parser_dispatch_and_guard_full_matrix(self) -> None:
        parser = loop.build_parser()
        top_sub_action = next(
            a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict) and "follow" in a.choices
        )
        follow_parser = top_sub_action.choices["follow"]
        self.assertFalse(follow_parser.allow_abbrev, "`loop follow` parser must disable flag abbreviation")
        follow_sub_action = next(a for a in follow_parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        expected_actions = {"cursor", "check-reply", "send", "poll", "fetch-media"}
        self.assertEqual(set(follow_sub_action.choices.keys()), expected_actions)
        for act_name, sub_p in follow_sub_action.choices.items():
            self.assertFalse(sub_p.allow_abbrev, f"`loop follow {act_name}` parser must disable flag abbreviation")

        # `fetch-media` must never expose `--output` / `--out` / `-o`
        fetch_media_opts = {opt for act in follow_sub_action.choices["fetch-media"]._actions for opt in act.option_strings}
        self.assertEqual(
            fetch_media_opts & {"--output", "--out", "-o"},
            set(),
            f"`loop follow fetch-media` must never expose output path flags: {sorted(fetch_media_opts)}",
        )

        # Dispatch parity: every follow subaction dispatches through loop.main -> follow.cmd_follow -> dedicated handler
        dummy_forge = SimpleNamespace(refresh=lambda: None, get_issue=lambda ref: {"ref": ref, "title": "t"})
        dummy_runtime = SimpleNamespace(config={"owner": "u"}, forge=dummy_forge, host_store=object(), write_log=object())
        follow_dispatch_cases = {
            "check-reply": (
                ["follow", "check-reply", "--issue", "o/r#1", "--file", "r.md", "--json"],
                "xxn_lite_loop.follow.handle_follow_check_reply",
            ),
            "send": (
                [
                    "follow", "send", "--issue", "o/r#1", "--group", "G1", "--file", "r.md",
                    "--scenario", "normal", "--expected-sha256", "a" * 64,
                ],
                "xxn_lite_loop.follow.cmd_follow_send",
            ),
            "poll": (
                ["follow", "poll", "--issue", "o/r#1", "--json"],
                "xxn_lite_loop.follow.cmd_follow_poll",
            ),
            "fetch-media": (
                ["follow", "fetch-media", "--issue", "o/r#1", "--message-id", "om_1", "--file-key", "img_1", "--json"],
                "xxn_lite_loop.follow.cmd_follow_fetch_media",
            ),
        }
        for idx, (act_name, (argv, target)) in enumerate(sorted(follow_dispatch_cases.items()), start=210):
            with self.subTest(follow_action=act_name):
                with (
                    mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", return_value=dummy_runtime),
                    mock.patch(target, return_value=idx) as patched,
                ):
                    rc = loop.main(argv)
                self.assertEqual(rc, idx)
                patched.assert_called_once()

        all_roles: tuple[str | None, ...] = (*ALL_GUARD_ROLES, None)
        global_prefixes: tuple[list[str], ...] = (
            [],
            ["--forge", "fake"],
            ["--forge=fake"],
            ["--store", "s.json", "--config", "c.json"],
        )
        for role in all_roles:
            for prefix in global_prefixes:
                for ro_cmd in (
                    ["follow"],
                    ["follow", "-h"],
                    ["follow", "--help"],
                    ["follow", "cursor", "--issue", "o/r#1", "--json"],
                    ["follow", "check-reply", "--issue", "o/r#1", "--file", "r.md", "--json"],
                    ["follow", "check-reply", "--issue", "o/r#1", "--group", "G1", "--file", "r.md", "--scenario", "tech-sync", "--markdown", "--json"],
                    ["follow", "poll", "--issue", "o/r#1", "--quiet-if-empty", "--json"],
                ):
                    ok, reason, _ = guard._evaluate_loop_cli([*prefix, *ro_cmd], 0, role)
                    self.assertTrue(ok, f"expected allow for role={role!r} cmd={prefix + ro_cmd}: {reason}")

                for cache_cmd in (
                    ["follow", "cursor", "--issue", "o/r#1", "--save-poll-cursor", "c1"],
                    ["follow", "cursor", "--issue", "o/r#1", "--save-poll-cursor=c1"],
                    ["follow", "poll", "--issue", "o/r#1", "--save-empty-cursor"],
                    ["follow", "poll", "--issue", "o/r#1", "--save-empty-cursor", "--quiet-if-empty"],
                ):
                    ok_c, reason_c, _ = guard._evaluate_loop_cli([*prefix, *cache_cmd], 0, role)
                    self.assertEqual(
                        ok_c,
                        role in {"跟进", "搭档"},
                        f"unexpected guard decision for role={role!r} cmd={prefix + cache_cmd}: {reason_c}",
                    )

                ok_send, reason_send, _ = guard._evaluate_loop_cli(
                    [
                        *prefix,
                        "follow",
                        "send",
                        "--issue",
                        "o/r#1",
                        "--group",
                        "G1",
                        "--file",
                        "r.md",
                        "--scenario",
                        "normal",
                        "--expected-sha256",
                        "a" * 64,
                    ],
                    0,
                    role,
                )
                self.assertEqual(
                    ok_send,
                    role in {"跟进", "搭档"},
                    f"unexpected guard decision for role={role!r} follow send (prefix={prefix}): {reason_send}",
                )

                ok_media, reason_media, _ = guard._evaluate_loop_cli(
                    [
                        *prefix,
                        "follow",
                        "fetch-media",
                        "--issue",
                        "o/r#1",
                        "--message-id",
                        "om_1",
                        "--file-key",
                        "img_1",
                        "--json",
                    ],
                    0,
                    role,
                )
                self.assertEqual(
                    ok_media,
                    role in {"跟进", "搭档"},
                    f"unexpected guard decision for role={role!r} follow fetch-media (prefix={prefix}): {reason_media}",
                )

                for bad_sub in ("unknown", "snd", "pol", "fetch", "--save-poll-cursor"):
                    ok_bad, _, _ = guard._evaluate_loop_cli([*prefix, "follow", bad_sub], 0, role)
                    self.assertFalse(ok_bad, f"unknown follow subcommand {bad_sub!r} must be denied for role={role!r}")

    def test_pr_create_parser_dispatch_and_guard_full_matrix(self) -> None:
        parser = loop.build_parser()
        top_sub_action = next(
            a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict) and "pr" in a.choices
        )
        pr_parser = top_sub_action.choices["pr"]
        self.assertFalse(pr_parser.allow_abbrev, "`loop pr` parser must disable flag abbreviation")
        pr_sub_action = next(a for a in pr_parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        self.assertEqual(set(pr_sub_action.choices.keys()), {"create"})
        create_parser = pr_sub_action.choices["create"]
        self.assertFalse(create_parser.allow_abbrev, "`loop pr create` parser must disable flag abbreviation")

        # C4: `--repo`, `--head`, `--base`, `--draft` must NOT be exposed
        create_opts = {opt for act in create_parser._actions for opt in act.option_strings}
        self.assertEqual(
            create_opts & {"--repo", "--head", "--base", "--draft"},
            set(),
            f"`loop pr create` must not expose forbidden override/draft flags: {sorted(create_opts)}",
        )
        self.assertTrue({"--brief", "--title", "--body", "--body-file", "--json"}.issubset(create_opts))

        # Dispatch parity through loop.main -> commands_pr.cmd_pr -> cmd_pr_create
        dummy_runtime = SimpleNamespace(config={"owner": "u"}, forge=object(), host_store=object(), write_log=object())
        with (
            mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", return_value=dummy_runtime),
            mock.patch("xxn_lite_loop.commands_pr.cmd_pr_create", return_value=233) as patched,
        ):
            rc = loop.main(["pr", "create", "--brief", "o/r#1:brief:3.1#1", "--title", "Deliver 3.1"])
        self.assertEqual(rc, 233)
        patched.assert_called_once()

        all_roles: tuple[str | None, ...] = (*ALL_GUARD_ROLES, None)
        global_prefixes: tuple[list[str], ...] = (
            [],
            ["--forge", "fake"],
            ["--forge=fake"],
            ["--store", "s.json", "--config", "c.json"],
        )
        for role in all_roles:
            for prefix in global_prefixes:
                # Read-only help probes allowed for every role + None
                for ro_cmd in (["pr"], ["pr", "-h"], ["pr", "--help"], ["pr", "create", "--help"]):
                    ok, reason, _ = guard._evaluate_loop_cli([*prefix, *ro_cmd], 0, role)
                    self.assertTrue(ok, f"expected allow for role={role!r} cmd={prefix + ro_cmd}: {reason}")

                # Unknown subactions fail-closed for every role + None
                for bad_sub in ("merge", "close", "edit", "cr", "--title"):
                    ok_bad, _, _ = guard._evaluate_loop_cli([*prefix, "pr", bad_sub], 0, role)
                    self.assertFalse(ok_bad, f"unknown pr subcommand {bad_sub!r} must be denied for role={role!r}")

        # Role + unit_id matrix across direct loop, lightweight wrappers, and python -m xxn_lite_loop entrypoints
        entry_cmds = (
            "loop pr create --brief o/r#1:brief:3.1#1 --title t",
            "rtk loop pr create --brief o/r#1:brief:3.1#1 --title t",
            "uv run loop pr create --brief o/r#1:brief:3.1#1 --title t",
            "python3 -m xxn_lite_loop pr create --brief o/r#1:brief:3.1#1 --title t",
            "python -m xxn_lite_loop.loop pr create --brief o/r#1:brief:3.1#1 --title t",
        )
        cases = (
            ("阶段", "3.1", True),
            ("阶段", "3.12", True),
            ("修复", "3.修-B1", True),
            ("修复", None, True),
            ("阶段", None, False),
            ("阶段", "1", False),
            ("阶段", "2", False),
            ("阶段", "3", False),
            ("阶段", "4", False),
            ("阶段", "5", False),
            ("搭档", None, False),
            ("调度", None, False),
            ("巡检", None, False),
            ("裁决", "裁决:3.1#1", False),
            ("跟进", "跟进", False),
            ("复盘", "6", False),
            (None, None, False),
        )
        for role, uid, expected in cases:
            for cmd_text in entry_cmds:
                with self.subTest(role=role, unit_id=uid, cmd=cmd_text):
                    ok, reason, _ = guard.evaluate_guard_command(cmd_text, role, unit_id=uid, shell="posix")
                    self.assertEqual(ok, expected, f"unexpected guard result for role={role!r} unit={uid!r} cmd={cmd_text!r}: {reason}")

    def test_every_parser_subcommand_dispatches_to_its_own_handler(self) -> None:
        parser_subcmds = _extract_parser_subcommands()
        self.assertEqual(
            set(self.CLI_DISPATCH_CASES),
            parser_subcmds,
            f"CLI_DISPATCH_CASES drifted vs build_parser(): "
            f"missing={sorted(parser_subcmds - set(self.CLI_DISPATCH_CASES))}, "
            f"extra={sorted(set(self.CLI_DISPATCH_CASES) - parser_subcmds)}",
        )

        dummy_runtime = SimpleNamespace(config={"owner": "u"}, forge=object(), host_store=object(), write_log=object())
        # Patch every handler + build_cli_runtime simultaneously so falling through to the wrong handler fails loudly.
        unique_targets = sorted({target for _, target in self.CLI_DISPATCH_CASES.values()})
        for idx, subcmd in enumerate(sorted(parser_subcmds), start=100):
            argv, expected_target = self.CLI_DISPATCH_CASES[subcmd]
            with self.subTest(subcmd=subcmd):
                mocks: dict[str, mock.MagicMock] = {}
                with contextlib.ExitStack() as stack:
                    for target in unique_targets:
                        m = mock.MagicMock(return_value=idx if target == expected_target else 999)
                        mocks[target] = m
                        stack.enter_context(mock.patch(target, m))
                    stack.enter_context(
                        mock.patch("xxn_lite_loop.forge_factory.build_cli_runtime", return_value=dummy_runtime)
                    )
                    rc = loop.main(argv)
                self.assertEqual(rc, idx, f"`loop {subcmd}` did not dispatch to {expected_target} (got rc={rc})")
                self.assertEqual(
                    mocks[expected_target].call_count,
                    1,
                    f"`loop {subcmd}` expected {expected_target} called once",
                )
                for other_target, other_mock in mocks.items():
                    if other_target != expected_target:
                        self.assertEqual(
                            other_mock.call_count,
                            0,
                            f"`loop {subcmd}` unexpectedly invoked {other_target}",
                        )


class TestEngineActionPrefixInventory(unittest.TestCase):
    """Inventory 2: `engine/` + `commands_session.py` action prefixes <-> `action_recheck.py` & `status.py`."""

    RECHECK_STATE_IDEMPOTENT_PREFIXES: frozenset[str] = frozenset(
        {"merge", "close", "close-step", "follow-stop-rec"}
    )

    MAINLINE_BELL_BLOCKER_MAP: dict[str, str] = {
        "design-missing": "design_missing",
        "placeholder-3": "placeholder_3",
        "plan-incomplete": "plan_incomplete",
    }

    PREFIX_TO_DEDICATED_BLOCKER_KIND: dict[str, str] = {
        "corrupt": "corrupted_record",
        "external-close": "external_close",
        "host-contradict": "host_contradiction",
        "reconcile-mismatch": "reconcile_mismatch",
        "merge-evidence": "merge_evidence",
        "stop-fail": "stop_fail",
        "no-plan": "missing_plan",
        "unrecognized": "unrecognized_state",
    }

    NON_BLOCKER_ACTION_EXEMPTIONS: dict[str, str] = {
        "open": "normal workflow action: open session brief",
        "ask": "normal workflow action: user confirmation ask (tracked in waiting/asks, not blockers)",
        "auto-confirm": "normal workflow action: preference auto-confirm",
        "merge": "normal workflow action: merge PR into base branch",
        "stop": "normal workflow action: stop session",
        "close": "normal workflow action: write close record",
        "close-step": "normal workflow action: close-out label/state transition",
        "follow-stop-rec": "normal workflow action: record follow stop",
        "multi-assignee": "advisory partner bell: multiple assignees does not block evaluation",
        "patrol-warn": "advisory partner bell: patrol finding notification",
        "ruling-lost": "advisory partner bell: historical ruling missing recovery prompt",
    }

    def test_all_emitted_action_prefixes_covered_by_action_recheck(self) -> None:
        emitted, unresolved = _extract_emitted_action_prefixes()
        self.assertEqual(unresolved, [], f"unresolvable dynamic action key(s) found: {unresolved}")
        self.assertGreaterEqual(len(emitted), 22, "action prefix extraction unexpectedly shrank")

        key_mapped: set[str] = set()
        for pref in sorted(emitted):
            if action_recheck._expected_record_key_for_action(f"{pref}:org/repo#1:payload") is not None:
                key_mapped.add(pref)

        self.assertEqual(
            action_recheck._expected_record_key_for_action("host-unavailable:org/repo#1"),
            "bell:host-unavailable:org/repo#1",
        )

        recheck_tree = _parse_module("action_recheck.py")
        recheck_fn = _find_func(recheck_tree, "_recheck_action")
        recheck_env = _collect_local_bindings(recheck_fn)
        special_in_code: set[str] = set()
        for node in ast.walk(recheck_fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "action_key"
                and node.func.attr == "startswith"
                and node.args
            ):
                found_sp, ok_sp = _extract_colon_prefixes(node.args[0], recheck_env)
                self.assertTrue(ok_sp and found_sp, f"unresolvable action_key.startswith in _recheck_action:{node.lineno}")
                special_in_code.update(found_sp)

        self.assertEqual(
            special_in_code,
            self.RECHECK_STATE_IDEMPOTENT_PREFIXES,
            f"_recheck_action special-case prefixes drifted: code={sorted(special_in_code)}",
        )

        self.assertEqual(key_mapped & special_in_code, set())
        missing = emitted - (key_mapped | special_in_code)
        self.assertEqual(
            missing,
            set(),
            f"action prefixes emitted in engine/commands_session missing from action_recheck.py: {sorted(missing)}",
        )

        expected_fn = _find_func(recheck_tree, "_expected_record_key_for_action")
        recheck_literals = _extract_compared_str_literals(expected_fn, var_names={"prefix"})
        stale = (recheck_literals | special_in_code) - emitted - {"host-unavailable"}
        self.assertEqual(
            stale,
            set(),
            f"stale action prefixes in action_recheck.py no longer emitted anywhere: {sorted(stale)}",
        )

    def test_all_emitted_action_prefixes_accounted_for_in_status_blockers(self) -> None:
        emitted, unresolved = _extract_emitted_action_prefixes()
        self.assertEqual(unresolved, [], f"unresolvable dynamic action key(s) found: {unresolved}")

        status_tree = _parse_module("engine/status.py")
        collect_fn = _find_func(status_tree, "_collect_blockers")

        mainline_bell_prefixes: set[str] = set()
        status_blocker_kinds: set[str] = set()
        for node in ast.walk(collect_fn):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_MAINLINE_BELL_BLOCKERS":
                if isinstance(node.value, ast.Tuple):
                    for tup in node.value.elts:
                        if isinstance(tup, ast.Tuple) and len(tup.elts) >= 2:
                            p_elt, k_elt = tup.elts[0], tup.elts[1]
                            if isinstance(p_elt, ast.Constant) and isinstance(p_elt.value, str):
                                mainline_bell_prefixes.add(p_elt.value.rstrip(":"))
                            if isinstance(k_elt, ast.Constant) and isinstance(k_elt.value, str):
                                status_blocker_kinds.add(k_elt.value)
            elif isinstance(node, ast.Dict):
                for k_node, v_node in zip(node.keys, node.values):
                    if (
                        isinstance(k_node, ast.Constant)
                        and k_node.value == "kind"
                        and isinstance(v_node, ast.Constant)
                        and isinstance(v_node.value, str)
                    ):
                        status_blocker_kinds.add(v_node.value)

        self.assertEqual(mainline_bell_prefixes, set(self.MAINLINE_BELL_BLOCKER_MAP))

        for pref, bkind in self.PREFIX_TO_DEDICATED_BLOCKER_KIND.items():
            self.assertIn(
                bkind,
                status_blocker_kinds,
                f"status.py missing blocker kind {bkind!r} mapped for action prefix {pref!r}",
            )

        dedicated = set(self.PREFIX_TO_DEDICATED_BLOCKER_KIND)
        exempted = set(self.NON_BLOCKER_ACTION_EXEMPTIONS)
        self.assertEqual(mainline_bell_prefixes & dedicated, set())
        self.assertEqual(mainline_bell_prefixes & exempted, set())
        self.assertEqual(dedicated & exempted, set())

        accounted = mainline_bell_prefixes | dedicated | exempted
        missing = emitted - accounted
        stale = accounted - emitted
        self.assertEqual(
            missing,
            set(),
            f"new action prefixes missing status.py blocker mapping or explicit exemption: {sorted(missing)}",
        )
        self.assertEqual(
            stale,
            set(),
            f"stale action prefixes in status.py accounting map: {sorted(stale)}",
        )

        # Behavioral check: `_collect_blockers` must actually emit each mainline bell & unrecognized blocker at runtime.
        base_folded = FoldedIssue(
            ref="o/r#1",
            issue={"repo": "o/r", "number": 1, "ref": "o/r#1", "state": "open", "labels": ["loop"], "comments": []},
            owner="u",
        )
        base_folded.plan = {"kind": "plan", "key": "plan:v1", "version": 1, "stages": [], "gates": {}}
        for prefix, expected_kind in self.MAINLINE_BELL_BLOCKER_MAP.items():
            with self.subTest(blocker_prefix=prefix):
                from_action = engine_status._collect_blockers(
                    base_folded,
                    "在跑",
                    [{"type": "记门铃并敲门铃", "key": f"{prefix}:o/r#1:x", "message": "m"}],
                    [],
                    {},
                )
                self.assertIn(
                    expected_kind,
                    {b["kind"] for b in from_action},
                    f"_collect_blockers failed to emit {expected_kind!r} from action `{prefix}:...`",
                )
                from_waiting = engine_status._collect_blockers(
                    base_folded,
                    "在跑",
                    [],
                    [{"on": "搭档", "ref": f"o/r#1:bell:{prefix}:o/r#1:x", "why": "w"}],
                    {},
                )
                self.assertIn(
                    expected_kind,
                    {b["kind"] for b in from_waiting},
                    f"_collect_blockers failed to emit {expected_kind!r} from waiting bell `{prefix}:...`",
                )

        unrec_blockers = engine_status._collect_blockers(
            base_folded,
            "在跑",
            [{"type": "记门铃并敲门铃", "key": "unrecognized:o/r#1:deadbeef", "message": "m"}],
            [],
            {},
        )
        self.assertIn("unrecognized_state", {b["kind"] for b in unrec_blockers})


class TestSchemaRecordKindInventory(unittest.TestCase):
    """Inventory 3: `schema.KIND_SCHEMAS` record kinds <-> labels, role auth, fold, render, record CLI."""

    RENDER_NO_CUSTOM_SUFFIX_KINDS: frozenset[str] = frozenset(
        {"intake", "design", "plan", "brief", "review", "follow"}
    )
    SEPARATE_RENDER_KINDS: frozenset[str] = frozenset({"ledger"})

    # Kinds handled in `_fold_ledger` Pass 1/2 before chronological Pass 3 in `_fold_clean_records`.
    FOLD_PREPASS_ONLY_KINDS: frozenset[str] = frozenset({"void", "ledger"})

    DEDICATED_OR_SYSTEM_RECORD_KINDS: dict[str, str] = {
        "brief": "dedicated `loop brief`",
        "claim": "dedicated `loop claim` (allow_claim_cmd=True)",
        "close": "dedicated `loop close`",
        "design": "dedicated `loop design` (or bundled in `loop receipt`)",
        "ledger": "system-derived via `loop sync`, forbidden for all callers",
        "merge": "dedicated `loop merge` (allow_merge_cmd=True)",
        "receipt": "dedicated `loop receipt`",
        "review": "bundled in `loop receipt`",
        "ruling": "dedicated `loop ruling`",
        "stopped": "dedicated `loop stop` (allow_stop_cmd=True)",
        "void": "dedicated `loop void`",
    }

    @staticmethod
    def _extract_pass3_dispatch_kinds(fold_tree: ast.Module) -> set[str]:
        """Extract `kind == ...` branches strictly from the Pass 3 `for idx, rec in enumerate(folded.records):` loop."""
        clean_fn = _find_func(fold_tree, "_fold_clean_records")
        pass3_loop: ast.For | None = None
        for stmt in clean_fn.body:
            if (
                isinstance(stmt, ast.For)
                and isinstance(stmt.iter, ast.Call)
                and isinstance(stmt.iter.func, ast.Name)
                and stmt.iter.func.id == "enumerate"
                and stmt.iter.args
                and isinstance(stmt.iter.args[0], ast.Attribute)
                and isinstance(stmt.iter.args[0].value, ast.Name)
                and stmt.iter.args[0].value.id == "folded"
                and stmt.iter.args[0].attr == "records"
            ):
                pass3_loop = stmt
                break
        if pass3_loop is None:
            raise AssertionError("Pass 3 loop `for idx, rec in enumerate(folded.records):` not found in _fold_clean_records")

        dispatched: set[str] = set()
        for stmt in pass3_loop.body:
            cur: ast.AST | None = stmt
            while isinstance(cur, ast.If):
                test = cur.test
                if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "kind":
                    for op, comp in zip(test.ops, test.comparators):
                        if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                            dispatched.add(comp.value)
                cur = cur.orelse[0] if (len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If)) else None
        return dispatched

    def test_kind_labels_enum_rules_and_role_authorization_parity(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        self.assertGreaterEqual(len(all_kinds), 19, "schema.KIND_SCHEMAS unexpectedly shrank")

        self.assertEqual(set(schema.KIND_LABELS.keys()), all_kinds)
        for k, label in schema.KIND_LABELS.items():
            self.assertTrue(isinstance(label, str) and label.strip(), f"KIND_LABELS[{k!r}] must be non-empty")

        for kind_name, field_name in schema.ENUM_RULES:
            self.assertIn(kind_name, all_kinds, f"ENUM_RULES references unknown kind {kind_name!r}")
            allowed_fields = schema.KIND_SCHEMAS[kind_name]["required"] | schema.KIND_SCHEMAS[kind_name]["optional"]
            self.assertIn(field_name, allowed_fields, f"ENUM_RULES({kind_name}, {field_name}) not in KIND_SCHEMAS")

        self.assertIn("mainline_merge", schema.KIND_SCHEMAS["plan"]["optional"])
        self.assertIn("blocking_items", schema.KIND_SCHEMAS["review"]["optional"])

        validate_tree = _parse_module("record_validate.py")
        auth_fn = _find_func(validate_tree, "check_record_role_authorization")
        auth_kinds = _extract_compared_str_literals(auth_fn, var_names={"kind"})
        self.assertEqual(
            auth_kinds,
            all_kinds,
            f"check_record_role_authorization kind drift: missing={sorted(all_kinds - auth_kinds)}, extra={sorted(auth_kinds - all_kinds)}",
        )
        for k in sorted(all_kinds):
            err = schema.check_record_role_authorization({"kind": k, "by": "__invalid_role__"})
            if k == "ledger":
                self.assertIsNone(err)
            else:
                self.assertIsNotNone(err, f"kind={k!r} unexpectedly authorized invalid role")
                assert err is not None
                self.assertNotIn("未知记录类型", err, f"kind={k!r} fell into unknown-kind fallback")

    def test_engine_fold_pass12_and_pass3_cover_every_record_kind(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        fold_tree = _parse_module("engine/fold.py")

        # 1. Live and historical folds share Pass 1/2 for void and ledger records.
        fold_issue_fn = _find_func(fold_tree, "fold_issue")
        self.assertTrue(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                            and node.func.id == "_fold_ledger" for node in ast.walk(fold_issue_fn)))
        prepass = _find_func(fold_tree, "_fold_ledger")
        prepass_kinds = _extract_compared_str_literals(prepass, var_names={"kind"}, subscript_key="kind")
        self.assertTrue(
            self.FOLD_PREPASS_ONLY_KINDS.issubset(prepass_kinds),
            f"_fold_ledger Pass 1/2 missing prepass kinds: {sorted(self.FOLD_PREPASS_ONLY_KINDS - prepass_kinds)}",
        )

        # 2. Pass 3 (`_fold_clean_records` chronological loop) must explicitly dispatch every non-prepass kind
        pass3_kinds = self._extract_pass3_dispatch_kinds(fold_tree)
        expected_pass3 = all_kinds - self.FOLD_PREPASS_ONLY_KINDS
        self.assertEqual(
            pass3_kinds,
            expected_pass3,
            f"_fold_clean_records Pass 3 kind dispatch drift: missing={sorted(expected_pass3 - pass3_kinds)}, "
            f"extra={sorted(pass3_kinds - expected_pass3)}",
        )

        # 3. Runtime check: folding a valid brief + receipt attaches the receipt to unit_attempts["1"][1]
        brief_rec = {
            "v": 1, "kind": "brief", "key": "brief:1#1", "by": "调度", "stage": "1", "attempt": 1, "refs": [],
            "title": "s1", "session": "阶段", "done_when": [{"id": "C1", "check": "ok"}], "at": "2026-01-01T00:00:00Z",
        }
        receipt_rec = {
            "v": 1, "kind": "receipt", "key": "receipt:1#1", "by": "阶段", "stage": "1", "attempt": 1,
            "refs": ["brief:1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            "at": "2026-01-01T00:01:00Z",
        }
        issue_obj = {
            "repo": "o/r",
            "number": 1,
            "ref": "o/r#1",
            "state": "open",
            "labels": ["loop"],
            "comments": [
                {"id": 1, "author": "u", "url": "https://ex/1", "body": schema.render_record_comment("t", brief_rec, "b")},
                {"id": 2, "author": "u", "url": "https://ex/2", "body": schema.render_record_comment("t", receipt_rec, "r")},
            ],
        }
        folded = engine_fold.fold_issue(issue_obj, "u")
        self.assertEqual(folded.corrupted, [])
        att = (folded.unit_attempts.get("1") or {}).get(1)
        self.assertIsNotNone(att)
        assert att is not None
        self.assertIsNotNone(att.receipt, "Pass 3 fold failed to bind receipt onto unit_attempts['1'][1]")

    def test_render_record_comment_coverage_and_runtime_rendering(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        schema_core_tree = _parse_module("schema_core.py")
        render_fn = _find_func(schema_core_tree, "render_record_comment")
        custom_suffix_kinds = _extract_compared_str_literals(render_fn, var_names={"kind"})

        self.assertEqual(custom_suffix_kinds & self.RENDER_NO_CUSTOM_SUFFIX_KINDS, set())
        self.assertEqual(custom_suffix_kinds & self.SEPARATE_RENDER_KINDS, set())
        self.assertEqual(self.RENDER_NO_CUSTOM_SUFFIX_KINDS & self.SEPARATE_RENDER_KINDS, set())
        accounted = custom_suffix_kinds | self.RENDER_NO_CUSTOM_SUFFIX_KINDS | self.SEPARATE_RENDER_KINDS
        self.assertEqual(
            accounted,
            all_kinds,
            f"render_record_comment kind drift: missing={sorted(all_kinds - accounted)}, extra={sorted(accounted - all_kinds)}",
        )

        sample_fields: dict[str, dict[str, Any]] = {
            "intake": {"owner": "u", "source": "用户", "repos": ["o/r"], "brought": {}},
            "design": {"version": 1, "hash": "abc", "origin": "需求", "missing": []},
            "plan": {"version": 1, "stages": [], "gates": {}},
            "run": {"state": "on"},
            "brief": {"stage": "1", "title": "t", "session": "阶段", "done_when": []},
            "receipt": {"stage": "1", "status": "完成", "result": "通过"},
            "review": {"stage": "3.1", "round": 1, "pass": True, "blocking": 0},
            "problem": {"pid": "P1", "triage": "修", "state": "待修", "baseline": "b"},
            "ruling": {"stage": "裁决:1#1", "outcome": "放行", "instructions": "go"},
            "ask": {"topic": "确认开工"},
            "confirm": {"decision": "同意"},
            "follow": {"action": "开始", "group": "g"},
            "patrol": {"finding": "偏离", "target": "brief:1#1", "evidence": "e"},
            "bell": {"to": "搭档", "for": "no-plan:o/r#1:run"},
            "merge": {"unit": "3.1", "pr": "o/r#1", "reason": "冲突"},
            "stopped": {"brief": "brief:1#1", "reason": "完成"},
            "void": {"comment": 1, "reason": "误记"},
            "close": {"result": "完成", "reason": "done"},
            "claim": {"stage": "3.1", "attempt": 1, "brief": "brief:3.1#1", "mode": "worktree", "repo": "o/r", "seq": 1},
        }
        for k in sorted(all_kinds - self.SEPARATE_RENDER_KINDS):
            rec = {"v": 1, "kind": k, "key": f"{k}:1", "by": "搭档", **sample_fields[k]}
            rendered = schema.render_record_comment("测试需求", rec, "正文内容")
            self.assertIn(f"**【Loop】{schema.KIND_LABELS[k]} · 测试需求", rendered)
            self.assertIn("<!-- loop:v1\n", rendered)

    def test_loop_record_guard_partition_and_write_ops_guards(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        guard_record_allowed = {
            k
            for k in all_kinds
            if any(guard._evaluate_loop_cli(["record", k], 0, role)[0] for role in ALL_GUARD_ROLES)
        }
        dedicated = set(self.DEDICATED_OR_SYSTEM_RECORD_KINDS)

        self.assertEqual(
            guard_record_allowed & dedicated,
            set(),
            f"kinds allowed via `loop record` overlap dedicated whitelist: {sorted(guard_record_allowed & dedicated)}",
        )
        self.assertEqual(
            guard_record_allowed | dedicated,
            all_kinds,
            f"loop record kind partition drift: missing={sorted(all_kinds - (guard_record_allowed | dedicated))}, "
            f"extra={sorted((guard_record_allowed | dedicated) - all_kinds)}",
        )

        # Assert each kind-specific guard fires (not the downstream workdir check)
        for blocked_kind, expected_msg in (
            ("ledger", "ledger 由脚本自动重建"),
            ("merge", "loop merge"),
            ("stopped", "loop stop"),
            ("claim", "loop claim"),
        ):
            with self.assertRaises(ValidationError) as ctx:
                record_entry(None, {"owner": "u"}, "o/r#1", blocked_kind, {}, "", cwd="/tmp")
            self.assertIn(
                expected_msg,
                str(ctx.exception),
                f"record_entry({blocked_kind!r}) failed with unexpected message: {ctx.exception}",
            )


class TestForgeProtocolSignatureInventory(unittest.TestCase):
    EXPECTED_FORGE_IMPLEMENTATIONS: tuple[type[Any], ...] = (
        store.FakeForge,
        forge_github.GitHubForge,
        forge_gitlab.GitLabForge,
        forge_factory.MultiRepoForge,
    )
    EXPECTED_HOST_SESSION_STORE_IMPLEMENTATIONS: tuple[type[Any], ...] = (
        store.FakeForge,
        forge.UnavailableHostSessionStore,
        host_sessions.FileHostSessionStore,
    )

    # Sole compatibility signature whitelist: FakeForge.add_comment keeps optional positional
    # `legacy_body` and `created_at` before `*` for legacy 3/4-arg tests while accepting all
    # `Forge.add_comment` keyword parameters (`author`, `created_at`).
    COMPAT_SIGNATURE_WHITELIST: dict[tuple[str, str], dict[str, Any]] = {
        ("FakeForge", "add_comment"): {
            "extra_optional_none": ("legacy_body",),
            "kwonly_relaxed_to_positional": ("created_at",),
        },
    }

    @staticmethod
    def _protocol_methods(proto_cls: type[Any]) -> list[str]:
        return sorted(name for name, val in proto_cls.__dict__.items() if not name.startswith("_") and callable(val))

    @staticmethod
    def _norm_params(fn: Any) -> list[tuple[str, inspect._ParameterKind, Any]]:
        params = list(inspect.signature(fn).parameters.values())[1:]  # drop `self`
        return [(p.name, p.kind, p.default) for p in params]

    @classmethod
    def _all_forge_classes(cls) -> list[type[Any]]:
        discovered = _discover_production_subclasses_with_methods(
            {"create_issue", "list_loop_issues", "add_comment"},
            exclude={"Forge"},
        )
        return sorted(discovered | set(cls.EXPECTED_FORGE_IMPLEMENTATIONS), key=lambda c: (c.__module__, c.__name__))

    @classmethod
    def _all_host_store_classes(cls) -> list[type[Any]]:
        discovered = _discover_production_subclasses_with_methods(
            {"query_sessions", "terminate_session"},
            exclude={"HostSessionStore"},
        )
        return sorted(
            discovered | set(cls.EXPECTED_HOST_SESSION_STORE_IMPLEMENTATIONS),
            key=lambda c: (c.__module__, c.__name__),
        )

    def test_all_concrete_protocol_implementations_are_registered(self) -> None:
        discovered_forges = _discover_production_subclasses_with_methods(
            {"create_issue", "list_loop_issues", "add_comment"},
            exclude={"Forge"},
        )
        self.assertEqual(
            discovered_forges,
            set(self.EXPECTED_FORGE_IMPLEMENTATIONS),
            f"unregistered or stale Forge implementations (including subclasses): "
            f"discovered={sorted(c.__name__ for c in discovered_forges)} "
            f"registered={sorted(c.__name__ for c in self.EXPECTED_FORGE_IMPLEMENTATIONS)}",
        )

        discovered_hosts = _discover_production_subclasses_with_methods(
            {"query_sessions", "terminate_session"},
            exclude={"HostSessionStore"},
        )
        self.assertEqual(
            discovered_hosts,
            set(self.EXPECTED_HOST_SESSION_STORE_IMPLEMENTATIONS),
            f"unregistered or stale HostSessionStore implementations (including subclasses): "
            f"discovered={sorted(c.__name__ for c in discovered_hosts)} "
            f"registered={sorted(c.__name__ for c in self.EXPECTED_HOST_SESSION_STORE_IMPLEMENTATIONS)}",
        )

    def test_forge_protocol_methods_and_attributes_parity(self) -> None:
        proto_methods = self._protocol_methods(forge.Forge)
        self.assertGreaterEqual(len(proto_methods), 20, "Forge Protocol method inventory unexpectedly shrank")
        self.assertIn("create_pr", proto_methods)
        self.assertIn("merge_branch_to_test", proto_methods)
        self.assertIn("get_branch_head", proto_methods)
        self.assertIn("ensure_baseline_branch", proto_methods)
        self.assertIn("ensure_baseline_branch_result", proto_methods)
        self.assertIn("list_loop_issues_by_state", proto_methods)
        self.assertIn("check_pr_required_ci_verdict", proto_methods)
        self.assertIn("inspect_mainline_landing", proto_methods)
        self.assertIn("inspect_unmerged_default_branch_ancestor", proto_methods)
        self.assertIn("create_mainline_pr", proto_methods)
        self.assertIn("update_mainline_pr_branch", proto_methods)
        self.assertIn("merge_mainline_pr", proto_methods)
        proto_attrs = sorted(name for name in forge.Forge.__annotations__ if not name.startswith("_"))
        self.assertEqual(proto_attrs, ["self_hydrated_prs"])

        used_whitelist_keys: set[tuple[str, str]] = set()
        for impl_cls in self._all_forge_classes():
            self.assertTrue(
                hasattr(impl_cls, "self_hydrated_prs"),
                f"{impl_cls.__name__} missing Forge protocol attribute `self_hydrated_prs`",
            )
            self.assertIsInstance(
                getattr(impl_cls, "self_hydrated_prs"),
                bool,
                f"{impl_cls.__name__}.self_hydrated_prs must be bool",
            )

            for method_name in proto_methods:
                with self.subTest(impl=impl_cls.__name__, method=method_name):
                    self.assertTrue(
                        callable(getattr(impl_cls, method_name, None)),
                        f"{impl_cls.__name__} missing callable Forge method `{method_name}`",
                    )
                    proto_sig = self._norm_params(getattr(forge.Forge, method_name))
                    impl_sig = self._norm_params(getattr(impl_cls, method_name))
                    wl_key = (impl_cls.__name__, method_name)
                    wl = self.COMPAT_SIGNATURE_WHITELIST.get(wl_key)
                    if wl is not None:
                        used_whitelist_keys.add(wl_key)
                        extra_names = set(wl.get("extra_optional_none", ()))
                        relaxed_names = set(wl.get("kwonly_relaxed_to_positional", ()))
                        impl_by_name = {name: (kind, default) for name, kind, default in impl_sig}
                        for ename in sorted(extra_names):
                            self.assertIn(ename, impl_by_name)
                            ekind, edef = impl_by_name[ename]
                            self.assertEqual(ekind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                            self.assertIsNone(edef)
                        filtered_impl = [
                            (
                                name,
                                inspect.Parameter.KEYWORD_ONLY
                                if (name in relaxed_names and kind == inspect.Parameter.POSITIONAL_OR_KEYWORD)
                                else kind,
                                default,
                            )
                            for name, kind, default in impl_sig
                            if name not in extra_names
                        ]
                        proto_pos = [p for p in proto_sig if p[1] != inspect.Parameter.KEYWORD_ONLY]
                        proto_kw = {p[0]: p for p in proto_sig if p[1] == inspect.Parameter.KEYWORD_ONLY}
                        impl_pos = [p for p in filtered_impl if p[1] != inspect.Parameter.KEYWORD_ONLY]
                        impl_kw = {p[0]: p for p in filtered_impl if p[1] == inspect.Parameter.KEYWORD_ONLY}
                        self.assertEqual(impl_pos, proto_pos, f"positional drift on {impl_cls.__name__}.{method_name}")
                        self.assertEqual(impl_kw, proto_kw, f"keyword-only drift on {impl_cls.__name__}.{method_name}")
                    else:
                        self.assertEqual(
                            impl_sig,
                            proto_sig,
                            f"Forge signature drift on {impl_cls.__name__}.{method_name}: impl={impl_sig} != proto={proto_sig}",
                        )

        self.assertEqual(
            used_whitelist_keys,
            set(self.COMPAT_SIGNATURE_WHITELIST),
            "unused entries in COMPAT_SIGNATURE_WHITELIST",
        )

    def test_host_session_store_protocol_methods_parity(self) -> None:
        proto_methods = self._protocol_methods(forge.HostSessionStore)
        self.assertGreaterEqual(len(proto_methods), 5, "HostSessionStore Protocol method inventory unexpectedly shrank")

        for impl_cls in self._all_host_store_classes():
            for method_name in proto_methods:
                with self.subTest(impl=impl_cls.__name__, method=method_name):
                    self.assertTrue(
                        callable(getattr(impl_cls, method_name, None)),
                        f"{impl_cls.__name__} missing callable HostSessionStore method `{method_name}`",
                    )
                    proto_sig = self._norm_params(getattr(forge.HostSessionStore, method_name))
                    impl_sig = self._norm_params(getattr(impl_cls, method_name))
                    self.assertEqual(
                        impl_sig,
                        proto_sig,
                        f"HostSessionStore signature drift on {impl_cls.__name__}.{method_name}: impl={impl_sig} != proto={proto_sig}",
                    )


if __name__ == "__main__":
    unittest.main()
