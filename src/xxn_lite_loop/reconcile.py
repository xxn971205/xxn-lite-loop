from __future__ import annotations

import argparse
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .action_recheck import _untrusted_void_cids_if_logged, query_host_sessions_for_eval
from .baseline_integrity import (
    BaselineAnchorStore,
    evaluate_issue_baseline_integrity,
)
from .body_hash import (
    issue_body_matches_hash,
    issue_body_matches_sha256,
    issue_body_sha256,
)
from .engine import (
    FoldedIssue,
    _host_contradictions_for_issue,
    _host_running_briefs_for_issue,
    fold_issue,
    is_mainline_unit,
    is_unit_done,
    issue_lifecycle,
)
from .forge import is_owned_loop_issue, readonly_forge_guard
from .paths import active_loop_home, encode_repo_path, encode_unit_dir_segment
from .pr_hydration import hydrate_issue_prs
from .receipt_intent import ReceiptIntentStore, TrustedInflightInfo, evaluate_trusted_inflight
from .write_log import (
    WriteLogStore,
    analyze_issue_write_log,
    canonicalize_issue_ref,
    find_verified_duplicate_cids,
    resolve_write_log_store,
)
from .write_ops import CommitStageError, _resolve_fallback_dir

__all__ = [
    "ReconcileReport",
    "cmd_reconcile",
    "commit_pending_duplicates",
    "evaluate_issue_worktrees",
    "is_real_git_worktree",
    "reconcile_issue",
]


def is_real_git_worktree(path: Path) -> bool:
    """Return True ONLY when `path` is an existing directory containing a real `.git` file or directory."""
    try:
        if stat.S_ISDIR(path.stat().st_mode):
            (path / ".git").stat()
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    return False


def _resolve_brief_path(raw: str, *, base_home: Path) -> Path:
    text = raw.strip()
    if text == "~/.xxn-loop" or text.startswith("~/.xxn-loop/") or text.startswith("~/.xxn-loop\\"):
        rel = text[len("~/.xxn-loop") :].lstrip("/\\")
        return base_home / rel if rel else base_home
    return Path(os.path.expanduser(text))


def _extract_workdir_paths(raw_workdir: Any, *, base_home: Path) -> list[Path]:
    paths: list[Path] = []
    if isinstance(raw_workdir, str) and raw_workdir.strip():
        paths.append(_resolve_brief_path(raw_workdir, base_home=base_home))
    elif isinstance(raw_workdir, Mapping):
        for val in raw_workdir.values():
            if isinstance(val, str) and val.strip():
                paths.append(_resolve_brief_path(val, base_home=base_home))
    elif isinstance(raw_workdir, Sequence) and not isinstance(raw_workdir, (bytes, bytearray)):
        for val in raw_workdir:
            if isinstance(val, str) and val.strip():
                paths.append(_resolve_brief_path(val, base_home=base_home))
    return paths


def _attempt_worktree_should_be_cleaned(
    folded: FoldedIssue, unit_id: str, att_num: int, *, require_all_cleaned: bool
) -> tuple[bool, str]:
    """Protect handover transition (stopped latest attempt of unfinished unit) while flagging stale worktrees."""
    if require_all_cleaned:
        return True, f"收尾打 loop:已结束前所有单元 worktree 必须清理（残留 {unit_id}#{att_num}）"
    lifecycle = issue_lifecycle(folded)
    if lifecycle == "已结束":
        return True, f"需求已结束，单元 {unit_id}#{att_num} 临时 worktree 未清理"
    attempts_map = folded.unit_attempts.get(unit_id) or {}
    att = attempts_map.get(att_num)
    if att is None:
        return True, f"未知或已失效单元尝试 {unit_id}#{att_num} 存在残留 worktree"
    if att.first_idx <= folded.cutoff_for(unit_id):
        return True, f"单元 {unit_id}#{att_num} 已被 redo 作废，残留 worktree 未清理"
    if any(other_n > att_num for other_n in attempts_map):
        return True, f"单元 {unit_id} 已开启更新尝试，旧尝试 #{att_num} 残留 worktree 未清理"
    if is_unit_done(folded, unit_id):
        return True, f"单元 {unit_id} 已完成，尝试 #{att_num} 残留 worktree 未清理"
    if lifecycle in {"收尾中", "复盘中"} and unit_id != "6":
        return True, f"需求已进入{lifecycle}，单元 {unit_id}#{att_num} 残留 worktree 未清理"
    return False, ""


def _iter_git_worktree_dirs_under(root_dir: Path) -> tuple[list[Path], list[str]]:
    """Recursively find real `.git` worktree roots at arbitrary depth, pruning at `.git` repos and reporting walk errors."""
    found: list[Path] = []
    errors: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        errors.append(f"{exc.filename or root_dir}: {exc.strerror or exc}")

    try:
        if is_real_git_worktree(root_dir):
            return [root_dir], []
        if not root_dir.is_dir():
            return [], []
    except OSError as exc:
        _on_walk_error(exc)
        return found, errors

    for cur_str, dirnames, _ in os.walk(root_dir, topdown=True, followlinks=False, onerror=_on_walk_error):
        cur_path = Path(cur_str)
        try:
            if cur_path != root_dir and is_real_git_worktree(cur_path):
                found.append(cur_path)
                dirnames.clear()
                continue
        except OSError as exc:
            _on_walk_error(exc)
            dirnames.clear()
            continue
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
    return found, errors


def evaluate_issue_worktrees(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    loop_home: Path | None = None,
    require_all_cleaned: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Pure read-only Check #5: detect leftover real `.git` worktrees across brief.workdir and `<loop_home>/work/`."""
    mismatches: list[dict[str, Any]] = []
    checked_paths: set[str] = set()
    base_home = Path(loop_home) if loop_home is not None else Path(active_loop_home())
    allowed_active_paths: set[str] = set()
    candidates: list[tuple[str, int, Path, str]] = []

    for unit_id, attempts_map in sorted(folded.unit_attempts.items()):
        for att_num, att in sorted(attempts_map.items()):
            if att.brief is None:
                continue
            must_clean, reason = _attempt_worktree_should_be_cleaned(
                folded, unit_id, att_num, require_all_cleaned=require_all_cleaned
            )
            for raw_p in _extract_workdir_paths(att.brief.get("workdir"), base_home=base_home):
                wt_dirs, walk_errors = _iter_git_worktree_dirs_under(raw_p)
                for wt_dir in wt_dirs:
                    norm = os.path.normcase(os.path.realpath(str(wt_dir)))
                    if not must_clean:
                        allowed_active_paths.add(norm)
                    else:
                        candidates.append((unit_id, att_num, wt_dir, reason))
                for err in walk_errors:
                    mismatches.append(
                        {
                            "category": "worktrees",
                            "target": f"brief:{unit_id}#{att_num}",
                            "path": str(raw_p),
                            "reason": f"扫描 worktree 目录失败（fail-closed）：{err}",
                        }
                    )

    for unit_id, att_num, wt_dir, reason in candidates:
        norm = os.path.normcase(os.path.realpath(str(wt_dir)))
        if norm in allowed_active_paths or norm in checked_paths:
            continue
        checked_paths.add(norm)
        mismatches.append(
            {"category": "worktrees", "target": f"brief:{unit_id}#{att_num}", "path": str(wt_dir), "reason": f"{reason}（路径：{wt_dir}）"}
        )

    issue_work_dir = base_home / "work" / f"{encode_repo_path(str(issue.get('repo') or ''))}-{issue.get('number')}"
    encoded_unit_map = {encode_unit_dir_segment(u): u for u in folded.unit_attempts}
    try:
        entries = sorted(issue_work_dir.iterdir(), key=lambda p: p.name)
    except (FileNotFoundError, NotADirectoryError):
        entries = []
    except OSError as exc:
        entries = []
        mismatches.append(
            {
                "category": "worktrees",
                "target": f"worktree:{issue_work_dir.name}",
                "path": str(issue_work_dir),
                "reason": f"扫描需求 worktree 根目录失败（fail-closed）：{exc}",
            }
        )
    if entries:
        for entry in entries:
            dir_name = entry.name
            if "#" in dir_name:
                u_raw, a_part = dir_name.rsplit("#", 1)
                att_int = int(a_part) if a_part.isdigit() else None
                u_part = encoded_unit_map.get(u_raw, u_raw)
            else:
                u_part, att_int = encoded_unit_map.get(dir_name, dir_name), None
            if att_int is not None and u_part in folded.unit_attempts and att_int in folded.unit_attempts[u_part]:
                must_clean, reason = _attempt_worktree_should_be_cleaned(
                    folded, u_part, att_int, require_all_cleaned=require_all_cleaned
                )
            else:
                must_clean, reason = True, f"存在孤立或未登记的临时 worktree 目录 {dir_name}"
            wt_dirs, walk_errors = _iter_git_worktree_dirs_under(entry)
            for err in walk_errors:
                mismatches.append(
                    {
                        "category": "worktrees",
                        "target": f"worktree:{dir_name}",
                        "path": str(entry),
                        "reason": f"扫描 worktree 目录失败（fail-closed）：{err}",
                    }
                )
            if not must_clean:
                for wt_dir in wt_dirs:
                    allowed_active_paths.add(os.path.normcase(os.path.realpath(str(wt_dir))))
                continue
            for wt_dir in wt_dirs:
                norm = os.path.normcase(os.path.realpath(str(wt_dir)))
                if norm in allowed_active_paths or norm in checked_paths:
                    continue
                checked_paths.add(norm)
                mismatches.append(
                    {"category": "worktrees", "target": f"worktree:{dir_name}", "path": str(wt_dir), "reason": f"{reason}（路径：{wt_dir}）"}
                )

    return ("fail" if mismatches else "pass"), mismatches


@dataclass(frozen=True)
class ReconcileReport:
    """Structured result of pure read-only issue reconciliation."""

    issue: str
    ok: bool
    snapshot_max_comment_id: int
    mismatches: list[dict[str, Any]]
    pending_duplicates: list[dict[str, Any]]
    checks: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "ok": self.ok,
            "snapshot_max_comment_id": self.snapshot_max_comment_id,
            "mismatches": [dict(m) for m in self.mismatches],
            "pending_duplicates": [dict(d) for d in self.pending_duplicates],
            "checks": dict(self.checks),
        }


def reconcile_issue_with_state(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    config: dict[str, Any] | None = None,
    intent_store: ReceiptIntentStore | None = None,
    host_sessions: dict[str, Any] | None = None,
    host_store: Any | None = None,
    check_body: bool = True,
    check_host: bool = False,
    fail_on_host_unavailable: bool = False,
    check_baseline: bool | None = None,
    check_worktrees: bool = True,
    require_all_worktrees_cleaned: bool = False,
    fallback_dir: Path | None = None,
    loop_home: Path | None = None,
    anchor_store: BaselineAnchorStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
    verified_dup_cids: set[int] | None = None,
) -> tuple[ReconcileReport, FoldedIssue, set[int]]:
    """Pure read-only reconciliation returning `(report, folded, exclude_cids)` from a single log read."""
    issue_ref = canonicalize_issue_ref(str(issue.get("ref") or f"{issue['repo']}#{issue['number']}"))
    wl_store = resolve_write_log_store(write_log, forge=forge, fallback_dir=fallback_dir)
    all_entries = list(write_log_entries) if write_log_entries is not None else wl_store.load_all_entries()

    analysis = analyze_issue_write_log(
        issue,
        owner,
        write_log=wl_store,
        fallback_dir=fallback_dir,
        forge=forge,
        logged_entries=all_entries,
    )
    resolved_dups = (
        set(verified_dup_cids)
        if verified_dup_cids is not None
        else find_verified_duplicate_cids(issue, owner, all_entries, voided_ids=analysis.trusted_voided_ids)
    )

    if intent_store is not None:
        inf_info = evaluate_trusted_inflight(
            issue_ref,
            issue,
            owner,
            intent_store,
            wl_store,
            config,
            write_log_entries=all_entries,
            verified_dup_cids=resolved_dups,
        )
    else:
        inf_info = TrustedInflightInfo(verified_dup_cids=resolved_dups)

    mismatches: list[dict[str, Any]] = []
    write_log_failed = False
    seen_bad_cids: set[int] = set()

    for m in analysis.mismatches:
        cid = m.get("comment_id")
        is_int_cid = isinstance(cid, int) and not isinstance(cid, bool)
        if (
            is_int_cid
            and cid in analysis.unlogged_cids
            and cid in inf_info.reconcile_cids
            and cid not in inf_info.tampered_cids
        ):
            continue
        item = dict(m)
        item["category"] = "write_log"
        mismatches.append(item)
        write_log_failed = True
        if is_int_cid:
            seen_bad_cids.add(cid)

    for bad_cid in sorted(inf_info.tampered_cids):
        if bad_cid not in seen_bad_cids:
            mismatches.append(
                {
                    "category": "inflight_tamper",
                    "comment_id": bad_cid,
                    "reason": "在途评论标记或语义内容被篡改",
                }
            )
            write_log_failed = True
            seen_bad_cids.add(bad_cid)

    exclude_cids = inf_info.partial_cids | inf_info.verified_dup_cids | analysis.untrusted_void_cids
    folded = fold_issue(issue, owner, exclude_comment_ids=exclude_cids or None)

    body_check = "skipped"
    if check_body:
        body_check = "pass"
        if folded.design is not None:
            raw_body = str(issue.get("body") or "")
            actual_body_hash = issue_body_sha256(raw_body)[:12]
            matches_design = issue_body_matches_hash(raw_body, folded.design.get("hash"))
            matches_inflight = any(
                issue_body_matches_sha256(raw_body, h) for h in inf_info.inflight_body_hashes
            )
            if not matches_design and not matches_inflight:
                body_check = "fail"
                mismatches.append(
                    {
                        "category": "body_hash",
                        "target": "body",
                        "reason": f"issue 正文摘要（{actual_body_hash}）与最新有效设计记录（{folded.design.get('hash')}）不符",
                    }
                )

    host_check = "skipped"
    if check_host:
        eff_host_sessions = host_sessions
        host_unavail_error = ""
        if eff_host_sessions is None:
            resolved_hstore = host_store if host_store is not None else forge
            if resolved_hstore is not None and hasattr(resolved_hstore, "query_sessions"):
                snap = resolved_hstore.query_sessions()
                if snap.trusted:
                    eff_host_sessions = dict(snap.sessions)
                else:
                    host_unavail_error = str(snap.error or "宿主会话快照不可信或不可用（H6 fail-closed）")
            else:
                host_unavail_error = "未提供可信宿主会话快照（H6 fail-closed）"
        if eff_host_sessions is None:
            host_check = "unavailable"
            if fail_on_host_unavailable:
                mismatches.append(
                    {
                        "category": "host_contradiction",
                        "target": "host",
                        "reason": host_unavail_error or "宿主会话快照不可用（H6 fail-closed）",
                    }
                )
        else:
            host_check = "pass"
            host_running = _host_running_briefs_for_issue(folded, eff_host_sessions)
            running_mainline = [fq for fq, h_u, _ in host_running if is_mainline_unit(h_u)]
            if len(running_mainline) > 1:
                host_check = "fail"
                mismatches.append(
                    {
                        "category": "host_contradiction",
                        "target": "host",
                        "reason": f"宿主同时运行多条主线会话：{running_mainline}",
                    }
                )
            for c_u, c_a, c_msg in _host_contradictions_for_issue(folded, eff_host_sessions):
                host_check = "fail"
                mismatches.append(
                    {
                        "category": "host_contradiction",
                        "target": f"brief:{c_u}#{c_a}",
                        "reason": c_msg,
                    }
                )

    resolved_fb = _resolve_fallback_dir(wl_store, forge=forge, fallback_dir=fallback_dir)
    baseline_check = "skipped"
    run_baseline = (forge is not None) if check_baseline is None else bool(check_baseline)
    if run_baseline:
        baseline_check, bl_mismatches = evaluate_issue_baseline_integrity(
            issue,
            folded,
            forge=forge,
            fallback_dir=resolved_fb,
            anchor_store=anchor_store,
        )
        mismatches.extend(bl_mismatches)

    worktrees_check = "skipped"
    if check_worktrees:
        worktrees_check, wt_mismatches = evaluate_issue_worktrees(
            issue,
            folded,
            loop_home=loop_home,
            require_all_cleaned=require_all_worktrees_cleaned,
        )
        mismatches.extend(wt_mismatches)

    snapshot_max_comment_id = max(
        (
            int(c["id"])
            for c in issue.get("comments", [])
            if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
        ),
        default=0,
    )
    checks: dict[str, str] = {
        "write_log": "fail" if write_log_failed else "pass",
        "body_hash": body_check,
        "host_contradiction": host_check,
        "baseline_commits": baseline_check,
        "worktrees": worktrees_check,
    }
    report = ReconcileReport(
        issue=issue_ref,
        ok=not mismatches,
        snapshot_max_comment_id=snapshot_max_comment_id,
        mismatches=mismatches,
        pending_duplicates=analysis.pending_duplicates,
        checks=checks,
    )
    return report, folded, exclude_cids


def reconcile_issue(
    issue: dict[str, Any],
    owner: str,
    *,
    write_log: WriteLogStore | None = None,
    forge: Any | None = None,
    config: dict[str, Any] | None = None,
    intent_store: ReceiptIntentStore | None = None,
    host_sessions: dict[str, Any] | None = None,
    host_store: Any | None = None,
    check_body: bool = True,
    check_host: bool = False,
    fail_on_host_unavailable: bool = False,
    check_baseline: bool | None = None,
    check_worktrees: bool = True,
    require_all_worktrees_cleaned: bool = False,
    fallback_dir: Path | None = None,
    loop_home: Path | None = None,
    anchor_store: BaselineAnchorStore | None = None,
    write_log_entries: list[dict[str, Any]] | None = None,
) -> ReconcileReport:
    """Pure read-only reconciliation for a single issue (NEVER writes to disk or Git)."""
    report, _, _ = reconcile_issue_with_state(
        issue,
        owner,
        write_log=write_log,
        forge=forge,
        config=config,
        intent_store=intent_store,
        host_sessions=host_sessions,
        host_store=host_store,
        check_body=check_body,
        check_host=check_host,
        fail_on_host_unavailable=fail_on_host_unavailable,
        check_baseline=check_baseline,
        check_worktrees=check_worktrees,
        require_all_worktrees_cleaned=require_all_worktrees_cleaned,
        fallback_dir=fallback_dir,
        loop_home=loop_home,
        anchor_store=anchor_store,
        write_log_entries=write_log_entries,
    )
    return report


def commit_pending_duplicates(
    wl_store: WriteLogStore,
    pending_duplicates: Sequence[dict[str, Any]],
    *,
    issue_ref: str = "",
) -> list[int]:
    """Idempotently persist verified `pending_duplicates` under `wl_store.write_session()`.

    Callers MUST hold the outer per-issue lock (`issue_lock`) and have verified `report.ok`
    before calling. Lock ordering is strictly `issue_lock` -> `write_session`.
    """
    if not pending_duplicates:
        return []
    issue_ref = canonicalize_issue_ref(issue_ref)
    committed: list[int] = []
    pending_cids = [
        int(e["comment_id"])
        for e in pending_duplicates
        if isinstance(e, dict) and isinstance(e.get("comment_id"), int) and not isinstance(e.get("comment_id"), bool)
    ]
    current_issue = issue_ref
    current_cid: int | None = pending_cids[0] if pending_cids else None
    try:
        with wl_store.write_session():
            existing_by_issue: dict[str, dict[int, dict[str, Any]]] = {}
            for entry in pending_duplicates:
                if not isinstance(entry, dict):
                    continue
                target_issue = canonicalize_issue_ref(str(entry.get("issue") or issue_ref))
                cid = entry.get("comment_id")
                if not target_issue or not isinstance(cid, int) or isinstance(cid, bool):
                    continue
                current_issue = target_issue
                current_cid = cid
                issue_entries = existing_by_issue.get(target_issue)
                if issue_entries is None:
                    issue_entries = wl_store.load_issue_entries(target_issue)
                    existing_by_issue[target_issue] = issue_entries
                existing = issue_entries.get(cid)
                if (
                    existing is not None
                    and existing.get("duplicate_delivery") is True
                    and existing.get("digest") == entry.get("digest")
                    and existing.get("primary_comment_id") == entry.get("primary_comment_id")
                ):
                    continue
                saved = wl_store.append_entry({**entry, "issue": target_issue})
                issue_entries[cid] = saved
                committed.append(cid)
    except OSError as exc:
        ref_label = current_issue or issue_ref or "unknown"
        cid_label = f" 评论 #{current_cid}" if current_cid is not None else ""
        landed_ids = [current_cid] if current_cid is not None else list(pending_cids)
        recovery = f"修复磁盘或权限后由搭档或调度执行 `loop sync --issue {ref_label}` 补记重复投递写入日志"
        raise CommitStageError(
            f"阶段 B 补记重复投递写入日志失败（{ref_label}{cid_label}）：{exc}。补救路径：{recovery}",
            exit_code=4,
            stage="B",
            issue_ref=ref_label,
            landed_comment_ids=landed_ids,
            recovery=recovery,
            details={
                "pending_duplicate_comment_id": current_cid,
                "committed_duplicate_ids": list(committed),
            },
            cause=exc,
        ) from exc
    return committed


def cmd_reconcile(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
) -> int:
    """Pure read-only diagnostic CLI `loop reconcile [--issue <repo>#<number>]` (zero disk/Git writes)."""
    owner = config["owner"]
    wl_store = resolve_write_log_store(write_log, forge=forge)
    wl_store.verify_writable()
    intent_store = ReceiptIntentStore(fallback_dir=_resolve_fallback_dir(wl_store, forge=forge))
    hstore = host_store if host_store is not None else forge
    if hstore is not forge and hasattr(hstore, "refresh"):
        hstore.refresh()
    host_sessions = query_host_sessions_for_eval(hstore)

    with readonly_forge_guard(forge):
        explicit_issue = getattr(args, "issue", None)
        if explicit_issue:
            iss = forge.get_issue(explicit_issue)
            if not is_owned_loop_issue(iss, owner):
                reason = f"需求 {explicit_issue} 缺少 loop 标签或负责人非 {owner!r}，无法执行对账"
                print(
                    json.dumps(
                        {"ok": False, "issues": [], "error": reason, "skipped_issue": explicit_issue},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 1
            targets = [iss]
        else:
            targets = list(forge.list_loop_issues(config.get("repos", []), owner))

        wl_entries = wl_store.load_all_entries()
        reports = []
        for iss in targets:
            dup_cids = find_verified_duplicate_cids(iss, owner, wl_entries)
            untrusted_voids = _untrusted_void_cids_if_logged(iss, owner, wl_entries)
            hydrated = hydrate_issue_prs(
                forge, iss, owner, write_log=wl_store, verified_dup_cids=dup_cids, untrusted_void_cids=untrusted_voids
            )
            reports.append(
                reconcile_issue(
                    hydrated,
                    owner,
                    write_log=wl_store,
                    forge=forge,
                    config=config,
                    intent_store=intent_store,
                    host_sessions=host_sessions,
                    host_store=hstore,
                    check_body=True,
                    check_host=True,
                    fail_on_host_unavailable=True,
                    check_baseline=True,
                    check_worktrees=True,
                    write_log_entries=wl_entries,
                )
            )

    all_ok = all(r.ok for r in reports)
    print(
        json.dumps(
            {"ok": all_ok, "issues": [r.to_dict() for r in reports]},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if all_ok else 1
