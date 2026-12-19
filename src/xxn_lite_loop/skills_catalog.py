"""5.9 Bundled auxiliary skills catalog, read-only path resolution, and bidirectional integrity checks."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .config_schema import _norm_path, validate_asset_rel_paths
from .design_validate import ValidationError, check_no_host_call_table
from .paths import _is_valid_fs_segment, active_loop_home, is_windows_style_path

__all__ = [
    "ALL_BUNDLED_SKILLS", "BUNDLED_MIT_SKILLS", "CatalogValidationReport",
    "EXPECTED_METHOD_FILES", "LICENSE_ATTRIBUTION_FILES", "METHOD_BASE_TAG_RE", "METHODS_REPO_DIR",
    "MethodDriftStatus", "MethodOverrideEntry",
    "NATIVE_SKILLS", "RETIRED_SKILL_NAMES", "ResolvedSkill", "SKILLS_REPO_DIR", "SKILL_REGISTRY",
    "SkillSpec", "check_no_host_or_model_binding", "extract_method_skill_refs",
    "find_retired_skill_overrides", "inspect_methods_overrides", "list_available_skills",
    "resolve_skill_path", "summarize_hints_sources", "validate_bundled_skills_and_methods",
]

SKILLS_REPO_DIR = Path(__file__).resolve().parent / "skills"
METHODS_REPO_DIR = Path(__file__).resolve().parent / "methods"
EXPECTED_METHOD_FILES: tuple[str, ...] = (
    "common.md", "partner.md", "scheduler.md", "patrol.md",
    "intake.md", "planning.md", "delivery.md", "fix.md",
    "verification.md", "release.md", "retro.md", "ruling.md", "follow.md",
)
LICENSE_ATTRIBUTION_FILES: tuple[str, ...] = (
    "LICENSE", "LICENSE-cursor-team-kit", "LICENSE-thermos", "THIRD_PARTY_NOTICES.md",
)
_PSTACK = "cursor/plugins/pstack & pstack-claude"
_TEAM_KIT = "cursor/plugins/cursor-team-kit"
_THERMOS = "cursor/plugins/thermos"


@dataclass(frozen=True)
class SkillSpec:
    name: str
    summary: str
    license_file: str
    upstream: str
    stage_hints: tuple[str, ...]
    bundled_native: bool = False


@dataclass(frozen=True)
class ResolvedSkill:
    name: str
    source: Literal["个人", "默认"]
    path: Path
    spec: SkillSpec

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "source": self.source, "path": str(self.path), "summary": self.spec.summary}


@dataclass(frozen=True)
class CatalogValidationReport:
    ok: bool
    checked_methods: tuple[str, ...]
    checked_skills: tuple[str, ...]
    errors: tuple[str, ...]


MethodDriftStatus = Literal["default", "aligned", "drifted", "untracked_override"]
METHOD_BASE_TAG_RE = re.compile(r"<!--\s*loop-method-base:\s*([^\s>]+)\s*-->")


@dataclass(frozen=True)
class MethodOverrideEntry:
    name: str
    filename: str
    source: Literal["默认", "个人"]
    path: str
    default_sha256: str
    base_token: str | None
    drift_status: MethodDriftStatus
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "filename": self.filename,
            "source": self.source,
            "path": self.path,
            "default_sha256": self.default_sha256,
            "base_token": self.base_token,
            "drift_status": self.drift_status,
            "warning": self.warning,
        }


_SPECS: tuple[SkillSpec, ...] = (
    SkillSpec("how", "梳理代码架构、调用链路与模块归属（只读）", "LICENSE", _PSTACK, ("需求承接", "修复")),
    SkillSpec("why", "查证提交、PR 与记录中的历史决策与约束", "LICENSE", _PSTACK, ("需求承接", "修复", "裁决")),
    SkillSpec("reframe", "用专业术语消除需求歧义并补齐盲区", "LICENSE", _PSTACK, ("需求承接",)),
    SkillSpec("sharpen", "把模糊任务深化为原始证据与外部可证判据", "LICENSE", _PSTACK, ("需求承接",)),
    SkillSpec("blast-radius", "排查跨边界波及面并用实跑证明关键安全前提", "LICENSE", _PSTACK, ("需求承接", "修复", "上线准备", "裁决")),
    SkillSpec("architect", "写代码前定型类型、接口契约与模块边界", "LICENSE", _PSTACK, ("需求规划",)),
    SkillSpec("figure-it-out", "为高不确定性探索设计可审计的阶段实验计划", "LICENSE", _PSTACK, ("需求承接", "需求规划")),
    SkillSpec("arena", "隔离多候选方案并行实测对比并融合最优设计", "LICENSE", _PSTACK, ("需求规划",)),
    SkillSpec("interrogate", "对抗式压力测试，仅保留实跑复现证实的问题", "LICENSE", _PSTACK, ("需求规划", "阶段交付")),
    SkillSpec("tdd", "先写最小失败回归测试再做最小根治修复", "LICENSE", _PSTACK, ("阶段交付", "修复")),
    SkillSpec("no-comments", "独立审计冗余注释与屏蔽标记并推动结构化约束", "LICENSE", _PSTACK, ("阶段交付",)),
    SkillSpec("create-verification-skill", "为仓库生成可重复执行的用户视角验证技能与地图", "LICENSE", _PSTACK, ("环境验证",)),
    SkillSpec("recall", "从 Git 需求台账与共享记录快速重建当前上下文", "LICENSE", _PSTACK, ("采集分析复盘",)),
    SkillSpec("reflect", "挖掘会话与台账中的长期教训并按结构优先提建议", "LICENSE", _PSTACK, ("采集分析复盘",)),
    SkillSpec("bro", "去掉技术黑话，用业务大白话重述结论", "LICENSE", _PSTACK, ("搭档沟通",)),
    SkillSpec("ketchup", "用大白话和精简摘要同步近期进展与待拍板项", "LICENSE", _PSTACK, ("搭档沟通",)),
    SkillSpec("deslop", "清理分支 diff 中的冗余代码与风格噪音且不改行为", "LICENSE-cursor-team-kit", _TEAM_KIT, ("阶段交付",)),
    SkillSpec("fix-merge-conflicts", "无交互解决合并冲突、核验双边意图并验证构建与测试通过", "LICENSE-cursor-team-kit", _TEAM_KIT, ("阶段交付", "修复")),
    SkillSpec("make-pr-easy-to-review", "整理 PR/MR 提交层次、审稿指引与上线风险说明", "LICENSE-cursor-team-kit", _TEAM_KIT, ("上线准备",)),
    SkillSpec("thermo-nuclear-review", "独立深审变更的正确性、安全性、Devex 与功能门控", "LICENSE-thermos", _THERMOS, ("阶段交付", "修复")),
    SkillSpec("thermo-nuclear-code-quality-review", "严苛审稿结构简化、千行红线与反面条化可维护性", "LICENSE-thermos", _THERMOS, ("阶段交付", "修复")),
    SkillSpec("thermos", "并行运行安全正确性与代码质量双路深审并汇总结论", "LICENSE-thermos", _THERMOS, ("阶段交付", "修复")),
    SkillSpec("xxn-lite-loop-help", "只读向导：检查状态配置并给出大白话建议与搭档话术", "", "xxn-lite-loop (inspired by poteto-help)", ("通用", "搭档沟通"), bundled_native=True),
    SkillSpec("xxn-lite-loop-retro", "独立复盘，先只读盘点并等待用户逐项确认", "", "xxn-lite-loop", ("复盘",), bundled_native=True),
)
BUNDLED_MIT_SKILLS: tuple[str, ...] = tuple(s.name for s in _SPECS if not s.bundled_native)
NATIVE_SKILLS: tuple[str, ...] = tuple(s.name for s in _SPECS if s.bundled_native)
ALL_BUNDLED_SKILLS: tuple[str, ...] = BUNDLED_MIT_SKILLS + NATIVE_SKILLS
SKILL_REGISTRY: Mapping[str, SkillSpec] = MappingProxyType({s.name: s for s in _SPECS})
RETIRED_SKILL_NAMES: Mapping[str, str] = MappingProxyType({"loop-help": "xxn-lite-loop-help"})

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Platform Adaptation", re.compile(r"\bplatform\s+adaptation\b", re.IGNORECASE)),
    ("Models section", re.compile(r"(?m)^#{1,6}\s+models\s*$", re.IGNORECASE)),
    ("Reasoning effort", re.compile(r"\breasoning\s+effort\b", re.IGNORECASE)),
    ("pstack-models.md", re.compile(r"pstack-models\.md", re.IGNORECASE)),
    ("setup-pstack", re.compile(r"\bsetup-pstack\b", re.IGNORECASE)),
    ("poteto-mode/agent", re.compile(r"\bpoteto-(?:mode|agent|help)\b", re.IGNORECASE)),
    ("pstack namespace", re.compile(r"\bpstack:", re.IGNORECASE)),
    ("worker.md", re.compile(r"\bworker\.md\b", re.IGNORECASE)),
    ("tools mapping reference", re.compile(r"references/[A-Za-z0-9_.-]+-tools\.md", re.IGNORECASE)),
    (".mjs reference", re.compile(r"(?<![A-Za-z0-9_])[^\s`'\"()<>]+\.mjs\b", re.IGNORECASE)),
    ("Host name", re.compile(r"\b(?:claude(?:\s+code)?|codex|antigravity|opencode|t3\s+code|github\s+copilot)\b", re.IGNORECASE)),
    ("Cursor host", re.compile(r"\bCursor\b|(?i:\bcursor\s+(?:ide|editor|agent|plugin|plugins|team-kit|tools|rules)\b)")),
    (".cursor directory", re.compile(r"(?<![A-Za-z0-9_])\.cursor/")),
    ("t3_thread_*", re.compile(r"\bt3_thread_[a-z0-9_]+\b", re.IGNORECASE)),
    ("Runtime host name", re.compile(r"\b(?:Pi|Muse|OMP|DSH|Grok|Vibe)\b")),
    ("Host tool identifier", re.compile(r"\b(?:Agent\s+tool|Skill\s+tool|subagent_type|AskUserQuestion|TodoWrite|TaskCreate|TaskUpdate|run_in_background|CLAUDE_CONFIG_DIR|CLAUDE\.md)\b")),
    (".claude directory", re.compile(r"(?<![A-Za-z0-9_])\.claude/")),
    ("Model name", re.compile(r"\b(?:opus|sonnet|haiku|fable|o1|o3|o4-mini|gpt-[a-z0-9][a-z0-9._-]*|gemini-[a-z0-9][a-z0-9._-]*|deepseek-[a-z0-9][a-z0-9._-]*)\b", re.IGNORECASE)),
)
_UNBUNDLED_UPSTREAM_SKILL_RE = re.compile(
    r"(?:`|\B/)(maintain-verification-skill|unslop|show-me-your-work|session-pickup|automate-me|in-your-own-words|comment-sicko|principle-[a-z0-9-]+)(?:`|\b)"
)
_BACKTICK_SLUG_RE = re.compile(r"`([a-z][a-z0-9-]*)`")
_METHOD_NON_SKILL_TOKENS: frozenset[str] = frozenset({
    "all", "behind", "close", "confirm", "conflict", "defect-triage", "design", "docker", "fetch-media", "fixes",
    "follow", "group", "hypotheses", "image", "lark-cli", "loop", "metric", "model", "need-confirm", "normal", "plan",
    "podman", "post", "problems", "recommendation", "refs", "registration", "reviews", "squash", "stopped",
    "tech-sync", "title", "void",
})
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_MD_REF_LINK_DEF_RE = re.compile(
    r"""(?m)^ {0,3}\[(?:[^\[\]\n]+(?:\n(?!\s*\n)[^\[\]\n]+)*)\]:[ \t]*(?:\n[ \t]*)?(?:<([^>\n]+)>|([^\s<>]+))(?:(?:[ \t]+|[ \t]*\n[ \t]*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?[ \t]*$"""
)
_REL_PATH_REF_RE = re.compile(r"(?<![A-Za-z0-9_./:-])((?:\.\./|references/|scripts/|agents/)[A-Za-z0-9_./-]+)")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.DOTALL)


def resolve_skill_path(
    name: str,
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ResolvedSkill:
    """Resolve a bundled or personal-override skill `SKILL.md` path strictly read-only."""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or not _is_valid_fs_segment(name) or validate_asset_rel_paths([name]):
        raise ValidationError(f"非法辅助 skill 名称: {name!r}")
    if name in RETIRED_SKILL_NAMES:
        new_name = RETIRED_SKILL_NAMES[name]
        raise ValidationError(f"辅助技能 {name} 已改名为 {new_name}，请改用 loop help --skill {new_name}")
    spec = SKILL_REGISTRY.get(name)
    if spec is None:
        raise ValidationError(f"未知辅助 skill: {name!r}")

    home_str: str | None = str(loop_home) if loop_home is not None else None
    if home_str is None:
        try:
            home_str = active_loop_home(env=env)
        except ValueError:
            home_str = None

    if home_str and not (os.name != "nt" and is_windows_style_path(home_str)):
        home_path = Path(home_str)
        personal_file = home_path / "skills" / name / "SKILL.md"
        if personal_file.is_file():
            resolved_file = personal_file.resolve()
            if not resolved_file.is_relative_to(home_path.resolve() / "skills"):
                raise ValidationError(f"个人 skill 符号链接越界: {personal_file}")
            return ResolvedSkill(name=name, source="个人", path=resolved_file, spec=spec)

    repo_file = SKILLS_REPO_DIR / name / "SKILL.md"
    if repo_file.is_file():
        resolved_repo = repo_file.resolve()
        if not resolved_repo.is_relative_to(SKILLS_REPO_DIR.resolve()):
            raise ValidationError(f"随包 skill 符号链接越界: {repo_file}")
        return ResolvedSkill(name=name, source="默认", path=resolved_repo, spec=spec)
    raise FileNotFoundError(f"随包未找到辅助 skill 文件: {repo_file}")


def find_retired_skill_overrides(
    loop_home: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return existing `<loop_home>/skills/<retired-name>` override directories, strictly read-only."""
    home_str: str | None = str(loop_home) if loop_home is not None else None
    if home_str is None:
        try:
            home_str = active_loop_home(env=env)
        except ValueError:
            return ()
    if not home_str or (os.name != "nt" and is_windows_style_path(home_str)):
        return ()
    skills_dir = Path(home_str) / "skills"
    if not skills_dir.is_dir():
        return ()
    resolved_skills_dir = skills_dir.resolve()
    found: list[Path] = []
    for old_name in RETIRED_SKILL_NAMES:
        candidate = resolved_skills_dir / old_name
        if candidate.is_dir():
            found.append(candidate)
    return tuple(found)


def _resolve_local_home_dir(
    loop_home: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    home_str: str | None = str(loop_home) if loop_home is not None else None
    if home_str is None:
        try:
            home_str = active_loop_home(env=env)
        except ValueError:
            return None
    if not home_str or (os.name != "nt" and is_windows_style_path(home_str)):
        return None
    return Path(home_str)


def _sha256_lf_digest(text: str) -> tuple[str, str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    full_hex = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return full_hex, full_hex[:12]


def inspect_methods_overrides(
    *,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    methods_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only scan of all 13 built-in methods for personal overrides and default-version drift."""
    mdir = METHODS_REPO_DIR if methods_dir is None else Path(methods_dir)
    home_path = _resolve_local_home_dir(loop_home=loop_home, env=env)
    user_methods_dir = (home_path / "methods") if home_path is not None else None
    resolved_user_dir = user_methods_dir.resolve() if (user_methods_dir is not None and user_methods_dir.exists()) else None

    entries: list[MethodOverrideEntry] = []
    for fname in EXPECTED_METHOD_FILES:
        stem = fname.removesuffix(".md")
        default_path = mdir / fname
        default_full = ""
        default_sha = ""
        if default_path.is_file():
            try:
                default_full, default_sha = _sha256_lf_digest(default_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                default_full, default_sha = "", ""

        user_file = (user_methods_dir / fname) if user_methods_dir is not None else None
        if user_file is not None and (user_file.is_symlink() or user_file.exists()):
            effective_path_str = str(user_file)
            base_token: str | None = None
            drift_status: MethodDriftStatus = "untracked_override"
            warning: str | None = None
            try:
                resolved_file = user_file.resolve()
                if resolved_user_dir is not None and not resolved_file.is_relative_to(resolved_user_dir):
                    raise ValidationError(f"符号链接越界：{user_file}")
                if not user_file.is_file():
                    raise OSError("非普通文件或悬空链接")
                effective_path_str = str(resolved_file)
                personal_text = user_file.read_text(encoding="utf-8")
            except (ValidationError, OSError, UnicodeDecodeError) as exc:
                warning = f"个人覆盖 methods/{fname} 无法只读解析（{exc}）"
            else:
                m = METHOD_BASE_TAG_RE.search(personal_text)
                if m:
                    raw_token = m.group(1).strip()
                    base_token = raw_token
                    norm_token = raw_token.lower()
                    if default_sha and norm_token in {default_sha, default_full}:
                        drift_status = "aligned"
                        warning = None
                    else:
                        drift_status = "drifted"
                        warning = (
                            f"个人覆盖 methods/{fname} 标注基线 {raw_token} 与当前随包默认摘要 {default_sha} 不一致，"
                            f"建议核对随包更新（参考 `loop help --method {stem}`）"
                        )
                else:
                    drift_status = "untracked_override"
                    warning = (
                        f"个人覆盖 methods/{fname} 未标注 loop-method-base（当前随包默认摘要 {default_sha}），"
                        f"可添加 <!-- loop-method-base: {default_sha} --> 跟踪随包默认更新"
                    )
            entries.append(
                MethodOverrideEntry(
                    name=stem,
                    filename=fname,
                    source="个人",
                    path=effective_path_str,
                    default_sha256=default_sha,
                    base_token=base_token,
                    drift_status=drift_status,
                    warning=warning,
                )
            )
        else:
            entries.append(
                MethodOverrideEntry(
                    name=stem,
                    filename=fname,
                    source="默认",
                    path=str(default_path),
                    default_sha256=default_sha,
                    base_token=None,
                    drift_status="default",
                    warning=None,
                )
            )

    return {
        "total": len(entries),
        "override_count": sum(1 for e in entries if e.source == "个人"),
        "aligned_count": sum(1 for e in entries if e.drift_status == "aligned"),
        "drifted_count": sum(1 for e in entries if e.drift_status == "drifted"),
        "untracked_count": sum(1 for e in entries if e.drift_status == "untracked_override"),
        "entries": [e.to_dict() for e in entries],
        "drift_warnings": [e.warning for e in entries if e.warning],
        "priority_rule": "个人 <loop_home>/methods/<名称>.md 整份替换随包默认版；四层优先级：Loop 规范 > 工程规范 > 个人方法论 > Loop 默认方法论。",
        "base_marker_hint": "可在个人覆盖文件内添加 <!-- loop-method-base: <default_sha256> --> 跟踪随包默认方法论版本漂移。",
    }


def _probe_hints_file(path: Path | None) -> tuple[bool, bool]:
    if path is None:
        return False, False
    try:
        if not path.is_file():
            return False, False
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return True, False
    return True, bool(text)


def summarize_hints_sources(
    *,
    repo_dir: str | Path | None = None,
    loop_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only summary of repo `.xxn-loop/hints.md` and personal `<loop_home>/hints.md` hits and priority boundary."""
    home_path = _resolve_local_home_dir(loop_home=loop_home, env=env)
    personal_hints_path = (home_path / "hints.md") if home_path is not None else None
    repo_hints_path: Path | None = None
    if repo_dir is not None and str(repo_dir).strip():
        cand = Path(str(repo_dir).strip()) / ".xxn-loop" / "hints.md"
        if personal_hints_path is None or _norm_path(cand) != _norm_path(personal_hints_path):
            repo_hints_path = cand

    repo_exists, repo_active = _probe_hints_file(repo_hints_path)
    personal_exists, personal_active = _probe_hints_file(personal_hints_path)
    active_sources: list[str] = []
    if repo_active:
        active_sources.append("仓库")
    if personal_active:
        active_sources.append("个人")

    return {
        "repo": {
            "source": "仓库",
            "logical_path": ".xxn-loop/hints.md",
            "path": str(repo_hints_path) if repo_hints_path is not None else None,
            "exists": repo_exists,
            "active": repo_active,
        },
        "personal": {
            "source": "个人",
            "logical_path": "<loop_home>/hints.md",
            "path": str(personal_hints_path) if personal_hints_path is not None else None,
            "exists": personal_exists,
            "active": personal_active,
        },
        "active_sources": active_sources,
        "boundary": (
            "提示词（hints.md）仅作提醒，可能会漏；与 Loop 规范或工程规范冲突时一律让位。"
            "通过 `loop help --method <名称> --bundle` 在本机自动加载，正文不内联进共享简报。"
        ),
    }


def list_available_skills(*, loop_home: str | Path | None = None, env: Mapping[str, str] | None = None) -> list[ResolvedSkill]:
    """List all currently bundled (or personally overridden) skills in deterministic order."""
    out: list[ResolvedSkill] = []
    for name in ALL_BUNDLED_SKILLS:
        try:
            out.append(resolve_skill_path(name, loop_home=loop_home, env=env))
        except FileNotFoundError:
            continue
    return out


def check_no_host_or_model_binding(text: str, *, label: str = "") -> list[str]:
    """Guard against host-specific tools, runtime names, model bindings, and `.mjs` refs."""
    if not text:
        return []
    raw: list[str] = list(check_no_host_call_table(text))
    for name, pat in _FORBIDDEN_PATTERNS:
        m = pat.search(text)
        if m:
            raw.append(f"禁止出现宿主/模型/旧插件绑定（{name}: {m.group(0)!r}）")
    prefix = f"[{label}] " if label else ""
    return list(dict.fromkeys(f"{prefix}{msg}" for msg in raw))


def extract_method_skill_refs(text: str) -> tuple[str, ...]:
    """Extract candidate skill slugs referenced in backticks from a method markdown file.

    Excludes known non-skill Loop protocol/field tokens so typos or unregistered skills surface
    directly to the bidirectional closure validator instead of being silently dropped.
    """
    return tuple(dict.fromkeys(slug for slug in _BACKTICK_SLUG_RE.findall(text) if slug not in _METHOD_NON_SKILL_TOKENS))


def _check_doc_hygiene(text: str, label: str, errors: list[str]) -> None:
    errors.extend(check_no_host_or_model_binding(text, label=label))
    for bad_ref in _UNBUNDLED_UPSTREAM_SKILL_RE.findall(text):
        errors.append(f"[{label}] 引用了未随包附带的上游 skill: {bad_ref!r}")


def _validate_licenses(skills_dir: Path, errors: list[str]) -> None:
    for fname, tokens in (
        ("LICENSE", ("MIT License", "Lauren Tan", "Michael Denyer")),
        ("LICENSE-cursor-team-kit", ("MIT License", "Cursor")),
        ("LICENSE-thermos", ("MIT License", "Cursor")),
    ):
        fpath = skills_dir / fname
        if not fpath.is_file():
            errors.append(f"缺少版权许可文件: skills/{fname}")
            continue
        text = fpath.read_text(encoding="utf-8")
        errors.extend(f"skills/{fname} 缺少必需版权字样: {tok!r}" for tok in tokens if tok not in text)

    notices = skills_dir / "THIRD_PARTY_NOTICES.md"
    if not notices.is_file():
        errors.append("缺少第三方归属清单: skills/THIRD_PARTY_NOTICES.md")
        return
    ntext = notices.read_text(encoding="utf-8")
    errors.extend(f"THIRD_PARTY_NOTICES.md 未列出许可文件: {lic}" for lic in ("LICENSE", "LICENSE-cursor-team-kit", "LICENSE-thermos") if lic not in ntext)
    errors.extend(f"THIRD_PARTY_NOTICES.md 未覆盖复刻 skill: {s}" for s in BUNDLED_MIT_SKILLS if f"`{s}`" not in ntext)


def _iter_non_fenced_lines(text: str) -> list[str]:
    lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.replace("\r\n", "\n").splitlines():
        if fence_char is None:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if m:
                marker, info = m.group(1), m.group(2)
                if not (marker[0] == "`" and "`" in info):
                    fence_char, fence_len = marker[0], len(marker)
                    lines.append("")
                    continue
            lines.append(line)
        else:
            lines.append("")
            stripped = line.lstrip(" ")
            tail = stripped.rstrip(" \t")
            if len(line) - len(stripped) <= 3 and tail.startswith(fence_char * fence_len) and tail == fence_char * len(tail):
                fence_char, fence_len = None, 0
    return lines


def _validate_skill_links(md_path: Path, skills_root: Path, text: str, label: str, errors: list[str]) -> None:
    targets: list[str] = []
    non_fenced_text = "\n".join(_iter_non_fenced_lines(text))
    for raw in _MD_LINK_RE.findall(non_fenced_text):
        cleaned = raw.strip().strip("<>").split("#", 1)[0]
        if cleaned and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", cleaned) and cleaned not in targets:
            targets.append(cleaned)
    for angled, bare in _MD_REF_LINK_DEF_RE.findall(non_fenced_text):
        cleaned = (angled or bare).strip().split("#", 1)[0]
        if cleaned and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", cleaned) and cleaned not in targets:
            targets.append(cleaned)
    for raw in _REL_PATH_REF_RE.findall(non_fenced_text):
        cleaned = raw.rstrip(".,;:)`'\"").split("#", 1)[0]
        if cleaned and cleaned not in targets:
            targets.append(cleaned)
    resolved_root = skills_root.resolve()
    for target in targets:
        if target.endswith(".mjs") or re.search(r"references/[^/\s]+-tools\.md$", target):
            errors.append(f"[{label}] 禁止引用悬空/宿主专属路径: {target!r}")
            continue
        candidate = (md_path.parent / target).resolve()
        if not candidate.is_relative_to(resolved_root) or not candidate.is_file():
            errors.append(f"[{label}] 悬空相对链接或越界路径: {target!r}")


def validate_bundled_skills_and_methods(
    *,
    require_native: bool = False,
    methods_dir: Path | None = None,
    skills_dir: Path | None = None,
) -> CatalogValidationReport:
    """Validate bundled licenses, 13 default methods, bundled skills, bidirectional refs, and path safety."""
    mdir = METHODS_REPO_DIR if methods_dir is None else Path(methods_dir)
    sdir = SKILLS_REPO_DIR if skills_dir is None else Path(skills_dir)
    errors, checked_methods, checked_skills = [], [], []

    _validate_licenses(sdir, errors)
    present_native = [n for n in NATIVE_SKILLS if not require_native and (sdir / n / "SKILL.md").is_file()]
    expected_skills = tuple(list(BUNDLED_MIT_SKILLS) + (list(NATIVE_SKILLS) if require_native else present_native))

    for fname in EXPECTED_METHOD_FILES:
        mpath, label = mdir / fname, f"methods/{fname}"
        if not mpath.is_file():
            errors.append(f"缺少默认方法论文件: {label}")
            continue
        checked_methods.append(fname)
        text = mpath.read_text(encoding="utf-8")
        nlines = len(text.splitlines())
        if fname == "common.md" and nlines > 35:
            errors.append(f"{label} 超出行数上限（{nlines} > 35）")
        elif fname not in {"common.md", "follow.md"} and nlines > 30:
            errors.append(f"{label} 超出行数上限（{nlines} > 30）")
        _check_doc_hygiene(text, label, errors)
        for skill_ref in extract_method_skill_refs(text):
            if skill_ref not in SKILL_REGISTRY:
                errors.append(f"[{label}] 引用了未登记或拼写错误的辅助 skill: {skill_ref!r}")
            elif not (sdir / skill_ref / "SKILL.md").is_file():
                errors.append(f"[{label}] 引用的辅助 skill 缺失随包文件: skills/{skill_ref}/SKILL.md")

    if sdir.is_dir():
        for child in sorted(sdir.iterdir()):
            if child.is_dir() and child.name not in SKILL_REGISTRY:
                errors.append(f"发现未在 SKILL_REGISTRY 登记的技能目录: skills/{child.name}")

    for skill in expected_skills:
        spath, label = sdir / skill / "SKILL.md", f"skills/{skill}/SKILL.md"
        if not spath.is_file():
            errors.append(f"缺少随包辅助 skill: {label}")
            continue
        checked_skills.append(skill)
        fm = _FRONTMATTER_RE.match(spath.read_text(encoding="utf-8"))
        if not fm or not re.search(rf"(?m)^name:\s*{re.escape(skill)}\s*$", fm.group(1)):
            errors.append(f"[{label}] 缺少合法 frontmatter name: {skill}")

    if sdir.is_dir():
        rel_paths: list[str] = []
        for item in sorted(sdir.rglob("*")):
            rel = item.relative_to(sdir).as_posix()
            rel_paths.append(f"skills/{rel}")
            if item.is_file() and item.suffix.lower() == ".mjs":
                errors.append(f"skills/ 内禁止残留 .mjs 脚本: skills/{rel}")
            if item.is_file() and item.suffix.lower() == ".md" and rel != "THIRD_PARTY_NOTICES.md":
                text = item.read_text(encoding="utf-8")
                _check_doc_hygiene(text, f"skills/{rel}", errors)
                _validate_skill_links(item, sdir, text, f"skills/{rel}", errors)
        errors.extend(validate_asset_rel_paths(rel_paths))

    if mdir.is_dir():
        errors.extend(validate_asset_rel_paths([f"methods/{p.relative_to(mdir).as_posix()}" for p in sorted(mdir.rglob("*"))]))

    return CatalogValidationReport(ok=not errors, checked_methods=tuple(checked_methods), checked_skills=tuple(checked_skills), errors=tuple(errors))
