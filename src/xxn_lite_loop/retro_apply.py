"""5.11 deep retrospective strongly-bound approval manifest and 3-destination anti-escalation executor.

Enforces:
- Double-layer `XXN_LOOP_SESSION_ROOT` + `cwd` permission lock (`搭档` or outside `<loop_home>`);
- Canonical SHA-256 item fingerprint (`expected_item_sha256`) and full outbound envelope hash (`reviewed_redacted_sha256`);
- Strict All-or-Nothing preflight (0 local writes & 0 Forge writes until every approved item passes);
- 3 destination boundaries: personal config atomic update, engineering issue/new_loop_demand/branch_pr,
  and Loop-repo independent platform routing with 5-lock outbound redaction enforcement.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .action_recheck import fold_issue_for_command
from .commands_partner import cmd_new
from .config_schema import parse_preferences_yaml
from .design_validate import check_no_host_call_table
from .forge_factory import MultiRepoForge, _scope_env_for_host, parse_git_remote_url
from .forge_github import GitHubForge
from .forge_gitlab import GitLabForge
from .forge_http import _normalize_github_cli_host
from .paths import (
    _is_valid_abs_session_root_syntax,
    classify_loop_workdir,
    is_path_within_session_root,
)
from .retro_redact import (
    RedactConfig,
    RedactionBlockedError,
    _canonical_fs_path,
    _is_subpath,
    _patched_env,
    extract_sensitive_terms,
    load_redact_yaml_union,
    parse_redact_yaml_text,
    validate_out_dir_path,
    verify_redacted_for_outbound,
)
from .retro_report import ALLOWED_PERSONAL_TARGET_FILES, validate_retro_report
from .schema import ValidationError, active_loop_home, parse_markdown_frontmatter, validate_record
from .store import FakeForge, now_iso
from .write_log import WriteLogStore, resolve_write_log_store
from .write_ops import CommitStageError, _require_workdir_ctx

PROTECTED_BRANCH_NAMES: frozenset[str] = frozenset({"main", "master", "trunk", "develop"})
PROTECTED_BRANCH_PREFIXES: tuple[str, ...] = ("release/", "hotfix/")
_SAFE_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _safe_bundle_stem(item_id: str) -> str:
    if not _SAFE_ITEM_ID_RE.match(item_id) or ".." in item_id:
        raise ValidationError(f"建议项 id {item_id!r} 包含非法路径字符，禁止用于生成准备包文件名")
    return item_id


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def check_retro_apply_permission(
    *, cwd: str | None = None, env: Mapping[str, str] | None = None
) -> str:
    """Enforce double-layer `XXN_LOOP_SESSION_ROOT` + `cwd` lock for `loop retro apply`.
    Returns effective caller role (`"搭档"` or `"outside_loop_home"`).
    """
    with _patched_env(env):
        try:
            active_loop_home()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        env_map = os.environ
        eff_cwd = os.getcwd() if cwd is None else cwd

        if "XXN_LOOP_SESSION_ROOT" in env_map:
            if env_map.get("XXN_LOOP_HOME") == "":
                raise ValidationError("已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串，禁止执行 loop retro apply")
            raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
            if not _is_valid_abs_session_root_syntax(raw_sr):
                raise ValidationError(f"XXN_LOOP_SESSION_ROOT 语法非法，禁止执行 loop retro apply：{raw_sr!r}")
            sr_cls = classify_loop_workdir(raw_sr)
            if sr_cls.state != "outside_loop_home":
                if sr_cls.state != "valid_role" or sr_cls.context is None or sr_cls.context.role != "搭档":
                    role_label = sr_cls.context.role if sr_cls.context is not None else "未识别角色"
                    raise ValidationError(
                        f"受管会话（{role_label}）禁止执行 loop retro apply（即便已切换外部目录），仅搭档会话或 Loop 根目录外终端允许"
                    )
                cwd_cls = classify_loop_workdir(eff_cwd)
                if cwd_cls.state != "outside_loop_home":
                    if cwd_cls.state != "valid_role" or cwd_cls.context is None or cwd_cls.context.role != "搭档":
                        cwd_role = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
                        raise ValidationError(f"当前工作目录（{cwd_role}）不在搭档会话根目录下，禁止执行 loop retro apply")
                    ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_cls.context)
                    if not ok_sub:
                        raise ValidationError(err_msg)
                return "搭档"

        cwd_cls = classify_loop_workdir(eff_cwd)
        if cwd_cls.state == "outside_loop_home":
            return "outside_loop_home"
        if cwd_cls.state == "valid_role" and cwd_cls.context is not None and cwd_cls.context.role == "搭档":
            return "搭档"
        role_label = cwd_cls.context.role if cwd_cls.context is not None else "未识别角色"
        raise ValidationError(f"{role_label}目录禁止执行 loop retro apply，仅搭档会话或 Loop 根目录外终端允许")


def compute_item_fingerprint(
    plan_id: str,
    item: Mapping[str, Any],
    *,
    source_issues: Sequence[str] = (),
) -> str:
    """Compute canonical SHA-256 fingerprint binding plan_id, destination, delivery_mode, target, content, and source_issues."""
    dest = str(item.get("destination") or "")
    target = item.get("target") if isinstance(item.get("target"), Mapping) else {}
    payload: dict[str, Any] = {
        "plan_id": str(plan_id),
        "id": str(item.get("id") or ""),
        "destination": dest,
        "delivery_mode": str(item.get("delivery_mode") or ""),
        "target": dict(target),
        "proposal": str(item.get("proposal") or ""),
        "title": item.get("title"),
        "body": item.get("body"),
        "patch": item.get("patch"),
        "content": item.get("content"),
        "labels": list(item.get("labels")) if isinstance(item.get("labels"), list) else None,
        "outbound_title": item.get("outbound_title"),
        "outbound_body": item.get("outbound_body"),
        "counterexample_summary": item.get("counterexample_summary"),
    }
    if dest == "Loop":
        payload["source_issues"] = sorted(str(s) for s in source_issues)
    return _canonical_sha256(payload)


def compute_outbound_envelope_sha256(item: Mapping[str, Any], source_issues: Sequence[str]) -> str:
    """Compute canonical SHA-256 over the full Loop outbound envelope (routing target + sources + redacted payload)."""
    target = item.get("target") if isinstance(item.get("target"), Mapping) else {}
    envelope = {
        "forge_kind": str(target.get("forge_kind") or ""),
        "host": str(target.get("host") or ""),
        "loop_repo": str(target.get("loop_repo") or ""),
        "fork_repo": str(target.get("fork_repo") or ""),
        "head_branch": str(target.get("head_branch") or ""),
        "source_issues": sorted(str(s) for s in source_issues),
        "outbound_title": str(item.get("outbound_title") or ""),
        "outbound_body": str(item.get("outbound_body") or ""),
        "counterexample_summary": str(item.get("counterexample_summary") or ""),
    }
    return _canonical_sha256(envelope)


def _is_protected_branch(branch: str, config: Mapping[str, Any] | None = None, repo: str = "") -> bool:
    b = branch.strip()
    if not b:
        return True
    low = b.lower()
    if low in PROTECTED_BRANCH_NAMES or any(low.startswith(p) for p in PROTECTED_BRANCH_PREFIXES):
        return True
    if isinstance(config, Mapping):
        rcfg = (config.get("repos_config") or {}).get(repo) if isinstance(config.get("repos_config"), Mapping) else None
        if isinstance(rcfg, Mapping):
            prot = rcfg.get("protected_branches")
            if isinstance(prot, list) and b in {str(x) for x in prot}:
                return True
            default_br = rcfg.get("default_branch")
            if isinstance(default_br, str) and default_br.strip() and b == default_br.strip():
                return True
    return False


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(target_path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _config_repos(config: Mapping[str, Any]) -> list[Any]:
    repos = config.get("repos")
    if repos is None:
        return []
    if not isinstance(repos, list):
        raise ValidationError("配置字段 repos 必须为列表")
    return repos


def _allowed_business_repos(config: Mapping[str, Any], source_issues: Sequence[str]) -> set[str]:
    allowed: set[str] = set()
    for r in _config_repos(config):
        if isinstance(r, str) and r.strip():
            allowed.add(r.strip())
    rcfg = config.get("repos_config")
    if isinstance(rcfg, Mapping):
        for r in rcfg.keys():
            if isinstance(r, str) and r.strip():
                allowed.add(r.strip())
    for ref in source_issues:
        if "#" in ref:
            allowed.add(ref.rsplit("#", 1)[0].strip())
    return allowed


def _normalized_forge_host(kind: str, host: str) -> str:
    return (_normalize_github_cli_host(host) if kind == "github" else host.strip()).lower()


def _verify_engineering_forge_routing(
    forge: Any,
    target: Mapping[str, Any],
    *,
    config: Mapping[str, Any],
    source_issues: Sequence[str],
) -> tuple[str, str, str]:
    """Bind engineering target strictly to configured business repos and router write guards (never bypass MultiRepoForge)."""
    fk = str(target.get("forge_kind") or "").strip().lower()
    host = _normalized_forge_host(fk, str(target.get("host") or ""))
    repo = str(target.get("repo") or "").strip()

    allowed_repos = _allowed_business_repos(config, source_issues)
    if not allowed_repos or repo not in allowed_repos:
        raise ValidationError(
            f"工程去向目标仓 {repo!r} 不在已绑定的业务仓库集合 {sorted(allowed_repos)} 内，禁止越权写入其他仓（如公开 Loop 仓）"
        )
    if not host:
        raise ValidationError(f"工程去向目标仓 {repo!r} 缺少 target.host")

    if isinstance(forge, FakeForge):
        if fk != "fake":
            raise ValidationError(f"当前运行在 FakeForge，禁止对目标 forge_kind={fk!r} 写入")
        return fk, host, repo
    if fk == "fake":
        raise ValidationError("审批目标为 fake 平台，但当前未运行在 FakeForge，拒绝写入")

    if isinstance(forge, MultiRepoForge):
        if repo not in forge._repo_adapters:
            raise ValidationError(
                f"工程去向目标仓 {repo!r} 未在 MultiRepoForge 业务仓路由表中注册，拒绝回退到默认适配器"
            )
        forge._assert_write_owner_configured(repo, "create_issue")
        adapter = forge.adapter_for_repo(repo)
    else:
        adapter = forge

    if fk == "github":
        if not isinstance(adapter, GitHubForge):
            raise ValidationError(f"目标仓 {repo!r} 审批为 github，但当前适配器为 {type(adapter).__name__}，拒绝错发")
    elif fk == "gitlab":
        if not isinstance(adapter, GitLabForge):
            raise ValidationError(f"目标仓 {repo!r} 审批为 gitlab，但当前适配器为 {type(adapter).__name__}，拒绝错发")
    else:
        raise ValidationError(f"不支持的工程去向 forge_kind={fk!r}")

    client = getattr(adapter, "_client", None)
    actual_host = _normalized_forge_host(fk, str(getattr(client, "host", "") or ""))
    if actual_host != host:
        raise ValidationError(f"目标仓 {repo!r} 审批主机 {host!r} 与适配器主机 {actual_host!r} 不一致，拒绝写入")
    return fk, host, repo


def _resolve_repo_owner(forge: Any, repo: str, config: Mapping[str, Any]) -> str:
    """Resolve effective write owner for `repo` (honoring MultiRepoForge cross-repo target owner overrides)."""
    if isinstance(forge, MultiRepoForge):
        rt = forge._repo_targets.get(repo)
        if rt is not None and rt.owner:
            return str(rt.owner).strip()
    return str(config.get("owner") or "").strip()


def _validate_loop_platform_target(target: Mapping[str, Any], *, business_forge: Any) -> tuple[str, str]:
    """Shared platform/host guard for BOTH Loop `issue` and Loop `fork_pr` modes (normalizes GitHub host aliases)."""
    fk = str(target.get("forge_kind") or "").strip().lower()
    host = str(target.get("host") or "").strip()
    if not host:
        raise ValidationError("Loop 去向 target.host 不能为空")
    if fk == "fake":
        if isinstance(business_forge, FakeForge):
            return fk, host
        raise ValidationError("Loop 去向 target.forge_kind='fake' 仅允许在 FakeForge 测试态下使用")
    if fk != "github":
        raise ValidationError(f"Loop 去向仅支持公开 GitHub（或测试态 fake），拒绝 forge_kind={fk!r}")
    return fk, _normalize_github_cli_host(host)


def _resolve_independent_loop_forge(
    target: Mapping[str, Any],
    *,
    business_forge: Any,
    env: Mapping[str, str] | None = None,
    loop_forge_factory: Callable[[str, str], Any] | None = None,
) -> Any:
    """Resolve dedicated host-scoped Loop-repo Forge adapter; NEVER fall back to business MultiRepoForge._default_adapter."""
    fk, norm_host = _validate_loop_platform_target(target, business_forge=business_forge)
    if fk == "fake":
        return business_forge
    if loop_forge_factory is not None:
        return loop_forge_factory(fk, norm_host)
    scoped_env = _scope_env_for_host(env, kind="github", host=norm_host)
    for k in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "GITLAB_HOST"):
        scoped_env.pop(k, None)
    if norm_host.strip().lower() == "github.com":
        for k in ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST"):
            scoped_env.pop(k, None)
    return GitHubForge(host=norm_host, base_env=scoped_env)


def _preflight_personal_item(item: Mapping[str, Any], home_canon: Path) -> dict[str, Any]:
    target = item["target"]
    fname = str(target["file"])
    if fname not in ALLOWED_PERSONAL_TARGET_FILES:
        raise ValidationError(f"个人去向禁止写入 {fname!r}")
    raw_dest = home_canon / fname
    if raw_dest.is_symlink():
        raise ValidationError(f"个人配置文件禁止为符号链接：{raw_dest}")
    resolved_dest = _canonical_fs_path(raw_dest.parent) / raw_dest.name
    if not _is_subpath(resolved_dest, home_canon):
        raise ValidationError(f"个人配置路径发生符号链接逃逸：{raw_dest}")

    content = item.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValidationError(f"个人去向建议项 {item['id']!r} 缺少非空 content")
    parsed_redact: RedactConfig | None = None
    if fname == "preferences.yaml":
        parse_preferences_yaml(content, scope="personal", source_label=f"retro:{item['id']}:preferences.yaml")
    elif fname == "hints.md":
        violations = check_no_host_call_table(content)
        if violations:
            raise ValidationError(f"个人 hints.md 校验失败：{'; '.join(violations)}")
    elif fname == "redact.yaml":
        parsed_redact = parse_redact_yaml_text(content, source_label=f"retro:{item['id']}:redact.yaml")

    return {"dest_path": resolved_dest, "content": content, "redact_cfg": parsed_redact}


def _validate_engineering_issue_labels(raw_labels: Any, item_id: str) -> list[str]:
    if raw_labels is None:
        return []
    if not isinstance(raw_labels, list):
        raise ValidationError(f"工程 issue 项 {item_id!r} 的 labels 必须为字符串列表")
    cleaned: list[str] = []
    for raw in raw_labels:
        if not isinstance(raw, str) or not raw.strip():
            raise ValidationError(f"工程 issue 项 {item_id!r} 包含空标签：{raw!r}")
        if "," in raw or "\n" in raw or "\r" in raw:
            raise ValidationError(
                f"工程 issue 项 {item_id!r} 的标签 {raw!r} 禁止包含逗号或换行（防 GitLab 逗号拆分绕过 loop 标签禁令）"
            )
        lbl = raw.strip()
        low = lbl.lower()
        if low == "loop" or low.startswith("loop:"):
            raise ValidationError(f"工程普通 issue 项 {item_id!r} 禁止添加 loop 标签（发起新需求请走 new_loop_demand）")
        cleaned.append(lbl)
    return cleaned


def _validate_new_loop_demand_intake(body: str, repo: str, owner: str) -> None:
    # Match universal newline handling when cmd_new reads the temporary Markdown file.
    meta, _ = parse_markdown_frontmatter(body.replace("\r\n", "\n").replace("\r", "\n"))
    if "by" in meta:
        raise ValidationError("工程 new_loop_demand 正文 frontmatter 不允许手动填写 by（I5）")
    validate_record(
        {
            "v": 1, "kind": "intake", "key": meta.get("key") or "intake",
            "by": "搭档", "stage": "", "refs": [], "at": now_iso(),
            "owner": meta.get("owner", owner), "source": meta.get("source", "用户"),
            "repos": meta.get("repos", [repo]),
            "brought": meta.get(
                "brought", {"需求说明": "正文", "设计": "无", "测试期望": "无", "阶段拆分": "无"},
            ),
        },
        f"新建需求 {repo}",
    )


@contextmanager
def _new_loop_demand_workdir(cwd: str | None, env: Mapping[str, str] | None) -> Iterator[None]:
    prev_cwd = os.getcwd()
    with _patched_env(env):
        try:
            if cwd is not None:
                os.chdir(cwd)
            yield
        finally:
            if cwd is not None:
                os.chdir(prev_cwd)


def _preflight_engineering_item(
    item: Mapping[str, Any],
    approval_entry: Mapping[str, Any],
    *,
    forge: Any,
    config: Mapping[str, Any],
    write_log: WriteLogStore | None,
    source_issues: Sequence[str],
    caller_role: str,
    cwd: str | None,
    env: Mapping[str, str] | None,
    home_canon: Path,
    out_dir: str | Path | None,
    plan_id: str,
) -> dict[str, Any]:
    iid = str(item["id"])
    mode = str(item["delivery_mode"])
    target = item["target"]

    if mode == "issue":
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        if not title or not body:
            raise ValidationError(f"工程 issue 项 {iid!r} 必须提供非空 title 与 body")
        labels = _validate_engineering_issue_labels(item.get("labels"), iid)
        _, _, repo = _verify_engineering_forge_routing(forge, target, config=config, source_issues=source_issues)
        return {
            "repo": repo,
            "owner": _resolve_repo_owner(forge, repo, config),
            "title": title,
            "body": body,
            "labels": labels,
        }

    if mode == "new_loop_demand":
        if caller_role != "搭档":
            raise ValidationError(
                f"工程 new_loop_demand 项 {iid!r} 需写 intake，强制要求在搭档角色目录下执行，当前角色为 {caller_role!r}（I5）"
            )
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        if not title or not body:
            raise ValidationError(f"工程 new_loop_demand 项 {iid!r} 必须提供非空 title 与 body")
        eff_cwd = os.getcwd() if cwd is None else cwd
        if not Path(eff_cwd).is_dir():
            raise ValidationError(f"工程 new_loop_demand 项 {iid!r} 的工作目录 {eff_cwd!r} 不存在或不是目录")
        _, _, repo = _verify_engineering_forge_routing(forge, target, config=config, source_issues=source_issues)
        effective_owner = _resolve_repo_owner(forge, repo, config)
        main_owner = str(config.get("owner") or "").strip()
        if effective_owner != main_owner:
            raise ValidationError(
                f"新 Loop 需求台账单须建在与主配置 owner={main_owner!r} 一致的仓库，"
                f"请将跨 owner 子仓 {repo!r} 写入正文 frontmatter 的 repos 列表"
            )
        _validate_new_loop_demand_intake(body, repo, main_owner)
        with _new_loop_demand_workdir(cwd, env):
            cwd_ctx = _require_workdir_ctx(os.getcwd())
            if cwd_ctx.role != "搭档":
                raise ValidationError(
                    f"工程 new_loop_demand 项 {iid!r} 要求当前工作目录位于搭档角色目录内（I5），收到：{cwd_ctx.role!r}"
                )
            resolve_write_log_store(write_log, forge=forge).verify_writable()
        return {"repo": repo, "title": title, "body": body, "effective_config": {**config, "owner": main_owner}}

    if mode == "branch_pr":
        stem = _safe_bundle_stem(iid)
        if approval_entry.get("explicit_direct_edit_approved") is not True:
            raise ValidationError(
                f"工程 branch_pr 项 {iid!r} 必须由用户在审批单显式设置 explicit_direct_edit_approved=true"
            )
        fk, host, repo = _verify_engineering_forge_routing(forge, target, config=config, source_issues=source_issues)
        target_branch = str(target.get("target_branch") or "").strip()
        if _is_protected_branch(target_branch, config=config, repo=repo):
            raise ValidationError(
                f"工程 branch_pr 项 {iid!r} 禁止指向受保护主分支 {target_branch!r}"
            )
        bundle_dir = validate_out_dir_path(
            out_dir if out_dir is not None else (home_canon / "handoff" / f"retro-{plan_id}"),
            cwd=cwd,
            env=env,
        )
        bundle_doc = {
            "schema_version": 1,
            "plan_id": plan_id,
            "item_id": iid,
            "forge_kind": fk,
            "host": host,
            "repo": repo,
            "target_branch": target_branch,
            "proposal": item.get("proposal"),
            "patch": item.get("patch"),
            "title": item.get("title"),
            "body": item.get("body"),
            "instructions": "请由获授权开发会话在非主分支提交改动并发起标准 PR 审稿合入，严禁直推主分支。",
        }
        return {
            "bundle_path": bundle_dir / f"{stem}-branch-pr-bundle.json",
            "bundle_doc": bundle_doc,
            "target_branch": target_branch,
        }

    raise ValidationError(f"不支持的工程去向 delivery_mode={mode!r}")


def _preflight_loop_item(
    item: Mapping[str, Any],
    approval_entry: Mapping[str, Any],
    *,
    plan_source_issues: Sequence[str],
    cli_loop_repo: str | None,
    vocab: Any,
    business_forge: Any,
    env: Mapping[str, str] | None,
    cwd: str | None,
    loop_forge_factory: Callable[[str, str], Any] | None,
    home_canon: Path,
    out_dir: str | Path | None,
    plan_id: str,
) -> dict[str, Any]:
    iid = str(item["id"])
    mode = str(item["delivery_mode"])
    target = item["target"]
    loop_repo = str(target.get("loop_repo") or "").strip()

    # Shared platform & host lock for BOTH `issue` and `fork_pr`
    fk, host = _validate_loop_platform_target(target, business_forge=business_forge)

    if cli_loop_repo is not None and cli_loop_repo.strip() != loop_repo:
        raise ValidationError(
            f"CLI --loop-repo={cli_loop_repo!r} 与审批绑定目标 {loop_repo!r} 不一致，fail-closed 拒绝执行"
        )

    fork_repo = ""
    head_branch = ""
    if mode == "fork_pr":
        fork_repo = str(target.get("fork_repo") or "").strip()
        head_branch = str(target.get("head_branch") or "").strip()
        if not fork_repo or fork_repo.lower() == loop_repo.lower():
            raise ValidationError(
                f"Loop fork_pr 项 {iid!r} 的 fork_repo ({fork_repo!r}) 必须非空且不得等于上游 loop_repo ({loop_repo!r})"
            )
        if _is_protected_branch(head_branch):
            raise ValidationError(f"Loop fork_pr 项 {iid!r} 的 head_branch 禁止使用受保护主分支 {head_branch!r}")

    out_title = str(item.get("outbound_title") or "").strip()
    out_body = str(item.get("outbound_body") or "").strip()
    counterexample = str(item.get("counterexample_summary") or "").strip()
    if not out_title or not out_body:
        raise ValidationError(f"Loop 去向项 {iid!r} 必须提供非空 outbound_title 与 outbound_body")

    # Lock 3: Independent outbound redaction scan over full outbound payload (incl. counterexample_summary)
    combined = f"{out_title}\n\n{out_body}"
    if counterexample:
        combined = f"{combined}\n\n{counterexample}"
    check = verify_redacted_for_outbound(combined, vocab)
    if not check.ok:
        raise RedactionBlockedError(
            f"Loop 去向项 {iid!r} 出仓脱敏硬复检拦截（命中 {len(check.violations)} 项未脱敏内容）",
            violations=check.violations,
        )

    # Lock 4: Human review full-envelope SHA-256 lock
    if approval_entry.get("user_reviewed_redacted") is not True:
        raise ValidationError(f"Loop 去向项 {iid!r} 必须经用户过目脱敏全文并设置 user_reviewed_redacted=true")
    expected_env_sha = compute_outbound_envelope_sha256(item, plan_source_issues)
    actual_env_sha = str(approval_entry.get("reviewed_redacted_sha256") or "")
    if actual_env_sha != expected_env_sha:
        raise ValidationError(
            f"Loop 去向项 {iid!r} reviewed_redacted_sha256 失配（出仓目标/来源/正文任一变更须重新过目确认）"
        )

    # Lock 5: Independent platform routing & final prebuilt payload
    if mode == "issue":
        loop_adapter = _resolve_independent_loop_forge(
            target, business_forge=business_forge, env=env, loop_forge_factory=loop_forge_factory
        )
        final_body = out_body
        if counterexample and counterexample not in final_body:
            final_body = f"{final_body}\n\n## 脱敏反例摘要\n\n{counterexample}"
        return {
            "adapter": loop_adapter,
            "loop_repo": loop_repo,
            "title": out_title,
            "body": final_body,
            "envelope_sha256": expected_env_sha,
        }

    if mode == "fork_pr":
        stem = _safe_bundle_stem(iid)
        bundle_dir = validate_out_dir_path(
            out_dir if out_dir is not None else (home_canon / "handoff" / f"retro-loop-{plan_id}"),
            cwd=cwd,
            env=env,
        )
        bundle_doc = {
            "schema_version": 1,
            "plan_id": plan_id,
            "item_id": iid,
            "forge_kind": fk,
            "host": host,
            "loop_repo": loop_repo,
            "fork_repo": fork_repo,
            "head_branch": head_branch,
            "outbound_title": out_title,
            "outbound_body": out_body,
            "counterexample_summary": counterexample,
            "reviewed_redacted_sha256": expected_env_sha,
            "instructions": "请核对脱敏内容与已审批的平台/主机后，向个人 fork 非主分支提交并向 Loop 上游 main 提 PR，严禁直推上游 main。",
        }
        return {
            "bundle_path": bundle_dir / f"{stem}-fork-pr-bundle.json",
            "bundle_doc": bundle_doc,
            "fork_repo": fork_repo,
            "head_branch": head_branch,
        }

    raise ValidationError(f"Loop 去向不支持 delivery_mode={mode!r}")


def _verify_repo_dir_matches_slug(repo_dir: Path, expected_repo: str, *, forge: Any) -> None:
    """Verify `repo_dir` is the git worktree/repository root for `expected_repo` (prevents wrong-dir redact.yaml bypass)."""
    if not repo_dir.is_dir():
        raise ValidationError(f"来源仓 {expected_repo!r} 目录不存在或不是目录：{repo_dir}")
    top_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=False, timeout=5.0,
    )
    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        raise ValidationError(
            f"来源仓 {expected_repo!r} 目录 {repo_dir} 不是合法 Git 仓库根目录，无法信任 .xxn-loop/redact.yaml 校验，fail-closed 阻断"
        )
    if _canonical_fs_path(top_proc.stdout.strip()) != _canonical_fs_path(repo_dir):
        raise ValidationError(
            f"来源仓 {expected_repo!r} 目录 {repo_dir} 不是 Git 仓库根目录（应为 {top_proc.stdout.strip()}），fail-closed 阻断"
        )
    rem_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--get-regexp", r"^remote\..*\.url$"],
        capture_output=True, text=True, check=False, timeout=5.0,
    )
    if rem_proc.returncode != 0 or not rem_proc.stdout.strip():
        raise ValidationError(
            f"来源仓 {expected_repo!r} 目录 {repo_dir} 未配置任何 Git remote，无法校验仓库归属，fail-closed 阻断"
        )
    exp_low = expected_repo.strip().lower()
    exp_kind, exp_host = "", ""
    if not isinstance(forge, FakeForge):
        router = forge if isinstance(forge, MultiRepoForge) else None
        rt = router._repo_targets.get(expected_repo) if router else None
        if rt is not None:
            exp_kind, exp_host = rt.forge, _normalized_forge_host(rt.forge, rt.host)
        else:
            adapter = router.adapter_for_repo(expected_repo) if router else forge
            client = getattr(adapter, "_client", None)
            exp_kind = "github" if isinstance(adapter, GitHubForge) else "gitlab"
            exp_host = _normalized_forge_host(exp_kind, str(getattr(client, "host", "") or ""))
        if not exp_host:
            raise ValidationError(f"来源仓 {expected_repo!r} 缺少适配器主机，无法校验 Git remote")
    found_slugs: list[str] = []
    for line in rem_proc.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        url = parts[1].strip()
        parsed = parse_git_remote_url(url)
        if parsed is not None and parsed.repo:
            found_slugs.append(parsed.repo)
            if parsed.repo.lower() == exp_low:
                if not exp_host or _normalized_forge_host(exp_kind, parsed.host) == exp_host:
                    return
        elif not exp_host:
            norm_u = url.replace("\\", "/").rstrip("/")
            if norm_u.lower().endswith(f"/{exp_low}.git") or norm_u.lower().endswith(f"/{exp_low}"):
                return
    raise ValidationError(
        f"来源仓 {expected_repo!r} 映射目录 {repo_dir} 的 Git remote（{found_slugs}）与预期仓名/主机不匹配，fail-closed 阻断"
    )


def _load_loop_vocab_for_sources(
    source_issues: Sequence[str],
    *,
    cli_issues: Sequence[str] | set[str] | frozenset[str] | None,
    forge: Any,
    config: Mapping[str, Any],
    home_canon: Path,
    cwd: str | None,
    repo_dirs: Mapping[str, str | Path] | Sequence[str | Path] | None,
    redact_configs: Sequence[str | Path],
    extra_redact_configs: Sequence[RedactConfig] = (),
) -> Any:
    if not source_issues:
        raise ValidationError("Loop 去向必须绑定非空 source_issues")
    if (
        not isinstance(cli_issues, (list, tuple, set, frozenset))
        or any(not isinstance(ref, str) or not ref.strip() for ref in cli_issues)
        or {ref.strip() for ref in cli_issues} != set(source_issues)
    ):
        raise ValidationError(
            f"Loop 去向的 --issue 必须为非空字符串集合，并与计划 source_issues {sorted(set(source_issues))} 一致"
        )
    if not isinstance(repo_dirs, Mapping):
        raise ValidationError(
            "Loop 去向必须提供覆盖全部来源仓的 repo_dirs 映射（dict[repo, path]）以加载全部 .xxn-loop/redact.yaml，fail-closed 阻断出仓"
        )
    for repo, path in repo_dirs.items():
        if not isinstance(repo, str) or not repo.strip():
            raise ValidationError("Loop 去向的 repo_dirs 仓名必须为非空字符串")
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValidationError(f"来源仓 {repo!r} 的本地目录映射必须为非空字符串或 Path")
    owner = str(config.get("owner") or "")
    folded_issues = []
    involved_repos: set[str] = set()
    has_ro = hasattr(forge, "read_only")
    prev_ro = getattr(forge, "read_only", False) if has_ro else False
    if has_ro:
        forge.read_only = True
    try:
        for ref in source_issues:
            try:
                raw_iss = forge.get_issue(ref)
            except Exception as exc:
                raise ValidationError(f"无法读取来源需求 {ref!r}，fail-closed 阻断出仓：{exc}") from exc
            folded = fold_issue_for_command(raw_iss, owner, forge=forge, ignore_corrupt_log=True)
            folded_issues.append(folded)
            if raw_iss.get("repo"):
                involved_repos.add(str(raw_iss["repo"]))
            if folded.intake:
                for r in folded.intake.get("repos") or []:
                    if isinstance(r, str) and r.strip():
                        involved_repos.add(r.strip())
    finally:
        if has_ro:
            forge.read_only = prev_ro

    missing_repos = sorted(r for r in involved_repos if r not in repo_dirs)
    if missing_repos:
        raise ValidationError(
            f"缺少来源仓本地目录映射 {missing_repos}，无法加载全部来源仓 .xxn-loop/redact.yaml，fail-closed 阻断出仓"
        )
    eff_cwd = Path(os.getcwd() if cwd is None else cwd)
    resolved_repo_dirs: list[Path] = []
    for r in sorted(repo_dirs):
        raw_rp = Path(repo_dirs[r])
        abs_rp = raw_rp if raw_rp.is_absolute() else (eff_cwd / raw_rp)
        _verify_repo_dir_matches_slug(abs_rp, r, forge=forge)
        resolved_repo_dirs.append(abs_rp)

    redact_union = load_redact_yaml_union(
        loop_home=home_canon,
        repo_dirs=resolved_repo_dirs,
        extra_paths=redact_configs,
        extra_configs=extra_redact_configs,
    )
    return extract_sensitive_terms(folded_issues, config=config, redact_cfg=redact_union)


def apply_retro_plan(
    plan: Mapping[str, Any],
    approval: Mapping[str, Any],
    *,
    forge: Any,
    config: dict[str, Any],
    write_log: WriteLogStore | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    cli_issues: Sequence[str] | set[str] | frozenset[str] | None = None,
    repo_dirs: Mapping[str, str | Path] | Sequence[str | Path] = (),
    redact_configs: Sequence[str | Path] = (),
    cli_loop_repo: str | None = None,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
    loop_forge_factory: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Validate and apply user-approved retrospective recommendations with All-or-Nothing preflight."""
    caller_role = check_retro_apply_permission(cwd=cwd, env=env)
    _config_repos(config)
    with _patched_env(env):
        home_canon = _canonical_fs_path(active_loop_home())

    rep_res = validate_retro_report(plan)
    if not rep_res.ok:
        raise ValidationError(f"复盘建议计划校验失败：{'; '.join(rep_res.errors)}")

    if not isinstance(approval, Mapping):
        raise ValidationError("审批单顶层必须是对象")
    if approval.get("v") != 1 or isinstance(approval.get("v"), bool):
        raise ValidationError(f"审批单字段 v 必须为整数 1，收到 {approval.get('v')!r}")
    plan_id = str(plan["plan_id"])
    if str(approval.get("plan_id") or "") != plan_id:
        raise ValidationError(f"审批单 plan_id={approval.get('plan_id')!r} 与计划 {plan_id!r} 不一致")
    raw_app_items = approval.get("items")
    if not isinstance(raw_app_items, list):
        raise ValidationError("审批单 items 必须是列表")

    plan_items_by_id = {str(it["id"]).strip(): it for it in plan["items"]}
    source_issues = [str(s) for s in plan["source_issues"]]

    approved_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    skipped_ids: list[str] = []
    seen_app_ids: set[str] = set()
    for idx, app_it in enumerate(raw_app_items):
        if not isinstance(app_it, Mapping):
            raise ValidationError(f"approval.items[{idx}] 必须是对象")
        iid = str(app_it.get("id") or "").strip()
        if not iid or iid not in plan_items_by_id:
            raise ValidationError(f"approval.items[{idx}].id={iid!r} 未在计划中找到")
        if iid in seen_app_ids:
            raise ValidationError(f"审批单中存在重复项 id={iid!r}")
        seen_app_ids.add(iid)
        # Blueprint §2B: omitted `approved` or `approved: false` both skip cleanly; non-bool fails closed
        approved_flag = app_it.get("approved", False)
        if not isinstance(approved_flag, bool):
            raise ValidationError(f"审批项 {iid!r} 的 approved 必须是布尔值 true/false")
        if not approved_flag:
            skipped_ids.append(iid)
            continue
        plan_item = plan_items_by_id[iid]
        expected_fp = compute_item_fingerprint(plan_id, plan_item, source_issues=source_issues)
        actual_fp = str(app_it.get("expected_item_sha256") or "")
        if actual_fp != expected_fp:
            raise ValidationError(
                f"审批项 {iid!r} expected_item_sha256 失配（计划内容、目标仓/主机或来源已变化，须重新确认）"
            )
        approved_pairs.append((plan_item, app_it))

    # Phase 1: All-or-Nothing Preflight (STRICTLY 0 local file writes & 0 Forge writes)
    # When any Loop item is present, pre-validate approved `redact.yaml` items so they join the tighten-only
    # Loop union without preempting earlier Loop redaction errors (rc=2) with unrelated personal config errors (rc=1).
    has_loop_item = any(p_it["destination"] == "Loop" for p_it, _ in approved_pairs)
    redact_pre = (
        {
            idx: _preflight_personal_item(p_it, home_canon)
            for idx, (p_it, _) in enumerate(approved_pairs)
            if p_it["destination"] == "个人" and str((p_it.get("target") or {}).get("file") or "") == "redact.yaml"
        }
        if has_loop_item
        else {}
    )
    in_batch_redacts = [pre["redact_cfg"] for pre in redact_pre.values() if pre["redact_cfg"] is not None]
    loop_vocab = (
        _load_loop_vocab_for_sources(
            source_issues, cli_issues=cli_issues, forge=forge, config=config, home_canon=home_canon,
            cwd=cwd, repo_dirs=repo_dirs, redact_configs=redact_configs, extra_redact_configs=in_batch_redacts,
        )
        if has_loop_item
        else None
    )

    prepared: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for idx, (p_it, a_it) in enumerate(approved_pairs):
        dest = str(p_it["destination"])
        if dest == "无需改动":
            prepared.append((p_it, {"noop": True}))
        elif dest == "个人":
            prepared.append((p_it, redact_pre[idx] if idx in redact_pre else _preflight_personal_item(p_it, home_canon)))
        elif dest == "工程":
            prepared.append((p_it, _preflight_engineering_item(
                p_it, a_it, forge=forge, config=config, write_log=write_log, source_issues=source_issues,
                caller_role=caller_role, cwd=cwd, env=env, home_canon=home_canon, out_dir=out_dir, plan_id=plan_id,
            )))
        elif dest == "Loop":
            prepared.append((p_it, _preflight_loop_item(
                p_it, a_it, plan_source_issues=source_issues, cli_loop_repo=cli_loop_repo, vocab=loop_vocab,
                business_forge=forge, env=env, cwd=cwd, loop_forge_factory=loop_forge_factory,
                home_canon=home_canon, out_dir=out_dir, plan_id=plan_id,
            )))

    if dry_run:
        return {
            "schema_version": 1,
            "plan_id": plan_id,
            "dry_run": True,
            "preflight_ok": True,
            "approved_ids": [str(p["id"]) for p, _ in prepared],
            "skipped_ids": skipped_ids,
            "results": [
                {
                    "id": str(p["id"]),
                    "destination": str(p["destination"]),
                    "delivery_mode": str(p["delivery_mode"]),
                    "execution_status": "dry_run_ok",
                }
                for p, _ in prepared
            ],
        }

    # Phase 2: Execute only after 100% preflight passed
    results: list[dict[str, Any]] = []
    for p_it, ctx in prepared:
        iid = str(p_it["id"])
        dest = str(p_it["destination"])
        mode = str(p_it["delivery_mode"])

        if dest == "无需改动":
            results.append({"id": iid, "destination": dest, "delivery_mode": mode, "execution_status": "skipped"})
        elif dest == "个人":
            _atomic_write_text(ctx["dest_path"], ctx["content"])
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "path": str(ctx["dest_path"]),
                }
            )
        elif dest == "工程" and mode == "issue":
            # Keep `forge` router as sole write entrypoint so MultiRepoForge owner guards are never bypassed
            created = forge.create_issue(
                repo=ctx["repo"], title=ctx["title"], body=ctx["body"], assignee=ctx["owner"], labels=ctx["labels"],
            )
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": created.get("ref"), "url": created.get("url"),
                }
            )
        elif dest == "工程" and mode == "new_loop_demand":
            with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tf:
                tf.write(ctx["body"])
                tmp_md = tf.name
            try:
                with _new_loop_demand_workdir(cwd, env):
                    ns = argparse.Namespace(repo=ctx["repo"], title=ctx["title"], file=tmp_md)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        cmd_new(ns, forge, ctx["effective_config"], write_log=write_log)
                    payload = json.loads(buf.getvalue().strip())
            except CommitStageError as exc:
                # Preserve recovery contract & abort remaining batch items immediately
                exc.details = {**exc.details, "failed_item_id": iid, "completed_results": list(results)}
                raise
            finally:
                try:
                    os.unlink(tmp_md)
                except OSError:
                    pass
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": payload.get("issue"),
                    "intake_url": payload.get("intake_url"),
                }
            )
        elif dest == "工程" and mode == "branch_pr":
            _atomic_write_text(ctx["bundle_path"], json.dumps(ctx["bundle_doc"], ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(ctx["bundle_path"]),
                    "target_branch": ctx["target_branch"],
                }
            )
        elif dest == "Loop" and mode == "issue":
            created = ctx["adapter"].create_issue(
                repo=ctx["loop_repo"], title=ctx["title"], body=ctx["body"], assignee="", labels=[],
            )
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "applied", "issue": created.get("ref"), "url": created.get("url"),
                    "reviewed_redacted_sha256": ctx["envelope_sha256"],
                }
            )
        elif dest == "Loop" and mode == "fork_pr":
            _atomic_write_text(ctx["bundle_path"], json.dumps(ctx["bundle_doc"], ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(ctx["bundle_path"]),
                    "fork_repo": ctx["fork_repo"], "head_branch": ctx["head_branch"],
                }
            )

    return {
        "schema_version": 1,
        "plan_id": plan_id,
        "dry_run": False,
        "preflight_ok": True,
        "skipped_ids": skipped_ids,
        "results": results,
    }
