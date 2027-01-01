"""Schema v1, pure-engine, CLI, protocol-compatibility, and next-equivalence tests for `loop status --json`."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.cli_worker import RotatingCliWorker, scrub_hermetic_env  # noqa: E402
from xxn_lite_loop.commands_partner import cmd_status  # noqa: E402
from xxn_lite_loop.engine import default_baseline_branch, loop_next  # noqa: E402
from xxn_lite_loop.forge import HostSessionSnapshot  # noqa: E402
from xxn_lite_loop.schema import ValidationError, pr_token, render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, comment_semantic_hash, content_digest  # noqa: E402

SCHEMA_PATH = SRC_DIR / "xxn_lite_loop" / "schemas" / "status.v1.schema.json"
OWNER = "alice"
REPO = "team/api"
TS = "2026-12-06T00:00:00Z"


def load_status_v1_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    raise ValueError(f"Unsupported JSON Schema type: {expected!r}")


def _resolve_ref(root: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported external $ref: {ref!r}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    if not isinstance(node, dict):
        raise ValueError(f"$ref {ref!r} did not resolve to schema object")
    return node


def validate_against_schema(
    instance: Any,
    schema: dict[str, Any],
    *,
    root: dict[str, Any] | None = None,
    path: str = "$",
) -> list[str]:
    """Pure-stdlib JSON Schema Draft 2020-12 validator for status.v1.schema.json."""
    root_schema = root if root is not None else schema
    if "$ref" in schema:
        resolved = _resolve_ref(root_schema, schema["$ref"])
        merged = dict(resolved)
        for k, v in schema.items():
            if k != "$ref":
                merged[k] = v
        schema = merged

    errors: list[str] = []

    if "oneOf" in schema:
        branch_errors: list[list[str]] = []
        matched = 0
        for sub in schema["oneOf"]:
            sub_errs = validate_against_schema(instance, sub, root=root_schema, path=path)
            if not sub_errs:
                matched += 1
            else:
                branch_errors.append(sub_errs)
        if matched != 1:
            errors.append(f"{path}: expected exactly 1 oneOf match, got {matched} (details: {branch_errors[:2]})")
        return errors

    if "type" in schema:
        allowed = [schema["type"]] if isinstance(schema["type"], str) else list(schema["type"])
        if not any(_matches_json_type(instance, t) for t in allowed):
            errors.append(f"{path}: value {instance!r} does not match type {allowed!r}")
            return errors

    if "const" in schema:
        if instance != schema["const"] or type(instance) is not type(schema["const"]):
            errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")

    if "enum" in schema:
        enum_ok = any(instance == v and type(instance) is type(v) for v in schema["enum"])
        if not enum_ok:
            errors.append(f"{path}: value {instance!r} not in enum {schema['enum']!r}")

    if "minimum" in schema and isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if instance < schema["minimum"]:
            errors.append(f"{path}: value {instance} < minimum {schema['minimum']}")

    if isinstance(instance, dict):
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in instance:
                errors.append(f"{path}: missing required key {req_key!r}")

        props = schema.get("properties") or {}
        addl = schema.get("additionalProperties", True)
        for k, v in instance.items():
            child_path = f"{path}.{k}"
            if k in props:
                errors.extend(validate_against_schema(v, props[k], root=root_schema, path=child_path))
            elif addl is False:
                errors.append(f"{path}: unexpected additional property {k!r}")
            elif isinstance(addl, dict):
                errors.extend(validate_against_schema(v, addl, root=root_schema, path=child_path))

    if isinstance(instance, list) and "items" in schema:
        item_schema = schema["items"]
        for idx, item in enumerate(instance):
            errors.extend(validate_against_schema(item, item_schema, root=root_schema, path=f"{path}[{idx}]"))

    return errors


def assert_valid_status_v1(payload: dict[str, Any]) -> None:
    schema = load_status_v1_schema()
    errs = validate_against_schema(payload, schema)
    if errs:
        raise AssertionError("Status v1 schema validation failed:\n" + "\n".join(f"  - {e}" for e in errs))


def assert_status_matches_next(status_payload: dict[str, Any], next_payload: dict[str, Any]) -> None:
    """Verify exact equivalence between `loop status --json` and `loop next --json`."""
    assert_valid_status_v1(status_payload)
    summary = status_payload["summary"]
    assert summary["idle"] == next_payload["idle"], (summary, next_payload)
    assert summary["patrol_needed"] == next_payload["patrol_needed"], (summary, next_payload)

    st_actions: list[tuple[str, dict[str, Any]]] = []
    st_waiting: list[tuple[str, dict[str, Any]]] = []
    for item in status_payload["issues"]:
        ref = item["issue"]
        assert item["blocked"] == (len(item["blockers"]) > 0), item
        for act in item["pending_actions"]:
            st_actions.append((ref, act))
        for wait in item["waiting"]:
            st_waiting.append((ref, wait))

    assert len(st_actions) == len(next_payload["actions"]), (st_actions, next_payload["actions"])
    for (ref, st_act), nx_act in zip(st_actions, next_payload["actions"]):
        assert ref == nx_act["issue"], (ref, nx_act)
        assert st_act["type"] == nx_act["type"], (st_act, nx_act)
        assert st_act["key"] == nx_act["key"], (st_act, nx_act)
        assert st_act["unit"] == (nx_act["unit"] if nx_act.get("unit") else None), (st_act, nx_act)
        assert st_act["attempt"] == nx_act.get("attempt"), (st_act, nx_act)
        assert st_act["session"] == (nx_act["session"] if nx_act.get("session") else None), (st_act, nx_act)
        assert st_act["to"] == (nx_act["to"] if nx_act.get("to") else None), (st_act, nx_act)
        assert st_act["step"] == (nx_act["step"] if nx_act.get("step") else None), (st_act, nx_act)

    assert len(st_waiting) == len(next_payload["waiting"]), (st_waiting, next_payload["waiting"])
    for (ref, st_w), nx_w in zip(st_waiting, next_payload["waiting"]):
        assert ref == nx_w["issue"], (ref, nx_w)
        assert st_w["on"] == nx_w["on"], (st_w, nx_w)
        assert st_w["unit"] == (nx_w["unit"] if nx_w.get("unit") else None), (st_w, nx_w)
        assert st_w["attempt"] == nx_w.get("attempt"), (st_w, nx_w)
        assert st_w["ref"] == nx_w["ref"], (st_w, nx_w)
        assert st_w["why"] == nx_w.get("why"), (st_w, nx_w)
        assert st_w["ask"] == nx_w.get("ask"), (st_w, nx_w)
        assert st_w["brief"] == nx_w.get("brief"), (st_w, nx_w)
        assert st_w["session"] == nx_w.get("session"), (st_w, nx_w)


def _add_rec(
    forge: FakeForge,
    ref: str,
    rec: dict[str, Any],
    body: str = "",
    *,
    log: bool = True,
) -> dict[str, Any]:
    full = {"v": 1, "at": TS, "stage": "", "refs": [], **rec}
    comment = forge.add_comment(ref, render_record_comment(body or full["key"], full, full["kind"]), author=OWNER)
    if log and full.get("kind") != "ledger":
        loop_home = forge.path.parent / "loop-home"
        if loop_home.is_dir():
            JsonlWriteLogStore(path=loop_home / "write-log.jsonl").append(ref, comment, full)
    return comment


def _plan_rec(
    version: int = 1,
    stages: list[dict[str, Any]] | None = None,
    *,
    gates: dict[str, str] | None = None,
    confirm: dict[str, str] | None = None,
    retro: bool = False,
    review_limit: int | None = 2,
    tier: str = "定型",
    follow_group: str = "",
    redo: list[str] | None = None,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "kind": "plan",
        "key": f"plan:v{version}",
        "by": "搭档",
        "version": version,
        "tier": tier,
        "retro": retro,
        "prod_verify": False,
        "follow_group": follow_group,
        "redo": list(redo or []),
        "refs": list(refs or []),
        "gates": gates or {"进入阶段交付": "自动", "进入环境验证": "自动", "进入上线准备": "自动"},
        "confirm": confirm or {"确认开工": "关", "合并进基线": "关"},
        "stages": stages or [{"id": "3.1", "name": "交付 1", "task": "实现", "done_when": ["C1"]}],
    }
    if review_limit is not None:
        rec["review_limit"] = review_limit
    return rec


def _intake_rec() -> dict[str, Any]:
    return {
        "kind": "intake",
        "key": "intake",
        "by": "搭档",
        "owner": OWNER,
        "source": "用户",
        "repos": [REPO],
        "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
    }


def _design_rec(
    version: int = 1,
    *,
    dhash: str = "d1111111",
    thash: str = "t1111111",
    missing: list[str] | None = None,
    by: str = "搭档",
    stage: str = "",
    attempt: int | None = None,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "kind": "design",
        "key": f"design:v{version}",
        "by": by,
        "stage": stage,
        "refs": list(refs or []),
        "version": version,
        "hash": f"{dhash}{thash}",
        "design_hash": dhash,
        "te_hash": thash,
        "origin": "issue",
        "missing": list(missing or []),
    }
    if attempt is not None:
        rec["attempt"] = attempt
    return rec


def _brief_rec(
    unit: str,
    attempt: int = 1,
    *,
    session: str = "阶段",
    branch: str | None = None,
    workdir: str | dict[str, str] | None = None,
    done_when: list[str] | None = None,
    problems: list[str] | None = None,
    refs: list[str] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "kind": "brief",
        "key": f"brief:{unit}#{attempt}",
        "by": "调度",
        "stage": unit,
        "attempt": attempt,
        "refs": list(refs or []),
        "title": f"title-{unit}#{attempt}",
        "session": session,
        "done_when": list(done_when or ["C1"]),
        "workdir": workdir if workdir is not None else f"~/.xxn-loop/work/team+api-1/{unit}#{attempt}/team+api/",
    }
    if branch is not None:
        rec["branch"] = branch
    if problems is not None:
        rec["problems"] = list(problems)
    return rec


def _stopped_rec(unit: str, attempt: int = 1) -> dict[str, Any]:
    return {
        "kind": "stopped",
        "key": f"stopped:brief:{unit}#{attempt}",
        "by": "调度",
        "stage": unit,
        "attempt": attempt,
        "brief": f"brief:{unit}#{attempt}",
        "refs": [f"brief:{unit}#{attempt}"],
    }


def _run_rec(state: str = "on", seq: int = 1) -> dict[str, Any]:
    return {
        "kind": "run",
        "key": f"run:{seq}",
        "by": "搭档",
        "stage": "",
        "refs": [],
        "state": state,
    }


class _CountingWriteLog(JsonlWriteLogStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path=path)
        self.read_calls = 0

    def load_all_entries(self) -> list[dict[str, Any]]:
        self.read_calls += 1
        return super().load_all_entries()


class _MinimalProtocolForge:
    """Implements the Forge Protocol read surface (including `include_ended`, without `list_all_issues`)."""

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

    def list_loop_issues(
        self, repos: Any, owner: str, *, include_ended: bool = False, include_comments: bool = True
    ) -> list[dict[str, Any]]:
        return self._inner.list_loop_issues(
            repos, owner, include_ended=include_ended, include_comments=include_comments
        )

    def query_sessions(self) -> HostSessionSnapshot:
        return self._inner.query_sessions()


class _UnavailableHostStore:
    def query_sessions(self) -> HostSessionSnapshot:
        return HostSessionSnapshot(trusted=False, sessions={}, error="host offline")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    snap: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = b"<DIR>" if p.is_dir() else p.read_bytes()
    return snap


class TestStatusJsonSchemaAndEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.worker = cls.enterClassContext(RotatingCliWorker())

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store_path = self.root / "forge.json"
        self.config_path = self.root / "config.json"
        self.home_dir = self.root / "loop-home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.config: dict[str, Any] = {"owner": OWNER, "repos": [REPO]}
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")
        self.forge = FakeForge(self.store_path)
        self._scoped_cli_worker: RotatingCliWorker | None = None
        self._cli_call_log: list[tuple[tuple[str, ...], int]] | None = None

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @contextlib.contextmanager
    def _use_scoped_cli_worker(
        self,
        *,
        cold_spawn: bool | None = None,
    ) -> Iterator[RotatingCliWorker]:
        """Reuse a RotatingCliWorker within a single test scope and always close it on exit."""
        worker = RotatingCliWorker(cold_spawn=cold_spawn)
        prev_worker = self._scoped_cli_worker
        self._scoped_cli_worker = worker
        try:
            yield worker
        finally:
            self._scoped_cli_worker = prev_worker
            worker.close()

    def _run_cli(
        self,
        args: list[str],
        *,
        config_path: Path | None = None,
        home_dir: Path | None = None,
    ) -> tuple[int, str, str]:
        env = {
            **scrub_hermetic_env(os.environ),
            "XXN_LOOP_HOME": str(home_dir if home_dir is not None else self.home_dir),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cli_args = [
            "--store",
            str(self.store_path),
            "--config",
            str(config_path if config_path is not None else self.config_path),
            *args,
        ]
        worker = self._scoped_cli_worker or self.worker
        proc = worker.run(cli_args, cwd=self.root, env=env)
        if self._cli_call_log is not None:
            self._cli_call_log.append((tuple(args), proc.returncode))
        return proc.returncode, proc.stdout, proc.stderr

    def _cli_status_json(self, *extra: str, config_path: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
        rc, out, err = self._run_cli(["status", "--json", *extra], config_path=config_path, home_dir=home_dir)
        self.assertEqual(rc, 0, f"status --json failed: {err}\n{out}")
        payload = json.loads(out)
        assert_valid_status_v1(payload)
        return payload

    def _cli_next_json(self, *extra: str, config_path: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
        rc, out, err = self._run_cli(["next", "--json", *extra], config_path=config_path, home_dir=home_dir)
        self.assertEqual(rc, 0, f"next --json failed: {err}\n{out}")
        return json.loads(out)

    def _call_loop_status(self, **kwargs: Any) -> dict[str, Any]:
        from xxn_lite_loop.engine import loop_status

        issues = kwargs.pop("issues", None)
        if issues is None:
            issues = self.forge.list_loop_issues([REPO], OWNER)
        cfg = kwargs.pop("config", self.config)
        res = loop_status(issues, cfg, **kwargs)
        assert_valid_status_v1(res)
        return res

    # ------------------------------------------------------------------
    # 1. Schema self-check & exports
    # ------------------------------------------------------------------

    def test_receipt_uses_stop_state_at_its_own_prefix(self) -> None:
        from xxn_lite_loop.engine import fold_issue
        from xxn_lite_loop.engine.derived import derive_issue_state

        patrol = {
            "kind": "patrol", "key": "patrol:reconcile:对账不符:1", "by": "巡检",
            "target": "write-log", "finding": "对账不符", "evidence": "缺本地日志",
        }
        receipt = {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "卡住", "reason": "缺外部凭据",
        }
        for patrol_first in (False, True):
            with self.subTest(patrol_first=patrol_first):
                ref = self.forge.create_issue(REPO, "迟到判定", "body", OWNER, ["loop"])["ref"]
                for rec in (_intake_rec(), _design_rec(1), _plan_rec(), _run_rec(), _brief_rec("3.1")):
                    _add_rec(self.forge, ref, rec)
                if patrol_first:
                    _add_rec(self.forge, ref, patrol)
                prefix = derive_issue_state(fold_issue(self.forge.get_issue(ref), OWNER))
                self.assertEqual(prefix.unit("3.1").stop_reason is not None, patrol_first)
                _add_rec(self.forge, ref, receipt)
                if not patrol_first:
                    _add_rec(self.forge, ref, patrol)
                final = fold_issue(self.forge.get_issue(ref), OWNER)
                self.assertFalse(final.corrupted)
                self.assertEqual(final.effective_latest_attempt("3.1").late_delivery, patrol_first)

    def test_mainline_conflict_probe_and_receipt_share_stuck_policy(self) -> None:
        from xxn_lite_loop.engine import compute_labels, fold_issue

        for stage, explicit, probe, stuck in (
            ("5", False, True, False),
            ("5", True, False, False),
            ("5", False, False, True),
            ("4", True, True, True),
            ("4", False, True, False),
            ("4", True, False, False),
        ):
            with self.subTest(stage=stage, explicit=explicit, probe=probe):
                ref = self.forge.create_issue(REPO, "主干冲突", "body", OWNER, ["loop"])["ref"]
                plan = _plan_rec(stages=[{"id": stage, "name": "验证或上线", "task": "检查", "done_when": ["C1"]}])
                if stage == "4":
                    plan["mainline_merge"] = True
                receipt = {
                    "kind": "receipt", "key": f"receipt:{stage}#1", "by": "阶段", "stage": stage,
                    "attempt": 1, "refs": [f"brief:{stage}#1"], "status": "卡住", "reason": "卡住",
                }
                if stage == "4" and not stuck:
                    receipt.pop("reason")
                    receipt.update(status="完成", result="通过", checks=[{"id": "C1", "ok": True, "evidence": "验证通过"}])
                if explicit:
                    receipt["mainline_conflict"] = True
                brief = _brief_rec(stage)
                if stage == "4" and not stuck:
                    from gate.scenarios.run_scenarios import FULL_DESIGN_MD
                    for te in ("TE-1", "TE-2"):
                        brief["done_when"].append({"id": te, "verify_from": ""})
                        receipt["checks"].append({"id": te, "ok": True, "evidence": "实跑|A|验证通过"})
                for rec in (_intake_rec(), _design_rec(1), plan, _run_rec(), brief, receipt, _stopped_rec(stage)):
                    _add_rec(self.forge, ref, rec)
                issue = self.forge.get_issue(ref)
                if stage == "4" and not stuck:
                    issue["body"] = FULL_DESIGN_MD
                issue["mainline_targets"] = {REPO: {"base_branch": "main", "head": "a" * 40}}
                if probe:
                    issue["mainline_merge_probe"] = {REPO: {"merge_state": "conflict"}}
                status = self._call_loop_status(issues=[issue])["issues"][0]
                self.assertEqual("unit_stuck" in {b["kind"] for b in status["blockers"]}, stuck, status["blockers"])
                self.assertEqual("loop:卡住" in compute_labels(fold_issue(issue, OWNER)), stuck)
                if not stuck:
                    self.assertEqual(loop_next([issue], self.config)["actions"][0]["topic"], "主干合并冲突")
                if stage == "5" and not stuck:
                    self.assertEqual(status["current_unit"]["status"], "waiting_confirm")

    def test_schema_file_valid_and_validator_rejects_bad_payloads(self) -> None:
        schema = load_status_v1_schema()
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(schema["properties"]["schema_version"]["const"], 1)
        self.assertIs(schema["additionalProperties"], False)

        from xxn_lite_loop.engine import (
            STATUS_SCHEMA_VERSION,
            build_issue_status,
            evaluate_all_issues,
            loop_status,
        )

        self.assertEqual(STATUS_SCHEMA_VERSION, 1)
        self.assertTrue(callable(build_issue_status))
        self.assertTrue(callable(evaluate_all_issues))
        self.assertTrue(callable(loop_status))

        valid_empty = loop_status([], self.config)
        assert_valid_status_v1(valid_empty)

        # Reject extra top-level key
        bad_extra = dict(valid_empty, extra_field=123)
        self.assertTrue(validate_against_schema(bad_extra, schema))
        # Reject wrong schema_version
        bad_ver = dict(valid_empty, schema_version=2)
        self.assertTrue(validate_against_schema(bad_ver, schema))
        # Reject negative count
        bad_neg = json.loads(json.dumps(valid_empty))
        bad_neg["summary"]["total_issues"] = -1
        self.assertTrue(validate_against_schema(bad_neg, schema))

    # ------------------------------------------------------------------
    # 2. Empty, idle, running, waiting confirm, merge confirm (pr + head)
    # ------------------------------------------------------------------

    def test_empty_and_not_started_and_running_and_host_states(self) -> None:
        # Empty repo
        st_empty = self._cli_status_json()
        nx_empty = self._cli_next_json()
        assert_status_matches_next(st_empty, nx_empty)
        self.assertEqual(st_empty["summary"]["total_issues"], 0)
        self.assertEqual(st_empty["summary"]["by_lifecycle"], {
            "未开工/已停": 0, "在跑": 0, "收尾中": 0, "复盘中": 0, "被外部关闭": 0, "已结束": 0
        })
        self.assertTrue(st_empty["summary"]["idle"])
        self.assertFalse(st_empty["summary"]["patrol_needed"])

        # Fresh issue -> 未开工/已停
        iss = self.forge.create_issue(REPO, "导出功能", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, {
            "kind": "intake", "key": "intake", "by": "搭档",
            "owner": OWNER, "source": "用户", "repos": [REPO],
            "brought": {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        })
        st_unstarted = self._cli_status_json()
        nx_unstarted = self._cli_next_json()
        assert_status_matches_next(st_unstarted, nx_unstarted)
        item0 = st_unstarted["issues"][0]
        self.assertEqual(item0["lifecycle"], "未开工/已停")
        self.assertIsNone(item0["run"])
        self.assertFalse(item0["blocked"])
        self.assertIsNone(item0["plan"])
        self.assertIsNone(item0["current_unit"])

        # Add plan + design + run=on + brief 3.1#1 running on host
        _add_rec(self.forge, ref, _design_rec(1))
        _add_rec(self.forge, ref, _plan_rec(1, [{"id": "3.1", "name": "交付1", "task": "做", "done_when": ["C1"]}]))
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _add_rec(self.forge, ref, _brief_rec("3.1", 1, branch="loopwork/team+api-1-3.1-r1"))
        fq_b = f"{ref}:brief:3.1#1"
        self.forge.set_session(fq_b, state="running")

        st_run = self._cli_status_json()
        nx_run = self._cli_next_json()
        assert_status_matches_next(st_run, nx_run)
        item = st_run["issues"][0]
        self.assertEqual(item["lifecycle"], "在跑")
        self.assertEqual(item["run"], "on")
        self.assertEqual(item["current_unit"]["id"], "3.1")
        self.assertEqual(item["current_unit"]["kind"], "stage")
        self.assertEqual(item["current_unit"]["status"], "running")
        self.assertEqual(item["current_unit"]["branch"], "loopwork/team+api-1-3.1-r1")
        self.assertEqual(len(item["active_sessions"]), 1)
        self.assertEqual(item["active_sessions"][0]["git_state"], "running")
        self.assertEqual(item["active_sessions"][0]["host_state"], "running")
        self.assertEqual(st_run["summary"]["active_session_count"], 1)
        self.assertFalse(st_run["summary"]["idle"])
        self.assertTrue(st_run["summary"]["patrol_needed"])

        # Host exited -> host_state == exited & waiting on 巡检
        self.forge.set_session(fq_b, state="exited", exit_reason="crash")
        st_exited = self._cli_status_json()
        nx_exited = self._cli_next_json()
        assert_status_matches_next(st_exited, nx_exited)
        self.assertEqual(st_exited["issues"][0]["active_sessions"][0]["host_state"], "exited")
        self.assertEqual(st_exited["issues"][0]["waiting"][0]["on"], "巡检")

        # Host missing -> host_state == missing
        st_missing = self._call_loop_status(host_sessions={})
        self.assertEqual(st_missing["issues"][0]["active_sessions"][0]["host_state"], "missing")

        # Host unavailable (H6 trusted=False) -> host_state == unknown
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cmd_status(
                argparse.Namespace(issue=None, json=True, include_ended=False),
                self.forge,
                self.config,
                host_store=_UnavailableHostStore(),
            )
        self.assertEqual(rc, 0)
        st_unk = json.loads(buf.getvalue())
        assert_valid_status_v1(st_unk)
        self.assertEqual(st_unk["issues"][0]["active_sessions"][0]["host_state"], "unknown")

    def test_inflight_design_receipt_keeps_existing_merge_question(self) -> None:
        ref = self.forge.create_issue(REPO, "在途设计与合并提问", "body", OWNER, ["loop"])["ref"]
        plan = _plan_rec(stages=[{"id": "2", "name": "规划", "task": "规划", "done_when": ["C1"]},
                                 {"id": "3.1", "name": "交付", "task": "实现", "done_when": ["C1"]}],
                         confirm={"需求设计": "开", "合并进基线": "开", "确认开工": "关"})
        unit = "3.修-B1"
        pr, head = "team/api#99", "b" * 40
        key = f"ask:合并进基线:{unit}#1:{pr_token(pr)}:{head[:8]}"
        checks = [{"id": "C1", "ok": True, "evidence": "通过"}]
        for record in (
            _intake_rec(), _design_rec(1), plan, _run_rec(), _brief_rec("2"),
            {"kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
             "refs": ["brief:2#1"], "status": "完成", "checks": checks},
            {"kind": "ask", "key": "ask:需求设计:2#1", "by": "调度", "stage": "2", "attempt": 1,
             "topic": "需求设计", "refs": ["receipt:2#1"]},
            {"kind": "confirm", "key": "confirm:ask:需求设计:2#1", "by": "用户", "stage": "2", "attempt": 1,
             "decision": "同意", "refs": ["ask:需求设计:2#1"]},
            {"kind": "problem", "key": "problem:P1:1", "by": "搭档", "stage": "", "refs": [],
             "pid": "P1", "triage": "修", "state": "待修", "baseline": "b1", "repro": "导出报错"},
            _brief_rec(unit, session="修复", problems=["P1"], branch="loopwork/team+api-1-fix-r1"),
            {"kind": "receipt", "key": f"receipt:{unit}#1", "by": "修复", "stage": unit, "attempt": 1,
             "refs": [f"brief:{unit}#1"], "status": "完成", "checks": checks, "fixes": {"P1": "修好"},
             "delivery_pr": {"pr": pr, "head": head}},
            _stopped_rec(unit),
            {"kind": "ask", "key": key, "by": "调度", "stage": unit, "attempt": 1, "topic": "合并进基线",
             "pr": pr, "head": head, "refs": [f"receipt:{unit}#1"]},
            _design_rec(2, dhash="d222"),
        ):
            _add_rec(self.forge, ref, record)
        self.forge.set_pr(ref, f"{unit}#1", pr_id=pr, head=head, repo=REPO,
                          base_branch=default_baseline_branch(self.forge.get_issue(ref)))
        issues = [self.forge.get_issue(ref)]
        inflight = {ref: {"inflight_briefs": ["brief:2#1"]}}
        for active in (True, False):
            with self.subTest(inflight=active):
                context = inflight if active else {}
                item = self._call_loop_status(issues=issues, inflight_by_issue=context)["issues"][0]
                if active:
                    self.assertEqual(item["blockers"], [])
                self.assertEqual(item["design"]["reconfirm_needed"], [] if active else ["需求设计"])
                self.assertEqual([a["key"] for a in item["unanswered_asks"]], [key] if active else [])
                self.assertEqual("loop:等您" in item["derived_labels"], active)
                actions = loop_next(issues, self.config, inflight_by_issue=context)["actions"]
                self.assertFalse(any(a.get("topic") == "合并进基线" for a in actions), actions)

    def test_waiting_confirm_with_options_recommendation_and_merge_pr_head(self) -> None:
        iss = self.forge.create_issue(REPO, "合并确认", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec())
        _add_rec(self.forge, ref, _design_rec(1))
        _add_rec(
            self.forge,
            ref,
            _plan_rec(1, confirm={"确认开工": "关", "合并进基线": "开"}),
        )
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _add_rec(self.forge, ref, _brief_rec("3.1", 1, branch="loopwork/team+api-1-3.1-r1"))
        pr_id = "team/api#99"
        head = "a1b2c3d4" + "0" * 32
        self.forge.set_pr(ref, "3.1#1", pr_id=pr_id, head=head, repo=REPO, base_branch=default_baseline_branch(iss))
        _add_rec(self.forge, ref, {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成",
            "delivery_pr": {"pr": pr_id, "head": head},
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(self.forge, ref, _stopped_rec("3.1", 1))
        ask_key = f"ask:合并进基线:3.1#1:{pr_token(pr_id)}:{head[:8]}"
        _add_rec(
            self.forge,
            ref,
            {
                "kind": "ask", "key": ask_key, "by": "调度", "stage": "3.1", "attempt": 1,
                "topic": "合并进基线", "options": ["同意", "拒绝"], "recommendation": "同意",
                "pr": pr_id, "head": head, "refs": ["receipt:3.1#1"],
            },
            body="请确认合入 PR #99",
        )
        st = self._cli_status_json()
        nx = self._cli_next_json()
        assert_status_matches_next(st, nx)
        self.assertEqual(st["summary"]["waiting_user_issues"], 1)
        item = st["issues"][0]
        self.assertEqual(item["current_unit"]["status"], "waiting_confirm")
        self.assertEqual(len(item["unanswered_asks"]), 1)
        ask_item = item["unanswered_asks"][0]
        self.assertEqual(ask_item["key"], ask_key)
        self.assertEqual(ask_item["fq_key"], f"{ref}:{ask_key}")
        self.assertEqual(ask_item["options"], ["同意", "拒绝"])
        self.assertEqual(ask_item["recommendation"], "同意")
        self.assertEqual(ask_item["pr"], pr_id)
        self.assertEqual(ask_item["head"], head)
        self.assertIn("loop:等您", item["derived_labels"])

    # ------------------------------------------------------------------
    # 3. Design reconfirm + attempt design_invalidated + redo + ineffective plans
    # ------------------------------------------------------------------

    def test_design_reconfirm_invalidation_and_redo_and_ineffective_plan(self) -> None:
        iss = self.forge.create_issue(REPO, "设计变更与redo", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec())
        _add_rec(self.forge, ref, _design_rec(1, dhash="d111", thash="t111"))
        _add_rec(
            self.forge,
            ref,
            _plan_rec(
                1,
                [
                    {"id": "2", "name": "规划", "task": "规划", "done_when": ["C1"]},
                    {"id": "3.1", "name": "交付1", "task": "开发", "done_when": ["C1"]},
                ],
                confirm={"需求设计": "开", "测试期望": "开", "确认开工": "关", "合并进基线": "关"},
            ),
        )
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        # Complete stage 2 and establish design baseline
        _add_rec(self.forge, ref, _brief_rec("2", 1))
        _add_rec(self.forge, ref, {
            "kind": "receipt", "key": "receipt:2#1", "by": "阶段", "stage": "2", "attempt": 1,
            "refs": ["brief:2#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(self.forge, ref, _stopped_rec("2", 1))
        _add_rec(self.forge, ref, {
            "kind": "ask", "key": "ask:需求设计:2#1", "by": "调度", "stage": "2", "attempt": 1,
            "topic": "需求设计", "refs": ["receipt:2#1"],
        })
        _add_rec(self.forge, ref, {
            "kind": "confirm", "key": "confirm:ask:需求设计:2#1", "by": "用户", "stage": "2", "attempt": 1,
            "decision": "同意", "refs": ["ask:需求设计:2#1"],
        })
        _add_rec(self.forge, ref, {
            "kind": "ask", "key": "ask:测试期望:2#1", "by": "调度", "stage": "2", "attempt": 1,
            "topic": "测试期望", "refs": ["receipt:2#1"],
        })
        _add_rec(self.forge, ref, {
            "kind": "confirm", "key": "confirm:ask:测试期望:2#1", "by": "用户", "stage": "2", "attempt": 1,
            "decision": "同意", "refs": ["ask:测试期望:2#1"],
        })
        # Start 3.1#1 bound to v1 design and stop it (unmerged)
        _add_rec(self.forge, ref, _brief_rec("3.1", 1, branch="loopwork/team+api-1-3.1-r1"))
        _add_rec(self.forge, ref, {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(self.forge, ref, _stopped_rec("3.1", 1))
        # Partner updates design v2 changing design_hash -> triggers design_reconfirm blocker
        _add_rec(self.forge, ref, _design_rec(2, dhash="d222", thash="t111"))

        st_reconf = self._cli_status_json()
        nx_reconf = self._cli_next_json()
        assert_status_matches_next(st_reconf, nx_reconf)
        item_r = st_reconf["issues"][0]
        self.assertTrue(item_r["blocked"])
        self.assertIn("design_reconfirm", [b["kind"] for b in item_r["blockers"]])
        self.assertEqual(item_r["design"]["reconfirm_needed"], ["需求设计"])
        self.assertTrue(item_r["design"]["baseline_established"])

        # User confirms design v2 -> 3.1#1 becomes design_invalidated=True!
        _add_rec(self.forge, ref, {
            "kind": "ask", "key": "ask:需求设计:design:v2", "by": "调度", "stage": "",
            "topic": "需求设计", "refs": ["design:v2"],
        })
        _add_rec(self.forge, ref, {
            "kind": "confirm", "key": "confirm:ask:需求设计:design:v2", "by": "用户", "stage": "",
            "decision": "同意", "refs": ["ask:需求设计:design:v2"],
        })
        st_inv = self._cli_status_json()
        nx_inv = self._cli_next_json()
        assert_status_matches_next(st_inv, nx_inv)
        item_i = st_inv["issues"][0]
        self.assertEqual(item_i["design"]["reconfirm_needed"], [])
        self.assertTrue(item_i["current_unit"]["design_invalidated"])
        self.assertEqual(item_i["current_unit"]["status"], "pending_open")

        # Add redo plan v2 + ineffective downgrade plan v3
        _add_rec(
            self.forge,
            ref,
            _plan_rec(
                2,
                [
                    {"id": "2", "name": "规划", "task": "规划", "done_when": ["C1"]},
                    {"id": "3.1", "name": "交付1", "task": "开发", "done_when": ["C1"]},
                ],
                tier="定型",
                redo=["3.1"],
            ),
        )
        _add_rec(
            self.forge,
            ref,
            _plan_rec(
                3,
                [
                    {"id": "2", "name": "规划", "task": "规划", "done_when": ["C1"]},
                    {"id": "3.1", "name": "交付1", "task": "开发", "done_when": ["C1"]},
                ],
                tier="直行",
            ),
        )
        st_redo = self._cli_status_json()
        nx_redo = self._cli_next_json()
        assert_status_matches_next(st_redo, nx_redo)
        item_rd = st_redo["issues"][0]
        self.assertEqual(item_rd["plan"]["version"], 2)
        self.assertEqual(item_rd["plan"]["redo"], ["3.1"])
        self.assertEqual(len(item_rd["plan"]["ineffective_plans"]), 1)
        self.assertEqual(item_rd["plan"]["ineffective_plans"][0]["version"], 3)
        self.assertEqual(item_rd["history"]["redo_units"], ["3.1"])
        self.assertEqual(item_rd["history"]["plan_versions"], 3)
        s31 = [s for s in item_rd["stages"] if s["id"] == "3.1"][0]
        self.assertTrue(s31["redo_cutoff"])

    # ------------------------------------------------------------------
    # 4. All blocker kinds coverage
    # ------------------------------------------------------------------

    def _run_all_blocker_kinds_matrix(
        self,
        *,
        cold_spawn: bool | None = None,
    ) -> tuple[list[tuple[tuple[str, ...], int]], list[tuple[tuple[str, ...], int]], RotatingCliWorker, Any]:
        expected_calls: list[tuple[tuple[str, ...], int]] = []
        observed_calls: list[tuple[tuple[str, ...], int]] = []
        worker_proc: Any = None
        prev_log = self._cli_call_log
        self._cli_call_log = observed_calls
        try:
            with self._use_scoped_cli_worker(cold_spawn=cold_spawn) as worker:
                # 4a. corrupted_record
                i_cor = self.forge.create_issue(REPO, "坏记录", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_cor["ref"], _intake_rec())
                self.forge.add_comment(i_cor["ref"], "<!-- loop:v1\n{not json}\n-->", author=OWNER)
                st = self._cli_status_json("--issue", i_cor["ref"])
                nx = self._cli_next_json("--issue", i_cor["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_cor["ref"]), 0), (("next", "--json", "--issue", i_cor["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("corrupted_record", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4b. external_close
                i_ext = self.forge.create_issue(REPO, "外部关单", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_ext["ref"], _intake_rec())
                self.forge.update_issue(i_ext["ref"], state="closed", closed_at=TS)
                st = self._cli_status_json("--issue", i_ext["ref"])
                nx = self._cli_next_json("--issue", i_ext["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_ext["ref"]), 0), (("next", "--json", "--issue", i_ext["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertEqual(st["issues"][0]["lifecycle"], "被外部关闭")
                self.assertIn("external_close", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4c. host_contradiction
                i_hc = self.forge.create_issue(REPO, "宿主矛盾", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_hc["ref"], _intake_rec())
                _add_rec(self.forge, i_hc["ref"], _plan_rec(1))
                _add_rec(self.forge, i_hc["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                self.forge.set_session(f"{i_hc['ref']}:brief:3.1#1", state="running")
                st = self._cli_status_json("--issue", i_hc["ref"])
                nx = self._cli_next_json("--issue", i_hc["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_hc["ref"]), 0), (("next", "--json", "--issue", i_hc["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("host_contradiction", [b["kind"] for b in st["issues"][0]["blockers"]])
                self.forge.set_session(f"{i_hc['ref']}:brief:3.1#1", state="exited")

                # 4d. reconcile_mismatch (patrol & bell)
                i_rm = self.forge.create_issue(REPO, "对账不符", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_rm["ref"], _intake_rec())
                _add_rec(self.forge, i_rm["ref"], _plan_rec(1))
                _add_rec(self.forge, i_rm["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                _add_rec(self.forge, i_rm["ref"], {
                    "kind": "patrol", "key": "patrol:reconcile:对账不符:1", "by": "巡检",
                    "target": "write-log", "finding": "对账不符", "evidence": "缺本地日志",
                })
                st = self._cli_status_json("--issue", i_rm["ref"])
                nx = self._cli_next_json("--issue", i_rm["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_rm["ref"]), 0), (("next", "--json", "--issue", i_rm["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("reconcile_mismatch", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4e. merge_evidence
                i_me = self.forge.create_issue(REPO, "合并证据异常", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_me["ref"], _intake_rec())
                _add_rec(self.forge, i_me["ref"], _design_rec(1))
                _add_rec(self.forge, i_me["ref"], _plan_rec(1))
                _add_rec(self.forge, i_me["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                _add_rec(self.forge, i_me["ref"], _brief_rec("3.1", 1, branch="loopwork/team+api-5-3.1-r1"))
                _add_rec(self.forge, i_me["ref"], {
                    "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
                })
                _add_rec(self.forge, i_me["ref"], _stopped_rec("3.1", 1))
                self.forge.set_pr(i_me["ref"], "3.1#1", pr_id="team/api#55", head="b" * 40, error="找到多个匹配 PR")
                st = self._cli_status_json("--issue", i_me["ref"])
                nx = self._cli_next_json("--issue", i_me["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_me["ref"]), 0), (("next", "--json", "--issue", i_me["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("merge_evidence", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4f. stop_fail
                i_sf = self.forge.create_issue(REPO, "停会话失败", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_sf["ref"], _intake_rec())
                _add_rec(self.forge, i_sf["ref"], _design_rec(1))
                _add_rec(self.forge, i_sf["ref"], _plan_rec(1))
                _add_rec(self.forge, i_sf["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                _add_rec(self.forge, i_sf["ref"], _brief_rec("3.1", 1))
                self.forge.set_session(f"{i_sf['ref']}:brief:3.1#1", state="running")
                _add_rec(self.forge, i_sf["ref"], {
                    "kind": "bell", "key": f"bell:stop-fail:{i_sf['ref']}:3.1#1", "by": "调度",
                    "stage": "3.1", "attempt": 1, "to": "搭档", "for": f"stop-fail:{i_sf['ref']}:3.1#1",
                    "refs": ["brief:3.1#1"],
                })
                st = self._cli_status_json("--issue", i_sf["ref"])
                nx = self._cli_next_json("--issue", i_sf["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_sf["ref"]), 0), (("next", "--json", "--issue", i_sf["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("stop_fail", [b["kind"] for b in st["issues"][0]["blockers"]])
                self.assertTrue(st["issues"][0]["active_sessions"][0]["stop_fail"])
                self.assertEqual(st["issues"][0]["current_unit"]["status"], "blocked")

                # 4g. missing_plan
                i_mp = self.forge.create_issue(REPO, "缺路线", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_mp["ref"], _intake_rec())
                _add_rec(self.forge, i_mp["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                st = self._cli_status_json("--issue", i_mp["ref"])
                nx = self._cli_next_json("--issue", i_mp["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_mp["ref"]), 0), (("next", "--json", "--issue", i_mp["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("missing_plan", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4h. review_limit_locked
                i_rl = self.forge.create_issue(REPO, "评审上限锁死", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_rl["ref"], _intake_rec())
                _add_rec(self.forge, i_rl["ref"], _design_rec(1))
                _add_rec(self.forge, i_rl["ref"], _plan_rec(1, review_limit=1))
                _add_rec(self.forge, i_rl["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                _add_rec(self.forge, i_rl["ref"], _brief_rec("3.1", 1))
                _add_rec(self.forge, i_rl["ref"], {
                    "kind": "review", "key": "review:3.1#1-r1", "by": "阶段", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "round": 1, "pass": False, "blocking": 2,
                })
                _add_rec(self.forge, i_rl["ref"], {
                    "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "status": "卡住", "reason": "评审未过",
                })
                _add_rec(self.forge, i_rl["ref"], _stopped_rec("3.1", 1))
                st = self._cli_status_json("--issue", i_rl["ref"])
                nx = self._cli_next_json("--issue", i_rl["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_rl["ref"]), 0), (("next", "--json", "--issue", i_rl["ref"]), 0)])
                assert_status_matches_next(st, nx)
                kinds = [b["kind"] for b in st["issues"][0]["blockers"]]
                self.assertIn("review_limit_locked", kinds)
                self.assertEqual(st["issues"][0]["history"]["review_rounds"], 1)
                self.assertEqual(st["issues"][0]["history"]["review_blocking_rounds"], 1)

                # 4i. unit_stuck
                i_sk = self.forge.create_issue(REPO, "单元卡住", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_sk["ref"], _intake_rec())
                _add_rec(self.forge, i_sk["ref"], _design_rec(1))
                _add_rec(self.forge, i_sk["ref"], _plan_rec(1))
                _add_rec(self.forge, i_sk["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                _add_rec(self.forge, i_sk["ref"], _brief_rec("3.1", 1))
                _add_rec(self.forge, i_sk["ref"], {
                    "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
                    "refs": ["brief:3.1#1"], "status": "卡住", "reason": "缺外部凭据",
                })
                _add_rec(self.forge, i_sk["ref"], _stopped_rec("3.1", 1))
                st = self._cli_status_json("--issue", i_sk["ref"])
                nx = self._cli_next_json("--issue", i_sk["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_sk["ref"]), 0), (("next", "--json", "--issue", i_sk["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("unit_stuck", [b["kind"] for b in st["issues"][0]["blockers"]])

                # 4j. unrecognized_state (simulate an active unrecognized ruling unit)
                i_ur = self.forge.create_issue(REPO, "认不出状态", "body", OWNER, ["loop"])
                _add_rec(self.forge, i_ur["ref"], _intake_rec())
                _add_rec(self.forge, i_ur["ref"], _design_rec(1))
                _add_rec(self.forge, i_ur["ref"], _plan_rec(1))
                _add_rec(self.forge, i_ur["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
                ru_id = "裁决:认不出:deadbeef"
                _add_rec(self.forge, i_ur["ref"], _brief_rec(ru_id, 1, session="裁决"))
                self.forge.set_session(f"{i_ur['ref']}:brief:{ru_id}#1", state="running")
                st = self._cli_status_json("--issue", i_ur["ref"])
                nx = self._cli_next_json("--issue", i_ur["ref"])
                expected_calls.extend([(("status", "--json", "--issue", i_ur["ref"]), 0), (("next", "--json", "--issue", i_ur["ref"]), 0)])
                assert_status_matches_next(st, nx)
                self.assertIn("unrecognized_state", [b["kind"] for b in st["issues"][0]["blockers"]])
                self.assertEqual(st["issues"][0]["current_unit"]["id"], ru_id)
                self.assertEqual(st["issues"][0]["current_unit"]["kind"], "ruling")
                worker_proc = worker._proc
        finally:
            self._cli_call_log = prev_log
        return expected_calls, observed_calls, worker, worker_proc

    def test_all_blocker_kinds(self) -> None:
        expected_calls, observed_calls, worker, worker_proc = self._run_all_blocker_kinds_matrix()
        self.assertEqual(len(observed_calls), 20)
        self.assertEqual(observed_calls, expected_calls)
        self.assertEqual(worker.total_runs, 20)
        self.assertIsNone(self._scoped_cli_worker)
        self.assertIsNone(worker._proc)
        if not worker.cold_spawn:
            self.assertIsNotNone(worker.last_pid)
            self.assertIsNotNone(worker_proc)
            self.assertIsNotNone(worker_proc.poll(), "Scoped RotatingCliWorker subprocess must exit cleanly")

    # ------------------------------------------------------------------
    # 5. Fix batch, problems summary, closing, retro, ended & filters
    # ------------------------------------------------------------------

    def test_fix_batch_problems_closing_retro_and_ended_queries(self) -> None:
        iss = self.forge.create_issue(REPO, "修复与复盘", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec())
        _add_rec(self.forge, ref, _design_rec(1))
        _add_rec(
            self.forge,
            ref,
            _plan_rec(
                1,
                [
                    {"id": "3.1", "name": "交付1", "task": "开发", "done_when": ["C1"]},
                    {"id": "4", "name": "环境验证", "task": "验证", "done_when": ["C1"]},
                ],
                retro=True,
                follow_group="grp-1",
            ),
        )
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        # Complete & merge 3.1#1
        _add_rec(self.forge, ref, _brief_rec("3.1", 1, branch="loopwork/team+api-1-3.1-r1"))
        _add_rec(self.forge, ref, {
            "kind": "receipt", "key": "receipt:3.1#1", "by": "阶段", "stage": "3.1", "attempt": 1,
            "refs": ["brief:3.1#1"], "status": "完成", "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        })
        _add_rec(self.forge, ref, _stopped_rec("3.1", 1))
        pr_id = "team/api#10"
        head = "c" * 40
        base = default_baseline_branch(iss)
        self.forge.set_pr(ref, "3.1#1", pr_id=pr_id, head=head, repo=REPO, base_branch=base)
        _add_rec(self.forge, ref, {
            "kind": "confirm", "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{head[:8]}",
            "by": "偏好", "stage": "3.1", "attempt": 1, "refs": ["receipt:3.1#1"],
            "topic": "合并进基线", "decision": "同意", "pr": pr_id, "head": head,
        })
        self.forge.mark_pr_merged(ref, "3.1#1", pr_id=pr_id, head=head, repo=REPO, base_branch=base)

        # Stage 4 finds P1(修/待修) and P2(不修/关闭)
        _add_rec(self.forge, ref, _brief_rec("4", 1))
        _add_rec(self.forge, ref, {
            "kind": "problem", "key": "problem:P1:1", "by": "阶段", "stage": "4", "attempt": 1,
            "refs": ["brief:4#1"], "pid": "P1", "triage": "修", "state": "待修", "baseline": "b1", "repro": "导出报错",
        })
        _add_rec(self.forge, ref, {
            "kind": "problem", "key": "problem:P2:1", "by": "阶段", "stage": "4", "attempt": 1,
            "refs": ["brief:4#1"], "pid": "P2", "triage": "不修", "state": "关闭", "baseline": "b1", "repro": "非阻塞",
        })
        _add_rec(self.forge, ref, {
            "kind": "receipt", "key": "receipt:4#1", "by": "阶段", "stage": "4", "attempt": 1,
            "refs": ["brief:4#1"], "status": "完成", "result": "有问题",
            "checks": [{"id": "C1", "ok": True, "evidence": "found P1"}],
        })
        _add_rec(self.forge, ref, _stopped_rec("4", 1))
        _add_rec(
            self.forge,
            ref,
            _brief_rec(
                "3.修-B1",
                1,
                session="修复",
                branch="loopwork/team+api-1-修B1-r1",
                problems=["P1"],
                workdir={REPO: "~/.xxn-loop/work/team+api-1/3.修-B1#1/team+api/"},
            ),
        )
        self.forge.set_session(f"{ref}:brief:3.修-B1#1", state="running")
        _add_rec(self.forge, ref, {"kind": "follow", "key": "follow:开始:1", "by": "搭档", "action": "开始", "group": "grp-1"})
        _add_rec(self.forge, ref, _brief_rec("跟进", 1, session="跟进", refs=["follow:开始:1"]))
        self.forge.set_session(f"{ref}:brief:跟进#1", state="running")
        _add_rec(self.forge, ref, {"kind": "follow", "key": "follow:摘要:c1", "by": "跟进", "stage": "跟进", "attempt": 1, "action": "摘要", "group": "grp-1", "cursor": "c1", "refs": ["brief:跟进#1"]})
        _add_rec(self.forge, ref, {"kind": "follow", "key": "follow:新承诺:c2", "by": "跟进", "stage": "跟进", "attempt": 1, "action": "新承诺", "group": "grp-1", "cursor": "c2", "refs": ["brief:跟进#1"]})

        st_fix = self._cli_status_json()
        nx_fix = self._cli_next_json()
        assert_status_matches_next(st_fix, nx_fix)
        it_f = st_fix["issues"][0]
        self.assertEqual(it_f["current_unit"]["id"], "3.修-B1")
        self.assertEqual(it_f["current_unit"]["kind"], "fix_batch")
        self.assertEqual(it_f["current_unit"]["status"], "running")
        self.assertIsInstance(it_f["current_unit"]["workdir"], dict)
        self.assertEqual(it_f["history"]["follow"], {
            "active": True,
            "group": "grp-1",
            "summaries_count": 1,
            "commitments_count": 1,
        })
        self.assertEqual([p["pid"] for p in it_f["open_problems"]], ["P1"])
        self.assertEqual(it_f["problems_summary"], {
            "total": 2,
            "open": 1,
            "by_triage": {"修": 1, "不修": 1, "有争议": 0, "改设计": 0},
            "by_state": {"待修": 1, "已修": 0, "已复测": 0, "关闭": 1},
        })
        self.assertEqual(len(it_f["history"]["merged_prs"]), 1)
        self.assertEqual(it_f["history"]["merged_prs"][0]["unit_attempt"], "3.1#1")

        # Close(暂停) -> 收尾中 (current_unit is None)
        _add_rec(self.forge, ref, {
            "kind": "close", "key": "close:1", "by": "搭档",
            "result": "暂停", "reason": "先暂停进入复盘", "at_stage": "4",
        })
        st_closing = self._cli_status_json()
        nx_closing = self._cli_next_json()
        assert_status_matches_next(st_closing, nx_closing)
        it_c = st_closing["issues"][0]
        self.assertEqual(it_c["lifecycle"], "收尾中")
        self.assertIsNone(it_c["current_unit"])
        self.assertEqual(it_c["closed"]["result"], "暂停")
        self.assertEqual(it_c["closed"]["at_stage"], "4")

        # Finish A4 step 1+2+3 -> 复盘中
        _add_rec(self.forge, ref, _stopped_rec("3.修-B1", 1))
        self.forge.set_session(f"{ref}:brief:3.修-B1#1", state="exited")
        _add_rec(self.forge, ref, {"kind": "follow", "key": "follow:停:2", "by": "调度", "action": "停", "group": "grp-1", "refs": ["brief:跟进#1"]})
        _add_rec(self.forge, ref, _stopped_rec("跟进", 1))
        self.forge.set_session(f"{ref}:brief:跟进#1", state="exited")
        self.forge.update_issue(ref, state="closed", closed_at=TS, labels=["loop", "loop:待复盘"])
        st_retro = self._cli_status_json()
        nx_retro = self._cli_next_json()
        assert_status_matches_next(st_retro, nx_retro)
        it_rt = st_retro["issues"][0]
        self.assertEqual(it_rt["lifecycle"], "复盘中")
        self.assertEqual(it_rt["current_unit"]["id"], "6")
        self.assertEqual(it_rt["current_unit"]["kind"], "retro")
        self.assertEqual(it_rt["current_unit"]["status"], "pending_open")

        # Mark loop:已结束 -> excluded by default, returned by --issue and --include-ended
        self.forge.update_issue(ref, labels=["loop", "loop:已结束"])
        st_default = self._cli_status_json()
        self.assertEqual(st_default["summary"]["total_issues"], 0)
        self.assertEqual(st_default["issues"], [])

        st_by_issue = self._cli_status_json("--issue", ref)
        self.assertEqual(st_by_issue["filter"], {"issue": ref, "include_ended": False})
        self.assertEqual(st_by_issue["summary"]["total_issues"], 1)
        self.assertEqual(st_by_issue["summary"]["by_lifecycle"]["已结束"], 1)
        self.assertTrue(st_by_issue["summary"]["idle"])
        self.assertFalse(st_by_issue["summary"]["patrol_needed"])
        self.assertIsNone(st_by_issue["issues"][0]["current_unit"])
        self.assertFalse(st_by_issue["issues"][0]["blocked"])

        st_inc = self._cli_status_json("--include-ended")
        self.assertEqual(st_inc["filter"], {"issue": None, "include_ended": True})
        self.assertEqual(st_inc["summary"]["total_issues"], 1)
        self.assertEqual(st_inc["issues"][0]["issue"], ref)
        self.assertEqual(st_inc["issues"][0]["lifecycle"], "已结束")

    # ------------------------------------------------------------------
    # 6. Isolation, concurrency quota, corrupt write-log, single read,
    #    zero personal config, zero disk side-effects, legacy & protocol compat
    # ------------------------------------------------------------------

    def test_isolation_concurrency_quota_and_issue_filter(self) -> None:
        # Other owner & non-loop issues must never leak
        other_iss = self.forge.create_issue(REPO, "别人的需求", "body", "bob", ["loop"])
        non_loop = self.forge.create_issue(REPO, "非loop需求", "body", OWNER, ["bug"])

        # Two owned active issues with max_mainline_sessions = 1 (via personal preferences.yaml)
        (self.home_dir / "preferences.yaml").write_text(
            "concurrency:\n  max_mainline_sessions: 1\n",
            encoding="utf-8",
        )

        iss1 = self.forge.create_issue(REPO, "需求1", "body", OWNER, ["loop"])
        iss2 = self.forge.create_issue(REPO, "需求2", "body", OWNER, ["loop"])
        for iss in (iss1, iss2):
            _add_rec(self.forge, iss["ref"], _intake_rec())
            _add_rec(self.forge, iss["ref"], _design_rec(1))
            _add_rec(self.forge, iss["ref"], _plan_rec(1))
            _add_rec(self.forge, iss["ref"], {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"})
        _add_rec(self.forge, iss2["ref"], {
            "kind": "confirm", "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1", "by": "偏好", "stage": "3.1",
            "decision": "同意", "refs": ["plan:v1"],
        })
        _add_rec(self.forge, iss1["ref"], _brief_rec("3.1", 1))
        self.forge.set_session(f"{iss1['ref']}:brief:3.1#1", state="running")

        st_all = self._cli_status_json()
        nx_all = self._cli_next_json()
        assert_status_matches_next(st_all, nx_all)
        refs = [i["issue"] for i in st_all["issues"]]
        self.assertEqual(refs, [iss1["ref"], iss2["ref"]])
        self.assertNotIn(other_iss["ref"], refs)
        self.assertNotIn(non_loop["ref"], refs)

        # iss2 must be queued ("等名额") both in global status AND when filtered by --issue!
        it2_all = [i for i in st_all["issues"] if i["issue"] == iss2["ref"]][0]
        self.assertTrue(any(w["why"] == "等名额" for w in it2_all["waiting"]), it2_all["waiting"])

        st_only2 = self._cli_status_json("--issue", iss2["ref"])
        nx_only2 = self._cli_next_json("--issue", iss2["ref"])
        assert_status_matches_next(st_only2, nx_only2)
        self.assertEqual(len(st_only2["issues"]), 1)
        self.assertTrue(any(w["why"] == "等名额" for w in st_only2["issues"][0]["waiting"]))

        # Filtering other owner / non-loop returns empty issues list
        st_other = self._cli_status_json("--issue", other_iss["ref"])
        self.assertEqual(st_other["issues"], [])
        st_nonloop = self._cli_status_json("--issue", non_loop["ref"])
        self.assertEqual(st_nonloop["issues"], [])

    def test_corrupt_write_log_single_read_zero_personal_config_zero_writes_legacy_and_protocol(self) -> None:
        iss1 = self.forge.create_issue(REPO, "只读测试1", "body", OWNER, ["loop"])
        iss2 = self.forge.create_issue(REPO, "只读测试2", "body", OWNER, ["loop"])
        _add_rec(self.forge, iss1["ref"], _intake_rec())
        _add_rec(self.forge, iss2["ref"], _intake_rec())
        _add_rec(self.forge, iss1["ref"], _plan_rec(1))
        _add_rec(self.forge, iss2["ref"], _plan_rec(1))
        self.forge.update_issue(iss2["ref"], state="closed", closed_at=TS, labels=["loop", "loop:已结束"])

        # 1) Corrupt interior line in write-log.jsonl -> status --json fails closed (rc=1, matching loop next),
        #    NEVER silently drops local dedup evidence to misreport a valid duplicate receipt as corrupted_record;
        #    while trailing half-line truncation still succeeds (rc=0) and legacy `loop status` remains rc=0.
        wl_path = self.home_dir / "write-log.jsonl"
        wl_path.write_text(
            '{"issue": "team/api#1", "comment_id": 1}\n'
            "{CORRUPT INTERIOR LINE\n"
            '{"issue": "team/api#1", "comment_id": 2}\n',
            encoding="utf-8",
        )
        rc_bad, out_bad, err_bad = self._run_cli(["status", "--json", "--include-ended"])
        self.assertEqual(rc_bad, 1, f"status --json must fail closed on interior corrupt write-log: {out_bad}\n{err_bad}")
        self.assertEqual(out_bad.strip(), "")
        self.assertIn("已损坏", err_bad)
        rc_nx_bad, _, err_nx_bad = self._run_cli(["next", "--json"])
        self.assertEqual(rc_nx_bad, 1)
        self.assertIn("已损坏", err_nx_bad)

        # Legacy `loop status` (without --json) still tolerates interior corrupt write-log
        rc_leg_bad, out_leg_bad, err_leg_bad = self._run_cli(["status"])
        self.assertEqual(rc_leg_bad, 0, err_leg_bad)
        self.assertIsInstance(json.loads(out_leg_bad), list)

        # Trailing half-line (incomplete last line without newline) is tolerated cleanly by status --json
        wl_path.write_text(
            '{"issue": "team/api#1", "comment_id": 1}\n'
            '{"issue": "team/api#1", "comment_id": 2',
            encoding="utf-8",
        )
        st_trailing = self._cli_status_json("--include-ended")
        self.assertEqual(st_trailing["summary"]["total_issues"], 2)

        # Clean write-log for remaining checks
        wl_path.write_text('{"issue": "team/api#1", "comment_id": 1}\n', encoding="utf-8")

        # 2) Single write-log read across multiple issues
        wl_counter = _CountingWriteLog(wl_path)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cmd_status(
                argparse.Namespace(issue=None, json=True, include_ended=True),
                FakeForge(self.store_path),
                self.config,
                write_log=wl_counter,
            )
        self.assertEqual(rc, 0)
        assert_valid_status_v1(json.loads(buf.getvalue()))
        self.assertEqual(wl_counter.read_calls, 1)

        # 3) Zero personal config + empty XXN_LOOP_HOME + zero disk writes
        empty_home = self.root / "completely-empty-home"
        min_cfg = self.root / "min-config.json"
        min_cfg.write_text(json.dumps({"owner": OWNER, "repos": [REPO]}), encoding="utf-8")
        pre_store = self.store_path.read_bytes()
        pre_home = _snapshot_tree(empty_home)
        pre_root_files = sorted(p.name for p in self.root.iterdir())

        st_min = self._cli_status_json("--include-ended", config_path=min_cfg, home_dir=empty_home)
        self.assertEqual(st_min["summary"]["total_issues"], 2)
        self.assertEqual(self.store_path.read_bytes(), pre_store)
        self.assertEqual(_snapshot_tree(empty_home), pre_home)
        self.assertFalse(empty_home.exists(), "Read-only status --json must not create XXN_LOOP_HOME")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), pre_root_files)

        # 4) Legacy `loop status` (without --json) and Namespace without json/include_ended attrs
        rc_leg, out_leg, err_leg = self._run_cli(["status"])
        self.assertEqual(rc_leg, 0, err_leg)
        leg_list = json.loads(out_leg)
        self.assertIsInstance(leg_list, list)
        self.assertEqual(len(leg_list), 1)
        self.assertEqual(leg_list[0]["issue"], iss1["ref"])

        buf_ns = io.StringIO()
        with redirect_stdout(buf_ns):
            rc_ns = cmd_status(argparse.Namespace(issue=None), FakeForge(self.store_path), self.config)
        self.assertEqual(rc_ns, 0)
        self.assertIsInstance(json.loads(buf_ns.getvalue()), list)

        # 5) Minimal Forge Protocol compatibility (no include_ended kwarg, no list_all_issues)
        proto_forge = _MinimalProtocolForge(FakeForge(self.store_path), self.root)
        # Normal list (include_ended=False) succeeds
        buf_p0 = io.StringIO()
        with redirect_stdout(buf_p0):
            rc_p0 = cmd_status(
                argparse.Namespace(issue=None, json=True, include_ended=False),
                proto_forge,
                self.config,
            )
        self.assertEqual(rc_p0, 0)
        st_p0 = json.loads(buf_p0.getvalue())
        assert_valid_status_v1(st_p0)
        self.assertEqual([i["issue"] for i in st_p0["issues"]], [iss1["ref"]])

        # --include-ended uses Forge Protocol list_loop_issues(..., include_ended=True) directly
        buf_p1 = io.StringIO()
        with redirect_stdout(buf_p1):
            rc_p1 = cmd_status(
                argparse.Namespace(issue=None, json=True, include_ended=True),
                proto_forge,
                self.config,
            )
        self.assertEqual(rc_p1, 0)
        st_p1 = json.loads(buf_p1.getvalue())
        assert_valid_status_v1(st_p1)
        self.assertEqual({i["issue"] for i in st_p1["issues"]}, {iss1["ref"], iss2["ref"]})

        # Explicit --issue on ended issue still works via get_issue on minimal Forge Protocol!
        buf_p2 = io.StringIO()
        with redirect_stdout(buf_p2):
            rc_p2 = cmd_status(
                argparse.Namespace(issue=iss2["ref"], json=True, include_ended=False),
                proto_forge,
                self.config,
            )
        self.assertEqual(rc_p2, 0)
        st_p2 = json.loads(buf_p2.getvalue())
        assert_valid_status_v1(st_p2)
        self.assertEqual([i["issue"] for i in st_p2["issues"]], [iss2["ref"]])
        self.assertEqual(st_p2["issues"][0]["lifecycle"], "已结束")

    def test_r1_regressions_list_workdir_paused_merge_design_missing_and_readonly_faults(self) -> None:
        # --- R1-B1: Legacy brief with list-typed workdir validates against Schema v1 ---
        iss_wd = self.forge.create_issue(REPO, "R1-B1-列表目录", "body", OWNER, ["loop"])
        ref_wd = iss_wd["ref"]
        _add_rec(self.forge, ref_wd, _intake_rec())
        _add_rec(self.forge, ref_wd, _design_rec(1))
        _add_rec(
            self.forge,
            ref_wd,
            _plan_rec(1, stages=[{"id": "3.1", "name": "交付 1", "task": "交付实现", "done_when": ["C1"]}], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
        )
        _add_rec(self.forge, ref_wd, _run_rec("on"))
        list_workdir = ["~/.xxn-loop/work/team+api-1/3.1#1/team+api/", "~/.xxn-loop/work/team+api-1/3.1#1/team+web/"]
        _add_rec(
            self.forge,
            ref_wd,
            {
                "v": 1,
                "kind": "brief",
                "key": "brief:3.1#1",
                "by": "调度",
                "stage": "3.1",
                "attempt": 1,
                "refs": [],
                "at": TS,
                "title": "R1-B1-列表目录·交付 1",
                "session": "阶段",
                "workdir": list_workdir,
                "branch": "loopwork/team+api-1-3.1-r1",
                "done_when": ["C1"],
            },
        )
        self.forge.register_session(f"{ref_wd}:brief:3.1#1")
        st_wd = self._cli_status_json("--issue", ref_wd)
        self.assertEqual(st_wd["issues"][0]["current_unit"]["workdir"], list_workdir)
        self.assertEqual(st_wd["issues"][0]["active_sessions"][0]["workdir"], list_workdir)

        # --- R1-B2: Paused (run=off) or external_close after merge confirm must NOT report ready_to_merge ---
        iss_mg = self.forge.create_issue(REPO, "R1-B2-暂停与外部关单不报可合并", "body", OWNER, ["loop"])
        ref_mg = iss_mg["ref"]
        _add_rec(self.forge, ref_mg, _intake_rec())
        _add_rec(self.forge, ref_mg, _design_rec(1))
        _add_rec(
            self.forge,
            ref_mg,
            _plan_rec(1, stages=[{"id": "3.1", "name": "交付 1", "task": "交付实现", "done_when": ["C1"]}], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
        )
        _add_rec(self.forge, ref_mg, _run_rec("on"))
        _add_rec(
            self.forge,
            ref_mg,
            {
                "v": 1,
                "kind": "brief",
                "key": "brief:3.1#1",
                "by": "调度",
                "stage": "3.1",
                "attempt": 1,
                "refs": [],
                "at": TS,
                "title": "R1-B2·交付 1",
                "session": "阶段",
                "workdir": "~/.xxn-loop/work/team+api-2/3.1#1/team+api/",
                "branch": "loopwork/team+api-2-3.1-r1",
                "done_when": ["C1"],
            },
        )
        _add_rec(
            self.forge,
            ref_mg,
            {
                "v": 1,
                "kind": "receipt",
                "key": "receipt:3.1#1",
                "by": "阶段",
                "stage": "3.1",
                "attempt": 1,
                "refs": ["brief:3.1#1"],
                "at": TS,
                "status": "完成",
                "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
            },
        )
        _add_rec(
            self.forge,
            ref_mg,
            {
                "v": 1,
                "kind": "stopped",
                "key": "stopped:brief:3.1#1",
                "by": "调度",
                "stage": "3.1",
                "attempt": 1,
                "brief": "brief:3.1#1",
                "reason": "done",
                "refs": ["brief:3.1#1"],
                "at": TS,
            },
        )
        head_sha = "abcdef1234567890"
        pr_id = "team/api#88"
        self.forge.set_pr(
            ref_mg,
            "3.1#1",
            pr_id=pr_id,
            repo=REPO,
            head=head_sha,
            base_branch=default_baseline_branch(iss_mg),
            required_ci={"build": "pass"},
        )
        _add_rec(
            self.forge,
            ref_mg,
            {
                "v": 1,
                "kind": "confirm",
                "key": f"confirm:自动:合并进基线:3.1#1:{pr_token(pr_id)}:{head_sha[:8]}",
                "by": "偏好",
                "stage": "3.1",
                "attempt": 1,
                "refs": ["receipt:3.1#1"],
                "at": TS,
                "decision": "同意",
                "answer": "按个人偏好自动通过",
                "pr": pr_id,
                "head": head_sha,
            },
        )
        # Positive control while running -> ready_to_merge
        st_mg_on = self._cli_status_json("--issue", ref_mg)
        assert_status_matches_next(st_mg_on, self._cli_next_json("--issue", ref_mg))
        self.assertEqual(st_mg_on["issues"][0]["current_unit"]["status"], "ready_to_merge")

        # After run=off -> NOT ready_to_merge
        _add_rec(self.forge, ref_mg, _run_rec("off", seq=2))
        st_mg_off = self._cli_status_json("--issue", ref_mg)
        assert_status_matches_next(st_mg_off, self._cli_next_json("--issue", ref_mg))
        self.assertEqual(st_mg_off["issues"][0]["lifecycle"], "未开工/已停")
        self.assertNotEqual(st_mg_off["issues"][0]["current_unit"]["status"], "ready_to_merge")

        # After external close -> blocked, NOT ready_to_merge
        self.forge.update_issue(ref_mg, state="closed", closed_at=TS)
        st_mg_ext = self._cli_status_json("--issue", ref_mg)
        assert_status_matches_next(st_mg_ext, self._cli_next_json("--issue", ref_mg))
        self.assertEqual(st_mg_ext["issues"][0]["lifecycle"], "被外部关闭")
        self.assertEqual(st_mg_ext["issues"][0]["current_unit"]["status"], "blocked")

        # --- R1-B3: Missing design & placeholder stage 3 count as blocked both BEFORE and AFTER bell ---
        iss_dm = self.forge.create_issue(REPO, "R1-B3-缺设计阻塞", "body", OWNER, ["loop"])
        ref_dm = iss_dm["ref"]
        _add_rec(self.forge, ref_dm, _intake_rec())
        _add_rec(
            self.forge,
            ref_dm,
            _plan_rec(1, stages=[{"id": "3.1", "name": "交付 1", "task": "交付实现", "done_when": ["C1"]}], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}),
        )
        _add_rec(self.forge, ref_dm, _run_rec("on"))
        # Auto-confirm entry so D3 design-missing triggers
        _add_rec(
            self.forge,
            ref_dm,
            {
                "v": 1,
                "kind": "confirm",
                "key": "confirm:自动:确认开工:ask:入口:3.1:p0:r1",
                "by": "偏好",
                "stage": "3.1",
                "attempt": 1,
                "refs": ["plan:v1"],
                "at": TS,
                "decision": "同意",
                "answer": "按个人偏好自动通过",
            },
        )
        # Before bell written
        st_dm_pre = self._cli_status_json("--issue", ref_dm)
        assert_status_matches_next(st_dm_pre, self._cli_next_json("--issue", ref_dm))
        self.assertTrue(st_dm_pre["issues"][0]["blocked"])
        self.assertEqual(st_dm_pre["summary"]["blocked_issues"], 1)
        self.assertIn("design_missing", [b["kind"] for b in st_dm_pre["issues"][0]["blockers"]])
        self.assertEqual(st_dm_pre["issues"][0]["current_unit"]["status"], "blocked")

        # After bell written
        bell_for = f"design-missing:{ref_dm}:3.1:no-design"
        _add_rec(
            self.forge,
            ref_dm,
            {
                "v": 1,
                "kind": "bell",
                "key": f"bell:{bell_for}",
                "by": "调度",
                "stage": "3.1",
                "refs": [],
                "at": TS,
                "to": "搭档",
                "for": bell_for,
            },
        )
        st_dm_post = self._cli_status_json("--issue", ref_dm)
        assert_status_matches_next(st_dm_post, self._cli_next_json("--issue", ref_dm))
        self.assertTrue(st_dm_post["issues"][0]["blocked"])
        self.assertEqual(st_dm_post["summary"]["blocked_issues"], 1)
        self.assertIn("design_missing", [b["kind"] for b in st_dm_post["issues"][0]["blockers"]])
        self.assertEqual(st_dm_post["issues"][0]["current_unit"]["status"], "blocked")

        # --- R1-B5: Fault injection after_calls on FakeForge must NOT be mutated or saved by status --json ---
        self.forge.reload()
        self.forge.inject_fault("list_loop_issues", error="network", after_calls=1, remaining=1)
        pre_fault_bytes = self.store_path.read_bytes()
        st_fault = self._cli_status_json()
        assert_valid_status_v1(st_fault)
        self.assertEqual(self.store_path.read_bytes(), pre_fault_bytes, "status --json must not rewrite forge.json on fault after_calls!")
        reloaded = json.loads(self.store_path.read_text(encoding="utf-8"))
        self.assertEqual(reloaded["faults"][0]["after_calls"], 1)
        self.assertEqual(reloaded["faults"][0]["remaining"], 1)
        self.forge.clear_faults()

    def test_verified_duplicate_receipt_with_corrupt_vs_trailing_write_log(self) -> None:
        """Acceptance regression: verified duplicate receipt must NEVER be misreported as corrupted_record
        when write-log.jsonl has a corrupted interior line; status --json must fail closed (rc=1) just like loop next."""
        iss = self.forge.create_issue(REPO, "重复回执坏日志回归", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec())
        _add_rec(self.forge, ref, _design_rec(1))
        _add_rec(
            self.forge,
            ref,
            _plan_rec(1, stages=[{"id": "3.1", "name": "交付 1", "task": "交付实现", "done_when": ["C1"]}], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关", "合并进基线": "关"}),
        )
        _add_rec(self.forge, ref, _run_rec("on"))
        brief_c = _add_rec(self.forge, ref, _brief_rec("3.1", 1))
        self.forge.register_session(f"{ref}:brief:3.1#1")

        rcpt_rec = {
            "v": 1,
            "kind": "receipt",
            "key": "receipt:3.1#1",
            "by": "阶段",
            "stage": "3.1",
            "attempt": 1,
            "refs": ["brief:3.1#1"],
            "at": TS,
            "status": "完成",
            "checks": [{"id": "C1", "ok": True, "evidence": "ok"}],
        }
        primary_c = _add_rec(self.forge, ref, rcpt_rec, body="交付完成")
        dup_c = _add_rec(self.forge, ref, rcpt_rec, body="交付完成")

        primary_entry = json.dumps(
            {
                "issue": ref,
                "comment_id": int(primary_c["id"]),
                "key": "receipt:3.1#1",
                "kind": "receipt",
                "digest": content_digest(primary_c["body"]),
                "semantic_hash": comment_semantic_hash(primary_c),
                "brief_key": f"{ref}:brief:3.1#1",
                "pre_write_max_comment_id": int(brief_c["id"]),
                "at": TS,
            },
            ensure_ascii=False,
        )
        wl_path = self.home_dir / "write-log.jsonl"

        # 1) Healthy write-log -> duplicate receipt verified, blocked=False, matches loop next
        wl_path.write_text(primary_entry + "\n", encoding="utf-8")
        st_ok = self._cli_status_json("--issue", ref)
        nx_ok = self._cli_next_json("--issue", ref)
        assert_status_matches_next(st_ok, nx_ok)
        self.assertFalse(st_ok["issues"][0]["blocked"])
        self.assertEqual(st_ok["issues"][0]["blockers"], [])
        self.assertEqual(st_ok["issues"][0]["current_unit"]["status"], "delivered_unstopped")
        self.assertEqual([a["type"] for a in st_ok["issues"][0]["pending_actions"]], ["结束会话"])

        # 2) Trailing half-line truncation -> still recognizes primary entry & duplicate receipt, blocked=False
        wl_path.write_text(primary_entry + '\n{"issue": "team/api#1", "comment_id": 999', encoding="utf-8")
        st_trail = self._cli_status_json("--issue", ref)
        nx_trail = self._cli_next_json("--issue", ref)
        assert_status_matches_next(st_trail, nx_trail)
        self.assertFalse(st_trail["issues"][0]["blocked"])
        self.assertEqual(st_trail["issues"][0]["current_unit"]["status"], "delivered_unstopped")
        self.assertEqual([a["type"] for a in st_trail["issues"][0]["pending_actions"]], ["结束会话"])

        # 2b) Healthy write-log does not touch receipt-intents in status --json
        wl_path.write_text(primary_entry + "\n", encoding="utf-8")
        buf_perm = io.StringIO()
        with redirect_stdout(buf_perm):
            rc_perm = cmd_status(
                argparse.Namespace(issue=ref, json=True, include_ended=False),
                FakeForge(self.store_path),
                self.config,
                write_log=JsonlWriteLogStore(path=wl_path),
            )
        self.assertEqual(rc_perm, 0)
        st_perm = json.loads(buf_perm.getvalue())
        assert_valid_status_v1(st_perm)
        self.assertFalse(st_perm["issues"][0]["blocked"])
        self.assertEqual(st_perm["issues"][0]["current_unit"]["status"], "delivered_unstopped")

        # 3) Corrupted interior line -> status --json fails closed (rc=1, matching loop next), NEVER misreports dup_c as corrupted_record
        wl_path.write_text(
            primary_entry + "\n{corrupt-interior-line\n" + '{"issue": "team/api#999", "comment_id": 1}\n',
            encoding="utf-8",
        )
        pre_wl_bytes = wl_path.read_bytes()
        rc_st, out_st, err_st = self._run_cli(["status", "--json", "--issue", ref])
        rc_nx, out_nx, err_nx = self._run_cli(["next", "--json", "--issue", ref])
        self.assertEqual(rc_st, 1, f"Expected rc=1 on corrupt interior write-log, got stdout={out_st!r} stderr={err_st!r}")
        self.assertEqual(rc_nx, 1)
        self.assertEqual(out_st.strip(), "")
        self.assertEqual(out_nx.strip(), "")
        self.assertIn("已损坏", err_st)
        self.assertNotIn(str(dup_c["id"]), out_st)
        self.assertEqual(wl_path.read_bytes(), pre_wl_bytes, "Failed-closed status --json must not modify write-log.jsonl")

    def test_collect_eval_inputs_skips_redundant_get_issue_when_issue_already_listed(self) -> None:
        from unittest.mock import patch
        from xxn_lite_loop.action_recheck import collect_eval_inputs

        iss = self.forge.create_issue(REPO, "NoDupGetIssue", "body", OWNER, ["loop"])
        get_calls: list[str] = []
        list_calls: list[Any] = []
        orig_get = self.forge.get_issue
        orig_list = self.forge.list_loop_issues

        def _counting_get(issue_ref: str) -> dict[str, Any]:
            get_calls.append(issue_ref)
            return orig_get(issue_ref)

        def _counting_list(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
            list_calls.append((list(repos), owner, include_ended))
            return orig_list(repos, owner, include_ended=include_ended)

        # D4.3: without concurrency limits, single-issue query skips list_loop_issues and fetches target directly
        with (
            patch.object(self.forge, "get_issue", side_effect=_counting_get),
            patch.object(self.forge, "list_loop_issues", side_effect=_counting_list),
        ):
            issues_iso, _, _ = collect_eval_inputs(
                self.forge,
                self.config,
                issue_ref=iss["ref"],
                allow_ended_explicit=True,
                write_log=JsonlWriteLogStore(path=self.home_dir / "write-log.jsonl"),
                ignore_corrupt_log=True,
            )
        self.assertEqual([i["ref"] for i in issues_iso], [iss["ref"]])
        self.assertEqual(list_calls, [], f"Expected zero list_loop_issues calls without concurrency limit, got {list_calls}")
        self.assertEqual(get_calls, [iss["ref"]])

        # With concurrency limit configured, repo scan runs and skips redundant get_issue when already listed
        get_calls.clear()
        list_calls.clear()
        cfg_limited = {**self.config, "max_mainline_sessions": 2}
        with (
            patch.object(self.forge, "get_issue", side_effect=_counting_get),
            patch.object(self.forge, "list_loop_issues", side_effect=_counting_list),
        ):
            issues, _, _ = collect_eval_inputs(
                self.forge,
                cfg_limited,
                issue_ref=iss["ref"],
                allow_ended_explicit=True,
                write_log=JsonlWriteLogStore(path=self.home_dir / "write-log.jsonl"),
                ignore_corrupt_log=True,
            )
        self.assertEqual([i["ref"] for i in issues], [iss["ref"]])
        self.assertEqual(len(list_calls), 1)
        self.assertEqual(get_calls, [], f"Expected zero redundant get_issue calls, got {get_calls}")

        # Ended issue absent from default list_loop_issues still falls back to get_issue once
        ended = self.forge.create_issue(REPO, "EndedFallbackGet", "body", OWNER, ["loop", "loop:已结束"])
        with patch.object(self.forge, "get_issue", side_effect=_counting_get):
            issues_end, _, _ = collect_eval_inputs(
                self.forge,
                cfg_limited,
                issue_ref=ended["ref"],
                allow_ended_explicit=True,
                write_log=JsonlWriteLogStore(path=self.home_dir / "write-log.jsonl"),
                ignore_corrupt_log=True,
            )
        self.assertIn(ended["ref"], [i["ref"] for i in issues_end])
        self.assertEqual(get_calls, [ended["ref"]])

    def test_single_issue_status_json_isolation_and_sibling_fault_schema_v1(self) -> None:
        from unittest.mock import patch
        from xxn_lite_loop.forge import ForgeNetworkError

        sibling_repo = "team/sibling"
        iss = self.forge.create_issue(REPO, "SiblingFaultStatus", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec())
        _add_rec(self.forge, ref, _plan_rec(1, stages=[{"id": "1", "name": "承接", "task": "需求承接", "done_when": ["C1"]}]))
        _add_rec(self.forge, ref, _run_rec("on"))
        wl_store = JsonlWriteLogStore(path=self.home_dir / "write-log.jsonl")
        orig_list = self.forge.list_loop_issues

        def _failing_sibling_list(repos: Any, owner: str, *, include_ended: bool = False) -> list[dict[str, Any]]:
            if sibling_repo in list(repos):
                raise ForgeNetworkError(f"{sibling_repo} unreachable")
            return orig_list(repos, owner, include_ended=include_ended)

        # 1) No concurrency limit: zero sibling scan, open: emitted normally
        cfg_unlimited = {"owner": OWNER, "repos": [REPO, sibling_repo]}
        buf_u = io.StringIO()
        with (
            patch.object(self.forge, "list_loop_issues", side_effect=AssertionError("must not call list_loop_issues")),
            redirect_stdout(buf_u),
        ):
            rc_u = cmd_status(
                argparse.Namespace(issue=ref, json=True, include_ended=False),
                self.forge,
                cfg_unlimited,
                write_log=wl_store,
            )
        self.assertEqual(rc_u, 0)
        st_u = json.loads(buf_u.getvalue())
        assert_valid_status_v1(st_u)
        self.assertEqual([a["type"] for a in st_u["issues"][0]["pending_actions"]], ["开会话"])

        # 2) Concurrency limit configured + sibling repo down: suppress open:, emit valid Schema v1 partner wait
        cfg_limited = {"owner": OWNER, "repos": [REPO, sibling_repo], "max_mainline_sessions": 2}
        buf_l = io.StringIO()
        with (
            patch.object(self.forge, "list_loop_issues", side_effect=_failing_sibling_list),
            redirect_stdout(buf_l),
        ):
            rc_l = cmd_status(
                argparse.Namespace(issue=ref, json=True, include_ended=False),
                self.forge,
                cfg_limited,
                write_log=wl_store,
            )
        self.assertEqual(rc_l, 0)
        st_l = json.loads(buf_l.getvalue())
        assert_valid_status_v1(st_l)
        item = st_l["issues"][0]
        self.assertEqual(item["pending_actions"], [])
        self.assertEqual(item["blockers"], [])
        self.assertEqual(len(item["waiting"]), 1)
        w = item["waiting"][0]
        self.assertEqual(w["on"], "搭档")
        self.assertIn("名额暂不可核实", w["why"])
        self.assertIn(sibling_repo, w["why"])
        self.assertNotIn("等名额", w["why"])

    def test_cold_machine_takeover_pending_status_json_schema_v1_and_no_new_blocker_kind(self) -> None:
        iss = self.forge.create_issue(REPO, "ColdStatusDemo", "body", OWNER, ["loop"])
        ref = iss["ref"]
        _add_rec(self.forge, ref, _intake_rec(), log=False)
        _add_rec(self.forge, ref, _plan_rec(), log=False)
        _add_rec(self.forge, ref, {"kind": "run", "key": "run:1", "by": "搭档", "state": "on"}, log=False)
        empty_home = self.root / "cold-empty-home"
        self.assertFalse(empty_home.exists())

        rc, out, err = self._run_cli(["status", "--json", "--issue", ref], home_dir=empty_home)
        self.assertEqual(rc, 0, err)
        self.assertFalse(empty_home.exists(), "status --json must remain read-only on cold machine")
        payload = json.loads(out)
        assert_valid_status_v1(payload)
        self.assertEqual(len(payload["issues"]), 1)
        item = payload["issues"][0]
        self.assertEqual(item["pending_actions"], [])
        self.assertEqual(item["blockers"], [])
        self.assertFalse(item["blocked"])
        self.assertEqual(len(item["waiting"]), 1)
        w = item["waiting"][0]
        self.assertEqual(w["on"], "搭档")
        self.assertEqual(w["ref"], f"{ref}:intake")
        self.assertIn("待接管", w["why"])


if __name__ == "__main__":
    unittest.main()
