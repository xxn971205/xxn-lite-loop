"""5.11 deep retrospective single-layer plan_sha256 approval manifest and 3-destination anti-escalation executor.

Enforces:
- Double-layer `XXN_LOOP_SESSION_ROOT` + `cwd` permission lock (`搭档` or outside `<loop_home>`);
- Single top-level canonical `plan_sha256` binding the normalized plan (`plan_id`, `source_issues`, and all items),
  with `--dry-run` auto-generating fail-closed approval templates (all confirmation flags default to `false`);
- Strict All-or-Nothing preflight (0 local writes & 0 Forge writes until every approved item passes);
- 3 destination boundaries: personal config atomic update, engineering issue/new_loop_demand/branch_pr,
  and Loop-repo independent platform routing with mandatory outbound redaction hard block (`rc=2`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .file_locks import atomic_write_text
from .paths import active_loop_home
from .retro_preflight import (
    PROTECTED_BRANCH_NAMES,
    PROTECTED_BRANCH_PREFIXES,
    _config_repos,
    _load_loop_vocab_for_sources,
    _new_loop_demand_workdir,
    _preflight_engineering_item,
    _preflight_loop_item,
    _preflight_personal_item,
    _resolve_independent_loop_forge,
    build_approval_template,
    build_item_preview,
    check_retro_apply_permission,
    compute_plan_sha256,
)
from .retro_redact import _canonical_fs_path, _patched_env
from .retro_report import validate_retro_report
from .schema import ValidationError
from .session_context import classify_path_context
from .write_log import WriteLogStore
from .write_ops import CommitStageError, create_demand_issue_with_intake, hydrate_and_fold_issue, require_issue_owner

__all__ = [
    "PROTECTED_BRANCH_NAMES",
    "PROTECTED_BRANCH_PREFIXES",
    "_resolve_independent_loop_forge",
    "apply_retro_plan",
    "build_approval_template",
    "check_retro_apply_permission",
    "compute_plan_sha256",
]


def _atomic_write_text(target_path: Path, content: str) -> None:
    atomic_write_text(target_path, content, newline="\n")


def apply_retro_plan(
    plan: Mapping[str, Any],
    approval: Mapping[str, Any] | None = None,
    *,
    forge: Any,
    config: dict[str, Any],
    write_log: WriteLogStore | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    cli_issues: Sequence[str] | set[str] | frozenset[str] | None = None,
    repo_dirs: Mapping[str, str | Path] | Sequence[str | Path] = (),
    redact_configs: Sequence[str | Path] = (),
    cli_loop_repo: str | None = None,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
    loop_forge_factory: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Validate and apply user-approved retrospective recommendations with All-or-Nothing preflight."""
    caller_role = check_retro_apply_permission(cwd=cwd, env=env, config=config)
    _config_repos(config)
    with _patched_env(env):
        home_canon = _canonical_fs_path(active_loop_home())

    rep_res = validate_retro_report(
        plan,
        check_loop_outbound_paths=False,
        require_scientific_sections=False,
    )
    if not rep_res.ok:
        raise ValidationError(f"复盘建议计划校验失败：{'; '.join(rep_res.errors)}")

    plan_id = str(plan["plan_id"])
    plan_sha256 = compute_plan_sha256(plan)
    approval_template = build_approval_template(plan, plan_sha256)
    plan_items_by_id = {str(it["id"]).strip(): it for it in plan["items"]}
    source_issues = [str(s) for s in plan["source_issues"]]

    with _patched_env(env):
        eff_cwd = os.getcwd() if cwd is None else cwd
        in_registered_main = (
            caller_role == "registered_main_checkout"
            or classify_path_context(eff_cwd, config=config).kind == "registered_main_checkout"
        )
        if in_registered_main:
            # D2.2: Under `registered_main_checkout` (`user_authorized=False`), forbid `retro apply` while
            # any source issue has an active (unstopped, undelivered) `复盘` (`stage="6"`) claim.
            check_refs = list(
                dict.fromkeys([*source_issues, *(str(i).strip() for i in (cli_issues or ()) if str(i).strip())])
            )
            for src_ref in check_refs:
                owner = require_issue_owner(config, src_ref, forge)
                raw_src = forge.get_issue(src_ref)
                _, folded_src = hydrate_and_fold_issue(forge, raw_src, owner, write_log=write_log)
                for att_n, ua_obj in sorted((folded_src.unit_attempts.get("6") or {}).items()):
                    if (
                        ua_obj.active_root_claim is not None
                        and ua_obj.stopped is None
                        and ua_obj.receipt is None
                        and ua_obj.ruling is None
                    ):
                        raise ValidationError(
                            f"同源需求 {src_ref} 当前存在活跃的复盘（stage=6#{att_n}）认领 {ua_obj.active_root_claim['key']}，"
                            f"已登记主检出（user_authorized=False）禁止在此期间执行 loop retro apply（D2.2/I5）"
                        )

    approved_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    skipped_ids: list[str] = []
    require_confirm_flags = True

    if approval is None:
        if not dry_run:
            raise ValidationError("非 --dry-run 执行 loop retro apply 必须提供审批单（请先使用 --dry-run 生成审批模板并确认）")
        require_confirm_flags = False
        approved_pairs = [(it, {}) for it in plan["items"]]
    else:
        if not isinstance(approval, Mapping):
            raise ValidationError("审批单顶层必须是对象")
        if approval.get("v") != 1 or isinstance(approval.get("v"), bool):
            raise ValidationError(f"审批单字段 v 必须为整数 1，收到 {approval.get('v')!r}")
        if str(approval.get("plan_id") or "") != plan_id:
            raise ValidationError(f"审批单 plan_id={approval.get('plan_id')!r} 与计划 {plan_id!r} 不一致")
        actual_plan_sha = str(approval.get("plan_sha256") or "").strip().lower()
        if actual_plan_sha != plan_sha256:
            raise ValidationError(
                "审批单 plan_sha256 失配（计划内容、目标或来源已变化，请重新运行 --dry-run 生成审批模板并确认）"
            )
        raw_app_items = approval.get("items")
        if not isinstance(raw_app_items, list):
            raise ValidationError("审批单 items 必须是列表")

        seen_app_ids: set[str] = set()
        for idx, app_it in enumerate(raw_app_items):
            if not isinstance(app_it, Mapping):
                raise ValidationError(f"approval.items[{idx}] 必须是对象")
            iid = str(app_it.get("id") or "").strip()
            if not iid or iid not in plan_items_by_id:
                raise ValidationError(f"approval.items[{idx}].id={iid!r} 未在计划中找到")
            if iid in seen_app_ids:
                raise ValidationError(f"审批单中存在重复项 id={iid!r}")
            seen_app_ids.add(iid)
            approved_flag = app_it.get("approved", False)
            if not isinstance(approved_flag, bool):
                raise ValidationError(f"审批项 {iid!r} 的 approved 必须是布尔值 true/false")
            if not approved_flag:
                skipped_ids.append(iid)
                continue
            approved_pairs.append((plan_items_by_id[iid], app_it))

    # Phase 1: All-or-Nothing Preflight (STRICTLY 0 local file writes & 0 Forge writes)
    has_loop_item = any(p_it["destination"] == "Loop" for p_it, _ in approved_pairs)
    redact_pre = {
        idx: _preflight_personal_item(p_it, home_canon)
        for idx, (p_it, _) in enumerate(approved_pairs)
        if p_it["destination"] == "个人" and str((p_it.get("target") or {}).get("file") or "") == "redact.yaml"
    }
    in_batch_redacts = [pre["redact_cfg"] for pre in redact_pre.values() if pre["redact_cfg"] is not None]
    loop_vocab = (
        _load_loop_vocab_for_sources(
            source_issues, cli_issues=cli_issues, forge=forge, config=config, home_canon=home_canon,
            cwd=cwd, repo_dirs=repo_dirs, redact_configs=redact_configs, extra_redact_configs=in_batch_redacts,
        )
        if has_loop_item
        else None
    )

    prepared: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for idx, (p_it, a_it) in enumerate(approved_pairs):
        dest = str(p_it["destination"])
        if dest == "无需改动":
            prepared.append((p_it, {"noop": True}))
        elif dest == "个人":
            prepared.append((p_it, redact_pre[idx] if idx in redact_pre else _preflight_personal_item(p_it, home_canon)))
        elif dest == "工程":
            prepared.append((p_it, _preflight_engineering_item(
                p_it, a_it, forge=forge, config=config, write_log=write_log, source_issues=source_issues,
                caller_role=caller_role, cwd=cwd, env=env, home_canon=home_canon, out_dir=out_dir,
                plan_id=plan_id, require_confirm_flags=require_confirm_flags, extra_configs=in_batch_redacts,
                repo_dirs=repo_dirs if isinstance(repo_dirs, Mapping) else {},
            )))
        elif dest == "Loop":
            prepared.append((p_it, _preflight_loop_item(
                p_it, a_it, cli_loop_repo=cli_loop_repo, vocab=loop_vocab,
                business_forge=forge, env=env, cwd=cwd, loop_forge_factory=loop_forge_factory,
                home_canon=home_canon, out_dir=out_dir, plan_id=plan_id, plan_sha256=plan_sha256,
                require_confirm_flags=require_confirm_flags,
            )))

    if dry_run:
        return {
            "schema_version": 1,
            "plan_id": plan_id,
            "plan_sha256": plan_sha256,
            "dry_run": True,
            "preflight_ok": True,
            "approval_template": approval_template,
            "item_previews": [build_item_preview(p) for p, _ in prepared],
            "approved_ids": [] if approval is None else [str(p["id"]) for p, _ in prepared],
            "skipped_ids": [str(p["id"]) for p, _ in prepared] if approval is None else skipped_ids,
            "results": [
                {
                    "id": str(p["id"]),
                    "destination": str(p["destination"]),
                    "delivery_mode": str(p["delivery_mode"]),
                    "execution_status": "dry_run_ok",
                }
                for p, _ in prepared
            ],
        }

    # Phase 2: Execute only after 100% preflight passed
    results: list[dict[str, Any]] = []
    for p_it, ctx in prepared:
        iid = str(p_it["id"])
        dest = str(p_it["destination"])
        mode = str(p_it["delivery_mode"])

        if dest == "无需改动":
            results.append({"id": iid, "destination": dest, "delivery_mode": mode, "execution_status": "skipped"})
        elif dest == "个人":
            _atomic_write_text(ctx["dest_path"], ctx["content"])
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "path": str(ctx["dest_path"]),
                }
            )
        elif dest == "工程" and mode == "issue":
            created = forge.create_issue(
                repo=ctx["repo"], title=ctx["title"], body=ctx["body"], assignee=ctx["owner"], labels=ctx["labels"],
            )
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": created.get("ref"), "url": created.get("url"),
                }
            )
        elif dest == "工程" and mode == "new_loop_demand":
            try:
                with _new_loop_demand_workdir(cwd, env):
                    normalized_body = ctx["body"].replace("\r\n", "\n").replace("\r", "\n")
                    payload = create_demand_issue_with_intake(
                        forge,
                        config,
                        repo=ctx["repo"],
                        title=ctx["title"],
                        raw_markdown=normalized_body,
                        cwd=os.getcwd(),
                        write_log=write_log,
                    )
            except CommitStageError as exc:
                exc.details = {**exc.details, "failed_item_id": iid, "completed_results": list(results)}
                raise
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": payload.get("issue"),
                    "intake_url": payload.get("intake_url"),
                }
            )
        elif dest == "工程" and mode == "branch_pr":
            _atomic_write_text(ctx["bundle_path"], json.dumps(ctx["bundle_doc"], ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(ctx["bundle_path"]),
                    "target_branch": ctx["target_branch"],
                }
            )
        elif dest == "Loop" and mode == "issue":
            created = ctx["adapter"].create_issue(
                repo=ctx["loop_repo"], title=ctx["title"], body=ctx["body"], assignee="", labels=[],
            )
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": created.get("ref"), "url": created.get("url"),
                    "plan_sha256": ctx["plan_sha256"],
                }
            )
        elif dest == "Loop" and mode == "fork_pr":
            _atomic_write_text(ctx["bundle_path"], json.dumps(ctx["bundle_doc"], ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(ctx["bundle_path"]),
                    "fork_repo": ctx["fork_repo"], "head_branch": ctx["head_branch"],
                }
            )

    return {
        "schema_version": 1,
        "plan_id": plan_id,
        "plan_sha256": plan_sha256,
        "dry_run": False,
        "preflight_ok": True,
        "skipped_ids": skipped_ids,
        "results": results,
    }
