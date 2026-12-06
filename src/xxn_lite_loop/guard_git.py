"""Read-only Git context resolution and `git` / `git push` guard evaluation."""

from __future__ import annotations

import ntpath
import os
import re
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace

from .guard_http import extract_host_from_url, is_loopback_host
from .paths import is_windows_style_path
from .schema import AUTO_CLOSE_RE

_GIT_GLOBAL_VALUE_OPTS = frozenset(
    {"--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_GIT_GLOBAL_BOOL_OPTS = frozenset({
    "-p", "--paginate", "-P", "--no-pager", "--bare",
    "--no-replace-objects", "--no-lazy-fetch", "--no-optional-locks", "--no-advice",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
    "--version", "-v", "--help", "-h", "--html-path", "--man-path", "--info-path",
})
_GIT_FOLLOW_READONLY_SUBCMDS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "rev-list", "describe",
    "ls-files", "ls-tree", "cat-file", "blame", "shortlog", "merge-base",
    "grep", "name-rev", "for-each-ref", "count-objects",
})


@dataclass(frozen=True)
class GitContext:
    is_git_repo: bool
    current_branch: str | None = None
    remote: str | None = None
    default_branch: str | None = None
    remote_mirror: bool = False
    push_follow_tags: bool = False
    remote_push_refspecs: tuple[str, ...] = ()
    push_default: str | None = None
    resolved_push_target: str | None = None
    remote_hosts: tuple[str, ...] = ()
    branch_merges: tuple[tuple[str, str], ...] = ()
    config_query_failed: bool = False
    branch_remotes: tuple[tuple[str, str], ...] | None = None  # None for legacy injected contexts


def parse_git_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in {"true", "yes", "on", "1"}:
        return True
    if low in {"false", "no", "off", "0", ""}:
        return False
    return None


def _split_git_config_key(key: str) -> tuple[str, str | None, str] | None:
    parts = key.strip().split(".")
    if len(parts) < 2:
        return None
    section, var = parts[0].lower(), parts[-1].lower()
    if not section or not var:
        return None
    subsection = ".".join(parts[1:-1]) if len(parts) > 2 else None
    return section, subsection, var


def _join_dir(base: str | None, target: str) -> str:
    if is_windows_style_path(target) or os.path.isabs(target):
        return target
    if base and is_windows_style_path(base):
        return ntpath.normpath(ntpath.join(base, target))
    origin = base if base else os.getcwd()
    return os.path.normpath(os.path.join(origin, target))


def _strip_refs_heads(ref: str) -> str:
    return ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref


def _apply_config_env(raw: str, env_map: Mapping[str, str], inline_configs: list[tuple[str, str]]) -> bool:
    key, sep, envvar = raw.rpartition("=")
    if not sep or not key.strip() or not envvar.strip():
        return False
    if envvar not in env_map:
        return False
    inline_configs.append((key, env_map[envvar]))
    return True


def parse_git_global_options(
    tokens: Sequence[str],
    *,
    base_cwd: str | None = None,
    effective_env: Mapping[str, str] | None = None,
) -> tuple[int, str | None, str | None, list[tuple[str, str]], list[str], bool, bool]:
    """Parse `git` global options before the subcommand."""
    repo_dir = base_cwd
    explicit_git_dir: str | None = None
    inline_configs: list[tuple[str, str]] = []
    extra_git_args: list[str] = []
    inline_config_error = False
    has_explicit_repo_target = False
    env_map: Mapping[str, str] = os.environ if effective_env is None else effective_env
    i, n = 1, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        if tok == "-C":
            has_explicit_repo_target = True
            if i + 1 < n:
                repo_dir = _join_dir(repo_dir, tokens[i + 1])
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("-C") and len(tok) > 2:
            has_explicit_repo_target = True
            repo_dir = _join_dir(repo_dir, tok[2:])
            i += 1
            continue
        if tok == "-c":
            if i + 1 < n:
                kv = tokens[i + 1]
                k, sep, v = kv.partition("=")
                inline_configs.append((k, v if sep else "true"))
                extra_git_args.extend(["-c", kv])
            else:
                inline_config_error = True
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("-c") and len(tok) > 2:
            kv = tok[2:]
            k, sep, v = kv.partition("=")
            inline_configs.append((k, v if sep else "true"))
            extra_git_args.extend(["-c", kv])
            i += 1
            continue
        if tok in _GIT_GLOBAL_VALUE_OPTS:
            if tok == "--git-dir":
                has_explicit_repo_target = True
            if i + 1 < n:
                if tok == "--git-dir":
                    explicit_git_dir = tokens[i + 1]
                elif tok == "--config-env":
                    if _apply_config_env(tokens[i + 1], env_map, inline_configs):
                        extra_git_args.append(f"--config-env={tokens[i + 1]}")
                    else:
                        inline_config_error = True
                i += 2
            else:
                inline_config_error = inline_config_error or tok == "--config-env"
                i += 1
            continue
        matched_eq = False
        for opt in (*_GIT_GLOBAL_VALUE_OPTS, "--exec-path", "--list-cmds"):
            prefix = f"{opt}="
            if tok.startswith(prefix):
                val = tok[len(prefix) :]
                if opt == "--git-dir":
                    has_explicit_repo_target, explicit_git_dir = True, val
                elif opt == "--config-env":
                    if _apply_config_env(val, env_map, inline_configs):
                        extra_git_args.append(f"--config-env={val}")
                    else:
                        inline_config_error = True
                i += 1
                matched_eq = True
                break
        if matched_eq or tok in _GIT_GLOBAL_BOOL_OPTS or tok == "--exec-path":
            if not matched_eq:
                i += 1
            continue
        i += 1
    return i, repo_dir, explicit_git_dir, inline_configs, extra_git_args, inline_config_error, has_explicit_repo_target


def _run_git_readonly(
    git_args: Sequence[str],
    *,
    repo_dir: str | None,
    explicit_git_dir: str | None,
    extra_git_args: Sequence[str] = (),
    env_override: Mapping[str, str] | None = None,
    ignore_env_git_dir: bool = False,
) -> tuple[int, str, str]:
    cmd = ["git"]
    if explicit_git_dir:
        cmd.extend(["--git-dir", explicit_git_dir])
    if extra_git_args:
        cmd.extend(extra_git_args)
    cmd.extend(["-c", "core.pager=cat", "-c", "core.fsmonitor=false"])
    cmd.extend(git_args)

    run_cwd: str | None = None
    if repo_dir:
        if os.path.isdir(repo_dir):
            run_cwd = repo_dir
        else:
            return -1, "", f"directory not found: {repo_dir}"

    source_env = os.environ if env_override is None else env_override
    config_key = "GIT_CONFIG"
    env = {
        key: value for key, value in source_env.items()
        if (key.upper() if os.name == "nt" else key) != config_key and not key.upper().startswith("GIT_TRACE")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_MESSAGES"] = "C"
    env["LANGUAGE"] = "C"
    if explicit_git_dir or ignore_env_git_dir:
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(k, None)

    try:
        proc = subprocess.run(
            cmd, cwd=run_cwd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _resolve_implicit_target(
    *,
    current_branch: str | None,
    remote: str | None,
    remote_hint: str | None,
    push_default: str | None,
    branch_merge: str | None,
    branch_remote: str | None,
    has_triangular_push_remote: bool,
) -> str | None:
    if not current_branch:
        return None
    mode = (push_default or "simple").strip().lower()
    if mode in {"matching", "nothing"}:
        return None
    if mode == "current":
        return current_branch
    if mode in {"upstream", "tracking"}:
        if not branch_merge or not branch_remote or remote != branch_remote:
            return None
        return _strip_refs_heads(branch_merge)
    if mode == "simple":
        if has_triangular_push_remote and remote and branch_remote and remote != branch_remote:
            return current_branch
        if not branch_merge:
            return None
        if remote_hint and branch_remote and remote_hint != branch_remote:
            return None
        merge_dst = _strip_refs_heads(branch_merge)
        if merge_dst == current_branch:
            return merge_dst
        return merge_dst if not merge_dst.startswith("loopwork/") else None
    return None


def _extract_inline_remote_overrides(
    inline_configs: Sequence[tuple[str, str]],
    current_branch: str | None,
) -> tuple[str | None, str | None, str | None]:
    branch_push_remote: str | None = None
    push_default_remote: str | None = None
    branch_remote: str | None = None
    for raw_k, raw_v in inline_configs:
        parsed = _split_git_config_key(raw_k)
        if not parsed:
            continue
        sec, sub, var = parsed
        val = raw_v.strip()
        if not val:
            continue
        if sec == "remote" and sub is None and var == "pushdefault":
            push_default_remote = val
        elif sec == "branch" and current_branch and sub == current_branch:
            if var == "pushremote":
                branch_push_remote = val
            elif var == "remote":
                branch_remote = val
    return branch_push_remote, push_default_remote, branch_remote


def resolve_git_context(
    repo_dir: str | None,
    explicit_git_dir: str | None = None,
    remote_hint: str | None = None,
    *,
    extra_git_args: Sequence[str] = (),
    env_override: Mapping[str, str] | None = None,
    ignore_env_git_dir: bool = False,
) -> GitContext:
    """Strictly read-only query of local Git repository config and push target metadata."""
    def _git_ro(args: Sequence[str]) -> tuple[int, str, str]:
        return _run_git_readonly(
            args, repo_dir=repo_dir, explicit_git_dir=explicit_git_dir,
            extra_git_args=extra_git_args, env_override=env_override, ignore_env_git_dir=ignore_env_git_dir,
        )

    query_failed = False

    def _cfg_get(key: str, *, bool_mode: bool = False) -> str | None:
        nonlocal query_failed
        args = ["config", "--null"]
        if bool_mode:
            args.append("--bool")
        rc_c, out_c, _ = _git_ro([*args, "--get", key])
        if rc_c not in (0, 1):
            query_failed = True
        return out_c.removesuffix("\0") if rc_c == 0 else None

    def _cfg_get_all(key: str) -> tuple[str, ...]:
        nonlocal query_failed
        rc_c, out_c, _ = _git_ro(["config", "--null", "--get-all", key])
        if rc_c not in (0, 1):
            query_failed = True
        return tuple(out_c.removesuffix("\0").split("\0")) if rc_c == 0 else ()

    rc_dir, _, err_dir = _git_ro(["rev-parse", "--git-dir"])
    if rc_dir != 0:
        if rc_dir != 128 or "not a git repository" not in err_dir.lower():
            return GitContext(is_git_repo=False, config_query_failed=True)
        if remote_hint is None and not extra_git_args:
            return GitContext(is_git_repo=False)
        remote = remote_hint or "origin"
        return GitContext(
            is_git_repo=False, remote=remote,
            remote_mirror=bool(parse_git_bool(_cfg_get(f"remote.{remote}.mirror", bool_mode=True))),
            push_follow_tags=bool(parse_git_bool(_cfg_get("push.followTags", bool_mode=True))),
            remote_push_refspecs=_cfg_get_all(f"remote.{remote}.push"),
            push_default=_cfg_get("push.default"), config_query_failed=query_failed,
        )

    rc_br, out_br, _ = _git_ro(["symbolic-ref", "--quiet", "--short", "HEAD"])
    if rc_br not in (0, 1):
        query_failed = True
    current_branch = out_br.strip() if rc_br == 0 and out_br.strip() else None

    hosts: set[str] = set()
    rc_rem, out_rem, _ = _git_ro(["remote", "-v"])
    if rc_rem != 0:
        query_failed = True
    else:
        for line in out_rem.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                h = extract_host_from_url(parts[1])
                if h and not is_loopback_host(h):
                    hosts.add(h)
    if remote_hint and ("://" in remote_hint or ":" in remote_hint):
        h_hint = extract_host_from_url(remote_hint)
        if h_hint and not is_loopback_host(h_hint):
            hosts.add(h_hint)

    def _cfg_branch_values(var: str) -> tuple[tuple[str, str], ...]:
        nonlocal query_failed
        rc, out, _ = _git_ro(["config", "--null", "--get-regexp", rf"^branch\..*\.{var}$"])
        if rc not in (0, 1):
            query_failed = True
        values: list[tuple[str, str]] = []
        if rc == 0:
            for entry in out.removesuffix("\0").split("\0"):
                key, _, val = entry.partition("\n")
                values.append((key[len("branch.") : -(len(var) + 1)], val))
        return tuple(values)

    branch_push_remote = _cfg_get(f"branch.{current_branch}.pushRemote") if current_branch else None
    global_push_default_remote = _cfg_get("remote.pushDefault")
    branch_remotes = _cfg_branch_values("remote")
    branch_merges = _cfg_branch_values("merge")
    branch_remote = dict(branch_remotes).get(current_branch) if current_branch else None
    current_merges = [merge for branch, merge in branch_merges if branch == current_branch]
    branch_merge = current_merges[0] if len(current_merges) == 1 else None

    has_triangular = bool(branch_push_remote or global_push_default_remote)
    effective_remote = remote_hint or branch_push_remote or global_push_default_remote or branch_remote
    if not effective_remote:
        rc_rl, out_rl, _ = _git_ro(["remote"])
        if rc_rl != 0:
            query_failed, effective_remote = True, "origin"
        else:
            configured_remotes = [line.strip() for line in out_rl.splitlines() if line.strip()]
            effective_remote = (
                "origin" if "origin" in configured_remotes
                else (configured_remotes[0] if len(configured_remotes) == 1 else "origin")
            )

    default_branch: str | None = None
    for cand_remote in dict.fromkeys(r for r in (effective_remote, "origin") if r):
        rc_dh, out_dh, _ = _git_ro(["symbolic-ref", "--quiet", "--short", f"refs/remotes/{cand_remote}/HEAD"])
        if rc_dh not in (0, 1):
            query_failed = True
            continue
        if rc_dh == 0 and out_dh.strip():
            raw_dh = out_dh.strip()
            prefix = f"{cand_remote}/"
            default_branch = raw_dh[len(prefix) :] if raw_dh.startswith(prefix) else raw_dh
            break

    mirror_val = parse_git_bool(_cfg_get(f"remote.{effective_remote}.mirror", bool_mode=True))
    follow_tags_val = parse_git_bool(_cfg_get("push.followTags", bool_mode=True))

    remote_push_refspecs = _cfg_get_all(f"remote.{effective_remote}.push")
    push_default_raw = _cfg_get("push.default")
    push_default = push_default_raw.lower() if push_default_raw else None

    resolved_target = _resolve_implicit_target(
        current_branch=current_branch, remote=effective_remote, remote_hint=remote_hint,
        push_default=push_default, branch_merge=branch_merge, branch_remote=branch_remote,
        has_triangular_push_remote=has_triangular,
    )
    if resolved_target is None and current_branch and (push_default or "simple") == "simple" and len(current_merges) <= 1:
        rc_p, out_p, _ = _git_ro(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}"])
        if rc_p == -1:
            query_failed = True
        elif rc_p == 0 and out_p.strip():
            push_ref, prefix = out_p.strip(), f"{effective_remote}/"
            if push_ref.startswith(prefix):
                candidate = push_ref[len(prefix) :]
                if candidate and (not branch_merge or _strip_refs_heads(branch_merge) == candidate):
                    resolved_target = candidate

    return GitContext(
        is_git_repo=True, current_branch=current_branch, remote=effective_remote,
        default_branch=default_branch, remote_mirror=bool(mirror_val),
        push_follow_tags=bool(follow_tags_val), remote_push_refspecs=remote_push_refspecs,
        push_default=push_default, resolved_push_target=resolved_target,
        remote_hosts=tuple(sorted(hosts)), branch_merges=branch_merges, branch_remotes=branch_remotes,
        config_query_failed=query_failed,
    )


def apply_inline_git_configs(
    ctx: GitContext,
    inline_configs: Sequence[tuple[str, str]],
    *,
    remote_hint: str | None = None,
) -> GitContext:
    """Overlay inline `git -c` / `--config-env` overrides onto a resolved GitContext."""
    if not inline_configs:
        return ctx

    remote = remote_hint or ctx.remote or "origin"
    remote_mirror = ctx.remote_mirror
    push_follow_tags = ctx.push_follow_tags
    remote_push_refspecs = list(ctx.remote_push_refspecs)
    push_default = ctx.push_default
    resolved_target = ctx.resolved_push_target
    hosts = set(ctx.remote_hosts)
    branch_merges_map = dict(ctx.branch_merges)
    branch_remotes = dict(ctx.branch_remotes or ())
    config_query_failed = ctx.config_query_failed
    inline_branch_merge: str | None = None
    inline_push_default_changed = False

    if not remote_hint:
        in_bpr, in_pdr, in_br = _extract_inline_remote_overrides(inline_configs, ctx.current_branch)
        if in_bpr or in_pdr or in_br:
            remote = in_bpr or in_pdr or in_br or remote

    for raw_k, raw_v in inline_configs:
        parsed = _split_git_config_key(raw_k)
        if not parsed:
            continue
        sec, sub, var = parsed
        if sec == "remote" and sub == remote and var == "mirror":
            b = parse_git_bool(raw_v)
            if b is None:
                config_query_failed = True
            else:
                remote_mirror = b
        elif sec == "push" and sub is None and var == "followtags":
            b = parse_git_bool(raw_v)
            if b is None:
                config_query_failed = True
            else:
                push_follow_tags = b
        elif sec == "remote" and sub == remote and var == "push":
            remote_push_refspecs.append(raw_v.strip())
        elif sec == "push" and sub is None and var == "default":
            push_default = raw_v.strip().lower() or None
            inline_push_default_changed = True
        elif sec == "branch" and sub and var == "merge":
            val = raw_v.strip()
            if val:
                branch_merges_map[sub] = val
            else:
                branch_merges_map.pop(sub, None)
            if ctx.current_branch and sub == ctx.current_branch:
                inline_branch_merge = val
        elif sec == "branch" and sub and var == "remote":
            branch_remotes[sub] = raw_v
        elif sec == "remote" and sub and var in {"url", "pushurl"}:
            h = extract_host_from_url(raw_v)
            if h and not is_loopback_host(h):
                hosts.add(h)

    if inline_push_default_changed or inline_branch_merge is not None:
        mode = (push_default or "simple").lower()
        if mode in {"matching", "nothing"}:
            resolved_target = None
        elif mode == "current":
            resolved_target = ctx.current_branch if ctx.is_git_repo else None
        elif inline_branch_merge is not None:
            resolved_target = _strip_refs_heads(inline_branch_merge) if inline_branch_merge else None

    return replace(
        ctx, remote=remote, remote_mirror=remote_mirror, push_follow_tags=push_follow_tags,
        remote_push_refspecs=tuple(remote_push_refspecs), push_default=push_default,
        resolved_push_target=resolved_target, remote_hosts=tuple(sorted(hosts)),
        branch_merges=tuple(sorted(branch_merges_map.items())), config_query_failed=config_query_failed,
        branch_remotes=tuple(branch_remotes.items()) if branch_remotes or ctx.branch_remotes is not None else None,
    )


def collect_protected_branches(
    *,
    git_ctx: GitContext | None = None,
    extra_protected_branches: Collection[str] | None = None,
) -> frozenset[str]:
    branches: set[str] = {"main", "master"}
    for item in os.environ.get("XXN_LOOP_PROTECTED_BRANCHES", "").split(","):
        if item.strip():
            branches.add(item.strip())
    for item in extra_protected_branches or ():
        if item.strip():
            branches.add(item.strip())
    if git_ctx and git_ctx.default_branch:
        branches.add(git_ctx.default_branch.strip())
    return frozenset(branches)


def _is_readonly_git_config(args: Sequence[str]) -> bool:
    write_flags = {
        "--set", "--add", "--replace-all", "--unset", "--unset-all",
        "--rename-section", "--remove-section", "-e", "--edit",
    }
    ro_flags = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
    info_flags = {"--show-origin", "--show-scope"}
    val_opts = {"-f", "--file", "--blob", "--type", "--default", "--value"}
    write_subcmds = {"set", "unset", "rename-section", "remove-section", "edit"}
    ro_subcmds = {"get", "list"}
    has_ro, has_info, positionals, i, end_opts = False, False, [], 0, False
    first_pre_dd_pos: str | None = None
    while i < len(args):
        tok = args[i]
        if not end_opts and tok == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts:
            if tok in write_flags or any(tok.startswith(f"{f}=") for f in write_flags if f.startswith("--")):
                return False
            if tok in ro_flags or tok.startswith("--get-"):
                has_ro = True
                i += 1
                continue
            if tok in info_flags:
                has_info = True
                i += 1
                continue
            if tok in val_opts:
                i += 2 if i + 1 < len(args) else 1
                continue
            if any(tok.startswith(f"{o}=") for o in val_opts if o.startswith("--")):
                i += 1
                continue
            if tok.startswith("-"):
                if not tok.startswith("--"):
                    consumed_next = False
                    for ci, ch in enumerate(tok[1:], start=1):
                        if ch == "f":
                            if ci == len(tok) - 1 and i + 1 < len(args):
                                consumed_next = True
                            break
                        if ch == "e":
                            return False
                        if ch == "l":
                            has_ro = True
                    i += 2 if consumed_next else 1
                    continue
                i += 1
                continue
            if first_pre_dd_pos is None:
                first_pre_dd_pos = tok.lower()
        positionals.append(tok)
        i += 1
    if not has_ro and first_pre_dd_pos in write_subcmds:
        return False
    if not has_ro and first_pre_dd_pos in ro_subcmds:
        return True
    return has_ro or (has_info and len(positionals) <= 1)


def _is_git_follow_conditional_readonly(sub: str, args: Sequence[str]) -> bool:
    if sub == "branch":
        write_flags = {
            "-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--move", "--copy",
            "--force", "--set-upstream-to", "--unset-upstream", "--edit-description",
            "--track", "--no-track", "--create-reflog",
        }
        value_ro = {"--sort", "--format", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
        is_list, positionals, i = False, [], 0
        while i < len(args):
            tok = args[i]
            if tok == "--":
                positionals.extend(args[i + 1 :])
                break
            if tok in write_flags or any(tok.startswith(f"{f}=") for f in write_flags if f.startswith("--")):
                return False
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                if any(ch in "dDmMcCf" for ch in tok[1:]):
                    return False
                if "l" in tok[1:]:
                    is_list = True
                i += 1
                continue
            if tok in {"--list", "-l"}:
                is_list = True
                i += 1
                continue
            if tok in value_ro:
                i += 2 if i + 1 < len(args) else 1
                continue
            if tok.startswith("--"):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        return is_list or len(positionals) == 0

    if sub == "tag":
        if not args:
            return True
        write_flags = {
            "-a", "--annotate", "-s", "--sign", "-u", "--local-user",
            "-d", "--delete", "-f", "--force", "-m", "--message", "-F", "--file", "-e", "--edit",
        }
        has_ro = False
        for tok in args:
            if tok in write_flags or any(tok.startswith(f"{f}=") for f in write_flags if f.startswith("--")):
                return False
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                if any(ch in "asudfmFe" for ch in tok[1:]):
                    return False
                if any(ch in "lv" for ch in tok[1:]):
                    has_ro = True
            elif tok in {"--list", "--verify"}:
                has_ro = True
        return has_ro

    if sub == "remote":
        if not args:
            return True
        non_flags = [t for t in args if not t.startswith("-")]
        if not non_flags:
            return all(t in {"-v", "--verbose"} for t in args)
        return non_flags[0].lower() in {"show", "get-url"}

    if sub == "reflog":
        reflog_write_subs = {"expire", "delete", "drop"}
        value_opts = {
            "-n", "--max-count", "--skip", "--since", "--after",
            "--until", "--before", "--format", "--pretty", "--grep",
        }
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--":
                return True
            if tok in value_opts:
                i += 2 if i + 1 < len(args) else 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            return tok.lower() not in reflog_write_subs
        return True

    if sub == "config":
        return _is_readonly_git_config(args)

    if sub == "stash":
        non_flags = [t for t in args if not t.startswith("-")]
        return bool(non_flags) and non_flags[0].lower() in {"list", "show"}

    return False


def _check_dst_branch(dst: str, protected: frozenset[str], *, context_label: str = "") -> tuple[bool, str, str]:
    suffix = f"（{context_label}{dst}）" if context_label else f"（{dst}）"
    if dst.startswith("refs/"):
        return False, f"拦截推送非分支引用{suffix}", "仅允许非强推推送到干活分支 loopwork/*"
    if dst in protected or dst.startswith("loop/"):
        return False, f"拦截直推保护分支/基线分支{suffix}", "禁止直推默认分支或 loop/* 基线分支，请推送到干活分支 loopwork/*"
    if not (dst.startswith("loopwork/") and len(dst) > len("loopwork/") and not dst.endswith("/") and ".." not in dst):
        return False, f"拦截推送到非干活分支{suffix}", "仅允许非强推推送到干活分支 loopwork/*"
    return True, "放行", ""


def _validate_push_refspec(
    spec: str,
    *,
    git_ctx: GitContext,
    protected: frozenset[str],
    remote_name: str | None,
    check_upstream: bool = False,
) -> tuple[bool, str, str]:
    s = spec.strip()
    if not s:
        return False, "拦截空 refspec 推送", "请显式指定非强推干活分支，如 git push origin HEAD:loopwork/..."
    if s.startswith("+"):
        return False, "拦截 git 强推（refspec '+' 强制更新）", "禁止强推，请正常提交推送到干活分支 loopwork/*"
    if s.startswith(":"):
        return False, f"拦截删除远端分支（空源 refspec {s}）", "禁止删除远端分支，请仅推送到干活分支 loopwork/*"
    if "*" in s:
        return False, f"拦截通配符 refspec 推送（{s}）", "禁止使用通配符批量推送，请显式指定干活分支 loopwork/*"

    push_mode = (git_ctx.push_default or "").lower()
    if check_upstream and ":" not in s and s != "HEAD" and push_mode in {"upstream", "tracking"}:
        if not git_ctx.is_git_repo:
            return False, f"push.default={push_mode} 下无法确认短 refspec 上游分支映射（非 Git 仓库），按 fail-closed 拦截", "请显式指定非强推干活分支，如 git push origin HEAD:refs/heads/loopwork/..."
        local_branch = _strip_refs_heads(s)
        mapped_by_remote = any(
            refspec.startswith(f"refs/heads/{local_branch}:") for refspec in git_ctx.remote_push_refspecs
        )
        if not mapped_by_remote:
            merges = [merge for branch, merge in git_ctx.branch_merges if branch == local_branch]
            if git_ctx.branch_remotes is None:
                needs_merge = True
            else:
                branch_remote = dict(git_ctx.branch_remotes).get(local_branch)
                needs_merge = branch_remote == remote_name
                # Git loads the upstream for any configured branch remote. An
                # explicit refspec can use it even when pushing to another remote.
                if not branch_remote:
                    merges = []
            if needs_merge and not merges and local_branch == git_ctx.current_branch and git_ctx.resolved_push_target:
                merges = [git_ctx.resolved_push_target]
            if (needs_merge and not merges) or merges == [""]:
                return False, f"无法确认 branch.{local_branch}.merge，按 fail-closed 拦截短 refspec 推送", "请显式指定非强推干活分支，如 git push origin HEAD:refs/heads/loopwork/..."
            if len(merges) == 1:
                ok, reason, hint = _check_dst_branch(
                    _strip_refs_heads(merges[0]), protected,
                    context_label=f"push.default={push_mode} 映射 branch.{local_branch}.merge -> ",
                )
                if not ok:
                    return False, reason, hint

    if ":" in s:
        src, dst_raw = s.split(":", 1)
        if not src:
            return False, f"拦截删除远端分支（空源 refspec {s}）", "禁止删除远端分支"
        if not dst_raw:
            return False, f"无法确认推送目标（空目标 refspec {s}）", "请显式指定干活分支，如 git push origin HEAD:loopwork/..."
    else:
        dst_raw = s

    if dst_raw == "HEAD":
        if not git_ctx.current_branch:
            return False, "无法确认 HEAD 当前分支，拦截推送", "无法确认推送目标，请显式指定非强推干活分支，如 git push origin HEAD:loopwork/..."
        dst = git_ctx.current_branch
    else:
        dst = dst_raw

    if dst.startswith("refs/heads/"):
        dst = dst[len("refs/heads/") :]
    elif remote_name and dst.startswith(f"refs/remotes/{remote_name}/"):
        dst = dst[len(f"refs/remotes/{remote_name}/") :]
    return _check_dst_branch(dst, protected)


def evaluate_git_command(
    tokens: Sequence[str],
    role: str | None,
    *,
    effective_cwd: str | None,
    env_git_dir: str | None,
    git_context_resolver: Callable[..., GitContext] | None,
    extra_protected_branches: Collection[str] | None,
    env_overrides: Mapping[str, str] | None = None,
    effective_env: Mapping[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Evaluate a `git` command against role read-only rules, AUTO_CLOSE_RE, and `git push` policy."""
    eff_env: Mapping[str, str] | None = (
        effective_env if effective_env is not None else ({**os.environ, **env_overrides} if env_overrides else None)
    )
    sub_idx, git_repo_dir, explicit_git_dir, inline_configs, extra_git_args, inline_config_error, has_explicit_repo_target = (
        parse_git_global_options(tokens, base_cwd=effective_cwd, effective_env=eff_env)
    )
    if explicit_git_dir is None:
        explicit_git_dir = env_git_dir
    if sub_idx >= len(tokens):
        return True, "放行", ""

    sub = tokens[sub_idx].lower()
    sub_args = list(tokens[sub_idx + 1 :])

    if role == "跟进":
        if sub not in _GIT_FOLLOW_READONLY_SUBCMDS and not _is_git_follow_conditional_readonly(sub, sub_args):
            return False, f"跟进会话禁止执行写 Git 命令（git {sub}）", "跟进会话只允许只读 Git 查询（status/log/diff/show 等），严禁修改仓库或推送代码"

    if sub in {"commit", "tag", "push"} and AUTO_CLOSE_RE.search(" ".join(sub_args)):
        return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"

    if sub != "push":
        return True, "放行", ""

    if role not in {"阶段", "修复"}:
        return False, f"{role or '未识别角色'}会话禁止执行 git push", "仅交付（阶段）或修复会话允许非强推推送到干活分支 loopwork/*"

    is_force = is_delete = False
    bulk_flag: str | None = None
    cli_follow_tags: bool | None = None
    repo_opt: str | None = None
    positionals: list[str] = []
    i, end_opts = 0, False
    while i < len(sub_args):
        tok = sub_args[i]
        if not end_opts and tok == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts and tok.startswith("-") and tok != "-":
            tl = tok.lower()
            if tl in {"-f", "--force", "--force-with-lease", "--force-if-includes"} or tl.startswith("--force-with-lease="):
                is_force = True
            elif tl in {"-d", "--delete"}:
                is_delete = True
            elif tl in {"--mirror", "--all", "--branches", "--prune", "--tags"} or tl.startswith("--branches="):
                bulk_flag = tl
            elif tl == "--follow-tags":
                cli_follow_tags = True
            elif tl == "--no-follow-tags":
                cli_follow_tags = False
            elif tok in {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}:
                if tok == "--repo" and i + 1 < len(sub_args):
                    repo_opt = sub_args[i + 1]
                i += 2 if i + 1 < len(sub_args) else 1
                continue
            elif tok.startswith("--repo="):
                repo_opt = tok.split("=", 1)[1]
            elif tok.startswith(("--push-option=", "--receive-pack=", "--exec=", "-o")):
                pass
            elif not tok.startswith("--") and len(tok) > 2:
                if "f" in tok[1:]:
                    is_force = True
                if "d" in tok[1:]:
                    is_delete = True
            i += 1
            continue
        positionals.append(tok)
        i += 1

    if is_force:
        return False, "拦截 git 强推（--force/-f/--force-with-lease/--force-if-includes）", "禁止强推，请正常提交推送到干活分支 loopwork/*"
    if is_delete:
        return False, "拦截删除远端分支（--delete/-d）", "禁止删除远端分支，请仅推送到干活分支 loopwork/*"
    if bulk_flag:
        return False, f"拦截批量/镜像/标签推送（{bulk_flag}）", "禁止使用批量/镜像/标签推送，请显式指定干活分支 loopwork/*"

    if repo_opt is not None:
        remote_hint: str | None = repo_opt
        explicit_refspecs = positionals
    elif len(positionals) == 0:
        remote_hint, explicit_refspecs = None, []
    elif len(positionals) == 1:
        if positionals[0].startswith(("+", ":")):
            return False, f"拦截危险 refspec（{positionals[0]}）", "禁止强推或删除远端分支"
        remote_hint, explicit_refspecs = positionals[0], []
    else:
        remote_hint, explicit_refspecs = positionals[0], positionals[1:]

    if git_context_resolver is None:
        git_ctx = resolve_git_context(
            git_repo_dir, explicit_git_dir, remote_hint,
            extra_git_args=extra_git_args, env_override=eff_env,
        )
    else:
        resolver_remote_hint = remote_hint
        if resolver_remote_hint is None:
            for k, v in inline_configs:
                if k.strip().lower() == "remote.pushdefault" and v.strip():
                    resolver_remote_hint = v.strip()
        base_ctx = git_context_resolver(git_repo_dir, explicit_git_dir, resolver_remote_hint)
        git_ctx = apply_inline_git_configs(base_ctx, inline_configs, remote_hint=remote_hint)

    if inline_config_error or git_ctx.config_query_failed:
        return False, "Git 仓库配置查询失败或 --config-env 非法，按 fail-closed 拦截 git push", "请确认目标仓库可访问、Git 配置正常且 --config-env 环境变量已设置后重试"
    active_env_git_dir = eff_env.get("GIT_DIR") if eff_env is not None else os.environ.get("GIT_DIR")
    if (has_explicit_repo_target or bool(env_git_dir) or bool(active_env_git_dir)) and not git_ctx.is_git_repo:
        return False, "显式指定的 -C/--git-dir/GIT_DIR 目标不是有效 Git 仓库，按 fail-closed 拦截 git push", "请确认目标仓库有效后再非强推推送到干活分支 loopwork/*"

    eff_remote = git_ctx.remote or remote_hint or "origin"
    if git_ctx.remote_mirror:
        return False, f"拦截镜像推送配置（remote.{eff_remote}.mirror=true）", "禁止启用 remote.<remote>.mirror=true，请关闭镜像配置后显式推送到干活分支 loopwork/*"

    effective_follow_tags = cli_follow_tags if cli_follow_tags is not None else git_ctx.push_follow_tags
    if effective_follow_tags:
        return False, "拦截跟随推送标签（push.followTags / --follow-tags）", "请关闭 push.followTags 或显式传入 --no-follow-tags 并写清干活分支 loopwork/*"

    protected = collect_protected_branches(git_ctx=git_ctx, extra_protected_branches=extra_protected_branches)

    if explicit_refspecs:
        if any(":" not in spec for spec in explicit_refspecs) and git_ctx.remote_push_refspecs:
            for map_spec in git_ctx.remote_push_refspecs:
                if not _validate_push_refspec(map_spec, git_ctx=git_ctx, protected=protected, remote_name=eff_remote)[0]:
                    return False, f"拦截无冒号 refspec 叠加危险 remote.{eff_remote}.push 映射（{map_spec}）", f"仓库存在 remote.{eff_remote}.push 映射，请显式指定 src:refs/heads/loopwork/... 或清理推送映射"
        for spec in explicit_refspecs:
            ok, reason, hint = _validate_push_refspec(
                spec, git_ctx=git_ctx, protected=protected, remote_name=eff_remote, check_upstream=True
            )
            if not ok:
                return False, reason, hint
        return True, "放行", ""

    if git_ctx.remote_push_refspecs:
        for spec in git_ctx.remote_push_refspecs:
            ok, reason, hint = _validate_push_refspec(spec, git_ctx=git_ctx, protected=protected, remote_name=eff_remote)
            if not ok:
                return False, reason, hint
        return True, "放行", ""

    if not git_ctx.is_git_repo:
        return False, "无法确认隐式 git push 推送目标（当前目录非 Git 仓库）", "无法确认推送目标，请显式指定非强推干活分支，如 git push origin HEAD:loopwork/..."
    if (git_ctx.push_default or "").lower() == "matching":
        return False, "拦截隐式推送（push.default=matching）", "无法确认推送目标，请显式指定非强推干活分支，如 git push origin HEAD:loopwork/..."
    if not git_ctx.resolved_push_target:
        return False, "无法确认隐式 git push 推送目标", "无法确认推送目标，请显式指定非强推干活分支，如 git push origin HEAD:loopwork/..."
    return _validate_push_refspec(
        git_ctx.resolved_push_target, git_ctx=git_ctx, protected=protected, remote_name=eff_remote
    )
