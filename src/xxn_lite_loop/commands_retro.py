"""Thin CLI handlers for `loop retro` (5.11 deep retrospective: metrics, validate, redact, apply, notes)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from .http_etag_cache import readonly_etag_cache_scope
from . import forge_factory
from .action_recheck import fold_issue_for_command
from .claim_auth import normalize_claim_arg, resolve_unit_caller_context, verify_active_claim_for_attempt
from .claim_store import parse_local_claim_key
from .config_schema import normalize_repo_groups
from .engine import issue_lifecycle
from .repo_scope import resolve_repo_scope
from .host_sessions import FileHostSessionStore
from .retro_apply import _atomic_write_text, apply_retro_plan
from .retro_domains import forge_private_hosts
from .retro_metrics import (
    _readonly_forge_guard,
    _resolve_host_snapshot,
    aggregate_retro_metrics,
    collect_issue_retro_metrics,
)
from .retro_redact import (
    _canonical_fs_path,
    extract_sensitive_terms,
    load_redact_yaml_union,
    redact_text,
    validate_redact_out_path,
    verify_redacted_for_outbound,
)
from .retro_notes import add_retro_note, process_retro_notes
from .retro_watermark import select_ended, set_watermarks
from .retro_report import load_retro_report, validate_retro_report
from .paths import active_loop_home
from .schema import ValidationError
from .session_context import require_partner_or_outside_session
from .store import FakeForge
from .write_log import canonicalize_issue_ref
from .write_ops import load_config

__all__ = [
    "cmd_retro",
    "cmd_retro_metrics",
    "cmd_retro_validate",
    "cmd_retro_redact",
    "cmd_retro_apply",
    "cmd_retro_notes",
]


def _read_text_file(raw_path: str, *, label: str) -> str:
    p = Path(raw_path)
    if not p.is_file():
        raise ValidationError(f"{label} 文件不存在或不是普通文件：{raw_path}")
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"读取 {label} 文件失败：{raw_path}（{exc}）") from exc


def _split_repo_dir_arg(raw: str, *, cwd: Path, allow_mapping: bool) -> tuple[str | None, Path]:
    """Parse `--repo-dir` into `(explicit_repo_or_None, resolved_path)`.
    An existing bare directory (even if its relative path contains `=`, e.g. `checkouts/team=work`)
    is NEVER misread as a `<repo>=<path>` mapping.
    """
    s = raw.strip()
    if not s:
        raise ValidationError("--repo-dir 参数不能为空")
    raw_as_path = Path(s)
    cand_bare = raw_as_path if raw_as_path.is_absolute() else (cwd / raw_as_path)
    if cand_bare.is_dir():
        return None, cand_bare
    if "=" in s:
        left, right = s.split("=", 1)
        left_clean = left.strip()
        right_clean = right.strip()
        if (
            left_clean
            and "/" in left_clean
            and "\\" not in left_clean
            and not left_clean.startswith(("/", "."))
            and ":" not in left_clean
        ):
            if not right_clean:
                raise ValidationError(f"--repo-dir 映射 {raw!r} 缺少本地目录路径")
            rp = Path(right_clean)
            abs_rp = rp if rp.is_absolute() else (cwd / rp)
            if allow_mapping or abs_rp.is_dir():
                return (left_clean if allow_mapping else None), abs_rp
    return None, cand_bare


def _read_git_remote_slugs(repo_dir: Path, *, fallback_path_segments: bool = False) -> tuple[list[str], str | None]:
    """Read unique `owner/repo` slugs from `git config remote.*.url`, returning `(slugs, error_reason)`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "config", "--get-regexp", r"^remote\..*\.url$"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5.0,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [], f"exec_error:{exc}"
    if proc.returncode != 0 or not proc.stdout.strip():
        return [], "no_remote"
    slugs: list[str] = []
    seen_low: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        url = parts[1].strip()
        parsed = forge_factory.parse_git_remote_url(url)
        if parsed is not None and parsed.repo:
            low = parsed.repo.lower()
            if low not in seen_low:
                seen_low.add(low)
                slugs.append(parsed.repo)
            continue
        if fallback_path_segments:
            norm_u = url.replace("\\", "/").rstrip("/")
            if norm_u.endswith(".git"):
                norm_u = norm_u[:-4]
            segs = [seg for seg in norm_u.split("/") if seg]
            if len(segs) >= 2:
                cand = f"{segs[-2]}/{segs[-1]}"
                low = cand.lower()
                if low not in seen_low:
                    seen_low.add(low)
                    slugs.append(cand)
    return slugs, None


def _infer_repo_slugs_from_git_dir(repo_dir: Path) -> list[str]:
    if not repo_dir.is_dir():
        raise ValidationError(f"--repo-dir 目录不存在或不是目录：{repo_dir}")
    slugs, err = _read_git_remote_slugs(repo_dir, fallback_path_segments=True)
    if err is not None:
        if err.startswith("exec_error:"):
            raise ValidationError(
                f"读取 --repo-dir {repo_dir} 的 Git remote 失败：{err.removeprefix('exec_error:')}，请使用 --repo-dir <仓名>=<路径>"
            )
        raise ValidationError(
            f"无法从 --repo-dir {repo_dir} 推断仓库名（未检测到 Git remote），请使用 --repo-dir <仓名>=<路径>"
        )
    if not slugs:
        raise ValidationError(f"无法从 --repo-dir {repo_dir} 的 Git remote 解析仓库名，请显式传 --repo-dir <仓名>=<路径>")
    return slugs


def _parse_repo_dirs_for_apply(
    raw_args: list[str],
    *,
    cwd: Path,
    expected_repos: list[str] | tuple[str, ...] = (),
) -> dict[str, Path]:
    expected_by_lower = {r.strip().lower(): r.strip() for r in expected_repos if isinstance(r, str) and r.strip()}
    mapping: dict[str, Path] = {}
    for raw in raw_args:
        explicit_repo, abs_p = _split_repo_dir_arg(raw, cwd=cwd, allow_mapping=True)
        if explicit_repo is not None:
            if explicit_repo in mapping and _canonical_fs_path(mapping[explicit_repo]) != _canonical_fs_path(abs_p):
                raise ValidationError(f"--repo-dir 为仓库 {explicit_repo!r} 指定了冲突的目录路径")
            mapping[explicit_repo] = abs_p
        else:
            for slug in _infer_repo_slugs_from_git_dir(abs_p):
                canon_slug = expected_by_lower.get(slug.lower(), slug)
                if canon_slug in mapping and _canonical_fs_path(mapping[canon_slug]) != _canonical_fs_path(abs_p):
                    raise ValidationError(f"--repo-dir 为仓库 {canon_slug!r} 推断出冲突的目录路径")
                mapping[canon_slug] = abs_p
    return mapping


def _parse_repo_dirs_for_redact(raw_args: list[str], *, cwd: Path) -> list[Path]:
    return [_split_repo_dir_arg(raw, cwd=cwd, allow_mapping=False)[1] for raw in raw_args]


def _format_metrics_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    if "summary" in payload:
        s = payload["summary"]
        lines.append(f"跨需求复盘汇总（共 {s['issue_count']} 条需求）")
        q = s["quality_defects"]
        r = s["rework_rejections"]
        d = s["duration_bottlenecks"]
        c = s["cost_efficiency"]
        rcb = s.get("review_containment_balance") or {}
        lines.append(
            f"- 质量与缺陷：checks首过={q['checks_first_pass']['rate']}，"
            f"CI首过={q['ci_first_pass']['rate']}，阶段5逃逸={q['stage5_escape_count']}，"
            f"评审阻断={q['total_review_blocking']}"
        )
        lines.append(
            f"- 返工与打回：裁决={r['ruling_count']}，改设计重审={r['design_reconfirm_count']}"
        )
        db = d.get("duration_breakdown") or {}
        ctrl_d = db.get("控制面调度") or {}
        lines.append(
            f"- 耗时与瓶颈：端到端={d['e2e_duration_seconds']}s，人工等待={d['gate_wait_seconds']}s，"
            f"超3天等待={d['long_waits_over_3d_count']}，巡检有效率={d['patrol_effectiveness']['rate']}，"
            f"控制面活跃={ctrl_d.get('active_seconds', '未提供')}s/静默空窗={ctrl_d.get('silent_idle_seconds', '未提供')}s"
        )
        cb = c.get("cost_breakdown") or {}
        lines.append(
            f"- 成本与效率：会话数={c['sessions_started']}，"
            f"无效尝试比={c['wasted_attempt_ratio']['rate']}，"
            f"turns={c['turns']['total']}，tokens={c['tokens']['total']}，cost={c['cost']['total']}，"
            f"三分账(有效交付/审稿返工/控制面)="
            f"{(cb.get('有效交付') or {}).get('cost_usd', '未提供')}/"
            f"{(cb.get('审稿返工') or {}).get('cost_usd', '未提供')}/"
            f"{(cb.get('控制面') or {}).get('cost_usd', '未提供')}"
        )
        if rcb:
            under = rcb.get("under_containment_signals") or {}
            over = rcb.get("over_containment_signals") or {}
            lines.append(
                f"- 审稿遏制平衡：遏制不足(R2+/返工阻塞轮={under.get('r2_or_rework_blocking_rounds', 0)}，"
                f"裁决率={(under.get('ruling_rate') or {}).get('rate', '未提供')}，"
                f"放行占比={(under.get('override_pass_ratio') or {}).get('rate', '未提供')})；"
                f"过度遏制(阶段4/合入后漏网={over.get('total_escaped_defects', 0)}，"
                f"normal_entry_contract_miss={over.get('normal_entry_contract_miss_count', '未提供')})"
            )
        return "\n".join(lines)
    lines.append(f"单需求复盘指标：{payload.get('issue')}")
    q = payload["quality_defects"]
    r = payload["rework_rejections"]
    d = payload["duration_bottlenecks"]
    c = payload["cost_efficiency"]
    rcb = payload.get("review_containment_balance") or {}
    lines.append(
        f"- 质量与缺陷：checks首过={q['checks_first_pass']['rate']}，"
        f"CI首过={q['ci_first_pass']['rate']}，阶段5逃逸={q['stage5_escape_count']}，"
        f"评审阻断={q['total_review_blocking']}"
    )
    lines.append(
        f"- 返工与打回：重开>=2单元={len(r['reopen_ge_2_units'])}，"
        f"改设计重审={r['design_reconfirm_count']}，排除作废={payload['excluded_void_count']}"
    )
    db = d.get("duration_breakdown") or {}
    ctrl_d = db.get("控制面调度") or {}
    lines.append(
        f"- 耗时与瓶颈：端到端={d['e2e_duration_seconds']}s，人工等待={d['gate_wait_seconds']}s，"
        f"控制面活跃={ctrl_d.get('active_seconds', '未提供')}s/静默空窗={ctrl_d.get('silent_idle_seconds', '未提供')}s"
    )
    cb = c.get("cost_breakdown") or {}
    lines.append(
        f"- 成本与效率：会话数={c['sessions_started']}，"
        f"turns={c['turns']['total']}，tokens={c['tokens']['total']}，cost={c['cost']['total']}，"
        f"三分账(有效交付/审稿返工/控制面)="
        f"{(cb.get('有效交付') or {}).get('cost_usd', '未提供')}/"
        f"{(cb.get('审稿返工') or {}).get('cost_usd', '未提供')}/"
        f"{(cb.get('控制面') or {}).get('cost_usd', '未提供')}"
    )
    if rcb:
        under = rcb.get("under_containment_signals") or {}
        over = rcb.get("over_containment_signals") or {}
        lines.append(
            f"- 审稿遏制平衡：遏制不足(R2+/返工阻塞轮={under.get('r2_or_rework_blocking_rounds', 0)}，"
            f"裁决率={(under.get('ruling_rate') or {}).get('rate', '未提供')}，"
            f"放行占比={(under.get('override_pass_ratio') or {}).get('rate', '未提供')})；"
            f"过度遏制(阶段4/合入后漏网={over.get('total_escaped_defects', 0)}，"
            f"normal_entry_contract_miss={over.get('normal_entry_contract_miss_count', '未提供')})"
        )
    return "\n".join(lines)


def _clean_issue_args(raw_values: Any) -> list[str]:
    out: list[str] = []
    for raw in raw_values or ():
        if not isinstance(raw, str) or not raw.strip():
            raise ValidationError("--issue 参数不能为空")
        out.append(raw.strip())
    return out


@readonly_etag_cache_scope()
def cmd_retro_metrics(args: argparse.Namespace, *, runtime_builder: Callable[[argparse.Namespace], Any]) -> int:
    raw_issues = _clean_issue_args(getattr(args, "issue", None))
    all_ended = bool(getattr(args, "all_ended", False))
    since = _clean_issue_args(getattr(args, "since_issue", None))
    use_watermark = bool(getattr(args, "since_watermark", False))
    if (since or use_watermark) and (raw_issues or not all_ended or (since and use_watermark)):
        raise ValidationError("增量盘点须单独搭配 --all-ended，--since-issue 与 --since-watermark 互斥")
    if not raw_issues and not all_ended:
        raise ValidationError("loop retro metrics 请至少指定一个 --issue <仓#号> 或传入 --all-ended")
    cwd = Path(os.getcwd())
    validated_repo_dirs = _parse_repo_dirs_for_redact(list(getattr(args, "repo_dirs", None) or []), cwd=cwd)
    for rd in validated_repo_dirs:
        if not rd.is_dir():
            raise ValidationError(f"--repo-dir 目录不存在或不是目录：{rd}")

    rt_args = (
        argparse.Namespace(**vars(args), repo_dir=str(validated_repo_dirs[0]))
        if len(validated_repo_dirs) == 1
        else args
    )
    rt = runtime_builder(rt_args)
    forge, config, host_store, write_log = rt.forge, rt.config, rt.host_store, rt.write_log
    explicit_hs = getattr(args, "host_sessions", None)
    if isinstance(explicit_hs, str) and explicit_hs.strip():
        host_store = FileHostSessionStore(explicit_hs.strip())
    owner = str(config["owner"])

    scope = resolve_repo_scope(args, config)
    repos = scope.repos or config.get("repos", [])
    target_refs: list[str] = list(dict.fromkeys(raw_issues))
    with _readonly_forge_guard(forge):
        if all_ended:
            rows = []
            for iss in forge.list_loop_issues(repos, owner, include_ended=True):
                if not scope.contains(iss.get("ref") or iss["repo"]):
                    continue
                folded = fold_issue_for_command(iss, owner, forge=forge, write_log=write_log, ignore_corrupt_log=True)
                rows.append((str(iss.get("ref") or folded.ref), issue_lifecycle(folded) == "已结束"))
            selected, previous, suggested = select_ended(rows, since, use_watermark)
            target_refs = list(dict.fromkeys([*target_refs, *selected]))

        resolved_snapshot = _resolve_host_snapshot(forge, host_store, None)
        collected = [
            collect_issue_retro_metrics(
                forge, config, ref, host_store=host_store, host_sessions=resolved_snapshot, write_log=write_log
            )
            for ref in target_refs
        ]

    if len(collected) == 1 and not all_ended and not scope.repos:
        payload: dict[str, Any] = collected[0]
    else:
        payload = {
            "schema_version": 1,
            "issues": collected,
            "summary": aggregate_retro_metrics(
                collected, host_sessions=resolved_snapshot, repo_groups=normalize_repo_groups(config),
                allowed_repos=repos if all_ended or scope.repos else None,
                allow_global=all_ended and not scope.repos,
            ),
        }
        if since or use_watermark:
            payload.update(watermark=previous, suggested_watermark=suggested)

    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_metrics_text(payload))
        if since or use_watermark:
            print("建议水位", json.dumps(suggested, ensure_ascii=False))
    return 0


def cmd_retro_validate(args: argparse.Namespace) -> int:
    report = load_retro_report(args.file)
    res = validate_retro_report(report, require_scientific_sections=True)
    payload = {
        "ok": res.ok,
        "errors": list(res.errors),
        "warnings": list(res.warnings),
        "plan_id": report.get("plan_id"),
        "items_count": len(report.get("items") or []) if isinstance(report.get("items"), list) else 0,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if res.ok:
            print(f"OK: 复盘报告校验通过（plan_id={payload['plan_id']}，建议 {payload['items_count']} 条）")
        else:
            print("FAILED: 复盘报告校验未通过：", file=sys.stderr)
            for err in res.errors:
                print(f"  - {err}", file=sys.stderr)
    return 0 if res.ok else 1


def _load_optional_explicit_config(args: argparse.Namespace) -> dict[str, Any] | None:
    """Load explicit CLI/env/Loop-home config offline (without building a Forge) for `retro redact --out` checks."""
    config_explicit = bool(getattr(args, "_config_explicit", False) or (os.environ.get("LOOP_CONFIG") or "").strip())
    cand: Path | None = None
    if config_explicit:
        raw_cfg = getattr(args, "config", None) or os.environ.get("LOOP_CONFIG")
        if raw_cfg:
            cand = Path(str(raw_cfg))
    else:
        try:
            home_cfg = Path(active_loop_home()) / ".loop-config.json"
        except ValueError:
            home_cfg = None
        if home_cfg is not None and home_cfg.is_file():
            cand = home_cfg
    if cand is None or not cand.is_file():
        return None
    loaded = load_config(cand)
    if not isinstance(loaded, dict):
        return None
    cfg = dict(loaded)
    repos_cfg = cfg.get("repos_config")
    if cfg.get("repos") or (isinstance(repos_cfg, dict) and repos_cfg):
        cfg.setdefault("_repos_source", "explicit")
    else:
        cfg.setdefault("_repos_source", "empty")
    return cfg


def cmd_retro_redact(args: argparse.Namespace, *, runtime_builder: Callable[[argparse.Namespace], Any]) -> int:
    check_only = bool(getattr(args, "check", False))
    raw_out = getattr(args, "out", None)
    claim_arg = getattr(args, "claim", None)
    if check_only and raw_out is not None:
        raise ValidationError("--check 只读复检模式不允许同时指定 --out，请分开执行")

    pre_config = _load_optional_explicit_config(args)
    out_target: Path | None = None
    if raw_out is not None:
        out_target = validate_redact_out_path(raw_out, config=pre_config)

    raw_text = _read_text_file(args.file, label="待脱敏")
    raw_issues = _clean_issue_args(getattr(args, "issue", None))
    cwd = Path(os.getcwd())
    repo_dirs = _parse_repo_dirs_for_redact(list(getattr(args, "repo_dirs", None) or []), cwd=cwd)
    redact_configs = list(getattr(args, "redact_config", None) or [])

    claim_issue_ref: str | None = None
    claim_local_id: str | None = None
    claim_sess_ctx: Any = None
    if claim_arg is not None:
        claim_sess_ctx, claim_local_id = resolve_unit_caller_context(
            str(cwd), claim_arg=claim_arg, config=pre_config, action_label="loop retro redact"
        )
        if claim_sess_ctx.kind == "claimed_worktree":
            raise ValidationError("已认领的 worktree 禁止执行 loop retro redact --out/--claim（复盘须走 light 认领，I5）")
        scoped_iss, _ = normalize_claim_arg(claim_arg)
        if scoped_iss:
            if raw_issues and canonicalize_issue_ref(scoped_iss).lower() not in {
                canonicalize_issue_ref(r).lower() for r in raw_issues
            }:
                raise ValidationError(f"--claim 所属需求 {scoped_iss!r} 与 --issue 参数 {raw_issues!r} 不一致（I5）")
            claim_issue_ref = scoped_iss
        elif len(raw_issues) == 1:
            claim_issue_ref = raw_issues[0]
        else:
            raise ValidationError("使用 --claim 时请传全限定认领 ID（<仓#号>:claim:...）或同时指定唯一 --issue")
        if claim_issue_ref not in raw_issues:
            raw_issues = [*raw_issues, claim_issue_ref]

    folded_issues = []
    config: dict[str, Any] | None = None
    extra_hosts: tuple[str, ...] = ()
    if raw_issues:
        rt = runtime_builder(args)
        forge, config, write_log = rt.forge, rt.config, rt.write_log
        if raw_out is not None:
            out_target = validate_redact_out_path(raw_out, config=config)
        extra_hosts = forge_private_hosts(forge)
        owner = str(config["owner"])
        folded_by_ref: dict[str, Any] = {}
        with _readonly_forge_guard(forge):
            for ref in dict.fromkeys(raw_issues):
                raw_iss = forge.get_issue(ref)
                f_iss = fold_issue_for_command(raw_iss, owner, forge=forge, write_log=write_log, ignore_corrupt_log=True)
                folded_issues.append(f_iss)
                folded_by_ref[ref] = f_iss
        if claim_arg is not None:
            assert claim_issue_ref is not None and claim_local_id is not None and claim_sess_ctx is not None
            ck = parse_local_claim_key(claim_local_id, claim_issue_ref)
            if ck is None or ck[0] != "6":
                raise ValidationError(f"loop retro redact --claim 仅接受复盘单元（stage='6'）认领，收到 {claim_arg!r}（I5）")
            c_rec = verify_active_claim_for_attempt(
                folded_by_ref[claim_issue_ref],
                issue_ref=claim_issue_ref,
                unit_id=ck[0],
                attempt=ck[1],
                claim_id=claim_local_id,
                ctx=claim_sess_ctx,
                require_mode="light" if claim_sess_ctx.kind in {"unclaimed_outside", "registered_main_checkout"} else None,
                write_log=write_log,
                forge=forge,
            )
            if c_rec.get("by") != "复盘":
                raise ValidationError(f"loop retro redact --claim 仅允许复盘认领，收到角色 {c_rec.get('by')!r}（I5）")

    redact_union = load_redact_yaml_union(
        loop_home=active_loop_home(),
        repo_dirs=repo_dirs,
        extra_paths=redact_configs,
    )
    vocab = extract_sensitive_terms(folded_issues, config=config, redact_cfg=redact_union, extra_hosts=extra_hosts)

    if check_only:
        check_res = verify_redacted_for_outbound(raw_text, vocab)
        payload = {
            "ok": check_res.ok,
            "mode": "check",
            "violations": list(check_res.violations),
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if check_res.ok:
                print("OK: 出仓脱敏硬复检通过（0 命中）")
            else:
                print(f"BLOCKED: 出仓脱敏硬复检拦截（命中 {len(check_res.violations)} 项）", file=sys.stderr)
                for v in check_res.violations:
                    line_prefix = f"L{v['line']} " if v.get("line") else ""
                    print(f"  - {line_prefix}[{v.get('rule')}] {v.get('detail')}", file=sys.stderr)
        return 0 if check_res.ok else 2

    red_res = redact_text(raw_text, vocab)
    post_check = verify_redacted_for_outbound(red_res.redacted_text, vocab)
    if out_target is not None:
        _atomic_write_text(out_target, red_res.redacted_text)

    payload = {
        "ok": post_check.ok,
        "mode": "redact",
        "sha256": red_res.sha256,
        "replacements_count": red_res.replacements_count,
        "out_path": str(out_target) if out_target is not None else None,
        "redacted_text": red_res.redacted_text,
        "audit_map": list(red_res.audit_map),
        "residual_violations": list(post_check.violations),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif out_target is not None:
        print(f"已写出脱敏草案：{out_target}（替换 {red_res.replacements_count} 处，sha256={red_res.sha256[:12]}）")
    else:
        print(red_res.redacted_text)
    return 0


def cmd_retro_apply(args: argparse.Namespace, *, runtime_builder: Callable[[argparse.Namespace], Any]) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    raw_approval_path = getattr(args, "approval", None)
    if raw_approval_path is None:
        if not dry_run:
            raise ValidationError("非 --dry-run 执行 loop retro apply 必须提供 --approval <审批单.json>")
        approval = None
    else:
        raw_app = _read_text_file(raw_approval_path, label="审批单")
        try:
            approval = json.loads(raw_app)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"审批单 JSON 解析失败：{raw_approval_path}（{exc}）") from exc

    plan = load_retro_report(args.plan)
    rt = runtime_builder(args)
    cwd = Path(os.getcwd())
    cli_issues = _clean_issue_args(getattr(args, "issue", None))
    raw_repo_dirs = list(getattr(args, "repo_dirs", None) or [])
    expected_repos: list[str] = []
    raw_cfg_repos = rt.config.get("repos") if isinstance(rt.config, dict) else None
    for r in raw_cfg_repos if isinstance(raw_cfg_repos, list) else ():
        if isinstance(r, str) and r.strip():
            expected_repos.append(r.strip())
    raw_src_issues = plan.get("source_issues") if isinstance(plan, dict) else None
    for src in raw_src_issues if isinstance(raw_src_issues, list) else ():
        if isinstance(src, str) and "#" in src:
            expected_repos.append(src.rsplit("#", 1)[0].strip())
    for src in cli_issues:
        if "#" in src:
            expected_repos.append(src.rsplit("#", 1)[0].strip())
    repo_dirs = _parse_repo_dirs_for_apply(raw_repo_dirs, cwd=cwd, expected_repos=expected_repos)

    res = apply_retro_plan(
        plan,
        approval,
        forge=rt.forge,
        config=rt.config,
        write_log=rt.write_log,
        cwd=str(cwd),
        env=os.environ,
        cli_issues=cli_issues if cli_issues else None,
        repo_dirs=repo_dirs,
        redact_configs=list(getattr(args, "redact_config", None) or []),
        cli_loop_repo=getattr(args, "loop_repo", None),
        out_dir=getattr(args, "out_dir", None),
        dry_run=dry_run,
    )
    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        mode_lbl = "预演通过" if res.get("dry_run") else "执行完成"
        print(
            f"OK: 复盘建议{mode_lbl}（plan_id={res['plan_id']}，plan_sha256={res['plan_sha256']}，"
            f"处理 {len(res['results'])} 项，跳过 {len(res['skipped_ids'])} 项）"
        )
        if res.get("dry_run"):
            for pv in res.get("item_previews") or ():
                print(f"- [{pv['id']}] {pv['destination']}/{pv['delivery_mode']}: {pv.get('proposal', '')}")
                if pv.get("destination") == "Loop":
                    print(f"  脱敏标题：{pv.get('outbound_title', '')}")
                    print(f"  脱敏正文：{pv.get('outbound_body', '')}")
                    if pv.get("counterexample_summary"):
                        print(f"  反例摘要：{pv['counterexample_summary']}")
            print("审批单模板（请核对后将需执行项改为 true 再传 --approval）：")
            print(json.dumps(res["approval_template"], ensure_ascii=False, indent=2))
    return 0


def _resolve_retro_notes_default_repo(config: dict[str, Any] | None, *, cwd: Path) -> str | None:
    """Resolve single-repo context: explicit config with exactly 1 repo, else unique Git remote slug of cwd."""
    if isinstance(config, dict):
        cfg_repos: list[str] = []
        seen_low: set[str] = set()
        raw_repos = config.get("repos")
        if isinstance(raw_repos, list):
            for r in raw_repos:
                if isinstance(r, str) and r.strip():
                    rc = r.strip()
                    if rc.lower() not in seen_low:
                        seen_low.add(rc.lower())
                        cfg_repos.append(rc)
        raw_rcfg = config.get("repos_config")
        if isinstance(raw_rcfg, dict):
            for r in raw_rcfg:
                if isinstance(r, str) and r.strip():
                    rc = r.strip()
                    if rc.lower() not in seen_low:
                        seen_low.add(rc.lower())
                        cfg_repos.append(rc)
        if len(cfg_repos) == 1:
            return cfg_repos[0]
        if len(cfg_repos) > 1:
            return None

    slugs, err = _read_git_remote_slugs(cwd, fallback_path_segments=False)
    if err is not None:
        return None
    return slugs[0] if len(slugs) == 1 else None


def _format_notes_text(payload: dict[str, Any]) -> str:
    if payload.get("action") == "set_watermark":
        return f"复盘水位已更新：{payload['path']}"
    if payload.get("action") == "add":
        added = payload.get("added_note") or {}
        refs = f" [{', '.join(added['issue_refs'])}]" if added.get("issue_refs") else ""
        return f"复盘笔记已追加：{payload['path']}\n  - {added.get('id', '')}{refs}: {added.get('text', '')}"
    if not payload.get("exists"):
        return f"复盘笔记不存在：{payload['path']}（未执行写入）"
    if payload.get("written"):
        mode_lbl = "已落盘"
    elif payload.get("changed"):
        mode_lbl = "预览（有变更，请先检查告警）" if payload.get("warnings") else "预览（有变更，加 --apply 落盘）"
    else:
        mode_lbl = "无变更"
    lines = [
        f"复盘笔记{mode_lbl}：{payload['path']}",
        (
            f"- 解析={payload['total_parsed']}，剩余未闭环={payload['open_count']}"
            f"（全量未闭环={payload['total_open_count']}），闭环移除={payload['removed_count']}，"
            f"去重合并={payload['deduplicated_count']}，保留自由块={payload['preserved_free_blocks']}"
        ),
    ]
    lines.append("按维度统计 " + json.dumps(payload["by_dimension"], ensure_ascii=False))
    for item in payload.get("open_notes") or ():
        refs = f" [{', '.join(item['issue_refs'])}]" if item.get("issue_refs") else ""
        lines.append(f"  - {item['id']}{refs}: {item['text']}")
    for warn in payload.get("warnings") or ():
        lines.append(f"  ! 告警：{warn}")
    return "\n".join(lines)


def cmd_retro_notes(args: argparse.Namespace) -> int:
    raw_issues = _clean_issue_args(getattr(args, "issue", None))
    apply_mode = bool(getattr(args, "apply", False))
    add_raw = getattr(args, "add", None)
    add_mode = add_raw is not None
    resolve_ids = list(getattr(args, "resolve_id", None) or [])
    track_specs = list(getattr(args, "track_id", None) or [])
    wontfix_ids = list(getattr(args, "wontfix_id", None) or [])

    pre_config: dict[str, Any] | None = None
    dimensions = list(getattr(args, "dimension", None) or [])
    marks = list(getattr(args, "set_watermark", None) or [])
    pending = list(getattr(args, "pending_issue", None) or [])
    if apply_mode or add_mode or marks or pending:
        pre_config = _load_optional_explicit_config(args)
        action_flag = "--set-watermark" if marks or pending else ("--add" if add_mode else "--apply")
        try:
            require_partner_or_outside_session(
                action_label=f"loop retro notes {action_flag}",
                cwd=os.getcwd(),
                env=os.environ,
                config=pre_config,
                error_cls=ValidationError,
            )
        except ValidationError as exc:
            msg = str(exc).replace("搭档/调度角色目录", "搭档角色目录或 Loop 根目录外终端")
            raise ValidationError(msg) from exc

    if marks or pending:
        if raw_issues or dimensions or apply_mode or add_mode or resolve_ids or track_specs or wontfix_ids or args.file:
            raise ValidationError("水位写入不能与便签操作或过滤参数混用")
        payload = set_watermarks(marks, pending)
    elif add_mode:
        if len(dimensions) > 1:
            raise ValidationError("--add 只能指定一个维度")
        if apply_mode or resolve_ids or track_specs or wontfix_ids:
            raise ValidationError("--add 与 --apply / --resolve-id / --track-id / --wontfix-id 互斥，请分开执行")
        if len(raw_issues) > 1:
            raise ValidationError("--add 最多只允许搭配一个 --issue 参数")
        if not str(add_raw).strip():
            raise ValidationError("--add 便签内容不能为空")
        default_repo = _resolve_retro_notes_default_repo(pre_config, cwd=Path(os.getcwd()))
        payload = add_retro_note(
            str(add_raw),
            dimension=dimensions[0] if dimensions else None,
            issue_ref=raw_issues[0] if raw_issues else None,
            file_path=getattr(args, "file", None),
            default_repo=default_repo,
        )
    else:
        if apply_mode and raw_issues:
            raise ValidationError("--issue 只读过滤参数与 --apply 互斥，请移除 --issue 后再执行 --apply")
        default_repo = None
        if raw_issues:
            if pre_config is None:
                pre_config = _load_optional_explicit_config(args)
            default_repo = _resolve_retro_notes_default_repo(pre_config, cwd=Path(os.getcwd()))
        payload = process_retro_notes(
            file_path=getattr(args, "file", None),
            issue_filter=raw_issues,
            dimension_filter=dimensions,
            resolve_ids=resolve_ids,
            track_specs=track_specs,
            wontfix_ids=wontfix_ids,
            apply=apply_mode,
            default_repo=default_repo,
        )
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_notes_text(payload))
    return 0


def cmd_retro(args: argparse.Namespace) -> int:
    """Top-level `loop retro` dispatcher (builds runtime lazily so offline `validate`/`redact`/`notes` need no config)."""
    action = getattr(args, "retro_action", None)

    def _build_runtime(ns: argparse.Namespace) -> Any:
        return forge_factory.build_cli_runtime(ns, fake_forge_cls=FakeForge, config_loader=load_config)

    if action == "metrics":
        return cmd_retro_metrics(args, runtime_builder=_build_runtime)
    if action == "validate":
        return cmd_retro_validate(args)
    if action == "redact":
        return cmd_retro_redact(args, runtime_builder=_build_runtime)
    if action == "apply":
        return cmd_retro_apply(args, runtime_builder=_build_runtime)
    if action == "notes":
        return cmd_retro_notes(args)
    raise ValidationError(f"未知的 loop retro 子命令：{action!r}")
