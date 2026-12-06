"""Git config/alias/follow-readonly helpers for `guard_git.py` (keeps modules compact and acyclic)."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping, Sequence

_GIT_CONFIG_KEY_ENV_RE = re.compile(r"^GIT_CONFIG_KEY_(\d+)$")

_GIT_NON_SHADOWABLE_BUILTINS = frozenset({
    "add", "am", "apply", "archive", "bisect", "blame", "branch", "bundle",
    "cat-file", "checkout", "cherry-pick", "clean", "clone", "commit", "config",
    "count-objects", "describe", "diff", "fetch", "filter-branch", "for-each-ref",
    "format-patch", "fsck", "gc", "grep", "init", "log", "ls-files", "ls-remote",
    "ls-tree", "merge", "merge-base", "mv", "name-rev", "notes", "prune", "pull",
    "push", "rebase", "reflog", "remote", "repack", "replace", "reset", "restore",
    "rev-list", "rev-parse", "revert", "rm", "send-email", "shortlog", "show",
    "stash", "status", "submodule", "switch", "symbolic-ref", "tag", "update-ref",
    "worktree",
})

_DANGEROUS_GIT_CONFIG_EXACT = frozenset({
    ("core", None, "hookspath"),
    ("core", None, "sshcommand"),
    ("core", None, "fsmonitor"),
    ("include", None, "path"),
    ("push", None, "default"),
    ("push", None, "followtags"),
})

_DANGEROUS_GIT_CONFIG_SECTIONS = frozenset({
    "alias", "include", "includeif", "core", "push", "remote",
})


def _split_git_config_key(key: str) -> tuple[str, str | None, str] | None:
    parts = key.strip().split(".")
    if len(parts) < 2:
        return None
    section, var = parts[0].lower(), parts[-1].lower()
    if not section or not var:
        return None
    subsection = ".".join(parts[1:-1]) if len(parts) > 2 else None
    return section, subsection, var


def extract_env_git_configs(env_map: Mapping[str, str]) -> list[tuple[str, str]]:
    """Extract `(key, value)` config overrides in native Git precedence order (`GIT_CONFIG_KEY_*` then `GIT_CONFIG_PARAMETERS`)."""
    entries: list[tuple[str, str]] = []

    raw_count = env_map.get("GIT_CONFIG_COUNT")
    parsed_count: int | None = None
    if raw_count is not None:
        try:
            cnt = int(raw_count.strip())
            if cnt >= 0:
                parsed_count = cnt
        except ValueError:
            parsed_count = None

    if parsed_count is not None:
        for idx in range(parsed_count):
            k = env_map.get(f"GIT_CONFIG_KEY_{idx}")
            if k:
                entries.append((k, env_map.get(f"GIT_CONFIG_VALUE_{idx}", "")))
    else:
        indexed: list[tuple[int, str]] = []
        for env_k, env_v in env_map.items():
            m = _GIT_CONFIG_KEY_ENV_RE.match(env_k)
            if m and env_v:
                indexed.append((int(m.group(1)), env_v))
        for idx, k in sorted(indexed):
            entries.append((k, env_map.get(f"GIT_CONFIG_VALUE_{idx}", "")))

    raw_params = env_map.get("GIT_CONFIG_PARAMETERS", "")
    if raw_params and raw_params.strip():
        try:
            parts = shlex.split(raw_params, posix=True)
        except ValueError:
            parts = raw_params.split()
        for item in parts:
            k, sep, v = item.partition("=")
            if k.strip():
                entries.append((k, v if sep else "true"))

    return entries


def inspect_git_aliases(
    all_configs: Sequence[tuple[str, str]],
    subcmd: str | None,
) -> tuple[bool, str, str, list[str] | None]:
    """Check inline/env `alias.*` overrides for `!` shell execution or subcommand alias expansion."""
    alias_map: dict[str, str] = {}
    for raw_k, raw_v in all_configs:
        key_clean = raw_k.strip()
        if not key_clean.lower().startswith("alias."):
            continue
        alias_name = key_clean[len("alias.") :].strip().lower()
        if not alias_name:
            continue
        if raw_v.lstrip().startswith("!"):
            return (
                False,
                f"拦截 Git 外壳别名动态执行（alias.{alias_name}=!...）",
                "禁止通过 Git shell alias 绕过守门，请直接执行明确的授权命令",
                None,
            )
        alias_map[alias_name] = raw_v

    if subcmd is not None:
        sub_low = subcmd.lower()
        if sub_low in alias_map and sub_low not in _GIT_NON_SHADOWABLE_BUILTINS:
            val = alias_map[sub_low].strip()
            if val:
                try:
                    expanded = shlex.split(val, posix=True)
                except ValueError:
                    expanded = val.split()
                if expanded:
                    return True, "", "", expanded
    return True, "", "", None


def _is_dangerous_git_config_key(raw_key: str) -> bool:
    parsed = _split_git_config_key(raw_key)
    if not parsed:
        return False
    sec, sub, var = parsed
    if (sec, sub, var) in _DANGEROUS_GIT_CONFIG_EXACT:
        return True
    if sec in {"alias", "includeif"}:
        return True
    if sec == "remote" and sub is not None and var in {"push", "mirror"}:
        return True
    return False


def _is_readonly_git_config(args: Sequence[str]) -> bool:
    write_flags = {
        "--set", "--add", "--replace-all", "--unset", "--unset-all",
        "--rename-section", "--remove-section", "-e", "--edit",
    }
    ro_flags = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
    info_flags = {"--show-origin", "--show-scope"}
    val_opts = {"-f", "--file", "--blob", "--type", "--default", "--value"}
    safe_ro_long_flags = {
        "--global", "--system", "--local", "--worktree",
        "--includes", "--no-includes", "--null", "--no-null", "--name-only", "--no-name-only",
        "--show-origin", "--no-show-origin", "--show-scope", "--no-show-scope",
        "--fixed-value", "--no-fixed-value", "--color", "--no-color",
        "--bool", "--int", "--bool-or-int", "--bool-or-str", "--path", "--expiry-date", "--no-type",
    }
    write_subcmds = {"set", "unset", "rename-section", "remove-section", "edit"}
    ro_subcmds = {"get", "list"}
    has_ro, has_info, has_unknown_flag, positionals, i, end_opts = False, False, False, [], 0, False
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
                        elif ch not in {"z"}:
                            has_unknown_flag = True
                    i += 2 if consumed_next else 1
                    continue
                if tok not in safe_ro_long_flags:
                    has_unknown_flag = True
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
    return has_ro or (not has_unknown_flag and ((has_info and len(positionals) <= 1) or len(positionals) == 1))


def evaluate_working_git_config_write(
    args: Sequence[str],
    *,
    effective_env: Mapping[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Block global/system/external-file, interactive edit, and high-risk key writes in working-session `git config`."""
    if _is_readonly_git_config(args):
        return True, "放行", ""

    val_opts = {"--blob", "--type", "--default", "--value", "--comment"}
    section_op = False
    has_explicit_local = False
    positionals: list[str] = []
    first_pre_dd_pos: str | None = None
    i, end_opts = 0, False
    while i < len(args):
        tok = args[i]
        if not end_opts and tok == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts:
            tok_name = tok.partition("=")[0]
            if tok == "-e" or (tok.startswith("--ed") and "--edit".startswith(tok)):
                return (
                    False,
                    f"工作会话禁止交互编辑 Git 配置（git config {tok}）",
                    "禁止通过交互编辑器修改 Git 配置，仅允许读取配置或直接设置常规本地键（如 user.name）",
                )
            if tok in {"--local", "--worktree"}:
                has_explicit_local = True
                i += 1
                continue
            if (tok.startswith("--glo") and "--global".startswith(tok)) or (
                tok.startswith("--sys") and "--system".startswith(tok)
            ):
                return (
                    False,
                    f"工作会话禁止写入全局/系统 Git 配置（git config {tok}）",
                    "仅允许读取配置或修改当前仓库的常规本地配置（如 user.name）",
                )
            if tok == "-f" or (tok_name.startswith("--fi") and "--file".startswith(tok_name)):
                return (
                    False,
                    "工作会话禁止写入外部 Git 配置文件（git config -f/--file）",
                    "仅允许读取配置或修改当前仓库的常规本地配置",
                )
            if (tok.startswith("--ren") and "--rename-section".startswith(tok)) or (
                tok.startswith("--rem") and "--remove-section".startswith(tok)
            ):
                section_op = True
                i += 1
                continue
            if tok in val_opts:
                i += 2 if i + 1 < len(args) else 1
                continue
            if any(tok.startswith(f"{o}=") for o in val_opts):
                i += 1
                continue
            if tok.startswith("-"):
                if not tok.startswith("--") and len(tok) > 1:
                    for ch in tok[1:]:
                        if ch == "f":
                            return (
                                False,
                                "工作会话禁止写入外部 Git 配置文件（git config -f/--file）",
                                "仅允许读取配置或修改当前仓库的常规本地配置",
                            )
                        if ch == "e":
                            return (
                                False,
                                f"工作会话禁止交互编辑 Git 配置（git config {tok}）",
                                "禁止通过交互编辑器修改 Git 配置，仅允许读取配置或直接设置常规本地键（如 user.name）",
                            )
                i += 1
                continue
            if first_pre_dd_pos is None:
                first_pre_dd_pos = tok.lower()
        positionals.append(tok)
        i += 1

    if first_pre_dd_pos == "edit":
        return (
            False,
            "工作会话禁止交互编辑 Git 配置（git config edit）",
            "禁止通过交互编辑器修改 Git 配置，仅允许读取配置或直接设置常规本地键（如 user.name）",
        )

    env_map = os.environ if effective_env is None else effective_env
    if not has_explicit_local and env_map.get("GIT_CONFIG"):
        return (
            False,
            "工作会话禁止通过 GIT_CONFIG 环境变量写入外部 Git 配置文件",
            "仅允许读取配置或修改当前仓库的常规本地配置（请勿通过 GIT_CONFIG 指定外部文件）",
        )

    write_subcmds = {"set", "unset", "rename-section", "remove-section", "edit"}
    key_positionals = positionals
    if first_pre_dd_pos in write_subcmds:
        if first_pre_dd_pos in {"rename-section", "remove-section"}:
            section_op = True
        key_positionals = positionals[1:]

    if section_op:
        for sec_arg in key_positionals[:2]:
            sec_name = sec_arg.strip().split(".", 1)[0].lower()
            if sec_name in _DANGEROUS_GIT_CONFIG_SECTIONS:
                return (
                    False,
                    f"工作会话禁止修改高危 Git 配置段（{sec_arg}）",
                    "禁止篡改 hooks/alias/include/push/remote 等安全相关配置",
                )
        return True, "放行", ""

    if key_positionals and _is_dangerous_git_config_key(key_positionals[0]):
        return (
            False,
            f"工作会话禁止修改高危 Git 配置键（{key_positionals[0]}）",
            "禁止修改 core.hooksPath/core.sshCommand/core.fsmonitor/alias.*/include.*/remote.*.push|mirror/push.default|followTags",
        )
    return True, "放行", ""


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
