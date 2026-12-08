"""5.6 Follow-session (`跟进`) domain module:
- `follow` record validation (`priority`, `msg_id`, `group`, `cursor`)
- `(issue, group)`-isolated deterministic keys (`新承诺` by `msg_id`/sig8, `摘要` by opaque tail cursor)
- Disposable local poll-watermark cache (`<loop_home>/state/follow-poll-cache.json`) for pure-chatter pages
- High-priority commitment tracking & explicit `refs` closure (`follow(停)` NEVER closes pending high-priority items)
- Outbound reply format & scenario fallback pre-check (`loop follow check-reply`)
- Read-only `loop follow` CLI handler (`cursor`, `check-reply`)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .design_validate import ValidationError
from .file_locks import atomic_write_json, resolve_compat_fallback_dir
from .follow_send import (
    FOLLOW_PRECHECK_CACHE_FILENAME,
    FOLLOW_SEND_LOG_FILENAME,
    GROUP_ALIASES_FILENAME,
    cmd_follow_send,
    handle_follow_check_reply,
    resolve_group_chat_id,
)
from .follow_state import _canonical_issue_key, _now_utc_iso
from .paths import (
    active_loop_home,
    classify_loop_workdir,
    is_windows_style_path,
)

__all__ = [
    "FOLLOW_POLL_CACHE_FILENAME",
    "FOLLOW_PRECHECK_CACHE_FILENAME",
    "FOLLOW_SEND_LOG_FILENAME",
    "GROUP_ALIASES_FILENAME",
    "SCENARIO_FALLBACK_PHRASES",
    "check_follow_reply",
    "cmd_follow",
    "cmd_follow_send",
    "compute_follow_cursor_state",
    "deterministic_follow_key",
    "find_voided_follow_commitment_dedup",
    "format_high_priority_bell_text",
    "load_follow_poll_cache",
    "resolve_follow_brief_context",
    "resolve_group_chat_id",
    "save_follow_poll_cursor",
    "validate_follow_record",
]

FOLLOW_POLL_CACHE_FILENAME = "follow-poll-cache.json"
VALID_FOLLOW_PRIORITIES: frozenset[str] = frozenset({"normal", "high"})
VALID_REPLY_SCENARIOS: frozenset[str] = frozenset({"normal", "need-confirm", "defect-triage"})

SCENARIO_FALLBACK_PHRASES: Mapping[str, str] = {
    "need-confirm": "收到，这件事需要负责人确认，确认后在群里回复。",
    "defect-triage": "已初步定位原因，待负责人确认处理方式后回复。",
}

_SAFE_MSG_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_DATE_AND_MERIDIEM_RE = re.compile(
    r"(?:(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?\s*(?:上午|下午)|(?:上午|下午)\s*(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?)"
)
_FENCED_BLOCK_RE = re.compile(r"(^|\n)([`~]{3,})([^\n]*)\n(.*?)\n\2(?=\n|$)", re.DOTALL)
_SOURCE_CODE_LANGS: frozenset[str] = frozenset({
    "python", "py", "java", "javascript", "js", "typescript", "ts", "tsx", "jsx",
    "go", "golang", "rust", "rs", "c", "cpp", "cxx", "cc", "h", "hpp", "csharp", "cs",
    "php", "ruby", "rb", "kotlin", "kt", "swift", "scala", "sql",
    "bash", "sh", "shell", "zsh", "powershell", "ps1", "bat", "cmd",
})
_CODE_DEF_LINE_RE = re.compile(
    r"^\s*(?:def\s+\w+\s*\(|async\s+def\s+\w+\s*\(|class\s+\w+[\s(:]|function\s+\w+\s*\(|func\s+\w+\s*\(|"
    r"(?:public|private|protected)\s+(?:static\s+)?(?:class|interface|enum|void|int|long|double|boolean|String|final)\s+\w+)"
)
_SIGNATURE_TOKEN_RE = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[()[\]]|#|//""")
_UNFENCED_CODE_LINE_RE = re.compile(
    r"^\s*(?:def\s+\w+\s*\(|async\s+def\s+\w+\s*\(|class\s+\w+[\s(:]|function\s+\w+\s*\(|"
    r"(?:const|let|var)\s+\w+\s*=|(?:public|private|protected)\s+(?:static\s+)?(?:class|interface|enum|void|int|long|double|boolean|String|final)\b|"
    r"import\s+[A-Za-z0-9_.*]+|from\s+[A-Za-z0-9_.]+\s+import\s+|package\s+[A-Za-z0-9_.]+|"
    r"func\s+\w+\s*\(|return\b(?:\s+\S|$)|(?:if|elif|for|while)\s+[^:\n]+:\s*$|(?:else|try|finally):\s*$|"
    r"except\b[^:\n]*:\s*$|(?:if|for|while|switch)\s*\([^)]+\)\s*\{|"
    r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*=\s*(?:\[|\{|\w+\s*\())|"
    r"^\s{2,}[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*(?:=\s*\S|\([^)]*\)\s*;?$)"
)
_INTERNAL_PROTOCOL_RE = re.compile(
    r"(?:<!--\s*loop:v1\b|"
    r"\bloop:v1\b|"
    r"loop:(?:需求承接|需求规划|阶段交付|环境验证|上线准备|采集分析复盘|等您|卡住|已停|待复盘|已结束)|"
    r"\b(?:brief|receipt|review|problem|ruling|ask|confirm|follow|patrol|bell|merge|stopped|void|close|intake):[^\s，。；、）】]+|"
    r"\b(?:plan|design):v\d+\b|"
    r"(?<![A-Za-z0-9_/-])loopwork/[^\s，。；、）】]+|"
    r"(?<![A-Za-z0-9_/-])loop/[^\s，。；、）】]+|"
    r"\b3\.修-B\d+\b|"
    r"\b3\.\d+#\d+\b|"
    r"(?:阶段|小阶段)\s*[1-6](?:\.\d+)?|"
    r"修复批次\s*B\d+|"
    r"\battempt\s*#?\d+\b|"
    r"\bloop\s+(?:record|next|status|brief|receipt|ruling|patrol|follow|merge|stop|close|void|sync|guard)\b)",
    re.IGNORECASE,
)
_LOOP_V1_BLOCK_RE = re.compile(r"<!--\s*loop:v1\b(.*?)-->", re.DOTALL)

_MAX_SHORT_FENCE_NONEMPTY_LINES = 6
_MAX_SHORT_FENCE_CHARS = 400
_FALLBACK_EDGE_CHARS = " \t\r\n：:，,。.;；-—|"


def _sig(text: str, length: int) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:length]


def _normalize_scalar_token(val: Any, field_name: str) -> str | None:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValidationError(f"{field_name} 必须为非空字符串或整数，不能为布尔值")
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            raise ValidationError(f"{field_name} 必须为非空字符串")
        return cleaned
    raise ValidationError(f"{field_name} 必须为非空字符串或整数，收到 {type(val).__name__}")


def _normalize_scalar_loose(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        cleaned = val.strip()
        return cleaned or None
    return None


def _extract_summary_cursor(rec: Mapping[str, Any]) -> str | None:
    cur = _normalize_scalar_loose(rec.get("cursor"))
    if cur is not None:
        return cur
    fkey = str(rec.get("key") or "")
    if fkey.startswith("follow:摘要:"):
        tail = fkey[len("follow:摘要:") :]
        if tail and ":" not in tail and not tail.isdigit():
            return tail
    return None


# ---------------------------------------------------------------------------
# Record validation & deterministic key generation
# ---------------------------------------------------------------------------

def validate_follow_record(record: Mapping[str, Any]) -> None:
    """Validate 5.6 follow-specific fields (`group`, `priority`, `msg_id`, `cursor`, `items`)."""
    group = record.get("group")
    if not isinstance(group, str) or not group.strip():
        raise ValidationError("follow.group 必须为非空字符串")

    action = record.get("action")
    priority = record.get("priority")
    if priority is not None:
        if not isinstance(priority, str) or priority not in VALID_FOLLOW_PRIORITIES:
            raise ValidationError(
                f"follow.priority={priority!r} 非法，允许值：{sorted(VALID_FOLLOW_PRIORITIES)}"
            )
        if action != "新承诺":
            raise ValidationError(f"follow.priority 仅允许用于 action='新承诺'，收到 action={action!r}")

    _normalize_scalar_token(record.get("msg_id"), "follow.msg_id")
    norm_cursor = _normalize_scalar_token(record.get("cursor"), "follow.cursor")
    if norm_cursor is not None and action in {"开始", "停"}:
        raise ValidationError(
            f"follow.cursor 不支持用于 action={action!r}（仅 action='摘要' 推进群水位；"
            "纯闲聊翻页请改用 `loop follow cursor --save-poll-cursor`）"
        )

    items = record.get("items")
    if items is not None:
        if not isinstance(items, list) or not all(isinstance(it, str) for it in items):
            raise ValidationError("follow.items 必须为字符串列表")

    commitment = record.get("commitment")
    if commitment is not None and not isinstance(commitment, str):
        raise ValidationError("follow.commitment 必须为字符串")


def deterministic_follow_key(rec: Mapping[str, Any], folded: Any) -> str:
    """Generate `(issue, group)`-isolated deterministic key for `kind == 'follow'`.

    - `新承诺`: `follow:新承诺:{group_sig8}:{msg_id_or_sig8}` (independent per message on same page)
    - `摘要`: reuses existing matching `(group, cursor)` key (including legacy `follow:摘要:{cursor}`)
      for idempotent replay without cursor rewind; otherwise `follow:摘要:{group_sig8}:{cursor_sig12}`.
    - `开始` / `停` (or `摘要` without cursor): sequential `follow:{action}:{n}` (backward compatible)
    """
    action = str(rec.get("action") or "").strip()
    group = str(rec.get("group") or "").strip()
    group_sig8 = _sig(group, 8)

    if action == "新承诺":
        mid = _normalize_scalar_loose(rec.get("msg_id"))
        if mid is not None:
            existing_follows = getattr(folded, "follows", None)
            if existing_follows is None:
                existing_follows = [r for r in getattr(folded, "records", ()) if r.get("kind") == "follow"]
            for prev in existing_follows:
                if prev.get("action") != "新承诺":
                    continue
                if str(prev.get("group") or "").strip() != group:
                    continue
                if _normalize_scalar_loose(prev.get("msg_id")) == mid and isinstance(prev.get("key"), str) and prev["key"]:
                    return prev["key"]
            token = mid if _SAFE_MSG_ID_RE.match(mid) else _sig(mid, 8)
        else:
            payload = json.dumps(
                {
                    "commitment": rec.get("commitment") or "",
                    "items": rec.get("items") or [],
                    "cursor": _normalize_scalar_loose(rec.get("cursor")) or "",
                    "priority": rec.get("priority") or "",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            token = _sig(payload, 8)
        return f"follow:新承诺:{group_sig8}:{token}"

    if action == "摘要":
        cur_str = _normalize_scalar_loose(rec.get("cursor"))
        if cur_str is not None:
            existing_follows = getattr(folded, "follows", None)
            if existing_follows is None:
                existing_follows = [r for r in getattr(folded, "records", ()) if r.get("kind") == "follow"]
            for prev in existing_follows:
                if prev.get("action") != "摘要":
                    continue
                if str(prev.get("group") or "").strip() != group:
                    continue
                if _extract_summary_cursor(prev) == cur_str and isinstance(prev.get("key"), str) and prev["key"]:
                    return prev["key"]
            return f"follow:摘要:{group_sig8}:{_sig(cur_str, 12)}"

    existing = sum(1 for r in getattr(folded, "records", ()) if r.get("kind") == "follow")
    return f"follow:{action}:{existing + 1}"


def find_voided_follow_commitment_dedup(
    issue: Mapping[str, Any],
    owner: str,
    voided_comment_ids: Any,
    rec: Mapping[str, Any],
) -> dict[str, Any] | None:
    """If an automatic replay targets a `follow(新承诺)` key (or `(group, msg_id)`) whose prior valid
    `v=1` comment was voided, return an idempotent skip payload (`status='已作废'`) so re-polling
    the same page never resurrects it (including across historical key-hash upgrades)."""
    if rec.get("kind") != "follow" or rec.get("action") != "新承诺":
        return None
    target_key = rec.get("key")
    target_group = str(rec.get("group") or "").strip()
    target_msg_id = _normalize_scalar_loose(rec.get("msg_id"))
    if not isinstance(target_key, str) or not target_key or not voided_comment_ids:
        return None
    for comment in reversed(issue.get("comments", ()) or ()):
        if comment.get("author") != owner:
            continue
        cid = comment.get("id")
        if cid not in voided_comment_ids:
            continue
        m = _LOOP_V1_BLOCK_RE.search(str(comment.get("body") or ""))
        if not m:
            continue
        try:
            parsed = json.loads(m.group(1).strip())
        except ValueError:
            continue
        if (
            not isinstance(parsed, dict)
            or parsed.get("v") != 1
            or parsed.get("kind") != "follow"
            or parsed.get("action") != "新承诺"
            or not isinstance(parsed.get("key"), str)
            or not parsed.get("key")
        ):
            continue
        same_key = parsed.get("key") == target_key
        same_group_msg = (
            target_msg_id is not None
            and str(parsed.get("group") or "").strip() == target_group
            and _normalize_scalar_loose(parsed.get("msg_id")) == target_msg_id
        )
        if same_key or same_group_msg:
            return {
                "url": str(comment.get("url") or ""),
                "key": str(parsed["key"]),
                "status": "已作废",
                "dedup": True,
                "record": parsed,
                "comment_id": cid,
            }
    return None


# ---------------------------------------------------------------------------
# Disposable local poll-watermark cache (`<loop_home>/state/follow-poll-cache.json`)
# ---------------------------------------------------------------------------

def _poll_cache_path(*, loop_home: str | Path | None = None, fallback_dir: Path | None = None) -> Path | None:
    if loop_home is not None:
        raw = str(loop_home)
        if not raw:
            return None
        if os.name != "nt" and is_windows_style_path(raw):
            if fallback_dir is None:
                return None
            root = Path(fallback_dir)
        else:
            root = Path(raw)
    else:
        try:
            home = active_loop_home()
        except ValueError:
            return None
        if os.name != "nt" and is_windows_style_path(home):
            if fallback_dir is not None:
                root = Path(fallback_dir)
            else:
                tag = hashlib.sha256(home.lower().encode("utf-8")).hexdigest()[:12]
                root = Path(tempfile.gettempdir()) / f"xxn-loop-win-sim-{tag}"
        else:
            root = Path(home)
    return root / "state" / FOLLOW_POLL_CACHE_FILENAME


def load_follow_poll_cache(
    *,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Read disposable local poll cache (pure read-only; returns `{}` if missing or corrupt)."""
    path = _poll_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    return _read_follow_poll_cache(path) if path is not None else {}


def _read_follow_poll_cache(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for ikey, gmap in entries.items():
        if not isinstance(ikey, str) or not isinstance(gmap, dict):
            continue
        clean_g: dict[str, dict[str, Any]] = {}
        for gname, entry in gmap.items():
            if isinstance(gname, str) and isinstance(entry, dict) and isinstance(entry.get("cursor"), str) and entry["cursor"].strip():
                clean_g[gname] = dict(entry)
        if clean_g:
            out[ikey] = clean_g
    return out


def save_follow_poll_cursor(
    issue_ref: str,
    group: str,
    cursor: str,
    *,
    lock_fn: Callable[[Path], AbstractContextManager[Path]],
    base_git_cursor: str | None = None,
    expected_effective_cursor: str | None = None,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> Path:
    """Save a pure-chatter watermark under the cache lock, comparing the effective cursor if supplied."""
    grp = group.strip()
    cur = cursor.strip()
    if not grp:
        raise ValidationError("更新本地拉取水位缓存需要明确群名（--group 或已有跟进群记录）")
    if not cur:
        raise ValidationError("本地拉取水位游标不能为空")

    path = _poll_cache_path(loop_home=loop_home, fallback_dir=fallback_dir)
    if path is None:
        raise ValidationError("无法解析本地 Loop 存储目录以写入 follow-poll-cache.json")

    ikey = _canonical_issue_key(issue_ref)
    with lock_fn(path.parent / ".follow-poll-cache.lock"):
        entries = _read_follow_poll_cache(path)
        issue_bucket = entries.setdefault(ikey, {})
        if expected_effective_cursor is not None:
            effective_cursor, _ = _effective_cursor(base_git_cursor, issue_bucket.get(grp))
            actual = effective_cursor or ""
            expected = expected_effective_cursor.strip()
            if expected != actual:
                if effective_cursor is None:
                    raise ValidationError(
                        f"群 {grp!r} 当前尚无已生效游标（null，预期 {expected!r}），拒绝写入过期本地拉取水位缓存"
                    )
                raise ValidationError(
                    f"群 {grp!r} 的生效游标已推进为 {actual!r}（预期 {expected!r}），拒绝写入过期本地拉取水位缓存"
                )

        issue_bucket[grp] = {
            "cursor": cur,
            "base_git_cursor": base_git_cursor,
            "updated_at": _now_utc_iso(),
        }
        payload = {"v": 1, "entries": entries}
        atomic_write_json(
            path,
            payload,
            prefix=".follow-poll-cache-",
            trailing_newline=True,
            newline="\n",
        )
    return path


# ---------------------------------------------------------------------------
# Cursor state, high-priority commitment closure & brief header injection
# ---------------------------------------------------------------------------

def _normalize_ref_key_for_issue(raw_ref: str, issue_ref: str) -> str:
    ref = raw_ref.strip()
    if not ref:
        return ""
    canon_issue = _canonical_issue_key(issue_ref)
    if ":" in ref:
        head, tail = ref.split(":", 1)
        if "#" in head and _canonical_issue_key(head) == canon_issue:
            return tail.strip()
    return ref


def _resolve_active_group(folded: Any, explicit_group: str | None = None) -> str | None:
    if explicit_group is not None and explicit_group.strip():
        return explicit_group.strip()
    follows = list(getattr(folded, "follows", ()) or ())
    for rec in reversed(follows):
        if rec.get("action") in {"开始", "停"} and isinstance(rec.get("group"), str) and rec["group"].strip():
            return rec["group"].strip()
    plan = getattr(folded, "plan", None)
    if isinstance(plan, Mapping):
        fg = plan.get("follow_group")
        if isinstance(fg, str) and fg.strip():
            return fg.strip()
    for rec in reversed(follows):
        if isinstance(rec.get("group"), str) and rec["group"].strip():
            return rec["group"].strip()
    return None


def _effective_cursor(git_cursor: str | None, cache_entry: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    local_cursor: str | None = None
    if isinstance(cache_entry, Mapping):
        raw_cur = cache_entry.get("cursor")
        if isinstance(raw_cur, str) and raw_cur.strip():
            local_cursor = raw_cur.strip()
    if local_cursor is None:
        return git_cursor, None
    base_git = cache_entry.get("base_git_cursor") if isinstance(cache_entry, Mapping) else None
    if base_git == git_cursor:
        return local_cursor, local_cursor
    # Git moved ahead of (or diverged from) cached chatter base -> Git wins
    return git_cursor, local_cursor


def format_high_priority_bell_text(
    issue_title: str,
    issue_ref: str,
    commitments: Sequence[Mapping[str, Any]],
) -> str | None:
    """Build partner bell text for pending high-priority commitments (never sends to real Feishu)."""
    if not commitments:
        return None
    if len(commitments) == 1:
        item = commitments[0]
        grp = item.get("group") or "关联群"
        summary = (item.get("commitment") or "").strip() or item.get("key") or "高优新承诺"
        url_part = f"（{item['url']}）" if item.get("url") else ""
        return f"【高优群跟进提醒】{issue_title}（{issue_ref}）· 群「{grp}」有待负责人拍板的高优新承诺：{summary}{url_part}，请确认并落入正式路线/设计/确认（refs 引用 {item['key']}）。"
    keys = "、".join(str(c.get("key", "")) for c in commitments)
    return (
        f"【高优群跟进提醒】{issue_title}（{issue_ref}）共有 {len(commitments)} 条待负责人拍板的高优新承诺"
        f"（{keys}），请逐条确认并落入正式路线/设计/确认。"
    )


def compute_follow_cursor_state(
    folded: Any,
    *,
    group: str | None = None,
    loop_home: str | Path | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute `(issue, group)` cursor state and open high-priority commitments from a folded issue."""
    issue = getattr(folded, "issue", {}) or {}
    issue_ref = str(getattr(folded, "ref", "") or issue.get("ref") or f"{issue.get('repo', '')}#{issue.get('number', '')}")
    issue_title = str(issue.get("title") or "")
    follows: list[dict[str, Any]] = list(getattr(folded, "follows", ()) or ())
    records: list[dict[str, Any]] = list(getattr(folded, "records", ()) or ())

    resolved_group = _resolve_active_group(folded, explicit_group=group)
    cache_all = load_follow_poll_cache(loop_home=loop_home, fallback_dir=fallback_dir)
    issue_cache = cache_all.get(_canonical_issue_key(issue_ref), {})

    # Collect per-group Git cursors strictly from `action == "摘要"` (single `新承诺` NEVER advances tail cursor)
    group_names: list[str] = []
    seen_groups: set[str] = set()

    def _register_group(gname: str | None) -> None:
        if gname and gname.strip() and gname.strip() not in seen_groups:
            seen_groups.add(gname.strip())
            group_names.append(gname.strip())

    _register_group(resolved_group)
    for rec in follows:
        _register_group(rec.get("group") if isinstance(rec.get("group"), str) else None)
    for gname in sorted(issue_cache):
        _register_group(gname)

    git_cursor_by_group: dict[str, str | None] = {g: None for g in group_names}
    summary_count_by_group: dict[str, int] = {g: 0 for g in group_names}
    commitment_count_by_group: dict[str, int] = {g: 0 for g in group_names}

    for rec in follows:
        g = str(rec.get("group") or "").strip()
        if not g:
            continue
        act = rec.get("action")
        if act == "摘要":
            summary_count_by_group[g] = summary_count_by_group.get(g, 0) + 1
            cur = _extract_summary_cursor(rec)
            if cur is not None:
                git_cursor_by_group[g] = cur
        elif act == "新承诺":
            commitment_count_by_group[g] = commitment_count_by_group.get(g, 0) + 1

    groups_info: dict[str, dict[str, Any]] = {}
    for g in group_names:
        g_git = git_cursor_by_group.get(g)
        g_eff, g_local = _effective_cursor(g_git, issue_cache.get(g))
        groups_info[g] = {
            "git_cursor": g_git,
            "local_poll_cursor": g_local,
            "effective_cursor": g_eff,
            "summary_count": summary_count_by_group.get(g, 0),
            "commitment_count": commitment_count_by_group.get(g, 0),
        }

    # High-priority commitment closure:
    # - `follow(停)` NEVER closes unaddressed high-priority commitments!
    # - Closed ONLY by: active `close` record, OR active effective `plan`/`design`/`confirm`
    #   explicitly referencing the follow key in `refs`, OR original comment voided (already excluded by fold).
    ineffective_plan_keys = {
        str(pl.get("key"))
        for pl, _ in (getattr(folded, "ineffective_plans", ()) or ())
        if isinstance(pl, Mapping) and pl.get("key")
    }
    closed_by_ref: dict[str, str] = {}
    for rec in records:
        rkind = rec.get("kind")
        if rkind not in {"plan", "design", "confirm"}:
            continue
        if rkind == "plan" and str(rec.get("key") or "") in ineffective_plan_keys:
            continue
        for raw_rk in rec.get("refs") or ():
            if not isinstance(raw_rk, str):
                continue
            norm_rk = _normalize_ref_key_for_issue(raw_rk, issue_ref)
            if norm_rk and norm_rk not in closed_by_ref:
                closed_by_ref[norm_rk] = str(rec.get("key") or "")

    issue_closed = getattr(folded, "close", None) is not None
    explicit_group_filter = group.strip() if isinstance(group, str) and group.strip() else None

    comment_body_by_key: Mapping[str, str] = getattr(folded, "comment_body_by_key", {}) or {}
    comment_id_by_key: Mapping[str, int] = getattr(folded, "comment_id_by_key", {}) or {}
    comment_url_by_key: Mapping[str, str] = getattr(folded, "comment_url_by_key", {}) or {}

    pending_hp: list[dict[str, Any]] = []
    closed_hp: list[dict[str, Any]] = []
    for rec in follows:
        if rec.get("action") != "新承诺" or rec.get("priority") != "high":
            continue
        rec_group = str(rec.get("group") or "").strip()
        if explicit_group_filter is not None and rec_group != explicit_group_filter:
            continue
        fkey = str(rec.get("key") or "")
        if issue_closed:
            closed_hp.append({"key": fkey, "group": rec_group, "closed_by": str(folded.close.get("key") or "close")})
            continue
        if fkey in closed_by_ref:
            closed_hp.append({"key": fkey, "group": rec_group, "closed_by": closed_by_ref[fkey]})
            continue
        commitment_text = str(rec.get("commitment") or "").strip() or str(comment_body_by_key.get(fkey) or "").strip()
        item: dict[str, Any] = {
            "key": fkey,
            "fq_key": f"{issue_ref}:{fkey}",
            "group": rec_group,
            "msg_id": _normalize_scalar_loose(rec.get("msg_id")),
            "cursor": _normalize_scalar_loose(rec.get("cursor")),
            "priority": "high",
            "commitment": commitment_text,
            "comment_id": comment_id_by_key.get(fkey),
            "url": comment_url_by_key.get(fkey, ""),
            "at": rec.get("at", ""),
        }
        item["bell_text"] = format_high_priority_bell_text(issue_title, issue_ref, [item])
        pending_hp.append(item)

    latest_toggle = folded.latest_follow_toggle() if hasattr(folded, "latest_follow_toggle") else None
    follow_active = bool(latest_toggle and latest_toggle.get("action") == "开始" and not issue_closed)

    selected_info = groups_info.get(resolved_group or "", {})
    return {
        "issue": issue_ref,
        "title": issue_title,
        "group": resolved_group,
        "active": follow_active,
        "git_cursor": selected_info.get("git_cursor"),
        "local_poll_cursor": selected_info.get("local_poll_cursor"),
        "effective_cursor": selected_info.get("effective_cursor"),
        "groups": groups_info,
        "pending_high_priority_commitments": pending_hp,
        "closed_high_priority_commitments": closed_hp,
        "high_priority_bell_text": format_high_priority_bell_text(issue_title, issue_ref, pending_hp),
    }


def resolve_follow_brief_context(
    folded: Any,
    *,
    loop_home: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Return `(group, effective_cursor)` for injection into a follow-session brief header."""
    eff_home = loop_home
    if eff_home is None:
        try:
            eff_home = active_loop_home()
        except ValueError:
            eff_home = None
    state = compute_follow_cursor_state(folded, loop_home=eff_home)
    return state.get("group"), state.get("effective_cursor")


# ---------------------------------------------------------------------------
# Outbound reply format & scenario fallback pre-check (`loop follow check-reply`)
# ---------------------------------------------------------------------------

def _definition_body_start(lines: Sequence[str], start: int) -> int | None:
    """Find the first line after a definition, skipping any open signature brackets."""
    keyword = lines[start].lstrip().split(maxsplit=1)[0]
    comment = "#" if keyword in {"def", "async", "class"} else "//"
    closers: list[str] = []
    for idx in range(start, len(lines)):
        line = lines[idx]
        for match in _SIGNATURE_TOKEN_RE.finditer(line):
            token = match.group()
            if token == comment:
                line = line[:match.start()]
                break
            if token in {"(", "["}:
                closers.append(")" if token == "(" else "]")
            elif token in {")", "]"} and (not closers or closers.pop() != token):
                return None
        if not closers:
            return idx + 1 if idx == start or line.rstrip().endswith((":", "{")) else None
    return None


def _check_large_source_code(reply_text: str) -> list[str]:
    errors: list[str] = []
    fenced_spans: list[tuple[int, int]] = []
    for m in _FENCED_BLOCK_RE.finditer(reply_text):
        fenced_spans.append((m.start(), m.end()))
        lang = m.group(3).strip().split()[0].lower() if m.group(3).strip() else ""
        body = m.group(4)
        non_empty_lines = [ln for ln in body.splitlines() if ln.strip()]
        if lang in _SOURCE_CODE_LANGS:
            errors.append(f"禁止在对外群回复中贴源码代码块（语言标记 `{lang}`），请改用业务大白话描述")
            continue
        if len(non_empty_lines) > _MAX_SHORT_FENCE_NONEMPTY_LINES or len(body.strip()) > _MAX_SHORT_FENCE_CHARS:
            errors.append(
                f"代码块过长（{len(non_empty_lines)} 行 / {len(body.strip())} 字），仅允许短围栏包单号或简短日志"
            )
            continue
        code_hits = sum(1 for ln in non_empty_lines if _UNFENCED_CODE_LINE_RE.search(ln))
        if code_hits >= 2:
            errors.append("围栏代码块包含源码片段，请改用业务大白话或仅保留单号/简短日志")

    # Check unfenced multi-line source dumps outside fenced blocks
    if fenced_spans:
        parts: list[str] = []
        pos = 0
        for s, e in fenced_spans:
            parts.append(reply_text[pos:s])
            pos = e
        parts.append(reply_text[pos:])
        outside_text = "\n".join(parts)
    else:
        outside_text = reply_text

    outside_lines = outside_text.splitlines()
    unfenced_hits = sum(1 for ln in outside_lines if _UNFENCED_CODE_LINE_RE.search(ln))
    has_unfenced_def_block = False
    for idx, ln in enumerate(outside_lines):
        if not _CODE_DEF_LINE_RE.search(ln):
            continue
        body_start = _definition_body_start(outside_lines, idx)
        if body_start is None:
            continue
        header_indent = len(ln) - len(ln.lstrip(" \t"))
        body_lines = 0
        for follow_idx in range(body_start, len(outside_lines)):
            follow_ln = outside_lines[follow_idx]
            stripped = follow_ln.strip()
            if not stripped:
                continue
            indent = len(follow_ln) - len(follow_ln.lstrip(" \t"))
            if indent <= header_indent and stripped not in {"}", "]", ")", ");", "};"}:
                break
            body_lines += 1
            if body_lines >= 2:
                has_unfenced_def_block = True
                break
        if has_unfenced_def_block:
            break
    if unfenced_hits >= 3 or has_unfenced_def_block:
        errors.append("正文包含大段未围栏源码，请改用业务大白话")
    if not errors:
        for ln in outside_text.splitlines():
            stripped = ln.strip()
            if stripped.startswith(("```", "~~~")):
                tag = stripped.lstrip("`~").strip().split()[0].lower() if stripped.lstrip("`~").strip() else ""
                if tag in _SOURCE_CODE_LANGS:
                    errors.append(f"禁止在对外群回复中贴源码代码块（语言标记 `{tag}`），请改用业务大白话描述")
                    break
    return errors


def check_follow_reply(
    reply_text: str,
    *,
    issue_title: str,
    issue_ref: str = "",
    scenario: str = "normal",
) -> dict[str, Any]:
    """Validate an outbound group reply against 5.6 business-prose rules and scenario fallbacks."""
    if scenario not in VALID_REPLY_SCENARIOS:
        raise ValidationError(f"非法的回复场景 scenario={scenario!r}，允许值：{sorted(VALID_REPLY_SCENARIOS)}")

    text = (reply_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    errors: list[str] = []
    expected_prefix = f"【{issue_title.strip()}】"

    has_prefix = bool(issue_title.strip()) and text.startswith(expected_prefix)
    if not has_prefix:
        errors.append(f"回复开头必须带需求名称前缀 {expected_prefix}")

    has_date_meridiem = bool(_DATE_AND_MERIDIEM_RE.search(text))
    if not has_date_meridiem:
        errors.append("回复必须写清日期和上下午（例如：12月7日上午 或 2026-12-07 下午）")

    code_errors = _check_large_source_code(text)
    errors.extend(code_errors)

    jargon_matches = sorted({m.group(0) for m in _INTERNAL_PROTOCOL_RE.finditer(text)})
    if jargon_matches:
        errors.append(f"回复禁止泄露内部阶段号、分支名或协议键名：{', '.join(jargon_matches)}")

    required_phrase = SCENARIO_FALLBACK_PHRASES.get(scenario)
    has_scenario_fallback = True
    if required_phrase is not None:
        if required_phrase not in text:
            has_scenario_fallback = False
            errors.append(f"场景 {scenario!r} 必须包含规定兜底话术：「{required_phrase}」")
        else:
            body = text[len(expected_prefix) :] if has_prefix else text
            body = _DATE_AND_MERIDIEM_RE.sub("", body, count=1).lstrip(_FALLBACK_EDGE_CHARS)
            if not (body.startswith(required_phrase) and body[len(required_phrase) :].strip(_FALLBACK_EDGE_CHARS) == ""):
                has_scenario_fallback = False
                errors.append(
                    f"场景 {scenario!r} 禁止在兜底话术前后夹带额外内容或未确认承诺，"
                    f"剥离前缀与日期上下午后正文必须严格等于：「{required_phrase}」"
                )

    return {
        "ok": not errors,
        "issue": issue_ref,
        "title": issue_title,
        "scenario": scenario,
        "errors": errors,
        "checks": {
            "title_prefix": has_prefix,
            "date_meridiem": has_date_meridiem,
            "no_large_source_code": not code_errors,
            "no_internal_jargon": not jargon_matches,
            "scenario_fallback": has_scenario_fallback,
        },
    }


# ---------------------------------------------------------------------------
# CLI entrypoint (`loop follow cursor` / `loop follow check-reply`)
# ---------------------------------------------------------------------------

def _resolve_fallback_dir_for_cmd(write_log: Any, forge: Any) -> Path | None:
    return resolve_compat_fallback_dir(forge=forge, write_log=write_log)


def cmd_follow(
    args: argparse.Namespace,
    forge: Any,
    config: Mapping[str, Any],
    *,
    file_lock_fn: Callable[[Path], AbstractContextManager[Path]],
    write_log: Any | None = None,
    fold_issue_fn: Callable[..., Any] | None = None,
    transport_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> int:
    """5.6 `loop follow` CLI handler (`cursor`, `check-reply`, `send`)."""
    action = getattr(args, "follow_action", None)
    issue_ref = str(getattr(args, "issue", "") or "").strip()
    if not issue_ref:
        raise ValidationError("必须指定 --issue <仓#号>")

    forge.refresh()
    issue = forge.get_issue(issue_ref)
    canonical_ref = str(issue.get("ref") or issue_ref)

    if action == "check-reply":
        return handle_follow_check_reply(
            args,
            forge,
            config,
            issue=issue,
            canonical_ref=canonical_ref,
            file_lock_fn=file_lock_fn,
            check_reply_fn=check_follow_reply,
            write_log=write_log,
            fold_issue_fn=fold_issue_fn,
        )

    if action == "send":
        return cmd_follow_send(
            args,
            forge,
            config,
            issue=issue,
            canonical_ref=canonical_ref,
            file_lock_fn=file_lock_fn,
            fold_issue_fn=fold_issue_fn,
            check_reply_fn=check_follow_reply,
            write_log=write_log,
            transport_fn=transport_fn,
        )

    if action == "cursor":
        if fold_issue_fn is None:
            raise ValidationError("内部调用缺少 fold_issue_fn")
        owner = str(config["owner"])
        folded = fold_issue_fn(issue, owner, write_log=write_log, forge=forge)
        fb_dir = _resolve_fallback_dir_for_cmd(write_log, forge)
        explicit_group = getattr(args, "group", None)
        state = compute_follow_cursor_state(folded, group=explicit_group, fallback_dir=fb_dir)

        save_cursor = getattr(args, "save_poll_cursor", None)
        poll_cache_updated = False
        if save_cursor is not None:
            if not isinstance(explicit_group, str) or not explicit_group.strip():
                raise ValidationError("更新本地拉取水位缓存必须显式传入 --group <群名>，禁止隐式切换目标群")
            target_group = explicit_group.strip()
            expected_cursor = getattr(args, "expected_cursor", None)
            if expected_cursor is None:
                expected_cursor = getattr(args, "expected_git_cursor", None)
            if expected_cursor is None:
                raise ValidationError(
                    "更新本地拉取水位缓存必须显式传入 --expected-cursor <拉取时的effective_cursor或空串>，防止过期拉取回退游标"
                )
            cls = classify_loop_workdir(os.getcwd())
            if cls.state == "in_loop_home_invalid_role":
                raise ValidationError("当前目录位于 Loop 根目录内但非合法角色目录，禁止写入 follow-poll-cache.json（I5）")
            if cls.state == "valid_role" and cls.context is not None:
                if cls.context.role not in {"跟进", "搭档"}:
                    raise ValidationError(
                        f"{cls.context.role}会话禁止执行 loop follow cursor --save-poll-cursor（仅跟进或搭档允许更新拉取水位缓存）"
                    )
                if cls.context.role == "跟进":
                    if cls.context.issue_ref and _canonical_issue_key(cls.context.issue_ref) != _canonical_issue_key(canonical_ref):
                        raise ValidationError(
                            f"跟进会话工作目录所属需求为 {cls.context.issue_ref!r}，禁止更新 {canonical_ref!r} 的拉取水位缓存（I5）"
                        )
                    by_key = getattr(folded, "by_key", {}) or {}
                    own_brief_key = f"brief:跟进#{cls.context.attempt}"
                    if own_brief_key not in by_key:
                        raise ValidationError(f"在 {canonical_ref} 中未找到当前跟进简报 {own_brief_key}，禁止更新拉取水位缓存（I5）")
                    if f"stopped:{own_brief_key}" in by_key:
                        raise ValidationError(f"简报 {own_brief_key} 已记 stopped，禁止更新本地拉取水位缓存（I4/I5）")
                    if not state.get("active"):
                        raise ValidationError("当前需求群跟进已停止，禁止写入新的本地拉取水位缓存")
                    active_group = _resolve_active_group(folded)
                    if active_group != target_group:
                        raise ValidationError(
                            f"当前活跃跟进群为 {active_group!r}，禁止由旧群 {target_group!r} 会话写入本地拉取水位缓存"
                        )
            grp_state = state["groups"].get(target_group) or {}
            save_follow_poll_cursor(
                canonical_ref,
                target_group,
                save_cursor,
                lock_fn=file_lock_fn,
                base_git_cursor=grp_state.get("git_cursor"),
                expected_effective_cursor=expected_cursor,
                fallback_dir=fb_dir,
            )
            state = compute_follow_cursor_state(folded, group=explicit_group, fallback_dir=fb_dir)
            poll_cache_updated = True
        state["poll_cache_updated"] = poll_cache_updated

        if getattr(args, "json", False):
            print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            print(
                f"{canonical_ref} | 群={state['group'] or '无'} | 活跃={state['active']} | "
                f"git_cursor={state['git_cursor'] or '无'} | effective_cursor={state['effective_cursor'] or '无'} | "
                f"待拍板高优承诺={len(state['pending_high_priority_commitments'])}"
            )
            if state["high_priority_bell_text"]:
                print(state["high_priority_bell_text"])
        return 0

    raise ValidationError(f"未知的 loop follow 子命令：{action!r}")
