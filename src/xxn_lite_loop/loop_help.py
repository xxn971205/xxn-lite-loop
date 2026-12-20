"""5.9 Read-only guidance wizard (`loop help`) aggregating doctor, layered config, status, and bundled skills."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .http_etag_cache import readonly_etag_cache_scope
from .action_recheck import collect_eval_inputs_with_faults
from .config_layers import resolve_layered_config, resolve_repo_dir_for_issue
from .config_schema import (
    MODEL_ROLE_GUIDANCE,
    MODEL_ROLE_KEYS,
    STAGE_SUBSTAGE_MODEL_KEYS,
    LegacyJsonPreferenceError,
    ModelSlotValue,
    _discover_repo_dir_from_cwd,
    _norm_path,
    reject_legacy_json_preferences,
    serialize_model_slot_value,
)
from .doctor import run_doctor
from .engine import loop_status
from .engine.render import read_method_markdown, resolve_method_file
from .forge import ForgeAuthError, ForgeError, ForgeNetworkError, ForgeRateLimitError, readonly_forge_guard
from .forge_factory import RemoteRepoInfo, _repo_config_map, _repo_names, build_cli_runtime, parse_git_remote_url
from .forge_http import SubprocessRunner
from .onboarding import (
    ENTRY_MODE_LABELS, ONBOARDING_STATE_LABELS, WORK_STATE_LABELS, WORK_STATE_PRIORITY,
    EntryDecision, EntryMode, MachineFacts, RepoFacts, WorkState,
    bootstrap_machine_card, classify_repo_registration, derive_entry, detect_ci_files,
    format_next_steps_lines, help_error_next_step, next_steps_for, onboard_repo_card, read_verify_hint,
)
from .patrol_probe import probe_zero_token_patrol_capability, summarize_patrol_capability
from .paths import active_loop_home, is_windows_style_path
from .schema import ValidationError, parse_comment_record
from .skills_catalog import ResolvedSkill, find_retired_skill_overrides, list_available_skills, resolve_skill_path
from .store import FakeForge
from .update_check import format_update_notice_lines, read_update_summary
from .wakeup import build_wakeup_signals
from .write_log import WriteLogCorruptedError, load_write_log_entries, resolve_write_log_store
from .write_ops import load_config

__all__ = [
    "HELP_GUARDRAIL", "HELP_SCHEMA_VERSION", "HelpRecommendation", "OriginProbeResult",
    "cmd_help", "format_help_text", "probe_origin_remote", "read_method_bundle_markdown", "run_help",
]

HELP_SCHEMA_VERSION = 1
HELP_GUARDRAIL = "只读向导：未修改 Git、未写入本机配置、未擅自开工；如需执行请将上方话术发给搭档。"

_NO_REMOTE_STDERR_MARKERS: tuple[str, ...] = ("not a git repository", "no such remote", "could not find remote")
_INTERNAL_CODE_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+:)?"
    r"(?:brief|ask|bell|confirm|ruling|patrol|receipt|stopped|void|plan|design|merge|intake|follow):[^\s，。、；）)》】\"']+"
    r"|loopwork/[^\s，。、；）)》】\"']+"
    r"|\brun=(?:on|off)\b",
    re.IGNORECASE,
)
_BLOCKER_PLAIN_DESC: dict[str, str] = {
    "corrupted_record": "台账中存在格式异常的记录，需要核对并作废后再继续",
    "external_close": "需求单在平台侧已被关闭但尚未补齐收尾记录",
    "host_contradiction": "运行状态与记录不一致，需要停机对账",
    "reconcile_mismatch": "本机写入日志与远端记录对账不一致，需要核对",
    "merge_evidence": "合并证据不完整，需补齐校验后再合并",
    "stop_fail": "工作会话结束失败，需要搭档协助处理",
    "missing_plan": "需求已标记开工，但尚未写入有效推进路线",
    "design_reconfirm": "需求设计已更新，需要重新确认后再继续推进",
    "review_limit_locked": "当前阶段评审轮次已达上限并暂停，需要裁决去向",
    "unit_stuck": "当前阶段执行卡住，需要查明原因并裁决下一步",
    "design_missing": "缺少完整设计或测试期望，暂不能进入阶段交付",
    "placeholder_3": "阶段拆分仍为占位内容，需要先补全具体子阶段路线",
    "plan_incomplete": "推进路线缺少后续阶段安排，需要补充完整",
    "host_unavailable": "宿主会话状态暂不可用，已暂停自动推进",
    "unrecognized_state": "需求当前状态无法自动识别，需要人工介入确认",
}
_TOPIC_LABELS: dict[str, str] = {
    "setup": "初次上手 / 冷启动引导", "waiting_user": "待你确认拍板", "blocked": "当前存在阻塞 / 卡点",
    "running": "需求推进中", "retro": "需求复盘中", "idle": "当前空闲 / 待启动",
    "config": "配置与习惯说明", "skills": "辅助技能查询与定位",
}
_QUESTION_INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("skills", ("技能", "skill", "用哪个", "哪一个", "路径")),
    ("config", ("配置", "偏好", "习惯", "preferences", "hints", "并发", "卡点", "冲突", "隔离")),
    ("stuck", ("卡住", "卡在哪", "阻塞", "失败", "报错", "异常", "不动", "对账")),
    ("retro", ("复盘", "总结", "回顾", "教训")),
    ("partner", ("搭档", "怎么说", "话术", "确认", "沟通")),
)
_TOPIC_SKILLS: dict[str, tuple[str, ...]] = {
    "setup": ("xxn-lite-loop-help", "how"), "waiting_user": ("ketchup", "bro"),
    "blocked": ("how", "why", "blast-radius"), "running": ("ketchup", "how"),
    "retro": ("xxn-lite-loop-retro", "recall", "reflect"), "idle": ("xxn-lite-loop-help", "reframe"),
    "config": ("xxn-lite-loop-help", "bro"), "skills": ("xxn-lite-loop-help", "how", "ketchup"),
}


@dataclass(frozen=True)
class OriginProbeResult:
    status: Literal["ok", "no_remote", "git_error"]
    remote: RemoteRepoInfo | None = None
    error: str | None = None


@dataclass(frozen=True)
class HelpRecommendation:
    priority: Literal["high", "medium", "low"]
    situation: str
    action: str
    partner_prompt: str
    readonly_cmd_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority": self.priority, "situation": self.situation, "action": self.action,
            "partner_prompt": self.partner_prompt, "readonly_cmd_hint": self.readonly_cmd_hint,
        }


def _sanitize_plain_text(text: str) -> str:
    return re.sub(r"\s+", " ", _INTERNAL_CODE_RE.sub("相关记录", text or "")).strip()


def probe_origin_remote(cwd: str | Path | None = None, *, runner: SubprocessRunner | None = None) -> OriginProbeResult:
    """Distinguish valid origin remote, confirmed non-git/no-remote, and real git execution errors."""
    exec_fn = runner or subprocess.run
    cmd = ["git", "-C", str(cwd), "remote", "get-url", "origin"] if cwd is not None else ["git", "remote", "get-url", "origin"]
    try:
        proc = exec_fn(cmd, capture_output=True, timeout=5.0, check=False)
    except subprocess.TimeoutExpired as exc:
        return OriginProbeResult(status="git_error", error=f"检测 git origin 远端超时: {exc}")
    except (FileNotFoundError, OSError) as exc:
        return OriginProbeResult(status="git_error", error=f"无法执行 git 检测 origin 远端: {exc}")

    stdout = proc.stdout.decode("utf-8", errors="replace").strip() if isinstance(proc.stdout, bytes) else str(proc.stdout or "").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip() if isinstance(proc.stderr, bytes) else str(proc.stderr or "").strip()
    if proc.returncode != 0:
        if any(marker in stderr.lower() for marker in _NO_REMOTE_STDERR_MARKERS):
            return OriginProbeResult(status="no_remote")
        return OriginProbeResult(status="git_error", error=f"git remote get-url origin 执行失败: {stderr or f'exit code {proc.returncode}'}")
    remote = parse_git_remote_url(stdout)
    if remote is not None:
        return OriginProbeResult(status="ok", remote=remote)
    if stdout:
        return OriginProbeResult(status="git_error", error="已检测到 git origin 远端，但无法解析其仓库地址（请检查 origin 配置或显式指定 --forge）")
    return OriginProbeResult(status="no_remote")


def _has_explicit_target(args: argparse.Namespace, env: Mapping[str, str]) -> bool:
    return bool(
        getattr(args, "issue", None) is not None
        or getattr(args, "_store_explicit", False)
        or getattr(args, "_config_explicit", False)
        or getattr(args, "forge", None) is not None
        or (env.get("LOOP_STORE") or "").strip()
        or (env.get("LOOP_CONFIG") or "").strip()
        or (env.get("LOOP_FORGE") or "").strip()
    )


def _collect_doctor_summary(*, cfg_path: Path, config_explicit: bool, cwd: Path, env: Mapping[str, str]) -> dict[str, Any]:
    try:
        _, report = run_doctor(config_path=cfg_path, config_explicit=config_explicit, cwd=str(cwd), env=env)
    except (ValidationError, ValueError, OSError) as exc:
        return {
            "ok": False, "error": str(exc), "cli_tools": {},
            "hooks_ready": False, "failed_checks": [{"name": "doctor", "error": str(exc)}],
        }
    failed_checks = [
        {"name": str(c.get("name") or ""), "error": str(c.get("error") or "检查未通过")}
        for c in (report.get("checks") or []) if isinstance(c, dict) and not c.get("ok")
    ]
    return {
        "ok": bool(report.get("ok")), "os": report.get("os"),
        "default_shell": report.get("default_shell"), "loop_home": report.get("loop_home"),
        "cli_tools": dict(report.get("cli_tools") or {}),
        "hooks_ready": bool((report.get("hooks") or {}).get("scripts_ready")),
        "failed_checks": failed_checks,
    }


def _load_trusted_config(cfg_path: Path, config_explicit: bool, local_home: Path | None) -> dict[str, Any]:
    target = cfg_path if config_explicit else (local_home / ".loop-config.json" if local_home is not None else None)
    if target is None or not target.is_file():
        return {}
    try:
        loaded = load_config(target)
    except (ValidationError, ValueError, OSError):
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _probe_git_toplevel(cwd: Path, *, runner: SubprocessRunner | None = None) -> Path:
    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, timeout=5.0, check=False)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return cwd.resolve()
    out = proc.stdout.decode("utf-8", errors="replace").strip() if isinstance(proc.stdout, bytes) else str(proc.stdout or "").strip()
    if proc.returncode == 0 and out and Path(out).is_dir():
        return Path(out).resolve()
    return cwd.resolve()


def _build_repo_facts(
    probe: OriginProbeResult | None, probe_cwd: Path, *,
    registered_repos: list[str], trusted_repos_cfg: Mapping[str, Mapping[str, Any]], runner: SubprocessRunner | None,
) -> RepoFacts:
    if probe is None or probe.status != "ok" or probe.remote is None or not probe.remote.repo:
        return RepoFacts.not_applicable()
    repo_root = _probe_git_toplevel(probe_cwd, runner=runner)
    reg = classify_repo_registration(
        probe.remote.repo, repo_dir=repo_root, registered_repos=registered_repos, repos_config=trusted_repos_cfg,
    )
    hints_path = repo_root / ".xxn-loop" / "hints.md"
    return RepoFacts(
        registration=reg, in_git_repo=True, slug=probe.remote.repo, forge=probe.remote.forge,
        host=probe.remote.host, repo_dir=str(repo_root),
        team_hints=hints_path.is_file() or (repo_root / ".xxn-loop" / "preferences.yaml").is_file(),
        known_verify_cmd=read_verify_hint(hints_path), has_ci=bool(detect_ci_files(repo_root)),
    )


def _derive_work_state(status_available: bool, buckets: Mapping[str, list[dict[str, Any]]]) -> WorkState:
    return next((k for k in WORK_STATE_PRIORITY if buckets[k]), "idle") if status_available else "unknown"


def _models_overview(models: Mapping[str, ModelSlotValue]) -> dict[str, Any]:
    slots = []
    for role in MODEL_ROLE_KEYS:
        value = models[role]
        configured = value is not None
        source = "explicit" if configured else "host_default"
        if not configured and role in STAGE_SUBSTAGE_MODEL_KEYS and models["stage"] is not None:
            value = models["stage"]
            source = "stage_fallback"
        slots.append({
            "role": role, "configured": configured, "effective_source": source,
            "candidate_count": len(value) if isinstance(value, tuple) else int(value is not None),
            "has_use_hints": isinstance(value, tuple) and any(c.use for c in value),
            **MODEL_ROLE_GUIDANCE[role],
        })
    return {
        "total_slots": len(slots), "configured_count": sum(slot["configured"] for slot in slots),
        "stage_fallback_active": models["stage"] is not None, "slots": slots,
    }


def _optional_suggestions(has_personal: bool) -> list[dict[str, Any]]:
    suggestions = []
    if not has_personal:
        suggestions.append(("loop config template --scope personal",
                            "默认即可使用。需要定制时，可将模板保存到 <loop_home>/preferences.yaml。"))
    suggestions.extend([
        ("loop config show", "核对 12 个外环角色和 1 个可选内环子代理的模型。可让编码和验收使用不同厂商，按用途设置有序候选池。"),
        ("loop config check --json", "用 confirm 选择哪些节点要你确认，用 gates 调整阶段进入条件。"),
        ("loop doctor --format text", "按需挂载会话快照和 0-token 巡检预筛，无变化时静默跳过。"),
    ])
    return [{"cmd": cmd, "why": why, "writes": False} for cmd, why in suggestions]


def _config_err_summary(exc: BaseException, resolved_home: str | None, resolved_repo_dir: Path | None) -> dict[str, Any]:
    return {
        "ok": False, "error": str(exc), "loop_home": resolved_home,
        "repo_dir": str(resolved_repo_dir) if resolved_repo_dir is not None else None,
        "has_personal_preferences": False, "has_repo_preferences": False,
        "conflicts": [], "hints_count": 0, "hints_errors": [],
        "deprecation_notices": [], "models_overview": {}, "optional_suggestions": [],
    }


def _collect_config_summary(
    *, resolved_home: str | None, resolved_repo_dir: Path | None, cfg_path: Path,
    config_explicit: bool, env: Mapping[str, str], local_home: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    active_json_path: Path | None = cfg_path if (config_explicit or cfg_path.is_file()) else None
    if active_json_path is None and not config_explicit and local_home is not None:
        cand = local_home / ".loop-config.json"
        if cand.is_file():
            active_json_path = cand
    if active_json_path is not None and active_json_path.is_file():
        try:
            raw_json = load_config(active_json_path)
            if isinstance(raw_json, dict):
                reject_legacy_json_preferences(raw_json, source_label=str(active_json_path))
        except (ValidationError, ValueError, OSError) as exc:
            return _config_err_summary(exc, resolved_home, resolved_repo_dir), {}
    try:
        layered = resolve_layered_config(loop_home=resolved_home, repo_dir=resolved_repo_dir, include_hints=True, env=env)
    except (ValidationError, ValueError, OSError) as exc:
        return _config_err_summary(exc, resolved_home, resolved_repo_dir), {}
    return (
        {
            "ok": not layered.hints_errors, "loop_home": layered.loop_home, "repo_dir": layered.repo_dir,
            "has_personal_preferences": layered.has_personal_preferences,
            "has_repo_preferences": layered.has_repo_preferences,
            "deprecation_notices": list(layered.deprecation_notices),
            "models_overview": _models_overview(layered.effective.models),
            "optional_suggestions": _optional_suggestions(layered.has_personal_preferences),
            "conflicts": [c.to_dict() for c in layered.conflicts],
            "hints_count": len(layered.hints), "hints_errors": list(layered.hints_errors),
            "hints_notice": layered.hints_notice, "rule_isolation": layered.rule_isolation,
            "effective_summary": {
                "retro": layered.effective.retro, "prod_verify": layered.effective.prod_verify,
                "review_limit": layered.effective.review_limit,
                "concurrency": layered.effective.concurrency.to_dict(),
                "patrol_interval_minutes": layered.effective.patrol.interval_minutes,
                "confirm": dict(layered.effective.confirm), "gates": dict(layered.effective.gates),
            },
        },
        dict(layered.effective.models),
    )


def _parse_observed_timestamp(raw: Any) -> tuple[datetime, str] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc), text


def _extract_issue_last_observed_info(
    raw_issue: Mapping[str, Any] | None,
    active_sessions: Sequence[Mapping[str, Any]],
    host_sessions: Mapping[str, Any] | None,
    *,
    snapshot_updated_at: str | None = None,
) -> tuple[str | None, Literal["host_snapshot", "git_record", "none"]]:
    host_pool: list[tuple[datetime, str]] = []
    record_pool: list[tuple[datetime, str]] = []
    fallback_pool: list[tuple[datetime, str]] = []

    def _add(target: list[tuple[datetime, str]], val: Any) -> None:
        parsed = _parse_observed_timestamp(val)
        if parsed is not None:
            target.append(parsed)

    if isinstance(host_sessions, Mapping):
        if snapshot_updated_at:
            _add(host_pool, snapshot_updated_at)
        for sess in active_sessions:
            if not isinstance(sess, Mapping):
                continue
            fq = sess.get("fq_brief_key")
            hs = host_sessions.get(fq) if isinstance(fq, str) else None
            if isinstance(hs, Mapping):
                for ts_key in ("last_activity_at", "updated_at", "observed_at", "heartbeat_at", "exited_at", "started_at"):
                    _add(host_pool, hs.get(ts_key))

    if isinstance(raw_issue, Mapping):
        for c in raw_issue.get("comments") or ():
            if not isinstance(c, Mapping):
                continue
            rec = parse_comment_record(dict(c))
            if isinstance(rec, Mapping) and rec.get("at"):
                _add(record_pool, rec.get("at"))
            else:
                _add(fallback_pool, c.get("updated_at"))
                _add(fallback_pool, c.get("created_at"))
        _add(fallback_pool, raw_issue.get("updated_at"))
        _add(fallback_pool, raw_issue.get("created_at"))

    if host_pool:
        host_pool.sort(key=lambda pair: pair[0])
        return host_pool[-1][1], "host_snapshot"
    git_pool = record_pool or fallback_pool
    if git_pool:
        git_pool.sort(key=lambda pair: pair[0])
        return git_pool[-1][1], "git_record"
    return None, "none"


def _format_observed_clause(
    ts: str | None,
    source: str | None,
    *,
    is_session_context: bool = True,
) -> str:
    if not isinstance(ts, str) or not ts.strip():
        return "暂无观察时间记录"
    if source == "host_snapshot":
        return f"最后观察：{ts}"
    if is_session_context:
        return f"最近台账记录：{ts}（无实时会话观察时间）"
    return f"最近台账记录：{ts}"


def _has_verified_running_session(item: Mapping[str, Any]) -> bool:
    return any(
        isinstance(s, Mapping)
        and s.get("git_state") == "running"
        and s.get("host_state") == "running"
        for s in (item.get("active_sessions") or ())
    )


def _is_takeover_pending(item: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> bool:
    if str(item.get("lifecycle") or "") == "已结束":
        return False
    if isinstance(meta, Mapping) and meta.get("takeover_pending") is True:
        return True
    return any(
        isinstance(w, Mapping)
        and w.get("on") == "搭档"
        and ("待接管" in str(w.get("why") or "") or "--adopt-log" in str(w.get("why") or ""))
        for w in (item.get("waiting") or ())
    )


def _is_session_exited_pending_patrol(item: Mapping[str, Any]) -> bool:
    if any(isinstance(w, Mapping) and w.get("on") == "巡检" for w in (item.get("waiting") or ())):
        return True
    return any(
        isinstance(s, Mapping)
        and s.get("git_state") == "running"
        and s.get("host_state") in {"exited", "missing"}
        for s in (item.get("active_sessions") or ())
    )


def _is_host_snapshot_unknown(item: Mapping[str, Any]) -> bool:
    sessions = [s for s in (item.get("active_sessions") or ()) if isinstance(s, Mapping)]
    running_git = [s for s in sessions if s.get("git_state") == "running"]
    if not running_git:
        return False
    if any(s.get("host_state") in {"exited", "missing"} for s in running_git):
        return False
    return any(s.get("host_state") == "unknown" for s in running_git)


def _classify_issue_situation(
    item: Mapping[str, Any], meta: Mapping[str, Any] | None = None
) -> str:
    if _is_takeover_pending(item, meta):
        return "takeover_pending"
    has_user_wait = bool(item.get("unanswered_asks")) or any(
        isinstance(w, Mapping) and w.get("on") == "用户" for w in (item.get("waiting") or ())
    )
    if has_user_wait:
        return "waiting_user"
    if _is_session_exited_pending_patrol(item):
        return "session_exited_pending_patrol"
    if bool(item.get("blocked")) or bool(item.get("blockers")):
        return "blocked"
    lc = str(item.get("lifecycle") or "")
    if lc == "复盘中":
        return "retro"
    if lc in {"在跑", "收尾中"} or item.get("active_sessions"):
        if _is_host_snapshot_unknown(item):
            return "host_snapshot_unknown"
        if _has_verified_running_session(item):
            return "session_running"
        return "awaiting_scheduler"
    return "idle"


def _load_status_readonly_with_meta(
    forge: Any, config: dict[str, Any], *, issue_ref: str | None,
    include_ended: bool, write_log: Any, host_store: Any,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    wl_store = resolve_write_log_store(write_log, forge=forge)
    wl_entries = load_write_log_entries(write_log=wl_store, forge=forge, ignore_corrupt_log=True)
    hstore = host_store if host_store is not None else forge
    with readonly_forge_guard(forge):
        issues, inflight_by_issue, host_sessions, incomplete_repos = collect_eval_inputs_with_faults(
            forge, config, issue_ref=issue_ref, include_ended=include_ended, allow_ended_explicit=True,
            write_log=wl_store, write_log_entries=wl_entries, host_store=host_store, ignore_corrupt_log=True,
        )
        snapshot_updated_at: str | None = None
        if host_sessions is not None and hasattr(hstore, "query_sessions"):
            snap = hstore.query_sessions()
            if getattr(snap, "trusted", False) and isinstance(getattr(snap, "updated_at", None), str):
                snapshot_updated_at = snap.updated_at.strip() or None
        status_payload = loop_status(
            issues, config, issue_filter=issue_ref, host_sessions=host_sessions,
            inflight_by_issue=inflight_by_issue, include_ended=include_ended,
            incomplete_repos=incomplete_repos,
        )
    raw_by_ref: dict[str, Mapping[str, Any]] = {}
    for raw_i in issues:
        if isinstance(raw_i, Mapping):
            r_ref = str(raw_i.get("ref") or f"{raw_i.get('repo', '')}#{raw_i.get('number', '')}")
            if r_ref:
                raw_by_ref[r_ref] = raw_i
    issue_meta: dict[str, dict[str, Any]] = {}
    for item in status_payload.get("issues") or ():
        if not isinstance(item, Mapping):
            continue
        ref = str(item.get("issue") or "")
        inf = inflight_by_issue.get(ref) if isinstance(inflight_by_issue, Mapping) else None
        obs_ts, obs_src = _extract_issue_last_observed_info(
            raw_by_ref.get(ref),
            list(item.get("active_sessions") or ()),
            host_sessions,
            snapshot_updated_at=snapshot_updated_at,
        )
        issue_meta[ref] = {
            "takeover_pending": bool(isinstance(inf, Mapping) and inf.get("takeover_pending")),
            "last_observed_at": obs_ts,
            "observed_source": obs_src,
            "host_snapshot_trusted": host_sessions is not None,
        }
    return status_payload, issue_meta


def _detect_question_intent(question: str | None) -> str | None:
    text = (question or "").strip().lower()
    if not text:
        return None
    for intent, keywords in _QUESTION_INTENT_KEYWORDS:
        if any(kw in text for kw in keywords):
            return intent
    return None


def _issue_label(item: Mapping[str, Any]) -> str:
    ref, title = str(item.get("issue") or ""), _sanitize_plain_text(str(item.get("title") or ""))
    return f"「{title}」（{ref}）" if title else ref


def _blocker_plain_reason(item: Mapping[str, Any]) -> str:
    blockers = list(item.get("blockers") or [])
    if not blockers:
        return "当前存在未解除的阻塞项"
    first = blockers[0]
    return _BLOCKER_PLAIN_DESC.get(str(first.get("kind") or "")) or _sanitize_plain_text(str(first.get("summary") or "当前存在阻塞项"))


def _classify_issues(
    status_payload: Mapping[str, Any] | None,
    *,
    issue_meta: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = {"waiting_user": [], "blocked": [], "retro": [], "running": [], "idle": []}
    for item in (status_payload.get("issues") or []) if status_payload else ():
        if not isinstance(item, dict):
            continue
        ref = str(item.get("issue") or "")
        meta = (issue_meta or {}).get(ref)
        if _is_takeover_pending(item, meta):
            buckets["blocked"].append(item)
            continue
        has_user_wait = bool(item.get("unanswered_asks")) or any(
            isinstance(w, dict) and w.get("on") == "用户" for w in (item.get("waiting") or [])
        )
        is_exited_patrol = _is_session_exited_pending_patrol(item)
        is_blocked = bool(item.get("blocked")) or bool(item.get("blockers")) or is_exited_patrol
        lc = str(item.get("lifecycle") or "")
        if has_user_wait:
            buckets["waiting_user"].append(item)
        if is_blocked:
            buckets["blocked"].append(item)
        if lc == "复盘中" and not is_exited_patrol:
            buckets["retro"].append(item)
        elif not has_user_wait and not is_blocked:
            if lc in {"在跑", "收尾中"} or item.get("active_sessions"):
                buckets["running"].append(item)
            else:
                buckets["idle"].append(item)
    return buckets


def _select_topic(
    *, requested_topic: str, question_intent: str | None, skill_only_mode: bool,
    status_available: bool, buckets: Mapping[str, list[dict[str, Any]]],
    entry_mode: EntryMode | None = None, explicit_target: bool = False,
) -> str:
    if requested_topic == "retro":
        return "retro"
    if skill_only_mode or requested_topic == "skills":
        return "skills"
    if requested_topic == "config":
        return "config"
    if not status_available:
        return question_intent if question_intent in {"skills", "config"} else "setup"
    if requested_topic == "stuck" or (requested_topic == "auto" and question_intent == "stuck"):
        return next((k for k in ("blocked", "waiting_user", "retro", "running") if buckets[k]), "idle")
    if requested_topic == "partner" or (requested_topic == "auto" and question_intent == "partner"):
        return next((k for k in WORK_STATE_PRIORITY if buckets[k]), "idle")
    if requested_topic == "auto" and question_intent in {"config", "skills"}:
        return question_intent
    if requested_topic == "auto" and question_intent == "retro" and buckets["retro"]:
        return "retro"
    selected = next((k for k in WORK_STATE_PRIORITY if buckets[k]), "idle")
    if requested_topic == "auto" and not explicit_target and selected == "idle" and entry_mode in ("bootstrap_machine", "onboard_repo"):
        return "setup"
    return selected


def _resolve_recommended_skills(
    topic: str, *, explicit_skill: ResolvedSkill | None, list_all_skills: bool,
    loop_home: str | None, env: Mapping[str, str],
) -> list[dict[str, Any]]:
    if list_all_skills:
        return [item.to_dict() for item in list_available_skills(loop_home=loop_home, env=env)]
    if explicit_skill is not None:
        return [explicit_skill.to_dict()]
    out: list[dict[str, Any]] = []
    for name in _TOPIC_SKILLS.get(topic, ("xxn-lite-loop-help",)):
        try:
            out.append(resolve_skill_path(name, loop_home=loop_home, env=env).to_dict())
        except (ValidationError, FileNotFoundError):
            continue
    return out


def _build_recommendations_and_summary(
    *, topic: str, buckets: Mapping[str, list[dict[str, Any]]], doctor_summary: Mapping[str, Any],
    config_summary: Mapping[str, Any], explicit_skill: ResolvedSkill | None, list_all_skills: bool,
    skills_out: list[dict[str, Any]], decision: EntryDecision | None = None,
    machine: MachineFacts | None = None, repo: RepoFacts | None = None,
    issue_meta: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[str, list[HelpRecommendation]]:
    recs: list[HelpRecommendation] = []
    eff_cfg = config_summary.get("effective_summary") if isinstance(config_summary.get("effective_summary"), Mapping) else {}
    raw_interval = eff_cfg.get("patrol_interval_minutes")
    patrol_interval_minutes = int(raw_interval) if isinstance(raw_interval, int) and not isinstance(raw_interval, bool) and raw_interval > 0 else 15
    meta_map = issue_meta or {}

    def _obs_clause(item: Mapping[str, Any], *, is_session_context: bool = True) -> str:
        ref_k = str(item.get("issue") or "")
        m = meta_map.get(ref_k)
        ts = m.get("last_observed_at") if isinstance(m, Mapping) else None
        src = m.get("observed_source") if isinstance(m, Mapping) else None
        return _format_observed_clause(ts, src, is_session_context=is_session_context)
    if topic == "retro" and not buckets["retro"]:
        summary = "独立复盘先只读盘点已结束需求和便签，逐项确认后再执行改动。"
        recs.append(HelpRecommendation(
            "medium", "需要跨需求复盘", "按仓检查上次水位和低号补结需求",
            "请先只读汇报复盘指标与改进建议，等我逐项确认。",
            "loop retro metrics --all-ended --since-watermark --json",
        ))
    elif topic == "skills":
        if explicit_skill is not None:
            summary = f"已为你定位辅助技能「{explicit_skill.name}」（来源：{explicit_skill.source}），用途：{explicit_skill.spec.summary}。你可以按返回路径直接读取，未改动任何文件。"
            recs.append(HelpRecommendation(
                "high", f"需要读取辅助技能 {explicit_skill.name} 的说明文件",
                f"直接查看本机绝对路径 {explicit_skill.path}，或在需要时交给搭档参考使用",
                f"请先参考辅助技能 {explicit_skill.name} 的方法思路帮我梳理当前问题，不要改动任何文件。",
                f"loop help --skill {explicit_skill.name} --json",
            ))
        else:
            if list_all_skills:
                summary = f"当前共列出全部 {len(skills_out)} 个可用辅助技能（含随包复刻与个人覆盖），均已解析为本机真实绝对路径，未做任何写入。"
            else:
                summary = f"按当前场景为你推荐 {len(skills_out)} 个常用辅助技能（运行 loop help --skills 可查看完整目录），均已解析为本机真实绝对路径，未做任何写入。"
            recs.append(HelpRecommendation(
                "medium", "想确认不同阶段该用哪一个辅助技能",
                "按需使用 --skill <技能名> 查看单个技能文件路径，并在与搭档沟通时指名使用",
                "请结合当前需求所处阶段，建议接下来应该参考哪几个辅助技能，先给建议不要开工。",
                "loop help --skills --json",
            ))
    elif topic == "setup":
        if decision is not None and decision.entry_mode == "onboard_repo" and repo is not None:
            summary, card = onboard_repo_card(decision, repo)
        else:
            ready_flag = machine.ready if machine is not None else bool(doctor_summary.get("ok", True))
            summary, card = bootstrap_machine_card(machine_ready=ready_flag)
        recs.extend((
            HelpRecommendation(
                card["priority"], card["situation"], card["action"], card["partner_prompt"], card["readonly_cmd_hint"],
            ),
            HelpRecommendation(
                "medium", "想提前了解默认卡点与个人习惯配置",
                "先只读查看默认生效规则，再决定是否创建个人或工程偏好配置",
                "请用大白话告诉我 Loop 默认哪些节点会让我确认，以及怎么设置我的个人习惯。",
                "loop config show",
            ),
        ))
    elif topic == "config":
        conflicts = list(config_summary.get("conflicts") or [])
        if not config_summary.get("ok", True):
            summary = "检测到本地偏好或提示词配置存在异常，已为你保留只读诊断结果，建议先修复配置再继续推进。"
        elif conflicts:
            summary = f"当前存在 {len(conflicts)} 项个人与工程偏好冲突（按规则以工程配置优先），可先核对是否符合预期。"
        elif config_summary.get("has_personal_preferences") or config_summary.get("has_repo_preferences"):
            summary = "已读取当前生效的分层习惯配置（个人与工程偏好状态正常），未对本地配置做任何修改。"
        else:
            summary = "当前尚未自定义个人或工程偏好文件，正在沿用内置默认规则，你可以按需让搭档帮你整理配置草案。"
        if config_summary.get("deprecation_notices"):
            summary += "有旧配置项已合并，可按兼容提示清理。"
            recs.append(HelpRecommendation(
                "medium", "旧配置项已合并", "核对兼容提示，将仍需保留的设置迁到对应的新键",
                "请列出旧键与现行设置的对应关系，等我确认后再调整。", "loop config check --json",
            ))
        recs.append(HelpRecommendation(
            "high" if (not config_summary.get("ok", True) or conflicts) else "medium",
            "需要查看或调整个人/工程习惯配置与卡点规则",
            "先只读核对当前生效配置与冲突项，确认后再由搭档更新对应偏好文件",
            "请帮我检查当前个人和工程的 Loop 偏好配置，用大白话说明生效规则与冲突项，先出调整建议再由我确认。",
            "loop config check --json",
        ))
    else:
        seen_issues: set[str] = set()
        order = ("blocked", "waiting_user", "retro", "running") if topic == "blocked" else WORK_STATE_PRIORITY
        for bucket_name in order:
            for item in buckets[bucket_name]:
                ref = str(item.get("issue") or "")
                if ref in seen_issues:
                    continue
                seen_issues.add(ref)
                if bucket_name == "waiting_user":
                    asks = list(item.get("unanswered_asks") or [])
                    ask_topic = _sanitize_plain_text(str(asks[0].get("topic") or "关键节点确认")) if asks else "关键节点确认"
                    opts = [str(o) for o in (asks[0].get("options") or [])] if asks else []
                    opt_hint = f"（可选：{' / '.join(opts)}）" if opts else ""
                    recs.append(HelpRecommendation(
                        "high", f"需求 {_issue_label(item)} 正在等待你确认：{ask_topic}{opt_hint}",
                        "查看确认要点并告诉搭档你的决定，确认后流程才会继续推进",
                        f"请用大白话给我讲清楚 {ref} 当前等我确认的「{ask_topic}」有哪些选项、各自影响和你的推荐，我确认后再执行。",
                        f"loop status --issue {ref} --json",
                    ))
                elif bucket_name == "blocked":
                    item_meta = meta_map.get(ref)
                    obs = _obs_clause(item, is_session_context=True)
                    if _is_takeover_pending(item, item_meta):
                        recs.append(HelpRecommendation(
                            "high",
                            f"需求 {_issue_label(item)} 处于新机待接管状态（本机暂无该单写入日志，{obs}），已暂停自动推进",
                            f"禁止干等：请先确认旧机已停止写入，再由搭档执行 `loop sync --adopt-log --issue {ref}` 完成接管（或整体拷入旧机写入日志）",
                            f"需求 {ref} 在本机处于待接管状态，请先确认旧机已停止写入，再帮我执行接管同步并汇报当前真实状态。",
                            f"loop status --issue {ref} --json",
                        ))
                    elif _is_session_exited_pending_patrol(item) and not (item.get("blocked") or item.get("blockers")):
                        cur_name = _sanitize_plain_text(str((item.get("current_unit") or {}).get("name") or "当前阶段"))
                        recs.append(HelpRecommendation(
                            "high",
                            f"需求 {_issue_label(item)} 的「{cur_name}」工作会话已退出或未见运行，正等待巡检复核（{obs}）",
                            f"不要当作正常推进干等；可先运行只读巡检预演核实，或由巡检执行 `loop patrol --issue {ref}` 确认是否失联并推进后续处置",
                            f"需求 {ref} 的工作会话已退出但还没交回执，请帮我核实是否失联并按巡检流程处理，不要干等。",
                            f"loop patrol --dry-run --issue {ref}",
                        ))
                    else:
                        recs.append(HelpRecommendation(
                            "high",
                            f"需求 {_issue_label(item)} 当前卡住：{_blocker_plain_reason(item)}（{_obs_clause(item, is_session_context=False)}）",
                            "先让搭档定位根因并给出处置方案，不要盲目重跑",
                            f"需求 {ref} 现在卡住了，请帮我查清楚真正原因并给出下一步可选方案和风险，先别擅自改动。",
                            f"loop status --issue {ref} --json",
                        ))
                elif bucket_name == "retro":
                    recs.append(HelpRecommendation(
                        "medium", f"需求 {_issue_label(item)} 已进入复盘收尾阶段",
                        "查看复盘结论与改进建议，逐项勾选确认后再决定是否落地",
                        f"请把需求 {ref} 的复盘事实和改进建议用大白话整理给我，哪些要改、改到哪一层都等我确认后再落地。",
                        f"loop status --issue {ref} --json",
                    ))
                else:
                    cur_name = _sanitize_plain_text(str((item.get("current_unit") or {}).get("name") or "当前阶段"))
                    if _is_host_snapshot_unknown(item):
                        obs = _obs_clause(item, is_session_context=True)
                        recs.append(HelpRecommendation(
                            "medium",
                            f"需求 {_issue_label(item)} 处于「{cur_name}」，当前无可信宿主快照，会话实际运行状态未知（{obs}）",
                            f"未确认是否仍在运行；当前巡检配置周期为每 {patrol_interval_minutes} 分钟（不代表巡检会话一定在跑），请核实巡检是否在运行，或先运行只读巡检预演复查",
                            f"需求 {ref} 当前没有可信的会话快照、运行状态未知，请帮我核实巡检是否在运行并复查最新进展。",
                            f"loop patrol --dry-run --issue {ref}",
                        ))
                    elif _has_verified_running_session(item):
                        obs = _obs_clause(item, is_session_context=True)
                        recs.append(HelpRecommendation(
                            "medium",
                            f"需求 {_issue_label(item)} 正在推进「{cur_name}」（会话在跑，{obs}）",
                            "当前会话正在运行中，可等待本阶段产出结果；需要了解细节时可向搭档要一份大白话进展摘要",
                            f"请用大白话同步一下需求 {ref} 的最新进展，告诉我目前完成到哪、还有没有需要我拍板的事项。",
                            f"loop status --issue {ref} --json",
                        ))
                    else:
                        obs = _obs_clause(item, is_session_context=False)
                        recs.append(HelpRecommendation(
                            "medium",
                            f"需求 {_issue_label(item)} 处于「{cur_name}」待调度推进（当前尚未开启或无运行中的工作会话，{obs}）",
                            "当前没有运行中的工作会话，不要误以为后台正在执行；请先唤醒调度推进下一步动作，或只读查看待执行动作",
                            f"需求 {ref} 已开工但目前没有运行中的工作会话，请帮我唤醒调度并确认下一步该派什么活。",
                            f"loop next --issue {ref} --json",
                        ))
        if not recs and buckets["idle"]:
            for item in buckets["idle"]:
                ref = str(item.get("issue") or "")
                lc = str(item.get("lifecycle") or "")
                if lc == "已结束":
                    recs.append(HelpRecommendation(
                        "low", f"需求 {_issue_label(item)} 已结束（已完成收尾归档）",
                        "如需回顾历史过程可只读查看需求状态，或向搭档发起新的后续需求",
                        f"请帮我用大白话回顾一下已结束需求 {ref} 的最终结论和遗留事项，暂不新开任务。",
                        f"loop status --issue {ref} --include-ended --json",
                    ))
                else:
                    recs.append(HelpRecommendation(
                        "medium", f"需求 {_issue_label(item)} 当前处于「{lc or '未开工/已停'}」状态",
                        f"如需启动或恢复推进，请先让搭档核对推进路线与卡点，确认后由搭档执行 `loop record run --issue {ref} --file <含 state: on 的文件> --json` 开工（格式见 `loop record --help`）",
                        f"需求 {ref} 目前处于暂停或未开工状态，请先帮我核对当前进展和路线，确认后再决定是否继续推进。",
                        f"loop status --issue {ref} --json",
                    ))
        if not recs:
            recs.append(HelpRecommendation(
                "low", "当前没有正在运行或等待拍板的活跃需求",
                "如需推进新需求，可直接把背景和目标发给搭档立项",
                "我有一个新需求想用 Loop 推进，目标是……，请先帮我澄清范围和分档，暂不直接改代码。",
                "loop status --include-ended --json",
            ))
        if topic == "waiting_user":
            summary = f"目前有 {len(buckets['waiting_user'])} 个需求在等你确认拍板，优先处理 {_issue_label(buckets['waiting_user'][0])}；如需了解细节，可直接把下方话术发给搭档。"
        elif topic == "blocked":
            first_blk = buckets["blocked"][0]
            first_blk_ref = str(first_blk.get("issue") or "")
            if _is_takeover_pending(first_blk, meta_map.get(first_blk_ref)):
                first_blk_obs = _obs_clause(first_blk, is_session_context=True)
                summary = (
                    f"目前有 {len(buckets['blocked'])} 个需求待处理，优先处理 {_issue_label(first_blk)}："
                    f"新机待接管（本机暂无该单写入日志，{first_blk_obs}），已暂停自动推进，不要干等，"
                    f"请确认旧机停写后先执行 `loop sync --adopt-log --issue {first_blk_ref}`。"
                )
            elif _is_session_exited_pending_patrol(first_blk) and not (first_blk.get("blocked") or first_blk.get("blockers")):
                first_blk_obs = _obs_clause(first_blk, is_session_context=True)
                summary = (
                    f"目前有 {len(buckets['blocked'])} 个需求待处理，优先处理 {_issue_label(first_blk)}："
                    f"工作会话已退出或未见运行，正等待巡检复核（{first_blk_obs}），请不要当作正常推进干等。"
                )
            else:
                first_blk_obs = _obs_clause(first_blk, is_session_context=False)
                summary = (
                    f"目前有 {len(buckets['blocked'])} 个需求遇到阻塞卡点，优先排查 {_issue_label(first_blk)}"
                    f"（{_blocker_plain_reason(first_blk)}，{first_blk_obs}）。"
                )
        elif topic == "retro":
            summary = f"目前有 {len(buckets['retro'])} 个需求处于复盘阶段（如 {_issue_label(buckets['retro'][0])}），可以查看复盘结论并确认后续改进项。"
        elif topic == "running":
            first_run = buckets["running"][0]
            if _is_host_snapshot_unknown(first_run):
                first_run_obs = _obs_clause(first_run, is_session_context=True)
                summary = (
                    f"目前有 {len(buckets['running'])} 个需求在台账上处于推进中（如 {_issue_label(first_run)}，{first_run_obs}），"
                    f"但当前无可信宿主快照、会话状态未知；巡检配置周期为每 {patrol_interval_minutes} 分钟（不代表巡检会话一定在跑），"
                    "请核实巡检是否在运行，或先运行只读巡检复查。"
                )
            elif _has_verified_running_session(first_run):
                first_run_obs = _obs_clause(first_run, is_session_context=True)
                summary = (
                    f"目前有 {len(buckets['running'])} 个需求有会话正在运行（如 {_issue_label(first_run)}，{first_run_obs}），"
                    "暂无需要你立即处理的卡点。"
                )
            else:
                first_run_obs = _obs_clause(first_run, is_session_context=False)
                summary = (
                    f"目前有 {len(buckets['running'])} 个需求已开工、正等待调度推进（如 {_issue_label(first_run)}，"
                    f"当前尚未开启或无运行中的工作会话，{first_run_obs}），请唤醒调度推进下一步。"
                )
        elif buckets["idle"]:
            first_idle = buckets["idle"][0]
            first_lc = str(first_idle.get("lifecycle") or "")
            if first_lc == "已结束":
                summary = f"查询到的需求 {_issue_label(first_idle)} 已结束归档，当前无待处理的活跃操作；如需回顾或立项后续需求，可将下方话术发给搭档。"
            else:
                first_idle_ref = str(first_idle.get("issue") or "")
                summary = (
                    f"查询到的需求 {_issue_label(first_idle)} 当前处于「{first_lc or '未开工/已停'}」状态，暂未在推进；"
                    f"如需启动或恢复，请先与搭档确认路线并由搭档执行 `loop record run --issue {first_idle_ref} --file <含 state: on 的文件> --json` 开工。"
                )
        else:
            summary = "当前没有进行中或待你拍板的活跃需求，环境状态清晰，随时可以向搭档发起新需求。"

    if not config_summary.get("ok", True) and topic != "config":
        recs.append(HelpRecommendation(
            "high", "检测到本地偏好或提示词配置存在校验异常",
            "先运行只读配置校验定位报错文件与字段，再由搭档协助修正",
            "我本地的 Loop 配置检查有报错，请帮我看一下具体是哪一项写错了并给出最小修复建议。",
            "loop config check --json",
        ))
    if doctor_summary.get("ok") is False and not (topic == "setup" and decision is not None and decision.entry_mode == "bootstrap_machine"):
        recs.append(HelpRecommendation(
            "medium", "本机环境或宿主能力自检发现未就绪项",
            "运行只读自检查看缺失的命令行工具或未核验项，补齐后再正式推进",
            "请帮我核对一下 Loop 环境自检结果，告诉我缺了哪项工具或能力、该怎么补齐。",
            "loop doctor --format text",
        ))
    return _sanitize_plain_text(summary), recs


def format_help_text(payload: Mapping[str, Any]) -> str:
    """Render plain-language Chinese guidance output for non-JSON `loop help`."""
    topic = str(payload.get("topic") or "setup")
    doc, cfg = payload.get("doctor_summary") or {}, payload.get("config_summary") or {}
    if doc.get("skipped") or doc.get("ok") is None:
        doc_label = "未检查（仅查技能）"
    elif doc.get("ok"):
        doc_label = "通过"
    else:
        doc_label = "待处理"
    ob, wk, em = payload.get("onboarding_state"), str(payload.get("work_state") or "unknown"), payload.get("entry_mode")
    if ob is not None and em is not None:
        status_line = (
            f"当前状态：{ONBOARDING_STATE_LABELS.get(ob, str(ob))} ｜ "
            f"{WORK_STATE_LABELS.get(wk, wk)} ｜ 入口：{ENTRY_MODE_LABELS.get(em, str(em))}"
        )
    else:
        status_line = f"当前状态：未检查（仅查技能） ｜ {WORK_STATE_LABELS.get(wk, wk)} ｜ 入口：仅查技能"
    lines: list[str] = [
        f"Loop 只读向导（主题：{_TOPIC_LABELS.get(topic, topic)}）",
        status_line,
        f"现状说明：{payload.get('plain_summary', '')}",
        f"环境与配置：环境自检={doc_label} | 配置检查={'通过' if cfg.get('ok') else '异常'} | 需求状态={'已读取' if payload.get('status_available') else '未加载'}",
    ]
    patrol_cap = payload.get("patrol_capability")
    if isinstance(patrol_cap, Mapping) and patrol_cap.get("summary"):
        lines.append(f"巡检能力：{patrol_cap['summary']}")
    if cfg.get("error"):
        lines.append(f"配置异常：{cfg['error']}")
    if topic == "config":
        if cfg.get("deprecation_notices"):
            lines.append("配置兼容提示：")
            lines.extend(f"  - {notice}" for notice in cfg["deprecation_notices"])
        overview = cfg.get("models_overview")
        if overview:
            lines.append(f"模型槽位概览：共 {overview['total_slots']} 个，已单独配置 {overview['configured_count']} 个")
            sources = {"explicit": "单独配置", "stage_fallback": "沿用 stage", "host_default": "宿主默认"}
            for slot in overview["slots"]:
                source = sources[slot["effective_source"]]
                lines.append(f"  - {slot['role']}（{slot['duty']}）{source}，候选 {slot['candidate_count']} 个")
                lines.append(f"    {slot['trigger']}。{slot['pairing_hint']}。")
        if cfg.get("optional_suggestions"):
            lines.append("可选配置建议：")
            lines.extend(f"  - {item['cmd']}  {item['why']}" for item in cfg["optional_suggestions"])
    recs = list(payload.get("recommendations") or [])
    if recs:
        lines.append("建议动作与搭档话术：")
        prio_cn = {"high": "高", "medium": "中", "low": "低"}
        for idx, rec in enumerate(recs, start=1):
            p = prio_cn.get(str(rec.get("priority")), str(rec.get("priority")))
            lines.extend((
                f"  {idx}. [优先级:{p}] {rec.get('situation', '')}",
                f"     建议：{rec.get('action', '')}",
                f"     发给搭档：{rec.get('partner_prompt', '')}",
                f"     只读命令：{rec.get('readonly_cmd_hint', '')}",
            ))
    skills = list(payload.get("skills") or [])
    if skills:
        lines.append("相关辅助技能：")
        lines.extend(f"  - {sk.get('name')}（{sk.get('source')}）：{sk.get('summary', '')} -> {sk.get('path')}" for sk in skills)
    lines.extend(format_next_steps_lines(payload.get("next_steps") or []))
    lines.append(str(payload.get("guardrail") or HELP_GUARDRAIL))
    lines.extend(format_update_notice_lines(payload.get("update_summary")))
    return "\n".join(lines)


def run_help(
    args: argparse.Namespace, *, cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None, runner: SubprocessRunner | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute read-only `loop help` aggregation and return `(exit_code, payload)`."""
    eff_env = os.environ if env is None else env
    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()

    raw_issue = getattr(args, "issue", None)
    if raw_issue is not None and not str(raw_issue).strip():
        raise ValidationError("显式指定的 --issue 不能为空")
    issue_ref: str | None = str(raw_issue).strip() if raw_issue is not None else None

    env_cfg = (eff_env.get("LOOP_CONFIG") or "").strip()
    cfg_flag_explicit = bool(getattr(args, "_config_explicit", False))
    config_explicit = cfg_flag_explicit or bool(env_cfg)
    raw_cfg = getattr(args, "config", ".loop-config.json") if (cfg_flag_explicit or not env_cfg) else env_cfg
    cfg_path = Path(raw_cfg) if Path(raw_cfg).is_absolute() else (eff_cwd / raw_cfg)

    env_store = (eff_env.get("LOOP_STORE") or "").strip()
    store_flag_explicit = bool(getattr(args, "_store_explicit", False))
    store_explicit = store_flag_explicit or bool(env_store)
    raw_store = getattr(args, "store", ".fake-forge.json") if (store_flag_explicit or not env_store) else env_store
    store_path = Path(raw_store) if Path(raw_store).is_absolute() else (eff_cwd / raw_store)

    try:
        resolved_home: str | None = active_loop_home(env=eff_env)
    except ValueError:
        resolved_home = None

    raw_repo_dir = getattr(args, "repo_dir", None)
    explicit_repo_dir: Path | None = None
    if isinstance(raw_repo_dir, str) and raw_repo_dir.strip():
        rd = Path(raw_repo_dir.strip())
        explicit_repo_dir = rd if rd.is_absolute() else (eff_cwd / rd)

    skill_arg, list_all_skills = getattr(args, "skill", None), bool(getattr(args, "skills", False))
    explicit_skill = resolve_skill_path(skill_arg, loop_home=resolved_home, env=eff_env) if skill_arg is not None else None

    cli_explicit_status_target = bool(
        issue_ref is not None
        or store_flag_explicit
        or cfg_flag_explicit
        or getattr(args, "forge", None) is not None
    )
    retro_guide = getattr(args, "topic", None) == "retro"
    skill_only_mode = bool((skill_arg is not None or list_all_skills or retro_guide) and not cli_explicit_status_target)

    if not skill_only_mode:
        if config_explicit and not cfg_path.is_file():
            raise FileNotFoundError(f"显式指定的配置文件不存在: {cfg_path}")
        if store_explicit and not store_path.is_file():
            raise FileNotFoundError(f"显式指定的 store 文件不存在: {store_path}")

    if skill_only_mode:
        doctor_summary = {
            "ok": None, "skipped": True,
            "cli_tools": {}, "hooks_ready": None, "failed_checks": [],
        }
    else:
        doctor_summary = _collect_doctor_summary(cfg_path=cfg_path, config_explicit=config_explicit, cwd=eff_cwd, env=eff_env)

    explicit_target = _has_explicit_target(args, eff_env)
    status_available, status_payload = False, None
    issue_meta: dict[str, dict[str, Any]] = {}
    runtime_config: Mapping[str, Any] | None = None
    probe_result: OriginProbeResult | None = None
    probe_cwd = explicit_repo_dir if explicit_repo_dir is not None else eff_cwd
    local_home = Path(resolved_home) if (resolved_home and not (os.name != "nt" and is_windows_style_path(resolved_home))) else None

    if not skill_only_mode:
        home_cfg_exists = bool(local_home is not None and (local_home / ".loop-config.json").is_file())
        if not explicit_target:
            probe_result = probe_origin_remote(probe_cwd, runner=runner)

        cold_start = False
        if not explicit_target and not home_cfg_exists and not store_path.is_file():
            assert probe_result is not None
            if probe_result.status == "git_error":
                raise RuntimeError(probe_result.error or "无法检测当前目录的 git origin 远端，请检查 Git 环境")
            if probe_result.status == "no_remote":
                cold_start = True

        has_legacy_json_prefs = any(
            isinstance(c, dict) and c.get("name") == "config" and "已移除的旧 JSON 偏好键" in str(c.get("error") or "")
            for c in (doctor_summary.get("failed_checks") or [])
        )
        if not cold_start and not has_legacy_json_prefs:
            runtime_args = argparse.Namespace(
                forge=getattr(args, "forge", None), store=str(store_path), config=str(cfg_path),
                _store_explicit=store_flag_explicit, _config_explicit=config_explicit,
                issue=issue_ref,
                repo_dir=str(explicit_repo_dir) if explicit_repo_dir is not None else None,
                host_sessions=getattr(args, "host_sessions", None),
                host_terminate_cmd=getattr(args, "host_terminate_cmd", None),
            )
            try:
                runtime = build_cli_runtime(
                    runtime_args, env=eff_env, cwd=probe_cwd, runner=runner,
                    fake_forge_cls=lambda p: FakeForge(p, read_only=True), config_loader=load_config,
                )
            except LegacyJsonPreferenceError:
                runtime = None
            if runtime is not None:
                runtime_config = runtime.config
                if runtime.mode == "fake" and not store_path.is_file():
                    if explicit_target:
                        raise FileNotFoundError(f"指定的 store 文件不存在: {store_path}")
                else:
                    status_payload, issue_meta = _load_status_readonly_with_meta(
                        runtime.forge, runtime.config, issue_ref=issue_ref,
                        include_ended=bool(getattr(args, "include_ended", False)),
                        write_log=runtime.write_log, host_store=runtime.host_store,
                    )
                    if issue_ref and not status_payload.get("issues"):
                        raise ValidationError(f"未找到需求 {issue_ref}（不存在、未分配给当前 owner 或缺少 loop 标签）")
                    status_available = True

    if explicit_repo_dir is not None:
        resolved_repo_dir: Path | None = explicit_repo_dir
    else:
        resolved_repo_dir = resolve_repo_dir_for_issue(
            runtime_config, issue_ref, cwd=eff_cwd, loop_home=resolved_home, discover_from_cwd=True,
        )
    config_summary, effective_models = _collect_config_summary(
        resolved_home=resolved_home, resolved_repo_dir=resolved_repo_dir,
        cfg_path=cfg_path,
        config_explicit=(cfg_flag_explicit if skill_only_mode else config_explicit),
        env=eff_env,
        local_home=local_home,
    )

    buckets = _classify_issues(status_payload, issue_meta=issue_meta)
    work_state: WorkState = _derive_work_state(status_available, buckets)
    machine_facts: MachineFacts | None = None
    repo_facts: RepoFacts | None = None
    decision: EntryDecision | None = None
    trusted_cfg: Mapping[str, Any] | None = None

    if not skill_only_mode:
        trusted_cfg = _load_trusted_config(cfg_path, config_explicit, local_home)
        registered_repos = _repo_names(trusted_cfg)
        retired_overrides = tuple(str(p) for p in find_retired_skill_overrides(resolved_home, env=eff_env))
        machine_facts = MachineFacts(
            ready=bool(doctor_summary.get("ok")),
            registered_repo_count=len(registered_repos), retired_skill_overrides=retired_overrides,
        )
        repo_facts = RepoFacts.not_applicable() if explicit_target else _build_repo_facts(
            probe_result, probe_cwd, registered_repos=registered_repos,
            trusted_repos_cfg=_repo_config_map(trusted_cfg), runner=runner,
        )
        decision = derive_entry(machine_facts, repo_facts, work_state, explicit_target=explicit_target)

    topic = _select_topic(
        requested_topic=str(getattr(args, "topic", "auto") or "auto"),
        question_intent=_detect_question_intent(getattr(args, "question", None)),
        skill_only_mode=skill_only_mode, status_available=status_available, buckets=buckets,
        entry_mode=decision.entry_mode if decision is not None else None, explicit_target=explicit_target,
    )
    skills_out = _resolve_recommended_skills(
        topic, explicit_skill=explicit_skill, list_all_skills=list_all_skills, loop_home=resolved_home, env=eff_env,
    )
    plain_summary, recs = _build_recommendations_and_summary(
        topic=topic, buckets=buckets, doctor_summary=doctor_summary, config_summary=config_summary,
        explicit_skill=explicit_skill, list_all_skills=list_all_skills, skills_out=skills_out,
        decision=decision, machine=machine_facts, repo=repo_facts, issue_meta=issue_meta,
    )
    eff_cfg_out = config_summary.get("effective_summary") if isinstance(config_summary.get("effective_summary"), Mapping) else {}
    raw_patrol_int = eff_cfg_out.get("patrol_interval_minutes")
    patrol_int_out = int(raw_patrol_int) if isinstance(raw_patrol_int, int) and not isinstance(raw_patrol_int, bool) and raw_patrol_int > 0 else 15
    observations: list[dict[str, Any]] = []
    if status_available and isinstance(status_payload, Mapping):
        for st_item in status_payload.get("issues") or ():
            if not isinstance(st_item, Mapping):
                continue
            obs_ref = str(st_item.get("issue") or "")
            obs_meta = issue_meta.get(obs_ref)
            sit_kind = _classify_issue_situation(st_item, obs_meta)
            observations.append({
                "issue": obs_ref,
                "situation": sit_kind,
                "last_observed_at": obs_meta.get("last_observed_at") if isinstance(obs_meta, Mapping) else None,
                "observed_source": obs_meta.get("observed_source") if isinstance(obs_meta, Mapping) else "none",
                "configured_patrol_interval_minutes": patrol_int_out if sit_kind == "host_snapshot_unknown" else None,
            })
    primary_issue = next((str(buckets[k][0].get("issue") or "") for k in WORK_STATE_PRIORITY if buckets[k]), None) or None
    if skill_only_mode:
        next_steps = (
            [{"cmd": f"loop help --skill {explicit_skill.name} --json", "writes": False, "why": "按 JSON 格式读取该辅助技能的本机绝对路径"}]
            if explicit_skill is not None
            else [{"cmd": "loop help --skills --json", "writes": False, "why": "查看全部可用辅助技能的本机路径"}]
        )
        onboarding_payload: dict[str, Any] = {"machine": None, "repo": None}
    else:
        assert decision is not None and machine_facts is not None and repo_facts is not None
        if topic == "config":
            next_steps = [{"cmd": "loop config check --json", "writes": False, "why": "只读核对当前分层偏好配置与冲突项"}]
        elif topic == "skills":
            next_steps = [{"cmd": "loop help --skills --json", "writes": False, "why": "查看全部可用辅助技能的本机路径"}]
        else:
            next_steps = next_steps_for(decision, repo_facts, machine_ready=machine_facts.ready, primary_issue=primary_issue)
        onboarding_payload = {"machine": machine_facts.to_dict(), "repo": repo_facts.to_dict()}

    if retro_guide:
        next_steps = [{"cmd": "loop help --skill xxn-lite-loop-retro --json", "writes": False,
                       "why": "查看独立复盘的只读步骤与确认边界"}]

    update_summary = read_update_summary(loop_home=resolved_home, env=eff_env)
    sched_needed = False
    patrol_needed = False
    if status_available and isinstance(status_payload, Mapping):
        st_summary = status_payload.get("summary") if isinstance(status_payload.get("summary"), Mapping) else {}
        sched_needed = not bool(st_summary.get("idle", True))
        patrol_needed = bool(st_summary.get("patrol_needed", False))
    wakeup_payload = build_wakeup_signals(
        config=runtime_config if isinstance(runtime_config, Mapping) else trusted_cfg,
        models=effective_models,
        cwd=eff_cwd,
        repo_dir=resolved_repo_dir,
        scheduler_needed=sched_needed,
        scheduler_reason="当前存在待推进动作或在途会话，请按需唤醒或复用调度会话" if sched_needed else "",
        patrol_needed=patrol_needed,
        patrol_reason="当前存在活跃会话或待推进需求，请按需唤醒或复用巡检会话" if patrol_needed else "",
        issue_ref=issue_ref or primary_issue,
    )
    raw_hs_arg = getattr(args, "host_sessions", None)
    patrol_capability = summarize_patrol_capability(
        probe_zero_token_patrol_capability(
            host_sessions=raw_hs_arg if isinstance(raw_hs_arg, str) else None,
            config=runtime_config if isinstance(runtime_config, Mapping) else trusted_cfg,
            loop_home=resolved_home,
            env=eff_env,
        )
    )
    return 0, {
        "schema_version": HELP_SCHEMA_VERSION, "readonly": True, "status_available": status_available, "topic": topic,
        "onboarding_state": decision.onboarding_state if decision is not None else None,
        "work_state": work_state, "entry_mode": decision.entry_mode if decision is not None else None,
        "pending_setup": list(decision.pending_setup) if decision is not None else [],
        "onboarding": onboarding_payload, "next_steps": next_steps,
        "plain_summary": plain_summary, "doctor_summary": doctor_summary, "config_summary": config_summary,
        "patrol_capability": patrol_capability,
        "observations": observations,
        "recommendations": [rec.to_dict() for rec in recs], "skills": skills_out,
        "update_summary": update_summary.to_dict(), "wakeup": wakeup_payload, "guardrail": HELP_GUARDRAIL,
    }


def _read_optional_hints_text(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def read_method_bundle_markdown(
    name: str,
    *,
    repo_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Assemble pure Markdown bundle: active `common.md` + `<name>.md` (deduped) + optional repo/personal `hints.md`."""
    eff_env = os.environ if env is None else env
    eff_cwd = Path(cwd) if cwd is not None else Path.cwd()

    sections: list[str] = []
    methods = ("common",) if name == "common" else ("common", name)
    for method in methods:
        _, source, text = resolve_method_file(method)
        sections.append(f"> [方法论] `{method}.md`（来源：{source}）\n\n{text.strip()}")

    home_str: str | None = str(loop_home) if loop_home is not None else None
    if home_str is None:
        try:
            home_str = active_loop_home(env=eff_env)
        except ValueError:
            home_str = None
    local_home = (
        Path(home_str)
        if (home_str and not (os.name != "nt" and is_windows_style_path(home_str)))
        else None
    )

    resolved_repo_dir: Path | None = None
    if repo_dir is not None and str(repo_dir).strip():
        rd = Path(str(repo_dir).strip())
        cand_repo = rd if rd.is_absolute() else (eff_cwd / rd)
    else:
        cand_repo = _discover_repo_dir_from_cwd(eff_cwd, local_home)
    if cand_repo is not None:
        if local_home is None or _norm_path(cand_repo / ".xxn-loop") != _norm_path(local_home):
            resolved_repo_dir = cand_repo

    seen_hint_paths: set[Path] = set()
    hint_candidates: list[tuple[str, str, Path]] = []
    if resolved_repo_dir is not None:
        hint_candidates.append(("仓库", ".xxn-loop/hints.md", resolved_repo_dir / ".xxn-loop" / "hints.md"))
    if local_home is not None:
        hint_candidates.append(("个人", "<loop_home>/hints.md", local_home / "hints.md"))

    for source_label, logical_path, hint_path in hint_candidates:
        norm_hint = _norm_path(hint_path)
        if norm_hint in seen_hint_paths:
            continue
        seen_hint_paths.add(norm_hint)
        hint_text = _read_optional_hints_text(hint_path)
        if hint_text:
            sections.append(
                f"> [提示词] `{logical_path}`（来源：{source_label}；仅作提醒，与 Loop 规范或工程规范冲突时让位）\n\n{hint_text}"
            )

    if local_home is not None and name in {"intake", "planning", "delivery", "fix"}:
        prefs = resolve_layered_config(loop_home=local_home, env=eff_env).effective
        slot = serialize_model_slot_value(prefs.models["subagent"])
        if slot is not None:
            sections.append(
                "> [本机配置] `models.subagent`（仅用于内环，勿写入共享简报与回执）\n\n"
                f"{json.dumps(slot, ensure_ascii=False)}\n\n{MODEL_ROLE_GUIDANCE['subagent']['pairing_hint']}。"
            )

    return "\n\n---\n\n".join(sections) + "\n"


@readonly_etag_cache_scope()
def cmd_help(args: argparse.Namespace) -> int:
    """Read-only `loop help` CLI handler."""
    method_arg = getattr(args, "method", None)
    bundle_flag = bool(getattr(args, "bundle", False))
    if bundle_flag and method_arg is None:
        print("ERROR: --bundle 必须与 --method <名称> 配合使用", file=sys.stderr)
        return 1
    if method_arg is not None:
        try:
            if bundle_flag:
                text = read_method_bundle_markdown(
                    method_arg,
                    repo_dir=getattr(args, "repo_dir", None),
                )
            else:
                text = read_method_markdown(method_arg)
        except (ValidationError, ValueError, OSError, UnicodeDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if text:
            sys.stdout.write(text if text.endswith("\n") else f"{text}\n")
        return 0
    try:
        rc, payload = run_help(args)
    except (ForgeNetworkError, ForgeRateLimitError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("下一步：稍后重试；持续失败时运行 loop doctor --format text", file=sys.stderr)
        return 3
    except (ForgeError, ValidationError, WriteLogCorruptedError, RuntimeError, TimeoutError, KeyError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print(help_error_next_step(str(exc), is_auth=isinstance(exc, ForgeAuthError)), file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2) if getattr(args, "json", False) else format_help_text(payload))
    return rc
