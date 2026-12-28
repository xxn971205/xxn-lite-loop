"""Remote outbound local-machine-path detection, sanitization, and preflight guard.

Prevents leaking workstation-specific absolute paths (user home directories, ADE/host
data dirs, installed package paths, or temp directories) into remote Forge issues,
comments, ledgers, or pull/merge requests.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .paths import is_windows_style_path, parse_loop_workdir, workdir_matches_attempt
from .redact_vocab import OutboundGuard
from .schema import ValidationError, render_record_comment

REDACTED_LOCAL_PATH = "<redacted-local-path>"

_POSIX_SEP = r"(?:\\/|/)"
_ANY_SEP = r"(?:\\\\|\\/|\\|/)"
_WEB_URL_PATH_RE = re.compile(r"\b(?:https?|ssh|git)://[^\s\"'`<>)\]}*，。；：、?#]+", re.IGNORECASE)
_STOP = r"\s\"'`<>)\]}*，。；：、"
_POSIX_SEG = rf"[^{_STOP}/\\]"
_POSIX_CHAIN = rf"(?:{_POSIX_SEP}{_POSIX_SEG}*)*"
_PREFIX_SEG = rf"[^{_STOP}?#=&]"
_ABS_OR_TILDE_PREFIX = (
    rf"(?:(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?(?:~|{_POSIX_SEP}){_PREFIX_SEG}*?{_ANY_SEP}"
    rf"|(?<![A-Za-z0-9_])(?:(?:\\\\\\\\|\\\\)\?{_ANY_SEP})?[A-Za-z]:{_ANY_SEP}{_PREFIX_SEG}*?{_ANY_SEP})"
)
_SITE_PKG_ENV_PREFIX = (
    rf"(?:(?<![A-Za-z0-9._/\-])(?:\.?venv|virtualenv|conda|envs|lib)(?:{_ANY_SEP}{_PREFIX_SEG}*?)?{_ANY_SEP})"
)

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Scanned after masking web URL scheme://host/path spans to spaces; URL ?query and #fragment are always scanned.
    # 1-2. POSIX home paths: /Users/<u...>, /home/<u...> (case-insensitive, file://, raw / or JSON \/)
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?{_POSIX_SEP}Users{_POSIX_SEP}{_POSIX_SEG}+{_POSIX_CHAIN}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?{_POSIX_SEP}home{_POSIX_SEP}{_POSIX_SEG}+{_POSIX_CHAIN}",
        re.IGNORECASE,
    ),
    # 3. Windows user home paths: [A-Za-z]:[/\\]Users[/\\]<u...> (raw or JSON-escaped \\ / \/)
    re.compile(
        rf"(?<![A-Za-z0-9_])(?:(?:\\\\\\\\|\\\\)\?{_ANY_SEP})?[A-Za-z]:{_ANY_SEP}Users{_ANY_SEP}{_POSIX_SEG}+(?:{_ANY_SEP}[^{_STOP}]*)?",
        re.IGNORECASE,
    ),
    # 4-6. Host / ADE / installed package internals (distinguish local/installed roots from repo-relative paths)
    re.compile(
        rf"(?:(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP}|~)?{_ANY_SEP}|{_ABS_OR_TILDE_PREFIX})\.t3{_ANY_SEP}userdata{_ANY_SEP}[^{_STOP}]*",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP}|~)?{_ANY_SEP}|{_ABS_OR_TILDE_PREFIX})antigravity-acp{_ANY_SEP}[^{_STOP}]*",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:(?<![A-Za-z0-9._/\-])|{_ABS_OR_TILDE_PREFIX}|{_SITE_PKG_ENV_PREFIX})site-packages{_ANY_SEP}xxn_lite_loop{_ANY_SEP}[^{_STOP}]*",
        re.IGNORECASE,
    ),
    # 7-9. POSIX temp directories: /private/tmp/, /tmp/, /private/var/folders/, /var/folders/
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?{_POSIX_SEP}private{_POSIX_SEP}tmp{_POSIX_SEP}{_POSIX_SEG}*{_POSIX_CHAIN}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?{_POSIX_SEP}tmp{_POSIX_SEP}{_POSIX_SEG}*{_POSIX_CHAIN}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9._/\-])(?:file:{_POSIX_SEP}{_POSIX_SEP})?(?:{_POSIX_SEP}private)?{_POSIX_SEP}var{_POSIX_SEP}folders{_POSIX_SEP}{_POSIX_SEG}*{_POSIX_CHAIN}",
        re.IGNORECASE,
    ),
    # 10. Windows temp directory: AppData\Local\Temp (raw, forward-slash, or JSON-escaped \\ / \/)
    re.compile(
        rf"(?:(?<![A-Za-z0-9._/\-])|{_ABS_OR_TILDE_PREFIX})AppData{_ANY_SEP}Local{_ANY_SEP}Temp(?:{_ANY_SEP}[^{_STOP}]*)?",
        re.IGNORECASE,
    ),
)

_EXACT_LEGACY_WORK_REL_RE = re.compile(r"^work/[^/]+/[^/]+#\d+/[^/]+$")
_LOCAL_PATH_DICT_KEYS: frozenset[str] = frozenset({"path", "marker_path", "worktree_root", "main_checkout"})


def _mask_web_url_paths(text: str) -> str:
    """Replace scheme://host/path segments (stopping before `?` and `#`) with equal-length spaces."""
    if "://" not in text:
        return text
    return _WEB_URL_PATH_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _collect_leak_spans(text: str) -> list[tuple[int, int, str]]:
    if not text:
        return []
    scan_text = _mask_web_url_paths(text)
    raw_matches: list[tuple[int, int, str]] = []
    for pat in _LOCAL_PATH_PATTERNS:
        for m in pat.finditer(scan_text):
            raw_matches.append((m.start(), m.end(), text[m.start():m.end()]))
    if not raw_matches:
        return []
    raw_matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    merged: list[tuple[int, int, str]] = []
    for start, end, matched in raw_matches:
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                prev_start = merged[-1][0]
                merged[-1] = (prev_start, end, text[prev_start:end])
            continue
        merged.append((start, end, matched))
    return merged


def find_local_machine_path_leaks(text: str) -> list[str]:
    """Detect workstation-local paths that must never be sent to remote Forge surfaces."""
    if not isinstance(text, str) or not text:
        return []
    seen: set[str] = set()
    leaks: list[str] = []
    for _, _, matched in _collect_leak_spans(text):
        if matched not in seen:
            seen.add(matched)
            leaks.append(matched)
    return leaks


def sanitize_local_machine_paths(text: str, *, replacement: str = REDACTED_LOCAL_PATH) -> str:
    """Replace detected local machine paths in diagnostic/system text with a neutral placeholder."""
    if not isinstance(text, str) or not text:
        return text
    spans = _collect_leak_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end, _ in spans:
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _looks_like_absolute_local_path(value: str) -> bool:
    s = value.strip()
    if not s:
        return False
    if s.startswith("/") or s.startswith("~"):
        return True
    if is_windows_style_path(s):
        return True
    return False


def sanitize_local_paths_in_value(value: Any, *, replacement: str = REDACTED_LOCAL_PATH) -> Any:
    """Recursively sanitize local machine paths inside structured JSON-compatible data."""
    if isinstance(value, str):
        return sanitize_local_machine_paths(value, replacement=replacement)
    if isinstance(value, list):
        return [sanitize_local_paths_in_value(item, replacement=replacement) for item in value]
    if isinstance(value, tuple):
        return [sanitize_local_paths_in_value(item, replacement=replacement) for item in value]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str in _LOCAL_PATH_DICT_KEYS and isinstance(v, str) and _looks_like_absolute_local_path(v):
                out[key_str] = replacement
            else:
                out[key_str] = sanitize_local_paths_in_value(v, replacement=replacement)
        return out
    return value


def assert_no_remote_local_path_leaks(
    payloads: Mapping[str, Any] | Sequence[tuple[str, Any]] | str,
    *,
    context: str = "",
    guard: OutboundGuard | None = None,
) -> None:
    """Fail-closed Stage-A preflight guard rejecting any local machine path before remote writes."""
    if isinstance(payloads, str):
        items: list[tuple[str, Any]] = [("payload", payloads)]
    elif isinstance(payloads, Mapping):
        items = [(str(k), v) for k, v in payloads.items()]
    else:
        items = [(str(k), v) for k, v in payloads]

    if guard:
        for label, raw in items:
            guard.check({label: raw})
    hits: list[str] = []
    for label, raw in items:
        if raw is None:
            continue
        if isinstance(raw, str):
            found = find_local_machine_path_leaks(raw)
        elif isinstance(raw, (list, tuple)):
            found = []
            for elem in raw:
                if isinstance(elem, str):
                    for leak in find_local_machine_path_leaks(elem):
                        if leak not in found:
                            found.append(leak)
        else:
            found = find_local_machine_path_leaks(str(raw))
        if found:
            extra = f" 等共 {len(found)} 处" if len(found) > 3 else ""
            hits.append(f"{label} 命中本机路径{extra}")

    if hits:
        prefix = f"外发远端前检测到本机绝对/临时路径泄漏（{context}）" if context else "外发远端前检测到本机绝对/临时路径泄漏"
        raise ValidationError(
            f"{prefix}：{'；'.join(hits)}。请改用仓库相对路径、逻辑来源或脱敏摘要后重试（已拦截，远端零写入）"
        )


def assert_rendered_records_no_local_path_leaks(
    comments: Sequence[tuple[dict[str, Any], str]], *,
    render_title: str = "", design_content: str | None = None, context: str = "", guard: OutboundGuard | None = None,
    issue_ref: str = "", allowed_repos: Sequence[str] | None = None,
) -> None:
    payloads = []
    for index, (record, body) in enumerate(comments, 1):
        rendered = render_record_comment(render_title, record, body)
        if guard:
            guard.check({f"comment#{index}.body": body.strip(), f"comment#{index}": rendered,
                         f"comment#{index}.fields": record})
        if record.get("kind") == "brief" and record.get("workdir") is not None:
            path_record = prepare_record_for_leak_check(issue_ref, record, allowed_repos=allowed_repos)
            rendered = render_record_comment(render_title, path_record, body)
        payloads.append((str(record["key"]), rendered))
    if design_content is not None:
        if guard:
            guard.check({"design_content": design_content})
        payloads.append(("design_content", design_content))
    assert_no_remote_local_path_leaks(payloads, context=context)


def _find_git_root(start_dir: Path) -> Path | None:
    try:
        cur = start_dir.resolve()
    except OSError:
        cur = start_dir
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def normalize_design_origin(
    explicit_origin: str | None,
    *,
    file_path: str | None,
    cwd: str | None = None,
) -> str:
    """Normalize design `origin`: preserve explicit values; convert omitted file paths to repo-relative or logical source."""
    if explicit_origin is not None and str(explicit_origin).strip():
        return str(explicit_origin).strip()

    raw = str(file_path or "").strip()
    if not raw:
        return "本地文件"

    base_dir = Path(cwd) if cwd else Path(os.getcwd())
    is_win_raw = is_windows_style_path(raw)
    if os.name == "nt" or not is_win_raw:
        p = Path(raw) if (Path(raw).is_absolute() or is_win_raw) else (base_dir / raw)
        search_dir = p.parent if p.parent.exists() else (base_dir if base_dir.exists() else None)
        if search_dir is not None:
            git_root = _find_git_root(search_dir)
            if git_root is not None:
                try:
                    rel = p.resolve().relative_to(git_root)
                    rel_posix = rel.as_posix()
                    if rel_posix and not rel_posix.startswith("..") and not find_local_machine_path_leaks(rel_posix):
                        return rel_posix
                except (OSError, ValueError):
                    pass

        if not Path(raw).is_absolute() and not is_win_raw and not raw.startswith("~"):
            norm_rel = raw.replace("\\", "/")
            if norm_rel and not norm_rel.startswith("../") and norm_rel != ".." and not find_local_machine_path_leaks(norm_rel):
                return norm_rel

    name = Path(raw.replace("\\", "/")).name.strip()
    if name and name not in {".", ".."} and not find_local_machine_path_leaks(name):
        return f"本地文件:{name}"
    return "本地文件"


def is_valid_legacy_brief_workdir(
    issue_ref: str,
    record: Mapping[str, Any],
    *,
    allowed_repos: Sequence[str] | None = None,
) -> bool:
    """Verify legacy `brief.workdir` strictly matches `<loop_home>/work/<repo>-<num>/<unit>#<att>/<part_repo>/`."""
    if record.get("kind") != "brief":
        return False
    workdir = record.get("workdir")
    if workdir is None:
        return False

    unit_id = str(record.get("stage") or "").strip()
    attempt = record.get("attempt")
    if not unit_id or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        return False

    raw_repos = record.get("repos")
    brief_repos: list[str] | None = (
        [str(r).strip() for r in raw_repos if isinstance(r, str) and r.strip()]
        if isinstance(raw_repos, list) and raw_repos
        else None
    )
    issue_allowed: list[str] | None = (
        [str(r).strip() for r in allowed_repos if isinstance(r, str) and r.strip()]
        if allowed_repos is not None
        else None
    )
    effective_repos = brief_repos if brief_repos else issue_allowed
    if not effective_repos:
        # Fail closed: never exempt `brief.workdir` if the effective participating repo set cannot be determined.
        return False

    candidates: list[tuple[str | None, Any]]
    if isinstance(workdir, str):
        candidates = [(None, workdir)]
    elif isinstance(workdir, Mapping) and workdir:
        candidates = [(str(k).strip(), v) for k, v in workdir.items()]
    elif isinstance(workdir, list) and workdir:
        candidates = [(None, v) for v in workdir]
    else:
        return False

    def _repo_in(repo_name: str, pool: Sequence[str], *, case_insensitive: bool) -> bool:
        if case_insensitive:
            low = repo_name.lower()
            return any(low == item.lower() for item in pool)
        return repo_name in pool

    for expected_repo, raw_path in candidates:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return False
        ctx = parse_loop_workdir(raw_path, allow_tilde_logical=True)
        if ctx is None or ctx.unit_id is None or ctx.attempt is None:
            return False
        if not _EXACT_LEGACY_WORK_REL_RE.fullmatch(ctx.rel_path):
            return False
        if brief_repos and issue_allowed:
            if not all(_repo_in(r, issue_allowed, case_insensitive=ctx.is_windows) for r in brief_repos):
                return False
        if expected_repo is not None:
            if not expected_repo or not _repo_in(expected_repo, effective_repos, case_insensitive=ctx.is_windows):
                return False
            target_repos: list[str] = [expected_repo]
        else:
            target_repos = list(effective_repos)
        if not workdir_matches_attempt(ctx, unit_id, attempt, issue_ref=issue_ref, repos=target_repos):
            return False
    return True


def prepare_record_for_leak_check(
    issue_ref: str,
    record: Mapping[str, Any],
    *,
    allowed_repos: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return a copy of `record` for leak checking; reject any invalid `brief.workdir` directly and exempt ONLY strictly verified legacy `brief.workdir`."""
    copy = dict(record)
    if copy.get("kind") == "brief" and copy.get("workdir") is not None:
        if not is_valid_legacy_brief_workdir(issue_ref, copy, allowed_repos=allowed_repos):
            raise ValidationError(
                f"外发远端前检测到非法或越界 brief.workdir（需求 {issue_ref}）："
                "仅传统 <loop_home>/work/<主仓编码>-<号>/<单元编码>#<attempt>/<参与仓编码>/ 且与当前需求、单元、尝试及参与仓完全匹配时才允许写入"
                "（现代模式请省略 brief.workdir；已拦截，远端零写入）"
            )
        copy.pop("workdir", None)
    return copy
