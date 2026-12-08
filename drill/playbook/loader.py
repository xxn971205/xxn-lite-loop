"""Pure-stdlib loader and dynamic issue binder for drill/playbook/frozen_playbook.yaml."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PLAYBOOK_PATH = Path(__file__).resolve().parent / "frozen_playbook.yaml"

_HARDCODED_ISSUE_RE = re.compile(r"(?<![A-Za-z0-9_])#[1-4]\b")
_HARDCODED_FEISHU_ID_RE = re.compile(r"\b(?:om_[A-Za-z0-9_]+|oc_[0-9a-fA-F]{16,})\b")
_ISSUE_REF_RE = re.compile(r"^[^#\s]+#[1-9]\d*$")
_REQUIRED_ROLES_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "full_5_12": ("R1", "R2", "R3", "R4"),
    "gitlab_diff_pack": ("R1", "R2"),
}


def load_frozen_playbook_bytes() -> tuple[bytes, str]:
    """Read frozen_playbook.yaml raw bytes (UTF-8, LF) and return `(raw_bytes, sha256_hex)`."""
    raw = PLAYBOOK_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return raw, digest


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
        return val[1:-1]
    if val == "true":
        return True
    if val == "false":
        return False
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def parse_frozen_playbook(text: str | None = None) -> dict[str, Any]:
    """Parse the static subset YAML structure of frozen_playbook.yaml using stdlib only."""
    if text is None:
        raw_bytes, _ = load_frozen_playbook_bytes()
        text = raw_bytes.decode("utf-8")

    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any] | list[Any]]] = [(-1, root)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        idx += 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if stripped.startswith("- "):
            if not isinstance(container, list):
                raise ValueError(f"unexpected list item at line {idx}: {raw_line!r}")
            item_text = stripped[2:].strip()
            container.append(_parse_scalar(item_text))
            continue

        if ":" not in stripped:
            raise ValueError(f"invalid YAML line {idx}: {raw_line!r}")
        key, _, rest = stripped.partition(":")
        key = key.strip()
        rest = rest.strip()
        if not isinstance(container, dict):
            raise ValueError(f"unexpected mapping entry at line {idx}: {raw_line!r}")

        if rest:
            container[key] = _parse_scalar(rest)
            continue

        # Look ahead to determine whether the nested block is a list or mapping.
        next_is_list = False
        for probe in lines[idx:]:
            p_strip = probe.strip()
            if not p_strip or p_strip.startswith("#"):
                continue
            p_indent = len(probe) - len(probe.lstrip(" "))
            if p_indent > indent and p_strip.startswith("- "):
                next_is_list = True
            break
        child: dict[str, Any] | list[Any] = [] if next_is_list else {}
        container[key] = child
        stack.append((indent, child))

    return root


def validate_no_hardcoded_bindings(text: str) -> None:
    """Assert frozen playbook text contains zero hardcoded #1-#4 refs or om_*/oc_* IDs."""
    bad_issues = _HARDCODED_ISSUE_RE.findall(text)
    if bad_issues:
        raise ValueError(f"frozen playbook must not hardcode #1-#4 issue numbers: {bad_issues}")
    bad_ids = _HARDCODED_FEISHU_ID_RE.findall(text)
    if bad_ids:
        raise ValueError(f"frozen playbook must not hardcode Feishu message/chat IDs: {bad_ids}")


def bind_playbook(
    manifest_issues: Mapping[str, str],
    *,
    profile: str,
) -> dict[str, Any]:
    """Dynamically bind role keys (`R1`..`R4` or `R1`..`R2`) to manifest issue refs."""
    if profile not in _REQUIRED_ROLES_BY_PROFILE:
        raise ValueError(f"unsupported profile: {profile!r}")
    required_roles = _REQUIRED_ROLES_BY_PROFILE[profile]
    if set(manifest_issues.keys()) != set(required_roles):
        raise ValueError(
            f"manifest_issues keys {sorted(manifest_issues.keys())} do not match profile {profile!r} ({list(required_roles)})"
        )

    raw_bytes, sha256_hex = load_frozen_playbook_bytes()
    raw_text = raw_bytes.decode("utf-8")
    validate_no_hardcoded_bindings(raw_text)
    parsed = parse_frozen_playbook(raw_text)

    seen_refs: set[str] = set()
    bound_demands: dict[str, dict[str, Any]] = {}
    raw_demands = parsed.get("demands")
    if not isinstance(raw_demands, dict):
        raise ValueError("frozen playbook missing demands mapping")

    for role in required_roles:
        ref = str(manifest_issues[role])
        if not _ISSUE_REF_RE.fullmatch(ref):
            raise ValueError(f"invalid issue ref for {role}: {ref!r}")
        if ref in seen_refs:
            raise ValueError(f"duplicate issue ref in manifest_issues: {ref!r}")
        seen_refs.add(ref)
        spec = dict(raw_demands[role])
        repo, num_str = ref.rsplit("#", 1)
        spec["role"] = role
        spec["issue_ref"] = ref
        spec["repo"] = repo
        spec["issue_number"] = int(num_str)
        if isinstance(spec.get("stages"), str):
            spec["stages"] = [s.strip() for s in spec["stages"].split(",") if s.strip()]
        if isinstance(spec.get("injections"), str):
            spec["injections"] = [s.strip() for s in spec["injections"].split(",") if s.strip()]
        bound_demands[role] = spec

    bound_faults: dict[str, dict[str, Any]] = {}
    for code, fspec in (parsed.get("fault_injections") or {}).items():
        if not isinstance(fspec, dict):
            continue
        entry = dict(fspec)
        role_key = entry.get("role")
        if role_key in manifest_issues:
            entry["issue_ref"] = manifest_issues[role_key]
        bound_faults[code] = entry

    return {
        "schema_version": parsed.get("schema_version"),
        "playbook_id": parsed.get("playbook_id"),
        "playbook_sha256": sha256_hex,
        "profile": profile,
        "trigger_keys": list(parsed.get("trigger_keys") or []),
        "sensitive_terms": list(parsed.get("sensitive_terms") or []),
        "e5_logical_keys": list(parsed.get("e5_logical_keys") or []),
        "issues": {role: manifest_issues[role] for role in required_roles},
        "demands": bound_demands,
        "fault_injections": bound_faults,
        "retro_review": dict(parsed.get("retro_review") or {}),
        "help_checkpoints": list(parsed.get("help_checkpoints") or []),
    }
