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
from .schema import ValidationError

REDACTED_LOCAL_PATH = "<redacted-local-path>"

_SEP = r"(?:\\\\|\\|/)"
_WEB_URL_RE = re.compile(r"\b(?:https?|ssh|git)://[^\s\"'`<>)\]}，。；：、]+", re.IGNORECASE)
_STOP = r"\s\"'`<>)\]}*，。；：、"

_LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    # (pattern, skip_inside_web_url)
    # 1-2. POSIX home paths: /Users/<u...>, /home/<u...> (including file:// URIs)
    (re.compile(rf"(?<![A-Za-z0-9._/\-])(?:file://)?/Users/[^{_STOP}/\\]+(?:/[^{_STOP}\\]*)?"), True),
    (re.compile(rf"(?<![A-Za-z0-9._/\-])(?:file://)?/home/[^{_STOP}/\\]+(?:/[^{_STOP}\\]*)?"), True),
    # 3. Windows user home paths: [A-Za-z]:[/\\]Users[/\\]<u...> (raw or JSON-escaped \\)
    (
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:(?:\\\\\\\\|\\\\)\?{_SEP})?[A-Za-z]:{_SEP}Users{_SEP}[^{_STOP}/\\]+(?:{_SEP}[^{_STOP}]*)?",
            re.IGNORECASE,
        ),
        False,
    ),
    # 4-6. Host / ADE / installed package internals
    (re.compile(rf"{_SEP}\.t3{_SEP}userdata{_SEP}[^{_STOP}]*"), False),
    (re.compile(rf"{_SEP}antigravity-acp{_SEP}[^{_STOP}]*"), False),
    (re.compile(rf"site-packages{_SEP}xxn_lite_loop{_SEP}[^{_STOP}]*"), False),
    # 7-9. POSIX temp directories: /private/tmp/, /tmp/, /private/var/folders/, /var/folders/
    (re.compile(rf"(?<![A-Za-z0-9._/\-])(?:file://)?/private/tmp/[^{_STOP}\\]*"), True),
    (re.compile(rf"(?<![A-Za-z0-9._/\-])(?:file://)?/tmp/[^{_STOP}\\]*"), True),
    (re.compile(rf"(?<![A-Za-z0-9._/\-])(?:file://)?(?:/private)?/var/folders/[^{_STOP}\\]*"), True),
    # 10. Windows temp directory: AppData\Local\Temp (raw, forward-slash, or JSON-escaped \\)
    (
        re.compile(
            rf"AppData{_SEP}Local{_SEP}Temp(?:{_SEP}[^{_STOP}]*)?",
            re.IGNORECASE,
        ),
        False,
    ),
)

_EXACT_LEGACY_WORK_REL_RE = re.compile(r"^work/[^/]+/[^/]+#\d+/[^/]+$")
_LOCAL_PATH_DICT_KEYS: frozenset[str] = frozenset({"path", "marker_path", "worktree_root", "main_checkout"})


def _web_url_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _WEB_URL_RE.finditer(text)]


def _in_spans(pos: int, spans: Sequence[tuple[int, int]]) -> bool:
    for start, end in spans:
        if start <= pos < end:
            return True
    return False


def _collect_leak_spans(text: str) -> list[tuple[int, int, str]]:
    if not text:
        return []
    url_spans = _web_url_spans(text)
    raw_matches: list[tuple[int, int, str]] = []
    for pat, skip_in_url in _LOCAL_PATH_PATTERNS:
        for m in pat.finditer(text):
            if skip_in_url and _in_spans(m.start(), url_spans):
                continue
            raw_matches.append((m.start(), m.end(), m.group(0)))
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
) -> None:
    """Fail-closed Stage-A preflight guard rejecting any local machine path before remote writes."""
    if isinstance(payloads, str):
        items: list[tuple[str, Any]] = [("payload", payloads)]
    elif isinstance(payloads, Mapping):
        items = [(str(k), v) for k, v in payloads.items()]
    else:
        items = [(str(k), v) for k, v in payloads]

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
            sample = "、".join(repr(x) for x in found[:3])
            extra = f" 等共 {len(found)} 处" if len(found) > 3 else ""
            hits.append(f"{label} 命中 {sample}{extra}")

    if hits:
        prefix = f"外发远端前检测到本机绝对/临时路径泄漏（{context}）" if context else "外发远端前检测到本机绝对/临时路径泄漏"
        raise ValidationError(
            f"{prefix}：{'；'.join(hits)}。请改用仓库相对路径、逻辑来源或脱敏摘要后重试（已拦截，远端零写入）"
        )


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


def is_valid_legacy_brief_workdir(issue_ref: str, record: Mapping[str, Any]) -> bool:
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

    candidates: list[tuple[str | None, Any]]
    if isinstance(workdir, str):
        candidates = [(None, workdir)]
    elif isinstance(workdir, Mapping) and workdir:
        candidates = [(str(k).strip(), v) for k, v in workdir.items()]
    elif isinstance(workdir, list) and workdir:
        candidates = [(None, v) for v in workdir]
    else:
        return False

    for expected_repo, raw_path in candidates:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return False
        ctx = parse_loop_workdir(raw_path, allow_tilde_logical=True)
        if ctx is None or ctx.unit_id is None or ctx.attempt is None:
            return False
        if not _EXACT_LEGACY_WORK_REL_RE.fullmatch(ctx.rel_path):
            return False
        if expected_repo is not None:
            if not expected_repo:
                return False
            if brief_repos is not None:
                if ctx.is_windows:
                    if not any(expected_repo.lower() == r.lower() for r in brief_repos):
                        return False
                elif expected_repo not in brief_repos:
                    return False
            allowed_repos: list[str] | None = [expected_repo]
        else:
            allowed_repos = brief_repos
        if not workdir_matches_attempt(ctx, unit_id, attempt, issue_ref=issue_ref, repos=allowed_repos):
            return False
    return True


def prepare_record_for_leak_check(issue_ref: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of `record` for leak checking, exempting ONLY strictly verified legacy `brief.workdir`."""
    copy = dict(record)
    if copy.get("kind") == "brief" and copy.get("workdir") is not None:
        if is_valid_legacy_brief_workdir(issue_ref, copy):
            copy.pop("workdir", None)
    return copy
