"""5.5 Patrol CLI command (`loop patrol`): read-only dry-run, Step 1A/1B screening & Step 2 locked verification."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .action_recheck import RepoReadFaults, _bound_owner_forge, _untrusted_void_cids_if_logged, collect_eval_inputs_with_faults
from .baseline_integrity import collect_issue_anchors, extract_trusted_remote_anchors
from .claim_store import list_unreleased_claim_issue_refs
from .ledger_sync import actual_ledger, ended_view_digest, ledger_anchor_refs
from .patrol_store import build_ended_anchor
from .patrol_watermark import ClosedScan, repo_key, residual_refs, settled_anchor
from .repo_scope import RepoScope, resolve_repo_scope
from .config_layers import resolve_patrol_grace_seconds_map
from .config_schema import _unique_config_repos, normalize_repo_groups, resolve_issue_owner
from .telemetry_metrics import sanitize_session_telemetry
from .engine import (
    resolve_issue_participating_repos,
    BRIEF_KEY_RE,
    FoldedIssue,
    _unit_has_delivery,
    all_running_briefs,
    all_unstopped_briefs,
    fold_issue,
    has_any_session_limit,
    is_merge_unit,
    issue_lifecycle,
)
from .engine.lifecycle import _session_already_pending_stop
from .file_locks import atomic_write_json, file_lock
from .forge import ForgeError, ForgeNetworkError, ForgeRateLimitError, HostSessionSnapshot, UnavailableHostSessionStore
from .http_etag_cache import readonly_etag_cache_scope
from .patrol_probe import probe_zero_token_patrol_capability, summarize_patrol_capability
from .patrol_runtime import (
    PatrolRuntimeStore,
    _build_issue_cache_fingerprint,
    _collect_management_context_reminders,
    _collect_time_based_reminders_and_handoff,
    _collect_unverified_session_stale_reminders,
    _elapsed_seconds_since,
    _ended_anchor_matches,
    _evaluate_view_sync_for_issue,
    _has_host_running_session_for_issue,
    _is_ended_label_legitimate,
    _parse_iso_dt,
    _patrol_thresholds,
    _takeover_fingerprint_matches,
)
from .pr_hydration import _resolve_hydration_fold, hydrate_issue_prs
from .reconcile import commit_pending_duplicates, reconcile_issue_with_state
from .redact_vocab import outbound_guard, sanitize_outbound_sensitive_in_value, sanitize_outbound_sensitive_text
from .remote_path_guard import sanitize_local_machine_paths, sanitize_local_paths_in_value
from .schema import ValidationError, parse_comment_record
from .session_context import resolve_session_context
from .forge import is_owned_loop_issue, issue_visible_to_owner
from .write_log import (
    WriteLogCorruptedError,
    WriteLogStore,
    analyze_issue_write_log,
    canonicalize_issue_ref,
    find_verified_duplicate_cids,
    has_non_takeover_void_issue_log,
    is_issue_takeover_pending,
)
from .write_ops import (
    CommitStageError,
    _issue_lock_for,
    _require_management_ctx,
    _require_workdir_ctx,
    _resolve_fallback_dir,
    _resolve_write_log,
    issue_anomaly_view_freeze_reason,
    record_entry,
    require_issue_not_takeover_pending,
)

__all__ = [
    "PatrolRuntimeStore",
    "cmd_patrol",
]


def _canonical_reconcile_evidence_sig(evidence: Any) -> str:
    if isinstance(evidence, list):
        normalized = [
            {k: v for k, v in item.items() if k != "category"} if isinstance(item, dict) else item
            for item in evidence
        ]
        return json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return json.dumps(evidence, ensure_ascii=False, sort_keys=True)


def _canonical_step2_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, Mapping):
        return {k: v for k, v in payload.items() if k not in {"obs_id", "observed_at", "evidence_sig"}}
    return {"items": payload}


def _canonical_step2_sig(payload: Any) -> str:
    norm = _canonical_step2_payload(payload)
    raw = json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_step2_evidence(raw_ev: Any, obs_id: str, observed_at_raw: Any) -> tuple[dict[str, Any], str]:
    """Normalize any Step 2 `--evidence` payload (dict/list/str/empty) using the single `_canonical_step2_sig` rule."""
    if isinstance(raw_ev, str) and raw_ev.strip():
        try:
            parsed: Any = json.loads(raw_ev)
        except json.JSONDecodeError:
            parsed = {"detail": raw_ev.strip()}
    else:
        parsed = {}
    ev_dict = dict(_canonical_step2_payload(parsed))
    ev_sig = _canonical_step2_sig(ev_dict)
    ev_dict["evidence_sig"] = ev_sig
    if obs_id:
        ev_dict["obs_id"] = obs_id
    if observed_at_raw:
        ev_dict["observed_at"] = str(observed_at_raw)
    return ev_dict, ev_sig


def _is_genuinely_ended_issue(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    host_sessions: Mapping[str, Any] | None,
) -> bool:
    """Only skip an issue as ended when `loop:已结束` satisfies full A4 Step ⑤ completion."""
    return "loop:已结束" in set(issue.get("labels") or []) and _is_ended_label_legitimate(issue, folded, host_sessions)


def _issue_needs_pr_or_baseline_probe(issue: Mapping[str, Any], owner: str) -> bool:
    """Hydrate PRs and probe baseline ONLY when the issue has a merge-unit brief, mainline confirm/close/stage-5, or PRs."""
    if issue.get("merged_prs") or issue.get("prs"):
        return True
    for c in issue.get("comments") or []:
        if not isinstance(c, Mapping) or c.get("author") != owner:
            continue
        rec = parse_comment_record(dict(c))
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind")
        if kind == "brief":
            stage = str(rec.get("stage") or "")
            if is_merge_unit(stage) or stage == "5":
                return True
        elif kind == "close" and rec.get("result") == "完成":
            return True
        elif kind == "confirm" and str(rec.get("ask") or "").startswith("ask:合并主分支:"):
            return True
    return False


def _takeover_pending_reason(issue_ref: str) -> str:
    return (
        f"本机写入日志无该单非 takeover_void 记录（待接管），已跳过对账不符/失联判定与视图覆盖；"
        f"请确认旧机已停止写入后由搭档执行 `loop sync --adopt-log --issue {issue_ref}`"
    )


class _FrozenHostSessionStore:
    """Read-only wrapper pinning `reconcile_issue_with_state` to the single snapshot captured in this refresh."""

    def __init__(self, snap: HostSessionSnapshot) -> None:
        self._snap = snap

    def query_sessions(self) -> HostSessionSnapshot:
        return HostSessionSnapshot(
            trusted=self._snap.trusted,
            sessions={k: dict(v) for k, v in self._snap.sessions.items()},
            error=self._snap.error,
            updated_at=self._snap.updated_at,
            management_sessions={k: dict(v) for k, v in self._snap.management_sessions.items()},
        )


def _capture_host_snapshot_for_patrol(
    hstore: Any,
) -> tuple[HostSessionSnapshot | None, dict[str, Any] | None, str | None, str | None]:
    """Query `hstore.query_sessions()` once, returning `(raw_snap, trusted_sessions, error, updated_at)`."""
    if hstore is None or not hasattr(hstore, "query_sessions"):
        return None, None, None, None
    snap = hstore.query_sessions()
    raw_updated = getattr(snap, "updated_at", None)
    updated_at = str(raw_updated).strip() if isinstance(raw_updated, str) and raw_updated.strip() else None
    if getattr(snap, "trusted", False):
        return snap, snap.sessions, None, updated_at
    raw_err = getattr(snap, "error", None)
    err_text = str(raw_err).strip() if isinstance(raw_err, str) and raw_err.strip() else None
    return snap, None, err_text, updated_at


def _snapshot_precedes_session(folded: FoldedIssue, brief: Mapping[str, Any], updated_at: str | None) -> bool:
    updated = _parse_iso_dt(updated_at)
    started = _parse_iso_dt(brief.get("at"))
    toggled = _parse_iso_dt(folded.run.get("at")) if folded.run else started
    return updated is None or started is None or toggled is None or updated < max(started, toggled)


def _in_resume_grace(folded: FoldedIssue, bkey: str, now: datetime, grace_sec: int) -> bool:
    if not grace_sec:
        return False
    resumed = None
    for record in reversed(folded.records):
        if record["key"] == bkey:
            break
        if record["kind"] != "run":
            continue
        if record["state"] == "off":
            return resumed is not None and _elapsed_seconds_since(resumed, now_dt=now) < grace_sec
        resumed = record.get("at")
    return False


def _needs_host_refresh(folded: FoldedIssue, sessions: Mapping[str, Any], updated_at: str | None) -> bool:
    paused = issue_lifecycle(folded) == "未开工/已停"
    for _, att in all_unstopped_briefs(folded):
        assert att.brief is not None
        if _snapshot_precedes_session(folded, att.brief, updated_at):
            return True
        if paused and sessions.get(f"{folded.ref}:{att.brief['key']}", {}).get("state") == "running":
            return True
    return False


def _run_step2_record_finding(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    cwd: str,
    wl_store: WriteLogStore,
    hstore: Any,
    dry_run: bool,
) -> int:
    """Step 2 locked verification & recording for subagent-verified suspects (失联 / 偏离 / 轮数过多)."""
    finding = str(getattr(args, "record_finding", "") or "")
    target = str(getattr(args, "target", "") or "").strip()
    issue_arg = getattr(args, "issue", None)
    if not issue_arg:
        raise ValidationError("loop patrol --record-finding 必须指定 --issue")
    m_b = BRIEF_KEY_RE.match(target)
    if not m_b:
        raise ValidationError(f"--target 必须为合法简报键 brief:<阶段>#<尝试>，收到 {target!r}")
    unit_id, att_num = m_b.group(1), int(m_b.group(2))
    obs_id = str(getattr(args, "obs_id", None) or "").strip()
    observed_at_raw = getattr(args, "observed_at", None)
    raw_ev = getattr(args, "evidence", None)
    issue_ref = canonicalize_issue_ref(str(issue_arg))

    def _verify_and_maybe_write() -> dict[str, Any]:
        raw_evidence_obj, _ = _normalize_step2_evidence(raw_ev, obs_id, observed_at_raw)
        sanitized_evidence = sanitize_local_paths_in_value(raw_evidence_obj)
        ev_sig = _canonical_step2_sig(sanitized_evidence)
        forge.refresh()
        if hstore is not forge and hasattr(hstore, "refresh"):
            hstore.refresh()
        iss = forge.get_issue(issue_ref)
        owner = resolve_issue_owner(config, iss, forge=_bound_owner_forge(forge), require_configured=not dry_run)
        if not owner or not issue_visible_to_owner(iss, owner):
            return {"status": "已失效", "recorded": False, "reason": f"需求 {issue_ref} 不可见或非本负责人需求"}
        wl_entries = wl_store.load_all_entries()
        require_issue_not_takeover_pending(
            iss,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            write_log_entries=wl_entries,
            action_label="记录巡检发现",
        )
        dup_cids = find_verified_duplicate_cids(iss, owner, wl_entries)
        untrusted_voids = _untrusted_void_cids_if_logged(iss, owner, wl_entries)
        iss = hydrate_issue_prs(
            forge, iss, owner, write_log=wl_store, verified_dup_cids=dup_cids, untrusted_void_cids=untrusted_voids
        )
        folded = fold_issue(iss, owner, exclude_comment_ids=(dup_cids | untrusted_voids) or None)
        guard = outbound_guard(config, issue_ref, participants=resolve_issue_participating_repos(folded))
        guard.check({"evidence": [raw_ev, obs_id, raw_evidence_obj, json.dumps(raw_evidence_obj, ensure_ascii=False)]})
        att = (folded.unit_attempts.get(unit_id) or {}).get(att_num)
        if att is None or att.brief is None:
            return {"status": "已失效", "recorded": False, "reason": f"未找到目标简报 {target}"}
        if att.stopped is not None:
            return {"status": "已失效", "recorded": False, "reason": f"目标会话 {target} 已记 stopped，观察已失效"}
        if _unit_has_delivery(unit_id, att):
            return {"status": "已失效", "recorded": False, "reason": f"目标会话 {target} 已交回执/裁决，观察已失效"}

        same_target_patrols = [p for p in att.patrols if p.get("target") == target]
        if finding == "失联" and any(p.get("finding") == "失联" for p in same_target_patrols):
            return {"status": "已存在", "recorded": False, "reason": f"{target} 已有未作废的失联巡检记录"}
        for p in same_target_patrols:
            if p.get("finding") != finding:
                continue
            p_ev = p.get("evidence")
            if obs_id:
                if isinstance(p_ev, Mapping) and str(p_ev.get("obs_id") or "") == obs_id:
                    return {"status": "已存在", "recorded": False, "key": p["key"], "reason": f"相同观察 {obs_id} 已记账"}
            else:
                if _canonical_step2_sig(sanitize_local_paths_in_value(p_ev)) == ev_sig:
                    return {"status": "已存在", "recorded": False, "key": p["key"], "reason": f"相同证据观察（sig={ev_sig}）已记账"}

        if _session_already_pending_stop(folded, unit_id, att):
            return {"status": "已失效", "recorded": False, "reason": f"目标会话 {target} 已处于待结束状态，观察已失效"}

        if finding == "失联":
            if issue_lifecycle(folded) == "未开工/已停":
                return {"status": "已失效", "recorded": False, "reason": f"需求已暂停，暂缓判定 {target} 失联"}
            grace = resolve_patrol_grace_seconds_map(
                config, [issue_ref], ignore_grace=bool(getattr(args, "ignore_grace", False))
            )[issue_ref]
            if _in_resume_grace(folded, target, datetime.now(timezone.utc), grace):
                return {"status": "已失效", "recorded": False, "reason": f"{target} 尚在恢复开工宽限期内"}

        if finding in {"偏离", "轮数过多"}:
            drift_patrols = [p for p in same_target_patrols if p.get("finding") in {"偏离", "轮数过多"}]
            if len(drift_patrols) >= 1:
                first_p = drift_patrols[0]
                warn_bell_key = f"bell:patrol-warn:{folded.ref}:{first_p['key']}"
                warn_bell = folded.by_key.get(warn_bell_key)
                if warn_bell is None:
                    return {
                        "status": "已失效",
                        "recorded": False,
                        "reason": f"第 1 次偏离/轮数过多提醒门铃（{warn_bell_key}）尚未发出，禁止提前记第 2 次触发停机",
                    }
                warn_dt = _parse_iso_dt(warn_bell.get("at"))
                eff_obs_ts = observed_at_raw
                if not eff_obs_ts and hasattr(hstore, "get_session"):
                    sess = hstore.get_session(f"{folded.ref}:{target}")
                    if isinstance(sess, Mapping):
                        eff_obs_ts = sess.get("last_activity_at")
                obs_dt = _parse_iso_dt(eff_obs_ts)
                if warn_dt is None or obs_dt is None or obs_dt <= warn_dt:
                    return {
                        "status": "已失效",
                        "recorded": False,
                        "reason": (
                            f"第 2 次{finding}观察时间（{eff_obs_ts!r}）未严格晚于第 1 次 patrol-warn 门铃时间"
                            f"（{warn_bell.get('at')!r}），判定旧观察失效以防误杀"
                        ),
                    }

        if dry_run:
            return {
                "dry_run": True,
                "status": "校验通过",
                "recorded": False,
                "issue": folded.ref,
                "target": target,
                "finding": finding,
                "evidence": sanitized_evidence,
            }

        fields = {
            "stage": unit_id,
            "attempt": att_num,
            "refs": [target],
            "finding": finding,
            "target": target,
            "evidence": sanitized_evidence,
        }
        res = record_entry(
            forge,
            {**config, "owner": owner},
            folded.ref,
            "patrol",
            fields,
            f"巡检复核确认 {folded.ref}:{target} 存在「{finding}」：{json.dumps(sanitized_evidence, ensure_ascii=False)}",
            cwd=cwd,
            write_log=wl_store,
            management_command=("patrol", None),
        )
        out_rec: dict[str, Any] = {
            "status": res["status"],
            "recorded": not bool(res.get("dedup")),
            "issue": folded.ref,
            "unit": unit_id,
            "attempt": att_num,
            "target": target,
            "finding": finding,
            "key": res["key"],
            "url": res["url"],
        }
        if res.get("sync_warning"):
            out_rec["sync_warning"] = res["sync_warning"]
        if res.get("view_sync_skipped_due_to_anomaly"):
            out_rec["view_sync_skipped_due_to_anomaly"] = True
        return out_rec

    if dry_run:
        out = _verify_and_maybe_write()
    else:
        with _issue_lock_for(issue_ref, write_log=wl_store, forge=forge):
            out = _verify_and_maybe_write()
    print(json.dumps(out, ensure_ascii=False))
    return 0


PRESCREEN_STATIC_COOLDOWN_SECONDS = 3600
PRESCREEN_ACTIVE_COOLDOWN_SECONDS = 900


def _prescreen_keys(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    keys: dict[str, dict[str, Any]] = {}

    def add(group: str, **fields: Any) -> None:
        key = {"group": group, **fields}
        keys[json.dumps(key, sort_keys=True)] = key

    def unknown(bucket: str, item: dict[str, Any]) -> None:
        stable = {k: v for k, v in item.items() if k not in {
            "elapsed_minutes", "elapsed_hours", "elapsed_seconds", "observed_at", "next_remind_at",
        }}
        raw = json.dumps([bucket, stable], sort_keys=True).encode()
        add("unknown_item", digest=hashlib.sha256(raw).hexdigest()[:24])

    for bucket in ("findings", "would_record", "suspects", "reminders"):
        for item in report.get(bucket, []):
            issue = item.get("issue")
            if item.get("unit") and item.get("attempt") is not None:
                add("unit_pending", issue=issue, unit=item["unit"], attempt=item["attempt"])
            elif bucket in {"findings", "would_record"} and item.get("finding"):
                add("issue_finding", issue=issue, finding=item["finding"], target=item.get("target"))
            elif item.get("session_key"):
                identity = {"session_id": item["session_id"]} if item.get("session_id") else {}
                add("mgmt_reminder", session_key=item["session_key"], type=item.get("type"), **identity)
            elif action := item.get("action_key") or item.get("action_type"):
                add("action_reminder", issue=issue, type=item.get("type"), to=item.get("to"), action=action)
            elif ref := item.get("fq_key") or item.get("ref"):
                add("wait_reminder", issue=issue, type=item.get("type"), to=item.get("to"), ref=ref)
            else:
                unknown(bucket, item)
    for item in report.get("partner_handoff_user_waits", []):
        add("partner_handoff", fq_key=item["fq_key"])
    if report.get("patrol_should_stop") is True:
        add("lifecycle", kind="patrol_should_stop")
    for item in report.get("takeover_pending", []):
        add("takeover_pending", issue=item["issue"])
    for item in report.get("view_sync", []):
        if item["status"] not in {"in_sync", "skipped_due_to_anomaly"}:
            add("view_sync", issue=item["issue"], status=item["status"])
    for item in report.get("session_diagnostics", []):
        if item.get("paused_snapshot_stale"):
            add("paused_snapshot_stale", issue=item["issue"], target=item["target"])
            continue
        if item.get("paused_suspended"):
            add("paused_suspended", issue=item["issue"], target=item["target"])
            continue
        if item.get("transient_grace_active"):
            item = {k: v for k, v in item.items() if k not in {"remaining_seconds", "reason"}}
        elif item.get("activity_unavailable"):
            item = {k: v for k, v in item.items() if k != "turns"}
        unknown("session_diagnostics", item)
    return [keys[k] for k in sorted(keys)]


def _prescreen(
    report: dict[str, Any], store: PatrolRuntimeStore, *, force: bool,
    now: datetime | None = None, cooling_reminders: list[dict[str, Any]] | None = None,
) -> int:
    path = store.path.with_name("patrol-prescreen-state.json")
    if path.parent.is_symlink() or path.is_symlink():
        raise ValidationError("预筛状态文件或 state 目录不可为符号链接")
    keys = _prescreen_keys(report)
    active = any(report.get(bucket) for bucket in ("findings", "would_record", "suspects")) or any(
        k["group"] == "view_sync" or (k["group"] == "action_reminder" and k["to"] == "调度") for k in keys
    )
    cooling_keys = _prescreen_keys({"reminders": cooling_reminders}) if cooling_reminders else []
    minimum = PRESCREEN_ACTIVE_COOLDOWN_SECONDS if active else PRESCREEN_STATIC_COOLDOWN_SECONDS
    cooldown = max(minimum, report["interval_minutes"] * 60)
    try:
        with file_lock(path.with_name(f".{path.name}.lock")):
            now = now or datetime.now(timezone.utc)
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                state = {"v": 2, "scopes": {}}
            invalid = "巡检预筛冷却状态损坏，请检查 patrol-prescreen-state.json"
            if not isinstance(state, dict):
                raise ValidationError(invalid)
            migrate = state.get("v") == 1
            if migrate:
                scopes = {"global": {k: state.get(k) for k in ("keys", "last_wake_at")}}
            elif state.get("v") == 2 and isinstance(state.get("scopes"), dict):
                scopes = state["scopes"]
            else:
                raise ValidationError(invalid)
            scope_key = report.get("scope_key", "global")
            wake = bool(keys)
            shrunk = False
            for name, bucket in scopes.items():
                last = _parse_iso_dt(bucket.get("last_wake_at")) if isinstance(bucket, dict) else None
                if (last is None or last > now or not isinstance(bucket.get("keys"), list)
                        or any(not isinstance(k, dict) or not k.get("group") for k in bucket["keys"])):
                    raise ValidationError(invalid)
                if name == scope_key:
                    previous = {json.dumps(k, sort_keys=True) for k in bucket["keys"]}
                    current = {json.dumps(k, sort_keys=True) for k in keys}
                    wake = bool(keys) and ((now - last).total_seconds() >= cooldown or bool(current - previous))
                    for key in cooling_keys:
                        encoded = json.dumps(key, sort_keys=True)
                        if encoded in previous and encoded not in current:
                            keys.append(key)
                            current.add(encoded)
                    shrunk = current < previous
            wake = force or wake
            if wake:
                scopes[scope_key] = {"last_wake_at": now.isoformat(), "keys": keys}
            elif shrunk:
                scopes[scope_key]["keys"] = keys
            if wake or shrunk or migrate:
                atomic_write_json(path, {"v": 2, "scopes": scopes})
    except (ValueError, OSError, ValidationError) as exc:
        print(f"WARNING: {path} 冷却状态不可用：{exc}", file=sys.stderr)
        keys = _prescreen_keys(report)
        wake = force or bool(keys)
    report["prescreen"] = {"wake": wake, "keys": keys, "cooldown_seconds": cooldown}
    return 0 if wake else 10


def cmd_patrol(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """5.4 H6, 5.5, D1=A, B4: loop patrol [--issue <仓#号>] [--ignore-grace] [--dry-run] [--record-finding ...] (只有巡检能跑)."""
    cwd = os.getcwd()
    dry_run = bool(getattr(args, "dry_run", False))
    if getattr(args, "prescreen", False):
        if not dry_run or getattr(args, "record_finding", None):
            raise ValidationError("--prescreen 须与 --dry-run 配合使用，不能记发现")
        context = resolve_session_context(cwd=cwd, config=config, require_cwd_in_session_root=True)
        if context.kind not in {"registered_main_checkout", "unclaimed_outside"} and not (
            context.kind == "legacy_role" and context.role == "巡检"
        ):
            raise ValidationError("预筛仅允许巡检目录、已登记主检出或 Loop 外非工作树目录（I5）")
    else:
        if getattr(args, "force", False):
            raise ValidationError("--force 须与 --dry-run --prescreen 配合使用")
        ctx, _ = _require_management_ctx(cwd, config=config, command="patrol", action_label="loop patrol")
        if ctx.role != "巡检":
            raise ValidationError(f"loop patrol 只能由巡检执行，当前目录角色为 {ctx.role!r}（I5）")

    selection = resolve_repo_scope(args, config)
    hstore = host_store if host_store is not None else forge
    wl_store = _resolve_write_log(write_log, forge=forge)

    if getattr(args, "record_finding", None):
        return _run_step2_record_finding(
            args, forge, config, cwd=cwd, wl_store=wl_store, hstore=hstore, dry_run=dry_run
        )

    with (readonly_etag_cache_scope(persist_writes=True, reject_linked_home=True) if dry_run else contextlib.nullcontext()):
        return _cmd_patrol_scan(args, forge, config, cwd=cwd, dry_run=dry_run,
                                hstore=hstore, wl_store=wl_store, selection=selection)


def _cmd_patrol_scan(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    cwd: str,
    dry_run: bool,
    hstore: Any,
    wl_store: WriteLogStore,
    selection: RepoScope,
) -> int:
    fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
    runtime_store = PatrolRuntimeStore(fallback_dir=fb_dir)
    prescreen = bool(getattr(args, "prescreen", False))
    rt_all = runtime_store.load_all()
    thresholds = _patrol_thresholds(config)
    now_dt = datetime.now(timezone.utc)

    owner_forge = _bound_owner_forge(forge)
    faults = RepoReadFaults(config)
    explicit_issue = bool(args.issue)
    registered = _unique_config_repos(config)
    repos = [repo_key(args.issue)] if explicit_issue else list(selection.repos) or registered
    started = now_dt.replace(microsecond=0)
    initial_wl_entries = wl_store.load_all_entries()
    claims, claims_bad = list_unreleased_claim_issue_refs(repos, write_log=wl_store)
    intents, intents_bad = residual_refs(wl_store)
    degraded = runtime_store.degraded or claims_bad or intents_bad or bool(getattr(wl_store, "last_warnings", None))
    scans = {repo.casefold(): ClosedScan.capture(repo.casefold(), started, initial_wl_entries,
                                               rt_all["repos"].get(repo.casefold())) for repo in repos}
    active = claims | intents
    screened_by_ref: dict[str, dict[str, Any]] = {}
    if args.issue:
        iss = forge.get_issue(args.issue)
        owner = resolve_issue_owner(config, iss, forge=owner_forge)
        target_refs = []
        if owner and is_owned_loop_issue(iss, owner):
            target_refs.append(str(iss.get("ref") or f"{iss['repo']}#{iss['number']}"))
        scope = "single_issue"
    else:
        since = {r: scan.since.isoformat() for r, scan in scans.items() if scan.since and not degraded}
        screened_list = faults.list_issues(
            forge, config, list(selection.repos) or registered,
            strict={r.casefold() for r in selection.repos}, include_ended=True, screen=True, closed_since=since,
        )
        faults.check_global()
        target_refs = []
        for iss in screened_list:
            ref_str = canonicalize_issue_ref(iss.get("ref") or f"{iss['repo']}#{iss['number']}")
            target_refs.append(ref_str)
            screened_by_ref[ref_str] = iss
        repos_source = str(config.get("_repos_source") or ("explicit" if registered else "empty"))
        scope = "global" if (repos_source == "explicit" and registered) else "partial_repo_inferred"

        if selection.repos:
            scope = "group" if selection.group else "repo"

    if not dry_run:
        repos = [args.issue] if args.issue else list(selection.repos) or _unique_config_repos(config)
        for repo in repos or [""]:
            outbound_guard(config, repo)
    findings: list[dict[str, Any]] = []
    would_record: list[dict[str, Any]] = []
    suspects: list[dict[str, Any]] = []
    view_sync_results: list[dict[str, Any]] = []
    session_diagnostics: list[dict[str, Any]] = []
    committed_entries: list[dict[str, Any]] = []
    sync_warnings: list[str] = []
    hydrated_issues: list[dict[str, Any]] = []
    folded_by_ref: dict[str, FoldedIssue] = {}
    inflight_by_issue: dict[str, dict[str, Any]] = {}
    quota_issues: list[dict[str, Any]] = []
    quota_inflight: dict[str, dict[str, Any]] = {}
    if (selection.repos or args.issue) and has_any_session_limit(config):
        quota_issues, quota_inflight, _, _ = collect_eval_inputs_with_faults(
            forge, config, issue_ref=args.issue, target_repos=selection.repos, quota_only=True, faults=faults,
            write_log=wl_store,
        )
    takeover_pending_issues: list[dict[str, Any]] = []
    rt_issue_updates: dict[str, dict[str, Any]] = {}
    cooling_reminders = [] if prescreen else None
    unverified_stale_reminders: list[dict[str, Any]] = []
    new_unverified_stale_bells: dict[str, str] = {}
    has_running_cached_session = False
    has_transient_grace_session = False
    latest_snapshot: HostSessionSnapshot | None = None
    latest_host_sessions: dict[str, Any] | None = None
    host_sessions_queried = False
    refresh_attempted = False
    recorded_untrusted_diags: set[tuple[str, str]] = set()
    dry_run_captured: tuple[HostSessionSnapshot | None, dict[str, Any] | None, str | None, str | None] | None = None

    def _record_untrusted_snapshot_diag(issue_ref: str, snap_err: str | None) -> None:
        if not snap_err:
            return
        clean_err = sanitize_local_machine_paths(snap_err)
        dedup_key = (issue_ref, clean_err)
        if dedup_key in recorded_untrusted_diags:
            return
        recorded_untrusted_diags.add(dedup_key)
        session_diagnostics.append(
            {
                "issue": issue_ref,
                "host_snapshot_untrusted": True,
                "reason": clean_err,
            }
        )

    def _get_dry_run_snapshot() -> tuple[HostSessionSnapshot | None, dict[str, Any] | None, str | None, str | None]:
        nonlocal dry_run_captured, latest_snapshot, latest_host_sessions, host_sessions_queried
        if dry_run_captured is None:
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()
            dry_run_captured = _capture_host_snapshot_for_patrol(hstore)
            latest_snapshot, latest_host_sessions = dry_run_captured[:2]
            host_sessions_queried = True
        return dry_run_captured

    deep_scan_refs: list[str] = list(target_refs)
    if not explicit_issue:
        if dry_run:
            _, initial_host_sessions, _, _ = _get_dry_run_snapshot()
        else:
            latest_snapshot, initial_host_sessions, _, _ = _capture_host_snapshot_for_patrol(hstore)
            latest_host_sessions = initial_host_sessions
            host_sessions_queried = True
        for key, session in (initial_host_sessions or {}).items():
            if isinstance(session, Mapping) and session.get("state") == "running" and ":brief:" in key:
                active.add(canonicalize_issue_ref(key.partition(":brief:")[0]))
        complete = faults.complete_repos & scans.keys()
        extra = {ref for ref in active if repo_key(ref) in complete}
        other_registered = {r.casefold() for r in registered} - scans.keys()
        extra.update(ref for ref in claims if repo_key(ref) in other_registered)
        for repo in complete:
            extra.update(scans[repo].appended_refs())
        extra.update(ref for ref, entry in rt_all["issues"].items()
                     if repo_key(ref) in complete and not settled_anchor(entry))
        target_refs.extend(sorted(extra - screened_by_ref.keys()))
        deep_scan_refs = []
        for ref_str in target_refs:
            meta = screened_by_ref.get(ref_str)
            if not isinstance(meta, Mapping):
                deep_scan_refs.append(ref_str)
                continue
            rt_issue = rt_all["issues"].get(canonicalize_issue_ref(ref_str)) or {}
            blocked = (degraded or scans[repo_key(ref_str)].degraded or ref_str in active
                       or bool(rt_issue.get("unsettled_closed")) or bool(rt_issue.get("pending_view_lag_rounds")))
            fp = _build_issue_cache_fingerprint(meta, ref_str, initial_wl_entries, comments_loaded=False)
            if settled_anchor(rt_issue) and _ended_anchor_matches(
                rt_issue.get("ended_anchor"),
                fp,
                issue_ref=ref_str,
                host_sessions=initial_host_sessions,
                blocked=blocked,
            ):
                continue
            tfp = rt_issue.get("takeover_fingerprint")
            if _takeover_fingerprint_matches(
                tfp,
                fp,
                issue_ref=ref_str,
                wl_entries=initial_wl_entries,
                host_sessions=initial_host_sessions,
                now_dt=now_dt,
                blocked=blocked,
            ):
                takeover_item: dict[str, Any] = {
                    "issue": ref_str,
                    "reason": _takeover_pending_reason(ref_str),
                }
                cached_anomalies = tfp.get("anomalies") if isinstance(tfp, Mapping) else None
                if isinstance(cached_anomalies, list) and cached_anomalies:
                    takeover_item["anomalies"] = list(cached_anomalies)
                takeover_pending_issues.append(takeover_item)
                if _has_host_running_session_for_issue(ref_str, initial_host_sessions) or bool(
                    isinstance(tfp, Mapping) and tfp.get("has_unstopped_briefs")
                ):
                    has_running_cached_session = True
                continue
            deep_scan_refs.append(ref_str)

    grace_by_issue = resolve_patrol_grace_seconds_map(
        config, target_refs, ignore_grace=bool(getattr(args, "ignore_grace", False))
    )

    unresolved_closed: set[str] = set()
    corrupted_ledger = False

    def _format_committed_summary() -> str:
        return "、".join(f"{e['issue']}#{e['comment_id']}({e['key']})" for e in committed_entries)

    def _raise_patrol_partial(target_ref: str, exc: BaseException, *, exit_code: int) -> None:
        summary = _format_committed_summary() or f"{len(findings)} 条发现"
        recovery = (
            f"已落盘并入账的巡检发现（{summary}）保持有效无需作废；"
            f"请排查 {target_ref} 后执行 `loop patrol --issue {target_ref}` 继续巡检"
        )
        details: dict[str, Any] = {"committed_entries": list(committed_entries), "findings": list(findings)}
        if sync_warnings:
            details["sync_warning"] = "；".join(sync_warnings)
            details["sync_warnings"] = list(sync_warnings)
        raise CommitStageError(
            f"巡检已提交 {len(findings)} 条发现（{summary}）后在需求 {target_ref} 失败：{exc}。补救路径：{recovery}",
            exit_code=exit_code,
            stage="B",
            issue_ref=target_ref,
            recovery=recovery,
            details=details,
            cause=exc,
        ) from exc

    def _record_patrol(target_ref: str, fields: dict[str, Any], body_msg: str) -> dict[str, Any]:
        try:
            owner = resolve_issue_owner(config, target_ref, forge=owner_forge, require_configured=True)
            res = record_entry(
                forge,
                {**config, "owner": owner},
                target_ref,
                "patrol",
                fields,
                body_msg,
                cwd=cwd,
                write_log=wl_store,
                management_command=("patrol", None),
            )
        except CommitStageError:
            raise
        except TimeoutError as exc:
            if committed_entries or findings:
                _raise_patrol_partial(target_ref, exc, exit_code=3)
            raise
        except ForgeError as exc:
            if committed_entries or findings:
                code = 3 if isinstance(exc, (ForgeNetworkError, ForgeRateLimitError)) else 4
                _raise_patrol_partial(target_ref, exc, exit_code=code)
            raise
        if res.get("sync_warning"):
            sync_warnings.append(str(res["sync_warning"]))
        if res.get("comment_id") is not None and not res.get("dedup"):
            committed_entries.append(
                {"issue": target_ref, "comment_id": int(res["comment_id"]), "key": res["key"], "logged": True}
            )
        return res

    def _handle_read_failure(issue_ref: str, exc: ForgeError | ValidationError) -> None:
        if explicit_issue or selection.repos or committed_entries or findings:
            raise exc
        faults.record(issue_ref.rsplit("#", 1)[0], exc)
        faults.check_global()

    def _scan_single_issue(issue_ref: str) -> None:
        nonlocal latest_snapshot, latest_host_sessions, host_sessions_queried, refresh_attempted
        nonlocal has_running_cached_session, has_transient_grace_session, corrupted_ledger
        forge.refresh()
        if dry_run:
            raw_snap, host_sessions, snap_error, snap_updated_at = _get_dry_run_snapshot()
        else:
            if hstore is not forge and hasattr(hstore, "refresh"):
                hstore.refresh()
            raw_snap, host_sessions, snap_error, snap_updated_at = _capture_host_snapshot_for_patrol(hstore)
            latest_snapshot, latest_host_sessions = raw_snap, host_sessions
            host_sessions_queried = True

        try:
            iss = forge.get_issue(issue_ref)
            owner = resolve_issue_owner(config, iss, forge=owner_forge)
        except (ForgeError, ValidationError) as exc:
            _handle_read_failure(issue_ref, exc)
            return
        if not owner or not is_owned_loop_issue(iss, owner):
            return
        wl_entries = wl_store.load_all_entries()
        dup_cids = find_verified_duplicate_cids(iss, owner, wl_entries)
        untrusted_voids = _untrusted_void_cids_if_logged(iss, owner, wl_entries)
        if hstore is forge and snap_updated_at is None:
            snap_updated_at = now_dt.isoformat()
        preview, _ = _resolve_hydration_fold(
            iss, owner, verified_dup_cids=dup_cids, untrusted_void_cids=untrusted_voids
        )
        corrupted_ledger |= bool(preview.corrupted)
        if not dry_run and not refresh_attempted and getattr(hstore, "supports_refresh", False):
            if host_sessions is None or _needs_host_refresh(preview, host_sessions, snap_updated_at):
                refresh_attempted = True
                ok, error = hstore.try_refresh_external_snapshot()
                if ok:
                    raw_snap, host_sessions, snap_error, snap_updated_at = _capture_host_snapshot_for_patrol(hstore)
                else:
                    snap_error = error or "宿主会话快照刷新失败"
                    raw_snap = HostSessionSnapshot(trusted=False, sessions={}, error=snap_error)
                    host_sessions = None
                latest_snapshot, latest_host_sessions = raw_snap, host_sessions
        if host_sessions is None:
            _record_untrusted_snapshot_diag(issue_ref, snap_error)
        reconcile_hstore = _FrozenHostSessionStore(raw_snap) if raw_snap is not None else hstore

        def report_readonly(errors):
            evidence = sanitize_local_paths_in_value(errors)
            (would_record if dry_run else findings).append({
                "issue": issue_ref, "finding": "对账不符", "target": "issue", "evidence": evidence,
                "recorded": False,
            })

        rt_issue = rt_all["issues"].get(canonicalize_issue_ref(issue_ref)) or {}
        closed = iss.get("state") == "closed"
        ended_label = "loop:已结束" in (iss.get("labels") or [])
        missing_label = closed and not ended_label
        claimed = issue_ref in claims
        local_errors = []
        if missing_label:
            local_errors.append({"category": "closed_without_ended_label", "target": "issue",
                                 "reason": "需求已关闭但缺少 loop:已结束 标签"})
        if claimed and (closed or ended_label):
            local_errors.append({"category": "unreleased_local_claim", "target": "issue",
                                 "reason": "已结束需求仍有未释放的本机认领"})
        if repo_key(issue_ref) not in scans:
            if local_errors:
                report_readonly(local_errors)
            return
        patch = rt_issue_updates.setdefault(issue_ref, {})
        if closed:
            patch.update(ended_anchor=None, takeover_fingerprint=None, unsettled_closed=True)
        elif rt_issue.get("ended_anchor") or rt_issue.get("unsettled_closed"):
            patch.update(ended_anchor=None, unsettled_closed=None)

        def reconcile(issue, baseline):
            return reconcile_issue_with_state(
                issue, owner, write_log=wl_store, forge=forge, config=config, host_sessions=host_sessions,
                host_store=reconcile_hstore, check_body=True, check_host=host_sessions is not None,
                check_baseline=baseline, write_log_entries=wl_entries, verified_dup_cids=dup_cids,
            )

        if is_issue_takeover_pending(iss, owner, wl_entries):
            report, folded, exclude_cids = reconcile(iss, False)
            takeover_anomalies = list(sanitize_local_paths_in_value(report.mismatches)) + local_errors
            for bad in folded.corrupted:
                takeover_anomalies.append(
                    {
                        "category": "corrupted_record",
                        "comment_id": bad.comment_id,
                        "reason": sanitize_local_machine_paths(str(bad.error)),
                    }
                )
            takeover_item: dict[str, Any] = {
                "issue": folded.ref,
                "reason": _takeover_pending_reason(folded.ref),
            }
            if takeover_anomalies:
                takeover_item["anomalies"] = takeover_anomalies
            takeover_pending_issues.append(takeover_item)
            has_unstopped = bool(all_unstopped_briefs(folded))
            if _has_host_running_session_for_issue(folded.ref, host_sessions) or has_unstopped:
                has_running_cached_session = True
            if missing_label:
                unresolved_closed.add(issue_ref)
                report_readonly(takeover_anomalies)
            elif not dry_run:
                has_host_anomaly = any(
                    isinstance(m, Mapping) and m.get("category") == "host_contradiction"
                    for m in report.mismatches
                )
                if has_host_anomaly:
                    if rt_issue.get("takeover_fingerprint") is not None:
                        rt_issue_updates.setdefault(folded.ref, {})["takeover_fingerprint"] = None
                else:
                    fp_full = _build_issue_cache_fingerprint(iss, folded.ref, wl_entries, comments_loaded=True)
                    rt_issue_updates.setdefault(folded.ref, {})["takeover_fingerprint"] = {
                        **fp_full,
                        "verified_at": now_dt.isoformat(),
                        "anomalies": takeover_anomalies,
                        "has_unstopped_briefs": has_unstopped,
                    }
            inflight_by_issue[folded.ref] = {
                "owner": owner,
                "exclude_cids": exclude_cids,
                "inflight_briefs": set(),
                "tampered_cids": set(),
                "takeover_pending": True,
            }
            hydrated_issues.append(iss)
            return

        if rt_issue.get("takeover_fingerprint"):
            patch["takeover_fingerprint"] = None
        historical = closed and not has_non_takeover_void_issue_log(issue_ref, wl_entries)
        legitimate = _is_genuinely_ended_issue(iss, preview, host_sessions)
        trusted = host_sessions is not None or isinstance(hstore, UnavailableHostSessionStore)
        scan = scans.get(repo_key(issue_ref))
        close_at = _parse_iso_dt((preview.close or {}).get("at"))
        protected = bool(scan and scan.since and close_at and close_at < scan.since)
        anchor_conflict = False
        if closed and ended_label:
            local = collect_issue_anchors(iss, preview, fallback_dir=fb_dir)
            remote = extract_trusted_remote_anchors(iss, preview)
            ledger, _ = actual_ledger(iss, preview)
            anchor_conflict = (any(remote.get(repo) != sha for repo, sha in local.items())
                               or bool(local and ledger and ledger.get("refs") != ledger_anchor_refs(local)))
            protected |= anchor_conflict

        def mismatches(report):
            if not historical or not legitimate or not trusted or not isinstance(iss.get("comments"), list):
                return list(report.mismatches)
            missing = analyze_issue_write_log(iss, owner, logged_entries=wl_entries).unlogged_cids
            return [m for m in report.mismatches
                    if not (m["category"] == "write_log" and m.get("comment_id") in missing)]

        def cache_verified(folded, digest):
            patch.update(last_synced_view_digest=digest, pending_view_lag_rounds=0,
                         pending_view_lag_expected_digest="", unsettled_closed=None,
                         ended_anchor=build_ended_anchor(iss, folded.ref, wl_entries, verified_at=now_dt.isoformat()))

        try:
            if (not explicit_issue and legitimate and trusted and not anchor_conflict and not claimed and issue_ref not in intents
                    and not claims_bad and not intents_bad and not issue_anomaly_view_freeze_reason(preview)):
                report, folded, exclude_cids = reconcile(iss, False)
                if not mismatches(report) and _is_genuinely_ended_issue(iss, folded, host_sessions):
                    digest = ended_view_digest(iss, folded, fb_dir)
                    if digest:
                        if not dry_run and report.pending_duplicates:
                            commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)
                        cache_verified(folded, digest)
                        view_sync_results.append({"issue": folded.ref, "status": "in_sync", "digest": digest})
                        return
            needs_probe = closed or ended_label or _issue_needs_pr_or_baseline_probe(iss, owner)
            if needs_probe:
                iss = hydrate_issue_prs(
                    forge, iss, owner, write_log=wl_store, verified_dup_cids=dup_cids, untrusted_void_cids=untrusted_voids
                )
            report, folded, exclude_cids = reconcile(iss, needs_probe)
        except (ForgeError, ValidationError) as exc:
            _handle_read_failure(issue_ref, exc)
            return

        if folded.intake is None and not closed and not ended_label:
            return
        if not dry_run and report.ok and report.pending_duplicates:
            commit_pending_duplicates(wl_store, report.pending_duplicates, issue_ref=issue_ref)
        reconcile_issues = mismatches(report) + local_errors
        frozen = issue_anomaly_view_freeze_reason(folded) is not None
        folded_before_patrol_write = folded
        vs_entry, vs_mismatches, rt_patch, iss, folded = _evaluate_view_sync_for_issue(
            config=config, forge=forge, owner=owner, wl_store=wl_store, iss=iss, folded=folded,
            exclude_cids=exclude_cids, dup_cids=dup_cids, has_existing_anomaly=bool(reconcile_issues) or frozen,
            rt_issue=rt_issue, dry_run=dry_run or historical, fallback_dir=fb_dir,
            host_sessions=host_sessions, protect_view=protected,
        )
        view_sync_results.append(vs_entry)
        patch.update(rt_patch)
        reconcile_issues.extend(vs_mismatches)
        if closed:
            if (not reconcile_issues and not frozen and trusted and not claims_bad and not intents_bad
                    and _is_genuinely_ended_issue(iss, folded, host_sessions)
                    and vs_entry["status"] in {"in_sync", "refreshed_round1"}):
                digest = ended_view_digest(iss, folded, fb_dir)
                if digest:
                    cache_verified(folded, digest)
                    return
            unresolved_closed.add(issue_ref)
        inflight_by_issue[folded.ref] = {
            "owner": owner, "exclude_cids": exclude_cids, "inflight_briefs": set(),
            "tampered_cids": set(), "takeover_pending": False,
        }
        guard = outbound_guard(config, folded.ref, participants=resolve_issue_participating_repos(folded))
        if reconcile_issues:
            sanitized_reconcile_issues = sanitize_outbound_sensitive_in_value(
                sanitize_local_paths_in_value(reconcile_issues), guard
            )
            ev_sig = _canonical_reconcile_evidence_sig(sanitized_reconcile_issues)
            already_reported = any(
                _canonical_reconcile_evidence_sig(sanitize_local_paths_in_value(p.get("evidence"))) == ev_sig
                for p in folded.reconcile_patrols
            )
            if historical or (closed and already_reported):
                report_readonly(sanitized_reconcile_issues)
            elif not already_reported:
                fields = {
                    "stage": "",
                    "refs": [],
                    "finding": "对账不符",
                    "target": "issue",
                    "evidence": sanitized_reconcile_issues,
                }
                if dry_run:
                    would_record.append(
                        {"issue": folded.ref, "finding": "对账不符", "target": "issue", "evidence": sanitized_reconcile_issues}
                    )
                else:
                    res = _record_patrol(folded.ref, fields, f"巡检对账发现异常：{sanitized_reconcile_issues}")
                    findings.append(
                        {
                            "issue": folded.ref,
                            "finding": "对账不符",
                            "target": "issue",
                            "evidence": sanitized_reconcile_issues,
                            "key": res["key"],
                            "url": res["url"],
                        }
                    )
                    iss = hydrate_issue_prs(
                        forge, forge.get_issue(folded.ref), owner, write_log=wl_store, verified_dup_cids=dup_cids
                    )
                    folded = fold_issue(iss, owner, exclude_comment_ids=exclude_cids or None)

        grace_sec = grace_by_issue.get(folded.ref, grace_by_issue.get(issue_ref, 120))
        ctx_threshold = thresholds["unit_context_pct"]
        max_turns = thresholds["max_turns"]
        stale_sec = thresholds["stale_minutes"] * 60

        def _emit_session_finding(
            unit_id: str,
            attempt: int,
            finding_kind: str,
            target_bkey: str,
            evidence: dict[str, Any],
            body_msg: str,
        ) -> None:
            clean_evidence = sanitize_outbound_sensitive_in_value(sanitize_local_paths_in_value(evidence), guard)
            clean_body_msg = sanitize_outbound_sensitive_text(sanitize_local_machine_paths(body_msg), guard)
            if dry_run:
                would_record.append(
                    {"issue": folded.ref, "unit": unit_id, "attempt": attempt, "finding": finding_kind, "target": target_bkey, "evidence": clean_evidence}
                )
                return
            fields = {
                "stage": unit_id, "attempt": attempt, "refs": [target_bkey],
                "finding": finding_kind, "target": target_bkey, "evidence": clean_evidence,
            }
            res = _record_patrol(folded.ref, fields, clean_body_msg)
            findings.append(
                {"issue": folded.ref, "unit": unit_id, "attempt": attempt, "finding": finding_kind, "target": target_bkey, "key": res["key"], "url": res["url"]}
            )

        if host_sessions is None:
            stale_rems, stale_bells = _collect_unverified_session_stale_reminders(
                folded,
                folded_before_patrol_write=folded_before_patrol_write,
                pending_stop_fn=_session_already_pending_stop,
                thresholds=thresholds,
                cooling_reminders=cooling_reminders,
                rt_all=rt_all,
                now_dt=now_dt,
            )
            unverified_stale_reminders.extend(stale_rems)
            new_unverified_stale_bells.update(stale_bells)
        else:
            paused = issue_lifecycle(folded) == "未开工/已停"
            for unit_id, att in all_running_briefs(folded):
                assert att.brief is not None
                pre_att = (folded_before_patrol_write.unit_attempts.get(unit_id) or {}).get(att.attempt)
                if pre_att is not None and _session_already_pending_stop(folded_before_patrol_write, unit_id, pre_att):
                    continue
                bkey = att.brief["key"]
                fq_brief = f"{folded.ref}:{bkey}"
                raw_sess = host_sessions.get(fq_brief) if isinstance(host_sessions, Mapping) else None
                sess = dict(raw_sess) if isinstance(raw_sess, Mapping) else None
                existing_findings = {p.get("finding") for p in att.patrols if p.get("target") == bkey}

                stale = (paused or snap_updated_at is not None) and _snapshot_precedes_session(
                    folded, att.brief, snap_updated_at
                )
                if paused and stale:
                    session_diagnostics.append({
                        "issue": folded.ref, "target": bkey, "paused_snapshot_stale": True,
                        "updated_at": snap_updated_at, "reason": "快照未覆盖简报及最近开停工记录，暂缓失联判定",
                    })
                    continue
                if sess is None or sess.get("state") != "running":
                    if paused:
                        session_diagnostics.append({
                            "issue": folded.ref, "target": bkey, "paused_suspended": True,
                            "reason": "需求已暂停，会话挂起，恢复开工后优先唤醒原会话",
                        })
                        continue
                    if _in_resume_grace(folded, bkey, now_dt, grace_sec):
                        continue
                if sess is None:
                    elapsed = _elapsed_seconds_since(att.brief.get("at"), now_dt=now_dt)
                    if not stale and elapsed >= grace_sec and "失联" not in existing_findings:
                        _emit_session_finding(
                            unit_id, att.attempt, "失联", bkey,
                            {"host_state": "missing", "exit_reason": "not_registered_on_host"},
                            f"查宿主状态未找到简报 {fq_brief} 对应运行中会话（已超宽限期 {grace_sec}s），判定失联",
                        )
                elif sess.get("state") != "running":
                    raw_tgrace = sess.get("transient_grace_seconds")
                    tgrace_val = (
                        float(raw_tgrace)
                        if (
                            not isinstance(raw_tgrace, bool)
                            and isinstance(raw_tgrace, (int, float))
                            and float(raw_tgrace) > 0
                        )
                        else 0.0
                    )
                    in_transient_grace = False
                    if tgrace_val > 0.0:
                        changed_field: str | None = None
                        changed_ts: Any = None
                        for cand_field in ("state_changed_at", "exited_at", "last_activity_at"):
                            cand_val = sess.get(cand_field)
                            if cand_val is not None and (not isinstance(cand_val, str) or cand_val.strip()):
                                changed_field = cand_field
                                changed_ts = cand_val
                                break
                        if changed_ts is not None:
                            changed_dt = _parse_iso_dt(changed_ts)
                            if changed_dt is None:
                                has_transient_grace_session = True
                                session_diagnostics.append(
                                    {
                                        "issue": folded.ref,
                                        "target": bkey,
                                        "host_snapshot_untrusted": True,
                                        "transient_grace_untrusted": True,
                                        "field": changed_field,
                                        "reason": sanitize_local_machine_paths(
                                            f"宿主会话快照项 {fq_brief} 的宽限参考时间 {changed_field} 无法安全解析"
                                            "（格式非法或 UTC 转换溢出），按不可信降级暂缓失联判定"
                                        ),
                                    }
                                )
                                continue
                            grace_ref_now = _parse_iso_dt(snap_updated_at) or datetime.now(timezone.utc)
                            t_elapsed = (grace_ref_now - changed_dt).total_seconds()
                            if -60.0 <= t_elapsed < tgrace_val:
                                in_transient_grace = True
                                has_transient_grace_session = True
                                remaining_sec = round(max(0.0, tgrace_val - max(0.0, t_elapsed)), 1)
                                session_diagnostics.append(
                                    {
                                        "issue": folded.ref,
                                        "target": bkey,
                                        "transient_grace_active": True,
                                        "transient_grace_seconds": tgrace_val,
                                        "remaining_seconds": remaining_sec,
                                        "state_changed_at": changed_ts,
                                        "reason": (
                                            f"会话 {fq_brief} 处于瞬态宽限窗口内（剩余 {remaining_sec}s / 总 {tgrace_val:.0f}s），"
                                            "暂缓判定失联并保持巡检活跃"
                                        ),
                                    }
                                )
                    if not stale and not in_transient_grace and "失联" not in existing_findings:
                        exit_reason = sess.get("exit_reason") or "exited"
                        _emit_session_finding(
                            unit_id, att.attempt, "失联", bkey,
                            {"host_state": sess.get("state"), "exit_reason": exit_reason},
                            f"查宿主状态发现会话 {fq_brief} 已不在运行（state={sess.get('state')}, exit_reason={exit_reason}）",
                        )
                else:
                    ctx_pct = int(sess.get("context_pct") or 0)
                    turns = int(sess.get("turns") or 0)
                    if ctx_threshold is not None and ctx_pct >= ctx_threshold and "上下文过长" not in existing_findings:
                        _emit_session_finding(
                            unit_id, att.attempt, "上下文过长", bkey,
                            {"context_pct": ctx_pct, "turns": turns},
                            f"查宿主状态发现会话 {fq_brief} 上下文占用 {ctx_pct}%（阈值 {ctx_threshold}%），已跑 {turns} 轮",
                        )

                    # Step 1B: Zero-LLM suspects for patrol subagent verification
                    obs_at = str(sess.get("last_activity_at") or now_dt.isoformat())
                    if turns > max_turns:
                        suspects.append(
                            {
                                "kind": "excessive_turns",
                                "suggested_finding": "轮数过多",
                                "issue": folded.ref,
                                "unit": unit_id,
                                "attempt": att.attempt,
                                "target": bkey,
                                "turns": turns,
                                "threshold": max_turns,
                                "obs_id": f"turns:{bkey}:{turns}",
                                "observed_at": obs_at,
                                "subagent_check_mode": "git_and_pr",
                            }
                        )
                    last_act = sess.get("last_activity_at")
                    if isinstance(last_act, str) and last_act.strip():
                        last_act_dt = _parse_iso_dt(last_act)
                        if last_act_dt is None:
                            session_diagnostics.append(
                                {
                                    "issue": folded.ref,
                                    "target": bkey,
                                    "activity_unavailable": True,
                                    "turns": turns,
                                    "reason": sanitize_local_machine_paths(
                                        f"宿主会话快照项 {fq_brief} 的 last_activity_at 无法安全解析，"
                                        "跳过静默超时判定以避免误报"
                                    ),
                                }
                            )
                        else:
                            silent_elapsed = (now_dt - last_act_dt).total_seconds()
                            if silent_elapsed >= stale_sec:
                                suspects.append(
                                    {
                                        "kind": "silent_too_long",
                                        "suggested_finding": "失联",
                                        "issue": folded.ref,
                                        "unit": unit_id,
                                        "attempt": att.attempt,
                                        "target": bkey,
                                        "last_activity_at": last_act,
                                        "silent_minutes": round(silent_elapsed / 60.0, 1),
                                        "threshold_minutes": thresholds["stale_minutes"],
                                        "obs_id": f"silent:{bkey}:{last_act}",
                                        "observed_at": now_dt.isoformat(),
                                        "subagent_check_mode": "git_and_pr",
                                    }
                                )
                    elif turns == 0:
                        brief_dt = _parse_iso_dt(att.brief.get("at"))
                        if brief_dt is not None:
                            silent_elapsed = (now_dt - brief_dt).total_seconds()
                            if silent_elapsed >= stale_sec:
                                suspects.append(
                                    {
                                        "kind": "silent_too_long",
                                        "suggested_finding": "失联",
                                        "issue": folded.ref,
                                        "unit": unit_id,
                                        "attempt": att.attempt,
                                        "target": bkey,
                                        "last_activity_at": att.brief.get("at"),
                                        "silent_minutes": round(silent_elapsed / 60.0, 1),
                                        "threshold_minutes": thresholds["stale_minutes"],
                                        "obs_id": f"silent:{bkey}:{att.brief.get('at')}",
                                        "observed_at": now_dt.isoformat(),
                                        "subagent_check_mode": "git_and_pr",
                                    }
                                )
                    else:
                        session_diagnostics.append(
                            {
                                "issue": folded.ref,
                                "target": bkey,
                                "activity_unavailable": True,
                                "turns": turns,
                                "reason": "宿主会话快照缺少 last_activity_at 且 turns>0，跳过静默超时判定以避免误报",
                            }
                        )

        hydrated_issues.append(iss)
        folded_by_ref[folded.ref] = folded

    if dry_run:
        if not host_sessions_queried and not deep_scan_refs:
            _get_dry_run_snapshot()
        for issue_ref in deep_scan_refs:
            _scan_single_issue(issue_ref)
    else:
        for issue_ref in deep_scan_refs:
            try:
                lock_cm = _issue_lock_for(issue_ref, write_log=wl_store, forge=forge)
                lock_cm.__enter__()
            except TimeoutError as exc:
                if committed_entries or findings:
                    _raise_patrol_partial(issue_ref, exc, exit_code=3)
                raise
            try:
                _scan_single_issue(issue_ref)
            except CommitStageError:
                raise
            except (TimeoutError, ForgeNetworkError, ForgeRateLimitError) as exc:
                if committed_entries or findings:
                    _raise_patrol_partial(issue_ref, exc, exit_code=3)
                raise
            except (ForgeError, ValidationError, WriteLogCorruptedError, OSError) as exc:
                if committed_entries or findings:
                    _raise_patrol_partial(issue_ref, exc, exit_code=4)
                raise
            finally:
                lock_cm.__exit__(None, None, None)

    if not host_sessions_queried:
        latest_snapshot, latest_host_sessions, _, _ = _capture_host_snapshot_for_patrol(hstore)
        host_sessions_queried = True

    management: dict[str, dict[str, Any]] = {}
    if latest_snapshot and latest_snapshot.trusted:
        for source in (latest_snapshot.management_sessions, latest_snapshot.sessions):
            for key, raw in source.items():
                entry = sanitize_session_telemetry(raw, session_key=key)
                if entry:
                    management.setdefault(key, {}).update(entry)
    visible_management = management
    if selection.repos:
        groups = normalize_repo_groups(config)
        visible_management = {k: v for k, v in management.items() if selection.includes_session(v, groups)}
    reminders, new_mgmt_bells = _collect_management_context_reminders(
        visible_management,
        context_pct_threshold=thresholds["context_pct"],
        max_turns_threshold=thresholds["max_turns"],
        cooling_reminders=cooling_reminders,
        rt_all=rt_all,
        now_dt=now_dt,
        cooldown_seconds=int(thresholds["bell_reminder_minutes"]) * 60,
    )
    has_running_patrolled_session = has_running_cached_session or has_transient_grace_session
    if not has_running_patrolled_session and isinstance(latest_host_sessions, Mapping):
        for iref in folded_by_ref:
            if _has_host_running_session_for_issue(iref, latest_host_sessions):
                has_running_patrolled_session = True
                break
    has_spoofed_ended = any(
        "loop:已结束" in set(f.issue.get("labels") or [])
        and not _is_ended_label_legitimate(f.issue, f, latest_host_sessions)
        for f in folded_by_ref.values()
    )
    has_active_work = bool(unresolved_closed or findings or would_record or suspects) or has_running_patrolled_session or has_spoofed_ended
    time_reminders, new_bells, new_waits, patrol_should_stop, handoff_waits = (
        _collect_time_based_reminders_and_handoff(
            hydrated_issues=hydrated_issues + quota_issues,
            folded_by_ref=folded_by_ref,
            config=config,
            host_sessions=latest_host_sessions,
            management_trusted=latest_host_sessions is not None,
            management_sessions=management,
            grace_by_issue=grace_by_issue,
            thresholds=thresholds,
            cooling_reminders=cooling_reminders,
            rt_all=rt_all,
            now_dt=now_dt,
            scope=scope,
            selection=selection,
            issue_filter=args.issue,
            incomplete_repos=faults.incomplete,
            has_active_findings_or_suspects=has_active_work,
            inflight_by_issue=quota_inflight | inflight_by_issue,
        )
    )
    reminders.extend(unverified_stale_reminders)
    reminders.extend(time_reminders)
    all_new_bells = {**new_mgmt_bells, **new_unverified_stale_bells, **new_bells}

    repo_updates = {}
    prune = set()
    if not dry_run and not explicit_issue and not degraded:
        active.update(m["issue"] for m in findings + suspects if m.get("issue"))
        for repo in faults.complete_repos & scans.keys():
            dates = [_parse_iso_dt(meta.get("updated_at")) for ref, meta in screened_by_ref.items()
                     if repo_key(ref) == repo and meta.get("state") == "closed"]
            if scans[repo].degraded:
                continue
            update, removed = scans[repo].advance(repo, rt_all["issues"], rt_issue_updates, active, dates)
            if update:
                repo_updates[repo] = update
                prune.update(removed)
    if not dry_run:
        rt_issue_updates = {
            ref: patch for ref, patch in rt_issue_updates.items()
            if any(rt_all["issues"].get(ref, {}).get(key) != value for key, value in patch.items())
        }
        if rt_issue_updates or all_new_bells or new_waits or repo_updates or prune:
            runtime_store.update(
                issue_updates=rt_issue_updates, reminded_bells=all_new_bells, reminded_user_waits=new_waits,
                repo_updates=repo_updates, prune_issues=prune, prune_reminder_issue_refs=prune,
            )

    out_patrol: dict[str, Any] = {
        "dry_run": dry_run,
        "scope": scope,
        "interval_minutes": thresholds["interval_minutes"],
        "findings": findings,
        "suspects": suspects,
        "reminders": reminders,
        "view_sync": view_sync_results,
        "patrol_should_stop": patrol_should_stop,
        "partner_handoff_user_waits": handoff_waits,
    }
    if selection.repos or args.issue:
        out_patrol["scope_key"] = selection.key(args.issue)
    if faults.incomplete:
        out_patrol["incomplete_repos"] = sorted(faults.incomplete)
    if faults.offline:
        out_patrol["offline_skipped_repos"] = sorted(faults.offline)
    if dry_run:
        out_patrol["would_record"] = would_record
        raw_hs_arg = getattr(args, "host_sessions", None)
        captured_snap, _, _, _ = _get_dry_run_snapshot()
        eff_captured = (
            captured_snap
            if captured_snap is not None
            else HostSessionSnapshot(trusted=False, sessions={}, error="宿主会话快照不可用")
        )
        out_patrol["patrol_capability"] = summarize_patrol_capability(
            probe_zero_token_patrol_capability(
                host_sessions=raw_hs_arg if isinstance(raw_hs_arg, str) else None,
                config=config,
                captured_snapshot=eff_captured,
            )
        )
    if takeover_pending_issues:
        out_patrol["takeover_pending"] = takeover_pending_issues
    if session_diagnostics:
        out_patrol["session_diagnostics"] = session_diagnostics
    if sync_warnings:
        out_patrol["sync_warning"] = "；".join(sync_warnings)
        out_patrol["sync_warnings"] = sync_warnings
    rc = 0
    if prescreen:
        if corrupted_ledger or any(folded.corrupted for folded in folded_by_ref.values()) or getattr(wl_store, "last_warnings", None):
            raise ValidationError("巡检台账损坏，请降级常规巡检")
        if not eff_captured.trusted and not isinstance(hstore, UnavailableHostSessionStore):
            raise ValidationError(eff_captured.error or "会话快照不可用，请降级常规巡检")
        rc = _prescreen(out_patrol, runtime_store, force=args.force, cooling_reminders=cooling_reminders)
    print(json.dumps(out_patrol, ensure_ascii=False))
    return rc
