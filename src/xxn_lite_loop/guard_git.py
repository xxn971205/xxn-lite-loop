"""Read-only Git context resolution and `git` / `git push` guard evaluation."""

from __future__ import annotations

import dataclasses
import ntpath
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .forge_remote import parse_git_remote_url
from .guard_hook import GuardTimeoutError, defer_deadline_alarm, get_remaining_deadline_seconds
from .paths import is_windows_style_path
from .schema_core import AUTO_CLOSE_RE
from .session_context import classify_path_context
from .track_rules import RepoTracks

_GIT_GLOBAL_VALUE_OPTS = frozenset(
    {"--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_GIT_FOLLOW_READONLY_SUBCMDS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "rev-list", "describe",
    "ls-files", "ls-tree", "cat-file", "blame", "shortlog", "merge-base",
    "grep", "name-rev", "for-each-ref", "count-objects", "branch", "tag", "remote", "config",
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
    config_query_failed: bool = False
    git_dir: str | None = None
    origin_url: str | None = None
    configured_repo: str | None = None
    remotes: tuple[str, ...] = ()
    tracks: RepoTracks | None = None


def parse_git_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in {"true", "yes", "on", "1"}:
        return True
    if low in {"false", "no", "off", "0", ""}:
        return False
    return None


def _join_dir(base: str | None, target: str, *, physical: bool = False) -> str:
    if physical and (os.name == "nt" or not any(is_windows_style_path(p) for p in (base, target) if p)):
        return os.path.realpath(os.path.join(base or os.getcwd(), target))
    if is_windows_style_path(target) or os.path.isabs(target):
        return target
    if base and is_windows_style_path(base):
        return ntpath.normpath(ntpath.join(base, target))
    origin = base if base else os.getcwd()
    return os.path.normpath(os.path.join(origin, target))


def _strip_refs_heads(ref: str) -> str:
    return ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref


def parse_git_global_options(
    tokens: Sequence[str],
    *,
    base_cwd: str | None = None,
    aliases: dict[str, str] | None = None,
) -> tuple[int, str | None, str | None, bool]:
    """Parse `git` global options before the subcommand."""
    repo_dir = base_cwd
    explicit_git_dir: str | None = None
    has_explicit_repo_target = False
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
        if tok.startswith("-c"):
            if tok == "-c" and i + 1 < n:
                i += 1
                value = tokens[i]
            else:
                value = tok[2:]
            key, _, expansion = value.partition("=")
            if aliases is not None and key.strip().lower().startswith("alias."):
                aliases[key.strip()[6:].lower()] = expansion
            i += 1
            continue
        if tok in _GIT_GLOBAL_VALUE_OPTS:
            if tok == "--git-dir":
                has_explicit_repo_target = True
                if i + 1 < n:
                    explicit_git_dir = tokens[i + 1]
            i += 2 if i + 1 < n else 1
            continue
        if tok.startswith("--git-dir="):
            has_explicit_repo_target = True
            explicit_git_dir = tok.split("=", 1)[1]
            i += 1
            continue
        i += 1
    return i, repo_dir, explicit_git_dir, has_explicit_repo_target


def _run_git_readonly(
    git_args: Sequence[str],
    *,
    repo_dir: str | None,
    explicit_git_dir: str | None,
    env_override: Mapping[str, str] | None = None,
    ignore_env_git_dir: bool = False,
) -> tuple[int, str, str]:
    cmd = ["git"]
    if explicit_git_dir:
        cmd.extend(["--git-dir", explicit_git_dir])
    cmd.extend(["-c", "core.pager=cat", "-c", "core.fsmonitor=false"])
    cmd.extend(git_args)

    run_cwd: str | None = None
    if repo_dir:
        if os.path.isdir(repo_dir):
            run_cwd = repo_dir
        else:
            return -1, "", f"directory not found: {repo_dir}"

    source_env = os.environ if env_override is None else env_override
    env = {
        key: value for key, value in source_env.items()
        if (key.upper() if os.name == "nt" else key) != "GIT_CONFIG" and not key.upper().startswith("GIT_TRACE")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_MESSAGES"] = "C"
    env["LANGUAGE"] = "C"
    if explicit_git_dir or ignore_env_git_dir:
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(k, None)

    git_timeout = 3.0
    rem_deadline = get_remaining_deadline_seconds()
    if rem_deadline is not None:
        if rem_deadline <= 0:
            raise GuardTimeoutError("guard 内部截止时间已到，终止 git 查询")
        git_timeout = min(git_timeout, max(0.05, rem_deadline))

    # Outside the `try`: GuardTimeoutError is an OSError and must not be swallowed below.
    with defer_deadline_alarm():
        try:
            proc = subprocess.run(
                cmd, cwd=run_cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=git_timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            rem_after = get_remaining_deadline_seconds()
            if rem_after is not None and (rem_after <= 0 or git_timeout < 3.0):
                raise GuardTimeoutError(f"git 查询超过 guard 内部截止时间: {exc}") from exc
            return -1, "", str(exc)
        except OSError as exc:
            return -1, "", str(exc)
        return proc.returncode, proc.stdout, proc.stderr


def _parse_config_list(raw: str) -> dict[str, list[str]]:
    cfg: dict[str, list[str]] = {}
    if not raw:
        return cfg
    for entry in raw.removesuffix("\0").split("\0"):
        if not entry:
            continue
        key, _, val = entry.partition("\n")
        cfg.setdefault(key, []).append(val)
    return cfg


def _cfg_last(cfg: Mapping[str, list[str]], key: str) -> str | None:
    vals = cfg.get(key)
    return vals[-1] if vals else None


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


def resolve_git_context(
    repo_dir: str | None,
    explicit_git_dir: str | None = None,
    remote_hint: str | None = None,
    *,
    env_override: Mapping[str, str] | None = None,
    ignore_env_git_dir: bool = False,
    for_push: bool = True,
) -> GitContext:
    """Strictly read-only query of local Git repository branch, default branch, and implicit push target."""
    def _git_ro(args: Sequence[str]) -> tuple[int, str, str]:
        return _run_git_readonly(
            args, repo_dir=repo_dir, explicit_git_dir=explicit_git_dir,
            env_override=env_override, ignore_env_git_dir=ignore_env_git_dir,
        )

    rc_dir, out_dir, err_dir = _git_ro(["rev-parse", "--absolute-git-dir"])
    if rc_dir != 0:
        if rc_dir != 128 or "not a git repository" not in err_dir.lower():
            return GitContext(is_git_repo=False, config_query_failed=True)
        return GitContext(is_git_repo=False)

    query_failed = False
    rc_br, out_br, _ = _git_ro(["symbolic-ref", "--quiet", "--short", "HEAD"])
    if rc_br not in (0, 1):
        query_failed = True
    current_branch = out_br.strip() if rc_br == 0 and out_br.strip() else None

    rc_cfg, out_cfg, _ = _git_ro(["config", "--null", "--list"])
    if rc_cfg != 0:
        query_failed = True
        cfg: dict[str, list[str]] = {}
    else:
        cfg = _parse_config_list(out_cfg)

    context = GitContext(
        is_git_repo=True,
        current_branch=current_branch,
        git_dir=out_dir.strip(),
        origin_url=_cfg_last(cfg, "remote.origin.url"),
        configured_repo=_cfg_last(cfg, "xxn-loop.repo"),
        remotes=tuple(k[7:-4] for k in cfg if k.startswith("remote.") and k.endswith(".url")),
        config_query_failed=query_failed,
    )
    if not for_push:
        return context

    branch_push_remote = _cfg_last(cfg, f"branch.{current_branch}.pushremote") if current_branch else None
    global_push_default = _cfg_last(cfg, "remote.pushdefault")
    branch_remote = _cfg_last(cfg, f"branch.{current_branch}.remote") if current_branch else None
    branch_merges = cfg.get(f"branch.{current_branch}.merge", []) if current_branch else []
    branch_merge = branch_merges[0] if len(branch_merges) == 1 else None

    has_triangular = bool(branch_push_remote or global_push_default)
    effective_remote = remote_hint or branch_push_remote or global_push_default or branch_remote
    if not effective_remote:
        rc_rl, out_rl, _ = _git_ro(["remote"])
        if rc_rl != 0:
            query_failed, effective_remote = True, "origin"
        else:
            remotes = [line.strip() for line in out_rl.splitlines() if line.strip()]
            effective_remote = "origin" if "origin" in remotes else (remotes[0] if len(remotes) == 1 else "origin")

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

    mirror_val = parse_git_bool(_cfg_last(cfg, f"remote.{effective_remote}.mirror"))
    follow_tags_val = parse_git_bool(_cfg_last(cfg, "push.followtags"))
    remote_push_refspecs = tuple(cfg.get(f"remote.{effective_remote}.push", ()))
    push_default_raw = _cfg_last(cfg, "push.default")
    push_default = push_default_raw.lower() if push_default_raw else None

    # Resolve implicit push target via real-repo `@{push}` first, falling back to branch config.
    resolved_target: str | None = None
    if current_branch and len(branch_merges) <= 1:
        rc_p, out_p, _ = _git_ro(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}"])
        if rc_p == -1:
            query_failed = True
        elif rc_p == 0 and out_p.strip():
            push_ref, prefix = out_p.strip(), f"{effective_remote}/"
            if push_ref.startswith(prefix):
                candidate = push_ref[len(prefix) :]
                if candidate:
                    resolved_target = candidate

    if resolved_target is None:
        resolved_target = _resolve_implicit_target(
            current_branch=current_branch,
            remote=effective_remote,
            remote_hint=remote_hint,
            push_default=push_default,
            branch_merge=branch_merge,
            branch_remote=branch_remote,
            has_triangular_push_remote=has_triangular,
        )

    return dataclasses.replace(
        context,
        remote=effective_remote,
        default_branch=default_branch,
        remote_mirror=bool(mirror_val),
        push_follow_tags=bool(follow_tags_val),
        remote_push_refspecs=remote_push_refspecs,
        push_default=push_default,
        resolved_push_target=resolved_target,
        config_query_failed=query_failed,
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


def _check_dst_branch(
    dst: str, protected: frozenset[str], tracks: RepoTracks | None,
) -> tuple[bool, str, str]:
    if dst.startswith("refs/"):
        return False, f"拦截推送非分支引用（{dst}）", "仅允许非强推推送到干活分支 loopwork/*"
    if dst in protected or dst.startswith("loop/") or (tracks and tracks.protects(dst)):
        return False, f"拦截直推保护分支/基线分支（{dst}）", "禁止直推默认分支或 loop/* 基线分支，请推送到干活分支 loopwork/*"
    if not (dst.startswith("loopwork/") and len(dst) > len("loopwork/") and not dst.endswith("/") and ".." not in dst):
        return False, f"拦截推送到非干活分支（{dst}）", "仅允许非强推推送到干活分支 loopwork/*"
    return True, "放行", ""


def _validate_push_refspec(
    spec: str,
    *,
    git_ctx: GitContext,
    protected: frozenset[str],
    remote_name: str | None,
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
    return _check_dst_branch(dst, protected, git_ctx.tracks)


@dataclass(frozen=True)
class TrackConfig:
    repos: Mapping[str, RepoTracks]
    paths: Mapping[Path, str]
    session_root: str | None
    part_repo: str | None

    def for_target(self, ctx: GitContext, cwd: str | None) -> RepoTracks | None:
        root = Path(cwd or ".").resolve()
        if ctx.git_dir:
            git_dir = Path(ctx.git_dir).resolve()
            root = git_dir.parent if git_dir.name == ".git" else git_dir
            if (git_dir / "commondir").is_file() and (git_dir / "gitdir").is_file():
                pointer = (git_dir / "gitdir").read_text(encoding="utf-8").strip()
                root = (git_dir / pointer).resolve().parent

        target = classify_path_context(str(root))
        if target.kind == "corrupt_claim_marker":
            raise ValueError("目标工作树认领标记损坏")
        repo = None
        if target.worktree and target.worktree.worktree_root == str(root):
            repo = target.part_repo
            if not repo and target.main_checkout:
                repo = self.paths.get(Path(target.main_checkout))
        elif target.workdir_ctx and (not ctx.git_dir or root.name == target.workdir_ctx.repo_slug):
            repo = target.part_repo
        if not repo:
            repo = self.paths.get(root)
        if not repo:
            origin = parse_git_remote_url(ctx.origin_url) if ctx.origin_url else None
            repo = (origin.repo if origin else None) or ctx.configured_repo
        if not repo and self.session_root:
            session = Path(self.session_root).resolve()
            if root == session or (not ctx.git_dir and root.is_relative_to(session)):
                repo = self.part_repo
        return self.repos.get(repo.casefold()) if repo else None


_STRATEGY_OPTIONS = {"-s", "--strategy", "-X", "--strategy-option"}
_VALUE_OPTIONS = {
    "merge": _STRATEGY_OPTIONS | {"-m", "--message", "-F", "--file", "--cleanup", "--into-name"},
    "pull": _STRATEGY_OPTIONS | {
        "--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--upload-pack", "--server-option",
    },
    "rebase": _STRATEGY_OPTIONS | {"-x", "--exec"},
    "cherry-pick": {"-m", "--mainline", "--strategy", "-X", "--strategy-option", "--cleanup"},
    "reset": {"--pathspec-from-file"},
}


def _source_refs(sub: str, args: Sequence[str]) -> list[str]:
    refs = []
    tokens = iter(args)
    skip_remote = sub == "pull"
    options = True
    for token in tokens:
        if options and token.startswith("-") and token != "-":
            if token == "--":
                if sub == "reset":
                    break
                options = False
            elif sub == "rebase" and token.startswith("--onto="):
                refs.append(token.split("=", 1)[1])
            elif token in _VALUE_OPTIONS[sub]:
                next(tokens, None)
            continue
        if skip_remote:
            skip_remote = False
        elif sub == "pull":
            refs.append(token.removeprefix("+").split(":", 1)[0])
        else:
            refs.append(token)
            if sub == "reset":
                break
    return refs


def _reset_path(
    ref: str, args: Sequence[str], cwd: str | None, git_dir: str | None, env: Mapping[str, str] | None,
) -> bool:
    if any(opt in args for opt in ("--hard", "--soft", "--merge", "--keep", "--")):
        return False
    rc, _, _ = _run_git_readonly(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", ref],
        repo_dir=cwd, explicit_git_dir=git_dir, env_override=env,
    )
    if rc != 1:
        return False
    if (Path(cwd or ".") / ref).exists():
        return True
    rc, _, _ = _run_git_readonly(
        ["ls-files", "--error-unmatch", "--", ref],
        repo_dir=cwd, explicit_git_dir=git_dir, env_override=env,
    )
    return rc == 0


def _is_test_branch(ref: str, tracks: RepoTracks, remotes: tuple[str, ...]) -> bool:
    if ref.startswith("refs/heads/"):
        return tracks.is_test(_strip_refs_heads(ref))
    if ref.startswith("refs/remotes/"):
        return tracks.is_test(ref.removeprefix("refs/remotes/").partition("/")[2])
    if tracks.is_test(ref):
        return True
    if ref.startswith("heads/"):
        return tracks.is_test(ref.removeprefix("heads/"))
    if ref.startswith("remotes/"):
        return tracks.is_test(ref.removeprefix("remotes/").partition("/")[2])
    return any(
        ref.startswith(remote + "/") and tracks.is_test(ref[len(remote) + 1:])
        for remote in ("origin", *remotes)
    )


def _is_test_ref(ref: str, tracks: RepoTracks, remotes: tuple[str, ...]) -> bool:
    if ref.startswith("^"):
        return False
    included = ref.split("...", 1) if "..." in ref else [ref.rpartition("..")[2]]
    return any(
        _is_test_branch(re.split(r"[~^]|@\{", endpoint, maxsplit=1)[0], tracks, remotes)
        for endpoint in included
    )


def evaluate_git_command(
    tokens: Sequence[str],
    role: str | None,
    *,
    effective_cwd: str | None,
    env_git_dir: str | None,
    git_context_resolver: Callable[..., GitContext] | None,
    extra_protected_branches: Collection[str] | None,
    effective_env: Mapping[str, str] | None = None,
    load_tracks: Callable[[], TrackConfig | None] | None = None,
) -> tuple[bool, str, str]:
    """Evaluate a `git` command against role read-only rules, AUTO_CLOSE_RE, and `git push` policy."""
    aliases: dict[str, str] = {}
    sub_idx, git_repo_dir, explicit_git_dir, has_explicit_repo_target = parse_git_global_options(
        tokens, base_cwd=effective_cwd, aliases=aliases
    )
    if explicit_git_dir is None:
        explicit_git_dir = env_git_dir
    if sub_idx >= len(tokens):
        return True, "放行", ""

    sub = tokens[sub_idx].lower()
    sub_args = list(tokens[sub_idx + 1 :])

    # Git builtins take precedence over aliases. An alias cannot grant a read-only role new commands.
    if role == "跟进" and sub not in _GIT_FOLLOW_READONLY_SUBCMDS:
        return False, f"跟进会话禁止执行写 Git 命令（git {sub}）", "跟进会话只允许只读 Git 查询（status/log/diff/show 等），严禁修改仓库或推送代码"

    while sub in aliases and sub not in _GIT_FOLLOW_READONLY_SUBCMDS:
        if sub in _VALUE_OPTIONS or sub in {"push", "commit"}:
            return False, "禁止用临时别名覆盖受管 Git 命令", "请直接执行原命令"
        expansion = aliases.pop(sub)
        try:
            parts = shlex.split(expansion)
        except ValueError:
            parts = []
        if not parts or expansion.startswith("!") or parts[0].startswith("-"):
            return False, "无法静态检查 Git 临时别名", "请直接执行原命令"
        sub, sub_args = parts[0].lower(), parts[1:] + sub_args

    if sub in {"commit", "tag", "push"} and AUTO_CLOSE_RE.search(" ".join(sub_args)):
        return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"

    if sub != "push" and sub not in _VALUE_OPTIONS:
        return True, "放行", ""

    track_config = load_tracks() if load_tracks else None

    def resolve(remote: str | None) -> GitContext:
        if git_context_resolver is None:
            ctx = resolve_git_context(git_repo_dir, explicit_git_dir, remote,
                                      env_override=effective_env, for_push=sub == "push")
        else:
            ctx = git_context_resolver(git_repo_dir, explicit_git_dir, remote)
        if track_config:
            return dataclasses.replace(ctx, tracks=track_config.for_target(ctx, git_repo_dir))
        return ctx

    if sub != "push":
        refs = _source_refs(sub, sub_args) if track_config else []
        if not refs:
            return True, "放行", ""
        ctx = resolve(None)
        if ctx.config_query_failed:
            return False, "无法查询目标仓库轨道", "请确认目标仓库和 Git 配置正常"
        on_loop_branch = (ctx.current_branch or "").startswith(("loop/", "loopwork/"))
        if not ctx.tracks or (role not in {"阶段", "修复"} and not on_loop_branch):
            return True, "放行", ""
        for ref in refs:
            if not _is_test_ref(ref, ctx.tracks, ctx.remotes):
                continue
            if sub == "reset" and _reset_path(ref, sub_args, git_repo_dir, explicit_git_dir, effective_env):
                continue
            return False, f"拦截从测试轨道 {ref} 反向合入（git {sub}）", "请从起点或发布分支同步"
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

    git_ctx = resolve(remote_hint)
    if git_ctx.config_query_failed:
        return False, "Git 仓库配置查询失败，按 fail-closed 拦截 git push", "请确认目标仓库可访问且 Git 配置正常后重试"
    active_env_git_dir = effective_env.get("GIT_DIR") if effective_env is not None else os.environ.get("GIT_DIR")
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
            ok, reason, hint = _validate_push_refspec(spec, git_ctx=git_ctx, protected=protected, remote_name=eff_remote)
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
