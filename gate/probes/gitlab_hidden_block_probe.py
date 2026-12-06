"""Read-only-by-default GitLab hidden comment block (`<!-- loop:v1 ... -->`) probe.

Pure Python standard library implementation, cross-platform (macOS / Windows).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Sequence

DEFAULT_HOST = "gitlab.com"
DEFAULT_TIMEOUT_SECONDS = 15.0

LOOP_BLOCK_RE = re.compile(r"<!--\s*loop:v1\b(?P<after>.*?)-->", re.DOTALL)
ESCAPED_LOOP_BLOCK_RE = re.compile(
    r"(?:&lt;|&#0*60;|&#x0*3c;|\\u003c)!--\s*loop:v1\b",
    re.IGNORECASE,
)
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # GitLab prefixed tokens (PAT, deploy, runner, OAuth, CI/CD, feed, etc.)
    (re.compile(r"\bgl(?:pat|dt|rt|oas|cbt|ft|oa|soat)-[A-Za-z0-9._-]{6,}\b"), "[REDACTED]"),
    # Generic Bearer / Private-Token / Job-Token headers
    (
        re.compile(r"(?i)(\b(?:authorization\s*:\s*bearer\s+|private-token\s*:\s*|job-token\s*:\s*))([^\s'\",;]+)"),
        r"\1[REDACTED]",
    ),
    # Key=value or key: value token assignments (including JSON-quoted keys)
    (
        re.compile(
            r"(?i)(\b(?:gitlab_token|glab_token|access_token|refresh_token|oauth_token|private_token|token)['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}{]+)"
        ),
        r"\1[REDACTED]",
    ),
    # Credentials embedded in URLs: https://user:secret@host
    (re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1[REDACTED]\3"),
)


@dataclass(frozen=True)
class HiddenBlockParseResult:
    """Result of extracting and validating a `<!-- loop:v1 ... -->` comment block."""

    ok: bool
    error_code: str | None
    error: str | None
    payload: dict[str, Any] | None
    block_style: str | None
    raw_block: str | None
    visible_body: str
    html_comment_escaped: bool
    html_comment_stripped: bool


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def redact_tokens(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact GitLab tokens, auth headers, URL secrets, and env token values from text."""
    if not text:
        return ""
    masked = text
    secret_candidates: list[str] = [s for s in extra_secrets if s]
    for env_key in ("GITLAB_TOKEN", "GLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "GL_TOKEN"):
        val = os.environ.get(env_key, "")
        if val:
            secret_candidates.append(val)
    for secret in sorted(set(secret_candidates), key=len, reverse=True):
        masked = masked.replace(secret, "[REDACTED]")
    for pattern, repl in _TOKEN_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def build_hidden_block(payload: dict[str, Any], *, multiline: bool = True) -> str:
    """Serialize a dict payload into a `<!-- loop:v1 ... -->` HTML comment block."""
    if not isinstance(payload, dict):
        raise ValueError("payload 必须是 JSON 对象（dict）")
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Escape raw '-->' in JSON strings so HTML comment parsers never close early.
    payload_json = payload_json.replace("-->", r"--\u003e")
    if multiline:
        return f"<!-- loop:v1\n{payload_json}\n-->"
    return f"<!-- loop:v1 {payload_json} -->"


def build_probe_comment(
    visible_body: str,
    payload: dict[str, Any],
    *,
    multiline: bool = True,
) -> str:
    """Combine visible multi-line Markdown text and a hidden `<!-- loop:v1 ... -->` block."""
    if not isinstance(visible_body, str):
        raise ValueError("visible_body 必须是字符串")
    hidden_block = build_hidden_block(payload, multiline=multiline)
    cleaned_visible = visible_body.replace("\r\n", "\n").strip()
    if not cleaned_visible:
        return hidden_block
    return f"{cleaned_visible}\n\n{hidden_block}"


def parse_hidden_block(comment_body: str) -> HiddenBlockParseResult:
    """Parse and validate a single `<!-- loop:v1 ... -->` block from a comment body."""
    if not isinstance(comment_body, str):
        return HiddenBlockParseResult(
            ok=False,
            error_code="invalid_input",
            error="comment_body 必须是字符串",
            payload=None,
            block_style=None,
            raw_block=None,
            visible_body="",
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    normalized = comment_body.replace("\r\n", "\n")
    matches = list(LOOP_BLOCK_RE.finditer(normalized))

    if len(matches) == 0:
        escaped = bool(ESCAPED_LOOP_BLOCK_RE.search(normalized))
        stripped = not escaped
        return HiddenBlockParseResult(
            ok=False,
            error_code="no_hidden_block",
            error="未找到 <!-- loop:v1 ... --> 隐藏数据块",
            payload=None,
            block_style=None,
            raw_block=None,
            visible_body=normalized.strip(),
            html_comment_escaped=escaped,
            html_comment_stripped=stripped,
        )

    if len(matches) > 1:
        return HiddenBlockParseResult(
            ok=False,
            error_code="multiple_blocks",
            error=f"检测到 {len(matches)} 个 <!-- loop:v1 ... --> 数据块，存在多块冲突",
            payload=None,
            block_style=None,
            raw_block=None,
            visible_body=normalized.strip(),
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    match = matches[0]
    raw_block = match.group(0)
    after = match.group("after")
    visible_body = (normalized[: match.start()] + normalized[match.end() :]).strip()
    block_style = "multi_line" if "\n" in raw_block else "single_line"

    if not after or not after[0].isspace():
        return HiddenBlockParseResult(
            ok=False,
            error_code="invalid_format",
            error="loop:v1 标记后缺少空白分隔符",
            payload=None,
            block_style=block_style,
            raw_block=raw_block,
            visible_body=visible_body,
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    raw_json = after.strip()
    if not raw_json:
        return HiddenBlockParseResult(
            ok=False,
            error_code="invalid_json",
            error="loop:v1 隐藏数据块内容为空",
            payload=None,
            block_style=block_style,
            raw_block=raw_block,
            visible_body=visible_body,
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    if block_style == "single_line" and (not raw_json.startswith("{") or not raw_json.endswith("}")):
        # Still try json.loads so non-object JSON reports invalid_payload_type if valid JSON,
        # or invalid_json if malformed.
        pass

    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return HiddenBlockParseResult(
            ok=False,
            error_code="invalid_json",
            error=f"loop:v1 JSON 解析失败: {exc}",
            payload=None,
            block_style=block_style,
            raw_block=raw_block,
            visible_body=visible_body,
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    if not isinstance(parsed, dict):
        return HiddenBlockParseResult(
            ok=False,
            error_code="invalid_payload_type",
            error="loop:v1 载荷顶层必须是 JSON 对象",
            payload=None,
            block_style=block_style,
            raw_block=raw_block,
            visible_body=visible_body,
            html_comment_escaped=False,
            html_comment_stripped=False,
        )

    return HiddenBlockParseResult(
        ok=True,
        error_code=None,
        error=None,
        payload=parsed,
        block_style=block_style,
        raw_block=raw_block,
        visible_body=visible_body,
        html_comment_escaped=False,
        html_comment_stripped=False,
    )


def _diff_values(expected: Any, actual: Any, path: str = "$") -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    if type(expected) is not type(actual):
        diffs.append({"path": path, "status": "type_mismatch", "expected": expected, "actual": actual})
        return diffs
    if isinstance(expected, dict):
        expected_keys = set(expected.keys())
        actual_keys = set(actual.keys())
        for key in sorted(expected_keys - actual_keys):
            diffs.append({"path": f"{path}.{key}", "status": "missing", "expected": expected[key], "actual": None})
        for key in sorted(actual_keys - expected_keys):
            diffs.append({"path": f"{path}.{key}", "status": "extra", "expected": None, "actual": actual[key]})
        for key in sorted(expected_keys & actual_keys):
            diffs.extend(_diff_values(expected[key], actual[key], f"{path}.{key}"))
        return diffs
    if isinstance(expected, list):
        if len(expected) != len(actual):
            diffs.append(
                {
                    "path": path,
                    "status": "length_mismatch",
                    "expected": len(expected),
                    "actual": len(actual),
                }
            )
        for idx, (exp_item, act_item) in enumerate(zip(expected, actual)):
            diffs.extend(_diff_values(exp_item, act_item, f"{path}[{idx}]"))
        return diffs
    if expected != actual:
        diffs.append({"path": path, "status": "value_mismatch", "expected": expected, "actual": actual})
    return diffs


def _extract_cjk_leaves(value: Any) -> list[str]:
    leaves: list[str] = []
    if isinstance(value, str):
        if CJK_CHAR_RE.search(value):
            leaves.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            leaves.extend(_extract_cjk_leaves(k))
            leaves.extend(_extract_cjk_leaves(v))
    elif isinstance(value, list):
        for item in value:
            leaves.extend(_extract_cjk_leaves(item))
    return leaves


def _extract_multiline_leaves(value: Any) -> list[str]:
    leaves: list[str] = []
    if isinstance(value, str):
        if "\n" in value:
            leaves.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            leaves.extend(_extract_multiline_leaves(v))
    elif isinstance(value, list):
        for item in value:
            leaves.extend(_extract_multiline_leaves(item))
    return leaves


def compare_roundtrip(
    sent_comment: str,
    sent_payload: dict[str, Any],
    received_body: str,
) -> dict[str, Any]:
    """Compare sent comment/payload with read-back GitLab note body field-by-field."""
    sent_parsed = parse_hidden_block(sent_comment)
    recv_parsed = parse_hidden_block(received_body)

    sent_norm = sent_comment.replace("\r\n", "\n")
    recv_norm = received_body.replace("\r\n", "\n") if isinstance(received_body, str) else ""

    html_comment_escaped = recv_parsed.html_comment_escaped
    if not html_comment_escaped and isinstance(received_body, str):
        # Detect cases where comment markers or quotes inside block were HTML-escaped.
        if "&lt;!--" in received_body or "&#60;!--" in received_body:
            html_comment_escaped = True
        elif recv_parsed.error_code == "invalid_json" and recv_parsed.raw_block and "&quot;" in recv_parsed.raw_block:
            html_comment_escaped = True

    html_comment_stripped = recv_parsed.html_comment_stripped and not html_comment_escaped
    html_comment_preserved = (
        recv_parsed.ok
        and not html_comment_escaped
        and not html_comment_stripped
        and recv_parsed.block_style == sent_parsed.block_style
    )

    field_diffs: list[dict[str, Any]] = []
    if recv_parsed.payload is not None:
        field_diffs = _diff_values(sent_payload, recv_parsed.payload)
    payload_roundtrip_match = recv_parsed.ok and len(field_diffs) == 0

    visible_body_match = recv_parsed.visible_body == sent_parsed.visible_body

    # Check Chinese preservation in both visible body and payload.
    sent_cjk_strings = _extract_cjk_leaves(sent_payload)
    recv_cjk_strings = _extract_cjk_leaves(recv_parsed.payload) if recv_parsed.payload is not None else []
    payload_cjk_ok = all(s in recv_cjk_strings for s in sent_cjk_strings) if sent_cjk_strings else True
    visible_cjk_lines = [line for line in sent_parsed.visible_body.splitlines() if CJK_CHAR_RE.search(line)]
    visible_cjk_ok = all(line in recv_parsed.visible_body for line in visible_cjk_lines)
    chinese_preserved = bool(payload_cjk_ok and visible_cjk_ok)

    # Check newline preservation in visible body, hidden block style, and multiline JSON string fields.
    sent_multiline_payload = _extract_multiline_leaves(sent_payload)
    recv_multiline_payload = _extract_multiline_leaves(recv_parsed.payload) if recv_parsed.payload is not None else []
    payload_newlines_ok = (
        all(s in recv_multiline_payload for s in sent_multiline_payload) if sent_multiline_payload else True
    )
    visible_newlines_ok = recv_parsed.visible_body.splitlines() == sent_parsed.visible_body.splitlines()
    block_style_ok = recv_parsed.block_style == sent_parsed.block_style
    newlines_preserved = bool(payload_newlines_ok and visible_newlines_ok and block_style_ok)

    ok = bool(
        html_comment_preserved
        and not html_comment_escaped
        and not html_comment_stripped
        and payload_roundtrip_match
        and visible_body_match
        and chinese_preserved
        and newlines_preserved
    )

    return {
        "ok": ok,
        "verdict": "PASS" if ok else "FAIL",
        "html_comment_preserved": html_comment_preserved,
        "html_comment_escaped": html_comment_escaped,
        "html_comment_stripped": html_comment_stripped,
        "payload_roundtrip_match": payload_roundtrip_match,
        "visible_body_match": visible_body_match,
        "chinese_preserved": chinese_preserved,
        "newlines_preserved": newlines_preserved,
        "exact_body_match": received_body == sent_comment,
        "normalized_body_match": recv_norm == sent_norm,
        "expected_block_style": sent_parsed.block_style,
        "actual_block_style": recv_parsed.block_style,
        "parse_error_code": recv_parsed.error_code,
        "parse_error": redact_tokens(recv_parsed.error or "") or None,
        "field_diffs": field_diffs,
    }


def build_default_probe_payload(nonce: str | None = None) -> dict[str, Any]:
    """Create a representative loop:v1 payload with Chinese, nested JSON, escapes, and newlines."""
    probe_id = nonce or uuid.uuid4().hex[:12]
    now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "v": 1,
        "kind": "probe",
        "key": f"probe:gitlab-hidden-block:{probe_id}",
        "by": "巡检",
        "stage": "环境验证",
        "attempt": 1,
        "at": now_iso,
        "nested": {
            "title": "GitLab 隐藏数据块往返实测",
            "items": [
                {"name": "中文条目", "ok": True},
                {"name": "special_chars", "value": 'quote="双" \'single\' backslash=\\ amp=& lt=< gt=> comment_end=-->'},
            ],
            "multiline_note": "第一行：状态同步\n第二行：换行与缩进\t保留测试",
        },
    }


def _resolve_glab_executable() -> str:
    return shutil.which("glab") or "glab"


def _run_glab(
    args: Sequence[str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    cmd = [_resolve_glab_executable(), *args]
    env = os.environ.copy()
    env.setdefault("NO_COLOR", "1")
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "timed_out": False,
            "not_found": False,
            "stdout": redact_tokens(proc.stdout or ""),
            "stderr": redact_tokens(proc.stderr or ""),
        }
    except subprocess.TimeoutExpired as exc:
        stdout_raw = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr_raw = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "ok": False,
            "returncode": 124,
            "timed_out": True,
            "not_found": False,
            "stdout": redact_tokens(stdout_raw),
            "stderr": redact_tokens(stderr_raw) or f"command timed out after {timeout}s",
        }
    except FileNotFoundError:
        return {
            "ok": False,
            "returncode": 127,
            "timed_out": False,
            "not_found": True,
            "stdout": "",
            "stderr": "glab executable not found on PATH",
        }


def check_glab_auth(
    *,
    host: str = DEFAULT_HOST,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Read-only check of `glab --version` and `glab auth status --hostname <host>`."""
    clean_host = host.strip()
    if not clean_host:
        return {
            "mode": "check-auth",
            "read_only": True,
            "ok": False,
            "error": "--host 不能为空",
        }

    version_res = _run_glab(["--version"], timeout=timeout)
    auth_res = _run_glab(["auth", "status", "--hostname", clean_host], timeout=timeout)

    version_line = ""
    for line in version_res["stdout"].splitlines():
        if line.strip():
            version_line = line.strip()
            break

    overall_ok = bool(version_res["ok"] and auth_res["ok"])
    return {
        "mode": "check-auth",
        "read_only": True,
        "host": clean_host,
        "ok": overall_ok,
        "glab_version": version_line or None,
        "version_check": version_res,
        "auth_check": auth_res,
    }


def _validate_write_probe_args(
    *,
    host: str | None,
    project: str | None,
    issue: int | None,
    allow_write_probe: bool,
) -> list[str]:
    errors: list[str] = []
    if not allow_write_probe:
        errors.append("缺少 --allow-write-probe：写入模式默认禁用，必须显式授权才允许发评论")
    if not host or not host.strip():
        errors.append("缺少 --host：写入模式禁止使用默认或猜测 host，必须显式指定")
    if not project or not project.strip() or "/" not in project.strip("/"):
        errors.append("缺少或非法的 --project：必须显式指定 <owner/repo>")
    if issue is None or issue <= 0:
        errors.append("缺少或非法的 --issue：必须显式指定正整数 issue IID")
    return errors


def run_write_probe(
    *,
    host: str | None,
    project: str | None,
    issue: int | None,
    allow_write_probe: bool,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    multiline: bool = True,
) -> dict[str, Any]:
    """Execute explicit write-then-read-back probe on an authorized GitLab issue."""
    guard_errors = _validate_write_probe_args(
        host=host,
        project=project,
        issue=issue,
        allow_write_probe=allow_write_probe,
    )
    if guard_errors:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "REJECTED",
            "errors": guard_errors,
        }

    assert host is not None and project is not None and issue is not None
    clean_host = host.strip()
    clean_project = project.strip().strip("/")
    encoded_project = urllib.parse.quote(clean_project, safe="")

    payload = build_default_probe_payload()
    visible_body = (
        "## GitLab 隐藏数据块往返实测\n\n"
        "第一段：验证中文 UTF-8、嵌套 JSON 与特殊字符（\"引号\"、`代码`、\\反斜杠\\）。\n"
        "第二段：验证多行正文与 `loop:v1` 隐藏注释块在写入与回读后是否无损保留。"
    )
    sent_comment = build_probe_comment(visible_body, payload, multiline=multiline)
    request_json = json.dumps({"body": sent_comment}, ensure_ascii=False)

    post_endpoint = f"projects/{encoded_project}/issues/{issue}/notes"
    post_res = _run_glab(
        [
            "api",
            "--hostname",
            clean_host,
            "-X",
            "POST",
            "-H",
            "Content-Type: application/json",
            post_endpoint,
            "--input",
            "-",
        ],
        timeout=timeout,
        stdin_text=request_json,
    )
    if not post_res["ok"]:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "create_note",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "error": post_res["stderr"] or f"glab api POST exited with {post_res['returncode']}",
            "post_result": post_res,
        }

    try:
        created_note = json.loads(post_res["stdout"])
    except json.JSONDecodeError as exc:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "parse_create_response",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "error": f"创建 note 返回非法 JSON: {exc}",
        }

    note_id = created_note.get("id") if isinstance(created_note, dict) else None
    if note_id is None:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "parse_create_response",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "error": "创建 note 响应缺少 id 字段",
        }

    get_endpoint = f"projects/{encoded_project}/issues/{issue}/notes/{note_id}"
    get_res = _run_glab(
        ["api", "--hostname", clean_host, "-X", "GET", get_endpoint],
        timeout=timeout,
    )
    if not get_res["ok"]:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "read_note",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "note_id": note_id,
            "error": get_res["stderr"] or f"glab api GET exited with {get_res['returncode']}",
            "get_result": get_res,
        }

    try:
        fetched_note = json.loads(get_res["stdout"])
    except json.JSONDecodeError as exc:
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "parse_read_response",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "note_id": note_id,
            "error": f"回读 note 返回非法 JSON: {exc}",
        }

    if not isinstance(fetched_note, dict) or not isinstance(fetched_note.get("body"), str):
        return {
            "mode": "write-probe",
            "ok": False,
            "verdict": "FAIL",
            "stage": "parse_read_response",
            "host": clean_host,
            "project": clean_project,
            "issue": issue,
            "note_id": note_id,
            "error": "回读 note 响应缺少字符串 body 字段",
        }

    comparison = compare_roundtrip(sent_comment, payload, fetched_note["body"])
    return {
        "mode": "write-probe",
        "ok": comparison["ok"],
        "verdict": comparison["verdict"],
        "host": clean_host,
        "project": clean_project,
        "issue": issue,
        "note_id": note_id,
        "comparison": comparison,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitlab_hidden_block_probe",
        description="Safe read-only-by-default probe for GitLab <!-- loop:v1 ... --> comment round-trip.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--check-auth",
        action="store_true",
        help="Read-only mode (default): run `glab --version` and `glab auth status --hostname <host>`.",
    )
    mode_group.add_argument(
        "--write-probe",
        action="store_true",
        help="Write-and-read-back mode: requires --host, --project, --issue, and --allow-write-probe.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help=f"GitLab hostname (defaults to {DEFAULT_HOST} in --check-auth; required explicitly in --write-probe).",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="GitLab project path <owner/repo> (required for --write-probe).",
    )
    parser.add_argument(
        "--issue",
        type=int,
        default=None,
        help="GitLab issue IID integer (required for --write-probe).",
    )
    parser.add_argument(
        "--allow-write-probe",
        action="store_true",
        help="Explicit safeguard flag required to allow posting a test note in --write-probe mode.",
    )
    parser.add_argument(
        "--single-line",
        action="store_true",
        help="Use single-line `<!-- loop:v1 {...} -->` format instead of multiline block in --write-probe.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Subprocess timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        print(json.dumps({"ok": False, "error": "--timeout 必须大于 0"}, ensure_ascii=False, indent=2))
        return 2

    if args.write_probe:
        result = run_write_probe(
            host=args.host,
            project=args.project,
            issue=args.issue,
            allow_write_probe=args.allow_write_probe,
            timeout=args.timeout,
            multiline=not args.single_line,
        )
        print(redact_tokens(json.dumps(result, ensure_ascii=False, indent=2)))
        if result.get("verdict") == "REJECTED":
            return 2
        return 0 if result.get("ok") else 1

    # Default mode: read-only --check-auth
    target_host = args.host if args.host is not None else DEFAULT_HOST
    result = check_glab_auth(host=target_host, timeout=args.timeout)
    print(redact_tokens(json.dumps(result, ensure_ascii=False, indent=2)))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
