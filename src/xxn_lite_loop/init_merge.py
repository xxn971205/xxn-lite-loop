"""Config merge, registration diff, needs_answers, and confirm_argv helpers for `loop init`."""

from __future__ import annotations

import os
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config_schema import normalize_repo_groups
from .forge_factory import (
    RepoTargetConfig,
    _dedupe_slugs_ci,
    _normalize_host_key,
    _normalize_real_forge_kind,
    _repo_config_map,
    _repo_names,
    bind_repo_owners,
    configured_main_owner,
    infer_config_forge,
    origin_target_defaults,
    resolve_repo_targets,
)
from .forge_merge import normalize_merge_method
from .forge_remote import RealForgeKind, RemoteRepoInfo
from .onboarding import RepoRegistration, classify_repo_registration
from .schema import ValidationError

__all__ = [
    "_lookup_repo_entry",
    "_merge_loop_config",
    "build_confirm_argv",
    "compute_needs_answers",
    "compute_registration_summary",
    "extract_known_repo_state",
    "format_argv_for_platform",
]


def _fmt_val(val: Any) -> str:
    if val is None or val == "":
        return "(无)"
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _paths_equal(left: str, right: str) -> bool:
    try:
        return os.path.normcase(str(Path(left).expanduser().resolve())) == os.path.normcase(
            str(Path(right).expanduser().resolve())
        )
    except OSError:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _lookup_repo_entry(repos_cfg: Mapping[str, Mapping[str, Any]], slug: str) -> Mapping[str, Any] | None:
    if slug in repos_cfg:
        return repos_cfg[slug]
    needle = slug.strip().lower()
    return next((v for k, v in repos_cfg.items() if k.strip().lower() == needle), None)


def extract_known_repo_state(
    existing: Mapping[str, Any],
    *,
    repo: str | None,
    status: RepoRegistration,
    known_verify_cmd: str | None,
) -> dict[str, Any]:
    entry = None
    known_allow: bool | None = None
    known_extras: list[str] = []
    if repo and status in ("registered", "unbound"):
        entry = _lookup_repo_entry(_repo_config_map(existing), repo)
        if entry is not None and isinstance(entry.get("allow_no_ci"), bool):
            known_allow = entry["allow_no_ci"]
        needle = repo.strip().lower()
        known_extras = [r for r in _repo_names(existing) if r.lower() != needle]
    return {
        "verify_cmd": known_verify_cmd,
        "allow_no_ci": known_allow,
        "allow_mainline_merge": entry.get("allow_mainline_merge") if entry else None,
        "merge_method": entry.get("merge_method") if entry else None,
        "extra_repos": known_extras,
    }


def existing_targets(
    existing: Mapping[str, Any], *, repo: str, forge: RealForgeKind, origin_remote: RemoteRepoInfo | None,
) -> tuple[RealForgeKind, dict[str, RepoTargetConfig]]:
    main = next(iter(_repo_names(existing)), None)
    eff_origin = origin_remote
    if main and origin_remote:
        if main.casefold() == repo.casefold() == (origin_remote.repo or "").casefold():
            eff_origin = replace(origin_remote, repo=main)
        else:
            eff_origin = None

    top_forge = str(existing.get("forge") or "").strip().lower()
    default_forge = (
        _normalize_real_forge_kind(top_forge, field_desc="config.forge")
        if top_forge not in ("", "auto")
        else infer_config_forge(existing) or (eff_origin.forge if eff_origin else None)
    )
    if default_forge is None:
        repos_config = _repo_config_map(existing)
        repo_lower = repo.lower()
        unbound = [
            name for name in _repo_names(existing)
            if name.lower() != repo_lower and not (_lookup_repo_entry(repos_config, name) or {}).get("forge")
        ]
        if unbound:
            raise ValidationError(f"既有仓库平台未知，请先为既有仓库显式配置 forge（{', '.join(unbound)}）")
        default_forge = forge
    origin_host, origin_scheme = origin_target_defaults(existing, default_forge, eff_origin)
    targets = resolve_repo_targets(
        existing, default_forge=default_forge, default_host=origin_host, default_scheme=origin_scheme,
    )
    main_target = next(iter(targets.values()), None)
    prior = bind_repo_owners(targets, configured_main_owner(existing, main_target))
    return default_forge, prior


def _merge_loop_config(
    existing: Mapping[str, Any],
    *,
    repo: str,
    extra_repos: Sequence[str],
    forge: RealForgeKind,
    host: str,
    scheme: str,
    explicit_owner: str | None,
    allow_no_ci: bool | None,
    allow_no_ci_explicit: bool | None = None,
    allow_mainline_merge: bool | None = None,
    merge_method: str | None = None,
    repo_root: str | None,
    origin_remote: RemoteRepoInfo | None,
) -> dict[str, Any]:
    eff_allow_explicit = (allow_no_ci is not None) if allow_no_ci_explicit is None else allow_no_ci_explicit
    normalized_merge_method = (
        normalize_merge_method(merge_method, platform=forge, field_desc="--merge-method")
        if merge_method is not None
        else None
    )

    top_forge = str(existing.get("forge") or "").strip().lower()
    default_forge, prior = existing_targets(existing, repo=repo, forge=forge, origin_remote=origin_remote)
    main_target = next(iter(prior.values()), None)
    prior_by_lower = {name.lower(): name for name in prior}
    canonical_repo = prior_by_lower.get(repo.lower(), repo)
    requested = tuple(_dedupe_slugs_ci([prior_by_lower.get(r.lower(), r) for r in (repo, *extra_repos)]))
    for name in requested:
        target = prior.get(name)
        if target and (target.forge != forge or _normalize_host_key(target.host) != _normalize_host_key(host)):
            raise ValidationError(
                f"仓库 {name!r} 已在配置中绑定到 {target.forge} ({target.host})，"
                f"拒绝跨平台/跨主机覆盖为 {forge} ({host})"
            )

    merged = dict(existing)
    if not top_forge:
        merged["forge"] = default_forge if prior else forge
    if not str(merged.get("host") or "").strip():
        merged["host"] = main_target.host if main_target else host
    merged["repos"] = list(dict.fromkeys([*prior, *requested]))
    if explicit_owner and (not prior or merged["repos"] == [canonical_repo]):
        merged["owner"] = explicit_owner

    repos_cfg: dict[str, dict[str, Any]] = {}
    for name, target in prior.items():
        entry = dict(target.repo_config, forge=target.forge, host=target.host, scheme=target.scheme)
        if target.owner:
            entry["owner"] = target.owner
        repos_cfg[name] = entry

    if top_forge == "auto":
        merged_forge = main_target.forge if main_target else forge
    else:
        merged_forge = default_forge if prior or top_forge else forge
    top_scheme = str(merged.get("scheme") or "").strip().lower()
    for name in requested:
        if name != canonical_repo and name in prior:
            continue
        entry = repos_cfg.setdefault(name, {"forge": forge, "host": host, "allow_mainline_merge": False})
        if name != canonical_repo:
            entry["scheme"] = scheme
        elif scheme == "http" or (merged_forge == forge and top_scheme == "http"):
            entry["scheme"] = scheme
        else:
            entry.pop("scheme", None)
        if explicit_owner:
            entry["owner"] = explicit_owner
        if name == canonical_repo:
            if allow_no_ci is not None:
                entry["allow_no_ci"] = allow_no_ci
            elif name in prior:
                entry["allow_no_ci"] = bool(prior[name].repo_config.get("allow_no_ci", False))
            else:
                entry["allow_no_ci"] = False
            if allow_mainline_merge is not None:
                entry["allow_mainline_merge"] = allow_mainline_merge
            if normalized_merge_method is not None:
                entry["merge_method"] = normalized_merge_method
            if repo_root:
                entry["local_path"] = repo_root
        else:
            entry["allow_no_ci"] = False
    merged["repos_config"] = repos_cfg
    if "groups" in merged:
        merged["groups"] = normalize_repo_groups(merged)

    merged_targets = resolve_repo_targets(merged, default_forge=merged_forge)
    after = bind_repo_owners(merged_targets, configured_main_owner(merged, next(iter(merged_targets.values()))))
    for name, target in prior.items():
        prior_allow = bool(target.repo_config.get("allow_no_ci", False))
        expected_allow = (
            allow_no_ci if (name == canonical_repo and eff_allow_explicit and allow_no_ci is not None) else prior_allow
        )
        actual_allow = bool(after[name].repo_config.get("allow_no_ci", False))
        if actual_allow != expected_allow:
            flag_val = "yes" if actual_allow else "no"
            raise ValidationError(
                f"接入将改变仓库 {name!r} 的既有 allow_no_ci 设置，请显式传入 --allow-no-ci {flag_val}"
            )
        expected = (
            target.forge, target.host, scheme if name == canonical_repo else target.scheme,
            (explicit_owner or target.owner) if name == canonical_repo else target.owner,
        )
        actual = after[name]
        if (actual.forge, actual.host, actual.scheme, actual.owner) != expected:
            raise ValidationError(f"接入将改变仓库 {name!r} 的既有绑定，请先明确配置该仓库的 owner")
    return merged


def _effective_scheme(entry: Mapping[str, Any], cfg: Mapping[str, Any]) -> str:
    return str(entry.get("scheme") or cfg.get("scheme") or "https").strip().lower()


def compute_registration_summary(
    existing: Mapping[str, Any],
    planned: Mapping[str, Any],
    *,
    repo: str,
    repo_root: str | None,
    known_verify_cmd: str | None,
    hints_verify_cmd: str | None,
) -> dict[str, Any]:
    """Compute `registration` diff summary using the shared `classify_repo_registration` rule."""
    repos_before = _repo_names(existing)
    repos_after = _repo_names(planned)
    before_lower = {r.lower() for r in repos_before}
    added_repos = [r for r in repos_after if r.lower() not in before_lower]
    before_cfg = _repo_config_map(existing)
    after_cfg = _repo_config_map(planned)
    status = classify_repo_registration(
        repo,
        repo_dir=repo_root,
        registered_repos=repos_before,
        repos_config=before_cfg,
    )

    changes: list[str] = []
    added_lower = {r.lower() for r in added_repos}
    for name in repos_after:
        after_entry = _lookup_repo_entry(after_cfg, name) or {}
        if name.lower() in added_lower:
            for key in ("forge", "host", "scheme", "owner", "allow_no_ci", "allow_mainline_merge", "merge_method", "local_path"):
                if key in after_entry and after_entry[key] is not None:
                    changes.append(f"{name}.{key}: (无) → {_fmt_val(after_entry[key])}")
            continue
        before_entry = _lookup_repo_entry(before_cfg, name) or {}
        for key in ("forge", "host", "owner", "allow_no_ci", "allow_mainline_merge", "merge_method", "local_path"):
            old_v, new_v = before_entry.get(key), after_entry.get(key)
            if key == "local_path" and isinstance(old_v, str) and isinstance(new_v, str) and _paths_equal(old_v, new_v):
                continue
            if old_v != new_v:
                changes.append(f"{name}.{key}: {_fmt_val(old_v)} → {_fmt_val(new_v)}")
        old_scheme = _effective_scheme(before_entry, existing)
        new_scheme = _effective_scheme(after_entry, planned)
        if old_scheme != new_scheme:
            changes.append(f"{name}.scheme: {old_scheme} → {new_scheme}")

    if hints_verify_cmd and hints_verify_cmd != (known_verify_cmd or ""):
        changes.append(f"hints.md.verify_cmd: {_fmt_val(known_verify_cmd)} → {hints_verify_cmd}")

    noop = (status == "registered") and (not added_repos) and (not changes)
    return {
        "status": status,
        "repos_before": repos_before,
        "repos_after": repos_after,
        "added_repos": added_repos,
        "changes": changes,
        "noop": noop,
    }


def compute_needs_answers(
    *,
    will_write_repo: bool,
    status: RepoRegistration,
    has_ci: bool,
    mode: str | None,
    extra_repos: Sequence[str],
    allow_no_ci: str | None,
    allow_mainline_merge: str | None,
    verify_cmd: str | None,
    known: Mapping[str, Any],
    needs_owner: bool = False,
) -> list[str]:
    if not will_write_repo:
        return []
    missing: list[str] = ["owner"] if needs_owner else []
    if status == "unregistered" and mode is None and not extra_repos:
        missing.append("mode")
    if (not has_ci) and (known.get("allow_no_ci") is None) and (allow_no_ci is None):
        missing.append("allow_no_ci")
    if status == "unregistered" and allow_mainline_merge is None:
        missing.append("allow_mainline_merge")
    if (known.get("verify_cmd") is None) and (verify_cmd is None):
        missing.append("verify_cmd")
    return missing


def build_confirm_argv(
    *,
    env_only: bool,
    will_write_repo: bool,
    needs_answers: Sequence[str],
    repo_dir: str,
    status: RepoRegistration,
    repos_before: Sequence[str],
    repo_override: str | None,
    forge_override: str | None,
    host_override: str | None,
    owner_override: str | None,
    mode: str | None,
    resolved_mode: str,
    resolved_extras: Sequence[str],
    allow_no_ci_arg: str | None,
    effective_allow_no_ci: bool,
    allow_mainline_merge: bool | None = None,
    merge_method_arg: str | None = None,
    verify_cmd_arg: str | None,
    resolved_verify: str,
    known: Mapping[str, Any],
    config_path: Path | None = None,
) -> list[str] | None:
    """Build minimal executable argv starting with `['loop', 'init', ...]` when `needs_answers` is empty."""
    if needs_answers:
        return None
    argv = ["loop"]
    if config_path is not None:
        argv.append(f"--config={config_path}")
    argv.append("init")
    if env_only:
        return [*argv, "--env-only", "--confirm"]
    argv.extend(["--repo-dir", repo_dir])
    if not will_write_repo:
        return [*argv, "--confirm"]
    if repo_override:
        argv.extend(["--repo", repo_override])
    if forge_override:
        argv.append(f"--forge={forge_override}")
    if host_override:
        argv.append(f"--host={host_override}")
    if owner_override:
        argv.append(f"--owner={owner_override}")

    before_lower = {r.lower() for r in repos_before}
    deduped_extras = _dedupe_slugs_ci(resolved_extras)
    new_extras = [r for r in deduped_extras if r.lower() not in before_lower]
    if status == "unregistered":
        argv.append(f"--mode={resolved_mode}")
        if resolved_mode == "multi":
            for ex in deduped_extras:
                argv.append(f"--extra-repo={ex}")
    else:
        if mode == "multi" and deduped_extras:
            argv.append("--mode=multi")
        for ex in new_extras:
            argv.append(f"--extra-repo={ex}")

    known_allow = known.get("allow_no_ci")
    if allow_no_ci_arg is not None and (known_allow is None or effective_allow_no_ci != known_allow):
        argv.append("--allow-no-ci=yes" if effective_allow_no_ci else "--allow-no-ci=no")
    if allow_mainline_merge is not None:
        argv.append("--allow-mainline-merge=yes" if allow_mainline_merge else "--allow-mainline-merge=no")
    if merge_method_arg is not None:
        argv.append(f"--merge-method={merge_method_arg}")

    known_verify = known.get("verify_cmd")
    if verify_cmd_arg is not None and (known_verify is None or resolved_verify != known_verify):
        argv.append(f"--verify-cmd={resolved_verify}")

    argv.append("--confirm")
    return argv


def format_argv_for_platform(argv: Sequence[str]) -> str:
    """Format an argv list for human display according to the current OS shell conventions."""
    if os.name == "nt":
        parts: list[str] = []
        for tok in argv:
            if not tok or any(ch.isspace() or ch in "\"'`$;&|<>()" for ch in tok):
                parts.append("'" + tok.replace("'", "''") + "'")
            else:
                parts.append(tok)
        return " ".join(parts)
    return shlex.join(argv)
