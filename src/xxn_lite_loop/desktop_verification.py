"""Read-only verification and candidate plan projections for desktop.v1."""
from __future__ import annotations

import sys
from dataclasses import replace

from .config_layers import maybe_apply_plan_preferences
from .design_validate import ValidationError, compute_design_hashes, validate_design_doc
from .engine.fold import verification_prefix
from .engine.policies import attempt_completion, is_unit_done, outdated_verification, verification_reported, verification_route_gap
from .engine.state import _is_plan_effective, is_merge_unit
from .engine.verification import verification_scope
from .forge import now_iso
from .record_validate import validate_record
from .write_ops import check_plan_context
from .yaml_frontmatter import parse_record_file_content


def _candidate(folded, runtime, row, raw):
    fields, body = parse_record_file_content(raw)
    if forbidden := fields.keys() & {"by", "kind", "stage", "attempt", "at", "v"}:
        raise ValidationError(f"候选计划不可指定公共字段 {sorted(forbidden)}")
    fields, _ = maybe_apply_plan_preferences(
        fields, config=runtime.config, issue_ref=folded.ref, repo_dir=row["path"] if row["bound"] else None,
        inherited_tier=folded.effective_plan_tier if folded.plan else None,
    )
    version = fields.get("version")
    previous = max((r["version"] for r in folded.records if r["kind"] == "plan"), default=0)
    if type(version) is not int or version <= previous:
        raise ValidationError(f"version 须高于现有版本 {previous}")
    rec = {"v": 1, "kind": "plan", "key": f"plan:v{version}", "by": "搭档", "stage": "",
           "refs": [], "at": now_iso(), **fields}
    validate_record(rec, body)
    if rec["key"] != f"plan:v{version}":
        raise ValidationError("key 与 version 不一致")
    if any(key not in folded.by_key for key in rec["refs"]):
        raise ValidationError("refs 必须引用本需求有效记录")
    stages = [s["id"] for s in rec["stages"]]
    if stages != sorted(stages, key=lambda uid: tuple(map(int, uid.split(".")))):
        raise ValidationError("stages 顺序错误，阶段 4 应在全部交付之后、上线准备之前")
    redo = rec.get("redo") or []
    if len(set(redo)) != len(redo) or set(redo) - set(stages):
        raise ValidationError("redo 须列出候选路线中的阶段，不能重复")
    check_plan_context(folded, rec, runtime.config, runtime.forge, runtime.write_log, [])
    ok, reasons, _ = _is_plan_effective(rec, len(folded.records), folded.asks, folded.confirms_by_ask,
                                        folded.record_index, folded.plan, folded.effective_plan_tier)
    return rec, "effective" if ok else "waiting", reasons


def _execution(check):
    if not check:
        return "未测"
    if not check["ok"]:
        return "失败"
    return {"扩验": "扩验", "实跑": "实跑", "复用": "已复用"}.get(check["evidence"].partition("|")[0].strip(), "未测")


def _project(folded, plan, report, *, estimate=False):
    stages = {s["id"]: s for s in plan.get("stages", [])}
    stage = stages.get("4", {})
    redo = plan.get("redo") or []
    pending = [uid for uid in stages if is_merge_unit(uid) and
               ((estimate and uid in redo) or not is_unit_done(folded, uid))]
    pending.extend(uid for uid in folded.unit_attempts
                   if uid.startswith("3.修-") and folded.effective_latest_attempt(uid) and not is_unit_done(folded, uid))
    att = folded.effective_latest_attempt("4")
    use_frozen = (not estimate and att and att.brief and att.brief.get("verification")
                  and not outdated_verification(folded, "4", att))
    basis = folded
    if use_frozen:
        basis = verification_prefix(folded, folded.record_index[att.brief["key"]])
        stage = next((s for s in (basis.plan or {}).get("stages", []) if s["id"] == "4"), stage)
    scope = verification_scope(basis, stage, report.te_ids)
    gaps = scope.gaps
    if not plan:
        gaps.append("尚无有效计划，请先核实推进路线")
    if folded.corrupted:
        gaps.append(folded.corrupted[0].error)
    if gap := verification_route_gap(folded, plan):
        gaps.append(gap)
    if not folded.design or folded.design.get("missing") or compute_design_hashes(folded.issue.get("body") or "")[1:] != (
            folded.design.get("design_hash"), folded.design.get("te_hash")):
        gaps.append("设计摘要不符，请重新核实设计和测试期望")
    checks = {}
    if use_frozen and not gaps and verification_reported(folded, att):
        checks = {c["id"]: c for c in att.receipt["checks"]}
    for item in scope.items:
        item["title"] = report.te_titles.get(item["id"], item["id"])
        if gaps:
            item.update(decision="未知", reason=gaps[0])
    for row in [*scope.items, *scope.change_checks]:
        row["execution"] = _execution(checks.get(row["id"]))
    authorizations = []
    completion = attempt_completion(folded, "4", att)
    if completion.basis and completion.basis[2] and not gaps and not (estimate and "4" in redo):
        source = completion.basis[1]
        record = folded.by_key[source]
        authorizations.append(dict(source=source, unit=f"4#{att.attempt}", scope="仅原单元尝试，不豁免单项",
                                   reason=record.get("answer") or record.get("instructions") or "放行",
                                   baselines=scope.baselines))
    required = sum(r["decision"] == "必验" for r in scope.items)
    counts = dict(required=None if gaps or pending else required, minimum=None if gaps else required,
                  reusable=None if gaps else len(scope.items) - required,
                  missing=None if gaps else sum(r["missing"] for r in scope.items),
                  change_checks=None if gaps else len(scope.change_checks),
                  maximum=len(scope.items) or None, pending=len(pending))
    notes = []
    if estimate and stage.get("full_retest") and "4" not in redo and is_unit_done(folded, "4"):
        notes.append("full_retest 仅对新简报生效，若现在要全验须同时重开 4")
    if pending:
        notes.append("待合入，实际必验待定，合入后按影响重算")
    if not stage and plan:
        notes.append("路线不含阶段 4，交付时逐项实测")
    return dict(plan_version=plan.get("version"), redo=redo, pending=pending, notes=notes, gaps=gaps,
                brief=att.brief["key"] if use_frozen else None, baselines=scope.baselines,
                items=scope.items, change_checks=scope.change_checks, merges=scope.merges,
                authorizations=authorizations, counts=counts)


def preview_verification(folded, runtime, row, plan_stdin):
    # Closure stops scheduling, but it must not restore stale evidence or releases.
    if folded.close:
        folded = replace(folded, close=None)
    report = validate_design_doc(folded.issue.get("body") or "")
    current = _project(folded, folded.plan or {}, report)
    result = dict(issue=folded.ref, state="unknown" if current["gaps"] else "ready",
                  design={k: (folded.design or {}).get(k) for k in ("version", "design_hash", "te_hash")},
                  current=current, latest_receipt=next((r["key"] for r in reversed(folded.records)
                      if r["kind"] == "receipt" and r.get("stage") == "4" and not r.get("late")), None))
    if plan_stdin:
        try:
            plan, state, reasons = _candidate(folded, runtime, row, sys.stdin.read())
            result["estimate"] = dict(_project(folded, plan, report, estimate=True), state=state, reasons=reasons)
        except (ValueError, ValidationError, TypeError, KeyError) as exc:
            result["estimate"] = {"state": "invalid", "reasons": [str(exc)]}
    return result
