"""Desktop workspace, registered checkout identities and explicit onboarding preview."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from . import __version__
from .action_recheck import RepoReadFaults
from .commands_query import status_payload
from .config_schema import _normalize_host_key, normalize_repo_groups
from .desktop_apply import attach_recovery, linked_path
from .desktop_config import configuration, role_candidates
from .desktop_follow import follow_status
from .desktop_issue import decision_context, issue_read
from .desktop_protocol import SCHEMA
from .desktop_retro import inventory, single_review
from .engine.evaluate import SessionUsage
from .forge import ForgeAuthError, readonly_forge_guard
from .forge_factory import (
    bind_repo_owners, build_cli_runtime, infer_config_forge, load_cli_registry,
    origin_target_defaults, resolve_repo_targets,
)
from .host_sessions import FileHostSessionStore, resolve_host_sessions_path
from .http_etag_cache import readonly_etag_cache_scope
from .paths import active_loop_home
from .repo_dot_loop import lookup_repo_dir_in_config, resolve_main_checkout_dir
from .repo_scope import QuotaBucket, RepoScope


class WorkspaceFaults(RepoReadFaults):
    """Even a completely unreachable registry can still explain each gap."""

    def __init__(self, config, collisions):
        super().__init__(config)
        self.incomplete.update(collisions)
        self.denied = set()

    def list_issues(self, forge, config, repos, **kwargs):
        return super().list_issues(forge, config, [r for r in repos if r not in self.incomplete], **kwargs)

    def record(self, repo, error):
        name = self._names.get(repo.strip().casefold(), repo)
        if isinstance(error, ForgeAuthError):
            self.denied.add(name)
        if name in self.denied or name in self._complete:
            self.incomplete.add(name)
        super().record(repo, error)

    def check_global(self):
        pass

    def coverage(self, repo):
        if repo in self.missing_owner:
            return "missing_owner"
        if repo in self.denied:
            return "denied"
        if repo in self.offline:
            return "offline"
        return "incomplete" if repo in self.incomplete else "complete"


def run_doctor(*, config_path, machine_only):
    from . import doctor

    return doctor.run_doctor(config_path=config_path, machine_only=machine_only)


def _binding(path, target):
    if not path:
        return "unbound"
    if not path.is_absolute() or not path.is_dir():
        return "unknown"
    from . import init_wizard

    try:
        if resolve_main_checkout_dir(path) is not None:
            return "mismatch"
        top = init_wizard._run_git(path, ["rev-parse", "--show-toplevel"])
        if not top or Path(top).resolve() != path.resolve():
            return "mismatch"
        url = init_wizard._run_git(path, ["remote", "get-url", "origin"])
        remote = init_wizard.parse_git_remote_url(url) if url else None
        if not remote or not remote["repo"]:
            return "unknown"
        if remote["repo"].casefold() != target.repo.casefold():
            return "mismatch"
        if (remote["forge"] not in (None, target.forge)
                or _normalize_host_key(remote["host"]) != _normalize_host_key(target.host)):
            return "slug_collision"
        return "bound"
    except (ValueError, OSError, RuntimeError):
        return "unknown"


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("工程登记存在重复键，无法核实同名跨站工程（slug_collision）")
        result[key] = value
    return result


def _bucket_key(bucket: QuotaBucket) -> str:
    return ("g:" if bucket.kind == "group" else "r:") + bucket.label


def _observation(usage: SessionUsage, config, fresh, snap):
    occupied = []
    assigned = set()
    for key in sorted(usage.main | usage.follow):
        ref, unit, attempt = key
        assigned.add(f"{ref}:brief:{unit}#{attempt}")
        buckets = usage.buckets[ref] if key in usage.main else ()
        occupied.append({
            "issue": ref, "unit": unit, "attempt": attempt, "host_only": key in usage.host_only,
            "buckets": [_bucket_key(b) for b in buckets],
        })
    unassigned = sum(k not in assigned and v.get("state") == "running" for k, v in snap.sessions.items())
    prefs = config["preferences"]
    return {
        "host": {"trusted": snap.trusted, "expired": snap.expired, "updated_at": snap.updated_at if snap.trusted else None,
                 "fresh_for_stop": fresh, "unassigned": unassigned if snap.trusted else None},
        "main": len(usage.main), "follow": len(usage.follow), "occupied": occupied,
        "group_used": {_bucket_key(b): n for b, n in usage.group_used.items()},
        "limits": prefs["concurrency"], "models": role_candidates(prefs["models"]),
        "personal_path": config["config_sources"]["personal_yaml"]["path"],
        "patrol_interval_minutes": prefs["patrol"]["interval_minutes"],
    }


def _registry(args, write_repos=()):
    home = Path(active_loop_home()).resolve()
    source = None
    registered_owner = None
    paths = {}
    collisions = set()
    loaded = {}

    def load_without_checkout_paths(path):
        nonlocal source, registered_owner
        source = Path(path).resolve()
        paths.clear()
        collisions.clear()
        loaded[source] = source.read_bytes()
        config = json.loads(loaded[source].decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(config, dict) or not isinstance(config.get("repos_config", {}), dict):
            raise ValueError("工程登记必须是 JSON 对象")
        registered_owner = config.get("owner")
        entries = config.get("repos_config", {})
        seen = set()
        for name in list(entries):
            key = name.strip().casefold()
            if key in seen:
                collisions.add(key)
                del entries[name]
                continue
            seen.add(key)
            entry = entries[name]
            if not isinstance(entry, dict):
                raise ValueError("单仓登记必须是 JSON 对象")
            paths[key] = lookup_repo_dir_in_config(config, name)
            for field in ("local_path", "path", "dir"):
                entry.pop(field, None)
        mapped = config.pop("repo_dirs", {})
        if not isinstance(mapped, dict):
            raise ValueError("repo_dirs 必须是 JSON 对象")
        for name, path in mapped.items():
            if isinstance(path, str) and path.strip():
                paths[name.casefold()] = Path(path.strip())
        return config

    reading = args.verb in {"config-read", "config-preview", "config-apply"}
    if reading:
        runtime = load_cli_registry(args, config_loader=load_without_checkout_paths, offline_default="github")
    else:
        runtime = build_cli_runtime(args, config_loader=load_without_checkout_paths, discover_repo_from_cwd=False)
    config = runtime.config
    if config.get("_repos_source") == "inferred_cwd":
        raise ValueError("当前目录的仓库尚未登记，请先预览接入")
    if source is None:
        raise ValueError("未找到工程登记，请先预览接入")
    if runtime.mode == "fake":
        defaults = config.get("forge")
        kind = defaults if defaults in ("github", "gitlab") else infer_config_forge(config) or "github"
        targets = bind_repo_owners(resolve_repo_targets(config, default_forge=kind), config.get("owner"))
    elif reading:
        host, scheme = origin_target_defaults(config, runtime.mode, runtime.origin)
        targets = resolve_repo_targets(config, default_forge=runtime.mode, default_host=host, default_scheme=scheme)
    else:
        targets = runtime.forge.repo_targets
    groups = normalize_repo_groups(config)
    ready = None
    if args.verb in {"repos", "observe"} and source == home / ".loop-config.json":
        ready = run_doctor(config_path=source, machine_only=True)[0] == 0
    roots = {}
    checkouts = {}
    rows = []
    for repo, target in targets.items():
        path = paths.get(repo.casefold())
        binding = "unknown"
        if repo.casefold() in collisions:
            binding = "slug_collision"
        elif args.verb not in {"issue-read", "verification-preview"} or repo.casefold() == args.issue.rsplit("#", 1)[0].casefold():
            binding = _binding(path, target)
        if binding == "bound":
            git = path / ".git"
            info = git.stat()
            checkouts[repo] = [info.st_dev, info.st_ino]
            if repo in write_repos:
                from . import init_wizard

                branch = init_wizard._run_git(path, ["symbolic-ref", "--short", "HEAD"])
                if (not git.is_dir() or git.is_symlink() or linked_path(path)
                        or not branch or branch.startswith("loopwork/")):
                    raise ValueError("仅可保存已核实主检出的工程偏好")
            roots[repo] = path
        elif repo in write_repos:
            raise ValueError("工程绑定已变化，请重新核实主检出")
        elif binding == "mismatch" and (reading or args.verb == "observe"):
            try:
                main = resolve_main_checkout_dir(path, loop_home=home)
                if main and _binding(main, target) == "bound":
                    roots[repo] = path
            except (ValueError, OSError, RuntimeError):
                pass
        bound = None if binding == "unknown" else binding == "bound"
        setup = None
        if bound is False:
            setup = "repo_half_configured"
        elif bound and ready is not None:
            setup = "ready" if ready else "machine_cold"
        rows.append({
            "id": repo, "host": _normalize_host_key(target.host), "forge": target.forge, "owner": target.owner,
            "path": str(path) if path else None, "binding": binding, "bound": bound, "setup": setup,
            "registration": {k: target.repo_config.get(k) for k in (
                "allow_offline", "allow_no_ci", "allow_mainline_merge", "default_track")},
        })
    if reading or args.verb == "observe":
        settings = configuration(home, source, hashlib.sha256(loaded[source]).hexdigest(), targets, roots,
                                 originals=args.verb == "config-read")
        settings["checkouts"] = checkouts
        # Offline edits share the declared file scope. Only the live window identity includes inferred logins.
        settings["scope"] = hashlib.sha256(json.dumps([
            str(home), str(source), registered_owner,
            [(r["id"], r["forge"], r["host"], targets[r["id"]].repo_config.get("owner"), r["path"])
             for r in rows],
        ]).encode()).hexdigest()
        attach_recovery(home, settings)
        if reading:
            if any(path.read_bytes() != before for path, before in loaded.items()):
                raise ValueError("读取期间工程登记发生变化，请刷新")
            if args.verb == "config-preview":
                from .desktop_apply import preview_preferences

                if sys.stdin.isatty():
                    raise ValueError("请从标准输入传入草稿 JSON，示例见 config-preview --help")
                return preview_preferences(settings, json.load(sys.stdin, object_pairs_hook=_unique_fields))
            return settings
    identity = [str(home), str(source), runtime.mode, str(Path(args.store).resolve()) if runtime.mode == "fake" else None,
                config["owner"], groups, [[r[k] for k in ("id", "forge", "host", "owner", "path")] for r in rows]]
    stamp = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    if args.verb in {"retro-reports", "retro-report"}:
        from .desktop_retro import report_library

        if args.identity and args.identity != stamp:
            return {"state": "changed"}
        library = report_library(home, rows, args)
        if any(path.read_bytes() != before for path, before in loaded.items()):
            return {"state": "changed"}
        return {"identity": stamp, **library}
    if args.verb in {"issue-read", "verification-preview"}:
        detail = issue_read(args, runtime, rows, stamp)
        if any(path.read_bytes() != before for path, before in loaded.items()):
            return {"state": "changed"}
        return {"identity": stamp, **detail}
    faults = WorkspaceFaults(config, [r["id"] for r in rows if r["binding"] == "slug_collision"])
    usage = SessionUsage() if args.verb == "observe" else None
    host = runtime.host_store
    if usage is not None and runtime.mode == "fake":
        path, source_kind = resolve_host_sessions_path(cli_path=args.host_sessions, config=config)
        if path is not None and (source_kind != "default" or path.is_file()):
            host = FileHostSessionStore(path)
    if usage is not None:
        from .patrol import _FrozenHostSessionStore

        snap = host.query_sessions()
        reader = _FrozenHostSessionStore(snap)
        fresh = isinstance(host, FileHostSessionStore) and host.is_snapshot_fresh_for_stop(snap)[0]
        follow = {}
    else:
        reader = host
    decisions = {}

    reviews = {}
    include_retro = args.verb in {"observe", "retro-inventory"}

    def collect_context(folded):
        if review := single_review(folded):
            reviews[folded.ref] = review
        if usage is None:
            return
        if row := follow_status(folded, snap, fresh, home):
            follow[folded.ref] = row
        context = decision_context(folded)
        if context["asks"] or context["conflict_repo"]:
            decisions[folded.ref] = context

    with readonly_forge_guard(runtime.forge):
        status = status_payload(args, runtime.forge, config, RepoScope(), faults, runtime.write_log, reader,
                                usage=usage, on_issue=collect_context if include_retro else None)
    if any(path.read_bytes() != before for path, before in loaded.items()):
        raise ValueError("查询期间工程登记发生变化，请刷新")
    for row in rows:
        row["coverage"] = ("slug_collision" if row["binding"] == "slug_collision"
                           else faults.coverage(row["id"]))
    result = {"identity": stamp, "repos": rows, "groups": groups, "status": status}
    if include_retro:
        result.update(inventory=inventory(rows, status), reviews=reviews)
    if usage is not None:
        result.update(decisions=decisions, configuration=settings, follow=follow,
                      observation=_observation(usage, config, fresh, snap))
    return result


def _preview(args, explicit):
    from . import init_wizard

    root = Path(args.repo_dir).resolve(strict=True)
    if not root.is_dir() or resolve_main_checkout_dir(root) is not None:
        raise ValueError("请选择本地主检出目录")
    _, result = init_wizard.run_init(repo_dir=root, dry_run=True, interactive=False,
                                     config_path=args.config, config_explicit=explicit)
    registration = result.get("registration") or {}
    diagnostics = [item["name"] for item in result["doctor"]["checks"] if not item["ok"]]
    if not registration:
        diagnostics.append("origin")
    return {"binding": registration.get("status", "unknown"), "doctor_ok": result["doctor_ok"],
            "needs_answers": result["needs_answers"], "diagnostics": diagnostics, "wrote_files": result["wrote_files"]}


def cmd_workspace(args):
    explicit = args._config_explicit or bool(os.getenv("LOOP_CONFIG", "").strip())
    rc = 0
    with readonly_etag_cache_scope(persist_writes=False):
        if args.verb == "config-apply":
            from .desktop_apply import apply_preferences

            rc, payload = apply_preferences(lambda repos: _registry(args, repos),
                                            lambda: json.load(sys.stdin, object_pairs_hook=_unique_fields))
        else:
            payload = _preview(args, explicit) if args.verb == "init-preview" else _registry(args)
    print(json.dumps({"schema": SCHEMA, "engine_version": __version__, **payload}, ensure_ascii=False))
    return rc
