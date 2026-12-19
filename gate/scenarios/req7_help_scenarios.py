"""Req 7 / 5.9 (Issue #10 Phase 1 PR 1B) black-box scenario for read-only `loop help` wizard (`REQ7-HELP-1`)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gate.cli_worker import RotatingCliWorker, get_shared_worker
from gate.scenarios.run_scenarios import (
    REPO,
    ROLE_PARTNER,
    Harness,
    _diff_write_log,
    _diff_written_records,
    _plan_md,
    _receipt_done_md,
    _receipt_stuck_md,
    _run_md,
    _snapshot_bodies,
    _snapshot_comments,
    _snapshot_intents,
    _snapshot_prs,
    _snapshot_write_log,
)
from xxn_lite_loop.loop_help import HELP_GUARDRAIL, HELP_SCHEMA_VERSION
from xxn_lite_loop.messages import check_no_host_call_table
from xxn_lite_loop.skills_catalog import ALL_BUNDLED_SKILLS, SKILLS_REPO_DIR, check_no_host_or_model_binding
from xxn_lite_loop.store import FakeForge

_INTERNAL_CODE_LEAK_RE = re.compile(
    r"(?:brief|ask|bell|confirm|ruling|patrol|receipt|stopped|void|plan|design):[^\s]+|loopwork/[^\s]+|\brun=(?:on|off)\b",
    re.IGNORECASE,
)


def _snapshot_tree(root: Path) -> list[tuple[str, str, str]]:
    if not root.exists():
        return []
    entries: list[tuple[str, str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for d in dirnames:
            entries.append(("D", d if rel_dir == "." else f"{rel_dir}/{d}", ""))
        for f in filenames:
            fp = Path(dirpath) / f
            digest = hashlib.sha256(fp.read_bytes()).hexdigest() if fp.is_file() else ""
            entries.append(("F", f if rel_dir == "." else f"{rel_dir}/{f}", digest))
    return entries


def _snapshot_store_file(sp: Path) -> tuple[bool, str | None, list[tuple[str, str]]]:
    exists = sp.exists()
    sha = hashlib.sha256(sp.read_bytes()).hexdigest() if sp.is_file() else None
    siblings: list[tuple[str, str]] = []
    if sp.parent.is_dir():
        stem = sp.name
        for child in sorted(sp.parent.iterdir(), key=lambda p: p.name):
            if child.name == stem or child.name.startswith(stem + "."):
                c_sha = hashlib.sha256(child.read_bytes()).hexdigest() if child.is_file() else ""
                siblings.append((child.name, c_sha))
    return exists, sha, siblings


def _run_help_cli_readonly_audited(
    args: list[str],
    *,
    cwd: Path,
    loop_home: Path,
    cli_worker: RotatingCliWorker | None = None,
    store_path: Path | None = None,
    watch_dirs: Sequence[Path] = (),
    step: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run real `loop help` via RotatingCliWorker with strict byte-level zero-side-effect snapshots."""
    step_label = step or f"help:{' '.join(args[:4])}"
    env = {
        **os.environ,
        **(extra_env or {}),
        "XXN_LOOP_HOME": str(loop_home),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "XXN_LOOP_SESSION_ROOT"):
        env.pop(key, None)

    eff_store = store_path if store_path is not None else (cwd / ".fake-forge.json")
    pre_store = _snapshot_store_file(eff_store)
    pre_comments = _snapshot_comments(eff_store)
    pre_bodies = _snapshot_bodies(eff_store)
    pre_prs = _snapshot_prs(eff_store)
    pre_intents = _snapshot_intents(str(loop_home))
    pre_log = _snapshot_write_log(str(loop_home))

    pre_home_exists = loop_home.exists()
    pre_home_tree = _snapshot_tree(loop_home) if pre_home_exists else []

    audit_dirs: list[Path] = []
    seen: set[str] = set()
    for d in (cwd, *watch_dirs):
        key = os.path.normcase(os.path.realpath(str(d)))
        if key not in seen:
            seen.add(key)
            audit_dirs.append(d)
    pre_dir_snaps = [(d, d.exists(), _snapshot_tree(d) if d.exists() else []) for d in audit_dirs]

    worker = cli_worker or get_shared_worker()
    proc = worker.run(args, cwd=cwd, env=env)

    # Byte-level store + sibling snapshot check
    post_store = _snapshot_store_file(eff_store)
    assert post_store == pre_store, f"[{step_label}] store mutated during loop help: {pre_store} -> {post_store}"

    # Semantic forge & log zero-write check
    ro_forge = FakeForge(eff_store, read_only=True)
    ro_forge.reload()
    written = _diff_written_records(pre_comments, ro_forge)
    assert written == [], f"[{step_label}] loop help wrote comments: {written}"
    post_bodies = _snapshot_bodies(eff_store)
    assert post_bodies == pre_bodies, f"[{step_label}] loop help mutated issue bodies"
    post_prs = _snapshot_prs(eff_store)
    assert post_prs == pre_prs, f"[{step_label}] loop help mutated PRs"
    assert _snapshot_intents(str(loop_home)) == pre_intents, f"[{step_label}] loop help mutated receipt-intents"
    log_delta = _diff_write_log(pre_log, _snapshot_write_log(str(loop_home)))
    assert log_delta == [], f"[{step_label}] loop help mutated write-log: {log_delta}"

    # Complete loop_home and watched directory trees byte-for-byte unchanged
    post_home_exists = loop_home.exists()
    assert post_home_exists == pre_home_exists, f"[{step_label}] loop_home existence changed: {pre_home_exists} -> {post_home_exists}"
    post_home_tree = _snapshot_tree(loop_home) if post_home_exists else []
    assert post_home_tree == pre_home_tree, f"[{step_label}] loop_home tree mutated: {pre_home_tree} -> {post_home_tree}"

    for d, pre_ex, pre_tree in pre_dir_snaps:
        post_ex = d.exists()
        assert post_ex == pre_ex, f"[{step_label}] watched dir existence changed: {d}"
        post_tree = _snapshot_tree(d) if post_ex else []
        assert post_tree == pre_tree, f"[{step_label}] watched dir mutated: {d}\nBEFORE: {pre_tree}\nAFTER: {post_tree}"

    return proc


def _redact_paths(text: str, paths: Sequence[Path]) -> str:
    variants: set[str] = set()
    for p in paths:
        for cand in (str(p), os.path.abspath(str(p)), os.path.realpath(str(p))):
            if cand:
                variants.add(cand)
                variants.add(cand.replace("\\", "/"))
    out = text
    for v in sorted(variants, key=len, reverse=True):
        out = out.replace(v, "<TEST_PATH>")
    return out


def _assert_help_contract(payload: dict[str, Any], redact_paths: Sequence[Path], step: str) -> None:
    assert payload.get("schema_version") == HELP_SCHEMA_VERSION, f"[{step}] bad schema_version: {payload}"
    assert payload.get("readonly") is True, f"[{step}] readonly must be True"
    assert payload.get("guardrail") == HELP_GUARDRAIL, f"[{step}] guardrail mismatch: {payload.get('guardrail')!r}"
    recs = payload.get("recommendations")
    assert isinstance(recs, list) and recs, f"[{step}] expected non-empty recommendations"
    for rec in recs:
        assert str(rec.get("partner_prompt") or "").strip(), f"[{step}] missing partner_prompt: {rec}"

    texts = [str(payload.get("plain_summary") or ""), str(payload.get("guardrail") or "")]
    for rec in recs:
        texts.extend(str(rec.get(k) or "") for k in ("situation", "action", "partner_prompt", "readonly_cmd_hint"))
    for txt in texts:
        assert _INTERNAL_CODE_LEAK_RE.search(txt) is None, f"[{step}] internal code leaked: {txt!r}"
        scrubbed = _redact_paths(txt, redact_paths)
        assert check_no_host_call_table(scrubbed) == [], f"[{step}] host call table leaked: {scrubbed!r}"
        assert check_no_host_or_model_binding(scrubbed) == [], f"[{step}] host/model binding leaked: {scrubbed!r}"


def _diagnostic(step: str, proc: subprocess.CompletedProcess[str]) -> str:
    return f"[{step}] returncode={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}"


def scenario_req7_help_1(h: Harness) -> None:
    """REQ7-HELP-1: Cold-start zero-config + fault-injected multi-state store + skill path resolution with 0 writes."""
    # ------------------------------------------------------------------
    # Path 1: Truly zero-config non-Git cold start (missing loop_home, no store, no .loop-config.json)
    # ------------------------------------------------------------------
    cold_root = h.dir / "cold_start"
    cold_cwd = cold_root / "empty_dir"
    cold_cwd.mkdir(parents=True)
    cold_home = cold_root / "missing_home"
    assert not cold_home.exists(), f"cold start expected missing home: {cold_home}"

    p_cold_json = _run_help_cli_readonly_audited(
        ["help", "--json"], cwd=cold_cwd, loop_home=cold_home,
        cli_worker=h.cli_worker, watch_dirs=(cold_root,), step="REQ7-HELP-1:cold-json",
    )
    assert p_cold_json.returncode == 0, _diagnostic("cold_json", p_cold_json)
    cold_payload = json.loads(p_cold_json.stdout)
    assert cold_payload["status_available"] is False, _diagnostic("cold_json", p_cold_json)
    assert cold_payload["topic"] == "setup", _diagnostic("cold_json", p_cold_json)
    _assert_help_contract(cold_payload, (h.dir, cold_root), "REQ7-HELP-1:cold-json")
    assert not cold_home.exists(), "Cold start created missing loop_home!"

    p_cold_txt = _run_help_cli_readonly_audited(
        ["help"], cwd=cold_cwd, loop_home=cold_home,
        cli_worker=h.cli_worker, watch_dirs=(cold_root,), step="REQ7-HELP-1:cold-text",
    )
    assert p_cold_txt.returncode == 0, _diagnostic("cold_txt", p_cold_txt)
    assert HELP_GUARDRAIL in p_cold_txt.stdout, _diagnostic("cold_txt", p_cold_txt)
    assert "发给搭档：" in p_cold_txt.stdout, _diagnostic("cold_txt", p_cold_txt)
    assert _INTERNAL_CODE_LEAK_RE.search(p_cold_txt.stdout) is None, _diagnostic("cold_txt", p_cold_txt)

    # ------------------------------------------------------------------
    # Path 2: Real multi-state store (waiting_user, blocked, retro) via Harness + indep_checker
    # ------------------------------------------------------------------
    # 2a. Issue 1 -> waiting_user (unanswered ask on gate)
    iss_wait = h.new_issue("导出报表审批")
    h.record(
        "plan", iss_wait,
        _plan_md(1, [("1", "需求承接"), ("2", "需求规划")], gates={"进入需求规划": "停"}, retro=False, tier="定型"),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_wait, _run_md("on"), key="run:1", cwd_role=ROLE_PARTNER)
    out_w1 = h.next(iss_wait)
    b1 = h.execute_action(out_w1["actions"][0])
    h.submit_receipt(b1["fq_key"], _receipt_done_md(), workdir=b1["workdir"])
    # Next asks for 承接 confirmation -> real unanswered user ask!
    out_w2 = h.next(iss_wait)
    ask_acts = [a for a in out_w2["actions"] if a["type"] == "记待您确认并敲搭档"]
    assert ask_acts, f"Expected user ask action for {iss_wait}, got: {out_w2}"
    h.execute_action(ask_acts[0])

    # 2b. Issue 2 -> blocked (unit_stuck receipt)
    iss_blk = h.new_issue("库存同步卡住")
    h.record(
        "plan", iss_blk,
        _plan_md(1, [("1", "需求承接")], gates={"进入需求规划": "自动"}, retro=False, tier="直行"),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_blk, _run_md("on"), key="run:1", cwd_role=ROLE_PARTNER)
    out_b1 = h.next(iss_blk)
    bb1 = h.execute_action(out_b1["actions"][0])
    h.submit_receipt(bb1["fq_key"], _receipt_stuck_md(reason="卡住"), workdir=bb1["workdir"])

    # 2c. Issue 3 -> retro (closed with retro=true -> lifecycle 复盘中)
    iss_retro = h.new_issue("盘点优化复盘")
    h.record(
        "plan", iss_retro,
        _plan_md(1, [("1", "需求承接")], gates={"进入需求规划": "自动"}, retro=True, tier="直行"),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss_retro, _run_md("on"), key="run:1", cwd_role=ROLE_PARTNER)
    h.cli(
        "close", "--issue", iss_retro, "--result", "暂停", "--reason", "阶段暂缓先复盘", "--at-stage", "1",
        cwd_role=ROLE_PARTNER,
    )
    h.drain_actions(iss_retro)
    # Confirm issue 3 entered 复盘中 via status
    st_retro = json.loads(h.cli("status", "--issue", iss_retro, "--json").stdout)
    assert st_retro["issues"][0]["lifecycle"] == "复盘中", f"Expected 复盘中 for {iss_retro}, got: {st_retro}"

    # Inject real fault_rules into h.store: if loop help forgets read_only=True, reading decrements after_calls & mutates store!
    mut_forge = FakeForge(h.store)
    mut_forge.inject_fault("list_loop_issues", error="network", after_calls=3, remaining=1)
    mut_forge.inject_fault("get_issue", error="network", after_calls=3, remaining=1)

    base_flags = ["--store", str(h.store), "--config", str(h.config)]
    watch = (h.outside_dir, h.store.parent)

    # All-issues overview
    p_all = _run_help_cli_readonly_audited(
        [*base_flags, "help", "--json"], cwd=h.outside_dir, loop_home=h.loop_home,
        cli_worker=h.cli_worker, store_path=h.store, watch_dirs=watch, step="REQ7-HELP-1:all-issues",
    )
    assert p_all.returncode == 0, _diagnostic("all", p_all)
    all_payload = json.loads(p_all.stdout)
    assert all_payload["status_available"] is True, _diagnostic("all", p_all)
    assert all_payload["topic"] == "waiting_user", _diagnostic("all", p_all)
    _assert_help_contract(all_payload, (h.dir,), "REQ7-HELP-1:all-issues")

    # Targeted queries for waiting_user, blocked, retro
    for ref, extra_args, exp_topic, label in (
        (iss_wait, [], "waiting_user", "wait-issue"),
        (iss_blk, ["--topic", "stuck"], "blocked", "blocked-issue"),
        (iss_retro, [], "retro", "retro-issue"),
    ):
        proc = _run_help_cli_readonly_audited(
            [*base_flags, "help", "--issue", ref, *extra_args, "--json"],
            cwd=h.outside_dir, loop_home=h.loop_home,
            cli_worker=h.cli_worker, store_path=h.store, watch_dirs=watch, step=f"REQ7-HELP-1:{label}",
        )
        assert proc.returncode == 0, _diagnostic(label, proc)
        pl = json.loads(proc.stdout)
        assert pl["status_available"] is True, _diagnostic(label, proc)
        assert pl["topic"] == exp_topic, f"{label}: expected topic={exp_topic}, got {pl['topic']}"
        _assert_help_contract(pl, (h.dir,), f"REQ7-HELP-1:{label}")

    # Text mode on waiting_user issue
    p_txt = _run_help_cli_readonly_audited(
        [*base_flags, "help", "--issue", iss_wait], cwd=h.outside_dir, loop_home=h.loop_home,
        cli_worker=h.cli_worker, store_path=h.store, watch_dirs=watch, step="REQ7-HELP-1:text-mode",
    )
    assert p_txt.returncode == 0, _diagnostic("txt", p_txt)
    assert HELP_GUARDRAIL in p_txt.stdout, _diagnostic("txt", p_txt)
    assert "发给搭档：" in p_txt.stdout, _diagnostic("txt", p_txt)
    assert _INTERNAL_CODE_LEAK_RE.search(p_txt.stdout) is None, _diagnostic("txt", p_txt)

    # Skill lookups (--skill how, --skill xxn-lite-loop-help, --skills)
    for sk_name in ("how", "xxn-lite-loop-help"):
        p_sk = _run_help_cli_readonly_audited(
            ["help", "--skill", sk_name, "--json"], cwd=cold_cwd, loop_home=cold_home,
            cli_worker=h.cli_worker, store_path=h.store, watch_dirs=(cold_root,), step=f"REQ7-HELP-1:skill-{sk_name}",
        )
        assert p_sk.returncode == 0, _diagnostic("sk", p_sk)
        sk_pl = json.loads(p_sk.stdout)
        assert sk_pl["topic"] == "skills", _diagnostic("sk", p_sk)
        assert sk_pl["status_available"] is False, _diagnostic("sk", p_sk)
        assert len(sk_pl["skills"]) == 1, _diagnostic("sk", p_sk)
        resolved_p = Path(sk_pl["skills"][0]["path"])
        assert resolved_p.is_absolute() and resolved_p.is_file(), _diagnostic("sk", p_sk)
        assert resolved_p == (SKILLS_REPO_DIR / sk_name / "SKILL.md").resolve(), _diagnostic("sk", p_sk)
        _assert_help_contract(sk_pl, (h.dir, cold_root), f"REQ7-HELP-1:skill-{sk_name}")

    p_skills = _run_help_cli_readonly_audited(
        ["help", "--skills", "--json"], cwd=cold_cwd, loop_home=cold_home,
        cli_worker=h.cli_worker, store_path=h.store, watch_dirs=(cold_root,), step="REQ7-HELP-1:skills-all",
    )
    assert p_skills.returncode == 0, _diagnostic("skills", p_skills)
    skills_pl = json.loads(p_skills.stdout)
    assert skills_pl["topic"] == "skills", _diagnostic("skills", p_skills)
    assert len(skills_pl["skills"]) == len(ALL_BUNDLED_SKILLS) == 27, _diagnostic("skills", p_skills)
    assert "fix-merge-conflicts" in {s["name"] for s in skills_pl["skills"]}, _diagnostic("skills", p_skills)
    _assert_help_contract(skills_pl, (h.dir, cold_root), "REQ7-HELP-1:skills-all")

    # Missing explicit issue fails closed (rc=1) with 0 writes
    p_miss = _run_help_cli_readonly_audited(
        [*base_flags, "help", "--issue", f"{REPO}#999", "--json"], cwd=h.outside_dir, loop_home=h.loop_home,
        cli_worker=h.cli_worker, store_path=h.store, watch_dirs=watch, step="REQ7-HELP-1:missing-issue",
    )
    assert p_miss.returncode == 1, _diagnostic("miss", p_miss)

    # Verify fault_rules in h.store stayed completely unconsumed (after_calls still 3)
    raw_store = json.loads(h.store.read_text(encoding="utf-8"))
    faults = raw_store.get("faults") or []
    assert len(faults) == 2 and all(f.get("after_calls") == 3 for f in faults), f"fault_rules mutated: {faults}"


def scenario_onboarding_entry_modes(h: Harness) -> None:
    """TE-B5: End-to-end offline onboarding state transitions (bootstrap -> onboard -> noop -> half-configured)."""
    base_dir = h.dir / "onboarding_journey"
    loop_home = base_dir / "home"
    non_git = base_dir / "non_git"
    repo_a = base_dir / "repo_a"
    repo_b = base_dir / "repo_b"
    non_git.mkdir(parents=True)
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)

    profile = h.dir / "offline-profile"
    profile.mkdir()
    gh = profile / ("gh.cmd" if os.name == "nt" else "gh")
    gh.write_text(("@echo off" if os.name == "nt" else "#!/bin/sh") + "\necho gh version 2.0.0\n", encoding="utf-8")
    gh.chmod(0o755)
    offline = {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "PATH": str(profile) + os.pathsep + os.environ.get("PATH", ""),
    }
    for repo_dir in (repo_a, repo_b):
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), capture_output=True, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/team/onboard-demo.git"],
            cwd=str(repo_dir), capture_output=True, check=True,
        )

    def _run(args: list[str], *, cwd: Path, home: Path = loop_home) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            **offline,
            "XXN_LOOP_HOME": str(home),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "XXN_LOOP_SESSION_ROOT"):
            env.pop(key, None)
        return h.cli_worker.run(args, cwd=cwd, env=env)

    # 1. Empty loop_home + non-git dir (doctor ok) -> onboard_repo directly (no host.yaml step), zero writes
    p1 = _run_help_cli_readonly_audited(
        ["help", "--json"], cwd=non_git, loop_home=loop_home,
        cli_worker=h.cli_worker, watch_dirs=(base_dir,), extra_env=offline, step="ONBOARD:cold",
    )
    assert p1.returncode == 0, _diagnostic("cold", p1)
    pl1 = json.loads(p1.stdout)
    assert pl1["onboarding_state"] == "repo_unregistered", _diagnostic("cold", p1)
    assert pl1["entry_mode"] == "onboard_repo", _diagnostic("cold", p1)
    assert "host_profiled" not in pl1["doctor_summary"], _diagnostic("cold", p1)
    assert not loop_home.exists(), _diagnostic("cold", p1)
    _assert_help_contract(pl1, (h.dir,), "ONBOARD:cold")

    # 2. Read-only `doctor --format text` ends with 下一步：loop help and writes zero files
    p_doc = _run(["doctor", "--format", "text"], cwd=non_git)
    assert p_doc.returncode == 0, _diagnostic("doctor", p_doc)
    assert p_doc.stdout.splitlines()[-1] == "下一步：loop help", _diagnostic("doctor", p_doc)
    assert not loop_home.exists(), _diagnostic("doctor", p_doc)

    # 4. Unregistered git repo -> init dry-run reports needs_answers, then preview with answers gives confirm_argv
    p_dry0 = _run(["init", "--repo-dir", str(repo_a), "--dry-run", "--json"], cwd=repo_a)
    assert p_dry0.returncode == 0, _diagnostic("dry-run", p_dry0)
    d0 = json.loads(p_dry0.stdout)
    assert d0["registration"]["status"] == "unregistered", _diagnostic("dry-run", p_dry0)
    assert d0["needs_answers"] == ["mode", "allow_no_ci", "allow_mainline_merge", "verify_cmd"], _diagnostic("dry-run", p_dry0)
    assert d0["confirm_argv"] is None, _diagnostic("dry-run", p_dry0)

    p_dry1 = _run(
        ["init", "--repo-dir", str(repo_a), "--mode", "single", "--allow-no-ci", "yes", "--allow-mainline-merge=no", "--verify-cmd", "uv run pytest", "--dry-run", "--json"],
        cwd=repo_a,
    )
    assert p_dry1.returncode == 0, _diagnostic("preview", p_dry1)
    d1 = json.loads(p_dry1.stdout)
    assert d1["needs_answers"] == [], _diagnostic("preview", p_dry1)
    confirm_argv = d1["confirm_argv"]
    assert isinstance(confirm_argv, list) and confirm_argv[:2] == ["loop", "init"], _diagnostic("preview", p_dry1)

    # 5. Execute confirm_argv -> re-run dry-run -> noop=True
    p_conf = _run([*confirm_argv[1:], "--json"], cwd=repo_a)
    assert p_conf.returncode == 0, _diagnostic("confirm", p_conf)
    assert json.loads(p_conf.stdout)["ok"] is True, _diagnostic("confirm", p_conf)

    p_noop = _run(["init", "--repo-dir", str(repo_a), "--dry-run", "--json"], cwd=repo_a)
    assert p_noop.returncode == 0, _diagnostic("noop", p_noop)
    d_noop = json.loads(p_noop.stdout)
    assert d_noop["registration"]["status"] == "registered", _diagnostic("noop", p_noop)
    assert d_noop["registration"]["noop"] is True, _diagnostic("noop", p_noop)
    assert d_noop["known"]["allow_no_ci"] is True, _diagnostic("noop", p_noop)
    assert d_noop["known"]["verify_cmd"] == "uv run pytest", _diagnostic("noop", p_noop)

    # 6. Second clone with team hints.md -> unbound in original home; repo_half_configured in fresh profiled home (offline FakeForge)
    hints_b = repo_b / ".xxn-loop" / "hints.md"
    hints_b.parent.mkdir(parents=True)
    hints_b.write_text((repo_a / ".xxn-loop" / "hints.md").read_text(encoding="utf-8"), encoding="utf-8")

    p_unbound = _run(["init", "--repo-dir", str(repo_b), "--dry-run", "--json"], cwd=repo_b)
    assert p_unbound.returncode == 0, _diagnostic("unbound", p_unbound)
    d_unb = json.loads(p_unbound.stdout)
    assert d_unb["registration"]["status"] == "unbound", _diagnostic("unbound", p_unbound)
    assert d_unb["known"]["verify_cmd"] == "uv run pytest", _diagnostic("unbound", p_unbound)
    assert d_unb["needs_answers"] == [], _diagnostic("unbound", p_unbound)

    home_teammate = base_dir / "home_teammate"
    FakeForge(repo_b / ".fake-forge.json").save()
    (repo_b / ".loop-config.json").write_text(
        json.dumps({"owner": "alice", "repos": ["team/onboard-demo"]}), encoding="utf-8",
    )
    p_half = _run_help_cli_readonly_audited(
        ["help", "--json"], cwd=repo_b, loop_home=home_teammate,
        cli_worker=h.cli_worker, store_path=(repo_b / ".fake-forge.json"), watch_dirs=(repo_b,), extra_env=offline, step="ONBOARD:half",
    )
    assert p_half.returncode == 0, _diagnostic("half-configured", p_half)
    pl_half = json.loads(p_half.stdout)
    assert pl_half["onboarding_state"] == "repo_half_configured", _diagnostic("half-configured", p_half)
    assert pl_half["entry_mode"] == "onboard_repo", _diagnostic("half-configured", p_half)
    assert pl_half["onboarding"]["repo"]["team_hints"] is True, _diagnostic("half-configured", p_half)
    assert pl_half["onboarding"]["repo"]["known_verify_cmd"] == "uv run pytest", _diagnostic("half-configured", p_half)
    assert "uv run pytest" in pl_half["plain_summary"], _diagnostic("half-configured", p_half)
    _assert_help_contract(pl_half, (h.dir,), "ONBOARD:half")


REQ7_HELP_SCENARIOS: list[tuple[str, str, Any]] = [
    (
        "REQ7-HELP-1",
        "loop help 零配置冷启动 + 含故障注入规则多态台账 + --skill/--skills 绝对路径解析，字节级 0 写入零副作用",
        scenario_req7_help_1,
    ),
    (
        "REQ7-HELP-2",
        "状态驱动引导全链路：冷机只读体检 -> 非仓 -> init 预览/确认/幂等 noop -> 克隆与团队 hints 半配置态（全离线/FakeForge）",
        scenario_onboarding_entry_modes,
    ),
]
