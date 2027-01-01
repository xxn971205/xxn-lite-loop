"""Write-boundary operations: 3-stage commit error contract, write-log/lock helpers, action recheck, and record_entry."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .action_recheck import (
    _bound_owner_forge,
    _deterministic_key,
    _is_late_before_delivery,
    _resolve_fq_record,
    fold_issue_for_command,
    hydrate_and_fold_issue,
)
from .baseline_integrity import collect_issue_anchors
from .commit_errors import (
    CommitStageError,
    format_takeover_recovery_guidance,
    format_void_recovery,
    raise_stage_b_author_mismatch_error,
    raise_stage_b_partial_remote_error,
    raise_stage_b_write_log_error,
)
from .config_schema import resolve_issue_owner, resolve_repo_owner
from .engine import (
    is_carry_over_rework_attempt,
    latest_valid_mainline_ask,
    plan_supports_back_to_planning,
    resolve_issue_participating_repos,
    review_limit_exceeded,
    ruling_policy_for_unit,
)
from .engine.lifecycle import active_pending_ruling_replan_asks, pending_ruling_replans
from .engine.policies import validate_live_mainline_targets_match
from .engine.state import FoldedIssue, _is_plan_effective, resolve_brief_repos
from .follow import find_voided_follow_commitment_dedup
from .follow_session import require_clear_follow, require_current_follow
from .follow_state import resolve_follow_owner, resolve_follow_interval_minutes
from .forge import (
    ForgeAuthorMismatchError,
    ForgeError,
    is_owned_loop_issue,
    now_iso,
    parse_issue_ref,
)
from .forge_http import read_branch_head, validate_repo_slug
from .ledger_sync import (
    _persist_synced_view_digest,
    _resolve_safe_ledger_comment_id,
    _sync_labels_and_ledger,
    _try_nonfatal_sync,
    _try_nonfatal_sync_detail,
    build_expected_ledger_view,
    canonical_ledger_view_digest,
    issue_anomaly_view_freeze_reason,
)
from .pr_hydration import MergePendingStore, MergeWitnessStore, resolve_expected_base_branch, resolve_target_repo
from .record_validate import resolve_plan_tracks
from .paths import (
    WorkdirContext,
    brief_legacy_workdir,
    is_cwd_within_brief_workdir,
    is_cwd_within_exact_loop_home,
    is_merge_unit,
    resolve_ctx_unit_against_briefs,
)
from .redact_vocab import (
    OutboundGuard, outbound_guard, sanitize_outbound_sensitive_in_value, sanitize_outbound_sensitive_text,
)
from .remote_path_guard import (
    assert_no_remote_local_path_leaks,
    assert_rendered_records_no_local_path_leaks,
    sanitize_local_machine_paths,
)
from .schema import (
    DOWNGRADE_ASK_KEY_RE,
    MERGE_ASK_KEY_RE,
    TIER_ORDER,
    ValidationError,
    is_valid_mainline_targets,
    parse_markdown_frontmatter,
    render_record_comment,
    validate_confirm_against_ask,
    validate_receipt_against_context,
    validate_record,
)
from .claim_auth import resolve_unit_caller_context, verify_active_claim_for_attempt
from .claim_store import find_local_light_claims_for_issue_and_dir, parse_local_claim_key
from .session_context import (
    SessionContext,
    require_legacy_workdir_session,
    resolve_management_caller_ctx,
)
from .store import FakeForge
from .write_log import (
    WriteLogStore,
    canonicalize_issue_ref,
    find_residual_receipt_intents,
    is_issue_takeover_pending,
    issue_lock,
    load_write_log_entries,
    resolve_compat_fallback_dir,
    resolve_write_log_store,
)

__all__ = [
    "CommitStageError",
    "MergePendingStore",
    "MergeWitnessStore",
    "build_expected_ledger_view",
    "canonical_ledger_view_digest",
    "create_demand_issue_with_intake",
    "fold_issue_for_command",
    "format_void_recovery",
    "hydrate_and_fold_issue",
    "issue_anomaly_view_freeze_reason",
    "load_config",
    "raise_stage_b_author_mismatch_error",
    "raise_stage_b_partial_remote_error",
    "raise_stage_b_write_log_error",
    "record_entry",
    "require_issue_has_intake",
    "require_issue_owner",
    "require_issue_not_takeover_pending",
    "require_no_residual_receipt_intents",
    "_append_write_log",
    "_deterministic_key",
    "_is_late_before_delivery",
    "_issue_lock_for",
    "_record_reconcile_mismatch_bell",
    "_require_management_ctx",
    "_require_workdir_ctx",
    "_resolve_fallback_dir",
    "_resolve_fq_record",
    "_resolve_partner_confirm_by",
    "_resolve_pending_store",
    "_resolve_witness_store",
    "_resolve_write_log",
    "_sync_labels_and_ledger",
    "_try_nonfatal_sync",
    "_try_nonfatal_sync_detail",
]


# ---------------------------------------------------------------------------
# Config, Workdir, HostSessionStore, Storage & Lock Resolution
# ---------------------------------------------------------------------------

def load_config(config_path: str | Path) -> dict[str, Any]:
    p = Path(config_path)
    if not p.exists():
        raise FileNotFoundError(
            f"config file not found: {p}（请通过 --config <path> 指定配置、在业务 Git 仓目录运行、"
            '执行 `loop help` / `loop config check`，或提供最小配置 {"owner": "<账号>", "repos": ["<owner>/<repo>"]}）'
        )
    return json.loads(p.read_text(encoding="utf-8"))


def require_issue_has_intake(
    issue_ref: str,
    folded: Any,
    *,
    action_label: str = "",
) -> None:
    """Enforce 0.2 intake gate at write boundaries (Ruling D2.4)."""
    if getattr(folded, "intake", None) is None:
        action = action_label or "执行写入"
        raise ValidationError(
            f"需求 {issue_ref} 缺少有效 intake 记录，拒绝{action}（请先由搭档运行 `loop record intake --issue {issue_ref}` 纳管）"
        )


def require_issue_not_takeover_pending(
    issue: Mapping[str, Any],
    owner: str,
    *,
    issue_ref: str,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    action_label: str = "",
) -> None:
    """Enforce 0.3 cold-machine takeover gate at write boundaries (Ruling D1.1/D1.3/D1.6)."""
    entries = (
        list(write_log_entries)
        if write_log_entries is not None
        else load_write_log_entries(write_log=write_log, forge=forge, ignore_corrupt_log=False)
    )
    if is_issue_takeover_pending(issue, owner, entries):
        action = action_label or "执行写入"
        raise ValidationError(
            f"需求 {issue_ref} 处于换机待接管状态（本机写入日志无该单非 takeover_void 记录），拒绝{action}；"
            f"请确认旧机已停止写入后由搭档执行 `loop sync --adopt-log --issue {issue_ref}` 接管（若存在异常评论，该命令会给出对应处理办法），"
            "或从旧机 write-log.jsonl 整体拷入该需求的全部条目"
        )


def _validate_intake_admission(
    issue: Mapping[str, Any],
    folded: Any,
    *,
    issue_ref: str,
    owner: str,
    role: str,
    rec_key: str,
) -> None:
    if role != "搭档":
        raise ValidationError(f"intake 只能由搭档写入，当前目录角色为 {role!r}（I5）")
    if not is_owned_loop_issue(dict(issue), owner):
        raise ValidationError(
            f"需求 {issue_ref} 未同时具备 `loop` 标签与负责人 {owner!r}，拒绝写入 intake 纳管普通 Issue"
        )
    existing_intake = getattr(folded, "intake", None)
    if isinstance(existing_intake, dict) and existing_intake.get("key") != rec_key:
        raise ValidationError(
            f"需求 {issue_ref} 已存在有效 intake 记录（{existing_intake.get('key')!r}），拒绝重复纳管"
        )


def require_no_residual_receipt_intents(
    *,
    fallback_dir: Path | None = None,
    issue_ref: str | None = None,
    write_log: WriteLogStore | None = None,
) -> None:
    """Fail closed when legacy `<loop_home>/receipt-intents/*.json` files remain from an older version."""
    try:
        residual = find_residual_receipt_intents(
            fallback_dir=fallback_dir, issue_ref=issue_ref, write_log=write_log
        )
    except OSError as exc:
        raise ValidationError(
            f"检查旧版残留 receipt-intents 目录失败：{exc}。请先用旧版完成未结算回执或由搭档排查权限后处理，禁止静默忽略"
        ) from exc
    if not residual:
        return
    names = ", ".join(str(p) for p in residual)
    scope = f"需求 {issue_ref} 的" if issue_ref else ""
    raise ValidationError(
        f"检测到{scope}旧版残留回执意图文件（{names}）：当前版本已移除 receipt-intents，"
        "请先用旧版完成该回执，或由搭档核查平台评论后作废/清理残留文件再继续（禁止静默忽略）"
    )


def _require_workdir_ctx(cwd: str) -> WorkdirContext:
    """5.1 I5 & 5.10 (R4-N9/N11): 工作目录只取真实 os.getcwd()（先 realpath），必须在 Loop 根目录内，
    且在设置 XXN_LOOP_SESSION_ROOT 时严格收紧在其子树与同一角色/单元上下文内（只收紧、绝不放宽）。"""
    return require_legacy_workdir_session(cwd, action_label="写命令", error_cls=ValidationError)


def _require_management_ctx(
    cwd: str,
    *,
    config: Mapping[str, Any] | None,
    command: str,
    variant: str | None = None,
    action: str | None = None,
    kind: str | None = None,
    result: str | None = None,
    cleanup_obsolete_prs: bool = False,
    adopt_log: bool = False,
    release: bool = False,
    claim: str | None = None,
    action_label: str = "管理命令",
) -> tuple[WorkdirContext, SessionContext]:
    """D2.2 & D2.3: Resolve management caller context across legacy `<loop_home>` roles and `registered_main_checkout`."""
    return resolve_management_caller_ctx(
        cwd,
        config=config,
        command=command,
        variant=variant,
        action=action,
        kind=kind,
        result=result,
        cleanup_obsolete_prs=cleanup_obsolete_prs,
        adopt_log=adopt_log,
        release=release,
        claim=claim,
        action_label=action_label,
        error_cls=ValidationError,
    )


def _normalize_drill_repo(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw or raw != raw.strip() or "#" in raw or "\\" in raw or "/" not in raw:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    segs = raw.split("/")
    return raw if len(segs) >= 2 and all(seg and seg not in {".", ".."} for seg in segs) else None


def _resolve_partner_confirm_by(
    cwd: str,
    issue_ref: str,
    *,
    issue: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve partner confirm `by` via two-factor `XXN_LOOP_DRILL_SCOPE` (`<canonical_loop_home>|<repo>`)."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    raw_scope = env_map.get("XXN_LOOP_DRILL_SCOPE")
    if not isinstance(raw_scope, str) or raw_scope.count("|") != 1:
        return "用户"
    scope_home_raw, scope_repo_raw = raw_scope.split("|")

    scope_repo = _normalize_drill_repo(scope_repo_raw)
    if scope_repo is None or not isinstance(issue_ref, str) or not issue_ref or issue_ref != issue_ref.strip():
        return "用户"
    try:
        issue_repo_raw, issue_num = parse_issue_ref(canonicalize_issue_ref(issue_ref))
    except ValueError:
        return "用户"
    if issue_num < 1 or _normalize_drill_repo(issue_repo_raw) != scope_repo:
        return "用户"
    if isinstance(issue, Mapping):
        resolved_repo = issue.get("repo")
        if resolved_repo is not None and (
            not isinstance(resolved_repo, str) or _normalize_drill_repo(resolved_repo) != scope_repo
        ):
            return "用户"
    return (
        "模拟用户"
        if is_cwd_within_exact_loop_home(cwd, scope_home_raw, env=env_map, required_role="搭档")
        else "用户"
    )


def _resolve_fallback_dir(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
    return resolve_compat_fallback_dir(fallback_dir, forge=forge, write_log=write_log)


def _resolve_write_log(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> WriteLogStore:
    return resolve_write_log_store(write_log, forge=forge, fallback_dir=fallback_dir)


def _resolve_pending_store(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> MergePendingStore:
    return MergePendingStore(
        fallback_dir=_resolve_fallback_dir(write_log, forge=forge, fallback_dir=fallback_dir)
    )


def _resolve_witness_store(
    write_log: WriteLogStore | None = None,
    *,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
) -> MergeWitnessStore:
    return MergeWitnessStore(
        fallback_dir=_resolve_fallback_dir(write_log, forge=forge, fallback_dir=fallback_dir)
    )


def _issue_lock_for(
    issue_ref: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    fallback_dir: Path | None = None,
    timeout_seconds: float | None = None,
) -> AbstractContextManager[Path]:
    """Acquire cross-platform per-issue lock (B4) with consistent fallback_dir resolution.

    Lock ordering invariant: ALWAYS acquire `issue_lock` outside `write_log.write_session()`.
    """
    fb = _resolve_fallback_dir(write_log, forge=forge, fallback_dir=fallback_dir)
    if timeout_seconds is None:
        return issue_lock(issue_ref, fallback_dir=fb)
    return issue_lock(issue_ref, fallback_dir=fb, timeout_seconds=timeout_seconds)


def _append_write_log(
    issue_ref: str,
    comment: dict[str, Any],
    rec: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    fallback_dir: Path | None = None,
    forge: Any | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    store = _resolve_write_log(write_log, forge=forge, fallback_dir=fallback_dir)
    return store.append(canonicalize_issue_ref(issue_ref), comment, rec, extra=extra)


# ---------------------------------------------------------------------------
# Core Record Entrypoint (with PR 2A Sec R3-B1 Dedup-Before-Lock & 3-Stage Commit)
# ---------------------------------------------------------------------------

def _validate_delegated_mainline_confirm_replay(
    existing_rec: Mapping[str, Any],
    candidate_rec: Mapping[str, Any],
    *,
    has_problems: bool = False,
) -> None:
    existing_dm = existing_rec.get("delegate_merge")
    cand_dm = candidate_rec.get("delegate_merge")
    if existing_dm is not True and cand_dm is not True:
        return
    if has_problems:
        raise ValidationError("受控主干确认（delegate_merge=true）禁止附带 problems 冒充幂等重放")
    if "delegate_merge" in candidate_rec and not isinstance(cand_dm, bool):
        raise ValidationError("confirm.delegate_merge 必须为布尔值")
    if bool(existing_dm is True) != bool(cand_dm is True):
        raise ValidationError(
            f"同 key 确认记录 {existing_rec.get('key')!r} 的 delegate_merge 冲突"
            f"（已落账 {bool(existing_dm is True)!r} != 本次 {bool(cand_dm is True)!r}），拒绝幂等放行"
        )
    if existing_rec.get("decision") != candidate_rec.get("decision"):
        raise ValidationError(
            f"同 key 受控确认记录 {existing_rec.get('key')!r} 的 decision 冲突"
            f"（已落账 {existing_rec.get('decision')!r} != 本次 {candidate_rec.get('decision')!r}），拒绝幂等放行"
        )
    if existing_rec.get("choice") != candidate_rec.get("choice"):
        raise ValidationError(
            f"同 key 受控确认记录 {existing_rec.get('key')!r} 的 choice 冲突"
            f"（已落账 {existing_rec.get('choice')!r} != 本次 {candidate_rec.get('choice')!r}），拒绝幂等放行"
        )
    if existing_rec.get("targets") != candidate_rec.get("targets"):
        raise ValidationError(
            f"同 key 受控确认记录 {existing_rec.get('key')!r} 的 targets 快照冲突，拒绝幂等放行"
        )
    existing_ask_refs = [r for r in (existing_rec.get("refs") or []) if isinstance(r, str) and r.startswith("ask:")]
    cand_ask_refs = [r for r in (candidate_rec.get("refs") or []) if isinstance(r, str) and r.startswith("ask:")]
    if existing_ask_refs and cand_ask_refs != existing_ask_refs:
        raise ValidationError(
            f"同 key 受控确认记录 {existing_rec.get('key')!r} 的关联提问 refs 冲突"
            f"（已落账 {existing_ask_refs!r} != 本次 {cand_ask_refs!r}），拒绝幂等放行"
        )
    if candidate_rec.get("decision") != "同意" or candidate_rec.get("choice") is not None:
        raise ValidationError("受控主干确认（delegate_merge=true）必须为 decision='同意' 且不得填写 choice")
    if not is_valid_mainline_targets(candidate_rec.get("targets")):
        raise ValidationError(
            f"同 key 受控确认记录 {existing_rec.get('key')!r} 缺少有效 targets 快照，拒绝幂等放行"
        )


def _validate_new_delegated_mainline_confirm(
    issue: Mapping[str, Any],
    folded: Any,
    rec: dict[str, Any],
    *,
    forge: Any,
) -> None:
    target_ask = None
    for rkey in rec.get("refs") or []:
        if rkey in folded.asks:
            target_ask = folded.asks[rkey]
            break
    validate_confirm_against_ask(rec, target_ask)
    latest_ml_ask = latest_valid_mainline_ask(folded)
    if latest_ml_ask is None or target_ask is None or target_ask.get("key") != latest_ml_ask.get("key"):
        raise ValidationError(
            "confirm.delegate_merge=true 必须针对当前有效路线下最新一轮有效主干合并提问（ask:合并主分支:...）"
        )
    ask_targets = target_ask.get("targets")
    if not is_valid_mainline_targets(ask_targets) or rec.get("targets") != ask_targets:
        raise ValidationError(
            f"confirm.targets 必须与所答主干提问 {target_ask['key']} 的有效 ask.targets 逐仓完全相等"
        )
    validate_live_mainline_targets_match(
        issue,
        ask_targets,
        require_evidence=not getattr(forge, "self_hydrated_prs", False),
    )


def require_issue_owner(config: Mapping[str, Any], issue_ref: str | Mapping[str, Any], forge: Any) -> str:
    owner = resolve_issue_owner(config, issue_ref, forge=_bound_owner_forge(forge), require_configured=True)
    assert owner is not None
    return owner


# Record validation imports follow, so bind the config-only adapter here to keep imports acyclic.
@resolve_follow_owner.register(FakeForge)
def _fake_follow_owner(forge: FakeForge, config: Mapping[str, Any], ref: str) -> str:
    return require_issue_owner(config, ref, forge)


def _remote_baseline_exists(forge: Any, repo: str, branch: str) -> bool:
    try:
        if hasattr(forge, "resolve_configured_repo"):
            repo = forge.resolve_configured_repo(repo)
        adapter = forge.adapter_for_repo(repo) if hasattr(forge, "adapter_for_repo") else forge
        client = getattr(adapter, "_client", None)
        if client is None:
            raise ForgeError("当前平台不支持查询远端分支")
        validate_repo_slug(client.platform, repo)
        if client.platform == "gitlab":
            project = f"projects/{quote(repo, safe='')}"
            branches = f"{project}/repository/branches"
            sha_key = "id"
        else:
            project = f"repos/{repo}"
            branches = f"{project}/branches"
            sha_key = "sha"
        return read_branch_head(client, f"{branches}/{quote(branch, safe='')}", sha_key) is not None
    except (ForgeError, ValueError) as exc:
        raise ValidationError(f"无法核验 {repo} 远端基线 {branch}，拒绝修改 base_branch：{exc}") from exc


def _check_ruling_replan(
    folded: FoldedIssue, plan: dict[str, Any], forge: Any, write_log: WriteLogStore, entries: list[dict[str, Any]],
) -> None:
    if not getattr(forge, "self_hydrated_prs", False) and (pending := pending_ruling_replans(folded)):
        _, folded = hydrate_and_fold_issue(
            forge, folded.issue, folded.owner, write_log=write_log, write_log_entries=entries,
        )
        if folded.merge_evidence_errors:
            reason = folded.merge_evidence_errors[0]["reason"]
            raise ValidationError(f"无法核验裁决改计划（{','.join(pending)}）的合并状态：{reason}")
    required = active_pending_ruling_replan_asks(folded)
    if not required:
        return
    missing = [key for key in required if key not in plan.get("refs", [])]
    if missing:
        raise ValidationError(f"裁决改计划须用 --refs 引用本地提问键 {','.join(missing)}")
    effective, reasons, _ = _is_plan_effective(
        plan, len(folded.records), folded.asks, folded.confirms_by_ask, folded.record_index,
        folded.plan, folded.effective_plan_tier,
    )
    if not effective:
        raise ValidationError(
            f"裁决改计划（{','.join(required)}）须立即生效，请检查未获同意的提问或路线条件：{', '.join(reasons)}"
        )


def _check_plan_starts(
    forge: Any, folded: FoldedIssue, plan: dict[str, Any], write_log: WriteLogStore,
) -> None:
    if folded.plan is None:
        return
    previous = folded.previous_plan_bases()
    current = plan.get("repo_tracks", {})
    changed = {
        repo for key, repo in folded.plan_repos(plan).items()
        if previous.get(key) != current.get(repo, {}).get("base_branch")
    }
    if not changed:
        return
    locked = set(collect_issue_anchors(
        folded.issue, folded, fallback_dir=_resolve_fallback_dir(write_log, forge=forge)
    ))
    for unit, attempts in folded.unit_attempts.items():
        if not is_merge_unit(unit):
            continue
        for att in attempts.values():
            if att.brief:
                locked.update(resolve_brief_repos(folded, att.brief))
                locked.add(resolve_target_repo(folded, unit, att))
    locked_keys = {repo.strip().casefold() for repo in locked}
    baseline = resolve_expected_base_branch(folded.issue)
    for repo in sorted(changed):
        if repo.casefold() in locked_keys or _remote_baseline_exists(forge, repo, baseline):
            raise ValidationError(f"plan.repo_tracks[{repo!r}] 已切基线或发出交付、修复简报，不能修改 base_branch")


def check_plan_context(owner_folded, rec, config, forge, wl_store, wl_entries_pre):
    if rec["key"] not in owner_folded.by_key:
        _check_ruling_replan(owner_folded, rec, forge, wl_store, wl_entries_pre)
        tracks = resolve_plan_tracks(rec, owner_folded.plan_repos(rec), config.get("repos_config", {}))
        if tracks:
            rec["repo_tracks"] = tracks
        _check_plan_starts(forge, owner_folded, rec, wl_store)
    approved_downgrade_tiers: set[str] = set()
    for rkey in rec.get("refs") or []:
        m_dg = DOWNGRADE_ASK_KEY_RE.match(rkey)
        if m_dg:
            conf = owner_folded.confirms_by_ask.get(rkey)
            if conf and (conf.get("choice") == "同意降档" or conf.get("decision") == "同意"):
                approved_downgrade_tiers.add(m_dg.group(1))
            continue
        needs_2_4 = False
        if rkey.startswith("ask:改设计:"):
            conf = owner_folded.confirms_by_ask.get(rkey)
            if conf is None or conf.get("choice") == "回需求规划":
                needs_2_4 = True
        elif rkey.startswith("ask:待您裁决:"):
            conf = owner_folded.confirms_by_ask.get(rkey)
            if conf and conf.get("choice") == "回需求规划":
                needs_2_4 = True
        if needs_2_4:
            ok_bp, bp_err = plan_supports_back_to_planning(rec)
            if not ok_bp:
                raise ValidationError(bp_err)

    if owner_folded.plan is not None:
        old_tier = owner_folded.effective_plan_tier
        new_tier = rec.get("tier")
        if old_tier in TIER_ORDER and new_tier in TIER_ORDER and TIER_ORDER[new_tier] < TIER_ORDER[old_tier]:
            if new_tier not in approved_downgrade_tiers:
                raise ValidationError(
                    f"路线档位自动只升不降（当前 {old_tier!r} -> {new_tier!r}），降档必须先由用户同意 ask:降档:{new_tier}:*（R5-P3）"
                )


def record_entry(
    forge: Any,
    config: dict[str, Any],
    issue_ref: str,
    kind: str,
    fields: dict[str, Any],
    body: str,
    *,
    cwd: str,
    allow_auto_pref: bool = False,
    allow_merge_cmd: bool = False,
    allow_reask_cmd: bool = False,
    allow_downgrade_ask_cmd: bool = False,
    allow_stop_cmd: bool = False,
    allow_claim_cmd: bool = False,
    claim_id: str | None = None,
    verified_brief_rec: dict[str, Any] | None = None,
    skip_sync: bool = False,
    dry_run: bool = False,
    write_log: WriteLogStore | None = None,
    pre_folded: tuple[dict[str, Any], Any] | None = None,
    management_command: tuple[str, str | None] | None = None,
    confirm_had_problems: bool = False,
    host_store: Any | None = None,
) -> dict[str, Any]:
    """Validate (I3, I5, R5-S1/H1, schema + contextual), dedup by key, append comment, log digest, nonfatal sync."""
    if kind == "ledger":
        raise ValidationError("ledger 由脚本自动重建，不对任何角色开放命令（5.1）")
    if kind == "merge" and not allow_merge_cmd:
        raise ValidationError("merge 失败记录只能由调度经 loop merge 写入（5.1 I5）")
    if kind == "stopped" and not allow_stop_cmd:
        raise ValidationError("stopped 记录只能由调度经 loop stop --action 写入（5.1 I5）")
    if kind == "claim" and not allow_claim_cmd:
        raise ValidationError("claim 记录只能经 loop claim 写入（5.1 I5）")

    sess_ctx, eff_claim_id = resolve_unit_caller_context(cwd, claim_arg=claim_id, action_label=f"写入 {kind}")
    ctx: WorkdirContext | None = sess_ctx.workdir_ctx if sess_ctx.kind in {"legacy_role", "legacy_unit"} else None
    mgmt_sess_ctx: SessionContext | None = None
    using_claim_ctx = sess_ctx.kind == "claimed_worktree" or (
        sess_ctx.kind == "unclaimed_outside" and eff_claim_id is not None
    )
    if not using_claim_ctx and ctx is None:
        if management_command is not None:
            ctx, mgmt_sess_ctx = _require_management_ctx(
                cwd,
                config=config,
                command=management_command[0],
                variant=management_command[1],
                action_label=f"写入 {kind}",
            )
        else:
            ctx = _require_workdir_ctx(cwd)
    if "by" in fields and fields["by"] is not None:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    owner = require_issue_owner(config, issue_ref, forge)
    wl_store = _resolve_write_log(write_log, forge=forge)
    wl_entries_pre = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
    if pre_folded is not None:
        issue, owner_folded = pre_folded
    else:
        issue = forge.get_issue(issue_ref)
        owner_folded = fold_issue_for_command(
            issue, owner, write_log=wl_store, forge=forge, write_log_entries=wl_entries_pre
        )

    verified_claim_rec: dict[str, Any] | None = None
    if using_claim_ctx:
        assert eff_claim_id is not None
        ck = parse_local_claim_key(eff_claim_id, issue_ref)
        if ck is None:
            raise ValidationError(f"非法的认领 ID：{eff_claim_id!r}")
        c_unit, c_att, _ = ck
        verified_claim_rec = verify_active_claim_for_attempt(
            owner_folded,
            issue_ref=issue_ref,
            unit_id=c_unit,
            attempt=c_att,
            claim_id=eff_claim_id,
            ctx=sess_ctx,
            write_log=wl_store,
            forge=forge,
        )
        caller_role = str(verified_claim_rec["by"])
        caller_unit_id: str | None = c_unit
        caller_attempt: int | None = c_att
        caller_issue_ref: str | None = issue_ref
        caller_is_windows = sess_ctx.is_windows
    else:
        assert ctx is not None
        caller_role = ctx.role
        caller_unit_id = ctx.unit_id
        caller_attempt = ctx.attempt
        caller_issue_ref = ctx.issue_ref
        caller_is_windows = ctx.is_windows

    is_partner_void = kind == "void" and caller_role == "搭档"
    pre_takeover = is_issue_takeover_pending(issue, owner, wl_entries_pre)
    if not is_partner_void:
        require_issue_not_takeover_pending(
            issue,
            owner,
            issue_ref=issue_ref,
            write_log=wl_store,
            forge=forge,
            write_log_entries=wl_entries_pre,
            action_label=f"写入 {kind}",
        )

    if kind != "intake":
        if is_partner_void and pre_takeover and getattr(owner_folded, "intake", None) is None:
            target_cid = fields.get("comment")
            cids = [target_cid] if type(target_cid) is int else ()
            raise ValidationError(
                f"需求 {issue_ref} 处于换机待接管状态且缺少有效 intake，拒绝写入 void；"
                + format_takeover_recovery_guidance(issue_ref, cids, has_intake=False)
            )
        require_issue_has_intake(issue_ref, owner_folded, action_label=f"写入 {kind}")

    rec: dict[str, Any] = dict(fields)
    rec["v"] = 1
    rec["kind"] = kind

    # Resolve `by` strictly from workdir/claim role (5.1 I5)
    if kind == "confirm":
        if caller_role == "搭档":
            if mgmt_sess_ctx is not None and mgmt_sess_ctx.kind == "registered_main_checkout":
                # D2.2: Under `registered_main_checkout` (`user_authorized=False`), forbid `confirm` while the
                # same issue & same directory has an undelivered/unstopped non-follow `mode='light'` claim.
                local_lights = find_local_light_claims_for_issue_and_dir(
                    issue_ref,
                    cwd,
                    checkout_root=mgmt_sess_ctx.main_checkout,
                    write_log=wl_store,
                    forge=forge,
                )
                for lc in local_lights:
                    lc_u = str(lc.get("unit_id") or "")
                    lc_att = lc.get("attempt")
                    lc_key = str(lc.get("claim_id") or "")
                    if not lc_u or not isinstance(lc_att, int):
                        continue
                    ua_lc = (getattr(owner_folded, "unit_attempts", None) or {}).get(lc_u, {}).get(lc_att)
                    if (
                        ua_lc is not None
                        and ua_lc.stopped is None
                        and ua_lc.receipt is None
                        and ua_lc.ruling is None
                        and lc_key in (getattr(ua_lc, "active_claims", None) or {})
                    ):
                        raise ValidationError(
                            f"当前目录在需求 {issue_ref} 下存在未交回的非跟进轻缓存认领（{lc_key}，单元 {lc_u}#{lc_att}），"
                            f"已登记主检出（user_authorized=False）禁止在此期间代记 confirm（D2.2/I5）"
                        )
            rec["by"] = _resolve_partner_confirm_by(cwd, issue_ref, issue=issue)
        elif caller_role == "调度" and allow_auto_pref:
            rec["by"] = "偏好"
        else:
            raise ValidationError(
                f"confirm 只能由搭档（by=用户/模拟用户）或调度自动通过（by=偏好）写入，当前目录角色为 {caller_role!r}（I5）"
            )
    else:
        rec["by"] = caller_role

    if kind == "ask" and caller_role == "搭档" and not (allow_reask_cmd or allow_downgrade_ask_cmd):
        raise ValidationError("搭档只能用 loop reask 重问入口卡点或用 loop ask-downgrade 发起降档确认（5.1 I5 / R5-P3）")
    if kind == "ask" and caller_role == "裁决":
        raise ValidationError("裁决会话禁止自写 ask，待您裁决统一由调度按裁决内容代记（R5-S1 / I5）")

    rec.setdefault("stage", "")
    rec.setdefault("refs", [])
    rec.setdefault("at", now_iso())

    # Enforce unit-session issue_ref, stage == workdir/claim unit (R4-N10/N12) & brief ownership (I5) & R5-H1 freeze
    if caller_unit_id is not None:
        if caller_issue_ref:
            issue_mismatch = (
                caller_issue_ref.lower() != issue_ref.lower()
                if caller_is_windows
                else caller_issue_ref != issue_ref
            )
            if issue_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属需求为 {caller_issue_ref!r}，不能写入目标需求 {issue_ref!r}（I5 R4-N12）"
                )
        if using_claim_ctx:
            canonical_unit: str | None = caller_unit_id
            matched_brief = owner_folded.by_key.get(f"brief:{caller_unit_id}#{caller_attempt}")
        else:
            assert ctx is not None
            canonical_unit, matched_brief = resolve_ctx_unit_against_briefs(ctx, owner_folded.by_key)
        assert canonical_unit is not None
        if verified_brief_rec is not None:
            vb_stage = verified_brief_rec.get("stage") or ""
            vb_mismatch = (
                vb_stage.lower() != caller_unit_id.lower()
                if caller_is_windows
                else vb_stage != caller_unit_id
            )
            if vb_stage and vb_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {caller_unit_id!r}，与简报 stage={vb_stage!r} 不匹配（I5 R4-N10）"
                )
            if vb_stage:
                canonical_unit = vb_stage
        if rec.get("stage"):
            stage_mismatch = (
                rec["stage"].lower() != canonical_unit.lower()
                if caller_is_windows
                else rec["stage"] != canonical_unit
            )
            if stage_mismatch:
                raise ValidationError(
                    f"单元会话工作目录所属单元为 {canonical_unit!r}，记录 stage={rec['stage']!r} 必须等于工作目录所属单元（I5 R4-N10）"
                )
        if rec.get("attempt") is not None and int(rec["attempt"]) != caller_attempt:
            raise ValidationError(
                f"单元会话工作目录所属 attempt 为 {caller_attempt}，记录 attempt={rec['attempt']} 不匹配（I5）"
            )
        rec["stage"] = canonical_unit
        rec["attempt"] = caller_attempt

        # 5.1 & 5.2 I4 & R5-H1: 简报已记 stopped 或（非跟进会话）已交 receipt/ruling 后，立即冻结全部写权限
        own_stopped_key = f"stopped:brief:{canonical_unit}#{caller_attempt}"
        if own_stopped_key in owner_folded.by_key:
            raise ValidationError("该简报已记 stopped，不再收任何回执或记录（I4/I5/R5-H1）")
        if caller_role != "跟进":
            if (
                f"receipt:{canonical_unit}#{caller_attempt}" in owner_folded.by_key
                or f"ruling:{canonical_unit}#{caller_attempt}" in owner_folded.by_key
            ):
                raise ValidationError(
                    f"简报 brief:{canonical_unit}#{caller_attempt} 已交回执/裁决，写权限已冻结，拒收任何后续写入（R5-H1/R5-S1）"
                )

        if not using_claim_ctx:
            ua_obj = (
                (getattr(owner_folded, "unit_attempts", None) or {})
                .get(canonical_unit, {})
                .get(caller_attempt)
            )
            if eff_claim_id is not None:
                assert caller_attempt is not None
                verify_active_claim_for_attempt(
                    owner_folded,
                    issue_ref=issue_ref,
                    unit_id=canonical_unit,
                    attempt=caller_attempt,
                    claim_id=eff_claim_id,
                    ctx=sess_ctx,
                    write_log=wl_store,
                    forge=forge,
                )
            elif ua_obj is not None and getattr(ua_obj, "had_any_claim", False):
                raise ValidationError(
                    f"简报 brief:{canonical_unit}#{caller_attempt} 已有认领记录，必须通过当前有效认领（--claim 或已标记 worktree）写入（I5）"
                )

        if kind in {"receipt", "review", "problem", "ruling"}:
            if verified_brief_rec is None:
                verified_brief_rec = matched_brief
                if verified_brief_rec is None or verified_brief_rec.get("kind") != "brief":
                    bkey = f"brief:{canonical_unit}#{caller_attempt}"
                    raise ValidationError(f"在 {issue_ref} 中未找到对应简报 {bkey}，拒绝写入（I5）")
            if not using_claim_ctx:
                expected_workdir = brief_legacy_workdir(issue, verified_brief_rec)
                if not is_cwd_within_brief_workdir(cwd, expected_workdir):
                    raise ValidationError(
                        f"当前工作目录 {cwd!r} 不在简报 {verified_brief_rec['key']} 的 workdir {expected_workdir!r} 内（I5）"
                    )
        elif kind == "design" and caller_role == "阶段":
            bkey = f"brief:{canonical_unit}#{caller_attempt}"
            b_rec = verified_brief_rec or matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or (
                not using_claim_ctx and not is_cwd_within_brief_workdir(cwd, brief_legacy_workdir(issue, b_rec))
            ):
                raise ValidationError(f"阶段会话写 design 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")
        elif kind == "follow" and caller_role == "跟进":
            bkey = f"brief:跟进#{caller_attempt}"
            b_rec = matched_brief or owner_folded.by_key.get(bkey)
            if b_rec is None or (
                not using_claim_ctx and not is_cwd_within_brief_workdir(cwd, brief_legacy_workdir(issue, b_rec))
            ):
                raise ValidationError(f"跟进会话写 follow 时工作目录必须在自己简报 {bkey} 的 workdir 内（I5）")

    if kind == "follow" and caller_role == "搭档" and rec.get("action") == "开始":
        rec.setdefault("mode", config.get("follow", {}).get("mode", "native"))
        toggle = owner_folded.latest_follow_toggle()
        if toggle and toggle["action"] == "开始":
            interval, _ = resolve_follow_interval_minutes(owner_folded)
            requested = rec.get("interval_minutes") or (owner_folded.plan or {}).get("follow_interval_minutes") or 15
            if (rec.get("group"), rec["mode"], requested) != (toggle["group"], toggle.get("mode", "native"), interval):
                raise ValidationError("跟进已开始，切换群、执行方式或间隔前请先停跟")
            rec["key"] = toggle["key"]
        else:
            require_clear_follow(owner_folded, forge, wl_store, host_store)
    if kind == "follow" and caller_role == "跟进":
        active = require_current_follow(owner_folded, caller_attempt, cwd, eff_claim_id)
        if rec.get("group") != owner_folded.latest_follow_toggle()["group"]:
            raise ValidationError("禁止跨群写入跟进记录（I5）")
        if active.brief.get("follow_mode") == "external" and rec.get("action") == "新承诺":
            if not isinstance(rec.get("msg_id"), str) or not rec["msg_id"].strip():
                raise ValidationError("外部跟进新承诺必须提供稳定 msg_id")
            rec["key"] = _deterministic_key(kind, rec, owner_folded)

    if not rec.get("key"):
        rec["key"] = _deterministic_key(kind, rec, owner_folded)

    if kind == "intake":
        _validate_intake_admission(
            issue, owner_folded, issue_ref=issue_ref, owner=owner, role=caller_role, rec_key=str(rec["key"])
        )

    # Inherit stage & attempt from referenced ask on user confirm (so unit/attempt linkage is preserved)
    if kind == "confirm":
        for rkey in rec.get("refs") or []:
            if rkey in owner_folded.asks:
                ref_ask = owner_folded.asks[rkey]
                if not rec.get("stage") and ref_ask.get("stage"):
                    rec["stage"] = ref_ask["stage"]
                if rec.get("attempt") is None and ref_ask.get("attempt") is not None:
                    rec["attempt"] = ref_ask["attempt"]
                break

    # R5-R6: Bind pr & head on user confirm for ask:合并进基线:<unit>#<att>:<pr_tok>:<head8> strictly from target_ask!
    if kind == "confirm" and rec.get("by") in {"用户", "模拟用户"}:
        for rkey in rec.get("refs") or []:
            m_ma = MERGE_ASK_KEY_RE.match(rkey)
            if m_ma:
                target_ask = owner_folded.asks.get(rkey)
                if target_ask is not None:
                    ask_pr = target_ask.get("pr")
                    ask_head = target_ask.get("head")
                    if ask_pr:
                        if not rec.get("pr"):
                            rec["pr"] = str(ask_pr)
                        elif str(rec["pr"]) != str(ask_pr):
                            raise ValidationError(
                                f"confirm.pr={rec['pr']!r} 与所答提问 {rkey} 绑定的 pr={ask_pr!r} 不一致（R5-R6）"
                            )
                    if ask_head:
                        if not rec.get("head"):
                            rec["head"] = str(ask_head)
                        elif str(rec["head"]) != str(ask_head):
                            raise ValidationError(
                                f"confirm.head={rec['head']!r} 与所答提问 {rkey} 绑定的 head={ask_head!r} 不一致（R5-R6）"
                            )
                break

    # R5-P3 & P-3: Inherit previous effective plan tier when optional `tier` is omitted on subsequent plans
    if kind == "plan" and owner_folded.plan is not None and rec.get("tier") is None:
        rec["tier"] = owner_folded.effective_plan_tier

    # PR 3B: Mainline ask carrying targets must keep explicit `options: []` (aligned with indep_checker._check_mainline_record)
    if kind == "ask" and "targets" in rec and "options" not in rec:
        rec["options"] = []

    # Schema + I5 role validation
    carry_over_locked = (
        is_carry_over_rework_attempt(owner_folded, rec.get("stage") or "", rec.get("attempt"))
        if kind == "review"
        else False
    )
    validate_record(rec, body, carry_over_rework=carry_over_locked, require_receipt_evidence=(kind == "receipt"))

    # Contextual validation (I3 & 5.1/5.3)
    if kind == "confirm":
        existing_pre_confirm = owner_folded.by_key.get(rec["key"])
        if existing_pre_confirm is not None:
            target_ask = None
            for rkey in rec.get("refs") or []:
                if rkey in owner_folded.asks:
                    target_ask = owner_folded.asks[rkey]
                    break
            validate_confirm_against_ask(rec, target_ask)
            _validate_delegated_mainline_confirm_replay(
                existing_pre_confirm, rec, has_problems=confirm_had_problems
            )
        elif rec.get("delegate_merge") is True:
            if pre_folded is None:
                issue, owner_folded = hydrate_and_fold_issue(
                    forge,
                    issue,
                    owner,
                    write_log=wl_store,
                    write_log_entries=wl_entries_pre,
                    force_mainline_check=True,
                )
            _validate_new_delegated_mainline_confirm(issue, owner_folded, rec, forge=forge)
        else:
            target_ask = None
            for rkey in rec.get("refs") or []:
                if rkey in owner_folded.asks:
                    target_ask = owner_folded.asks[rkey]
                    break
            validate_confirm_against_ask(rec, target_ask)

    elif kind == "receipt":
        brief_rec = verified_brief_rec
        if brief_rec is None:
            for rkey in rec.get("refs") or []:
                if rkey in owner_folded.by_key and owner_folded.by_key[rkey]["kind"] == "brief":
                    brief_rec = owner_folded.by_key[rkey]
                    break
        if brief_rec is None and rec.get("stage") and rec.get("attempt") is not None:
            brief_rec = owner_folded.by_key.get(f"brief:{rec['stage']}#{rec['attempt']}")
        st = rec.get("stage") or ""
        att_n = rec.get("attempt")
        att_obj = (owner_folded.unit_attempts.get(st) or {}).get(att_n) if att_n is not None else None
        latest_rev = att_obj.reviews[-1] if (att_obj and att_obj.reviews) else None
        rev_lim_hit = review_limit_exceeded(owner_folded.plan, att_obj)
        validate_receipt_against_context(
            rec,
            brief_rec,
            owner_folded.pending_problems(),
            latest_review=latest_rev,
            review_limit_hit=rev_lim_hit,
        )

    elif kind == "ruling":
        ru_id = rec.get("stage") or ""
        policy = ruling_policy_for_unit(owner_folded, ru_id)
        if rec["outcome"] not in policy["allowed_outcomes"]:
            raise ValidationError(
                f"裁决越权（I3）：{ru_id} 只允许提交 {sorted(policy['allowed_outcomes'])}，收到 outcome={rec['outcome']!r}"
            )
        if rec["outcome"] == "问题分诊":
            tpid = policy["target_pid"]
            triage = rec.get("triage") or {}
            if tpid and tpid not in triage:
                raise ValidationError(f"问题分诊必须覆盖触发问题 {tpid}（收到 {sorted(triage.keys())}）（I3）")
        if rec.get("recommendation") is not None and rec["outcome"] == "超出授权":
            if rec["recommendation"] not in policy["ask_options"]:
                raise ValidationError(
                    f"ruling.recommendation={rec['recommendation']!r} 不在脚本固定选项 {policy['ask_options']} 中（R5-S1/I3）"
                )

    elif kind == "plan":
        check_plan_context(owner_folded, rec, config, forge, wl_store, wl_entries_pre)

    # Stage A outbound local-path preflight (runs BEFORE dry_run return & BEFORE any remote write).
    canonical_issue_ref = str(issue.get("ref") or issue_ref)
    participants = resolve_issue_participating_repos(owner_folded)
    if kind in ("intake", "plan", "brief"):
        participants.extend(rec.get("repos") or [])
    preview_allowed_repos = resolve_brief_repos(owner_folded) if rec.get("kind") == "brief" else None
    assert_rendered_records_no_local_path_leaks(
        [(rec, body)], render_title=issue["title"], issue_ref=canonical_issue_ref, allowed_repos=preview_allowed_repos,
        guard=outbound_guard(config, canonical_issue_ref, participants=participants),
        context=f"写入记录 {canonical_issue_ref}:{rec['key']}",
    )

    # `fold_issue_for_command(ignore_corrupt_log=False)` above already validated write-log integrity.
    if dry_run:
        return {"url": "", "key": rec["key"], "status": "校验通过", "dedup": False, "record": rec}

    # PR 2A Sec R3-B1 closure: idempotent replay returns 已存在 BEFORE acquiring write-log lock!
    if rec["key"] in owner_folded.by_key:
        existing_url = owner_folded.comment_url_by_key[rec["key"]]
        return {
            "url": existing_url,
            "key": rec["key"],
            "status": "已存在",
            "dedup": True,
            "record": owner_folded.by_key[rec["key"]],
            "comment_id": owner_folded.comment_id_by_key.get(rec["key"]),
        }
    voided_skip = find_voided_follow_commitment_dedup(issue, owner, owner_folded.voided_comment_ids, rec)
    if voided_skip is not None:
        return voided_skip

    wrote_takeover_void = False
    with wl_store.write_session():
        forge.refresh()
        fresh_issue = forge.get_issue(issue_ref)
        fresh_entries = wl_store.load_all_entries()
        fresh_takeover = is_issue_takeover_pending(fresh_issue, owner, fresh_entries)
        if fresh_takeover and not is_partner_void:
            require_issue_not_takeover_pending(
                fresh_issue,
                owner,
                issue_ref=issue_ref,
                write_log=wl_store,
                forge=forge,
                write_log_entries=fresh_entries,
                action_label=f"写入 {kind}",
            )
        fresh_folded = fold_issue_for_command(
            fresh_issue, owner, write_log=wl_store, forge=forge, write_log_entries=fresh_entries
        )
        if kind == "intake":
            _validate_intake_admission(
                fresh_issue, fresh_folded, issue_ref=issue_ref, owner=owner, role=ctx.role, rec_key=str(rec["key"])
            )
        elif is_partner_void and fresh_takeover and getattr(fresh_folded, "intake", None) is None:
            target_cid = rec.get("comment")
            cids = [target_cid] if type(target_cid) is int else ()
            raise ValidationError(
                f"需求 {issue_ref} 处于换机待接管状态且缺少有效 intake，拒绝写入 void；"
                + format_takeover_recovery_guidance(issue_ref, cids, has_intake=False)
            )
        else:
            require_issue_has_intake(issue_ref, fresh_folded, action_label=f"写入 {kind}")
        if kind == "follow" and caller_role == "跟进":
            require_current_follow(fresh_folded, caller_attempt, cwd, eff_claim_id)
            if eff_claim_id:
                verify_active_claim_for_attempt(
                    fresh_folded, issue_ref=issue_ref, unit_id="跟进", attempt=caller_attempt,
                    claim_id=eff_claim_id, ctx=sess_ctx, write_log=wl_store, forge=forge,
                )
        if rec["key"] in fresh_folded.by_key:
            if kind == "confirm":
                _validate_delegated_mainline_confirm_replay(
                    fresh_folded.by_key[rec["key"]], rec, has_problems=confirm_had_problems
                )
            existing_url = fresh_folded.comment_url_by_key[rec["key"]]
            return {
                "url": existing_url,
                "key": rec["key"],
                "status": "已存在",
                "dedup": True,
                "record": fresh_folded.by_key[rec["key"]],
                "comment_id": fresh_folded.comment_id_by_key.get(rec["key"]),
            }
        if kind == "plan":
            _check_ruling_replan(fresh_folded, rec, forge, wl_store, fresh_entries)
            if fresh_folded.records != owner_folded.records:
                _check_plan_starts(forge, fresh_folded, rec, wl_store)
        if kind == "confirm" and rec.get("delegate_merge") is True:
            fresh_issue, fresh_folded = hydrate_and_fold_issue(
                forge,
                fresh_issue,
                owner,
                write_log=wl_store,
                write_log_entries=fresh_entries,
                force_mainline_check=True,
            )
            _validate_new_delegated_mainline_confirm(fresh_issue, fresh_folded, rec, forge=forge)
        fresh_voided = find_voided_follow_commitment_dedup(fresh_issue, owner, fresh_folded.voided_comment_ids, rec)
        if fresh_voided is not None:
            return fresh_voided
        fresh_ref = str(fresh_issue.get("ref") or issue_ref)
        fresh_allowed_repos = resolve_brief_repos(fresh_folded) if rec.get("kind") == "brief" else None
        assert_rendered_records_no_local_path_leaks(
            [(rec, body)], render_title=fresh_issue["title"], issue_ref=fresh_ref, allowed_repos=fresh_allowed_repos,
            guard=outbound_guard(config, fresh_ref, participants=[*participants, *resolve_issue_participating_repos(fresh_folded)]),
            context=f"写入记录 {fresh_ref}:{rec['key']}",
        )
        rendered = render_record_comment(fresh_issue["title"], rec, body)
        try:
            comment = forge.add_comment(issue_ref, rendered, author=owner)
        except ForgeAuthorMismatchError as exc:
            if exc.landed_comment_id is not None:
                cid = int(exc.landed_comment_id)
                raise_stage_b_author_mismatch_error(
                    issue_ref, f"阶段 B 写入 {rec['key']} 后检测到平台返回作者与 owner 不符：{exc}",
                    bad_comment_ids=[cid], details={"key": rec["key"]}, cause=exc,
                )
            raise
        log_extra = {"takeover_void": True} if (fresh_takeover and is_partner_void) else None
        wrote_takeover_void = bool(log_extra)
        try:
            _append_write_log(issue_ref, comment, rec, write_log=wl_store, extra=log_extra)
        except OSError as exc:
            raise_stage_b_write_log_error(issue_ref, [comment["id"]], exc)

    # Stage C: Non-fatal derived view refresh after primary comment + write-log committed
    sync_warn: str | None = None
    sync_status: dict[str, Any] = {}
    if not skip_sync and not wrote_takeover_void:
        sync_warn, sync_status = _try_nonfatal_sync_detail(
            forge,
            issue_ref,
            owner,
            config=config, write_log=wl_store,
        )

    result: dict[str, Any] = {
        "url": comment["url"],
        "key": rec["key"],
        "status": "新记",
        "dedup": False,
        "record": rec,
        "comment_id": comment["id"],
    }
    if sync_status.get("view_sync_skipped_due_to_anomaly"):
        result["view_sync_skipped_due_to_anomaly"] = True
    if sync_warn:
        result["sync_warning"] = sync_warn
    return result


def _format_reconcile_mismatch_tag(m: dict[str, Any]) -> str:
    cid = m.get("comment_id")
    if cid is not None:
        return str(cid)
    return str(m.get("target") or m.get("category") or "issue").replace(":", "_")


def _format_reconcile_mismatch_detail(m: dict[str, Any]) -> str:
    cid = m.get("comment_id")
    if cid is not None:
        return f"评论 #{cid}：{m['reason']}"
    target = m.get("target") or m.get("category") or "issue"
    return f"{target}：{m['reason']}"


def _record_reconcile_mismatch_bell(
    forge: Any,
    config: dict[str, Any],
    issue_ref: str,
    scope: str,
    mismatches: list[dict[str, Any]],
    cwd: str,
    *,
    write_log: WriteLogStore | None = None,
    guard: OutboundGuard | None = None,
) -> dict[str, Any]:
    guard = guard or outbound_guard(config, issue_ref)
    mismatches = [
        {k: sanitize_outbound_sensitive_in_value(v, guard) for k, v in mismatch.items()}
        for mismatch in mismatches
    ]
    cids_tag = sanitize_local_machine_paths(
        ",".join(_format_reconcile_mismatch_tag(m) for m in mismatches)
    )
    cids_tag = sanitize_outbound_sensitive_text(cids_tag, guard)
    action_tag = f"reconcile-mismatch:{issue_ref}:{scope}:{cids_tag}"
    detail = sanitize_local_machine_paths(
        "；".join(_format_reconcile_mismatch_detail(m) for m in mismatches)
    )
    detail = sanitize_outbound_sensitive_text(detail, guard)
    fields = {
        "key": f"bell:{action_tag}",
        "stage": "",
        "refs": [],
        "to": "搭档",
        "for": action_tag,
    }
    return record_entry(
        forge,
        config,
        issue_ref,
        "bell",
        fields,
        f"对账不符（{scope}）：{detail}，已中止执行并敲搭档处理",
        cwd=cwd,
        write_log=write_log,
        management_command=("record", "bell"),
    )


def preflight_intake(
    raw_markdown: str, repo: str, title: str, owner: str, config: Mapping[str, Any], **guard_options: Any,
) -> tuple[dict[str, Any], str]:
    meta, body = parse_markdown_frontmatter(raw_markdown)
    if "by" in meta:
        raise ValidationError("公共字段 by 由脚本按工作目录推断，不允许手动填写（I5）")

    intake_fields = {
        "at": now_iso(),
        "key": meta.get("key") or "intake",
        "owner": owner,
        "source": meta.get("source", "用户"),
        "repos": meta.get("repos", [repo]),
        "brought": meta.get(
            "brought",
            {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
        ),
    }
    record = {**intake_fields, "v": 1, "kind": "intake", "by": "搭档", "stage": "", "refs": []}
    intake_body = f"新建需求 {repo}"
    validate_record(record, intake_body)
    guard = outbound_guard(config, repo, participants=intake_fields["repos"], **guard_options)
    guard.check({"intake_body": intake_body, "intake_fields": record})
    intake_preview = render_record_comment(title, record, intake_body)
    assert_no_remote_local_path_leaks(
        {"title": title, "body": body, "intake_comment": intake_preview, "labels": ["loop"]},
        guard=guard,
        context=f"新建需求 {repo}",
    )

    return intake_fields, body


def create_demand_issue_with_intake(
    forge: Any,
    config: dict[str, Any],
    *,
    repo: str,
    title: str,
    raw_markdown: str,
    cwd: str,
    write_log: WriteLogStore | None = None,
) -> dict[str, Any]:
    """Create a new Loop demand issue and record its initial intake comment with 3-stage boundaries."""
    owner = resolve_repo_owner(config, repo, forge=_bound_owner_forge(forge), require_configured=True)
    ctx, _ = _require_management_ctx(cwd, config=config, command="new", action_label="loop new")
    if ctx.role != "搭档":
        raise ValidationError(f"loop new 只能由搭档执行，当前目录角色为 {ctx.role!r}（I5）")

    intake_fields, body = preflight_intake(raw_markdown, repo, title, owner, config)
    wl_store = _resolve_write_log(write_log, forge=forge)
    with wl_store.write_session():
        issue = forge.create_issue(
            repo=repo,
            title=title,
            body=body,
            assignee=owner,
            labels=["loop"],
        )
        try:
            res = record_entry(
                forge,
                config,
                issue["ref"],
                "intake",
                intake_fields,
                f"新建需求 {repo}",
                cwd=cwd,
                skip_sync=True,
                write_log=wl_store,
                management_command=("new", None),
            )
        except (ForgeError, ValidationError) as exc:
            raise_stage_b_partial_remote_error(issue["ref"], [], exc, created_issue=True)

    sync_warn: str | None = None
    sync_status: dict[str, Any] = {}
    try:
        with _issue_lock_for(issue["ref"], write_log=wl_store, forge=forge):
            forge.refresh()
            sync_warn, sync_status = _try_nonfatal_sync_detail(
                forge,
                issue["ref"],
                owner,
                config=config, write_log=wl_store,
            )
    except (ForgeError, TimeoutError, OSError) as exc:
        sync_warn = f"派生视图刷新失败（不影响已提交结果），请由搭档或调度运行 `loop sync --issue {issue['ref']}` 修复：{exc}"
        print(f"WARNING: {sync_warn}", file=sys.stderr)
    out: dict[str, Any] = {"issue": issue["ref"], "intake_url": res["url"]}
    if sync_status.get("view_sync_skipped_due_to_anomaly"):
        out["view_sync_skipped_due_to_anomaly"] = True
    if sync_warn:
        out["sync_warning"] = sync_warn
    return out
