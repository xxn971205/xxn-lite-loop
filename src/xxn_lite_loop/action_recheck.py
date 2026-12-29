"""Deterministic record keys, FQ lookup, action re-check, late-delivery predicate, and HostSessionStore helper."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .config_schema import _unique_config_repos, resolve_issue_owner, resolve_repo_owner
from .engine import (
    FoldedIssue,
    evaluate_issue,
    fold_issue,
    has_stop_trigger_before_delivery,
    issue_lifecycle,
    loop_next,
    has_any_session_limit,
)
from .follow import deterministic_follow_key
from .forge import ForgeError, HostSessionSnapshot, is_owned_loop_issue, issue_visible_to_owner, parse_fq_key
from .forge_http import run_readonly_bounded
from .pr_hydration import hydrate_issue_prs
from .schema import ValidationError
from .write_log import (
    WriteLogStore,
    canonicalize_issue_ref,
    derive_write_log_inflight,
    find_verified_duplicate_cids,
    has_non_takeover_void_issue_log,
    is_issue_takeover_pending,
    iter_issue_entries,
    load_write_log_entries,
    resolve_trusted_voided_ids,
    resolve_write_log_store,
)

__all__ = [
    "_deterministic_key",
    "_expected_record_key_for_action",
    "_extract_issue_from_action_key",
    "_is_late_before_delivery",
    "_recheck_action",
    "_resolve_action_or_issue_ref",
    "_resolve_fq_record",
    "RepoReadFaults",
    "collect_eval_inputs",
    "collect_eval_inputs_with_faults",
    "fold_issue_for_command",
    "hydrate_and_fold_issue",
    "query_host_sessions_for_eval",
    "query_trusted_host_snapshot",
    "recheck_close_all_steps_state",
]


def _untrusted_void_cids_if_logged(
    issue: dict[str, Any],
    owner: str,
    entries: Iterable[dict[str, Any]],
) -> set[int]:
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    issue_entries = list(iter_issue_entries(issue_ref, entries))
    if not has_non_takeover_void_issue_log(issue_ref, issue_entries):
        return set()
    _, untrusted = resolve_trusted_voided_ids(issue, owner, issue_entries, require_logged=True)
    return untrusted


def fold_issue_for_command(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
    extra_exclude_ids: Iterable[int] | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    verified_dup_cids: Iterable[int] | None = None,
    untrusted_void_cids: Iterable[int] | None = None,
    ignore_corrupt_log: bool = False,
) -> FoldedIssue:
    """Fold an issue while excluding verified `duplicate_delivery` and untrusted `void` comment IDs."""
    entries: list[dict[str, Any]] | None = write_log_entries
    if verified_dup_cids is None or untrusted_void_cids is None:
        if entries is None:
            entries = load_write_log_entries(
                write_log=write_log,
                forge=forge,
                fallback_dir=fallback_dir,
                ignore_corrupt_log=ignore_corrupt_log,
            )
    dup_cids = (
        set(verified_dup_cids)
        if verified_dup_cids is not None
        else find_verified_duplicate_cids(issue, owner, entries or [])
    )
    untrusted_voids = (
        set(untrusted_void_cids)
        if untrusted_void_cids is not None
        else _untrusted_void_cids_if_logged(issue, owner, entries or [])
    )
    exclude_ids = dup_cids | untrusted_voids
    if extra_exclude_ids:
        exclude_ids.update(extra_exclude_ids)
    return fold_issue(
        issue,
        owner,
        exclude_comment_ids=exclude_ids or None,
        write_log_entries=entries,
    )


def hydrate_and_fold_issue(
    forge: Any,
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    pending_store: Any | None = None,
    fallback_dir: Path | None = None,
    extra_exclude_ids: Iterable[int] | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    verified_dup_cids: Iterable[int] | None = None,
    untrusted_void_cids: Iterable[int] | None = None,
    ignore_corrupt_log: bool = False,
    force_mainline_check: bool = False,
    readonly_skip_merged_prs: bool = False,
) -> tuple[dict[str, Any], FoldedIssue]:
    entries: list[dict[str, Any]] | None = write_log_entries
    if verified_dup_cids is None or untrusted_void_cids is None:
        if entries is None:
            try:
                entries = load_write_log_entries(
                    write_log=write_log,
                    forge=forge,
                    fallback_dir=fallback_dir,
                    ignore_corrupt_log=ignore_corrupt_log,
                )
            except OSError:
                # Preserve one shared, conservative snapshot for PR ordering and folding.
                entries = []
    dup_cids = (
        set(verified_dup_cids)
        if verified_dup_cids is not None
        else find_verified_duplicate_cids(issue, owner, entries or [])
    )
    untrusted_voids = (
        set(untrusted_void_cids)
        if untrusted_void_cids is not None
        else _untrusted_void_cids_if_logged(issue, owner, entries or [])
    )
    hydrated = hydrate_issue_prs(
        forge,
        issue,
        owner,
        pending_store=pending_store,
        write_log=write_log,
        verified_dup_cids=dup_cids,
        untrusted_void_cids=untrusted_voids,
        ignore_corrupt_log=ignore_corrupt_log,
        force_mainline_check=force_mainline_check,
        readonly_skip_merged_prs=readonly_skip_merged_prs,
    )
    folded = fold_issue_for_command(
        hydrated,
        owner,
        write_log=write_log,
        forge=forge,
        fallback_dir=fallback_dir,
        extra_exclude_ids=extra_exclude_ids,
        write_log_entries=entries,
        verified_dup_cids=dup_cids,
        untrusted_void_cids=untrusted_voids,
        ignore_corrupt_log=ignore_corrupt_log,
    )
    return hydrated, folded


def query_trusted_host_snapshot(host_store: Any) -> HostSessionSnapshot | None:
    """Query full trusted HostSessionSnapshot (preserving top-level `management_sessions`)."""
    if host_store is None or not hasattr(host_store, "query_sessions"):
        return None
    snap = host_store.query_sessions()
    if not getattr(snap, "trusted", False):
        return None
    if isinstance(snap, HostSessionSnapshot):
        return snap
    raw_sessions = getattr(snap, "sessions", None)
    raw_mgmt = getattr(snap, "management_sessions", None)
    return HostSessionSnapshot(
        trusted=True,
        sessions=dict(raw_sessions) if isinstance(raw_sessions, dict) else {},
        error=str(getattr(snap, "error", "") or ""),
        updated_at=getattr(snap, "updated_at", None),
        management_sessions=dict(raw_mgmt) if isinstance(raw_mgmt, dict) else {},
    )


def query_host_sessions_for_eval(host_store: Any) -> dict[str, Any] | None:
    """Query H6 host session snapshot via HostSessionStore Protocol."""
    snap = query_trusted_host_snapshot(host_store)
    return snap.sessions if snap is not None else None


def _bound_owner_forge(forge: Any) -> Any | None:
    return None if getattr(forge, "_repo_targets", None) == {} else forge


def _issue_ref_of(issue: dict[str, Any]) -> str:
    return str(issue.get("ref") or f"{issue['repo']}#{issue['number']}")


def _is_target_issue_eligible(issue: dict[str, Any], owner: str, *, allow_ended_explicit: bool) -> bool:
    return is_owned_loop_issue(issue, owner) if allow_ended_explicit else issue_visible_to_owner(issue, owner)


def _hydrate_issue_pair(
    forge: Any,
    raw_issue: dict[str, Any],
    owner: str,
    *,
    wl_store: WriteLogStore | None,
    wl_entries: list[dict[str, Any]],
    ignore_corrupt_log: bool,
    readonly_skip_merged_prs: bool = False,
) -> tuple[dict[str, Any], set[int], set[int]]:
    dup_i = find_verified_duplicate_cids(raw_issue, owner, wl_entries)
    untrusted_i = _untrusted_void_cids_if_logged(raw_issue, owner, wl_entries)
    hydrated_i = hydrate_issue_prs(
        forge,
        raw_issue,
        owner,
        write_log=wl_store,
        verified_dup_cids=dup_i,
        untrusted_void_cids=untrusted_i,
        ignore_corrupt_log=ignore_corrupt_log,
        readonly_skip_merged_prs=readonly_skip_merged_prs,
    )
    return hydrated_i, dup_i, untrusted_i


_IssuePair = tuple[dict[str, Any], str, set[int], set[int]]


class RepoReadFaults:
    """Accumulate only read failures, in registration order after parallel reads."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._names = {r.casefold(): r for r in _unique_config_repos(config)}
        self._optional = {
            r.strip().casefold() for r, entry in config.get("repos_config", {}).items()
            if entry.get("allow_offline") is True
        }
        self.missing_owner: set[str] = set()
        self._complete: set[str] = set()
        self.incomplete: set[str] = set()
        self.offline: set[str] = set()
        self._first_error: ForgeError | ValidationError | None = None

    def record(self, repo: str, error: ForgeError | ValidationError) -> None:
        key = repo.strip().casefold()
        name = self._names.get(key, repo)
        self._complete.discard(name)
        if isinstance(error, ForgeError) and key in self._optional and name not in self.incomplete:
            self.offline.add(name)
        else:
            self.offline.discard(name)
            self.incomplete.add(name)
            if self._first_error is None:
                self._first_error = error

    @property
    def complete_repos(self) -> set[str]:
        return {repo.casefold() for repo in self._complete - self.incomplete - self.offline - self.missing_owner}

    def check_global(self) -> None:
        if self._first_error is not None and not self._complete:
            raise self._first_error

    def list_issues(
        self, forge: Any, config: dict[str, Any], repos: list[str], *,
        strict: set[str], include_ended: bool, screen: bool = False,
        closed_since: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        def read(repo: str) -> list[dict[str, Any]] | ForgeError | None:
            selected = repo.casefold() in strict
            try:
                owner = resolve_repo_owner(config, repo, forge=_bound_owner_forge(forge))
                if not owner:
                    return None
                ended = include_ended and (not strict or selected)
                if screen:
                    since = (closed_since or {}).get(repo.casefold())
                    by_state = getattr(forge, "list_loop_issues_by_state", None)
                    if since and callable(by_state):
                        by_ref = {}
                        for state, start in (("closed", since), ("open", None)):
                            for issue in by_state([repo], owner, state=state, updated_since=start,
                                                  include_ended=ended, include_comments=False):
                                ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
                                by_ref[canonicalize_issue_ref(ref).casefold()] = issue
                        return list(by_ref.values())
                    return list(forge.list_loop_issues([repo], owner, include_ended=ended, include_comments=False))
                return list(forge.list_loop_issues([repo], owner, include_ended=ended))
            except ForgeError as exc:
                if selected:
                    raise
                return exc

        results = run_readonly_bounded(repos, read, enabled=not getattr(forge, "self_hydrated_prs", False))
        issues = []
        for repo, result in zip(repos, results):
            if isinstance(result, ForgeError):
                self.record(repo, result)
            elif result is None:
                self.missing_owner.add(repo)
            else:
                self._complete.add(repo)
                issues.extend(result)
        return issues


def collect_eval_inputs_with_faults(
    forge: Any,
    config: dict[str, Any],
    *,
    issue_ref: str | None = None,
    include_ended: bool = False,
    allow_ended_explicit: bool = False,
    write_log: WriteLogStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    host_store: Any | None = None,
    ignore_corrupt_log: bool = False,
    prefetched_issue: tuple[dict[str, Any], set[int]] | None = None,
    readonly_skip_merged_prs: bool = False,
    target_repos: tuple[str, ...] = (),
    quota_only: bool = False,
    faults: RepoReadFaults | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any] | None, set[str]]:
    """Read-only collection of hydrated issues, trusted in-flight info, H6 host sessions, and faulted repos."""
    hstore = host_store if host_store is not None else forge
    wl_store = resolve_write_log_store(write_log, forge=forge)
    wl_entries = (
        write_log_entries
        if write_log_entries is not None
        else load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=ignore_corrupt_log)
    )
    owner_forge = _bound_owner_forge(forge)
    has_session_limit = has_any_session_limit(config)
    concurrent = not getattr(forge, "self_hydrated_prs", False)

    issue_pairs: list[_IssuePair] = []
    faults = faults or RepoReadFaults(config)

    def _hydrate_one(
        raw_iss: dict[str, Any], *, explicit: bool = False,
    ) -> _IssuePair | None:
        owner = resolve_issue_owner(config, raw_iss, forge=owner_forge)
        if not owner:
            return None
        if explicit:
            if not _is_target_issue_eligible(raw_iss, owner, allow_ended_explicit=allow_ended_explicit):
                return None
            if prefetched_issue is not None:
                return raw_iss, owner, prefetched_issue[1], _untrusted_void_cids_if_logged(raw_iss, owner, wl_entries)
        hydrated, duplicates, untrusted = _hydrate_issue_pair(
            forge,
            raw_iss,
            owner,
            wl_store=wl_store,
            wl_entries=wl_entries,
            ignore_corrupt_log=ignore_corrupt_log,
            readonly_skip_merged_prs=readonly_skip_merged_prs,
        )
        return hydrated, owner, duplicates, untrusted

    def _append_target_issue() -> None:
        assert issue_ref is not None
        raw = prefetched_issue[0] if prefetched_issue is not None else forge.get_issue(issue_ref)
        pair = _hydrate_one(raw, explicit=True)
        if pair is not None:
            issue_pairs.append(pair)

    if issue_ref and not has_session_limit:
        _append_target_issue()
    else:
        canon_target = canonicalize_issue_ref(issue_ref) if issue_ref else None
        targets = {r.casefold() for r in target_repos}
        repos = _unique_config_repos(config) if has_session_limit or not targets else list(target_repos)
        if quota_only and not issue_ref:
            repos = [r for r in repos if r.casefold() not in targets]
        strict = targets.copy()
        if canon_target:
            strict.add(canon_target.rsplit("#", 1)[0].casefold())
        raw_issues = faults.list_issues(
            forge, config, repos, strict=strict, include_ended=include_ended and not issue_ref,
        )
        listed_items = []
        target_seen = False
        for raw in raw_issues:
            is_target = (
                canonicalize_issue_ref(_issue_ref_of(raw)) == canon_target
                if issue_ref else raw["repo"].casefold() in targets
            )
            if is_target:
                if quota_only:
                    continue
                target_seen = True
            listed_items.append((raw, is_target))

        def _hydrate_listed_item(
            task: tuple[dict[str, Any], bool],
        ) -> _IssuePair | ForgeError | ValidationError | None:
            raw, is_target = task
            if is_target:
                if issue_ref and prefetched_issue is not None:
                    raw = prefetched_issue[0]
                return _hydrate_one(raw, explicit=bool(issue_ref))
            try:
                return _hydrate_one(raw)
            except (ForgeError, ValidationError) as exc:
                return exc

        results = run_readonly_bounded(listed_items, _hydrate_listed_item, enabled=concurrent)
        for (raw, _), result in zip(listed_items, results):
            if isinstance(result, (ForgeError, ValidationError)):
                faults.record(raw["repo"], result)
            elif result is not None:
                issue_pairs.append(result)
        if issue_ref and not target_seen and not quota_only:
            _append_target_issue()
        if not issue_ref and not targets:
            faults.check_global()

    issues = [i for i, _, _, _ in issue_pairs]
    inflight_by_issue: dict[str, dict[str, Any]] = {}
    for iss_item, owner, dup_item, untrusted_voids in issue_pairs:
        ref_item = _issue_ref_of(iss_item)
        wl_inflight = derive_write_log_inflight(iss_item, owner, wl_entries)
        inflight_by_issue[ref_item] = {
            "owner": owner,
            "exclude_cids": wl_inflight.partial_cids | set(dup_item) | untrusted_voids,
            "inflight_briefs": set(),
            "tampered_cids": set(),
            "takeover_pending": is_issue_takeover_pending(iss_item, owner, wl_entries),
        }

    host_sessions = None if quota_only else query_host_sessions_for_eval(hstore)
    return issues, inflight_by_issue, host_sessions, faults.incomplete


def collect_eval_inputs(
    forge: Any,
    config: dict[str, Any],
    *,
    issue_ref: str | None = None,
    include_ended: bool = False,
    allow_ended_explicit: bool = False,
    write_log: WriteLogStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    host_store: Any | None = None,
    ignore_corrupt_log: bool = False,
    prefetched_issue: tuple[dict[str, Any], set[int]] | None = None,
    readonly_skip_merged_prs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Backward-compatible 3-tuple wrapper over `collect_eval_inputs_with_faults`."""
    issues, inflight_by_issue, host_sessions, _ = collect_eval_inputs_with_faults(
        forge,
        config,
        issue_ref=issue_ref,
        include_ended=include_ended,
        allow_ended_explicit=allow_ended_explicit,
        write_log=write_log,
        write_log_entries=write_log_entries,
        host_store=host_store,
        ignore_corrupt_log=ignore_corrupt_log,
        prefetched_issue=prefetched_issue,
        readonly_skip_merged_prs=readonly_skip_merged_prs,
    )
    return issues, inflight_by_issue, host_sessions


def _deterministic_key(kind: str, rec: dict[str, Any], folded: Any) -> str:
    """5.1 deterministic key generation."""
    stage = rec.get("stage") or ""
    attempt = rec.get("attempt")
    if kind == "intake":
        return "intake"
    if kind == "design":
        return f"design:v{rec.get('version')}"
    if kind == "plan":
        return f"plan:v{rec.get('version')}"
    if kind == "run":
        existing = sum(1 for r in folded.records if r["kind"] == "run")
        return f"run:{existing + 1}"
    if kind == "brief":
        if not stage or attempt is None:
            raise ValidationError("brief 缺少 stage 或 attempt，无法生成 key")
        return f"brief:{stage}#{attempt}"
    if kind == "receipt":
        if not stage or attempt is None:
            raise ValidationError("receipt 缺少 stage 或 attempt，无法生成 key")
        return f"receipt:{stage}#{attempt}"
    if kind == "review":
        if not stage or attempt is None:
            raise ValidationError("review 缺少 stage 或 attempt，无法生成 key")
        return f"review:{stage}#{attempt}-r{rec.get('round')}"
    if kind == "problem":
        pid = rec.get("pid")
        if not pid:
            raise ValidationError("problem 缺少 pid，无法生成 key")
        existing = sum(1 for r in folded.records if r["kind"] == "problem" and r.get("pid") == pid)
        return f"problem:{pid}:{existing + 1}"
    if kind == "ruling":
        if not stage or attempt is None:
            raise ValidationError("ruling 缺少裁决单元 stage 或 attempt，无法生成 key")
        return f"ruling:{stage}#{attempt}"
    if kind == "ask":
        topic = rec.get("topic") or ""
        if stage and attempt is not None:
            return f"ask:{topic}:{stage}#{attempt}"
        raise ValidationError("ask 必须提供合法 key 或 (stage, attempt, topic)")
    if kind == "confirm":
        refs = rec.get("refs") or []
        for rk in refs:
            if rk in folded.asks:
                return f"confirm:{rk}"
        raise ValidationError("confirm 必须通过 refs 指向对应的 ask key 或显式提供 key")
    if kind == "follow":
        return deterministic_follow_key(rec, folded)
    if kind == "patrol":
        target = rec.get("target") or ""
        finding = rec.get("finding") or ""
        existing = sum(
            1
            for r in folded.records
            if r["kind"] == "patrol" and r.get("target") == target and r.get("finding") == finding
        )
        return f"patrol:{target}:{finding}:{existing + 1}"
    if kind == "bell":
        return f"bell:{rec.get('for')}"
    if kind == "merge":
        return f"merge:{rec.get('unit')}#{attempt}:失败"
    if kind == "stopped":
        return f"stopped:{rec.get('brief')}"
    if kind == "void":
        return f"void:{rec.get('comment')}"
    if kind == "close":
        existing = sum(1 for r in folded.records if r["kind"] == "close")
        return f"close:{existing + 1}"
    raise ValidationError(f"无法为 kind={kind!r} 生成确定性 key")


def _resolve_fq_record(
    forge: Any,
    config: dict[str, Any],
    fq_key: str,
    *,
    write_log: WriteLogStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    pre_issue: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """5.1 & 5.2 I6: Strictly parse `<repo>#<num>:<local_key>` and look up ONLY on that issue.
    Never guesses issue from cwd or scans repositories."""
    try:
        issue_ref, local_key = parse_fq_key(fq_key)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    iss = pre_issue if pre_issue is not None else forge.get_issue(issue_ref)
    folded = fold_issue_for_command(
        iss,
        resolve_issue_owner(config, iss, forge=_bound_owner_forge(forge), require_configured=True),
        write_log=write_log,
        forge=forge,
        write_log_entries=write_log_entries,
    )
    if local_key not in folded.by_key:
        raise KeyError(f"在 {issue_ref} 中未找到记录 {local_key}")
    return issue_ref, folded.by_key[local_key]


def _extract_issue_from_action_key(action_key: str) -> str | None:
    """Action keys embed `<issue>` as the 2nd colon-delimited segment, e.g. `open:o/r#1:3.2#1`."""
    parts = action_key.split(":", 2)
    if len(parts) >= 2 and ("#" in parts[1] or "!" in parts[1]):
        return parts[1]
    return None


def _resolve_action_or_issue_ref(action_key: str | None, issue_hint: str | None) -> str:
    """Resolve canonical issue ref from `--action` and/or `--issue` before acquiring `issue_lock` (I6)."""
    parsed_issue = _extract_issue_from_action_key(action_key) if action_key else None
    if issue_hint and parsed_issue and issue_hint != parsed_issue:
        raise ValidationError(
            f"--issue {issue_hint!r} 与 --action {action_key!r} 中的需求 {parsed_issue!r} 不一致（I6）"
        )
    issue_ref = parsed_issue or issue_hint
    if not issue_ref:
        raise ValidationError("必须提供 --issue 或可解析 issue 的 --action")
    return issue_ref


def _expected_record_key_for_action(action_key: str) -> str | None:
    parts = action_key.split(":", 2)
    if len(parts) < 2:
        return None
    prefix = parts[0]
    if prefix == "host-unavailable":
        return f"bell:{action_key}"
    if len(parts) < 3:
        return None
    _, _, rest = parts
    if prefix == "open":
        return f"brief:{rest}"
    if prefix == "stop":
        return f"stopped:brief:{rest}"
    if prefix == "ask":
        return rest
    if prefix == "auto-confirm":
        return rest
    if prefix in {
        "stop-fail",
        "corrupt",
        "external-close",
        "multi-assignee",
        "no-plan",
        "design-missing",
        "placeholder-3",
        "plan-incomplete",
        "ruling-lost",
        "patrol-warn",
        "unrecognized",
        "host-contradict",
        "reconcile-mismatch",
        "merge-evidence",
    }:
        return f"bell:{action_key}"
    return None


def _recheck_action(
    forge: Any,
    config: dict[str, Any],
    action_key: str,
    issue_hint: str | None = None,
    *,
    host_store: Any | None = None,
    write_log: WriteLogStore | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """5.1 #8 & 5.2 #5 pre-execution re-check:
    Reload Git, check if already recorded ('已存在'), else recompute loop next ('新记' / '已失效')."""
    forge.refresh()
    hstore = host_store if host_store is not None else forge
    if hstore is not forge and hasattr(hstore, "refresh"):
        hstore.refresh()

    issue_ref = _resolve_action_or_issue_ref(action_key, issue_hint)

    wl_store = resolve_write_log_store(write_log, forge=forge)

    # Read write-log once at recheck boundary (fail-closed on interior corruption) so PR hydration,
    # inflight evaluation, and command fold share one consistent duplicate-exclusion snapshot.
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
    owner = resolve_issue_owner(config, issue_ref, forge=_bound_owner_forge(forge), require_configured=True)
    raw_issue = forge.get_issue(issue_ref)
    dup_cids = find_verified_duplicate_cids(raw_issue, owner, wl_entries)
    untrusted_voids = _untrusted_void_cids_if_logged(raw_issue, owner, wl_entries)
    issue = hydrate_issue_prs(
        forge,
        raw_issue,
        owner,
        write_log=wl_store,
        verified_dup_cids=dup_cids,
        untrusted_void_cids=untrusted_voids,
    )
    wl_inflight = derive_write_log_inflight(issue, owner, wl_entries)
    exclude_ids = wl_inflight.partial_cids | set(dup_cids) | untrusted_voids
    folded = fold_issue(issue, owner, exclude_comment_ids=exclude_ids or None)

    # 1. Check if this action's record / platform effect ALREADY exists -> "已存在"
    rec_key = _expected_record_key_for_action(action_key)
    if rec_key is not None and rec_key in folded.by_key:
        return (
            "已存在",
            issue_ref,
            {
                "url": folded.comment_url_by_key[rec_key],
                "key": rec_key,
                "record": folded.by_key[rec_key],
                "body": folded.comment_body_by_key.get(rec_key, ""),
            },
        )

    if action_key.startswith(f"merge:{issue_ref}:"):
        ua_key = action_key.split(":", 2)[2]
        pr_entry = (issue.get("prs") or {}).get(ua_key)
        merged_by_other = (
            isinstance(pr_entry, dict)
            and bool(pr_entry.get("merged_by"))
            and pr_entry.get("merged_by") != ua_key
        )
        has_evidence_error = isinstance(pr_entry, dict) and (
            bool(pr_entry.get("error")) or pr_entry.get("merge_order_unknown") is True
        )
        merged_info = (issue.get("merged_prs") or {}).get(ua_key)
        has_trusted_order = (
            isinstance(merged_info, dict)
            and isinstance(merged_info.get("after_comment_id"), int)
            and not isinstance(merged_info.get("after_comment_id"), bool)
        )
        if not merged_by_other and not has_evidence_error and has_trusted_order:
            if isinstance(pr_entry, dict) and pr_entry.get("state") == "merged" and bool(pr_entry.get("merged")):
                return "已存在", issue_ref, {"merged": True, "unit_attempt": ua_key}
        fail_key = f"merge:{ua_key}:失败"
        if fail_key in folded.by_key:
            return (
                "已存在",
                issue_ref,
                {"merged": False, "url": folded.comment_url_by_key[fail_key], "key": fail_key, "record": folded.by_key[fail_key]},
            )

    if action_key.startswith(f"close:{issue_ref}:") and folded.close is not None:
        ck = folded.close["key"]
        return (
            "已存在",
            issue_ref,
            {"url": folded.comment_url_by_key.get(ck, ""), "key": ck, "record": folded.close},
        )

    if action_key.startswith(f"follow-stop-rec:{issue_ref}:"):
        toggle = folded.latest_follow_toggle()
        if toggle and toggle["action"] == "停":
            tk = toggle["key"]
            return (
                "已存在",
                issue_ref,
                {"url": folded.comment_url_by_key.get(tk, ""), "key": tk, "record": toggle},
            )

    if action_key.startswith(f"close-step:{issue_ref}:"):
        step = action_key.split(":", 2)[2]
        labels = set(issue.get("labels", []))
        if step == "close_issue" and issue.get("state") == "closed":
            return "已存在", issue_ref, {"step": step}
        if step == "label_retro" and ("loop:待复盘" in labels or "loop:已结束" in labels):
            return "已存在", issue_ref, {"step": step}
        if step == "label_done" and "loop:已结束" in labels and "loop:待复盘" not in labels:
            return "已存在", issue_ref, {"step": step}

    # 2. Recompute loop next -> if action still present: "新记", else: "已失效"
    if not issue_visible_to_owner(issue, owner):
        return "已失效", issue_ref, None

    all_issues, inflight_by_issue, host_sessions, incomplete_repos = collect_eval_inputs_with_faults(
        forge,
        config,
        issue_ref=issue_ref,
        allow_ended_explicit=False,
        write_log=wl_store,
        write_log_entries=wl_entries,
        host_store=hstore,
        ignore_corrupt_log=True,
        prefetched_issue=(issue, dup_cids),
    )
    next_out = loop_next(
        all_issues,
        config,
        issue_filter=issue_ref,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
        incomplete_repos=incomplete_repos,
    )
    for act in next_out["actions"]:
        if act["key"] == action_key:
            return "新记", issue_ref, act

    return "已失效", issue_ref, None


def recheck_close_all_steps_state(
    forge: Any,
    config: dict[str, Any],
    issue_ref: str,
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
    force_mainline_check: bool = False,
) -> tuple[dict[str, Any], FoldedIssue, str, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Re-fetch, hydrate, fold, and evaluate one Table A4 step for `loop close --all-steps`."""
    forge.refresh()
    hstore = host_store if host_store is not None else forge
    if hstore is not forge and hasattr(hstore, "refresh"):
        hstore.refresh()
    wl_store = resolve_write_log_store(write_log, forge=forge)
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
    owner = resolve_issue_owner(config, issue_ref, forge=_bound_owner_forge(forge), require_configured=True)
    raw_issue = forge.get_issue(issue_ref)
    hydrated_issue, folded = hydrate_and_fold_issue(
        forge,
        raw_issue,
        owner,
        write_log=wl_store,
        write_log_entries=wl_entries,
        ignore_corrupt_log=False,
        force_mainline_check=force_mainline_check,
    )
    host_sessions = query_host_sessions_for_eval(hstore)
    lifecycle = issue_lifecycle(folded)
    actions, waiting = evaluate_issue(
        folded,
        config,
        host_sessions=host_sessions,
        takeover_pending=is_issue_takeover_pending(hydrated_issue, owner, wl_entries),
    )
    return hydrated_issue, folded, lifecycle, actions, waiting, host_sessions


def _is_late_before_delivery(
    forge: Any,
    config: dict[str, Any],
    owner_folded: Any,
    unit_id: str,
    attempt: int | None,
    att_obj: Any,
    *,
    host_store: Any | None = None,
) -> bool:
    """P-1: Single-source pre-write late-delivery check aligned with `evaluate_issue` & `running_session_stop_reason`.
    Covers all stop triggers including transient A2 external close and A1 unvoided corrupted records,
    without misclassifying plain `run=off` pause (which does not emit 结束会话 for undelivered sessions)."""
    if has_stop_trigger_before_delivery(owner_folded, unit_id, att_obj):
        return True
    if attempt is None:
        return False
    host_sessions = query_host_sessions_for_eval(host_store if host_store is not None else forge)
    actions, _ = evaluate_issue(owner_folded, config, host_sessions=host_sessions)
    target_stop_key = f"stop:{owner_folded.ref}:{unit_id}#{attempt}"
    return any(
        act.get("type") == "结束会话" and act.get("key") == target_stop_key
        for act in actions
    )
