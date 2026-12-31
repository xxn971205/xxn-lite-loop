"""`loop claim` CLI command: new claim, multi-repo `--join`, `--resume-claim`, and `--release` (D1/D4)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .follow_session import require_current_follow
from .claim_auth import normalize_claim_arg
from .claim_marker import MARKER_FILENAME, WorktreeInspection, inspect_linked_worktree
from .claim_store import (
    build_claim_index_payload,
    build_claim_marker_payload,
    claim_index_path,
    compute_claim_high_water_seq,
    find_claim_indices_for_brief,
    format_eperm_guidance,
    is_claim_logged_in_entries,
    is_permission_oserror,
    load_claim_index,
    parse_local_claim_key,
    probe_claim_stage_a_writable,
    release_claim_local,
    write_claim_index,
    write_claim_marker,
)
from .commit_errors import CommitStageError, raise_stage_b_write_log_error
from .design_validate import ValidationError
from .forge import (
    ForgeAuthorMismatchError,
    ForgeError,
    ForgeNetworkError,
    now_iso,
    parse_fq_key,
)
from .forge_remote import parse_git_remote_url
from .paths import is_merge_unit, unit_to_session_role
from .pr_hydration import resolve_expected_base_branch, resolve_target_repo
from .redact_vocab import outbound_guard
from .remote_path_guard import assert_no_remote_local_path_leaks
from .schema import render_record_comment, validate_record
from .session_context import classify_path_context, resolve_management_caller_ctx, resolve_session_context
from .write_log import WriteLogStore, canonicalize_issue_ref, load_write_log_entries
from .write_ops import (
    _append_write_log,
    _issue_lock_for,
    _resolve_fallback_dir,
    _resolve_write_log,
    hydrate_and_fold_issue,
    raise_stage_b_author_mismatch_error,
    require_issue_has_intake,
    require_issue_owner,
    require_issue_not_takeover_pending,
)

__all__ = [
    "cmd_claim",
    "probe_worktree_git_origin_and_baseline",
]

_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
GitRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


def _default_git_runner(cmd: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30.0,
    )


def _is_standard_remote_url(raw_url: str) -> bool:
    text = raw_url.strip()
    if "://" in text:
        scheme = text.split("://", 1)[0].lower()
        return scheme in {"http", "https", "ssh"}
    if text.startswith(("/", ".", "~")) or (len(text) >= 2 and text[1] == ":" and text[0].isalpha()):
        return False
    return ":" in text and not text.startswith("file:")


def _norm_repo(repo: str, *, case_insensitive: bool) -> str:
    cleaned = repo.strip().strip("/")
    return cleaned.lower() if case_insensitive else cleaned


def _collect_participating_repos(
    issue: Mapping[str, Any], folded: Any, brief_rec: Mapping[str, Any], ua: Any = None
) -> set[str]:
    repos: set[str] = {str(issue.get("repo") or folded.ref.rsplit("#", 1)[0])}
    if ua is not None and hasattr(folded, "plan_effective_at"):
        plan = folded.plan_effective_at(ua.first_idx) or {}
    else:
        plan = getattr(folded, "plan", None) or {}
    intake = getattr(folded, "intake", None) or {}
    for container in (
        brief_rec.get("repos"),
        brief_rec.get("workdir"),
        plan.get("repos") if isinstance(plan, Mapping) else None,
        intake.get("repos") if isinstance(intake, Mapping) else None,
        issue.get("repos"),
    ):
        if isinstance(container, (list, dict)):
            repos.update(str(r).strip() for r in container if isinstance(r, str) and str(r).strip())
    if isinstance(plan, Mapping):
        for stage in plan.get("stages") or ():
            if isinstance(stage, Mapping) and isinstance(stage.get("repo"), str) and stage["repo"].strip():
                repos.add(stage["repo"].strip())
    return repos


def _read_origin_remote_urls(worktree_root: Path, runner: GitRunner) -> tuple[str, str]:
    """Read raw configured `remote.origin.url` & `remote.origin.pushurl` (preserving URLs before `insteadOf` rewrites)."""
    try:
        cfg_fetch = runner(["git", "config", "--get", "remote.origin.url"], worktree_root)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError(f"读取 worktree origin remote 失败（{worktree_root}）：{exc}") from exc
    fetch_url = cfg_fetch.stdout.strip().splitlines()[0].strip() if cfg_fetch.returncode == 0 and cfg_fetch.stdout.strip() else ""
    if not fetch_url:
        try:
            fetch_proc = runner(["git", "remote", "get-url", "origin"], worktree_root)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValidationError(f"读取 worktree origin remote 失败（{worktree_root}）：{exc}") from exc
        if fetch_proc.returncode == 0 and fetch_proc.stdout.strip():
            fetch_url = fetch_proc.stdout.strip().splitlines()[0].strip()
    if not fetch_url:
        raise ValidationError(f"当前 worktree（{worktree_root}）缺少 origin 远端配置，无法核验仓库归属")

    try:
        cfg_push = runner(["git", "config", "--get", "remote.origin.pushurl"], worktree_root)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError(f"读取 worktree origin push URL 失败（{worktree_root}）：{exc}") from exc
    push_url = (
        cfg_push.stdout.strip().splitlines()[0].strip()
        if cfg_push.returncode == 0 and cfg_push.stdout.strip()
        else fetch_url
    )
    return fetch_url, push_url


def probe_worktree_git_origin_and_baseline(
    worktree_root: Path,
    *,
    expected_repo: str,
    baseline_branch: str | None = None,
    require_baseline: bool = False,
    case_insensitive: bool = False,
    git_runner: GitRunner | None = None,
) -> dict[str, Any]:
    """Verify origin fetch/push URL repo identity (GitHub & GitLab subgroup/port) and remote baseline ancestor."""
    runner = git_runner or _default_git_runner
    fetch_url, push_url = _read_origin_remote_urls(worktree_root, runner)

    detected_fetch_repo: str | None = None
    detected_push_repo: str | None = None
    if _is_standard_remote_url(fetch_url):
        parsed_fetch = parse_git_remote_url(fetch_url, require_repo=True)
        if parsed_fetch is None or not parsed_fetch.repo:
            raise ValidationError(f"无法从 origin fetch URL 解析仓库路径：{fetch_url!r}")
        detected_fetch_repo = parsed_fetch.repo
        if _norm_repo(detected_fetch_repo, case_insensitive=case_insensitive) != _norm_repo(
            expected_repo, case_insensitive=case_insensitive
        ):
            raise ValidationError(
                f"当前 worktree origin fetch 仓库为 {detected_fetch_repo!r}，与认领目标仓 {expected_repo!r} 不符（I5）"
            )
    if _is_standard_remote_url(push_url):
        parsed_push = parse_git_remote_url(push_url, require_repo=True)
        if parsed_push is None or not parsed_push.repo:
            raise ValidationError(f"无法从 origin push URL 解析仓库路径：{push_url!r}")
        detected_push_repo = parsed_push.repo
        if _norm_repo(detected_push_repo, case_insensitive=case_insensitive) != _norm_repo(
            expected_repo, case_insensitive=case_insensitive
        ):
            raise ValidationError(
                f"当前 worktree origin push 仓库为 {detected_push_repo!r}，与认领目标仓 {expected_repo!r} 不符（I5）"
            )
    elif not _is_standard_remote_url(fetch_url):
        if os.path.realpath(fetch_url) != os.path.realpath(push_url) and fetch_url != push_url:
            raise ValidationError(
                f"当前 worktree origin fetch ({fetch_url!r}) 与 push ({push_url!r}) 不一致，拒绝认领（I5）"
            )
        cfg_repo_proc = runner(["git", "config", "--get", "xxn-loop.repo"], worktree_root)
        if cfg_repo_proc.returncode == 0 and cfg_repo_proc.stdout.strip():
            cfg_repo = cfg_repo_proc.stdout.strip().splitlines()[0].strip()
            detected_fetch_repo = cfg_repo
            if _norm_repo(cfg_repo, case_insensitive=case_insensitive) != _norm_repo(
                expected_repo, case_insensitive=case_insensitive
            ):
                raise ValidationError(
                    f"当前 worktree 配置仓库为 {cfg_repo!r}，与认领目标仓 {expected_repo!r} 不符（I5）"
                )

    remote_baseline_sha: str | None = None
    if require_baseline:
        if not baseline_branch or not baseline_branch.strip():
            raise ValidationError("无法推导需求基线分支，拒绝认领交付/修复 worktree")
        ref_spec = f"refs/heads/{baseline_branch}"
        try:
            ls_proc = runner(["git", "ls-remote", "--exit-code", "--heads", "origin", ref_spec], worktree_root)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ForgeNetworkError(f"remote_query_failed: 无法核验 origin {ref_spec}：{exc}") from exc
        if ls_proc.returncode == 2:
            raise ValidationError(f"remote_missing: 远端 origin 不存在需求基线分支 {baseline_branch!r}，请确认调度已创建基线")
        if ls_proc.returncode != 0:
            error = (ls_proc.stderr or ls_proc.stdout or "").strip()
            message = f"remote_query_failed: git ls-remote origin {ref_spec} 失败（rc={ls_proc.returncode}）：{error}"
            if re.search(r"rate limit|too many requests|\b429\b", error, re.IGNORECASE):
                raise ForgeNetworkError(message)
            if re.search(r"authentication failed|permission denied|access denied|repository .*not found|"
                         r"could not read username|\b(401|403)\b|does not appear to be a git repository",
                         error, re.IGNORECASE):
                raise ValidationError(message)
            raise ForgeNetworkError(message)
        parts = ls_proc.stdout.split()
        if len(parts) != 2 or parts[1] != ref_spec or not _SHA_RE.fullmatch(parts[0]):
            raise ForgeNetworkError(f"remote_query_failed: git ls-remote 未返回 {ref_spec} 的有效提交号")
        remote_baseline_sha = parts[0]

        try:
            anc_proc = runner(["git", "merge-base", "--is-ancestor", remote_baseline_sha, "HEAD"], worktree_root)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValidationError(f"检查远端基线是否为 HEAD 祖先失败：{exc}") from exc
        if anc_proc.returncode != 0:
            q_bl = shlex.quote(baseline_branch)
            raise ValidationError(
                f"local_stale: 当前 worktree 的 HEAD 未包含远端基线 {baseline_branch} 最新提交（{remote_baseline_sha[:12]}），"
                f"禁止基于可能过期的本地引用认领（D1.5）。请先执行：\n"
                f"  git fetch origin {q_bl} && git checkout --detach FETCH_HEAD\n"
                f"（若已有本地提交需保留，请执行：git fetch origin {q_bl} && git rebase FETCH_HEAD）"
            )

    return {
        "fetch_url": fetch_url,
        "push_url": push_url,
        "detected_repo": detected_fetch_repo or detected_push_repo or expected_repo,
        "remote_baseline_sha": remote_baseline_sha,
    }


def _emit_claim_output(payload: Mapping[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(dict(payload), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(dict(payload), ensure_ascii=False))


def _resolve_issue_and_brief_key_from_args(
    args: argparse.Namespace,
    insp: WorktreeInspection,
) -> tuple[str, str | None, str | None]:
    """Return `(issue_ref, local_brief_key_or_None, local_claim_id_or_None)`."""
    raw_brief = getattr(args, "brief", None)
    raw_resume = getattr(args, "resume_claim", None)
    raw_claim = getattr(args, "claim", None)

    issue_ref: str | None = None
    local_brief: str | None = None
    local_claim: str | None = None

    if raw_brief:
        try:
            b_issue, b_local = parse_fq_key(raw_brief)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if not b_local.startswith("brief:"):
            raise ValidationError(f"--brief 必须指向 brief:<单元>#<尝试>，收到 {raw_brief!r}")
        issue_ref = b_issue
        local_brief = b_local

    for raw_cid in (raw_resume, raw_claim):
        if raw_cid:
            c_issue, c_local = normalize_claim_arg(raw_cid, issue_ref=issue_ref)
            if c_issue:
                issue_ref = c_issue
            local_claim = c_local

    if insp.state == "claimed_worktree" and insp.marker is not None:
        m = insp.marker
        if issue_ref is None:
            issue_ref = m.issue_ref
        elif canonicalize_issue_ref(issue_ref).lower() != canonicalize_issue_ref(m.issue_ref).lower():
            raise ValidationError(
                f"当前 worktree 已认领需求 {m.issue_ref}，与参数指定的目标需求 {issue_ref} 冲突（I5）"
            )
        m_local_brief = m.brief_key.split(":", 1)[1] if ":brief:" in m.brief_key else m.brief_key
        if local_brief is None:
            local_brief = m_local_brief
        elif local_brief != m_local_brief:
            raise ValidationError(
                f"当前 worktree 已认领简报 {m_local_brief}，不能在此目录操作其他简报 {local_brief}（I5）"
            )
        _, m_local_claim = normalize_claim_arg(m.claim_id, issue_ref=m.issue_ref)
        if local_claim is None:
            local_claim = m_local_claim

    if local_brief is None and local_claim is not None:
        ck = parse_local_claim_key(local_claim)
        if ck is not None:
            local_brief = f"brief:{ck[0]}#{ck[1]}"

    if not issue_ref:
        raise ValidationError("无法确定目标需求：请传 --brief <仓#号>:brief:<单元>#<尝试> 或带全限定前缀的认领 ID")
    return issue_ref, local_brief, local_claim


def _acquire_issue_lock_with_eperm(
    issue_ref: str,
    *,
    write_log: WriteLogStore,
    forge: Any,
):
    try:
        return _issue_lock_for(issue_ref, write_log=write_log, forge=forge)
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance("<loop_home>/locks", "获取需求锁", exc)) from exc
        raise


def _handle_release(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    cwd: str,
    ctx: Any,
    insp: WorktreeInspection,
    wl_store: WriteLogStore,
    as_json: bool,
) -> int:
    if ctx.kind in {"unclaimed_outside", "registered_main_checkout"}:
        mgmt_wctx, _ = resolve_management_caller_ctx(
            cwd,
            config=config,
            command="claim",
            release=True,
            action_label="loop claim --release",
            error_cls=ValidationError,
        )
        if mgmt_wctx.role not in {"搭档", "调度"}:
            raise ValidationError(f"{mgmt_wctx.role}目录禁止执行 loop claim --release（I5）")
    elif ctx.kind == "legacy_role":
        if ctx.role not in {"搭档", "调度"}:
            raise ValidationError(f"{ctx.role}目录禁止执行 loop claim --release（I5）")
    elif ctx.kind != "claimed_worktree":
        raise ValidationError(
            f"当前目录状态（{ctx.kind}）禁止执行 loop claim --release，仅搭档、调度、已登记主检出或已停止的对应 worktree 允许（I5）"
        )

    issue_ref, local_brief, local_claim = _resolve_issue_and_brief_key_from_args(args, insp)
    if not local_brief:
        raise ValidationError("loop claim --release 需要 --brief 或 --claim，或在已认领的 worktree 目录中执行")

    probe_claim_stage_a_writable(
        issue_ref=issue_ref,
        mode="worktree" if insp.state == "claimed_worktree" else "light",
        git_dir=Path(insp.git_dir) if insp.git_dir else None,
        write_log=wl_store,
        forge=forge,
        check_write_log=False,
    )

    try:
        lock_cm = _acquire_issue_lock_with_eperm(issue_ref, write_log=wl_store, forge=forge)
        with lock_cm:
            forge.refresh()
            owner = require_issue_owner(config, issue_ref, forge)
            all_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
            raw_issue = forge.get_issue(issue_ref)
            _, folded = hydrate_and_fold_issue(
                forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries
            )
            brief_rec = folded.by_key.get(local_brief)
            if brief_rec is None or brief_rec.get("kind") != "brief":
                raise ValidationError(f"在 {issue_ref} 中找不到简报 {local_brief}")
            if f"stopped:{local_brief}" not in folded.by_key:
                raise ValidationError(f"简报 {issue_ref}:{local_brief} 尚未记 stopped，禁止释放认领（D4）")

            fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
            targets: list[tuple[Path, dict[str, Any], Path | None]] = []
            if local_claim is not None:
                idx_p = claim_index_path(issue_ref, local_claim, fallback_dir=fb_dir, write_log=wl_store, forge=forge)
                existing_idx = load_claim_index(
                    issue_ref, local_claim, fallback_dir=fb_dir, write_log=wl_store, forge=forge
                )
                if existing_idx is None:
                    c_rec = folded.by_key.get(local_claim)
                    ck = parse_local_claim_key(local_claim, issue_ref)
                    if c_rec is None and insp.marker is None:
                        raise ValidationError(f"未找到认领 {local_claim} 的本机索引或平台记录")
                    u_id = str((c_rec or {}).get("stage") or (ck[0] if ck else ""))
                    att_n = int((c_rec or {}).get("attempt") or (ck[1] if ck else 1))
                    seq_n = int((c_rec or {}).get("seq") or (ck[2] if ck else 1))
                    existing_idx = build_claim_index_payload(
                        issue_ref=issue_ref,
                        local_claim_id=local_claim,
                        local_brief_key=local_brief,
                        brief=brief_rec,
                        unit_id=u_id,
                        attempt=att_n,
                        seq=seq_n,
                        role=str((c_rec or {}).get("by") or (insp.marker.role if insp.marker else unit_to_session_role(u_id))),
                        repo=str((c_rec or {}).get("repo") or (insp.marker.repo if insp.marker else raw_issue["repo"])),
                        mode=str((c_rec or {}).get("mode") or ("worktree" if insp.marker else "light")),
                        comment_id=folded.comment_id_by_key.get(local_claim),
                        parent_claim=(c_rec or {}).get("parent_claim") or (insp.marker.parent_claim if insp.marker else None),
                        worktree_root=insp.worktree_root,
                        git_dir=insp.git_dir,
                        main_checkout=insp.main_checkout,
                        marker_path=insp.marker_path,
                        cwd=cwd,
                    )
                marker_p: Path | None = None
                if insp.marker_path and insp.marker is not None:
                    _, insp_m_local = normalize_claim_arg(insp.marker.claim_id, issue_ref=insp.marker.issue_ref)
                    if (
                        canonicalize_issue_ref(insp.marker.issue_ref).lower()
                        == canonicalize_issue_ref(issue_ref).lower()
                        and insp_m_local == local_claim
                    ):
                        marker_p = Path(insp.marker_path)
                targets.append((idx_p, existing_idx, marker_p))
            else:
                for idx_p, data in find_claim_indices_for_brief(
                    issue_ref, local_brief, fallback_dir=fb_dir, write_log=wl_store, forge=forge
                ):
                    targets.append((idx_p, data, None))
                if not targets:
                    raise ValidationError(f"本机未找到简报 {issue_ref}:{local_brief} 的认领索引或工作区标记")

            released_items: list[dict[str, Any]] = []
            for idx_p, data, marker_p in targets:
                rel_info = release_claim_local(idx_p, data, marker_path=marker_p)
                released_items.append(
                    {
                        "claim_id": data.get("claim_id"),
                        "fq_claim_id": f"{issue_ref}:{data.get('claim_id')}",
                        **rel_info,
                    }
                )
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance("<loop_home>/locks", "获取需求锁", exc)) from exc
        raise

    out = {
        "status": "已释放",
        "issue": issue_ref,
        "brief": f"{issue_ref}:{local_brief}",
        "released": released_items,
    }
    _emit_claim_output(out, as_json=as_json)
    return 0


def _check_follow_source(ctx, issue_ref, local_brief):
    if ctx.role == "跟进" and (ctx.issue_ref != issue_ref or local_brief != f"brief:跟进#{ctx.attempt}"):
        raise ValidationError("跟进目录只能认领或恢复所属需求的本次跟进简报（I5）")


def _handle_resume(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    cwd: str,
    ctx: Any,
    insp: WorktreeInspection,
    wl_store: WriteLogStore,
    as_json: bool,
    git_runner: GitRunner | None = None,
) -> int:
    if ctx.kind == "legacy_role":
        raise ValidationError(f"角色目录（{ctx.role}）不能执行 loop claim --resume-claim（I5）")
    if ctx.kind == "corrupt_claim_marker":
        raise ValidationError(f"当前目录认领标记已损坏（{ctx.error}），请先清理损坏标记后再执行 --resume-claim")

    issue_ref, local_brief, local_claim = _resolve_issue_and_brief_key_from_args(args, insp)
    assert local_claim is not None
    if not local_brief:
        raise ValidationError("无法从 --resume-claim 推导简报键")

    _check_follow_source(ctx, issue_ref, local_brief)
    # Stage A probe before acquiring lock (never touches write-log!)
    probe_claim_stage_a_writable(
        issue_ref=issue_ref,
        mode="worktree" if insp.state in {"unclaimed_linked_worktree", "claimed_worktree"} else "light",
        git_dir=Path(insp.git_dir) if insp.git_dir else None,
        write_log=wl_store,
        forge=forge,
        check_write_log=False,
    )

    try:
        lock_cm = _acquire_issue_lock_with_eperm(issue_ref, write_log=wl_store, forge=forge)
        with lock_cm:
            forge.refresh()
            owner = require_issue_owner(config, issue_ref, forge)
            all_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
            raw_issue = forge.get_issue(issue_ref)
            require_issue_not_takeover_pending(
                raw_issue, owner, issue_ref=issue_ref, write_log=wl_store, forge=forge, write_log_entries=all_entries, action_label="恢复认领"
            )
            issue, folded = hydrate_and_fold_issue(
                forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries
            )
            require_issue_has_intake(issue_ref, folded, action_label="恢复认领")

            ck = parse_local_claim_key(local_claim, issue_ref)
            if ck is None:
                raise ValidationError(f"非法的认领 ID：{local_claim!r}")
            unit_id, attempt, seq = ck
            bkey = f"brief:{unit_id}#{attempt}"
            if bkey != local_brief:
                raise ValidationError(f"--resume-claim ({local_claim}) 与 --brief ({local_brief}) 不一致")

            ua = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
            if ua is None or ua.brief is None:
                raise ValidationError(f"在 {issue_ref} 中未找到简报 {bkey}")
            if ua.stopped is not None or f"stopped:{bkey}" in folded.by_key:
                raise ValidationError(f"简报 {issue_ref}:{bkey} 已记 stopped，禁止恢复认领（I4）")
            if unit_id != "跟进" and (ua.receipt is not None or ua.ruling is not None):
                raise ValidationError(f"简报 {issue_ref}:{bkey} 已交回执/裁决，禁止恢复认领（I5）")

            if unit_id == "跟进":
                require_current_follow(folded, attempt, cwd, args.resume_claim)
            if ua.active_root_claim is None or local_claim not in ua.active_claims:
                raise ValidationError(
                    f"认领 {issue_ref}:{local_claim} 不是当前有效认领（可能已作废或已被新根认领取代），拒绝恢复（I5）"
                )
            claim_rec = ua.active_claims[local_claim]
            cid = folded.comment_id_by_key.get(local_claim, -1)
            if cid < 1 or not is_claim_logged_in_entries(issue, issue_ref, claim_rec, cid, all_entries):
                raise ValidationError(
                    f"本机 write-log.jsonl 缺少与平台评论 #{cid}（{local_claim}）匹配的摘要；"
                    f"根据 D1.3，--resume-claim 只补索引和标记、绝不反补 write-log。"
                    f"请先由搭档执行 `loop void --issue {shlex.quote(issue_ref)} --comment {cid} --reason '认领写入日志中断'` 后重新认领"
                )

            mode = str(claim_rec["mode"])
            repo = str(claim_rec["repo"])
            role = str(claim_rec["by"])
            parent_claim = claim_rec.get("parent_claim")

            fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
            existing_idx = load_claim_index(
                issue_ref, local_claim, fallback_dir=fb_dir, write_log=wl_store, forge=forge
            )
            if isinstance(existing_idx, dict) and existing_idx.get("released_at"):
                raise ValidationError(
                    f"认领 {issue_ref}:{local_claim} 在本机已释放（released_at={existing_idx['released_at']}），禁止恢复（I5）"
                )

            if mode == "worktree":
                if insp.state not in {"unclaimed_linked_worktree", "claimed_worktree"} or not insp.git_dir or not insp.worktree_root:
                    raise ValidationError("worktree 模式认领的 --resume-claim 必须在对应的 Git linked worktree 目录中执行")
                if insp.marker is not None:
                    if canonicalize_issue_ref(insp.marker.issue_ref).lower() != canonicalize_issue_ref(issue_ref).lower():
                        raise ValidationError(
                            f"当前 worktree 已存在其他需求的认领标记 {insp.marker.issue_ref}:{insp.marker.claim_id}，与恢复目标 {issue_ref}:{local_claim} 冲突（I5）"
                        )
                    _, existing_local = normalize_claim_arg(insp.marker.claim_id, issue_ref=issue_ref)
                    if existing_local != local_claim:
                        raise ValidationError(
                            f"当前 worktree 已存在其他认领标记 {insp.marker.claim_id!r}，与恢复目标 {local_claim!r} 冲突（I5）"
                        )
                if isinstance(existing_idx, dict):
                    def _norm_path(p: Any) -> str:
                        if not isinstance(p, str) or not p.strip():
                            return ""
                        return os.path.normcase(os.path.realpath(p))

                    prev_git_dir = _norm_path(existing_idx.get("git_dir"))
                    prev_wt_root = _norm_path(existing_idx.get("worktree_root"))
                    cur_git_dir = _norm_path(insp.git_dir)
                    cur_wt_root = _norm_path(insp.worktree_root)
                    if (prev_git_dir and prev_git_dir != cur_git_dir) or (
                        prev_wt_root and prev_wt_root != cur_wt_root
                    ):
                        prev_loc = existing_idx.get("worktree_root") or existing_idx.get("git_dir")
                        raise ValidationError(
                            f"认领 {issue_ref}:{local_claim} 已绑定到原 worktree（{prev_loc}），"
                            f"禁止在另一个 worktree 中通过 --resume-claim 覆盖本机索引（I5）；"
                            f"如需在新 worktree 接手，请执行 `loop claim --brief {issue_ref}:{bkey}`"
                        )
                probe_worktree_git_origin_and_baseline(
                    Path(insp.worktree_root),
                    expected_repo=repo,
                    baseline_branch=resolve_expected_base_branch(issue) if is_merge_unit(unit_id) else None,
                    require_baseline=is_merge_unit(unit_id),
                    case_insensitive=(os.name == "nt"),
                    git_runner=git_runner,
                )
            elif insp.state in {"unclaimed_linked_worktree", "claimed_worktree"}:
                raise ValidationError("light 模式认领不能在 linked worktree 中打标记，请在主检出/非 worktree 目录恢复")

            idx_path = claim_index_path(issue_ref, local_claim, fallback_dir=fb_dir, write_log=wl_store, forge=forge)
            marker_path_str = str(Path(insp.git_dir) / MARKER_FILENAME) if (mode == "worktree" and insp.git_dir) else None
            idx_payload = build_claim_index_payload(
                issue_ref=issue_ref,
                local_claim_id=local_claim,
                local_brief_key=bkey,
                brief=ua.brief,
                unit_id=unit_id,
                attempt=attempt,
                seq=seq,
                role=role,
                repo=repo,
                mode=mode,
                comment_id=cid,
                parent_claim=parent_claim,
                worktree_root=insp.worktree_root if mode == "worktree" else None,
                git_dir=insp.git_dir if mode == "worktree" else None,
                main_checkout=insp.main_checkout if mode == "worktree" else None,
                marker_path=marker_path_str,
                cwd=cwd,
                claimed_at=str(claim_rec.get("at") or now_iso()),
            )
            fq_claim_id = f"{issue_ref}:{local_claim}"
            try:
                write_claim_index(idx_path, idx_payload)
            except OSError as exc:
                recovery = f"修复目录权限后重试 `loop claim --resume-claim {shlex.quote(fq_claim_id)}`"
                raise CommitStageError(
                    f"阶段 B 恢复写入认领索引失败：{exc}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[cid],
                    recovery=recovery,
                    details={"claim_id": local_claim, "fq_claim_id": fq_claim_id, "step": "claim_index"},
                    cause=exc,
                ) from exc

            if mode == "worktree":
                assert insp.git_dir is not None
                marker_payload = build_claim_marker_payload(
                    issue_ref=issue_ref,
                    local_claim_id=local_claim,
                    local_brief_key=bkey,
                    brief=ua.brief,
                    unit_id=unit_id,
                    attempt=attempt,
                    seq=seq,
                    role=role,
                    repo=repo,
                    parent_claim=parent_claim,
                    claimed_at=str(claim_rec.get("at") or now_iso()),
                )
                try:
                    write_claim_marker(Path(insp.git_dir), marker_payload)
                except OSError as exc:
                    recovery = f"修复 worktree .git 权限后重试 `loop claim --resume-claim {shlex.quote(fq_claim_id)}`"
                    raise CommitStageError(
                        f"阶段 B 恢复写入 worktree 认领标记失败：{exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=[cid],
                        recovery=recovery,
                        details={"claim_id": local_claim, "fq_claim_id": fq_claim_id, "step": "claim_marker"},
                        cause=exc,
                    ) from exc
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance("<loop_home>/locks", "获取需求锁", exc)) from exc
        raise

    out = {
        "status": "已恢复",
        "issue": issue_ref,
        "brief": f"{issue_ref}:{bkey}",
        "claim_id": local_claim,
        "fq_claim_id": f"{issue_ref}:{local_claim}",
        "seq": seq,
        "mode": mode,
        "role": role,
        "repo": repo,
        "parent_claim": parent_claim,
        "index_path": str(idx_path),
        "marker_path": marker_path_str,
    }
    _emit_claim_output(out, as_json=as_json)
    return 0


def cmd_claim(
    args: argparse.Namespace,
    forge: Any,
    config: dict[str, Any],
    *,
    write_log: WriteLogStore | None = None,
    host_store: Any | None = None,
    git_runner: GitRunner | None = None,
) -> int:
    """`loop claim`: claim a unit brief (new root / multi-repo `--join` / `--resume-claim` / `--release`)."""
    del host_store
    cwd = os.getcwd()
    as_json = bool(getattr(args, "json", False))
    release_flag = bool(getattr(args, "release", False))
    resume_arg = getattr(args, "resume_claim", None)
    join_arg = getattr(args, "join", None)
    brief_arg = getattr(args, "brief", None)
    explicit_mode = getattr(args, "mode", None)
    explicit_repo = getattr(args, "repo", None)

    if release_flag and (resume_arg is not None or join_arg is not None):
        raise ValidationError("--release 不能与 --resume-claim 或 --join 同时使用")
    if resume_arg is not None and join_arg is not None:
        raise ValidationError("--resume-claim 不能与 --join 同时使用")
    if not release_flag and resume_arg is None and not brief_arg:
        raise ValidationError("新认领必须通过 --brief <仓#号>:brief:<单元>#<尝试> 指定简报")

    try:
        ctx = resolve_session_context(cwd=cwd, require_cwd_in_session_root=False, require_session_root_in_loop=False)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    insp = inspect_linked_worktree(cwd)
    wl_store = _resolve_write_log(write_log, forge=forge)

    if release_flag:
        return _handle_release(args, forge, config, cwd=cwd, ctx=ctx, insp=insp, wl_store=wl_store, as_json=as_json)

    if resume_arg is not None:
        return _handle_resume(
            args, forge, config, cwd=cwd, ctx=ctx, insp=insp, wl_store=wl_store, as_json=as_json, git_runner=git_runner
        )

    # New claim (root or `--join`)
    if ctx.kind == "legacy_role":
        raise ValidationError(f"不能从角色目录（{ctx.role}）认领单元简报（I5）")
    if ctx.kind == "in_loop_home_invalid_role":
        raise ValidationError(f"当前目录 {cwd!r} 位于 Loop 根目录内但不是合法目录，禁止认领（I5）")
    if ctx.kind == "corrupt_claim_marker" or insp.state == "corrupt_claim_marker":
        raise ValidationError(
            f"当前目录存在损坏的认领标记（{insp.error or ctx.error}），拒绝认领，请先排查或清理损坏标记（I5）"
        )

    assert isinstance(brief_arg, str)
    try:
        issue_ref, local_brief = parse_fq_key(brief_arg)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    _check_follow_source(ctx, issue_ref, local_brief)
    if not local_brief.startswith("brief:"):
        raise ValidationError(f"--brief 必须指向 brief:<单元>#<尝试>，收到 {brief_arg!r}")

    if insp.state == "claimed_worktree" and insp.marker is not None:
        m_issue = insp.marker.issue_ref
        m_local_brief = (
            insp.marker.brief_key.split(":", 1)[1] if ":brief:" in insp.marker.brief_key else insp.marker.brief_key
        )
        if (
            canonicalize_issue_ref(m_issue).lower() != canonicalize_issue_ref(issue_ref).lower()
            or m_local_brief != local_brief
        ):
            raise ValidationError(
                f"当前 worktree 已认领其他简报 {m_issue}:{m_local_brief}，禁止重复认领 {issue_ref}:{local_brief}（I5）"
            )

    in_linked_wt = insp.state in {"unclaimed_linked_worktree", "claimed_worktree"}
    if explicit_mode == "worktree" and not in_linked_wt:
        raise ValidationError("worktree 模式认领只能在 Git linked worktree（<gitdir>/commondir 存在）中执行，主检出不得打标记（D1.4）")
    if explicit_mode == "light" and in_linked_wt:
        raise ValidationError("当前位于 Git linked worktree，不能使用 light 模式跳过 worktree 标记")

    # Determine preliminary mode for Stage-A writability probes before taking lock
    prelim_mode = explicit_mode or ("worktree" if in_linked_wt else "light")
    probe_claim_stage_a_writable(
        issue_ref=issue_ref,
        mode=prelim_mode,
        git_dir=Path(insp.git_dir) if (prelim_mode == "worktree" and insp.git_dir) else None,
        write_log=wl_store,
        forge=forge,
        check_write_log=True,
    )

    try:
        lock_cm = _acquire_issue_lock_with_eperm(issue_ref, write_log=wl_store, forge=forge)
        with lock_cm:
            wl_store.verify_writable()
            forge.refresh()
            owner = require_issue_owner(config, issue_ref, forge)
            all_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=False)
            raw_issue = forge.get_issue(issue_ref)
            require_issue_not_takeover_pending(
                raw_issue,
                owner,
                issue_ref=issue_ref,
                write_log=wl_store,
                forge=forge,
                write_log_entries=all_entries,
                action_label="认领简报",
            )
            issue, folded = hydrate_and_fold_issue(
                forge, raw_issue, owner, write_log=wl_store, write_log_entries=all_entries
            )
            require_issue_has_intake(issue_ref, folded, action_label="认领简报")

            brief_rec = folded.by_key.get(local_brief)
            if brief_rec is None or brief_rec.get("kind") != "brief":
                raise ValidationError(f"在 {issue_ref} 中未找到有效简报 {local_brief}")

            unit_id = str(brief_rec.get("stage") or "")
            attempt = brief_rec.get("attempt")
            if not unit_id or type(attempt) is not int or attempt < 1:
                raise ValidationError(f"简报 {local_brief} 缺少合法 stage/attempt")
            role = str(brief_rec.get("session") or unit_to_session_role(unit_id))

            ua = (folded.unit_attempts.get(unit_id) or {}).get(attempt)
            if ua is None:
                raise ValidationError(f"简报 {local_brief} 未折叠出有效尝试对象")
            if ua.stopped is not None or f"stopped:{local_brief}" in folded.by_key:
                raise ValidationError(f"简报 {issue_ref}:{local_brief} 已记 stopped，禁止再认领（I4/D1）")
            if unit_id != "跟进" and (ua.receipt is not None or ua.ruling is not None):
                raise ValidationError(f"简报 {issue_ref}:{local_brief} 已交回执/裁决，禁止再认领（D1）")

            if unit_id == "跟进":
                require_current_follow(folded, attempt, cwd, acquiring=True)
                if brief_rec.get("follow_mode") == "external":
                    if join_arg or in_linked_wt or explicit_mode == "worktree":
                        raise ValidationError("外部跟进仅支持一个轻量根认领")
                    if ua.active_root_claim:
                        raise ValidationError("外部跟进已认领，原执行者请用 --resume-claim <完整认领号>")

            delivery_unit = is_merge_unit(unit_id)
            if delivery_unit:
                if not in_linked_wt:
                    raise ValidationError(
                        f"交付/修复单元 {unit_id} 只允许在 Git linked worktree（<gitdir>/commondir 存在）中认领，禁止在主检出认领（D1.4）"
                    )
                mode = "worktree"
            else:
                mode = explicit_mode or ("worktree" if in_linked_wt else "light")
                if mode == "worktree" and not in_linked_wt:
                    raise ValidationError("worktree 模式认领只能在 Git linked worktree 中执行（D1.4）")

            # Resolve target repo & parent_claim (D1.4)
            root_repo = resolve_target_repo(folded, unit_id, ua)
            participating_repos = _collect_participating_repos(issue, folded, brief_rec, ua)
            parent_local: str | None = None
            if join_arg is not None:
                _, join_local = normalize_claim_arg(join_arg, issue_ref=issue_ref)
                assert join_local is not None
                active_root = ua.active_root_claim
                if active_root is None or active_root.get("key") != join_local:
                    raise ValidationError(
                        f"--join 目标 {join_arg!r} 不是简报 {local_brief} 的当前有效根认领（I5/D1）"
                    )
                parent_local = join_local
                if explicit_repo:
                    repo = explicit_repo.strip()
                elif mode == "worktree" and insp.worktree_root:
                    # Infer from raw configured origin URL (preserving repo path before `insteadOf` rewrites)
                    fetch_url, _ = _read_origin_remote_urls(Path(insp.worktree_root), git_runner or _default_git_runner)
                    inferred = parse_git_remote_url(fetch_url, require_repo=True)
                    if inferred is None or not inferred.repo:
                        raise ValidationError("--join 未能从 origin 解析参与仓名，请显式传入 --repo <仓名>")
                    repo = inferred.repo
                else:
                    raise ValidationError("--join 需要指定参与仓 --repo <仓名> 或在目标参与仓 linked worktree 中执行")

                if repo == active_root.get("repo"):
                    raise ValidationError(
                        f"--join 仓库 {repo!r} 不能与根认领仓库 {active_root.get('repo')!r} 相同（D1.4）"
                    )
                if repo not in participating_repos:
                    raise ValidationError(
                        f"--join 仓库 {repo!r} 不在简报参与仓集合 {sorted(participating_repos)} 中（D1.4）"
                    )
            else:
                repo = root_repo
                if explicit_repo and explicit_repo.strip() != root_repo:
                    raise ValidationError(
                        f"根认领仓库必须等于目标仓 {root_repo!r}，收到 --repo {explicit_repo!r}（D1.4）"
                    )

            if mode == "worktree":
                assert insp.worktree_root is not None and insp.git_dir is not None
                probe_worktree_git_origin_and_baseline(
                    Path(insp.worktree_root),
                    expected_repo=repo,
                    baseline_branch=resolve_expected_base_branch(issue) if delivery_unit else None,
                    require_baseline=delivery_unit,
                    case_insensitive=(os.name == "nt"),
                    git_runner=git_runner,
                )

            # D1.2: Monotonic seq high-water mark across platform claims (incl. voided) & write-log
            prev_hw = compute_claim_high_water_seq(issue, owner, issue_ref, unit_id, attempt, all_entries)
            next_seq = prev_hw + 1
            local_claim_id = f"claim:{unit_id}#{attempt}:{next_seq}"
            fq_claim_id = f"{issue_ref}:{local_claim_id}"

            rec: dict[str, Any] = {
                "v": 1,
                "kind": "claim",
                "key": local_claim_id,
                "by": role,
                "stage": unit_id,
                "attempt": attempt,
                "refs": [local_brief],
                "brief": local_brief,
                "mode": mode,
                "repo": repo,
                "seq": next_seq,
                "at": now_iso(),
            }
            if parent_local is not None:
                rec["parent_claim"] = parent_local

            body_lines = [
                f"认领简报 `{issue_ref}:{local_brief}`（角色={role}，模式={mode}，仓库={repo}，序号={next_seq}）。"
            ]
            if parent_local is not None:
                body_lines.append(f"通过 `--join` 挂载到根认领 `{parent_local}`（不授予开 PR 权）。")
            body_text = "\n".join(body_lines)
            validate_record(rec, body_text)
            rendered = render_record_comment(issue.get("title", ""), rec, body_text)
            assert_no_remote_local_path_leaks(
                {"claim_body": body_text, "claim_comment": rendered},
                guard=outbound_guard(config, issue_ref, participants=participating_repos),
                context=f"认领简报 {issue_ref}:{local_brief}",
            )

            # Stage B Step 1: Platform claim comment
            try:
                comment = forge.add_comment(issue_ref, rendered, author=owner)
            except ForgeAuthorMismatchError as exc:
                raise_stage_b_author_mismatch_error(issue_ref, exc, comment_id=exc.comment_id)
            cid = int(comment["id"])

            # Stage B Step 2: write-log.jsonl (D1.3: if this fails -> rc=4 + loop void recovery, NEVER --resume-claim!)
            try:
                _append_write_log(issue_ref, comment, rec, write_log=wl_store, forge=forge)
            except Exception as exc:
                raise_stage_b_write_log_error(issue_ref, [cid], exc)

            # Stage B Step 3: Local claim index `claims/<id>.json`
            fb_dir = _resolve_fallback_dir(wl_store, forge=forge)
            idx_path = claim_index_path(issue_ref, local_claim_id, fallback_dir=fb_dir, write_log=wl_store, forge=forge)
            marker_path_str = (
                str(Path(insp.git_dir) / MARKER_FILENAME) if (mode == "worktree" and insp.git_dir) else None
            )
            idx_payload = build_claim_index_payload(
                issue_ref=issue_ref,
                local_claim_id=local_claim_id,
                local_brief_key=local_brief,
                brief=brief_rec,
                unit_id=unit_id,
                attempt=attempt,
                seq=next_seq,
                role=role,
                repo=repo,
                mode=mode,
                comment_id=cid,
                parent_claim=parent_local,
                worktree_root=insp.worktree_root if mode == "worktree" else None,
                git_dir=insp.git_dir if mode == "worktree" else None,
                main_checkout=insp.main_checkout if mode == "worktree" else None,
                marker_path=marker_path_str,
                cwd=cwd,
                claimed_at=rec["at"],
            )
            try:
                write_claim_index(idx_path, idx_payload)
            except OSError as exc:
                recovery = f"修复目录权限后执行 `loop claim --resume-claim {shlex.quote(fq_claim_id)}`"
                raise CommitStageError(
                    f"阶段 B 认领评论 #{cid} 与 write-log 已落盘，但写入本机认领索引失败：{exc}",
                    exit_code=4,
                    stage="B",
                    issue_ref=issue_ref,
                    landed_comment_ids=[cid],
                    recovery=recovery,
                    details={"claim_id": local_claim_id, "fq_claim_id": fq_claim_id, "step": "claim_index"},
                    cause=exc,
                ) from exc

            # Stage B Step 4: `<gitdir>/xxn-loop.json` marker (ONLY for `mode="worktree"`, NEVER on main checkout!)
            if mode == "worktree":
                assert insp.git_dir is not None
                marker_payload = build_claim_marker_payload(
                    issue_ref=issue_ref,
                    local_claim_id=local_claim_id,
                    local_brief_key=local_brief,
                    brief=brief_rec,
                    unit_id=unit_id,
                    attempt=attempt,
                    seq=next_seq,
                    role=role,
                    repo=repo,
                    parent_claim=parent_local,
                    claimed_at=rec["at"],
                )
                try:
                    write_claim_marker(Path(insp.git_dir), marker_payload)
                except OSError as exc:
                    recovery = f"修复 worktree .git 权限后执行 `loop claim --resume-claim {shlex.quote(fq_claim_id)}`"
                    raise CommitStageError(
                        f"阶段 B 认领评论 #{cid}、write-log 与索引已落盘，但写入 worktree 认领标记失败：{exc}",
                        exit_code=4,
                        stage="B",
                        issue_ref=issue_ref,
                        landed_comment_ids=[cid],
                        recovery=recovery,
                        details={"claim_id": local_claim_id, "fq_claim_id": fq_claim_id, "step": "claim_marker"},
                        cause=exc,
                    ) from exc

            # Per I5 (`indep_checker._check_claim_comment_delta`), `loop claim` must ONLY append the single
            # `claim` comment and must NOT mutate or add derived ledger comments.
    except OSError as exc:
        if is_permission_oserror(exc):
            raise ValidationError(format_eperm_guidance("<loop_home>/locks", "获取需求锁", exc)) from exc
        raise

    out: dict[str, Any] = {
        "status": "新记",
        "issue": issue_ref,
        "brief": f"{issue_ref}:{local_brief}",
        "claim_id": local_claim_id,
        "fq_claim_id": fq_claim_id,
        "comment_id": cid,
        "url": str(comment.get("url") or ""),
        "seq": next_seq,
        "mode": mode,
        "role": role,
        "repo": repo,
        "parent_claim": parent_local,
        "index_path": str(idx_path),
        "marker_path": marker_path_str,
    }
    _emit_claim_output(out, as_json=as_json)
    return 0
