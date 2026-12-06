"""CI anti-rot inventory guard tests (Milestone Checkup 1, Section 3).

Locks cross-module parity across four high-drift surfaces so any future addition
or signature change fails immediately in Fast Gate (`unit` lane) unless all
required consumers or explicit whitelists are updated in lockstep:
  1. CLI subcommands (`loop.build_parser`) <-> `guard.py` & dispatch
  2. Engine/command action prefixes <-> `action_recheck.py` & `engine/status.py`
  3. Record kinds (`schema.KIND_SCHEMAS`) <-> labels, role auth, `fold.py`,
     `render_record_comment`, and `loop record` dedicated-command partition
  4. `Forge` & `HostSessionStore` Protocol signatures <-> all implementations
"""

from __future__ import annotations

import ast
import inspect
import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "xxn_lite_loop"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from xxn_lite_loop import action_recheck, forge, forge_factory, forge_github, forge_gitlab, guard, loop, schema, store  # noqa: E402
from xxn_lite_loop.design_doc import ValidationError  # noqa: E402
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


def _extract_colon_prefix(node: ast.AST) -> str | None:
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and ":" in first.value:
            return first.value.split(":", 1)[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and ":" in node.value:
        return node.value.split(":", 1)[0]
    return None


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


def _extract_emitted_action_prefixes() -> set[str]:
    """Extract all action key prefixes emitted in `engine/*.py` (excl. consumer `status.py`) + direct bells."""
    prefixes: set[str] = set()
    for py_path in sorted((SRC_ROOT / "engine").glob("*.py")):
        if py_path.name == "status.py":
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            var_prefixes: dict[str, set[str]] = {}
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    pref = _extract_colon_prefix(node.value)
                    if pref:
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                var_prefixes.setdefault(tgt.id, set()).add(pref)
                                if tgt.id in {"action_key", "act_key", "h6_key", "warn_key"}:
                                    prefixes.add(pref)
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_bell_action":
                    for kw in node.keywords:
                        if kw.arg == "action_key":
                            pref = _extract_colon_prefix(kw.value)
                            if pref:
                                prefixes.add(pref)
                            elif isinstance(kw.value, ast.Name):
                                prefixes.update(var_prefixes.get(kw.value.id, ()))
                elif isinstance(node, ast.Dict):
                    kv = {
                        k.value: v
                        for k, v in zip(node.keys, node.values)
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "type" in kv and "key" in kv:
                        key_node = kv["key"]
                        pref = _extract_colon_prefix(key_node)
                        if pref:
                            prefixes.add(pref)
                        elif isinstance(key_node, ast.Name):
                            prefixes.update(var_prefixes.get(key_node.id, ()))

    for rel in ("commands_session.py", "write_ops.py"):
        tree = _parse_module(rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                names = {t.id for t in node.targets if isinstance(t, ast.Name)}
                if names & {"for_tag", "action_tag"}:
                    pref = _extract_colon_prefix(node.value)
                    if pref:
                        prefixes.add(pref)
    return prefixes


class TestCliSubcommandInventory(unittest.TestCase):
    """Inventory 1: `loop.build_parser()` subcommands <-> `guard.py` & `loop.py` dispatch."""

    # R5-S1: kept in build_parser() only so direct calls produce a clear rc=1 ValidationError.
    FORBIDDEN_SUBCOMMANDS: frozenset[str] = frozenset({"problem", "ask"})
    HELP_TOKENS: frozenset[str] = frozenset({"--help", "-h", "help"})

    def test_every_parser_subcommand_is_accounted_for_in_guard_matrix(self) -> None:
        parser_subcmds = _extract_parser_subcommands()
        self.assertGreaterEqual(len(parser_subcmds), 26, "parser subcommand extraction unexpectedly shrank")

        readonly_subcmds = set(guard._LOOP_READONLY_CMDS) - self.HELP_TOKENS
        stale_readonly = readonly_subcmds - parser_subcmds
        self.assertEqual(stale_readonly, set(), f"guard._LOOP_READONLY_CMDS contains unknown subcommands: {sorted(stale_readonly)}")

        write_allowed: set[str] = set()
        for subcmd in sorted(parser_subcmds - readonly_subcmds):
            probe_tokens = ["record", "plan"] if subcmd == "record" else [subcmd]
            # Unrecognized Loop role must always be denied on non-readonly subcommands
            ok_none, _, _ = guard._evaluate_loop_cli(probe_tokens, 0, None)
            self.assertFalse(ok_none, f"invalid role unexpectedly allowed to run `loop {subcmd}`")

            allowed_roles = [r for r in ALL_GUARD_ROLES if guard._evaluate_loop_cli(probe_tokens, 0, r)[0]]
            if allowed_roles:
                write_allowed.add(subcmd)

        # Partition invariant: readonly ⊔ role-allowed writes ⊔ forbidden whitelist == parser_subcmds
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

        # `doctor --write-host-yaml` is partner-only inside Loop home
        self.assertTrue(guard._evaluate_loop_cli(["doctor", "--write-host-yaml"], 0, "搭档")[0])
        for role in ALL_GUARD_ROLES:
            if role != "搭档":
                self.assertFalse(guard._evaluate_loop_cli(["doctor", "--write-host-yaml"], 0, role)[0])

        # `design-convert` / `design-split` write flags are blocked for follow sessions
        for dcmd in ("design-convert", "design-split"):
            self.assertTrue(guard._evaluate_loop_cli([dcmd, "--file", "x.md"], 0, "跟进")[0])
            for flag in guard._DESIGN_WRITE_FLAGS:
                self.assertFalse(guard._evaluate_loop_cli([dcmd, flag, "out.md"], 0, "跟进")[0])

        # `sync --cleanup-obsolete-prs` is dispatcher-only
        self.assertTrue(guard._evaluate_loop_cli(["sync", "--cleanup-obsolete-prs"], 0, "调度")[0])
        self.assertFalse(guard._evaluate_loop_cli(["sync", "--cleanup-obsolete-prs"], 0, "搭档")[0])

    def test_every_parser_subcommand_is_dispatched_in_loop_main(self) -> None:
        parser_subcmds = _extract_parser_subcommands()
        loop_tree = _parse_module("loop.py")
        dispatched: set[str] = set()
        for fn_name in ("_dispatch_offline_cmd", "main"):
            fn_node = _find_func(loop_tree, fn_name)
            for node in ast.walk(fn_node):
                if (
                    isinstance(node, ast.Compare)
                    and isinstance(node.left, ast.Attribute)
                    and isinstance(node.left.value, ast.Name)
                    and node.left.value.id == "args"
                    and node.left.attr == "cmd"
                ):
                    for op, comp in zip(node.ops, node.comparators):
                        if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                            dispatched.add(comp.value)
                        elif isinstance(op, ast.In) and isinstance(comp, (ast.Set, ast.Tuple, ast.List)):
                            for elt in comp.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    dispatched.add(elt.value)
        self.assertEqual(
            parser_subcmds - dispatched,
            set(),
            f"parser subcommands missing dispatch branch in loop.py: {sorted(parser_subcmds - dispatched)}",
        )


class TestEngineActionPrefixInventory(unittest.TestCase):
    """Inventory 2: `engine/` + `commands_session.py` action prefixes <-> `action_recheck.py` & `status.py`."""

    # Handled via state-idempotent checks directly inside `action_recheck._recheck_action`.
    RECHECK_STATE_IDEMPOTENT_PREFIXES: frozenset[str] = frozenset(
        {"merge", "close", "close-step", "follow-stop-rec"}
    )

    # Non-`_MAINLINE_BELL_BLOCKERS` prefixes with their dedicated `status.py` blocker kind.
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

    # Explicit non-blocker workflow actions & non-blocking notification bells (each with rationale).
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
        emitted = _extract_emitted_action_prefixes()
        self.assertGreaterEqual(len(emitted), 23, "action prefix extraction unexpectedly shrank")

        # 1. Runtime check against `_expected_record_key_for_action`
        key_mapped: set[str] = set()
        for pref in sorted(emitted):
            if action_recheck._expected_record_key_for_action(f"{pref}:org/repo#1:payload") is not None:
                key_mapped.add(pref)

        # `host-unavailable` must also accept legacy 2-segment form `host-unavailable:<ref>`
        self.assertEqual(
            action_recheck._expected_record_key_for_action("host-unavailable:org/repo#1"),
            "bell:host-unavailable:org/repo#1",
        )

        # 2. Verify state-idempotent special cases exist in `_recheck_action` AST
        recheck_tree = _parse_module("action_recheck.py")
        recheck_fn = _find_func(recheck_tree, "_recheck_action")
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
                pref = _extract_colon_prefix(node.args[0])
                if pref:
                    special_in_code.add(pref)

        self.assertEqual(
            special_in_code,
            self.RECHECK_STATE_IDEMPOTENT_PREFIXES,
            f"_recheck_action special-case prefixes drifted: code={sorted(special_in_code)}",
        )

        # 3. Every emitted prefix must be covered by exactly one of key_mapped or special_in_code
        self.assertEqual(key_mapped & special_in_code, set())
        missing = emitted - (key_mapped | special_in_code)
        self.assertEqual(
            missing,
            set(),
            f"action prefixes emitted in engine/commands_session missing from action_recheck.py: {sorted(missing)}",
        )

        # 4. No stale dead prefixes left inside `_expected_record_key_for_action`
        expected_fn = _find_func(recheck_tree, "_expected_record_key_for_action")
        recheck_literals = _extract_compared_str_literals(expected_fn, var_names={"prefix"})
        stale = (recheck_literals | special_in_code) - emitted
        self.assertEqual(
            stale,
            set(),
            f"stale action prefixes in action_recheck.py no longer emitted anywhere: {sorted(stale)}",
        )

    def test_all_emitted_action_prefixes_accounted_for_in_status_blockers(self) -> None:
        emitted = _extract_emitted_action_prefixes()
        status_tree = _parse_module("engine/status.py")
        collect_fn = _find_func(status_tree, "_collect_blockers")

        # Extract `_MAINLINE_BELL_BLOCKERS` prefixes and all blocker `"kind"` strings from `_collect_blockers`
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

        # Every dedicated blocker mapping must point to a real blocker kind in `_collect_blockers`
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


class TestSchemaRecordKindInventory(unittest.TestCase):
    """Inventory 3: `schema.KIND_SCHEMAS` record kinds <-> labels, role auth, fold, render, record CLI."""

    # Kinds rendered via `render_record_comment` without a custom kind-specific suffix branch.
    RENDER_NO_CUSTOM_SUFFIX_KINDS: frozenset[str] = frozenset(
        {"intake", "design", "plan", "brief", "review", "follow"}
    )
    # Rendered via `engine/render.py:render_ledger_body`, never via `render_record_comment`.
    SEPARATE_RENDER_KINDS: frozenset[str] = frozenset({"ledger"})

    # Kinds NOT exposed via `loop record <kind>` in `guard._evaluate_loop_cli` (dedicated CLI or system-derived).
    DEDICATED_OR_SYSTEM_RECORD_KINDS: dict[str, str] = {
        "brief": "dedicated `loop brief`",
        "close": "dedicated `loop close`",
        "design": "dedicated `loop design` (or bundled in `loop receipt`)",
        "intake": "dedicated `loop new` (cmd_record fallback only for Stage B recovery)",
        "ledger": "system-derived via `loop sync`, forbidden for all callers",
        "merge": "dedicated `loop merge` (allow_merge_cmd=True)",
        "receipt": "dedicated `loop receipt`",
        "review": "bundled in `loop receipt`",
        "ruling": "dedicated `loop ruling`",
        "stopped": "dedicated `loop stop` (allow_stop_cmd=True)",
        "void": "dedicated `loop void`",
    }

    def test_kind_labels_enum_rules_and_role_authorization_parity(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        self.assertGreaterEqual(len(all_kinds), 19, "schema.KIND_SCHEMAS unexpectedly shrank")

        # 1. KIND_LABELS exact parity
        self.assertEqual(set(schema.KIND_LABELS.keys()), all_kinds)
        for k, label in schema.KIND_LABELS.items():
            self.assertTrue(isinstance(label, str) and label.strip(), f"KIND_LABELS[{k!r}] must be non-empty")

        # 2. ENUM_RULES only references declared kinds & declared fields
        for kind_name, field_name in schema.ENUM_RULES:
            self.assertIn(kind_name, all_kinds, f"ENUM_RULES references unknown kind {kind_name!r}")
            allowed_fields = schema.KIND_SCHEMAS[kind_name]["required"] | schema.KIND_SCHEMAS[kind_name]["optional"]
            self.assertIn(field_name, allowed_fields, f"ENUM_RULES({kind_name}, {field_name}) not in KIND_SCHEMAS")

        # 3. `check_record_role_authorization` handles every kind in AST and at runtime
        schema_tree = _parse_module("schema.py")
        auth_fn = _find_func(schema_tree, "check_record_role_authorization")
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

    def test_engine_fold_handles_every_record_kind(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        fold_tree = _parse_module("engine/fold.py")
        fold_kinds = _extract_compared_str_literals(fold_tree, var_names={"kind"}, subscript_key="kind")
        self.assertEqual(
            all_kinds - fold_kinds,
            set(),
            f"schema kinds missing from engine/fold.py: {sorted(all_kinds - fold_kinds)}",
        )
        self.assertEqual(
            fold_kinds - all_kinds,
            set(),
            f"engine/fold.py references unknown kinds: {sorted(fold_kinds - all_kinds)}",
        )

    def test_render_record_comment_coverage_and_runtime_rendering(self) -> None:
        all_kinds = set(schema.KIND_SCHEMAS.keys())
        schema_tree = _parse_module("schema.py")
        render_fn = _find_func(schema_tree, "render_record_comment")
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

        # Runtime render smoke check for every non-ledger record kind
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

        # `write_ops.record_entry` hard-forbids direct writes to ledger / merge / stopped
        for blocked_kind in ("ledger", "merge", "stopped"):
            with self.assertRaises(ValidationError):
                record_entry(None, {"owner": "u"}, "o/r#1", blocked_kind, {}, "", cwd="/tmp")


class TestForgeProtocolSignatureInventory(unittest.TestCase):
    """Inventory 4: `Forge` (14 methods + attr) & `HostSessionStore` (5 methods) signature parity."""

    FORGE_IMPLEMENTATIONS: tuple[type[Any], ...] = (
        store.FakeForge,
        forge_github.GitHubForge,
        forge_gitlab.GitLabForge,
        forge_factory.MultiRepoForge,
    )
    HOST_SESSION_STORE_IMPLEMENTATIONS: tuple[type[Any], ...] = (
        store.FakeForge,
        forge.UnavailableHostSessionStore,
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
    def _discover_concrete_classes_with_methods(marker_methods: set[str], *, exclude: set[str]) -> set[str]:
        found: set[str] = set()
        for py_path in sorted(SRC_ROOT.rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name not in exclude:
                    methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
                    if marker_methods.issubset(methods):
                        found.add(node.name)
        return found

    @staticmethod
    def _norm_params(fn: Any) -> list[tuple[str, inspect._ParameterKind, Any]]:
        params = list(inspect.signature(fn).parameters.values())[1:]  # drop `self`
        return [(p.name, p.kind, p.default) for p in params]

    def test_all_concrete_protocol_implementations_are_registered(self) -> None:
        discovered_forges = self._discover_concrete_classes_with_methods(
            {"create_issue", "list_loop_issues", "add_comment"},
            exclude={"Forge"},
        )
        registered_forges = {cls.__name__ for cls in self.FORGE_IMPLEMENTATIONS}
        self.assertEqual(
            discovered_forges,
            registered_forges,
            f"unregistered or stale Forge implementations: discovered={sorted(discovered_forges)} registered={sorted(registered_forges)}",
        )

        discovered_hosts = self._discover_concrete_classes_with_methods(
            {"query_sessions", "terminate_session"},
            exclude={"HostSessionStore"},
        )
        registered_hosts = {cls.__name__ for cls in self.HOST_SESSION_STORE_IMPLEMENTATIONS}
        self.assertEqual(
            discovered_hosts,
            registered_hosts,
            f"unregistered or stale HostSessionStore implementations: discovered={sorted(discovered_hosts)} registered={sorted(registered_hosts)}",
        )

    def test_forge_protocol_methods_and_attributes_parity(self) -> None:
        proto_methods = self._protocol_methods(forge.Forge)
        self.assertGreaterEqual(len(proto_methods), 14, "Forge Protocol method inventory unexpectedly shrank")
        proto_attrs = sorted(name for name in forge.Forge.__annotations__ if not name.startswith("_"))
        self.assertEqual(proto_attrs, ["self_hydrated_prs"])

        used_whitelist_keys: set[tuple[str, str]] = set()
        for impl_cls in self.FORGE_IMPLEMENTATIONS:
            # Attribute contract: `self_hydrated_prs: bool`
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
                        # Compare positional parameters in order and keyword-only parameters as a set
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

        for impl_cls in self.HOST_SESSION_STORE_IMPLEMENTATIONS:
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
