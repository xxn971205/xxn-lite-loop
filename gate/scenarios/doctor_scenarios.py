"""Black-box contract scenarios for 5.4 `loop doctor` and `<loop_home>/host.yaml` (V3-DOCTOR-1).

Imported and executed by run_scenarios.py under the unconditional independent checker hook.
"""

from __future__ import annotations

import json

from gate.scenarios.run_scenarios import (
    ROLE_PARTNER,
    Harness,
    _plan_md,
    _run_md,
)
from xxn_lite_loop.doctor import load_host_profile


def scenario_v3_doctor_1_host_self_check_and_yaml_contract(h: Harness) -> None:
    """V3-DOCTOR-1: loop doctor 只读自检、--capabilities+--write-host-yaml 原子落盘与往返、--strict-host 拒收未验证项、工作会话写盘拒收与零写入"""
    host_yaml_path = h.loop_home / "host.yaml"
    assert not host_yaml_path.exists(), "fresh harness loop_home must not pre-create host.yaml"

    # 1) Default bare `loop doctor` -> read-only, zero disk write, unverified + ok=True + rc=0
    p_ro = h.cli("doctor", cwd_role=ROLE_PARTNER)
    d_ro = json.loads(p_ro.stdout)
    assert d_ro["ok"] is True, d_ro
    assert d_ro["host_status"] == "unverified" and d_ro["host_eligible"] is None, d_ro
    assert d_ro["host_yaml_written"] is False, d_ro
    assert not host_yaml_path.exists(), "read-only loop doctor must never write host.yaml"
    assert d_ro["hooks"]["scripts_ready"] is True, d_ro
    assert d_ro["capabilities"]["H8"] == {"supported": None, "source": "unknown"}, d_ro

    # 2) `--strict-host` with unverified capabilities -> rc=1, host_status=ineligible, zero write
    p_strict_fail = h.cli("doctor", "--strict-host", cwd_role=ROLE_PARTNER, expect_ok=False)
    assert p_strict_fail.returncode == 1, p_strict_fail
    d_strict_fail = json.loads(p_strict_fail.stdout)
    assert d_strict_fail["ok"] is False and d_strict_fail["host_status"] == "ineligible", d_strict_fail
    assert d_strict_fail["rejection_reasons"], d_strict_fail
    assert not host_yaml_path.exists()

    # 3) Arbitrary `--host-yaml` path flag is forbidden (argparse rc=2, zero write)
    evil_yaml = h.dir / "evil-host.yaml"
    p_evil = h.cli("doctor", "--host-yaml", str(evil_yaml), cwd_role=ROLE_PARTNER, expect_ok=False)
    assert p_evil.returncode == 2, p_evil
    assert not evil_yaml.exists()

    # 4) Partner writes `<loop_home>/host.yaml` with `--capabilities` + `--cap` + `--strict-host` + `--write-host-yaml`
    caps_yaml = h.dir / "host-caps.yaml"
    caps_yaml.write_text(
        "H1: true\nH2: true\nH4: true\nH5: true\nH6: true\nH8: true\nH9: true\n",
        encoding="utf-8",
    )
    p_write = h.cli(
        "doctor",
        "--capabilities",
        str(caps_yaml),
        "--cap",
        "H7=false",
        "--strict-host",
        "--write-host-yaml",
        cwd_role=ROLE_PARTNER,
    )
    d_write = json.loads(p_write.stdout)
    assert d_write["ok"] is True and d_write["host_status"] == "eligible", d_write
    assert d_write["host_eligible"] is True and d_write["host_yaml_written"] is True, d_write
    assert d_write["degradations"] == [
        {"level": "C", "missing": "H7", "effect": "查偏离只看 Git 与 PR"}
    ], d_write
    assert host_yaml_path.is_file(), "host.yaml must be atomically written under <loop_home>"

    # Round-trip verification via `load_host_profile`
    loaded = load_host_profile(h.loop_home)
    assert loaded is not None
    assert loaded["v"] == 1 and loaded["host_status"] == "eligible" and loaded["host_eligible"] is True
    assert loaded["capabilities"]["H7"] == {"supported": False, "source": "declared"}
    assert loaded["capabilities"]["H3"] == {"supported": True, "source": "measured"}
    assert loaded["degradations"] == d_write["degradations"]
    saved_bytes = host_yaml_path.read_bytes()

    # 5) `--format text` renders Chinese summary without touching host.yaml
    p_text = h.cli("doctor", "--format", "text", cwd_role=ROLE_PARTNER)
    assert "Loop 宿主自检：通过" in p_text.stdout and "降级 C" in p_text.stdout, p_text.stdout
    assert host_yaml_path.read_bytes() == saved_bytes

    # 6) Open a real stage work session; work session calling `--write-host-yaml` (direct & cd-escape) MUST fail rc=1 with zero write!
    iss = h.new_issue("V3-DOCTOR-1-权限边界", with_design_record=True)
    h.record(
        "plan",
        iss,
        _plan_md(1, [("3.1", "阶段交付")], gates={"进入阶段交付": "自动"}, confirm={"确认开工": "关"}, retro=False),
        cwd_role=ROLE_PARTNER,
    )
    h.record("run", iss, _run_md("on"), cwd_role=ROLE_PARTNER)
    b1 = h.drain_auto_open(iss)
    work_dir = h._resolve_target_cwd(b1["workdir"], None)

    # 6a. Direct workdir write attempt -> rc=1, host.yaml unchanged
    p_work_deny = h.cli(
        "doctor",
        "--cap",
        "H7=true",
        "--write-host-yaml",
        real_cwd=work_dir,
        expect_ok=False,
    )
    assert p_work_deny.returncode == 1, p_work_deny
    assert host_yaml_path.read_bytes() == saved_bytes

    # 6b. Managed session cd-escape (`XXN_LOOP_SESSION_ROOT=<work_dir>`, `cwd=<outside>`) -> rc=1, host.yaml unchanged
    p_escape_deny = h.cli(
        "doctor",
        "--cap",
        "H7=true",
        "--write-host-yaml",
        real_cwd=h.outside_dir,
        env_extra={"XXN_LOOP_SESSION_ROOT": str(work_dir)},
        expect_ok=False,
    )
    assert p_escape_deny.returncode == 1, p_escape_deny
    assert host_yaml_path.read_bytes() == saved_bytes

    # 6c. Read-only `loop doctor` from work session still succeeds rc=0
    p_work_ro = h.cli("doctor", real_cwd=work_dir)
    d_work_ro = json.loads(p_work_ro.stdout)
    assert d_work_ro["ok"] is True and d_work_ro["host_status"] == "eligible" and d_work_ro["host_yaml_written"] is False
    assert host_yaml_path.read_bytes() == saved_bytes


DOCTOR_SCENARIOS = [
    (
        "V3-DOCTOR-1",
        "V3-DOCTOR-1: 5.4 loop doctor 只读自检、--capabilities+--write-host-yaml 落盘往返、--strict-host 拒收与工作会话越权写盘零写入",
        scenario_v3_doctor_1_host_self_check_and_yaml_contract,
    ),
]
