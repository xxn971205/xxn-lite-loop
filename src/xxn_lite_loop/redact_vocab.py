from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .paths import active_loop_home
from .repo_dot_loop import (
    _norm_path, _unique_config_repos, cli_outbound_path, cli_uses_default_config, discover_repo_dir,
    lookup_repo_dir_in_config, repo_value, resolve_main_checkout_dir, resolve_repo_dot_loop_files,
)
from .retro_domains import domain_spellings, normalize_host
from .schema import ValidationError, parse_yaml_document

ALLOWED_REDACT_YAML_KEYS: frozenset[str] = frozenset(
    {"v", "terms", "regex", "domains", "people", "replacements", "public_only"}
)


@dataclass(frozen=True)
class OutboundRule:
    pattern: re.Pattern[str]
    source: str
    name: str
    literal_length: int = 0


@dataclass(frozen=True)
class RedactConfig:
    terms: tuple[str, ...]
    regexes: tuple[tuple[str, re.Pattern[str]], ...]
    domains: tuple[str, ...]
    people: tuple[str, ...]
    replacements: dict[str, str]
    sources: tuple[str, ...]
    rules: tuple[OutboundRule, ...] = ()


@dataclass(frozen=True)
class SensitiveVocabulary:
    terms_by_category: dict[str, tuple[str, ...]]
    custom_regexes: tuple[tuple[str, re.Pattern[str]], ...]
    replacements: dict[str, str]
    sources: tuple[str, ...]
    rules: tuple[OutboundRule, ...] = ()


_SUBDOMAIN_PREFIX = r"(?:(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9_-]++\.)+)?"


def _term_pattern(term: str, *, domain: bool = False) -> re.Pattern[str]:
    escaped = re.escape(term)
    prefix = _SUBDOMAIN_PREFIX if domain else ""
    if term.isascii() and term[0].isalnum() and term[-1].isalnum():
        return re.compile(rf"{prefix}(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(rf"{prefix}{escaped}", re.IGNORECASE if term.isascii() else 0)


def _vocab_dedup_key(term: str) -> str:
    return term.lower() if term.isascii() else term


def _ordered_vocab_entries(vocab: SensitiveVocabulary) -> list[tuple[str, str, str, bool]]:
    cat_labels = {
        "repo": "仓名",
        "org": "组织",
        "domain": "域名",
        "group": "群名",
        "person": "人员",
        "title": "业务词",
        "custom": "敏感词",
    }
    seen_keys: set[str] = set()
    raw_entries: list[tuple[str, str]] = []
    domain_keys = {_vocab_dedup_key(term) for term in vocab.terms_by_category.get("domain", ())}
    for k in sorted(vocab.replacements.keys(), key=lambda s: (-len(s), s)):
        dk = _vocab_dedup_key(k)
        if dk not in seen_keys:
            seen_keys.add(dk)
            raw_entries.append((k, "custom"))
    for cat in ("repo", "domain", "org", "group", "person", "title", "custom"):
        for term in vocab.terms_by_category.get(cat, ()):
            dk = _vocab_dedup_key(term)
            if dk not in seen_keys:
                seen_keys.add(dk)
                raw_entries.append((term, cat))
    raw_entries.sort(key=lambda item: (-len(item[0]), item[0].lower(), item[0], item[1]))

    counters: dict[str, int] = {}
    out: list[tuple[str, str, str, bool]] = []
    for term, cat in raw_entries:
        if term in vocab.replacements:
            repl = vocab.replacements[term]
        else:
            counters[cat] = counters.get(cat, 0) + 1
            repl = f"[已脱敏-{cat_labels.get(cat, cat)}-{counters[cat]}]"
        out.append((term, cat, repl, cat == "domain" or _vocab_dedup_key(term) in domain_keys))
    return out


def _compile_safe_regex(raw_pattern: str, source_label: str) -> re.Pattern[str]:
    if not isinstance(raw_pattern, str) or not raw_pattern.strip():
        raise ValidationError(f"{source_label} 必须为非空字符串")
    try:
        compiled = re.compile(raw_pattern)
        width, _ = re._parser.parse(raw_pattern).getwidth()
    except (ValueError, re.error, OverflowError, RecursionError):
        raise ValidationError(f"{source_label} 非法正则表达式") from None
    if width == 0:
        raise ValidationError(f"{source_label} 禁止零宽或可空匹配正则表达式（fail-closed）")
    return compiled


def parse_redact_yaml_text(text: str, *, source_label: str = "redact.yaml") -> RedactConfig:
    try:
        parsed = parse_yaml_document(text, reject_duplicate_keys=True)
    except (ValueError, RecursionError):
        raise ValidationError(f"{source_label} YAML 格式错误或存在重复键") from None
    if type(parsed.get("v")) is not int or parsed["v"] != 1:
        raise ValidationError(f"{source_label} 必填字段 v 必须为整数 1")
    if set(parsed) - ALLOWED_REDACT_YAML_KEYS:
        raise ValidationError(f"{source_label} 包含未知字段，禁止 allowlist/exclude")
    public = parsed.get("public_only", {})
    if not isinstance(public, dict) or set(public) - (ALLOWED_REDACT_YAML_KEYS - {"v", "public_only"}):
        raise ValidationError(f"{source_label}.public_only 必须为规则映射，禁止未知字段")
    rules = []
    values = {"terms": [], "domains": [], "people": []}
    regexes = {}
    replacements = {}
    for prefix, block in (("", parsed), ("public_only.", public)):
        for key in (*values, "regex", "replacements"):
            raw = block.get(key, {} if key == "replacements" else [])
            if not isinstance(raw, dict if key == "replacements" else list):
                raise ValidationError(f"{source_label} {prefix}{key} 类型错误")
            for index, value in enumerate(raw, 1):
                name = f"{prefix}{key}#{index}"
                label = f"{source_label} {name}"
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError(f"{label} 必须为非空字符串")
                if key == "regex":
                    compiled = _compile_safe_regex(value, label)
                    regexes[value] = compiled
                    rules.append(OutboundRule(compiled, source_label, name))
                    continue
                term = value.strip()
                if key == "replacements":
                    if not isinstance(raw[value], str) or not raw[value].strip():
                        raise ValidationError(f"{label} 替换值必须为非空字符串")
                    replacements[term] = raw[value].strip()
                else:
                    values[key].append(term)
                spellings = {term}
                if key == "domains":
                    spellings.update(domain_spellings(normalize_host(term) or term))
                for spelling in sorted(spellings):
                    rules.append(OutboundRule(_term_pattern(spelling, domain=key == "domains"), source_label, name, len(spelling)))
    return RedactConfig(
        **{k: tuple(dict.fromkeys(v)) for k, v in values.items()},
        regexes=tuple(regexes.items()), replacements=replacements, sources=(source_label,), rules=tuple(rules),
    )


def load_redact_yaml(path: str | Path, *, source_label: str = "redact.yaml") -> RedactConfig:
    p = Path(path)
    if not p.is_file():
        raise ValidationError(f"{source_label} 不存在、悬空或不是普通文件")
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValidationError(f"{source_label} 无法读取") from None
    return parse_redact_yaml_text(raw, source_label=source_label)


def load_redact_yaml_union(
    *, loop_home: str | Path | None = None, repo_dirs: Sequence[str | Path] = (),
    extra_paths: Sequence[str | Path] = (), extra_configs: Sequence[RedactConfig] = (),
    include_personal: bool = True,
) -> RedactConfig:
    home = Path(loop_home or active_loop_home())
    candidates = [(home / "redact.yaml", "<loop_home>/redact.yaml", False, include_personal)]
    for root in repo_dirs:
        if not Path(root).is_dir():
            raise ValidationError("来源仓目录不存在或不是目录，无法校验 .xxn-loop/redact.yaml")
        try:
            paths = resolve_repo_dot_loop_files(root, "redact.yaml", loop_home=home, strict=True)
        except (OSError, ValueError, RuntimeError):
            raise ValidationError("无法校验来源仓工作树的脱敏配置，fail-closed 阻断") from None
        candidates.extend((p, "<repo>/.xxn-loop/redact.yaml", False, True) for p in paths)
    candidates.extend((Path(p), "指定的 redact.yaml", True, True) for p in extra_paths)
    configs = []
    seen = set()
    for path, label, required, enabled in candidates:
        if path in seen:
            continue
        try:
            if not path.parent.is_dir() and (path.parent.is_symlink() or path.parent.exists()):
                raise ValidationError(f"{label} 父目录无效或悬空")
            path.lstat()
        except FileNotFoundError:
            if required:
                raise ValidationError(f"{label} 不存在") from None
            continue
        except OSError:
            raise ValidationError(f"{label} 无法检查") from None
        cfg = load_redact_yaml(path, source_label=label)
        if enabled:
            seen.add(path)
            configs.append(cfg)
    for cfg in extra_configs:
        if not isinstance(cfg, RedactConfig):
            raise ValidationError("extra_configs 项必须为 RedactConfig")
        if include_personal:
            configs.append(cfg)
    return RedactConfig(
        **{key: tuple(dict.fromkeys(x for cfg in configs for x in getattr(cfg, key)))
           for key in ("terms", "domains", "people", "regexes")},
        replacements={k: v for cfg in configs for k, v in cfg.replacements.items()},
        sources=tuple(s for cfg in configs for s in cfg.sources),
        rules=tuple(r for cfg in configs for r in cfg.rules),
    )


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple, Mapping)):
        for item in value.values() if isinstance(value, Mapping) else value:
            yield from _strings(item)


def validate_outbound_policy(entry: Mapping[str, Any]) -> None:
    if entry.get("outbound_redact", "public") not in ("public", "internal", "repo_only"):
        raise ValidationError("outbound_redact 仅允许 public、internal 或 repo_only")


@dataclass(frozen=True)
class OutboundGuard:
    repo: str
    policy: str
    rules: tuple[OutboundRule, ...]

    def check(self, payloads: Mapping[str, Any]) -> None:
        if not self.rules:
            return
        for field, value in payloads.items():
            for text in _strings(value):
                for rule in self.rules:
                    if match := rule.pattern.search(text):
                        line = text.count("\n", 0, match.start()) + 1
                        raise ValidationError(
                            f"外发敏感词拦截，目标仓 {sanitize_outbound_sensitive_text(self.repo, self)}，outbound_redact={self.policy}，"
                            f"字段 {field} 第{line}行，{rule.source} {rule.name}，匹配长度={len(match[0])}。"
                            "请脱敏后重试，或核对 repos_config 中的仓库策略（远端零写入）"
                        )


def read_outbound_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValidationError("无法读取 .loop-config.json 的 outbound_redact 配置") from None
    if not isinstance(data, dict) or not isinstance(data.get("repos_config", {}), dict):
        raise ValidationError("outbound_redact 配置必须为对象")
    validate_outbound_policy(data)
    for entry in data.get("repos_config", {}).values():
        if not isinstance(entry, dict):
            raise ValidationError("repos_config 仓库配置必须为对象")
        validate_outbound_policy(entry)
    return data


def offline_guard(repo: str = "", *, participants: Sequence[str] = (), repo_dir=None, cwd=None) -> OutboundGuard:
    config = read_outbound_config(cli_outbound_path(Path(active_loop_home()), Path(cwd or Path.cwd())))
    repos = _unique_config_repos(config)
    if not repo and len(repos) == 1:
        repo = repos[0]
    return outbound_guard(config, repo, participants=participants, repo_dir=repo_dir, cwd=cwd)


def outbound_guard(
    config: Mapping[str, Any], repo: str, *, participants: Sequence[str] = (),
    cwd: str | Path | None = None, loop_home: str | Path | None = None,
    extra_configs: Sequence[RedactConfig] = (), repo_dir: str | Path | None = None,
) -> OutboundGuard:
    repo = repo.partition("#")[0]
    home = Path(loop_home or active_loop_home())
    policy_config = config
    if cli_uses_default_config():
        path = cli_outbound_path(home, Path(cwd or Path.cwd()))
        if path:
            policy_config = read_outbound_config(path)
    entries = policy_config.get("repos_config", {})
    if not isinstance(entries, Mapping):
        raise ValidationError("repos_config 必须是仓库配置对象")
    validate_outbound_policy(policy_config)
    entry = repo_value(entries, repo) or {}
    validate_outbound_policy(entry)
    policy = entry.get("outbound_redact", policy_config.get("outbound_redact", "public"))
    roots = []
    try:
        current = discover_repo_dir(cwd or Path.cwd(), home)
        mappings = (config,) if policy_config is config else (config, policy_config)
        targets = {Path(repo_dir)} if repo_dir else set()
        for name in dict.fromkeys([repo, *(participants if policy == "public" else ())]):
            for mapping in mappings:
                root = lookup_repo_dir_in_config(mapping, name)
                if not root:
                    continue
                if name == repo:
                    targets.add(root)
                if root.exists() or root.is_symlink():
                    roots.append(root)
        if repo_dir:
            roots.append(Path(repo_dir))
        target_paths = {_norm_path(target) for target in targets}
        if current and (not targets or _norm_path(current) in target_paths
                        or resolve_main_checkout_dir(current, loop_home=home) in target_paths):
            roots.insert(0, current)
    except (OSError, ValueError, RuntimeError):
        raise ValidationError("无法确认工作树归属，拒绝加载仓库 redact.yaml") from None
    cfg = load_redact_yaml_union(
        loop_home=home, repo_dirs=list(dict.fromkeys(roots)), extra_configs=extra_configs,
        include_personal=policy != "repo_only",
    )
    rules = [r for r in cfg.rules if policy == "public" or not r.name.startswith("public_only.")]
    rules.sort(key=lambda r: -r.literal_length)
    return OutboundGuard(repo or "未指定", policy, tuple(rules))


def sanitize_outbound_sensitive_text(text: str, guard: OutboundGuard) -> str:
    for rule in guard.rules:
        text = rule.pattern.sub("[已脱敏]", text)
    return text


def sanitize_outbound_sensitive_in_value(value: Any, guard: OutboundGuard) -> Any:
    if isinstance(value, str):
        return sanitize_outbound_sensitive_text(value, guard)
    if isinstance(value, dict):
        return {sanitize_outbound_sensitive_in_value(k, guard): sanitize_outbound_sensitive_in_value(v, guard)
                for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return type(value)(sanitize_outbound_sensitive_in_value(v, guard) for v in value)
    return value
