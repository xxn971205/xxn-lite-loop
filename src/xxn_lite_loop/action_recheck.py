"""Deterministic record keys, FQ lookup, action re-check, late-delivery predicate, and HostSessionStore helper."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, Iterable, Sequence

from .engine import (
    FoldedIssue,
    evaluate_issue,
    fold_issue,
    has_stop_trigger_before_delivery,
    loop_next,
)
from .pr_hydration import hydrate_issue_prs
from .receipt_intent import ReceiptIntentStore, evaluate_trusted_inflight
from .schema import ValidationError
from .store import issue_assignees, issue_visible_to_owner, parse_fq_key
from .write_log import (
    JsonlWriteLogStore,
    WriteLogStore,
    find_verified_duplicate_cids,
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
    "collect_eval_inputs",
    "fold_issue_for_command",
    "hydrate_and_fold_issue",
    "query_host_sessions_for_eval",
]


def _untrusted_void_cids_if_logged(
    issue: dict[str, Any],
    owner: str,
    entries: Iterable[dict[str, Any]],
) -> set[int]:
    """Return untrusted `void` comment IDs when local write-log already tracks this issue."""
    issue_ref = issue.get("ref") or f"{issue['repo']}#{issue['number']}"
    issue_entries = [e for e in entries if isinstance(e, dict) and e.get("issue") == issue_ref]
    if not issue_entries:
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
    return fold_issue(issue, owner, exclude_comment_ids=exclude_ids or None)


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
) -> tuple[dict[str, Any], FoldedIssue]:
    """Compute verified duplicate & untrusted void IDs once per snapshot and share across hydration and fold."""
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
    hydrated = hydrate_issue_prs(
        forge,
        issue,
        owner,
        pending_store=pending_store,
        write_log=write_log,
        verified_dup_cids=dup_cids,
        ignore_corrupt_log=ignore_corrupt_log,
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


def query_host_sessions_for_eval(host_store: Any) -> dict[str, Any] | None:
    """Query H6 host session snapshot via HostSessionStore Protocol."""
    if host_store is None or not hasattr(host_store, "query_sessions"):
        return None
    snap = host_store.query_sessions()
    return snap.sessions if getattr(snap, "trusted", False) else None


def _is_owned_loop_issue(issue: dict[str, Any], owner: str) -> bool:
    return owner in issue_assignees(issue) and "loop" in set(issue.get("labels", []))


def _list_issues_for_eval(
    forge: Any,
    repos: Sequence[str],
    owner: str,
    *,
    include_ended: bool = False,
) -> list[dict[str, Any]]:
    if not include_ended:
        return list(forge.list_loop_issues(repos, owner))
    try:
        sig = inspect.signature(forge.list_loop_issues)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = sig.parameters.values()
        if "include_ended" in sig.parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
            return list(forge.list_loop_issues(repos, owner, include_ended=True))
    list_all = getattr(forge, "list_all_issues", None)
    if callable(list_all):
        return [iss for iss in list_all(repos) if _is_owned_loop_issue(iss, owner)]
    raise ValidationError(
        "当前 Forge 适配器不支持 --include-ended 全量列出已结束需求，请改用 --issue <repo>#<number> 精准查询"
    )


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
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Read-only collection of hydrated issues, trusted in-flight info, and H6 host sessions."""
    owner = config["owner"]
    hstore = host_store if host_store is not None else forge
    wl_store = resolve_write_log_store(write_log, forge=forge)
    fb = wl_store.fallback_dir if isinstance(wl_store, JsonlWriteLogStore) else None
    if fb is None:
        getter = getattr(forge, "local_fallback_dir", None)
        if callable(getter):
            cand = getter()
            if cand is not None:
                fb = Path(cand)
    intent_store = ReceiptIntentStore(fallback_dir=fb)
    wl_entries = (
        write_log_entries
        if write_log_entries is not None
        else load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=ignore_corrupt_log)
    )

    raw_issues = _list_issues_for_eval(
        forge,
        config.get("repos", []),
        owner,
        include_ended=(include_ended and not issue_ref),
    )
    issue_pairs: list[tuple[dict[str, Any], set[int]]] = []
    for raw_i in raw_issues:
        dup_i = find_verified_duplicate_cids(raw_i, owner, wl_entries)
        hydrated_i = hydrate_issue_prs(
            forge,
            raw_i,
            owner,
            write_log=wl_store,
            verified_dup_cids=dup_i,
            ignore_corrupt_log=ignore_corrupt_log,
        )
        issue_pairs.append((hydrated_i, dup_i))

    if issue_ref:
        raw_iss = forge.get_issue(issue_ref)
        eligible = _is_owned_loop_issue(raw_iss, owner) if allow_ended_explicit else issue_visible_to_owner(raw_iss, owner)
        if eligible:
            if not any((i.get("ref") or f"{i['repo']}#{i['number']}") == issue_ref for i, _ in issue_pairs):
                dup_arg = find_verified_duplicate_cids(raw_iss, owner, wl_entries)
                iss = hydrate_issue_prs(
                    forge,
                    raw_iss,
                    owner,
                    write_log=wl_store,
                    verified_dup_cids=dup_arg,
                    ignore_corrupt_log=ignore_corrupt_log,
                )
                issue_pairs.append((iss, dup_arg))
        else:
            issue_pairs = [
                (i, d) for i, d in issue_pairs if (i.get("ref") or f"{i['repo']}#{i['number']}") != issue_ref
            ]

    issues = [i for i, _ in issue_pairs]
    inflight_by_issue: dict[str, dict[str, Any]] = {}
    for iss_item, dup_item in issue_pairs:
        ref_item = iss_item.get("ref") or f"{iss_item['repo']}#{iss_item['number']}"
        untrusted_voids = _untrusted_void_cids_if_logged(iss_item, owner, wl_entries)
        if ignore_corrupt_log:
            try:
                inf_info = evaluate_trusted_inflight(
                    ref_item,
                    iss_item,
                    owner,
                    intent_store,
                    wl_store,
                    config,
                    write_log_entries=wl_entries,
                    verified_dup_cids=dup_item,
                )
            except (OSError, ValidationError):
                inflight_by_issue[ref_item] = {
                    "exclude_cids": set(dup_item) | untrusted_voids,
                    "inflight_briefs": set(),
                    "tampered_cids": set(),
                }
                continue
        else:
            inf_info = evaluate_trusted_inflight(
                ref_item,
                iss_item,
                owner,
                intent_store,
                wl_store,
                config,
                write_log_entries=wl_entries,
                verified_dup_cids=dup_item,
            )
        inflight_by_issue[ref_item] = {
            "exclude_cids": inf_info.partial_cids | inf_info.verified_dup_cids | untrusted_voids,
            "inflight_briefs": inf_info.inflight_briefs,
            "tampered_cids": inf_info.tampered_cids,
        }

    host_sessions = query_host_sessions_for_eval(hstore)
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
        action = rec.get("action") or ""
        cursor = rec.get("cursor")
        if cursor:
            return f"follow:{action}:{cursor}"
        existing = sum(1 for r in folded.records if r["kind"] == "follow")
        return f"follow:{action}:{existing + 1}"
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
) -> tuple[str, dict[str, Any]]:
    """5.1 & 5.2 I6: Strictly parse `<repo>#<num>:<local_key>` and look up ONLY on that issue.
    Never guesses issue from cwd or scans repositories."""
    try:
        issue_ref, local_key = parse_fq_key(fq_key)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    iss = forge.get_issue(issue_ref)
    folded = fold_issue_for_command(iss, config["owner"], write_log=write_log, forge=forge)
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

    owner = config["owner"]
    issue_ref = _resolve_action_or_issue_ref(action_key, issue_hint)

    wl_store = resolve_write_log_store(write_log, forge=forge)
    fb = wl_store.fallback_dir if isinstance(wl_store, JsonlWriteLogStore) else None
    if fb is None and hasattr(forge, "local_fallback_dir") and callable(forge.local_fallback_dir):
        fb = forge.local_fallback_dir()
    intent_store = ReceiptIntentStore(fallback_dir=fb)

    # Read write-log once at recheck boundary (fail-closed on interior corruption) so PR hydration,
    # inflight evaluation, and command fold share one consistent duplicate-exclusion snapshot.
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
    raw_issue = forge.get_issue(issue_ref)
    dup_cids = find_verified_duplicate_cids(raw_issue, owner, wl_entries)
    untrusted_voids = _untrusted_void_cids_if_logged(raw_issue, owner, wl_entries)
    issue = hydrate_issue_prs(forge, raw_issue, owner, write_log=wl_store, verified_dup_cids=dup_cids)
    try:
        iss_inf = evaluate_trusted_inflight(
            issue_ref,
            issue,
            owner,
            intent_store,
            wl_store,
            config,
            write_log_entries=wl_entries,
            verified_dup_cids=dup_cids,
        )
        exclude_ids = iss_inf.partial_cids | iss_inf.verified_dup_cids | untrusted_voids
    except (OSError, ValidationError):
        exclude_ids = set(dup_cids) | untrusted_voids
    folded = fold_issue(issue, owner, exclude_comment_ids=exclude_ids or None)

    # 1. Check if this action's record / platform effect ALREADY exists -> "已存在"
    rec_key = _expected_record_key_for_action(action_key)
    if rec_key is not None and rec_key in folded.by_key:
        return (
            "已存在",
            issue_ref,
            {"url": folded.comment_url_by_key[rec_key], "key": rec_key, "record": folded.by_key[rec_key]},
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

    all_pairs: list[tuple[dict[str, Any], set[int]]] = []
    for raw_i in forge.list_loop_issues(config.get("repos", []), owner):
        dup_i = find_verified_duplicate_cids(raw_i, owner, wl_entries)
        all_pairs.append((hydrate_issue_prs(forge, raw_i, owner, write_log=wl_store, verified_dup_cids=dup_i), dup_i))
    if not any((i.get("ref") or f"{i['repo']}#{i['number']}") == issue_ref for i, _ in all_pairs):
        all_pairs.append((issue, dup_cids))
    all_issues = [i for i, _ in all_pairs]
    inflight_by_issue: dict[str, dict[str, Any]] = {}
    for iss_item, dup_item in all_pairs:
        ref_item = iss_item.get("ref") or f"{iss_item['repo']}#{iss_item['number']}"
        item_untrusted_voids = _untrusted_void_cids_if_logged(iss_item, owner, wl_entries)
        try:
            inf_item = evaluate_trusted_inflight(
                ref_item,
                iss_item,
                owner,
                intent_store,
                wl_store,
                config,
                write_log_entries=wl_entries,
                verified_dup_cids=dup_item,
            )
            inflight_by_issue[ref_item] = {
                "exclude_cids": inf_item.partial_cids | inf_item.verified_dup_cids | item_untrusted_voids,
                "inflight_briefs": inf_item.inflight_briefs,
                "tampered_cids": inf_item.tampered_cids,
            }
        except (OSError, ValidationError):
            if dup_item or item_untrusted_voids:
                inflight_by_issue[ref_item] = {
                    "exclude_cids": set(dup_item) | item_untrusted_voids,
                    "inflight_briefs": set(),
                    "tampered_cids": set(),
                }
    host_sessions = query_host_sessions_for_eval(hstore)
    next_out = loop_next(
        all_issues,
        config,
        issue_filter=issue_ref,
        host_sessions=host_sessions,
        inflight_by_issue=inflight_by_issue,
    )
    for act in next_out["actions"]:
        if act["key"] == action_key:
            return "新记", issue_ref, act

    return "已失效", issue_ref, None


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
