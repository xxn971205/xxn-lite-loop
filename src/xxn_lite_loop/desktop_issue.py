"""Read one registered Loop issue, keeping unverified text out of the design reader."""
from .action_recheck import hydrate_and_fold_issue
from .body_hash import issue_body_matches_hash
from .design_validate import compute_design_hashes
from .engine.lifecycle import mainline_conflict
from .engine.policies import mainline_targets_drifted
from .schema_core import is_valid_mainline_targets
from .forge import (ForgeAuthError, ForgeError, ForgeNotFoundError, is_owned_loop_issue,
                    issue_visible_to_owner, parse_issue_ref, readonly_forge_guard)


def _document(folded, version):
    body = folded.issue.get("body") or ""
    current = folded.design
    if version is not None and (not current or current["version"] != version):
        return {"version": version, "state": "unavailable"}, None
    if not current:
        return None, body if body.strip() and not folded.corrupted else None
    design = {k: current.get(k) for k in ("version", "key", "hash", "design_hash", "te_hash", "origin")}
    design["baseline_established"] = folded.design_baseline_established
    _, d, t = compute_design_hashes(body)
    if not body.strip():
        design["state"] = "missing"
    elif (issue_body_matches_hash(body, design["hash"])
          and d == design["design_hash"] and t == design["te_hash"]):
        design.update(state="matched", text=body)
    else:
        design["state"] = "different"
    return design, None


def _evidence(folded):
    timeline = []
    for rec in folded.records:
        key = rec["key"]
        item = {k: rec[k] for k in ("key", "kind", "at", "refs", "checks", "status", "decision",
                                     "mainline_conflict", "conflict_repo", "conflict_files") if k in rec}
        if rec["kind"] == "follow":
            item.update({k: rec[k] for k in ("action", "group", "items", "commitment", "priority") if k in rec})
        timeline.append(dict(item, comment_id=folded.comment_id_by_key[key],
                             text=folded.comment_body_by_key[key]))
    return timeline


def decision_context(folded, *, details=False):
    asks = []
    for rec in folded.active_unanswered_asks:
        key = rec["key"]
        question = {k: rec[k] for k in ("key", "repo", "refs") if k in rec}
        if is_valid_mainline_targets(rec.get("targets")):
            question["targets"] = rec["targets"]
        if details:
            question.update({k: rec[k] for k in ("topic", "stage", "attempt", "options", "recommendation",
                                                 "pr", "head") if k in rec})
            question["summary"] = folded.comment_body_by_key[key]
        asks.append(dict(question, comment_id=folded.comment_id_by_key[key],
                         drifted=rec.get("topic") == "合并主分支" and mainline_targets_drifted(folded, rec)))
    conflict = mainline_conflict(folded)
    files = []
    if conflict:
        probe = (folded.issue.get("mainline_merge_probe") or {}).get(conflict.repo, {})
        files = probe.get("conflict_files") or conflict.source.receipt.get("conflict_files") or []
    return {"asks": asks, "conflict_files": files, "targets": folded.issue.get("mainline_targets") or {},
            "conflict_repo": conflict.repo if conflict else None}


def issue_read(args, runtime, rows, identity):
    repo, number = parse_issue_ref(args.issue)
    row = next((r for r in rows if r["id"].casefold() == repo.casefold()), None)
    if args.identity is not None and args.identity != identity:
        return {"state": "changed"}
    if not row or not row["owner"] or row["binding"] == "slug_collision" or number < 1:
        return {"state": "denied"}
    ref = f"{row['id']}#{number}"
    visible = is_owned_loop_issue if args.include_ended else issue_visible_to_owner
    with readonly_forge_guard(runtime.forge):
        try:
            raw = runtime.forge.get_issue(ref)
            if (raw["ref"].casefold() != ref.casefold() or raw["repo"].casefold() != repo.casefold()
                    or raw["number"] != number or not visible(raw, row["owner"])):
                return {"state": "denied"}
            _, folded = hydrate_and_fold_issue(runtime.forge, raw, row["owner"], write_log=runtime.write_log)
            if args.verb == "verification-preview" and folded.intake:
                from .desktop_verification import preview_verification

                return preview_verification(folded, runtime, row, args.plan_stdin)
        except ForgeAuthError:
            return {"state": "denied"}
        except ForgeNotFoundError:
            return {"state": "missing"}
        except ForgeError:
            return {"state": "unavailable"}
    if not folded.intake:
        return {"state": "unavailable"}
    design, original = _document(folded, args.version)
    return {"state": "ready", "issue": ref, "source": str(folded.intake.get("source") or ""),
            "host": row["host"], "forge": row["forge"], "design": design, "request_text": original,
            "timeline": _evidence(folded), **decision_context(folded, details=True)}
