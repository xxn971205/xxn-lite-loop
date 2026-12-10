"""Black-box contract scenarios for read-only `loop doctor` (V3-DOCTOR-1).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json

from gate.scenarios.run_scenarios import (
    OWNER,
    REPO,
    ROLE_PARTNER,
    Harness,
    _plan_md,
    _run_md,
)


def scenario_v3_doctor_1_readonly_self_check_contract(h: Harness) -> None:
    """V3-DOCTOR-1: loop doctor 纯只读自检、JSON/text 输出、废弃写盘参数拒收、残留旧 JSON 偏好键报告与工作会话只读执行"""
    host_yaml_path = h.loop_home / "host.yaml"
    assert not host_yaml_path.exists(), "fresh harness loop_home must not pre-create host.yaml"

    # 1) Default bare `loop doctor` -> strictly read-only, zero disk write, ok=True + rc=0
    p_ro = h.cli("doctor", cwd_role=ROLE_PARTNER)
    d_ro = json.loads(p_ro.stdout)
    assert d_ro["ok"] is True and d_ro["readonly"] is True, d_ro
    assert d_ro["hooks"]["scripts_ready"] is True, d_ro
    assert d_ro["cli_tools"]["git"] is True, d_ro
    assert not host_yaml_path.exists(), "read-only loop doctor must never write host.yaml"

    # 2) `--format text` renders Chinese summary ending with `下一步：loop help` without writing disk
    p_text = h.cli("doctor", "--format", "text", cwd_role=ROLE_PARTNER)
    assert "Loop 环境自检：通过" in p_text.stdout, p_text.stdout
    assert p_text.stdout.strip().splitlines()[-1] == "下一步：loop help", p_text.stdout
    assert not host_yaml_path.exists()

    # 3) Removed host.yaml / capability flags are rejected by argparse (rc=2, zero write)
    for bad_args in (
        ("doctor", "--write-host-yaml"),
        ("doctor", "--strict-host"),
        ("doctor", "--cap", "H7=false"),
    ):
        p_bad = h.cli(*bad_args, cwd_role=ROLE_PARTNER, expect_ok=False)
        assert p_bad.returncode == 2, (bad_args, p_bad)
        assert not host_yaml_path.exists()

    # 4) Residual legacy preference keys in `.loop-config.json` -> doctor still runs, reports keys & preferences.yaml, rc=1
    legacy_cfg = h.dir / "legacy-doctor.json"
    legacy_cfg.write_text(
        json.dumps({"owner": OWNER, "repos": [REPO], "models": {"stage": "old"}, "max_mainline_sessions": 2}),
        encoding="utf-8",
    )
    p_leg = h.cli("--config", str(legacy_cfg), "doctor", "--format", "text", cwd_role=ROLE_PARTNER, expect_ok=False)
    assert p_leg.returncode == 1, p_leg
    assert "models" in p_leg.stdout and "max_mainline_sessions" in p_leg.stdout and "preferences.yaml" in p_leg.stdout, p_leg.stdout
    assert p_leg.stdout.strip().splitlines()[-1] == "下一步：按上方异常项修复后重跑本命令", p_leg.stdout

    # 5) Open a real stage work session; read-only `loop doctor` from work session still succeeds rc=0
    iss = h.new_issue("V3-DOCTOR-1-只读体检", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "阶段交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    work_dir = h._resolve_target_cwd(b1["workdir"], None)

    p_work_ro = h.cli("doctor", real_cwd=work_dir)
    d_work_ro = json.loads(p_work_ro.stdout)
    assert d_work_ro["ok"] is True and d_work_ro["readonly"] is True, d_work_ro
    assert not host_yaml_path.exists()


DOCTOR_SCENARIOS = [
    (
        "V3-DOCTOR-1",
        "V3-DOCTOR-1: loop doctor 纯只读环境体检、JSON/text 输出、废弃写盘参数拒收与残留旧 JSON 偏好键报告",
        scenario_v3_doctor_1_readonly_self_check_contract,
    ),
]
