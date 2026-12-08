"""External host-neutral process bridge and isolation probe for Phase 3 real drills.

Strictly lives under `drill/host_bridge/` without modifying `src/xxn_lite_loop/`
(Decision #18: zero host-specific bindings in the protocol layer).
"""

from __future__ import annotations

from drill.host_bridge.isolation_probe import (
    IsolationProbeResult,
    PreferencesTracker,
    build_host_isolation_evidence,
    check_personal_rules_exclusion,
    probe_guard_hooks,
    run_strict_doctor,
    snapshot_initial_home,
)
from drill.host_bridge.session_bridge import HostSessionBridge, HostSessionRecord

__all__ = [
    "HostSessionBridge",
    "HostSessionRecord",
    "IsolationProbeResult",
    "PreferencesTracker",
    "build_host_isolation_evidence",
    "check_personal_rules_exclusion",
    "probe_guard_hooks",
    "run_strict_doctor",
    "snapshot_initial_home",
]
