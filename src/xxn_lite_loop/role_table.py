"""Static `(command + args) -> role` authorization table for registered main checkouts (D2.3).

Under `registered_main_checkout`, management commands derive their role ONLY from this
explicit static table. Any combination not listed here (including unit commands, forbidden
commands, conflicting flag pairs, or unknown subcommands) is rejected (`None`).
"""

from __future__ import annotations

from typing import Literal

ManagementRole = Literal["搭档", "调度", "巡检"]

# D2.3: Static `(command, variant) -> management role` table.
# Any combination outside this table MUST be rejected under `registered_main_checkout`.
MAIN_CHECKOUT_COMMAND_ROLE_TABLE: dict[tuple[str, str | None], ManagementRole] = {
    # 调度
    ("brief", None): "调度",
    ("stop", None): "调度",
    ("merge", None): "调度",
    ("merge", "action"): "调度",
    ("merge", "to-test"): "调度",
    ("close", "action"): "调度",
    ("record", "action"): "调度",
    ("record", "ask"): "调度",
    ("record", "bell"): "调度",
    ("sync", "cleanup-obsolete-prs"): "调度",
    ("claim", "release"): "调度",
    # 巡检
    ("patrol", None): "巡检",
    ("record", "patrol"): "巡检",
    # 搭档
    ("desktop", "config-apply"): "搭档",
    ("new", None): "搭档",
    ("design", None): "搭档",
    ("reask", None): "搭档",
    ("ask-downgrade", None): "搭档",
    ("void", None): "搭档",
    ("init", None): "搭档",
    ("merge", "mainline"): "搭档",
    ("close", "result"): "搭档",
    ("sync", "plain"): "搭档",
    ("sync", "adopt-log"): "搭档",
    ("record", "intake"): "搭档",
    ("record", "plan"): "搭档",
    ("record", "run"): "搭档",
    ("record", "confirm"): "搭档",
    ("record", "follow"): "搭档",
    ("record", "problem"): "搭档",
    ("follow", "send"): "搭档",
    ("follow", "cursor"): "搭档",
    ("follow", "poll"): "搭档",
    ("follow", "fetch-media"): "搭档",
    ("retro", "redact"): "搭档",
    ("retro", "apply"): "搭档",
    ("retro", "notes"): "搭档",
}

# Record kinds accepted by `loop record <kind> --action ...` (scheduler-driven actions only).
MAIN_CHECKOUT_RECORD_ACTION_KINDS: frozenset[str] = frozenset({"ask", "confirm", "bell", "follow"})

# Unit-only write commands that MUST NEVER inherit a management role from `registered_main_checkout`.
# (`claim --release` is explicitly mapped in `MAIN_CHECKOUT_COMMAND_ROLE_TABLE`; all other `claim`
# invocations remain unit-only.)
MAIN_CHECKOUT_UNIT_ONLY_COMMANDS: frozenset[str] = frozenset({"receipt", "ruling", "pr", "claim"})

# Legacy forbidden subcommands that are always rejected.
MAIN_CHECKOUT_FORBIDDEN_COMMANDS: frozenset[str] = frozenset({"ask", "problem"})

__all__ = [
    "MAIN_CHECKOUT_COMMAND_ROLE_TABLE",
    "MAIN_CHECKOUT_FORBIDDEN_COMMANDS",
    "MAIN_CHECKOUT_RECORD_ACTION_KINDS",
    "MAIN_CHECKOUT_UNIT_ONLY_COMMANDS",
    "ManagementRole",
    "resolve_main_checkout_command_role",
]


def resolve_main_checkout_command_role(
    command: str,
    *,
    variant: str | None = None,
    action: str | None = None,
    mainline: bool = False,
    to_test: bool = False,
    update_branch: bool = False,
    kind: str | None = None,
    result: str | None = None,
    cleanup_obsolete_prs: bool = False,
    adopt_log: bool = False,
    release: bool = False,
    join: str | None = None,
    resume_claim: str | None = None,
    claim: str | None = None,
) -> ManagementRole | None:
    """Resolve the exact management role from the static D2.3 table, or return `None` to reject.

    Callers may pass either a pre-normalized `variant` OR raw CLI flags (`action`, `kind`,
    `result`, `cleanup_obsolete_prs`, `adopt_log`, `release`, `claim`). Conflicting or
    unlisted combinations always return `None`.
    """
    cmd = (command or "").strip()
    if not cmd or cmd in MAIN_CHECKOUT_FORBIDDEN_COMMANDS:
        return None
    if claim is not None and str(claim).strip():
        # `--claim` is unit-claim authorization, never main-checkout management role inference.
        return None

    if cmd == "merge" and (to_test or variant == "to-test"):
        if mainline or action or update_branch or variant not in (None, "to-test"):
            return None
        return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("merge", "to-test"))

    if variant is not None:
        return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get((cmd, variant))

    if cmd == "close":
        has_action = bool(action and str(action).strip())
        has_result = bool(result and str(result).strip())
        if has_action and has_result:
            return None
        if has_action:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("close", "action"))
        if has_result:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("close", "result"))
        return None

    if cmd == "merge":
        has_action = bool(action and str(action).strip())
        if has_action and mainline:
            return None
        if update_branch and (not mainline or has_action):
            return None
        if mainline:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("merge", "mainline"))
        if has_action:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("merge", "action"))
        return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("merge", None))

    if cmd == "sync":
        if cleanup_obsolete_prs and adopt_log:
            return None
        if cleanup_obsolete_prs:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("sync", "cleanup-obsolete-prs"))
        if adopt_log:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("sync", "adopt-log"))
        return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("sync", "plain"))

    if cmd == "record":
        has_action = bool(action and str(action).strip())
        k = (kind or "").strip()
        if has_action:
            if k not in MAIN_CHECKOUT_RECORD_ACTION_KINDS:
                return None
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("record", "action"))
        if not k or k == "action":
            return None
        return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("record", k))

    if cmd == "claim":
        if release and not join and not resume_claim:
            return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get(("claim", "release"))
        return None

    if cmd in {"follow", "retro"}:
        # Subaction must be supplied via `variant`.
        return None

    if cmd in {"receipt", "ruling", "pr"}:
        return None

    return MAIN_CHECKOUT_COMMAND_ROLE_TABLE.get((cmd, None))
