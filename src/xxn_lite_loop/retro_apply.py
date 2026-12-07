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
import tempfile
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from .action_recheck import fold_issue_for_command
from .commands_partner import cmd_new
from .config_schema import parse_preferences_yaml
from .design_validate import check_no_host_call_table
from .forge_factory import MultiRepoForge
from .forge_github import GitHubForge
from .forge_gitlab import GitLabForge
from .paths import (
    _is_valid_abs_session_root_syntax,
    classify_loop_workdir,
    is_path_within_session_root,
)
from .retro_redact import (
    RedactionBlockedError,
    extract_sensitive_terms,
    load_redact_yaml_union,
    parse_redact_yaml_text,
    verify_redacted_for_outbound,
)
from .retro_report import ALLOWED_PERSONAL_TARGET_FILES, validate_retro_report
from .schema import ValidationError, active_loop_home, parse_markdown_frontmatter
from .store import FakeForge
from .write_log import WriteLogStore
from .write_ops import CommitStageError

PROTECTED_BRANCH_NAMES: frozenset[str] = frozenset({"main", "master", "trunk", "develop"})
PROTECTED_BRANCH_PREFIXES: tuple[str, ...] = ("release/", "hotfix/")
_SAFE_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _safe_bundle_stem(item_id: str) -> str:
    if not _SAFE_ITEM_ID_RE.match(item_id) or ".." in item_id:
        raise ValidationError(f"建议项 id {item_id!r} 包含非法路径字符，禁止用于生成准备包文件名")
    return item_id


@contextmanager
def _patched_env(env: Mapping[str, str] | None) -> Iterator[None]:
    if env is None:
        yield
        return
    prev = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(prev)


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


def _validate_out_dir(out_dir: str | Path, *, home_real: Path) -> Path:
    raw_p = Path(out_dir)
    if not str(out_dir).strip():
        raise ValidationError("--out-dir 不能为空")
    if raw_p.is_symlink():
        raise ValidationError(f"--out-dir 禁止指向符号链接：{out_dir}")
    cur = Path(os.path.normpath(os.path.abspath(str(raw_p))))
    while cur.parent != cur:
        if cur.is_symlink():
            try:
                Path(os.path.realpath(str(cur.parent))).relative_to(home_real)
                in_home_parent = True
            except ValueError:
                in_home_parent = False
            if in_home_parent:
                raise ValidationError(f"--out-dir 路径在 Loop 根目录内包含符号链接组件 {cur}，拒绝写入")
        cur = cur.parent
    resolved = Path(os.path.realpath(str(raw_p))) if raw_p.exists() else (Path(os.path.realpath(str(raw_p.parent))) / raw_p.name)
    if any(part.lower() == ".git" for part in resolved.parts):
        raise ValidationError(f"--out-dir 禁止指向 .git：{out_dir}")
    try:
        resolved.relative_to(home_real)
        in_home = True
    except ValueError:
        in_home = False
    if in_home:
        handoff_dir = home_real / "handoff"
        if handoff_dir.is_symlink():
            raise ValidationError("<loop_home>/handoff 禁止为符号链接，拒绝写入 --out-dir")
        handoff_real = Path(os.path.realpath(str(handoff_dir)))
        try:
            handoff_real.relative_to(home_real)
            resolved.relative_to(handoff_real)
        except ValueError as exc:
            raise ValidationError(
                f"<loop_home> 内的 --out-dir 仅允许位于 <loop_home>/handoff/ 下，收到：{out_dir}"
            ) from exc
    return resolved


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


def _verify_engineering_forge_routing(forge: Any, target: Mapping[str, Any]) -> Any:
    """Ensure engineering destination target (forge_kind, host, repo) matches the bound Forge adapter."""
    fk = str(target.get("forge_kind") or "").strip().lower()
    host = str(target.get("host") or "").strip().lower()
    repo = str(target.get("repo") or "").strip()

    if isinstance(forge, FakeForge):
        if fk != "fake":
            raise ValidationError(f"当前运行在 FakeForge，禁止对目标 forge_kind={fk!r} 写入")
        return forge
    if fk == "fake":
        raise ValidationError("审批目标为 fake 平台，但当前未运行在 FakeForge，拒绝写入")

    adapter = forge.adapter_for_repo(repo) if isinstance(forge, MultiRepoForge) else forge
    if fk == "github":
        if not isinstance(adapter, GitHubForge):
            raise ValidationError(f"目标仓 {repo!r} 审批为 github，但当前适配器为 {type(adapter).__name__}，拒绝错发")
    elif fk == "gitlab":
        if not isinstance(adapter, GitLabForge):
            raise ValidationError(f"目标仓 {repo!r} 审批为 gitlab，但当前适配器为 {type(adapter).__name__}，拒绝错发")
    else:
        raise ValidationError(f"不支持的工程去向 forge_kind={fk!r}")

    client = getattr(adapter, "_client", None)
    actual_host = str(getattr(client, "host", "") or "").strip().lower()
    if actual_host and host and actual_host != host:
        raise ValidationError(f"目标仓 {repo!r} 审批主机 {host!r} 与适配器主机 {actual_host!r} 不一致，拒绝写入")
    return adapter


def _resolve_independent_loop_forge(
    target: Mapping[str, Any],
    *,
    business_forge: Any,
    loop_forge_factory: Callable[[str, str], Any] | None = None,
) -> Any:
    """Resolve dedicated Loop-repo Forge adapter; NEVER fall back to business MultiRepoForge._default_adapter."""
    fk = str(target.get("forge_kind") or "").strip().lower()
    host = str(target.get("host") or "").strip()
    if fk == "fake":
        if isinstance(business_forge, FakeForge):
            return business_forge
        raise ValidationError("Loop 去向 target.forge_kind='fake' 仅允许在 FakeForge 测试态下使用")
    if fk != "github":
        raise ValidationError(f"Loop 去向仅支持公开 GitHub（或测试态 fake），拒绝 forge_kind={fk!r}")
    if loop_forge_factory is not None:
        return loop_forge_factory(fk, host)
    # Construct a brand-new standalone GitHubForge bound strictly to target host (never reusing business GitLab adapter)
    return GitHubForge(host=host)


def _preflight_personal_item(item: Mapping[str, Any], home_real: Path) -> dict[str, Any]:
    target = item["target"]
    fname = str(target["file"])
    if fname not in ALLOWED_PERSONAL_TARGET_FILES:
        raise ValidationError(f"个人去向禁止写入 {fname!r}")
    raw_dest = home_real / fname
    if raw_dest.is_symlink():
        raise ValidationError(f"个人配置文件禁止为符号链接：{raw_dest}")
    resolved_dest = Path(os.path.realpath(str(raw_dest.parent))) / raw_dest.name
    try:
        resolved_dest.relative_to(home_real)
    except ValueError as exc:
        raise ValidationError(f"个人配置路径发生符号链接逃逸：{raw_dest}") from exc

    content = item.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValidationError(f"个人去向建议项 {item['id']!r} 缺少非空 content")
    if fname == "preferences.yaml":
        parse_preferences_yaml(content, scope="personal", source_label=f"retro:{item['id']}:preferences.yaml")
    elif fname == "hints.md":
        violations = check_no_host_call_table(content)
        if violations:
            raise ValidationError(f"个人 hints.md 校验失败：{'; '.join(violations)}")
    elif fname == "redact.yaml":
        parse_redact_yaml_text(content, source_label=f"retro:{item['id']}:redact.yaml")

    return {"dest_path": resolved_dest, "content": content}


def _preflight_engineering_item(
    item: Mapping[str, Any],
    approval_entry: Mapping[str, Any],
    *,
    forge: Any,
    config: Mapping[str, Any],
    caller_role: str,
    home_real: Path,
    out_dir: str | Path | None,
    plan_id: str,
) -> dict[str, Any]:
    mode = str(item["delivery_mode"])
    target = item["target"]
    repo = str(target["repo"])

    if mode == "issue":
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        if not title or not body:
            raise ValidationError(f"工程 issue 项 {item['id']!r} 必须提供非空 title 与 body")
        labels = [str(x) for x in (item.get("labels") or [])] if isinstance(item.get("labels"), list) else []
        if any(lbl == "loop" or lbl.startswith("loop:") for lbl in labels):
            raise ValidationError(f"工程普通 issue 项 {item['id']!r} 禁止添加 loop 标签（发起新需求请走 new_loop_demand）")
        adapter = _verify_engineering_forge_routing(forge, target)
        return {"adapter": adapter, "repo": repo, "title": title, "body": body, "labels": labels}

    if mode == "new_loop_demand":
        if caller_role != "搭档":
            raise ValidationError(
                f"工程 new_loop_demand 项 {item['id']!r} 需写 intake，强制要求在搭档角色目录下执行，当前角色为 {caller_role!r}（I5）"
            )
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        if not title or not body:
            raise ValidationError(f"工程 new_loop_demand 项 {item['id']!r} 必须提供非空 title 与 body")
        meta, _ = parse_markdown_frontmatter(body)
        if "by" in meta:
            raise ValidationError("工程 new_loop_demand 正文 frontmatter 不允许手动填写 by（I5）")
        _verify_engineering_forge_routing(forge, target)
        return {"repo": repo, "title": title, "body": body}

    if mode == "branch_pr":
        _safe_bundle_stem(str(item["id"]))
        if approval_entry.get("explicit_direct_edit_approved") is not True:
            raise ValidationError(
                f"工程 branch_pr 项 {item['id']!r} 必须由用户在审批单显式设置 explicit_direct_edit_approved=true"
            )
        target_branch = str(target.get("target_branch") or "").strip()
        if _is_protected_branch(target_branch, config=config, repo=repo):
            raise ValidationError(
                f"工程 branch_pr 项 {item['id']!r} 禁止指向受保护主分支 {target_branch!r}"
            )
        bundle_dir = _validate_out_dir(
            out_dir if out_dir is not None else (home_real / "handoff" / f"retro-{plan_id}"),
            home_real=home_real,
        )
        return {"bundle_dir": bundle_dir, "repo": repo, "target_branch": target_branch}

    raise ValidationError(f"不支持的工程去向 delivery_mode={mode!r}")


def _preflight_loop_item(
    item: Mapping[str, Any],
    approval_entry: Mapping[str, Any],
    *,
    plan_source_issues: Sequence[str],
    cli_issues: Sequence[str] | None,
    cli_loop_repo: str | None,
    vocab: Any,
    business_forge: Any,
    loop_forge_factory: Callable[[str, str], Any] | None,
    home_real: Path,
    out_dir: str | Path | None,
    plan_id: str,
) -> dict[str, Any]:
    mode = str(item["delivery_mode"])
    target = item["target"]
    loop_repo = str(target.get("loop_repo") or "").strip()

    if cli_loop_repo is not None and cli_loop_repo.strip() != loop_repo:
        raise ValidationError(
            f"CLI --loop-repo={cli_loop_repo!r} 与审批绑定目标 {loop_repo!r} 不一致，fail-closed 拒绝执行"
        )
    if cli_issues is not None:
        if set(cli_issues) != set(plan_source_issues):
            raise ValidationError(
                f"CLI --issue 列表 {sorted(set(cli_issues))} 与计划 source_issues {sorted(set(plan_source_issues))} 不一致，fail-closed 拒绝执行"
            )

    if mode == "fork_pr":
        fork_repo = str(target.get("fork_repo") or "").strip()
        head_branch = str(target.get("head_branch") or "").strip()
        if not fork_repo or fork_repo.lower() == loop_repo.lower():
            raise ValidationError(
                f"Loop fork_pr 项 {item['id']!r} 的 fork_repo ({fork_repo!r}) 必须非空且不得等于上游 loop_repo ({loop_repo!r})"
            )
        if _is_protected_branch(head_branch):
            raise ValidationError(f"Loop fork_pr 项 {item['id']!r} 的 head_branch 禁止使用受保护主分支 {head_branch!r}")

    out_title = str(item.get("outbound_title") or "").strip()
    out_body = str(item.get("outbound_body") or "").strip()
    counterexample = str(item.get("counterexample_summary") or "").strip()
    if not out_title or not out_body:
        raise ValidationError(f"Loop 去向项 {item['id']!r} 必须提供非空 outbound_title 与 outbound_body")

    # Lock 3: Independent outbound redaction scan over full outbound payload (incl. counterexample_summary)
    combined = f"{out_title}\n\n{out_body}"
    if counterexample:
        combined = f"{combined}\n\n{counterexample}"
    check = verify_redacted_for_outbound(combined, vocab)
    if not check.ok:
        raise RedactionBlockedError(
            f"Loop 去向项 {item['id']!r} 出仓脱敏硬复检拦截（命中 {len(check.violations)} 项未脱敏内容）",
            violations=check.violations,
        )

    # Lock 4: Human review full-envelope SHA-256 lock
    if approval_entry.get("user_reviewed_redacted") is not True:
        raise ValidationError(f"Loop 去向项 {item['id']!r} 必须经用户过目脱敏全文并设置 user_reviewed_redacted=true")
    expected_env_sha = compute_outbound_envelope_sha256(item, plan_source_issues)
    actual_env_sha = str(approval_entry.get("reviewed_redacted_sha256") or "")
    if actual_env_sha != expected_env_sha:
        raise ValidationError(
            f"Loop 去向项 {item['id']!r} reviewed_redacted_sha256 失配（出仓目标/来源/正文任一变更须重新过目确认）"
        )

    # Lock 5: Independent platform routing
    if mode == "issue":
        loop_adapter = _resolve_independent_loop_forge(
            target, business_forge=business_forge, loop_forge_factory=loop_forge_factory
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
        _safe_bundle_stem(str(item["id"]))
        bundle_dir = _validate_out_dir(
            out_dir if out_dir is not None else (home_real / "handoff" / f"retro-loop-{plan_id}"),
            home_real=home_real,
        )
        return {
            "bundle_dir": bundle_dir,
            "loop_repo": loop_repo,
            "fork_repo": str(target.get("fork_repo") or ""),
            "head_branch": str(target.get("head_branch") or ""),
            "title": out_title,
            "body": out_body,
            "counterexample_summary": counterexample,
            "envelope_sha256": expected_env_sha,
        }

    raise ValidationError(f"Loop 去向不支持 delivery_mode={mode!r}")


def _load_loop_vocab_for_sources(
    source_issues: Sequence[str],
    *,
    forge: Any,
    config: Mapping[str, Any],
    home_real: Path,
    repo_dirs: Mapping[str, str | Path] | Sequence[str | Path],
    redact_configs: Sequence[str | Path],
) -> Any:
    if not source_issues:
        raise ValidationError("Loop 去向必须绑定非空 source_issues")
    owner = str(config["owner"])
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

    resolved_repo_dirs: list[str | Path] = []
    if isinstance(repo_dirs, Mapping):
        missing_repos = sorted(r for r in involved_repos if r not in repo_dirs)
        if missing_repos:
            raise ValidationError(
                f"缺少来源仓本地目录映射 {missing_repos}，无法加载全部来源仓 .xxn-loop/redact.yaml，fail-closed 阻断出仓"
            )
        resolved_repo_dirs.extend(repo_dirs[r] for r in sorted(repo_dirs.keys()))
    else:
        resolved_repo_dirs.extend(repo_dirs)

    redact_union = load_redact_yaml_union(
        loop_home=home_real,
        repo_dirs=resolved_repo_dirs,
        extra_paths=redact_configs,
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
    cli_issues: Sequence[str] | None = None,
    repo_dirs: Mapping[str, str | Path] | Sequence[str | Path] = (),
    redact_configs: Sequence[str | Path] = (),
    cli_loop_repo: str | None = None,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
    loop_forge_factory: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Validate and apply user-approved retrospective recommendations with All-or-Nothing preflight."""
    caller_role = check_retro_apply_permission(cwd=cwd, env=env)
    with _patched_env(env):
        home_real = Path(os.path.realpath(active_loop_home()))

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
        approved_flag = app_it.get("approved")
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

    # Build Loop redaction vocabulary once during preflight if any approved item targets Loop
    has_loop_item = any(p_it["destination"] == "Loop" for p_it, _ in approved_pairs)
    loop_vocab = (
        _load_loop_vocab_for_sources(
            source_issues,
            forge=forge,
            config=config,
            home_real=home_real,
            repo_dirs=repo_dirs,
            redact_configs=redact_configs,
        )
        if has_loop_item
        else None
    )

    # Phase 1: All-or-Nothing Preflight (STRICTLY 0 local file writes & 0 Forge writes)
    prepared: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for p_it, a_it in approved_pairs:
        dest = str(p_it["destination"])
        if dest == "无需改动":
            prepared.append((p_it, {"noop": True}))
        elif dest == "个人":
            prepared.append((p_it, _preflight_personal_item(p_it, home_real)))
        elif dest == "工程":
            prepared.append(
                (
                    p_it,
                    _preflight_engineering_item(
                        p_it, a_it, forge=forge, config=config, caller_role=caller_role,
                        home_real=home_real, out_dir=out_dir, plan_id=plan_id,
                    ),
                )
            )
        elif dest == "Loop":
            prepared.append(
                (
                    p_it,
                    _preflight_loop_item(
                        p_it, a_it, plan_source_issues=source_issues, cli_issues=cli_issues,
                        cli_loop_repo=cli_loop_repo, vocab=loop_vocab, business_forge=forge,
                        loop_forge_factory=loop_forge_factory, home_real=home_real,
                        out_dir=out_dir, plan_id=plan_id,
                    ),
                )
            )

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
    owner = str(config["owner"])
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
            created = ctx["adapter"].create_issue(
                repo=ctx["repo"], title=ctx["title"], body=ctx["body"], assignee=owner, labels=ctx["labels"],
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
            prev_cwd = os.getcwd()
            try:
                with _patched_env(env):
                    if cwd is not None:
                        os.chdir(cwd)
                    ns = argparse.Namespace(repo=ctx["repo"], title=ctx["title"], file=tmp_md)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        cmd_new(ns, forge, config, write_log=write_log)
                    payload = json.loads(buf.getvalue().strip())
            except CommitStageError as exc:
                # Preserve recovery contract & abort remaining batch items immediately
                exc.details = {**exc.details, "failed_item_id": iid, "completed_results": list(results)}
                raise
            finally:
                if cwd is not None:
                    os.chdir(prev_cwd)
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
            bundle_path = ctx["bundle_dir"] / f"{_safe_bundle_stem(iid)}-branch-pr-bundle.json"
            bundle_doc = {
                "schema_version": 1,
                "plan_id": plan_id,
                "item_id": iid,
                "repo": ctx["repo"],
                "target_branch": ctx["target_branch"],
                "proposal": p_it.get("proposal"),
                "patch": p_it.get("patch"),
                "title": p_it.get("title"),
                "body": p_it.get("body"),
                "instructions": "请由获授权开发会话在非主分支提交改动并发起标准 PR 审稿合入，严禁直推主分支。",
            }
            _atomic_write_text(bundle_path, json.dumps(bundle_doc, ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(bundle_path),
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
            bundle_path = ctx["bundle_dir"] / f"{_safe_bundle_stem(iid)}-fork-pr-bundle.json"
            bundle_doc = {
                "schema_version": 1,
                "plan_id": plan_id,
                "item_id": iid,
                "loop_repo": ctx["loop_repo"],
                "fork_repo": ctx["fork_repo"],
                "head_branch": ctx["head_branch"],
                "outbound_title": ctx["title"],
                "outbound_body": ctx["body"],
                "counterexample_summary": ctx["counterexample_summary"],
                "reviewed_redacted_sha256": ctx["envelope_sha256"],
                "instructions": "请核对脱敏内容后向个人 fork 非主分支提交并向 Loop 上游 main 提 PR，严禁直推上游 main。",
            }
            _atomic_write_text(bundle_path, json.dumps(bundle_doc, ensure_ascii=False, indent=2) + "\n")
            results.append(
                {
                    "id": iid, "destination": dest, "delivery_mode": mode,
                    "execution_status": "prepared_bundle", "bundle_path": str(bundle_path),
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
