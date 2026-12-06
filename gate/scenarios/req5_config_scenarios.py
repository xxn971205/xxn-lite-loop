"""Req 5 / 5.7 (Issue #8 Phase 1 PR 1B) black-box contract scenarios for configuration & storage layout.

Covers:
- REQ5-CFG-1: Zero personal config full offline read-only CLI + generic rule isolation (no host call table)
  + complete end-to-end issue lifecycle under indep_checker.
- REQ5-CFG-2: Dual-platform loop_home validation (reject relative / bare root), asset naming validator &
  POSIX real-disk Windows reserved device name interception + recovery, and default worktree repo discovery
  without false positives in role dirs.
- REQ5-CFG-3: 5-tier precedence (defaults < auto legacy JSON < personal YAML < repo YAML < explicit --config
  with empty models:{} non-clobber), personal null concurrency clearing legacy cap=1 in live dual-issue
  `loop next`, unclosable 5 baselines & fail-closed validation across personal/repo/explicit, corrupt UTF-16
  hints.md fault tolerance vs `config check`, and `loop guard` allowing read-only `loop config show --json`
  for partner/stage/follow roles.
- REQ5-CFG-4: Live black-box run with repo overriding `进入阶段交付: 自动` (auto-confirm + merge for 3.1)
  followed by mid-flight personal preference change (`合并进基线: 开` + plan v2) proving `loop next`
  switches from `auto-confirm` to manual `记待您确认并敲搭档` (`ask:合并进基线:3.2#1:...`) without
  re-running completed 3.1, plus `--no-apply-preferences` and explicit `confirm: null` preservation.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from gate.checker.indep_checker import check_after_next
from gate.cli_worker import RotatingCliWorker, get_shared_worker
from gate.scenarios.run_scenarios import (
    OWNER,
    REPO,
    ROLE_PARTNER,
    Harness,
    _confirm_md,
    _plan_md,
    _receipt_done_md,
    _run_md,
)
from xxn_lite_loop.config_schema import (
    DEFAULT_CONFIRM,
    DEFAULT_GATES,
    validate_asset_rel_paths,
)
from xxn_lite_loop.engine import fold_issue
from xxn_lite_loop.messages import check_no_host_call_table


def _run_offline_cli(
    args: list[str],
    *,
    cwd: Path,
    loop_home: str | Path,
    cli_worker: RotatingCliWorker | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run CLI completely offline without Harness-injected `--store` / `--config`."""
    env = {
        **os.environ,
        "XXN_LOOP_HOME": str(loop_home),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("LOOP_STORE", "LOOP_CONFIG", "LOOP_FORGE", "XXN_LOOP_SESSION_ROOT"):
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    worker = cli_worker or get_shared_worker()
    return worker.run(args, cwd=cwd, env=env)


def _snapshot_tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for d in dirnames:
            entries.append(f"D:{d}" if rel_dir == "." else f"D:{rel_dir}/{d}")
        for f in filenames:
            entries.append(f"F:{f}" if rel_dir == "." else f"F:{rel_dir}/{f}")
    return entries


def _bare_plan_md(
    version: int,
    stages: list[tuple[str, str]],
    *,
    extra_yaml_lines: list[str] | None = None,
) -> str:
    """Build a plan markdown omitting gates/confirm/retro so 5.7 preferences can auto-transcribe them."""
    stage_lines: list[str] = []
    for sid, sname in stages:
        stage_lines.append(f'  - id: "{sid}"')
        stage_lines.append(f'    name: "{sname}"')
        stage_lines.append(f'    task: "执行 {sname}"')
        stage_lines.append(f'    done_when: ["{sname}验收通过"]')
    lines = [
        "---",
        f"version: {version}",
        "stages:",
        *stage_lines,
        *(extra_yaml_lines or []),
        "---",
        f"路线版本 v{version}",
    ]
    return "\n".join(lines)


def _assert_stdout_recorded(proc: subprocess.CompletedProcess[str]) -> None:
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, f"Expected single-line stdout '<url>\\t新记', got stdout={proc.stdout!r}"
    parts = lines[0].split("\t")
    assert len(parts) == 2 and parts[0].startswith("https://") and parts[1] == "新记", (
        f"Expected '<url>\\t新记', got stdout={proc.stdout!r}, stderr={proc.stderr!r}"
    )


def _check_doctor_entry(payload: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [c for c in payload.get("checks", []) if isinstance(c, dict) and c.get("name") == name]
    assert len(matches) == 1, f"Expected doctor check {name!r}, got: {payload.get('checks')}"
    return matches[0]


# ===========================================================================
# REQ5-CFG-1: Zero personal config + generic rule isolation + full E2E flow
# ===========================================================================


def scenario_req5_cfg_1_zero_config_and_rule_isolation(h: Harness) -> None:
    """REQ5-CFG-1: 零个人配置离线全只读零落盘、通用规则隔离无宿主对照表与完整端到端需求主链路"""
    empty_home = h.dir / "zero-config-home"
    empty_home.mkdir(parents=True, exist_ok=True)
    assert _snapshot_tree(empty_home) == []

    # 1) Offline read-only CLI under completely empty XXN_LOOP_HOME
    json_cmds: list[tuple[str, list[str]]] = [
        ("show", ["config", "show", "--json"]),
        ("check", ["config", "check", "--json"]),
        ("plan-defaults", ["config", "plan-defaults", "--json"]),
        ("doctor", ["doctor", "--json"]),
    ]
    json_payloads: dict[str, dict[str, Any]] = {}
    for label, argv in json_cmds:
        proc = _run_offline_cli(argv, cwd=h.outside_dir, loop_home=empty_home, cli_worker=h.cli_worker)
        assert proc.returncode == 0, f"{label} failed: rc={proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True, f"{label} ok!=True: {payload}"
        assert _snapshot_tree(empty_home) == [], f"{label} wrote unexpected files into empty loop_home!"
        json_payloads[label] = payload

    show_data = json_payloads["show"]
    assert show_data["has_personal_preferences"] is False, show_data
    assert show_data["has_repo_preferences"] is False, show_data
    assert show_data["effective"]["confirm"] == DEFAULT_CONFIRM, show_data
    assert show_data["effective"]["gates"] == DEFAULT_GATES, show_data
    assert len(show_data["unclosable_baselines"]) == 5, show_data

    check_data = json_payloads["check"]
    assert check_data["layout_errors"] == [] and check_data["config_errors"] == [] and check_data["hints_errors"] == [], check_data

    pd_data = json_payloads["plan-defaults"]
    assert pd_data["auto_apply_active"] is False, pd_data
    assert pd_data["plan_defaults"]["gates"] == DEFAULT_GATES, pd_data
    assert pd_data["plan_defaults"]["confirm"] == DEFAULT_CONFIRM, pd_data

    doc_data = json_payloads["doctor"]
    assert doc_data["host_yaml_written"] is False, doc_data
    assert _check_doctor_entry(doc_data, "loop_home_layout")["ok"] is True, doc_data
    assert _check_doctor_entry(doc_data, "preferences")["ok"] is True, doc_data

    # 2) Rule isolation, hints notice & text-mode outputs must contain zero host-specific names / call tables
    for label in ("show", "check", "plan-defaults"):
        p = json_payloads[label]
        assert isinstance(p.get("rule_isolation"), str) and p["rule_isolation"].strip(), p
        assert isinstance(p.get("hints_notice"), str) and p["hints_notice"].strip(), p
        assert check_no_host_call_table(p["rule_isolation"]) == [], p["rule_isolation"]
        assert check_no_host_call_table(p["hints_notice"]) == [], p["hints_notice"]
    assert isinstance(doc_data.get("rule_isolation"), str) and doc_data["rule_isolation"].strip(), doc_data
    assert check_no_host_call_table(doc_data["rule_isolation"]) == [], doc_data["rule_isolation"]

    for argv in (
        ["config", "show"],
        ["config", "check"],
        ["config", "plan-defaults"],
        ["doctor", "--format", "text"],
    ):
        proc_txt = _run_offline_cli(argv, cwd=h.outside_dir, loop_home=empty_home, cli_worker=h.cli_worker)
        assert proc_txt.returncode == 0, f"{argv} failed: {proc_txt.stderr}"
        assert proc_txt.stdout.strip(), f"{argv} produced empty text output"
        assert check_no_host_call_table(proc_txt.stdout) == [], proc_txt.stdout
        assert _snapshot_tree(empty_home) == [], f"{argv} mutated empty loop_home!"

    # 3) Full end-to-end issue lifecycle under zero personal config (via Harness + indep_checker)
    h.update_config(models={})
    assert not (h.loop_home / "preferences.yaml").exists()
    assert not (h.loop_home / "hints.md").exists()
    assert not (h.loop_home / ".loop-config.json").exists()
    assert not (h.loop_home / "methods").exists()
    assert not (h.loop_home / "templates").exists()

    iss = h.new_issue("REQ5-CFG-1-零个人配置主链路", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(
            1,
            [("3.1", "核心交付"), ("5", "上线准备")],
            gates={"进入阶段交付": "自动", "进入上线准备": "自动"},
            confirm={"确认开工": "关", "合并进基线": "关", "合并主分支": "开"},
            retro=False,
        ),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    # 3.1: auto entry confirm -> brief -> receipt -> auto-confirm merge
    b31 = h.drain_auto_open(iss)
    assert b31["key"] == "brief:3.1#1", b31
    assert check_no_host_call_table(b31["brief"]) == [], b31["brief"]
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.drain_merge_auto_confirm(iss, "3.1", 1)

    # 5: auto entry confirm -> brief -> receipt -> mandatory human confirm 合并主分支 -> close -> 已结束
    b5 = h.drain_auto_open(iss)
    assert b5["key"] == "brief:5#1", b5
    assert check_no_host_call_table(b5["brief"]) == [], b5["brief"]
    h.submit_receipt(b5["fq_key"], _receipt_done_md(), workdir=b5["workdir"])

    out_m5 = h.next(iss)
    assert len(out_m5["actions"]) == 1 and out_m5["actions"][0]["type"] == "记待您确认并敲搭档", out_m5
    assert out_m5["actions"][0]["topic"] == "合并主分支", out_m5
    ak5 = h.execute_action(out_m5["actions"][0])["ask_key"]
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak5], cwd_role=ROLE_PARTNER)

    h.drain_actions(iss)
    final_iss = h.issue_data(iss)
    assert final_iss["state"] == "closed", final_iss
    assert "loop:已结束" in final_iss.get("labels", []), final_iss
    assert not (h.loop_home / "preferences.yaml").exists()
    assert not (h.loop_home / "hints.md").exists()


# ===========================================================================
# REQ5-CFG-2: Dual-platform root naming, reserved names, worktree detection
# ===========================================================================


def scenario_req5_cfg_2_layout_naming_and_worktree_detection(h: Harness) -> None:
    """REQ5-CFG-2: 非法 XXN_LOOP_HOME 拒收、双平台资产命名与 Windows 保留设备名拦截、默认工作树自动探测与角色目录无误报"""
    # 1) Reject illegal XXN_LOOP_HOME values (relative path & bare roots)
    for bad_home in ("relative/loop-home", "/", "C:\\"):
        p_bad = _run_offline_cli(
            ["config", "check", "--json"],
            cwd=h.outside_dir,
            loop_home=bad_home,
            cli_worker=h.cli_worker,
        )
        assert p_bad.returncode == 1, f"Expected rc=1 for XXN_LOOP_HOME={bad_home!r}, got {p_bad}"
        d_bad = json.loads(p_bad.stdout)
        assert d_bad["ok"] is False and d_bad["config_errors"], d_bad

    # 2) Pure dual-platform `validate_asset_rel_paths` coverage (runs identically on macOS & Windows)
    invalid_rel_paths = [
        "methods/bad:colon.md",
        "methods/bad*star.md",
        "methods/bad?quest.md",
        'methods/bad"quote.md',
        "methods/bad<lt.md",
        "methods/bad>gt.md",
        "methods/bad|pipe.md",
        "methods//empty-seg.md",
        "methods\\trail\\",
        "methods/ctrl\x07bell.md",
        "methods/trail-space ",
        "templates/trail-dot.",
        "methods/NUL.md",
        "templates/CON.txt",
        "templates/CON .txt",
        "handoff/COM\u00b9.txt",
        "methods/lpt9.yaml",
        "handoff/AUX",
        "methods/PRN.tar.gz",
    ]
    for bad_rel in invalid_rel_paths:
        errs = validate_asset_rel_paths([bad_rel])
        assert errs, f"validate_asset_rel_paths failed to reject {bad_rel!r}"

    clean_rel_paths = [
        "methods/common.md",
        "templates/brief.md",
        "handoff/stage-3.1-summary.md",
    ]
    assert validate_asset_rel_paths(clean_rel_paths) == []

    # Create cross-platform legal asset files on disk -> clean check & doctor on BOTH macOS & Windows
    clean_method = h.loop_home / "methods" / "custom-rule.md"
    clean_method.parent.mkdir(parents=True, exist_ok=True)
    clean_method.write_text("# 合法方法文档\n", encoding="utf-8")
    p_clean_cfg = h.cli("config", "check", "--json", cwd_role=ROLE_PARTNER)
    assert json.loads(p_clean_cfg.stdout)["ok"] is True
    p_clean_doc = h.cli("doctor", "--json", cwd_role=ROLE_PARTNER)
    assert json.loads(p_clean_doc.stdout)["ok"] is True

    # 3) On POSIX (`os.name != "nt"`), create real reserved-device filenames on disk and verify live scan + recovery
    if os.name != "nt":
        bad_disk_files = [
            h.loop_home / "methods" / "NUL.md",
            h.loop_home / "templates" / "CON .txt",
            h.loop_home / "handoff" / "COM\u00b9.txt",
        ]
        try:
            for fp in bad_disk_files:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("illegal on windows\n", encoding="utf-8")

            p_cfg_bad = h.cli("config", "check", "--json", cwd_role=ROLE_PARTNER, expect_ok=False)
            assert p_cfg_bad.returncode == 1, p_cfg_bad
            d_cfg_bad = json.loads(p_cfg_bad.stdout)
            assert d_cfg_bad["ok"] is False, d_cfg_bad
            joined_cfg = "\n".join(d_cfg_bad["layout_errors"])
            for expected_name in ("NUL.md", "CON .txt", "COM\u00b9.txt"):
                assert expected_name in joined_cfg, f"Missing {expected_name!r} in layout_errors: {d_cfg_bad}"

            p_doc_bad = h.cli("doctor", "--json", cwd_role=ROLE_PARTNER, expect_ok=False)
            assert p_doc_bad.returncode == 1, p_doc_bad
            d_doc_bad = json.loads(p_doc_bad.stdout)
            assert d_doc_bad["ok"] is False, d_doc_bad
            layout_chk = _check_doctor_entry(d_doc_bad, "loop_home_layout")
            assert layout_chk["ok"] is False, layout_chk
            joined_doc = "\n".join(layout_chk["errors"])
            for expected_name in ("NUL.md", "CON .txt", "COM\u00b9.txt"):
                assert expected_name in joined_doc, f"Missing {expected_name!r} in doctor layout errors: {layout_chk}"
        finally:
            for fp in bad_disk_files:
                if fp.exists():
                    fp.unlink()

        # After cleanup, both recover to rc=0, ok=True
        p_cfg_ok = h.cli("config", "check", "--json", cwd_role=ROLE_PARTNER)
        assert json.loads(p_cfg_ok.stdout)["ok"] is True
        p_doc_ok = h.cli("doctor", "--json", cwd_role=ROLE_PARTNER)
        assert json.loads(p_doc_ok.stdout)["ok"] is True

    # 4) Default worktree auto-discovery (root & nested `src/pkg`) vs role dir without mapping
    wt_root = h.loop_home / "work" / "xiet0104+demo-1" / "3.1#1" / "xiet0104+demo"
    wt_sub = wt_root / "src" / "pkg"
    wt_sub.mkdir(parents=True, exist_ok=True)
    wt_pref = wt_root / ".xxn-loop" / "preferences.yaml"
    wt_pref.parent.mkdir(parents=True, exist_ok=True)
    wt_pref.write_text("models:\n  stage: forbidden-in-repo\n", encoding="utf-8")

    for target_dir in (wt_root, wt_sub):
        p_wt_cfg = h.cli("config", "check", "--json", real_cwd=target_dir, expect_ok=False)
        assert p_wt_cfg.returncode == 1, p_wt_cfg
        d_wt_cfg = json.loads(p_wt_cfg.stdout)
        assert d_wt_cfg["ok"] is False, d_wt_cfg
        assert any("models" in err for err in d_wt_cfg["config_errors"]), d_wt_cfg

        p_wt_doc = h.cli("doctor", "--json", real_cwd=target_dir, expect_ok=False)
        assert p_wt_doc.returncode == 1, p_wt_doc
        d_wt_doc = json.loads(p_wt_doc.stdout)
        assert d_wt_doc["ok"] is False, d_wt_doc
        pref_chk = _check_doctor_entry(d_wt_doc, "preferences")
        assert pref_chk["ok"] is False and "models" in pref_chk.get("error", ""), pref_chk

    # Running in `<loop_home>/roles/搭档` with no repo_dirs mapping must NOT falsely flag the worktree
    p_role_cfg = h.cli("config", "check", "--json", cwd_role=ROLE_PARTNER)
    d_role_cfg = json.loads(p_role_cfg.stdout)
    assert d_role_cfg["ok"] is True, d_role_cfg

    p_role_doc = h.cli("doctor", "--json", cwd_role=ROLE_PARTNER)
    d_role_doc = json.loads(p_role_doc.stdout)
    assert d_role_doc["ok"] is True, d_role_doc


# ===========================================================================
# REQ5-CFG-3: 5-tier precedence, concurrency null clear, 5 baselines, hints
# ===========================================================================


def scenario_req5_cfg_3_five_tiers_baselines_and_hints(h: Harness) -> None:
    """REQ5-CFG-3: 五档优先级与冲突记录、个人并发清零遗留上限、五条不可关闭底线硬拦截、坏 hints.md 容错与 guard 只读放行"""
    # ------------------------------------------------------------------
    # Part A: 5-tier precedence via real offline CLI `loop config show --json`
    # ------------------------------------------------------------------
    home5 = h.dir / "home-5tier"
    home5.mkdir(parents=True, exist_ok=True)
    repo5 = h.dir / "repo-5tier"
    repo5.mkdir(parents=True, exist_ok=True)

    # Tier 1: Defaults only
    p_t1 = _run_offline_cli(["config", "show", "--json"], cwd=h.outside_dir, loop_home=home5, cli_worker=h.cli_worker)
    assert p_t1.returncode == 0, p_t1
    d_t1 = json.loads(p_t1.stdout)
    assert d_t1["sources"]["defaults"]["applied"] is True, d_t1["sources"]
    assert all(d_t1["sources"][k]["applied"] is False for k in ("legacy_auto_json", "personal_yaml", "repo_yaml", "explicit_config"))
    assert d_t1["effective"]["retro"] is True
    assert d_t1["effective"]["gates"]["进入阶段交付"] == "停"
    assert d_t1["effective"]["patrol"]["stale_minutes"] == 60
    assert d_t1["effective"]["concurrency"]["max_mainline_sessions"] is None
    assert d_t1["effective"]["models"]["stage"] is None
    assert len(d_t1["unclosable_baselines"]) == 5

    # Tier 2: Auto-discovered legacy `<loop_home>/.loop-config.json`
    (home5 / ".loop-config.json").write_text(
        json.dumps(
            {
                "owner": OWNER,
                "repos": [REPO],
                "retro": False,
                "review_limit": 4,
                "max_mainline_sessions": 1,
                "models": {"stage": "legacy-stage", "fix": "legacy-fix"},
                "patrol": {"stale_minutes": 45},
                "gates": {"进入阶段交付": "自动"},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    p_t2 = _run_offline_cli(["config", "show", "--json"], cwd=h.outside_dir, loop_home=home5, cli_worker=h.cli_worker)
    assert p_t2.returncode == 0, p_t2
    d_t2 = json.loads(p_t2.stdout)
    assert d_t2["sources"]["legacy_auto_json"]["applied"] is True, d_t2["sources"]
    assert d_t2["effective"]["retro"] is False
    assert d_t2["effective"]["review_limit"] == 4
    assert d_t2["effective"]["concurrency"]["max_mainline_sessions"] == 1
    assert d_t2["effective"]["models"]["stage"] == "legacy-stage"
    assert d_t2["effective"]["patrol"]["stale_minutes"] == 45
    assert d_t2["effective"]["gates"]["进入阶段交付"] == "自动"

    # Tier 3: Personal `<loop_home>/preferences.yaml` beats Tier 2
    (home5 / "preferences.yaml").write_text(
        "retro: true\n"
        "gates:\n"
        "  进入阶段交付: 停\n"
        "  进入环境验证: 自动\n"
        "concurrency:\n"
        "  max_mainline_sessions: 2\n"
        "models:\n"
        "  stage: personal-stage\n"
        "patrol:\n"
        "  stale_minutes: 35\n",
        encoding="utf-8",
    )
    p_t3 = _run_offline_cli(["config", "show", "--json"], cwd=h.outside_dir, loop_home=home5, cli_worker=h.cli_worker)
    assert p_t3.returncode == 0, p_t3
    d_t3 = json.loads(p_t3.stdout)
    assert d_t3["sources"]["personal_yaml"]["applied"] is True, d_t3["sources"]
    assert d_t3["effective"]["retro"] is True
    assert d_t3["effective"]["review_limit"] == 4
    assert d_t3["effective"]["gates"]["进入阶段交付"] == "停"
    assert d_t3["effective"]["concurrency"]["max_mainline_sessions"] == 2
    assert d_t3["effective"]["models"]["stage"] == "personal-stage"
    assert d_t3["effective"]["models"]["fix"] == "legacy-fix"
    assert d_t3["effective"]["patrol"]["stale_minutes"] == 35

    # Tier 4: Repo `<repo_dir>/.xxn-loop/preferences.yaml` beats Tier 3 & records conflicts
    repo5_pref = repo5 / ".xxn-loop" / "preferences.yaml"
    repo5_pref.parent.mkdir(parents=True, exist_ok=True)
    repo5_pref.write_text(
        "retro: false\n"
        "gates:\n"
        "  进入阶段交付: 自动\n"
        "patrol:\n"
        "  stale_minutes: 25\n",
        encoding="utf-8",
    )
    p_t4 = _run_offline_cli(
        ["config", "show", "--repo-dir", str(repo5), "--json"],
        cwd=h.outside_dir,
        loop_home=home5,
        cli_worker=h.cli_worker,
    )
    assert p_t4.returncode == 0, p_t4
    d_t4 = json.loads(p_t4.stdout)
    assert d_t4["sources"]["repo_yaml"]["applied"] is True, d_t4["sources"]
    assert d_t4["effective"]["retro"] is False
    assert d_t4["effective"]["gates"]["进入阶段交付"] == "自动"
    assert d_t4["effective"]["gates"]["进入环境验证"] == "自动"
    assert d_t4["effective"]["patrol"]["stale_minutes"] == 25
    conflicts_by_key = {c["key"]: c for c in d_t4["conflicts"]}
    assert set(conflicts_by_key) == {"gates.进入阶段交付", "patrol.stale_minutes", "retro"}, conflicts_by_key
    assert conflicts_by_key["gates.进入阶段交付"] == {
        "key": "gates.进入阶段交付",
        "personal": "停",
        "repo": "自动",
        "effective": "自动",
        "winner": "repo",
    }

    # Tier 5: Explicit `--config` non-empty fields win, while empty `models: {}` does NOT wipe personal `models`
    explicit_cfg = h.dir / "explicit-tier5.json"
    explicit_cfg.write_text(
        json.dumps(
            {
                "owner": OWNER,
                "repos": [REPO],
                "retro": True,
                "review_limit": 2,
                "models": {},
                "patrol": {"stale_minutes": 15},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    p_t5 = _run_offline_cli(
        ["--config", str(explicit_cfg), "config", "show", "--repo-dir", str(repo5), "--json"],
        cwd=h.outside_dir,
        loop_home=home5,
        cli_worker=h.cli_worker,
    )
    assert p_t5.returncode == 0, p_t5
    d_t5 = json.loads(p_t5.stdout)
    assert d_t5["sources"]["explicit_config"]["applied"] is True, d_t5["sources"]
    assert d_t5["sources"]["legacy_auto_json"]["applied"] is False, d_t5["sources"]
    assert d_t5["effective"]["retro"] is True
    assert d_t5["effective"]["review_limit"] == 2
    assert d_t5["effective"]["patrol"]["stale_minutes"] == 15
    assert d_t5["effective"]["models"]["stage"] == "personal-stage", d_t5["effective"]["models"]
    assert d_t5["effective"]["gates"]["进入阶段交付"] == "自动"

    # ------------------------------------------------------------------
    # Part B: Personal `concurrency.max_mainline_sessions: null` clears legacy JSON `max_mainline_sessions: 1`
    # ------------------------------------------------------------------
    iss1 = h.new_issue("REQ5-CFG-3-并发需求1", with_design_record=True)
    iss2 = h.new_issue("REQ5-CFG-3-并发需求2", with_design_record=True)
    plan_auto = _plan_md(
        1,
        [("3.1", "阶段交付")],
        gates={"进入阶段交付": "自动"},
        confirm={"确认开工": "关", "合并进基线": "关"},
        retro=False,
    )
    for iss in (iss1, iss2):
        h.record("plan", iss, plan_auto, cwd_role=ROLE_PARTNER)
        h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)

    b1 = h.drain_auto_open(iss1)
    assert b1["key"] == "brief:3.1#1"
    # Auto-confirm entry for iss2 so iss2 is immediately ready to open 3.1#1
    out_iss2_entry = h.next(iss2)
    assert len(out_iss2_entry["actions"]) == 1 and out_iss2_entry["actions"][0]["type"] == "记确认（自动通过）", out_iss2_entry
    h.execute_action(out_iss2_entry["actions"][0])

    legacy_home_cfg = h.loop_home / ".loop-config.json"
    personal_pref_path = h.loop_home / "preferences.yaml"
    legacy_home_cfg.write_text(
        json.dumps({"owner": OWNER, "repos": [REPO], "max_mainline_sessions": 1}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Without personal YAML: legacy cap=1 blocks iss2 with `等名额`
    p_cap1 = _run_offline_cli(
        ["--store", str(h.store), "next", "--json"],
        cwd=h.loop_home,
        loop_home=h.loop_home,
        cli_worker=h.cli_worker,
    )
    assert p_cap1.returncode == 0, f"next under legacy cap=1 failed: {p_cap1.stderr}"
    out_cap1 = json.loads(p_cap1.stdout)
    h.forge.reload()
    check_after_next(
        h.forge,
        h.real_home,
        OWNER,
        None,
        out_cap1,
        "REQ5-CFG-3:legacy-cap-1",
        config={"owner": OWNER, "repos": [REPO], "max_mainline_sessions": 1},
    )
    assert not any(a["type"] == "开会话" and a["issue"] == iss2 for a in out_cap1["actions"]), out_cap1
    assert any(w.get("issue") == iss2 and w.get("why") == "等名额" for w in out_cap1["waiting"]), out_cap1

    # Personal YAML sets `max_mainline_sessions: null` -> overrides legacy cap=1 -> iss2 immediately gets `开会话`!
    personal_pref_path.write_text("concurrency:\n  max_mainline_sessions: null\n", encoding="utf-8")
    p_cap_null = _run_offline_cli(
        ["--store", str(h.store), "next", "--json"],
        cwd=h.loop_home,
        loop_home=h.loop_home,
        cli_worker=h.cli_worker,
    )
    assert p_cap_null.returncode == 0, f"next under personal null cap failed: {p_cap_null.stderr}"
    out_cap_null = json.loads(p_cap_null.stdout)
    h.forge.reload()
    check_after_next(
        h.forge,
        h.real_home,
        OWNER,
        None,
        out_cap_null,
        "REQ5-CFG-3:personal-null-clears-legacy-cap",
        config={"owner": OWNER, "repos": [REPO], "max_mainline_sessions": None},
    )
    assert any(a["type"] == "开会话" and a["issue"] == iss2 and a["unit"] == "3.1" for a in out_cap_null["actions"]), out_cap_null
    assert not any(w.get("issue") == iss2 and w.get("why") == "等名额" for w in out_cap_null["waiting"]), out_cap_null

    # Clean up legacy/personal concurrency files before fail-closed checks
    legacy_home_cfg.unlink()
    personal_pref_path.unlink()

    # ------------------------------------------------------------------
    # Part C: Unclosable 5 baselines & fail-closed validation (config check + doctor)
    # ------------------------------------------------------------------
    def _assert_rejected(
        *,
        loop_home_dir: Path,
        repo_path: Path | None = None,
        explicit_json: Path | None = None,
        label: str,
    ) -> None:
        cfg_args = ["config", "check", "--json"]
        doc_args = ["doctor", "--json"]
        if explicit_json is not None:
            cfg_args = ["--config", str(explicit_json), *cfg_args]
            doc_args = ["--config", str(explicit_json), *doc_args]
        if repo_path is not None:
            cfg_args.extend(["--repo-dir", str(repo_path)])
        run_cwd = repo_path if repo_path is not None else h.outside_dir

        p_cfg = _run_offline_cli(cfg_args, cwd=run_cwd, loop_home=loop_home_dir, cli_worker=h.cli_worker)
        assert p_cfg.returncode == 1, f"[{label}] config check expected rc=1, got {p_cfg}"
        d_cfg = json.loads(p_cfg.stdout)
        assert d_cfg["ok"] is False and d_cfg["config_errors"], f"[{label}] config check payload: {d_cfg}"

        p_doc = _run_offline_cli(doc_args, cwd=run_cwd, loop_home=loop_home_dir, cli_worker=h.cli_worker)
        assert p_doc.returncode == 1, f"[{label}] doctor expected rc=1, got {p_doc}"
        d_doc = json.loads(p_doc.stdout)
        assert d_doc["ok"] is False, f"[{label}] doctor payload: {d_doc}"

    # C1: confirm.合并主分支: 关 in personal YAML, repo YAML, explicit --config JSON
    home_c1 = h.dir / "home-c1-personal"
    home_c1.mkdir()
    (home_c1 / "preferences.yaml").write_text("confirm:\n  合并主分支: 关\n", encoding="utf-8")
    _assert_rejected(loop_home_dir=home_c1, label="personal-merge-main-off")

    home_c2 = h.dir / "home-c2-repo"
    home_c2.mkdir()
    repo_c2 = h.dir / "repo-c2-merge-main"
    (repo_c2 / ".xxn-loop").mkdir(parents=True)
    (repo_c2 / ".xxn-loop" / "preferences.yaml").write_text("confirm:\n  合并主分支: 关\n", encoding="utf-8")
    _assert_rejected(loop_home_dir=home_c2, repo_path=repo_c2, label="repo-merge-main-off")

    home_c3 = h.dir / "home-c3-explicit"
    home_c3.mkdir()
    exp_bad = h.dir / "explicit-merge-main-off.json"
    exp_bad.write_text(
        json.dumps({"owner": OWNER, "repos": [REPO], "confirm": {"合并主分支": "关"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    _assert_rejected(loop_home_dir=home_c3, explicit_json=exp_bad, label="explicit-merge-main-off")

    # C2: Repo-scope forbidden keys (`concurrency`, `models`), unknown baseline bypass key, duplicate YAML keys
    repo_cases = [
        ("repo-concurrency", "concurrency:\n  max_mainline_sessions: 2\n"),
        ("repo-models", "models:\n  stage: sonnet\n"),
        ("repo-unknown-bypass", "skip_test_expectations: true\n"),
        ("repo-duplicate-key", "retro: true\nretro: false\n"),
    ]
    for case_name, yaml_body in repo_cases:
        rc_dir = h.dir / f"repo-{case_name}"
        (rc_dir / ".xxn-loop").mkdir(parents=True)
        (rc_dir / ".xxn-loop" / "preferences.yaml").write_text(yaml_body, encoding="utf-8")
        _assert_rejected(loop_home_dir=home_c3, repo_path=rc_dir, label=case_name)

    home_dup = h.dir / "home-personal-bad"
    home_dup.mkdir()
    for case_name, yaml_body in (
        ("personal-unknown-bypass", "skip_test_expectations: true\n"),
        ("personal-duplicate-key", "retro: true\nretro: false\n"),
    ):
        (home_dup / "preferences.yaml").write_text(yaml_body, encoding="utf-8")
        _assert_rejected(loop_home_dir=home_dup, label=case_name)

    # ------------------------------------------------------------------
    # Part D: Corrupt UTF-16 hints.md fault tolerance vs `config check`, + `loop guard` read-only allow
    # ------------------------------------------------------------------
    hints_path = h.loop_home / "hints.md"
    hints_path.write_bytes("# 损坏的 UTF-16 提示词\n- 不可中断主链路\n".encode("utf-16"))

    # `loop next --json` and `loop brief --action` MUST succeed rc=0 even with corrupt UTF-16 hints.md
    out_next_hints = h.next(iss2)
    open_acts = [a for a in out_next_hints["actions"] if a["type"] == "开会话" and a["unit"] == "3.1"]
    assert len(open_acts) == 1, out_next_hints
    b2 = h.execute_action(open_acts[0])
    assert b2["key"] == "brief:3.1#1", b2

    # `loop config check --json` MUST detect the corrupt hints.md and return valid JSON with rc=1, ok=False
    p_hints_chk = h.cli("config", "check", "--json", cwd_role=ROLE_PARTNER, expect_ok=False)
    assert p_hints_chk.returncode == 1, p_hints_chk
    d_hints_chk = json.loads(p_hints_chk.stdout)
    assert d_hints_chk["ok"] is False, d_hints_chk
    assert d_hints_chk["hints_errors"] and any("hints.md" in e for e in d_hints_chk["hints_errors"]), d_hints_chk
    assert d_hints_chk["config_errors"] == [] and d_hints_chk["layout_errors"] == [], d_hints_chk
    hints_path.unlink()

    # Open a real follow session (`跟进#1`) so `loop guard` tests real 搭档 / 阶段 / 跟进 workdirs
    h.record("follow", iss2, '---\naction: 开始\ngroup: "配置核验群"\n---\n开启跟进', cwd_role=ROLE_PARTNER)
    out_fol = h.next(iss2)
    fol_acts = [a for a in out_fol["actions"] if a["type"] == "开会话" and a["session"] == "跟进"]
    assert len(fol_acts) == 1, out_fol
    bfol = h.execute_action(fol_acts[0])

    for role_label, role_wd in (
        ("搭档", ROLE_PARTNER),
        ("阶段", b2["workdir"]),
        ("跟进", bfol["workdir"]),
    ):
        p_gd = h.guard("loop config show --json", cwd_role=role_wd)
        assert p_gd.returncode == 0, f"loop guard must allow read-only `loop config show --json` for {role_label}: {p_gd.stderr}"


# ===========================================================================
# REQ5-CFG-4: Live auto-transcription + mid-flight preference change alters `loop next`
# ===========================================================================


def scenario_req5_cfg_4_live_auto_transcribe_and_midflight_change(h: Harness) -> None:
    """REQ5-CFG-4: 工程覆盖进入阶段交付自动开工 + 中途改偏好开合并进基线使 loop next 动作变为人工确认 + --no-apply-preferences 与显式 confirm:null"""
    repo_dir = h.dir / "repo-cfg4"
    (repo_dir / ".xxn-loop").mkdir(parents=True, exist_ok=True)

    personal_pref = h.loop_home / "preferences.yaml"
    personal_pref.write_text(
        "gates:\n"
        "  进入阶段交付: 停\n"
        "confirm:\n"
        "  确认开工: 关\n"
        "  合并进基线: 关\n"
        "retro: false\n",
        encoding="utf-8",
    )
    repo_pref = repo_dir / ".xxn-loop" / "preferences.yaml"
    repo_pref.write_text(
        "gates:\n"
        "  进入阶段交付: 自动\n",
        encoding="utf-8",
    )

    iss = h.new_issue("REQ5-CFG-4-偏好抄录与中途改偏好", with_design_record=True)

    # 1) Partner submits bare plan v1 (no gates/confirm/retro) with --repo-dir
    f_p1 = h.write_md("plan_v1_bare", _bare_plan_md(1, [("3.1", "交付小阶段1"), ("3.2", "交付小阶段2")]))
    p_rec1 = h.cli(
        "record",
        "plan",
        "--issue",
        iss,
        "--file",
        str(f_p1),
        "--repo-dir",
        str(repo_dir),
        cwd_role=ROLE_PARTNER,
    )
    _assert_stdout_recorded(p_rec1)
    assert "gates.进入阶段交付" in p_rec1.stderr and "工程" in p_rec1.stderr, p_rec1.stderr

    folded_p1 = fold_issue(h.issue_data(iss), OWNER)
    assert folded_p1.plan is not None
    assert folded_p1.plan["gates"]["进入阶段交付"] == "自动", folded_p1.plan
    assert folded_p1.plan["confirm"]["确认开工"] == "关", folded_p1.plan
    assert folded_p1.plan["confirm"]["合并进基线"] == "关", folded_p1.plan
    assert folded_p1.plan["retro"] is False, folded_p1.plan

    # 2) Start issue -> 3.1 skips entry stop (auto-confirm -> open 3.1#1)
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    out_entry = h.next(iss)
    assert len(out_entry["actions"]) == 1 and out_entry["actions"][0]["type"] == "记确认（自动通过）", out_entry
    assert out_entry["actions"][0]["topic"] == "确认开工", out_entry
    assert out_entry["actions"][0]["confirm_key"].startswith("confirm:自动:确认开工:ask:入口:3.1:"), out_entry
    h.execute_action(out_entry["actions"][0])

    out_open31 = h.next(iss)
    assert len(out_open31["actions"]) == 1 and out_open31["actions"][0]["type"] == "开会话", out_open31
    assert out_open31["actions"][0]["unit"] == "3.1" and out_open31["actions"][0]["attempt"] == 1, out_open31
    b31 = h.execute_action(out_open31["actions"][0])
    assert b31["key"] == "brief:3.1#1", b31

    # 3.1#1 receipt + stop -> confirm.合并进基线 == 关 -> `loop next` emits auto-confirm + merge!
    h.submit_receipt(b31["fq_key"], _receipt_done_md(), workdir=b31["workdir"])
    h.ensure_pr(iss, "3.1#1")
    out_m31_auto = h.next(iss)
    assert len(out_m31_auto["actions"]) == 1 and out_m31_auto["actions"][0]["type"] == "记确认（自动通过）", out_m31_auto
    assert out_m31_auto["actions"][0]["topic"] == "合并进基线", out_m31_auto
    assert out_m31_auto["actions"][0]["confirm_key"].startswith("confirm:自动:合并进基线:3.1#1:"), out_m31_auto
    h.execute_action(out_m31_auto["actions"][0])

    out_m31_merge = h.next(iss)
    assert len(out_m31_merge["actions"]) == 1 and out_m31_merge["actions"][0]["type"] == "合进基线", out_m31_merge
    m31_res = h.execute_action(out_m31_merge["actions"][0])
    assert m31_res.get("merged") is True, m31_res

    # 3) Mid-flight preference change: personal enables `confirm.合并进基线: 开`, partner records bare plan v2
    personal_pref.write_text(
        "gates:\n"
        "  进入阶段交付: 停\n"
        "confirm:\n"
        "  确认开工: 关\n"
        "  合并进基线: 开\n"
        "retro: false\n",
        encoding="utf-8",
    )
    f_p2 = h.write_md("plan_v2_bare", _bare_plan_md(2, [("3.1", "交付小阶段1"), ("3.2", "交付小阶段2")]))
    p_rec2 = h.cli(
        "record",
        "plan",
        "--issue",
        iss,
        "--file",
        str(f_p2),
        "--repo-dir",
        str(repo_dir),
        cwd_role=ROLE_PARTNER,
    )
    _assert_stdout_recorded(p_rec2)
    assert "gates.进入阶段交付" in p_rec2.stderr and "工程" in p_rec2.stderr, p_rec2.stderr

    folded_p2 = fold_issue(h.issue_data(iss), OWNER)
    assert folded_p2.plan is not None and folded_p2.plan["version"] == 2
    assert folded_p2.plan["confirm"]["合并进基线"] == "开", folded_p2.plan
    assert folded_p2.plan["gates"]["进入阶段交付"] == "自动", folded_p2.plan
    assert folded_p2.plan["retro"] is False, folded_p2.plan

    # Historical completed 3.1 is NOT reopened; `loop next` directly opens 3.2#1
    out_open32 = h.next(iss)
    assert len(out_open32["actions"]) == 1 and out_open32["actions"][0]["type"] == "开会话", out_open32
    assert out_open32["actions"][0]["unit"] == "3.2" and out_open32["actions"][0]["attempt"] == 1, out_open32
    b32 = h.execute_action(out_open32["actions"][0])
    assert b32["key"] == "brief:3.2#1", b32

    # 3.2#1 receipt + stop -> `loop next` MUST change behavior: NO auto-confirm, emits manual ask `ask:合并进基线:3.2#1:...`!
    h.submit_receipt(b32["fq_key"], _receipt_done_md(), workdir=b32["workdir"])
    h.ensure_pr(iss, "3.2#1")
    out_m32_ask = h.next(iss)
    assert len(out_m32_ask["actions"]) == 1, out_m32_ask
    act_m32 = out_m32_ask["actions"][0]
    assert act_m32["type"] == "记待您确认并敲搭档", act_m32
    assert act_m32["topic"] == "合并进基线", act_m32
    assert act_m32["ask_key"].startswith(f"{iss}:ask:合并进基线:3.2#1:"), act_m32
    ak_m32 = h.execute_action(act_m32)["ask_key"]
    assert ak_m32.startswith("ask:合并进基线:3.2#1:"), ak_m32

    # Before user confirms, `loop next` waits and does NOT emit `合进基线`
    out_wait32 = h.next(iss)
    assert out_wait32["actions"] == [], out_wait32

    # After user confirms `同意`, `loop next` emits `合进基线` and completes 3.2
    h.record("confirm", iss, _confirm_md(decision="同意"), refs=[ak_m32], cwd_role=ROLE_PARTNER)
    out_m32_merge = h.next(iss)
    assert len(out_m32_merge["actions"]) == 1 and out_m32_merge["actions"][0]["type"] == "合进基线", out_m32_merge
    assert out_m32_merge["actions"][0]["unit"] == "3.2" and out_m32_merge["actions"][0]["attempt"] == 1, out_m32_merge
    m32_res = h.execute_action(out_m32_merge["actions"][0])
    assert m32_res.get("merged") is True, m32_res

    # 4) Verify `--no-apply-preferences` skips auto-transcription AND explicit `confirm: null` is preserved
    iss_opt = h.new_issue("REQ5-CFG-4-不抄录与显式null", with_design_record=True)

    f_no_apply = h.write_md(
        "plan_no_apply",
        _bare_plan_md(1, [("3.1", "验证不抄录")], extra_yaml_lines=["gates:", "  进入阶段交付: 停"]),
    )
    p_no_apply = h.cli(
        "record",
        "plan",
        "--issue",
        iss_opt,
        "--file",
        str(f_no_apply),
        "--repo-dir",
        str(repo_dir),
        "--no-apply-preferences",
        cwd_role=ROLE_PARTNER,
    )
    _assert_stdout_recorded(p_no_apply)
    assert "配置冲突提示" not in p_no_apply.stderr, p_no_apply.stderr
    folded_na = fold_issue(h.issue_data(iss_opt), OWNER)
    assert folded_na.plan is not None
    assert folded_na.plan["gates"] == {"进入阶段交付": "停"}, folded_na.plan
    assert "confirm" not in folded_na.plan, folded_na.plan
    assert "retro" not in folded_na.plan, folded_na.plan

    f_null_confirm = h.write_md(
        "plan_null_confirm",
        _bare_plan_md(2, [("3.1", "验证显式null")], extra_yaml_lines=["confirm: null"]),
    )
    p_null_confirm = h.cli(
        "record",
        "plan",
        "--issue",
        iss_opt,
        "--file",
        str(f_null_confirm),
        "--repo-dir",
        str(repo_dir),
        cwd_role=ROLE_PARTNER,
    )
    _assert_stdout_recorded(p_null_confirm)
    assert "gates.进入阶段交付" in p_null_confirm.stderr, p_null_confirm.stderr
    folded_nc = fold_issue(h.issue_data(iss_opt), OWNER)
    assert folded_nc.plan is not None
    assert folded_nc.plan["gates"]["进入阶段交付"] == "自动", folded_nc.plan
    assert folded_nc.plan["retro"] is False, folded_nc.plan
    assert "confirm" in folded_nc.plan and folded_nc.plan["confirm"] is None, folded_nc.plan


REQ5_CONFIG_SCENARIOS = [
    (
        "REQ5-CFG-1",
        "REQ5-CFG-1: 5.7 零个人配置离线只读零落盘、通用规则隔离无宿主对照表与完整端到端主链路",
        scenario_req5_cfg_1_zero_config_and_rule_isolation,
    ),
    (
        "REQ5-CFG-2",
        "REQ5-CFG-2: 5.7 双平台根目录命名规范、Windows 保留设备名隔离与默认工作树自动探测",
        scenario_req5_cfg_2_layout_naming_and_worktree_detection,
    ),
    (
        "REQ5-CFG-3",
        "REQ5-CFG-3: 5.7 五档优先级分层、个人并发清零遗留上限、五条不可关闭底线、坏 hints 容错与 guard 只读放行",
        scenario_req5_cfg_3_five_tiers_baselines_and_hints,
    ),
    (
        "REQ5-CFG-4",
        "REQ5-CFG-4: 5.7 工程覆盖自动开工与中途改偏好切换 loop next 动作（auto-confirm -> 人工确认）及 --no-apply-preferences / confirm:null",
        scenario_req5_cfg_4_live_auto_transcribe_and_midflight_change,
    ),
]
