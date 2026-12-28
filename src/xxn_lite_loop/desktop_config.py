"""Read-only desktop projections. Keep private originals outside per-repository summaries."""
from __future__ import annotations

import hashlib
import stat
from dataclasses import asdict
from pathlib import Path

from .config_layers import (
    _flatten_patch, _json_safe, _strip_deprecated_confirm_nodes, apply_plan_defaults, merge_preference_patches,
)
from .config_schema import (
    MODEL_ROLE_KEYS, REPO_BOOL_FLAGS, STAGE_SUBSTAGE_MODEL_KEYS, SUBAGENT_METHODS, TIER_PLAN_PRESETS,
    EffectivePreferences, _normalize_host_key, parse_preferences_yaml, resolve_repo_bool_flag, resolve_runtime_model_slot,
)
from .design_validate import ValidationError, check_no_host_call_table
from .repo_dot_loop import resolve_repo_dot_loop_files
from .track_rules import parse_repo_tracks


def role_candidates(models):
    roles = {}
    for key in MODEL_ROLE_KEYS:
        primary, candidates = resolve_runtime_model_slot(models.get(key))
        source = "个人"
        if not primary and key in STAGE_SUBSTAGE_MODEL_KEYS:
            primary, candidates = resolve_runtime_model_slot(models.get("stage"))
            source = "沿用 stage"
        if not primary:
            source = "当前会话" if key == "subagent" else "宿主默认"
        pool = candidates or ([{"model": primary}] if primary else [])
        roles[key] = {"source": source, "count": len(pool), "candidates": pool}
    roles["subagent"]["methods"] = list(SUBAGENT_METHODS)
    return roles


def _document(paths: list[Path], *, project=False):
    if not paths:
        return {"state": "未核实", "path": None, "revision": None}
    for path in paths:
        doc = {"state": "不可读", "path": str(path), "revision": None}
        try:
            if project and path.parent.resolve() != path.parent:
                return doc
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or (project and info.st_nlink > 1):
                return doc
            raw = path.read_bytes()
            doc["revision"] = hashlib.sha256(raw).hexdigest()
            text = raw.decode("utf-8")
            return dict(doc, text=text, state="有内容" if text.strip() else "空文件")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, RuntimeError):
            return doc
    return {"state": "未配置", "path": str(paths[0]), "revision": None}


def _hints(paths, layer):
    doc = _document(paths, project=layer != "personal")
    doc["layer"] = layer
    doc["notices"] = check_no_host_call_table(doc.get("text", ""))
    return doc


def _preferences(paths, scope, originals):
    doc = _document(paths, project=scope == "repo")
    text = doc.get("text")
    if not originals:
        doc.pop("text", None)
    patch, notices = {}, []
    if text is not None:
        try:
            raw = parse_preferences_yaml(text, scope=scope, source_label="preferences.yaml")
            patch, notices = _strip_deprecated_confirm_nodes(
                raw, scope_label="个人偏好" if scope == "personal" else "工程偏好")
        except ValidationError as exc:
            doc.update(state="校验失败", error=str(exc))
    elif doc["state"] != "未配置":
        doc["error"] = "无法读取偏好文件" if paths else "未核实工程检出，无法判断工程偏好"
    return {"file": doc, "notices": notices, "ok": "error" not in doc,
            "declarations": _json_safe(_flatten_patch(patch))}, patch


def explain_preferences(layer, personal, personal_patch, repo_patch, plan=None):
    layer.update(effective=None, sources={}, same_value=[])
    layer["ok"] = layer["ok"] and personal["ok"]
    if not layer["ok"]:
        return
    values = merge_preference_patches(personal_patch, repo_patch).to_dict()
    mine = personal["declarations"]
    local = layer["declarations"] if layer is not personal else {}
    inherited = _flatten_patch(personal["effective"]) if local else {}
    layer.update(
        effective=values,
        sources={k: "工程" if k in local else "个人" if k in mine else "内置" for k in _flatten_patch(values)},
        same_value=[k for k in local if inherited[k] == local[k]],
        routes={
            tier: {"review_limit": None, **apply_plan_defaults(
                plan or {}, tier=tier, personal_patch=personal_patch, repo_patch=repo_patch)}
            for tier in TIER_PLAN_PRESETS
        },
    )


def _registration(target):
    entry = target.repo_config
    tracks = parse_repo_tracks(entry, repo=target.repo)
    effective = {k: resolve_repo_bool_flag(entry, k, repo=target.repo) for k in REPO_BOOL_FLAGS}
    effective["default_track"] = tracks.default_track
    sources = {k: "登记" if k in entry else "内置" for k in effective}
    if "default_track" not in entry:
        sources["default_track"] = ("平台默认" if not tracks.tracks else
                                    "单轨自动选择" if tracks.default_track else "需指定轨道")
    return {"declarations": {k: entry[k] for k in effective if k in entry},
            "sources": sources, "effective": effective,
            "tracks": {k: asdict(v) for k, v in tracks.tracks.items()}}


def configuration(home, source, revision, targets, roots, *, originals):
    personal, patch = _preferences([home / "preferences.yaml"], "personal", originals)
    explain_preferences(personal, personal, patch, {})
    personal["models"] = role_candidates(personal["effective"]["models"]) if personal["ok"] else {}
    repos = []
    result = {"registry": {"path": str(source), "revision": revision}, "personal": personal,
              "defaults": EffectivePreferences().to_dict(), "repos": repos}
    if originals:
        result["hints"] = _hints([home / "hints.md"], "personal")
    for repo, target in targets.items():
        root = roots.get(repo)

        def files(name):
            return resolve_repo_dot_loop_files(root, name, loop_home=home) if root else []

        layer, local = _preferences(files("preferences.yaml"), "repo", originals)
        explain_preferences(layer, personal, patch, local)
        row = {"id": repo, "forge": target.forge, "host": _normalize_host_key(target.host),
               "registration": _registration(target), "config": layer}
        if originals:
            row["hints"] = [_hints(files("hints.md"), "team"), _hints(files("hints.local.md"), "local")]
        repos.append(row)
    return result
