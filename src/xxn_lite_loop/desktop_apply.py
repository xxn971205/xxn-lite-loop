"""Confirmed configuration writes and disk-based reconciliation for desktop.v1."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from . import __version__
from .config_layers import _flatten_patch
from .desktop_config import _document
from .file_locks import atomic_write_json, atomic_write_text, file_lock
from .paths import active_loop_home
from .repo_dot_loop import resolve_repo_dot_loop_files
from .session_context import require_partner_or_outside_session


def linked_path(path):
    for part in (path, *path.parents):
        if sys.platform == "darwin" and str(part) in ("/var", "/tmp", "/etc"):
            continue
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            return True
    return False


def _layers(settings):
    return {None: settings["personal"], **{r["id"]: r["config"] for r in settings["repos"]}}


def _journal(home, scope):
    return home / f".desktop-save-{scope}.json"


def _states(settings, targets):
    layers = _layers(settings) if settings else {}
    results = []
    for t in targets:
        layer = layers.get(t["repo"])
        state = "unknown"
        doc = layer["file"] if layer and layer["ok"] else None
        if t.get("registration"):
            doc = settings["registry"] if settings and t["repo"] in settings["checkouts"] else None
        if doc and doc["path"] == t["path"]:
            revision = doc["revision"]
            if revision == t["after"]:
                state = "verified"
            elif revision == t["before"]:
                state = "unchanged"
            else:
                state = "changed"
        results.append({"repo": t["repo"], "keys": t["keys"], "state": state})
    return results


def attach_recovery(home, settings):
    journal = _journal(home, settings["scope"])
    if journal.is_symlink():
        raise ValueError("保存记录不可为符号链接")
    try:
        record = json.loads(journal.read_bytes())
    except FileNotFoundError:
        return
    settings["generation"] = record["preview_id"]
    if record.get("targets"):
        settings["recovery"] = {"targets": _states(settings, record["targets"])}
    elif record.get("completed"):
        settings["last_save"] = _states(settings, record["completed"])


def preview_preferences(settings, request):
    from .desktop_preview import preview_configuration

    plan = preview_configuration(settings, request)
    if request["edits"] and "plan" not in request:
        payload = json.dumps([__version__, settings, request], sort_keys=True)
        plan["preview_id"] = hashlib.sha256(payload.encode()).hexdigest()
    return plan


def write_order(drafts):
    return sorted(drafts, key=lambda repo: 1 if not repo else
                  0 if any(e["op"] == "set" for e in drafts[repo].values()) else 2)


def _prepare(home, settings, plan, request):
    from .desktop_preview import _drafts
    from .desktop_registration import registration_change
    from .desktop_yaml import edit_preferences

    repos = {r["id"]: r for r in settings["repos"]}
    drafts = _drafts(request, repos)
    if "registration_repo" in plan:
        repo = plan["registration_repo"]
        doc = settings["registry"]
        _, content = registration_change(settings, repo, drafts[repo])
        target = dict(repo=repo, registration=True, path=doc["path"], before=doc["revision"],
                      after=plan["registration_revision"], keys=list(drafts[repo]))
        return [target], {Path(doc["path"]): content}
    saved, expected = _layers(settings), _layers(plan)
    targets, contents = [], {}
    for repo in write_order(drafts):
        doc = saved[repo]["file"]
        path = Path(doc["path"])
        if repo is None and path != home / "preferences.yaml":
            raise ValueError("个人偏好目录发生变化")
        if repo and resolve_repo_dot_loop_files(path.parents[1], "preferences.yaml", loop_home=home) != [path]:
            raise ValueError("工程偏好目录发生变化")
        raw = _document([path], project=True)
        if raw["state"] not in ("有内容", "空文件", "未配置") or raw["revision"] != doc["revision"]:
            raise ValueError("偏好文件或目录发生变化，请重新试算")
        if repo:
            info = (path.parents[1] / ".git").stat()
            if [info.st_dev, info.st_ino] != settings["checkouts"][repo]:
                raise ValueError("工程主检出发生变化")
        if path in contents:
            raise ValueError("多个目标指向同一文件")
        content = edit_preferences(raw.get("text", ""), drafts[repo], repo, expected[repo]["declarations"])
        after = hashlib.sha256(content.encode()).hexdigest()
        if not content and raw["revision"] is None:
            after = None
        targets.append(dict(repo=repo, path=str(path), before=doc["revision"], after=after, keys=list(drafts[repo])))
        contents[path] = content
    return targets, contents


def _actual(plan, current):
    actual = []
    registration = plan.get("registration_repo")
    field = "registration" if registration else "config"
    layers = {row["id"]: row[field] for row in current["repos"]} if current else {}
    for row in plan["repos"]:
        repo = row["id"]
        layer = layers.get(repo)
        known = layer and layer.get("ok", True)
        values = _flatten_patch(layer["effective"]) if known else {}
        for key, impact in row[field].get("impact", {}).items():
            actual.append(dict(repo=repo, key=key, expected=impact["after"], origin=impact["origin"],
                               value=values.get(key), source=layer["sources"][key] if known else "未核实"))
    return actual


def _same_inputs(settings, targets, written):
    source = settings["registry"]
    if _document([Path(source["path"])], project=True)["revision"] != source["revision"]:
        return False
    updated = {t["repo"]: t["after"] for t in targets[:written]}
    for repo, layer in _layers(settings).items():
        doc = layer["file"]
        if not layer["ok"]:
            continue
        path = Path(doc["path"])
        current = _document([path], project=True)
        if current["state"] not in ("有内容", "空文件", "未配置"):
            return False
        if current["revision"] != updated.get(repo, doc["revision"]):
            return False
    return True


def _commit(home, read, settings, plan, request):
    targets, contents = _prepare(home, settings, plan, request)
    journal = _journal(home, settings["scope"])
    record = {"preview_id": plan["preview_id"]}
    atomic_write_json(journal, dict(record, targets=targets))
    written = 0
    for index, target in enumerate(targets):
        if target["before"] == target["after"]:
            continue
        path = Path(target["path"])
        try:
            if not _same_inputs(settings, targets, index):
                break
            atomic_write_text(path, contents[path], newline="")
            written += 1
            if _document([path], project=True)["revision"] != target["after"]:
                break
        except OSError:
            break
    try:
        current = read()
        registry = settings["registry"]
        if "registration_repo" in plan and written:
            registry = dict(registry, revision=plan["registration_revision"])
        if current["registry"] != registry or any(current[k] != settings[k] for k in ("scope", "checkouts")):
            current = None
    except (OSError, ValueError, KeyError):
        current = None
    states = _states(current, targets)
    result = {"targets": states, "actual": _actual(plan, current),
              "recovery_command": "loop desktop config-read --schema desktop.v1 --json"}
    if not all(t["state"] == "verified" for t in states):
        uncertain = any(t["state"] in ("unknown", "changed") for t in states)
        return (4 if written or uncertain else 3), result
    if any(r["value"] != r["expected"] or r["source"] != r["origin"] for r in result["actual"]):
        return 4, result
    try:
        atomic_write_json(journal, dict(record, completed=targets))
    except OSError:
        result["warning"] = "配置已核实，保存记录未清理，请刷新核对"
        print("WARNING:", result["warning"], file=sys.stderr)
    return 0, result


def apply_preferences(read, load_request):
    home = Path(active_loop_home()).resolve()
    lock = home / "..loop-config.json.lock"
    try:
        require_partner_or_outside_session(action_label="loop desktop config-apply")
    except ValueError:
        return 2, {"error": "工作会话禁止保存，请由搭档或独立桌面确认"}
    original_home = Path(os.environ.get("XXN_LOOP_HOME") or "~/.xxn-loop").expanduser()
    if sys.stdin.isatty() or lock.is_symlink() or linked_path(original_home):
        raise ValueError("无法确认保存请求或目录")
    request = load_request()
    if not isinstance(request, dict) or set(request) != {"edits", "preview_id"} or not request["edits"]:
        raise ValueError("请提交原 edits 与 preview_id")
    token = request.pop("preview_id")
    try:
        with file_lock(lock):
            try:
                require_partner_or_outside_session(action_label="loop desktop config-apply")
            except ValueError:
                return 2, {"error": "当前会话禁止保存"}
            if not isinstance(request["edits"], list):
                raise ValueError("edits 须为数组")
            repos = [e.get("repo") for e in request["edits"] if isinstance(e, dict)]
            settings = read(repos)
            plan = preview_preferences(settings, request)
            if plan.get("preview_id") != token:
                raise ValueError("配置或目标已变化，请刷新后重新试算")
            return _commit(home, lambda: read(repos), settings, plan, request)
    except OSError:
        return 3, {"error": "无法锁定或写入保存记录，请核实后重试"}
