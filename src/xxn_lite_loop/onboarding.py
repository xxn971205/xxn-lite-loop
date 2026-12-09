"""Pure stdlib onboarding state model, entry derivation, and human-facing next-step templates."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "ENTRY_MODES", "ENTRY_MODE_LABELS", "EntryDecision", "EntryMode", "MachineFacts",
    "ONBOARDING_STATES", "ONBOARDING_STATE_LABELS", "OnboardingState", "PendingSetup",
    "REGISTRATION_LABELS", "RepoFacts", "RepoRegistration", "VERIFY_BEGIN", "VERIFY_END",
    "WORK_STATES", "WORK_STATE_LABELS", "WORK_STATE_PRIORITY", "WorkState",
    "bootstrap_machine_card", "classify_repo_registration", "derive_entry", "detect_ci_files",
    "format_next_steps_lines", "help_error_next_step", "machine_next_step_lines",
    "next_steps_for", "onboard_repo_card", "read_verify_hint",
]

OnboardingState = Literal["machine_cold", "repo_unregistered", "repo_half_configured", "ready"]
WorkState = Literal["unknown", "idle", "running", "retro", "blocked", "waiting_user"]
EntryMode = Literal["bootstrap_machine", "onboard_repo", "attend_work", "fast_lane"]
PendingSetup = Literal["bootstrap_machine", "onboard_repo", "rename_skill_override"]
RepoRegistration = Literal["registered", "unbound", "unregistered", "not_applicable"]

ONBOARDING_STATES: tuple[OnboardingState, ...] = ("machine_cold", "repo_unregistered", "repo_half_configured", "ready")
WORK_STATES: tuple[WorkState, ...] = ("unknown", "idle", "running", "retro", "blocked", "waiting_user")
ENTRY_MODES: tuple[EntryMode, ...] = ("bootstrap_machine", "onboard_repo", "attend_work", "fast_lane")
WORK_STATE_PRIORITY: tuple[WorkState, ...] = ("waiting_user", "blocked", "retro", "running")

ONBOARDING_STATE_LABELS: Mapping[str, str] = {
    "machine_cold": "本机未就绪", "repo_unregistered": "本仓未登记",
    "repo_half_configured": "本仓待补登记", "ready": "已就绪",
}
WORK_STATE_LABELS: Mapping[str, str] = {
    "unknown": "未读取", "idle": "空闲", "running": "推进中",
    "retro": "复盘中", "blocked": "有阻塞", "waiting_user": "等你拍板",
}
ENTRY_MODE_LABELS: Mapping[str, str] = {
    "bootstrap_machine": "本机初始化", "onboard_repo": "仓库接入",
    "attend_work": "处理待办", "fast_lane": "直接推进",
}
REGISTRATION_LABELS: Mapping[str, str] = {
    "registered": "已登记", "unbound": "已登记（本地路径待更新）",
    "unregistered": "未登记", "not_applicable": "不适用",
}

VERIFY_BEGIN = "<!-- loop-init:verify-begin -->"
VERIFY_END = "<!-- loop-init:verify-end -->"
_VERIFY_BLOCK_RE = re.compile(rf"{re.escape(VERIFY_BEGIN)}(.*?){re.escape(VERIFY_END)}", re.DOTALL)
_VERIFY_LINE_RE = re.compile(r"^\s*(?:-\s*)?本地验证命令[：:]\s*`([^`\r\n]+)`\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\r\n]+)`")


@dataclass(frozen=True)
class MachineFacts:
    ready: bool
    profiled: bool
    registered_repo_count: int
    retired_skill_overrides: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "profiled": self.profiled,
            "registered_repo_count": self.registered_repo_count,
            "retired_skill_overrides": list(self.retired_skill_overrides),
        }


@dataclass(frozen=True)
class RepoFacts:
    registration: RepoRegistration
    in_git_repo: bool
    slug: str | None
    forge: str | None
    host: str | None
    repo_dir: str | None
    team_hints: bool
    known_verify_cmd: str | None
    has_ci: bool | None

    @classmethod
    def not_applicable(cls) -> RepoFacts:
        return cls("not_applicable", False, None, None, None, None, False, None, None)

    def to_dict(self) -> dict[str, Any]:
        if self.registration == "not_applicable":
            return {
                "registration": "not_applicable", "in_git_repo": None, "slug": None, "forge": None,
                "host": None, "repo_dir": None, "team_hints": None, "known_verify_cmd": None, "has_ci": None,
            }
        return {
            "registration": self.registration, "in_git_repo": self.in_git_repo, "slug": self.slug,
            "forge": self.forge, "host": self.host, "repo_dir": self.repo_dir, "team_hints": self.team_hints,
            "known_verify_cmd": self.known_verify_cmd, "has_ci": self.has_ci,
        }


@dataclass(frozen=True)
class EntryDecision:
    onboarding_state: OnboardingState
    work_state: WorkState
    entry_mode: EntryMode
    pending_setup: tuple[PendingSetup, ...]


def _same_path(left: str | Path, right: str | Path) -> bool:
    try:
        left_norm = os.path.normcase(str(Path(left).expanduser().resolve()))
        right_norm = os.path.normcase(str(Path(right).expanduser().resolve()))
    except OSError:
        left_norm = os.path.normcase(os.path.abspath(os.path.expanduser(str(left))))
        right_norm = os.path.normcase(os.path.abspath(os.path.expanduser(str(right))))
    return left_norm == right_norm


def classify_repo_registration(
    slug: str | None,
    *,
    repo_dir: str | Path | None,
    registered_repos: Sequence[str],
    repos_config: Mapping[str, Mapping[str, Any]] | None = None,
) -> RepoRegistration:
    """Classify a repository against trusted config `repos` and `repos_config[slug].local_path`."""
    if not slug or not slug.strip():
        return "not_applicable"
    needle = slug.strip().lower()
    matched = next((r.strip() for r in registered_repos if isinstance(r, str) and r.strip().lower() == needle), None)
    if matched is None:
        return "unregistered"
    if repo_dir is None:
        return "registered"
    cfg_map = repos_config or {}
    entry = cfg_map.get(matched)
    if entry is None:
        entry = next((v for k, v in cfg_map.items() if isinstance(k, str) and k.strip().lower() == needle), None)
    local_path = entry.get("local_path") if isinstance(entry, Mapping) else None
    if not isinstance(local_path, str) or not local_path.strip():
        return "unbound"
    return "registered" if _same_path(local_path.strip(), repo_dir) else "unbound"


def derive_entry(m: MachineFacts, r: RepoFacts, work: WorkState, *, explicit_target: bool) -> EntryDecision:
    """Derive `(onboarding_state, work_state, entry_mode, pending_setup)` from orthogonal facts."""
    first_run = not m.profiled and m.registered_repo_count == 0 and not explicit_target
    if not m.ready or first_run:
        ob: OnboardingState = "machine_cold"
    elif r.registration == "unbound" or (r.registration == "unregistered" and r.team_hints):
        ob = "repo_half_configured"
    elif r.registration == "unregistered":
        ob = "repo_unregistered"
    elif r.registration == "not_applicable" and m.registered_repo_count == 0 and not explicit_target:
        ob = "repo_unregistered"
    else:
        ob = "ready"

    if not m.ready:
        mode: EntryMode = "bootstrap_machine"
    elif work in ("waiting_user", "blocked"):
        mode = "attend_work"
    elif ob == "machine_cold":
        mode = "bootstrap_machine"
    elif ob in ("repo_unregistered", "repo_half_configured"):
        mode = "onboard_repo"
    else:
        mode = "fast_lane"

    pending: list[PendingSetup] = []
    if ob == "machine_cold" and mode != "bootstrap_machine":
        pending.append("bootstrap_machine")
    if ob in ("repo_unregistered", "repo_half_configured") and mode != "onboard_repo":
        pending.append("onboard_repo")
    if m.retired_skill_overrides:
        pending.append("rename_skill_override")
    return EntryDecision(ob, work, mode, tuple(pending))


def read_verify_hint(hints_path: Path) -> str | None:
    """Extract the managed verify command from `<repo>/.xxn-loop/hints.md`, or return None."""
    if not hints_path.is_file():
        return None
    try:
        text = hints_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _VERIFY_BLOCK_RE.search(text)
    if not match:
        return None
    block_body = match.group(1)
    for line in block_body.splitlines():
        m = _VERIFY_LINE_RE.match(line)
        if m:
            cmd = m.group(1).strip()
            return cmd or None
    fallback = _INLINE_CODE_RE.search(block_body)
    if fallback:
        cmd = fallback.group(1).strip()
        return cmd or None
    return None


def detect_ci_files(repo_root: Path) -> list[str]:
    """Return sorted repository-relative POSIX paths of detected CI workflow files."""
    ci_files: list[str] = []
    gh_workflows = repo_root / ".github" / "workflows"
    if gh_workflows.is_dir():
        for ext in ("*.yml", "*.yaml"):
            for item in sorted(gh_workflows.glob(ext)):
                if item.is_file():
                    ci_files.append(item.relative_to(repo_root).as_posix())
    for rel in (".gitlab-ci.yml", ".circleci/config.yml", "Jenkinsfile"):
        if (repo_root / rel).is_file():
            ci_files.append(rel)
    return sorted(dict.fromkeys(ci_files))


def bootstrap_machine_card(*, machine_ready: bool) -> tuple[str, dict[str, Any]]:
    """Return `(plain_summary, primary_recommendation)` for the cold-machine empty state."""
    summary = (
        "这台电脑还没完成 Loop 本机初始化，先完成初始化，再接入仓库。"
        if machine_ready
        else "这台电脑的 Loop 体检有未通过项，先修好再推进需求。"
    )
    rec = {
        "priority": "high",
        "situation": "本机尚未完成初始化或体检未通过",
        "action": "先只读体检，按提示补齐工具和登录，再记录本机体检档案",
        "partner_prompt": "帮我完成 Loop 本机初始化：先体检并告诉我缺什么、怎么补；个人偏好先用默认，等我说要改再改。",
        "readonly_cmd_hint": "loop doctor --format text",
    }
    return summary, rec


def onboard_repo_card(decision: EntryDecision, repo: RepoFacts) -> tuple[str, dict[str, Any]]:
    """Return `(plain_summary, primary_recommendation)` for the unregistered/half-configured repo empty state."""
    slug = repo.slug or "当前仓库"
    if not repo.in_git_repo:
        summary = "当前目录不是 Git 仓库，本机也还没接入任何仓库。请先进入要接入的仓库目录。"
    elif decision.onboarding_state == "repo_half_configured" and repo.registration == "unbound":
        summary = f"这个仓库（{slug}）已经登记，但登记的本地路径不是当前目录，重新确认一次即可。"
    elif decision.onboarding_state == "repo_half_configured":
        cmd_part = f"；会沿用其中的验证命令：{repo.known_verify_cmd}" if repo.known_verify_cmd else ""
        summary = f"这个仓库（{slug}）已经有团队提示文件，但本机还没登记{cmd_part}。确认一次就能接入。"
    else:
        summary = f"这个仓库（{slug}）还没在本机登记。接入前需要你确认几件事：单仓还是多仓、没有 CI 时是否放行、本地验证命令。"

    rec = {
        "priority": "high",
        "situation": "当前仓库尚未在本机完成接入",
        "action": "先预览接入会写入什么，只回答必须回答的问题，确认后再写入",
        "partner_prompt": "帮我把这个仓库接入 Loop：先预览，只问我必须回答的问题，我确认后再写入。",
        "readonly_cmd_hint": "loop init --dry-run" if repo.in_git_repo else "loop help --repo-dir <仓库路径>",
    }
    return summary, rec


def next_steps_for(
    decision: EntryDecision,
    repo: RepoFacts,
    *,
    machine_ready: bool = True,
    primary_issue: str | None = None,
) -> list[dict[str, Any]]:
    """Build structured `next_steps` entries whose `cmd` values all parse via `loop.build_parser()`."""
    steps: list[dict[str, Any]] = []
    if decision.entry_mode == "bootstrap_machine":
        if not machine_ready:
            steps.append({"cmd": "loop doctor --format text", "writes": False, "why": "只读体检并查看未通过项及修复提示"})
        else:
            steps.append({"cmd": "loop doctor --format text", "writes": False, "why": "只读核对本机环境与命令行工具是否齐全"})
            steps.append({"cmd": "loop doctor --write-host-yaml --format text", "writes": True, "why": "记录本机体检档案，完成后即可接入仓库"})
    elif decision.entry_mode == "onboard_repo":
        if repo.in_git_repo:
            steps.append({"cmd": "loop init --dry-run", "writes": False, "why": "预览接入本仓会写入哪些配置，不落盘"})
        else:
            steps.append({"cmd": "loop help --repo-dir <仓库路径>", "writes": False, "why": "指定或进入目标 Git 仓库目录后查看接入指引"})
    elif decision.entry_mode == "attend_work":
        if primary_issue:
            steps.append({"cmd": f"loop status --issue {primary_issue} --json", "writes": False, "why": "只读查看优先待处理需求的确认要点或阻塞详情"})
        else:
            steps.append({"cmd": "loop status --json", "writes": False, "why": "只读查看当前待你拍板或受阻的需求清单"})
        if "bootstrap_machine" in decision.pending_setup:
            steps.append({"cmd": "loop doctor --write-host-yaml --format text", "writes": True, "why": "处理完待办后补记本机体检档案"})
        elif "onboard_repo" in decision.pending_setup and repo.in_git_repo:
            steps.append({"cmd": "loop init --dry-run", "writes": False, "why": "处理完待办后预览并将本仓登记到本机配置"})
    else:
        if decision.work_state == "idle":
            steps.append({"cmd": "loop status --include-ended --json", "writes": False, "why": "查看历史需求，或直接向搭档提出新需求"})
        elif primary_issue:
            steps.append({"cmd": f"loop status --issue {primary_issue} --json", "writes": False, "why": "只读查看当前需求的最新阶段与进展"})
        else:
            steps.append({"cmd": "loop status --json", "writes": False, "why": "只读查看当前活跃需求的最新进展"})

    if "rename_skill_override" in decision.pending_setup:
        steps.append({
            "cmd": "loop help --skill xxn-lite-loop-help --json",
            "writes": False,
            "why": "个人目录存在旧名技能覆盖，请手动改名为 xxn-lite-loop-help 后核对路径",
        })
    return steps


def help_error_next_step(message: str, *, is_auth: bool = False) -> str:
    """Return the single `下一步：` hint line for `loop help` rc=1 stderr."""
    if is_auth or any(tok in message.lower() for tok in ("401", "403", "unauthorized", "auth", "登录", "token")):
        return "下一步：先确认 gh 或 glab 已登录（gh auth status / glab auth status），再运行 loop doctor --format text"
    if "已改名为" in message:
        return "下一步：按上方提示改用新技能名重新运行，或运行 loop help --skills 查看全部技能"
    return "下一步：运行 loop doctor --format text 排查本机环境，或离线运行 loop init --dry-run"


def machine_next_step_lines(ok: bool, profiled: bool) -> list[str]:
    """Return the single `下一步：` line for `loop doctor --format text`."""
    if not ok:
        return ["下一步：按上方异常项修复后重跑本命令"]
    if not profiled:
        return ["下一步：loop doctor --write-host-yaml --format text（会写入 host.yaml）"]
    return ["下一步：loop help"]


def _write_tag(step: Mapping[str, Any]) -> str:
    if not step.get("writes"):
        return ""
    cmd = str(step.get("cmd") or "")
    return "（会写入 host.yaml）" if "write-host-yaml" in cmd else "（会写入本机配置）"


def format_next_steps_lines(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render `next_steps` into at most one `下一步：` block obeying the text discovery contract."""
    if not steps:
        return []
    rendered: list[str] = []
    for step in steps:
        cmd = str(step.get("cmd") or "").strip()
        why = str(step.get("why") or "").strip()
        tag = _write_tag(step)
        rendered.append(f"{cmd}{tag}：{why}" if why else f"{cmd}{tag}")
    if len(rendered) == 1:
        return [f"下一步：{rendered[0]}"]
    return ["下一步：", *(f"  {idx}. {item}" for idx, item in enumerate(rendered, start=1))]
