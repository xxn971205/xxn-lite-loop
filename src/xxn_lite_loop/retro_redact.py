"""5.11 deep retrospective outbound mandatory redaction, multi-source redact.yaml union,
code/SQL leakage hard blocker, and whitelist-based draft `--out` path validator.
"""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .engine import FoldedIssue
from .paths import (
    _is_valid_abs_session_root_syntax,
    canonicalize_posix_path,
    classify_loop_workdir,
    is_path_within_session_root,
)
from .paths import active_loop_home
from .schema import ValidationError, parse_yaml_document

ALLOWED_REDACT_YAML_KEYS: frozenset[str] = frozenset({"v", "terms", "regex", "domains", "people", "replacements"})
ALLOWED_DRAFT_EXTENSIONS: frozenset[str] = frozenset({".md", ".txt", ".json"})

_GENERIC_TITLE_STOPWORDS: frozenset[str] = frozenset({
    "需求", "修复", "优化", "功能", "新增", "支持", "问题", "测试", "改造", "重构",
    "升级", "处理", "实现", "模块", "接口", "页面", "脚本", "配置", "文档", "校验",
    "fix", "feat", "add", "update", "test", "bug", "issue", "pr", "mr", "api", "app", "web",
})
_PUBLIC_DOMAINS: frozenset[str] = frozenset({
    "github.com", "gitlab.com", "bitbucket.org", "example.com", "example.org",
    "example.net", "localhost", "python.org", "pypi.org", "npmjs.org", "w3.org",
})
_MULTI_LABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset({
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn", "co.uk", "org.uk", "ac.uk", "gov.uk",
    "co.jp", "ne.jp", "or.jp", "com.hk", "com.tw", "com.sg", "com.au", "co.kr", "com.br",
})
_NON_EXPANDABLE_BASE_DOMAINS: frozenset[str] = frozenset({"github.io", "gitlab.io"})

# High-risk builtin secret / path / network patterns
_PEM_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_CREDENTIAL_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"glpat-[A-Za-z0-9_\-]{12,}|sk-[A-Za-z0-9\-_]{16,}|AKIA[0-9A-Z]{16}|"
    r"(?:Bearer|Basic)\s+[A-Za-z0-9\-._~+/]{12,}=*|"
    r"(?:password|passwd|secret|api_key|apikey|access_token|private_token)\s*[:=]\s*['\"]?[^\s'\",;]{6,}['\"]?)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_LOCAL_ABS_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._\-]+(?:/[^\s`\"'<>|()]+)*|"
    r"/home/[A-Za-z0-9._\-]+(?:/[^\s`\"'<>|()]+)*|"
    r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._\-]+(?:[/\\][^\s`\"'<>|()]+)*)"
)
_PRIVATE_IPV4_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"
)
_DOMAIN_IN_TEXT_RE = re.compile(
    r"\b(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+(?:local|internal|corp|lan|intra|intranet|office|company|private)\b",
    re.IGNORECASE,
)

# Fenced code blocks (including inside Markdown blockquotes `> ```...`) & unredacted business code / SQL detectors
_FENCED_BACKTICK_RE = re.compile(r"(?:^|\n)[ \t>]*```[^\n]*\n[\s\S]*?\n[ \t>]*```", re.MULTILINE)
_FENCED_TILDE_RE = re.compile(r"(?:^|\n)[ \t>]*~~~[^\n]*\n[\s\S]*?\n[ \t>]*~~~", re.MULTILINE)
_ANY_FENCE_MARKER_RE = re.compile(r"(?:^|\n)[ \t>]*(?:```|~~~)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

# Whitelisted Loop protocol / CLI / doc tokens allowed in inline backticks (provided no sensitive terms)
_SAFE_INLINE_TOKEN_RE = re.compile(
    r"^(?:"
    r"loop(?:\s+[a-z0-9\-]+(?:\s+--?[a-z0-9\-]+(?:=[^\s`]+)?)?)*|"
    r"(?:methods|templates|skills|roles)/[A-Za-z0-9_\u4e00-\u9fff.\-/]+|"
    r"(?:preferences\.yaml|redact\.yaml|hints\.md|host\.yaml|SKILL\.md|AGENTS\.md|\.loop-config\.json)|"
    r"(?:AC|TE|S|P|R|B|N|E|D)-\d+[A-Za-z0-9\-]*|"
    r"(?:3\.修-B\d+|\d+(?:\.\d+)?(?:#\d+)?)|"
    r"[A-Za-z_][A-Za-z0-9_.\-/]{0,48}"
    r")$"
)
_SQL_ATOM = r"(?:\"[^\"\n]+\"|`[^`\n]+`|\[[^\]\n]+\]|[^\W\d][\w$-]*)"
_SQL_IDENT = rf"(?:{_SQL_ATOM}(?:\s*\.\s*{_SQL_ATOM})*)"
_INLINE_CODE_EXPR_RE = re.compile(
    rf"(?:"
    rf"[A-Za-z_]\w*\s*\([^)]*\)|"  # function/method call foo(x, y)
    rf"[A-Za-z_]\w*\.[A-Za-z_]\w*\s*\(|"  # chained call a.b(
    rf"(?:==|!=|>=|<=|&&|\|\||->|=>)|"  # operators
    rf"\b[A-Za-z_]\w*\s*=\s*[^=\s]|"  # assignment x = ...
    rf";\s*\S|"  # statement separator ;
    rf"\b(?:SELECT|INSERT\s+INTO|UPDATE\s+{_SQL_IDENT}\s+SET|DELETE\s+FROM|CREATE\s+TABLE|DROP\s+TABLE)\b"
    rf")",
    re.IGNORECASE,
)
_SQL_COMMENT = r"(?:--[^\r\n]*+|/\*(?:[^*]++|\*(?!/))*+(?:\*/|\Z))"
_SQL_SELECT_TOKEN_RE = re.compile(
    rf"""{_SQL_COMMENT}|(?P<select>\bSELECT\b)|(?P<from>\bFROM\b)|;|(?P<quote>(?<!\w)'|["`\[])""",
    re.IGNORECASE,
)
_SQL_TABLE_AFTER_FROM_RE = re.compile(rf"(?:\s++|{_SQL_COMMENT})++{_SQL_ATOM}")
_SQL_QUOTED_TAIL_RE = {
    "'": re.compile(r"(?:[^'\r\n]++|'')*+'?"),
    '"': re.compile(r'(?:[^"\r\n]++|"")*+"?'),
    "`": re.compile(r"(?:[^`\r\n]++|``)*+`?"),
    "[": re.compile(r"(?:[^\]\r\n]++|\]\])*+\]?"),
}
_BARE_SQL_BLOCK_RE = re.compile(
    rf"\b(?:"
    rf"INSERT\s+INTO\s+{_SQL_IDENT}|"
    rf"UPDATE\s+{_SQL_IDENT}\s+SET\s+|"
    rf"DELETE\s+FROM\s+{_SQL_IDENT}|"
    rf"CREATE\s+TABLE\s+{_SQL_IDENT}"
    rf")",
    re.IGNORECASE,
)
_BARE_CODE_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:async\s+)?def\s+[A-Za-z_]\w*\s*\(|"
    r"class\s+[A-Za-z_]\w*\s*[\(:]|"
    r"function\s+[A-Za-z_$]\w*\s*\(|"
    r"from\s+[A-Za-z_][\w.]*\s+import\s+|"
    r"import\s+[A-Za-z_][\w.*{}, ]*(?:\s+from\s+['\"][^'\"]+['\"])?\s*;?$|"
    r"package\s+[A-Za-z_][\w.]*\s*;?|"
    r"(?:public|private|protected)\s+(?:static\s+)?(?:class|interface|void|int|String|boolean|final)\s+|"
    r"(?:const|let|var)\s+[A-Za-z_$]\w*\s*=|"
    r"return\s+[^\n;]+;|"
    r"(?:if|for|while)\s*\([^)]+\)\s*\{|"
    r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w+)+\s*\([^)]*\)\s*;?|"
    r"[A-Za-z_]\w*\s*=\s*[^=\n]+;\s*$"
    r")"
)
_TITLE_SPLIT_RE = re.compile(r"[\s,，。、：:；;（）()\[\]【】/\\\-_|·—]+")


class RedactionBlockedError(ValidationError):
    """Fail-closed outbound redaction block (maps to CLI exit code 2)."""

    def __init__(self, message: str, *, violations: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(message)
        self.violations = [dict(v) for v in violations]


@dataclass(frozen=True)
class RedactConfig:
    terms: tuple[str, ...]
    regexes: tuple[tuple[str, re.Pattern[str]], ...]
    domains: tuple[str, ...]
    people: tuple[str, ...]
    replacements: dict[str, str]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class SensitiveVocabulary:
    terms_by_category: dict[str, tuple[str, ...]]
    custom_regexes: tuple[tuple[str, re.Pattern[str]], ...]
    replacements: dict[str, str]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class RedactionResult:
    redacted_text: str
    sha256: str
    replacements_count: int
    audit_map: tuple[dict[str, str], ...]

    def to_dict(self, *, include_audit_map: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "redacted_text": self.redacted_text,
            "sha256": self.sha256,
            "replacements_count": self.replacements_count,
        }
        if include_audit_map:
            out["audit_map"] = [dict(x) for x in self.audit_map]
        return out


@dataclass(frozen=True)
class OutboundCheckResult:
    ok: bool
    violations: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "violations": [dict(v) for v in self.violations]}


def _is_valid_term(term: str, *, min_ascii_len: int = 3) -> bool:
    t = term.strip()
    if not t:
        return False
    if any("\u4e00" <= ch <= "\u9fff" for ch in t):
        return len(t) >= 2 and t not in _GENERIC_TITLE_STOPWORDS
    return len(t) >= min_ascii_len and t.lower() not in _GENERIC_TITLE_STOPWORDS


def _normalize_domain_host(host: str) -> str:
    h = host.strip().lower().strip(".")
    base, sep, port = h.partition(":")
    return base.strip(".") if (sep and ":" not in port and port.isdigit()) else h


def _is_private_or_internal_domain(host: str) -> bool:
    h = _normalize_domain_host(host)
    if not h or "." not in h:
        return False
    return not (h in _PUBLIC_DOMAINS or any(h.endswith("." + pub) for pub in _PUBLIC_DOMAINS))


def _private_base_domain(host: str) -> str | None:
    h = _normalize_domain_host(host)
    parts = [p for p in h.split(".") if p]
    if len(parts) < 2 or all(p.isdigit() for p in parts) or not _is_private_or_internal_domain(h):
        return None
    tail2 = ".".join(parts[-2:])
    base = (".".join(parts[-3:]) if len(parts) >= 3 else "") if tail2 in _MULTI_LABEL_PUBLIC_SUFFIXES else tail2
    if not base or base in _NON_EXPANDABLE_BASE_DOMAINS or not _is_private_or_internal_domain(base):
        return None
    return base


def _compile_safe_regex(raw_pattern: str, source_label: str) -> re.Pattern[str]:
    if not isinstance(raw_pattern, str) or not raw_pattern.strip():
        raise ValidationError(f"{source_label} 中的 regex 项必须为非空字符串")
    try:
        compiled = re.compile(raw_pattern)
    except re.error as exc:
        raise ValidationError(f"{source_label} 包含非法正则表达式 {raw_pattern!r}：{exc}") from exc
    # Reject empty-matching and zero-width assertion regexes structurally via regex AST min_width (e.g. `.*`, `^`, `a*`, `(?=example)`, `\b`)
    re_parser = getattr(re, "_parser", None)
    if re_parser is not None:
        min_width, _ = re_parser.parse(raw_pattern).getwidth()
        if min_width == 0:
            raise ValidationError(f"{source_label} 禁止零宽或可空匹配正则表达式 {raw_pattern!r}（fail-closed）")
    if compiled.search("") is not None:
        raise ValidationError(f"{source_label} 禁止空匹配正则表达式 {raw_pattern!r}（fail-closed）")
    return compiled


def parse_redact_yaml_text(text: str, *, source_label: str = "redact.yaml") -> RedactConfig:
    """Parse and strictly validate a `redact.yaml` document (fail-closed on unknown/duplicate keys or bad regex)."""
    if not isinstance(text, str) or not text.strip():
        raise ValidationError(f"{source_label} 内容为空")
    parsed = parse_yaml_document(text, reject_duplicate_keys=True)
    if not isinstance(parsed, dict):
        raise ValidationError(f"{source_label} 顶层必须是键值映射")

    unknown = sorted(set(parsed.keys()) - ALLOWED_REDACT_YAML_KEYS)
    if unknown:
        raise ValidationError(
            f"{source_label} 包含禁止/未知字段 {unknown}（仅允许 {sorted(ALLOWED_REDACT_YAML_KEYS)}，禁止 allowlist/exclude 绕过）"
        )

    v = parsed.get("v")
    if v != 1 or isinstance(v, bool):
        raise ValidationError(f"{source_label} 必填字段 v 必须为整数 1，收到 {v!r}")

    def _str_list(key: str) -> tuple[str, ...]:
        val = parsed.get(key)
        if val is None:
            return ()
        if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
            raise ValidationError(f"{source_label}.{key} 必须为非空字符串列表")
        return tuple(dict.fromkeys(x.strip() for x in val))

    terms = _str_list("terms")
    domains = _str_list("domains")
    people = _str_list("people")

    raw_regexes = parsed.get("regex")
    compiled_regexes: list[tuple[str, re.Pattern[str]]] = []
    if raw_regexes is not None:
        if not isinstance(raw_regexes, list):
            raise ValidationError(f"{source_label}.regex 必须为正则表达式字符串列表")
        seen_pat: set[str] = set()
        for pat in raw_regexes:
            if not isinstance(pat, str):
                raise ValidationError(f"{source_label}.regex 项必须为字符串，收到 {pat!r}")
            c = _compile_safe_regex(pat, source_label)
            if pat not in seen_pat:
                seen_pat.add(pat)
                compiled_regexes.append((pat, c))

    raw_repl = parsed.get("replacements")
    replacements: dict[str, str] = {}
    if raw_repl is not None:
        if not isinstance(raw_repl, dict):
            raise ValidationError(f"{source_label}.replacements 必须是字符串键值映射")
        for k, val in raw_repl.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(val, str) or not val.strip():
                raise ValidationError(f"{source_label}.replacements 的键和值必须为非空字符串")
            replacements[k.strip()] = val.strip()

    return RedactConfig(
        terms=terms,
        regexes=tuple(compiled_regexes),
        domains=domains,
        people=people,
        replacements=replacements,
        sources=(source_label,),
    )


def load_redact_yaml(path: str | Path) -> RedactConfig:
    """Read and validate a single `redact.yaml` file (fail-closed on missing/unreadable/invalid)."""
    p = Path(path)
    if not p.is_file():
        raise ValidationError(f"redact.yaml 文件不存在：{p}")
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(f"读取 {p} 失败：{exc}") from exc
    return parse_redact_yaml_text(raw, source_label=str(p))


def load_redact_yaml_union(
    *,
    loop_home: str | Path | None = None,
    repo_dirs: Sequence[str | Path] = (),
    extra_paths: Sequence[str | Path] = (),
    extra_configs: Sequence[RedactConfig] = (),
) -> RedactConfig:
    """Load and union `<loop_home>/redact.yaml`, all `<repo_dir>/.xxn-loop/redact.yaml`, explicit files, and in-memory configs.
    Strict union only (tighten-only). Any existing corrupt/invalid file fails closed.
    """
    candidates: list[tuple[Path, bool]] = []
    home_dir = Path(loop_home) if loop_home is not None else Path(active_loop_home())
    candidates.append((home_dir / "redact.yaml", False))
    for rdir in repo_dirs:
        rp = Path(rdir)
        if not rp.is_dir():
            raise ValidationError(f"来源仓目录不存在或不是目录，无法校验 .xxn-loop/redact.yaml：{rdir}")
        cfg_dir = rp / ".xxn-loop"
        if cfg_dir.is_symlink() and not cfg_dir.exists():
            raise ValidationError(f"来源仓 .xxn-loop 为悬空符号链接，fail-closed 阻断：{cfg_dir}")
        if cfg_dir.exists() and not cfg_dir.is_dir():
            raise ValidationError(f"来源仓 .xxn-loop 不是目录，fail-closed 阻断：{cfg_dir}")
        candidates.append((cfg_dir / "redact.yaml", False))
    for ep in extra_paths:
        candidates.append((Path(ep), True))

    seen_real: set[str] = set()
    terms: list[str] = []
    domains: list[str] = []
    people: list[str] = []
    regex_map: dict[str, re.Pattern[str]] = {}
    replacements: dict[str, str] = {}
    sources: list[str] = []

    def _merge(cfg: RedactConfig) -> None:
        terms.extend(cfg.terms)
        domains.extend(cfg.domains)
        people.extend(cfg.people)
        for pat, comp in cfg.regexes:
            regex_map.setdefault(pat, comp)
        for k, v in cfg.replacements.items():
            replacements[k] = v
        sources.extend(cfg.sources)

    for path, required in candidates:
        if path.parent.is_symlink() and not path.parent.exists():
            raise ValidationError(f"redact.yaml 父目录为悬空符号链接，fail-closed 阻断：{path.parent}")
        if path.is_symlink() and not path.exists():
            raise ValidationError(f"redact.yaml 为悬空符号链接，fail-closed 阻断：{path}")
        if not path.exists():
            if required:
                raise ValidationError(f"指定的 redact.yaml 不存在：{path}")
            continue
        real_key = os.path.realpath(str(path))
        if real_key in seen_real:
            continue
        seen_real.add(real_key)
        _merge(load_redact_yaml(path))

    for extra_cfg in extra_configs:
        if not isinstance(extra_cfg, RedactConfig):
            raise ValidationError(f"extra_configs 项必须为 RedactConfig，收到 {type(extra_cfg).__name__}")
        _merge(extra_cfg)

    return RedactConfig(
        terms=tuple(dict.fromkeys(terms)),
        regexes=tuple(regex_map.items()),
        domains=tuple(dict.fromkeys(domains)),
        people=tuple(dict.fromkeys(people)),
        replacements=replacements,
        sources=tuple(sources),
    )


def extract_sensitive_terms(
    folded_issues: Sequence[FoldedIssue],
    config: Mapping[str, Any] | None = None,
    redact_cfg: RedactConfig | None = None,
) -> SensitiveVocabulary:
    """Auto-extract 6 sensitive term categories from folded issues and merge with `redact.yaml` union."""
    repos: list[str] = []
    orgs: list[str] = []
    titles: list[str] = []
    groups: list[str] = []
    people: list[str] = []
    domains: list[str] = []
    extra_terms: list[str] = []

    def _add_repo_slug(slug: Any) -> None:
        if not isinstance(slug, str) or not (s := slug.strip()):
            return
        repos.append(s)
        parts = [p for p in s.split("/") if p]
        if len(parts) >= 2:
            orgs.append(parts[0])
            if len(parts) > 2:
                orgs.append("/".join(parts[:-1]))
            if _is_valid_term(parts[-1], min_ascii_len=3):
                repos.append(parts[-1])

    def _scan_domains(text: str) -> None:
        for m in _DOMAIN_IN_TEXT_RE.findall(text):
            if _is_private_or_internal_domain(m):
                domains.append(m)

    def _add_private_host(raw_host: Any) -> None:
        if isinstance(raw_host, str) and (cleaned := _normalize_domain_host(raw_host)) and _is_private_or_internal_domain(cleaned):
            domains.append(cleaned)
            if (base := _private_base_domain(cleaned)) and base != cleaned:
                domains.append(base)

    if isinstance(config, Mapping):
        if isinstance(config.get("owner"), str) and config["owner"].strip():
            people.append(config["owner"].strip())
        _add_private_host(config.get("host"))
        for r in config.get("repos") or []:
            _add_repo_slug(r)
        rcfg = config.get("repos_config")
        if isinstance(rcfg, Mapping):
            for rname, rinfo in rcfg.items():
                _add_repo_slug(rname)
                if isinstance(rinfo, Mapping):
                    _add_private_host(rinfo.get("host"))
                    if isinstance(rinfo.get("owner"), str) and rinfo["owner"].strip():
                        people.append(rinfo["owner"].strip())

    for folded in folded_issues:
        iss = folded.issue
        _add_repo_slug(iss.get("repo"))
        if folded.intake:
            for r in folded.intake.get("repos") or []:
                _add_repo_slug(r)
            if isinstance(folded.intake.get("owner"), str) and folded.intake["owner"].strip():
                people.append(folded.intake["owner"].strip())

        if folded.owner:
            people.append(folded.owner)
        if isinstance(iss.get("assignee"), str) and iss["assignee"].strip():
            people.append(iss["assignee"].strip())
        if isinstance(iss.get("assignees"), list):
            for a in iss["assignees"]:
                if isinstance(a, str) and a.strip():
                    people.append(a.strip())

        # Include authors from ALL non-voided issue comments (including ordinary human discussion comments)
        for c in iss.get("comments") or []:
            if isinstance(c, Mapping) and c.get("id") not in folded.voided_comment_ids:
                auth = c.get("author")
                if isinstance(auth, str) and auth.strip():
                    people.append(auth.strip())

        raw_title = str(iss.get("title") or "").strip()
        if raw_title:
            if _is_valid_term(raw_title, min_ascii_len=3):
                titles.append(raw_title)
            _scan_domains(raw_title)
            for tok in _TITLE_SPLIT_RE.split(raw_title):
                if _is_valid_term(tok, min_ascii_len=3):
                    titles.append(tok)

        if folded.plan and isinstance(folded.plan.get("follow_group"), str) and folded.plan["follow_group"].strip():
            groups.append(folded.plan["follow_group"].strip())
        for f_rec in folded.follows:
            grp = f_rec.get("group")
            if isinstance(grp, str) and grp.strip():
                groups.append(grp.strip())

        for body_text in folded.comment_body_by_key.values():
            if isinstance(body_text, str):
                _scan_domains(body_text)

    explicit_people: list[str] = []
    if redact_cfg is not None:
        extra_terms.extend(redact_cfg.terms)
        domains.extend(redact_cfg.domains)
        explicit_people.extend(redact_cfg.people)

    auto_people = [x.strip() for x in people if isinstance(x, str) and x.strip()]
    terms_by_category = {
        "repo": tuple(dict.fromkeys(x for x in repos if x)),
        "org": tuple(dict.fromkeys(x for x in orgs if _is_valid_term(x, min_ascii_len=2))),
        "title": tuple(dict.fromkeys(x for x in titles if x)),
        "group": tuple(dict.fromkeys(x for x in groups if x)),
        "person": tuple(dict.fromkeys([*auto_people, *(x for x in explicit_people if x)])),
        "domain": tuple(dict.fromkeys(x for x in domains if x)),
        "custom": tuple(dict.fromkeys(x for x in extra_terms if x)),
    }
    return SensitiveVocabulary(
        terms_by_category=terms_by_category,
        custom_regexes=redact_cfg.regexes if redact_cfg is not None else (),
        replacements=dict(redact_cfg.replacements) if redact_cfg is not None else {},
        sources=redact_cfg.sources if redact_cfg is not None else (),
    )


def _term_pattern(term: str, *, category: str = "") -> re.Pattern[str]:
    escaped = re.escape(term)
    if category == "domain" and term.isascii() and "." in term and term[0].isalnum() and term[-1].isalnum():
        return re.compile(rf"(?<![A-Za-z0-9_\-])(?:[A-Za-z0-9][A-Za-z0-9\-]{{0,62}}\.)*{escaped}(?![A-Za-z0-9_\-])", re.IGNORECASE)
    # Pure ASCII word-like terms use ASCII word boundaries so English words are not split mid-word,
    # while still matching adjacent Chinese characters, slashes, dots, or punctuation.
    if term.isascii() and term[0].isalnum() and term[-1].isalnum():
        return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE if term.isascii() else 0)


def _vocab_dedup_key(term: str) -> str:
    """Match `_term_pattern` case sensitivity: ASCII terms are case-insensitive; non-ASCII terms are case-sensitive."""
    return term.lower() if term.isascii() else term


def _ordered_vocab_entries(vocab: SensitiveVocabulary) -> list[tuple[str, str, str]]:
    """Return deterministic `(term, category, replacement)` sorted by length descending, then lexicographically."""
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
    out: list[tuple[str, str, str]] = []
    for term, cat in raw_entries:
        if term in vocab.replacements:
            repl = vocab.replacements[term]
        else:
            counters[cat] = counters.get(cat, 0) + 1
            repl = f"[已脱敏-{cat_labels.get(cat, cat)}-{counters[cat]}]"
        out.append((term, cat, repl))
    return out


def redact_text(text: str, vocab: SensitiveVocabulary) -> RedactionResult:
    """Deterministically redact credentials, paths, fenced code blocks, vocabulary terms, and custom regexes."""
    result = text
    audit: list[dict[str, str]] = []
    total_count = 0

    def _sub_pattern(pat: re.Pattern[str], repl_or_fn: Any, category: str) -> None:
        nonlocal result, total_count

        def _wrap(m: re.Match[str]) -> str:
            nonlocal total_count
            total_count += 1
            replacement = repl_or_fn(m) if callable(repl_or_fn) else str(repl_or_fn)
            audit.append({"category": category, "original": m.group(0), "replacement": replacement})
            return replacement

        result = pat.sub(_wrap, result)

    # Stage 1: High-risk credentials, emails, local absolute paths, private IPv4
    _sub_pattern(_PEM_PRIVATE_KEY_RE, "[已脱敏私钥]", "credential")
    _sub_pattern(_CREDENTIAL_RE, "[已脱敏凭据]", "credential")
    _sub_pattern(_EMAIL_RE, "[已脱敏邮箱]", "email")
    _sub_pattern(_LOCAL_ABS_PATH_RE, "[已脱敏本机路径]", "local_path")
    _sub_pattern(_PRIVATE_IPV4_RE, "[已脱敏内网地址]", "private_ip")

    # Stage 2: Fenced business code blocks
    block_idx = 0

    def _next_block(_m: re.Match[str]) -> str:
        nonlocal block_idx
        block_idx += 1
        return f"[已脱敏代码块-{block_idx}]"

    _sub_pattern(_FENCED_BACKTICK_RE, _next_block, "code_block")
    _sub_pattern(_FENCED_TILDE_RE, _next_block, "code_block")

    # Stage 3: Vocabulary terms (longest-first deterministic) & custom regexes
    for term, cat, repl in _ordered_vocab_entries(vocab):
        _sub_pattern(_term_pattern(term, category=cat), repl, cat)

    for idx, (_pat_str, comp) in enumerate(vocab.custom_regexes, start=1):
        _sub_pattern(comp, f"[已脱敏正则-{idx}]", "custom_regex")

    digest = hashlib.sha256(result.encode("utf-8")).hexdigest()
    return RedactionResult(
        redacted_text=result,
        sha256=digest,
        replacements_count=total_count,
        audit_map=tuple(audit),
    )


def _find_bare_select_sql_line(text: str) -> int | None:
    """Scan forward for a SELECT and a table-bearing FROM in the same statement; return 1-based line or None."""
    pos = 0
    select_pos: int | None = None
    while token := _SQL_SELECT_TOKEN_RE.search(text, pos):
        pos = token.end()
        kind = token.lastgroup
        if kind == "select":
            select_pos = token.start()
        elif token[0] == ";":
            select_pos = None
        elif select_pos is not None and kind == "from":
            if _SQL_TABLE_AFTER_FROM_RE.match(text, pos):
                return text.count("\n", 0, select_pos) + 1
        elif select_pos is not None and kind == "quote":
            # The token excludes apostrophes following a word character. A
            # quoted tail consumes doubled escapes and ends by the line break,
            # so an unfinished quote in prose cannot hide the next line's SQL.
            pos = _SQL_QUOTED_TAIL_RE[token[0]].match(text, pos).end()
    return None


def verify_redacted_for_outbound(text: str, vocab: SensitiveVocabulary) -> OutboundCheckResult:
    """Independent fail-closed scan on final outbound payload (terms, secrets, fenced & inline code/SQL)."""
    violations: list[dict[str, Any]] = []

    def _line_of(offset: int) -> int:
        return text.count("\n", 0, offset) + 1

    def _add(rule: str, detail: str, *, line: int) -> None:
        violations.append({"rule": rule, "detail": detail, "line": line})

    # 1. Built-in high-risk secret / path / private network checks
    for rule, pat in (
        ("private_key", _PEM_PRIVATE_KEY_RE),
        ("credential", _CREDENTIAL_RE),
        ("email", _EMAIL_RE),
        ("local_abs_path", _LOCAL_ABS_PATH_RE),
        ("private_ipv4", _PRIVATE_IPV4_RE),
        ("internal_domain", _DOMAIN_IN_TEXT_RE),
    ):
        for m in pat.finditer(text):
            _add(rule, f"命中未脱敏高危信息（{rule}）", line=_line_of(m.start()))
            break

    # 2. Vocabulary terms & custom regex residuals
    for term, cat, _ in _ordered_vocab_entries(vocab):
        m_term = _term_pattern(term, category=cat).search(text)
        if m_term is not None:
            _add(f"vocab_{cat}", f"残余敏感词（类别={cat}，词长={len(term)}）", line=_line_of(m_term.start()))

    for pat_str, comp in vocab.custom_regexes:
        m_custom = comp.search(text)
        if m_custom is not None:
            _add("custom_regex", f"命中 redact.yaml 自定义脱敏正则 {pat_str!r}", line=_line_of(m_custom.start()))

    # 3. Fenced and inline / bare unredacted business code & SQL hard blocker
    m_fence = _ANY_FENCE_MARKER_RE.search(text)
    if m_fence is not None:
        fence_offset = m_fence.start() + (1 if m_fence.group(0).startswith("\n") else 0)
        _add("code_block_not_redacted", "包含未替换为 [已脱敏代码块-<n>] 的围栏代码块", line=_line_of(fence_offset))

    for m in _INLINE_CODE_RE.finditer(text):
        snippet = m.group(1).strip()
        if not snippet or _SAFE_INLINE_TOKEN_RE.match(snippet):
            continue
        if _INLINE_CODE_EXPR_RE.search(snippet):
            _add("code_block_not_redacted", f"行内反引号包含未脱敏业务代码/表达式片段：{snippet[:48]!r}", line=_line_of(m.start()))

    m_sql = _BARE_SQL_BLOCK_RE.search(text)
    sel_line = _find_bare_select_sql_line(text) if m_sql is None else None
    if m_sql is not None or sel_line is not None:
        sql_line = _line_of(m_sql.start()) if m_sql is not None else int(sel_line or 1)
        _add("code_block_not_redacted", "包含未脱敏裸 SQL 语句（支持多行与带引号表名）", line=sql_line)

    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("[已脱敏"):
            continue
        if _BARE_CODE_LINE_RE.search(line):
            _add("code_block_not_redacted", f"包含未脱敏裸业务代码行：{stripped[:48]!r}", line=line_no)

    return OutboundCheckResult(ok=not violations, violations=tuple(violations))


@contextmanager
def _patched_env(env: Mapping[str, str] | None) -> Iterator[None]:
    if env is None or env is os.environ:
        yield
        return
    snapshot = dict(env)
    prev = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(snapshot)
        yield
    finally:
        os.environ.clear()
        os.environ.update(prev)


def _canonical_fs_path(raw: str | Path) -> Path:
    """Canonicalize path using `paths.canonicalize_posix_path` so macOS case-insensitive aliases unify."""
    return Path(canonicalize_posix_path(str(raw)))


def _is_subpath(child: Path, parent: Path) -> bool:
    c_str = canonicalize_posix_path(str(child))
    p_str = canonicalize_posix_path(str(parent))
    if os.name == "nt":
        c_str = c_str.lower()
        p_str = p_str.lower()
    try:
        Path(c_str).relative_to(Path(p_str))
        return True
    except ValueError:
        return False


def _resolve_and_check_no_loop_home_symlinks(
    abs_raw: Path,
    home_canon: Path,
    *,
    label: str,
    require_directory_leaf: bool = False,
) -> Path:
    """Walk raw path components left-to-right (POSIX semantics without pre-normpath collapse).
    Rejects any symlink component whose parent sits inside `<loop_home>` (even if followed by `..`),
    any dangling symlink along the path, and any existing non-directory file used as a parent (or leaf dir).
    """
    parts = abs_raw.parts
    if not parts:
        raise ValidationError(f"{label} 路径不能为空")
    cur = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        is_last = idx == len(parts) - 1
        if part in ("", "."):
            continue
        if part == "..":
            # `cur` was already checked for `<loop_home>` symlinks and resolved if outside `<loop_home>`
            if cur.exists() and not cur.is_dir():
                raise ValidationError(f"{label} 路径包含非目录父级 {cur}，拒绝写入")
            cur = cur.parent
            continue
        if cur.exists() and not cur.is_dir():
            raise ValidationError(f"{label} 路径包含非目录父级 {cur}，拒绝写入")
        cur = cur / part
        if cur.is_symlink():
            if _is_subpath(_canonical_fs_path(cur.parent), home_canon):
                raise ValidationError(f"{label} 路径在 Loop 根目录内包含符号链接组件 {cur}，拒绝写入")
            if is_last:
                raise ValidationError(f"{label} 禁止指向符号链接：{abs_raw}")
            if not cur.exists():
                raise ValidationError(f"{label} 路径包含悬空符号链接 {cur}，拒绝写入")
            cur = _canonical_fs_path(cur)
        if is_last and require_directory_leaf and cur.exists() and not cur.is_dir():
            raise ValidationError(f"{label} 目标已存在且不是目录：{abs_raw}")

    if require_directory_leaf and cur.exists() and not cur.is_dir():
        raise ValidationError(f"{label} 目标已存在且不是目录：{abs_raw}")

    # Canonicalize deepest existing prefix (preserving macOS case-canonicalization) + non-existent tail
    tail: list[str] = []
    probe = cur
    while not probe.exists() and probe.parent != probe:
        tail.append(probe.name)
        probe = probe.parent
    resolved = _canonical_fs_path(probe)
    for seg in reversed(tail):
        resolved = resolved / seg
    return resolved


def _assert_within_loop_handoff(
    resolved: Path,
    home_canon: Path,
    *,
    label: str,
    allow_handoff_root: bool,
    reject_hidden: bool,
) -> None:
    """Single shared `<loop_home>/handoff/` whitelist guard for both `--out-dir` and `--out`."""
    handoff_dir = home_canon / "handoff"
    if handoff_dir.is_symlink():
        raise ValidationError(f"<loop_home>/handoff 禁止为符号链接，拒绝写入 {label}")
    if handoff_dir.exists() and not handoff_dir.is_dir():
        raise ValidationError(f"<loop_home>/handoff 不是目录，拒绝写入 {label}")
    handoff_canon = _canonical_fs_path(handoff_dir)
    if (
        not _is_subpath(handoff_canon, home_canon)
        or not _is_subpath(resolved, handoff_canon)
        or (not allow_handoff_root and resolved == handoff_canon)
    ):
        raise ValidationError(
            f"<loop_home> 内的 {label} 仅允许位于 <loop_home>/handoff/ 下，禁止覆盖配置或运行态文件"
        )
    if reject_hidden:
        rel_parts = Path(canonicalize_posix_path(str(resolved))).relative_to(handoff_canon).parts
        if _has_git_or_hidden_component(rel_parts, check_all_hidden=True):
            raise ValidationError(f"{label} 禁止写入 handoff 内的隐藏文件或 .git")


def validate_out_dir_path(
    out_dir: str | Path,
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Shared whitelist validator for controlled bundle `--out-dir` (safe on macOS case aliases, symlinks & non-dir files)."""
    if not str(out_dir).strip():
        raise ValidationError("--out-dir 不能为空")
    eff_cwd = Path(os.getcwd() if cwd is None else cwd)
    raw_p = Path(out_dir)
    abs_raw = raw_p if raw_p.is_absolute() else (eff_cwd / raw_p)

    with _patched_env(env):
        home_canon = _canonical_fs_path(active_loop_home())

    resolved = _resolve_and_check_no_loop_home_symlinks(
        abs_raw, home_canon, label="--out-dir", require_directory_leaf=True
    )
    if any(part.lower() == ".git" for part in resolved.parts):
        raise ValidationError(f"--out-dir 禁止指向 .git：{out_dir}")
    if _is_subpath(resolved, home_canon):
        _assert_within_loop_handoff(
            resolved, home_canon, label="--out-dir", allow_handoff_root=True, reject_hidden=False
        )
    return resolved


def _resolve_caller_role_and_root(
    *, cwd: str | None = None, env: Mapping[str, str] | None = None
) -> tuple[str, Path | None]:
    """Resolve caller role (`复盘`, `搭档`, `outside_loop_home`, or other) with double-layer session root check."""
    with _patched_env(env):
        try:
            active_loop_home()
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        env_map = os.environ
        eff_cwd = os.getcwd() if cwd is None else cwd

        if "XXN_LOOP_SESSION_ROOT" in env_map:
            if env_map.get("XXN_LOOP_HOME") == "":
                raise ValidationError("已设置 XXN_LOOP_SESSION_ROOT 时，XXN_LOOP_HOME 不得为空字符串")
            raw_sr = env_map["XXN_LOOP_SESSION_ROOT"]
            if not _is_valid_abs_session_root_syntax(raw_sr):
                raise ValidationError(f"XXN_LOOP_SESSION_ROOT 语法非法：{raw_sr!r}")
            sr_cls = classify_loop_workdir(raw_sr)
            if sr_cls.state != "outside_loop_home":
                if sr_cls.state != "valid_role" or sr_cls.context is None:
                    raise ValidationError("XXN_LOOP_SESSION_ROOT 位于 Loop 根目录内但非合法角色目录，拒绝操作")
                role = sr_cls.context.role
                cwd_cls = classify_loop_workdir(eff_cwd)
                if cwd_cls.state != "outside_loop_home":
                    if cwd_cls.state != "valid_role" or cwd_cls.context is None or cwd_cls.context.role != role:
                        raise ValidationError(f"当前工作目录与会话启动根角色（{role}）不一致，拒绝操作")
                    ok_sub, _, _, err_msg = is_path_within_session_root(eff_cwd, raw_sr, cwd_ctx=cwd_cls.context)
                    if not ok_sub:
                        raise ValidationError(err_msg)
                return role, Path(os.path.realpath(raw_sr))

        cwd_cls = classify_loop_workdir(eff_cwd)
        if cwd_cls.state == "outside_loop_home":
            return "outside_loop_home", None
        if cwd_cls.state == "valid_role" and cwd_cls.context is not None:
            return cwd_cls.context.role, Path(os.path.realpath(eff_cwd))
        raise ValidationError("当前目录位于 Loop 根目录内但非合法角色目录，拒绝操作")


def _has_git_or_hidden_component(rel_parts: Sequence[str], *, check_all_hidden: bool = False) -> bool:
    for idx, part in enumerate(rel_parts):
        if part.lower() == ".git":
            return True
        if check_all_hidden and part.startswith("."):
            return True
        if idx == len(rel_parts) - 1 and part.startswith("."):
            return True
    return False


def validate_redact_out_path(
    out_path: str | Path,
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Whitelist-based validation for `loop retro redact --out` draft path (fail-closed against symlink/.git/case-alias/loop_home writes)."""
    caller_role, session_root_real = _resolve_caller_role_and_root(cwd=cwd, env=env)
    if caller_role not in {"复盘", "搭档", "outside_loop_home"}:
        raise ValidationError(f"受管角色 {caller_role!r} 禁止执行 loop retro redact --out")

    raw_p = Path(out_path)
    if not str(out_path).strip():
        raise ValidationError("--out 路径不能为空")
    eff_cwd = Path(os.getcwd() if cwd is None else cwd)
    abs_raw = raw_p if raw_p.is_absolute() else (eff_cwd / raw_p)

    with _patched_env(env):
        home_canon = _canonical_fs_path(active_loop_home())

    real_target = _resolve_and_check_no_loop_home_symlinks(
        abs_raw, home_canon, label="--out", require_directory_leaf=False
    )
    if real_target.exists() and real_target.is_dir():
        raise ValidationError(f"--out 目标不能是目录：{out_path}")
    if real_target.is_symlink():
        raise ValidationError(f"--out 禁止指向符号链接：{out_path}")

    if real_target.name.startswith("."):
        raise ValidationError(f"--out 禁止写入隐藏点文件：{real_target.name!r}")
    if real_target.suffix.lower() not in ALLOWED_DRAFT_EXTENSIONS:
        raise ValidationError(
            f"--out 仅允许写入普通文本草案（{sorted(ALLOWED_DRAFT_EXTENSIONS)}），收到：{real_target.name!r}"
        )
    if any(part.lower() == ".git" for part in real_target.parts):
        raise ValidationError(f"--out 严禁写入 .git 目录或文件：{out_path}")

    in_loop_home = _is_subpath(real_target, home_canon)

    if caller_role == "复盘":
        session_canon = _canonical_fs_path(session_root_real) if session_root_real is not None else None
        if session_canon is None or not _is_subpath(real_target, session_canon):
            raise ValidationError("复盘会话 --out 仅允许写入本复盘会话启动根工作目录内子路径")
        rel_parts = Path(canonicalize_posix_path(str(real_target))).relative_to(session_canon).parts
        if _has_git_or_hidden_component(rel_parts, check_all_hidden=True):
            raise ValidationError("复盘会话 --out 禁止写入隐藏目录/隐藏文件或 .git")
        return real_target

    # 搭档 or outside_loop_home: strict whitelist inside <loop_home> -> ONLY <loop_home>/handoff/
    if in_loop_home:
        _assert_within_loop_handoff(
            real_target, home_canon, label="--out", allow_handoff_root=False, reject_hidden=True
        )
        return real_target

    return real_target
