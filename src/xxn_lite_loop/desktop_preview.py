from __future__ import annotations

from .config_layers import _flatten_patch, _json_safe, apply_plan_defaults
from .config_schema import validate_preferences_mapping
from .desktop_config import explain_preferences, role_candidates
from .desktop_fields import field_directory
from .desktop_registration import project_registration
from .update_check import DEFAULT_RELEASE_REPO


def _drafts(request, repos):
    if not isinstance(request, dict) or set(request) - {"edits", "plan"} or not isinstance(request.get("edits"), list):
        raise ValueError("草稿须为含 edits 数组的对象")
    fields = {f["key"]: f for f in field_directory()}
    drafts = {}
    for i, edit in enumerate(request["edits"]):
        if not isinstance(edit, dict) or not isinstance(edit.get("key"), str):
            raise ValueError(f"edits[{i}] 缺少字段名")
        key, layer, op = edit["key"], edit.get("layer"), edit.get("op")
        field = fields.get(key)
        if not field or layer not in field["layers"] or field["lock"]:
            raise ValueError(f"{key} 在此层不可调整")
        required = {"layer", "key", "op"}
        if layer != "personal":
            required.add("repo")
        if op == "set":
            required.add("value")
        if op not in ("set", "remove") or set(edit) != required:
            raise ValueError(f"{key} 设值须含 value，删键不得带 value，请核对目标层与参数")
        repo = edit.get("repo")
        if layer != "personal":
            if not isinstance(repo, str) or repo not in repos:
                raise ValueError(f"{key} 请选择已登记的工程")
        if layer == "repo":
            if repo.casefold() == DEFAULT_RELEASE_REPO.casefold() and repos[repo]["host"] == "github.com":
                raise ValueError(f"{key} 自举工程禁止设置工程偏好")
            if not repos[repo]["config"]["ok"]:
                raise ValueError(f"{key} 无法核实 {repo} 的偏好")
        changes = drafts.setdefault(repo, {})
        if key in changes:
            raise ValueError(f"{key} 在同一目标层重复")
        changes[key] = edit
    if any(e["layer"] == "registration" for e in request["edits"]):
        if len(drafts) != 1 or "plan" in request or any(e["layer"] != "registration" for e in request["edits"]):
            raise ValueError("本机登记须按单仓单独确认，不能混入偏好或路线")
    return drafts


def _patch(layer, changes, repo):
    flat = dict(layer["declarations"])
    for key, edit in changes.items():
        if edit["op"] == "remove":
            flat.pop(key, None)
        else:
            flat[key] = edit["value"]
    raw = {}
    for key, value in flat.items():
        group, dot, leaf = key.partition(".")
        if dot:
            raw.setdefault(group, {})[leaf] = value
        else:
            raw[key] = value
    label = (repo or "个人") + " " + "、".join(changes)
    return validate_preferences_mapping(raw, scope="repo" if repo else "personal", source_label=label)


def _project(saved, patch, plan, keys, changes, personal=None, personal_patch=None):
    if not saved["ok"]:
        return saved
    result = dict(saved, declarations=_json_safe(_flatten_patch(patch)))
    if personal is None:
        explain_preferences(result, result, patch, {}, plan)
        result["models"] = role_candidates(result["effective"]["models"])
    else:
        explain_preferences(result, personal, personal_patch, patch, plan)
    before = _flatten_patch(saved["effective"])
    after = _flatten_patch(result["effective"])
    result["impact"] = {}
    for key in keys:
        source, origin = saved["sources"][key], result["sources"][key]
        if key in changes:
            reason = "指定" if changes[key]["op"] == "set" else "恢复"
        else:
            reason = "固定" if origin == "工程" else "沿用"
        result["impact"][key] = {
            "before": before[key], "after": after[key], "was": source, "origin": origin,
            "changed": before[key] != after[key], "source_changed": source != origin, "reason": reason,
        }
    result["changed_routes"] = []
    for tier, route in saved["routes"].items():
        baseline = {"review_limit": None, **apply_plan_defaults(plan, tier=tier, repo_patch=route)} if plan else route
        if result["routes"][tier] != baseline:
            result["changed_routes"].append(tier)
    return result


def preview_configuration(settings, request):
    repos = {row["id"]: row for row in settings["repos"]}
    drafts = _drafts(request, repos)
    if drafts and request["edits"][0]["layer"] == "registration":
        repo, changes = next(iter(drafts.items()))
        return project_registration(settings, repo, changes)
    plan = request.get("plan", {})
    if not isinstance(plan, dict) or set(plan) - {"confirm", "gates", "review_limit", "prod_verify", "retro"}:
        raise ValueError("plan 只支持确认、阶段入口、审稿上限、生产验证和复盘字段")
    plan = validate_preferences_mapping(plan, source_label="plan")
    if "测试期望" in plan.get("confirm", {}):
        raise ValueError("plan.confirm.测试期望 已并入 confirm.需求设计")
    saved = settings["personal"]
    if not saved["ok"]:
        raise ValueError("无法核实个人偏好，请检查 preferences.yaml")
    my_edits = drafts.get(None, {})
    keys = sorted({key for changes in drafts.values() for key in changes})
    mine = _patch(saved, my_edits, None)
    personal = _project(saved, mine, plan, my_edits, my_edits)
    rows = []
    for repo, row in repos.items():
        current = row["config"]
        changes = drafts.get(repo, {})
        local = _patch(current, changes, repo)
        rows.append(dict(row, config=_project(current, local, plan, keys, changes, personal, mine)))
    return dict(settings, personal=personal, repos=rows)
