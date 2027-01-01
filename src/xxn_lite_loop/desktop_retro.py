"""Read-only desktop projections. Keep the platform scan separate from private local text."""
from __future__ import annotations

import json
import re
from collections import defaultdict

from .desktop_apply import linked_path
from .desktop_config import _document
from .engine.policies import is_unit_done
from .retro_notes import _plan_transform, retro_state_dir
from .retro_watermark import select_ended
from .schema import ValidationError


def single_review(folded):
    attempt = folded.effective_latest_attempt("6")
    if not attempt or not attempt.receipt or folded.corrupted or attempt.late_delivery:
        return None
    receipt = attempt.receipt
    if receipt.get("by") == "复盘" and receipt.get("status") == "完成" and is_unit_done(folded, "6"):
        return {"result": receipt["status"], "key": receipt["key"]}
    return None


def inventory(repos, status):
    history = status["filter"]["include_ended"]
    observed = defaultdict(set)
    records = []
    for issue in status["issues"]:
        observed[issue["repo"]].add(issue["number"])
        records.append((issue["issue"], issue["lifecycle"] == "已结束"))
    try:
        path = retro_state_dir() / "retro-watermark.json"
        if path.exists() and (not path.is_file() or path.stat().st_nlink > 1):
            raise ValueError
        selected, marks, suggested = select_ended(records, [], True)
    except (OSError, ValidationError, ValueError):
        selected, marks, suggested = [], None, {}
    choices = defaultdict(list)
    for ref in selected:
        name, number = ref.rsplit("#", 1)
        choices[name].append(int(number))
    rows = {}
    for repo in repos:
        name = repo["id"]
        mark = (marks or {}).get(name)
        if mark:
            mark = {k: mark[k] for k in ("high_water_issue", "pending_issues", "updated_at")}
        pending = (mark or {}).get("pending_issues", [])
        missing = sorted(set(pending) - observed[name])
        complete = history and repo["coverage"] == "complete" and marks is not None
        row = dict(known=marks is not None, mark=mark, unobserved_pending=missing,
                   newly_ended=None, late_closed=None, first_inventory=None, suggested_watermark=None)
        if complete:
            numbers = sorted(choices[name])
            row.update(newly_ended=[n for n in numbers if mark and n not in pending],
                       late_closed=[n for n in numbers if n in pending],
                       first_inventory=[] if mark else numbers,
                       suggested_watermark=None if missing else suggested.get(name))
        rows[name] = row
    return rows


def _notes(folder):
    doc = _document([folder / "retro-notes.md"], project=True)
    rows = []
    if doc["state"] == "未配置":
        doc["state"] = "不存在"
    if doc["state"] == "有内容":
        text = doc["text"].removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        try:
            _, preview = _plan_transform(text, needs_encoding_norm=False, preview=True,
                                         cli_dispositions={}, issue_filter=[])
            for note in preview["open_notes"]:
                rows.append(dict(id=note["id"], date=note["date"], stage=note["stage"], dimension=note["dimension"],
                                 text=note["text"], raw=note["raw"], refs=note["issue_refs"], count=note["merged_count"]))
        except ValidationError:
            doc = {"state": "不可读"}
    return {"file": doc, "rows": rows}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _field(value):
    return "\n".join(filter(None, map(_text, value))) if isinstance(value, list) else _text(value)


def _proofs(files):
    proofs = defaultdict(list)
    for kind, path, doc in files:
        try:
            data = json.loads(doc["text"].removeprefix("\ufeff"))
            if not isinstance(data, dict):
                continue
            plan, sha = data.get("plan_id"), data.get("plan_sha256")
            if not _text(plan) or not _text(sha):
                continue
            if kind == "result":
                if (data.get("schema_version") != 1 or data.get("dry_run") is not False
                        or data.get("preflight_ok") is not True):
                    continue
                entries = data.get("results")
            elif data.get("v") == 1:
                entries = data.get("items") if kind == "approval" else [data]
            else:
                continue
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    key = entry.get("item_id" if kind == "evidence" else "id")
                    if (_text(key) and entry.get("plan_sha256", sha) == sha
                            and entry.get("plan_id", plan) == plan and entry.get("item_id", key) == key):
                        proofs[plan, sha, key].append((kind, path.name, entry))
        except (ValueError, RecursionError):
            continue
    return proofs


def _idea(item, proofs):
    dest, mode = item["destination"], item["delivery_mode"]
    evidence = item["metric_evidence"]
    row = dict(id=item["id"].strip(), title=_text(item.get("title")), proposal=item["proposal"],
               cause=item["root_cause_category"], layer=item["fix_layer"], dest=dest, method=mode,
               evidence=evidence if isinstance(evidence, list) else [evidence])
    for kind, source, entry in proofs:
        if kind == "approval" and entry.get("approved") is True:
            row["confirmed"] = "已审批 · " + source
        elif kind == "result" and entry.get("destination") == dest and entry.get("delivery_mode") == mode:
            status = entry.get("execution_status")
            if status == "prepared_bundle" and mode in ("branch_pr", "fork_pr") and _text(entry.get("bundle_path")):
                row["bundle"] = source
            elif status == "applied" and dest == "个人" and _text(entry.get("path")):
                row["delivered"] = source
            elif status == "applied" and mode in ("issue", "new_loop_demand"):
                target = item["target"]
                repo = target.get("loop_repo" if dest == "Loop" else "repo")
                ref = _text(entry.get("issue"))
                if re.fullmatch(re.escape(repo) + r"#[1-9]\d*", ref, re.I):
                    row.update(targetRef=ref, resultSource=source, targetHost=target["host"], targetForge=target["forge_kind"])
        elif kind == "evidence" and (proof := _text(entry.get("evidence"))):
            if entry.get("outcome") == "delivered":
                row["delivered"] = f"{proof} · {source}"
            if (entry.get("outcome") == "verified" and entry.get("independent") is True
                    and (reviewer := _text(entry.get("reviewer")))):
                row["verified"] = f"{reviewer} · {proof} · {source}"
    return row


def report_library(home, repos, args):
    from .retro_preflight import compute_plan_sha256
    from .retro_report import parse_retro_report_text, validate_retro_report

    folder = home / "state"
    requested = getattr(args, "plan_sha256", None)
    full = requested is not None or args.include_content
    names = {r["id"].casefold() for r in repos if r["binding"] != "slug_collision" and r["owner"]}
    stats = dict(unmatched=0, unreadable=0, empty=0, unparsed=0, skipped=0)
    result = {"reports": [], "reportInventory": stats}
    try:
        if linked_path(folder) or retro_state_dir().resolve() != folder:
            raise ValueError
        paths = sorted(folder.iterdir())
    except FileNotFoundError:
        paths = []
    except (OSError, ValueError, ValidationError, RuntimeError):
        stats["unreadable"] += 1
        paths = []
        folder = None
    if full and requested is None:
        result["notes"] = _notes(folder) if folder else {"rows": [], "file": {"state": "不可读"}}
    reports, evidence = [], []
    for path in paths:
        if not path.name.startswith("retro") or path.suffix.lower() not in (".md", ".json"):
            continue
        kind = next((k for k in ("approval", "result", "evidence") if path.name.startswith("retro-" + k)), None)
        if kind:
            if not full or path.suffix.lower() != ".json":
                continue
        elif "report" not in path.stem:
            continue
        doc = _document([path], project=True)
        if doc["state"] != "有内容":
            stats["empty" if doc["state"] == "空文件" else "unreadable"] += 1
        elif kind:
            evidence.append((kind, path, doc))
        else:
            reports.append((path, doc))
    proofs = _proofs(evidence)
    seen = set()
    for path, doc in reports:
        try:
            raw = doc["text"].removeprefix("\ufeff")
            plan = parse_retro_report_text(raw, suffix=path.suffix)
            if not validate_retro_report(plan, check_loop_outbound_paths=False, require_scientific_sections=False).ok:
                raise ValueError
            refs = plan["source_issues"]
            if not any(ref.rsplit("#", 1)[0].casefold() in names for ref in refs):
                stats["unmatched"] += 1
                continue
            sha = compute_plan_sha256(plan)
            if (requested is not None and sha != requested) or sha in seen:
                continue
            pid = plan["plan_id"]
            row = dict(plan_id=pid, plan_sha256=sha, refs=refs)
            if full:
                heading = next((line[2:].strip() for line in raw.splitlines() if line.startswith("# ")), "")
                exp = plan.get("next_experiment") or {}
                problem = plan.get("problem_framing") or {}
                row.update(title=heading or pid, file=doc, problem=_text(problem.get("essential_problem")),
                           experiment={k: _field(exp.get(k)) for k in
                                       ("metric", "baseline_anchor", "success_criteria", "rollback_criteria")},
                           items=[_idea(i, proofs[pid, sha, i["id"].strip()]) for i in plan["items"]])
            result["reports"].append(row)
            seen.add(sha)
        except (ValueError, TypeError, AttributeError, RecursionError, KeyError):
            stats["unparsed"] += 1
    return result
