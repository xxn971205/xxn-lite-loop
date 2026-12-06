"""URL/host discovery, HTTP client parsing, and gh/glab CLI evaluation for `loop guard`."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .paths import active_loop_home
from .schema import AUTO_CLOSE_RE

DEFAULT_FORGE_HOSTS = frozenset({"api.github.com", "github.com", "gitlab.com"})
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
_HTTP_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HTTP_CLIENT_EXES = frozenset(
    {"curl", "wget", "http", "https", "invoke-restmethod", "irm", "invoke-webrequest", "iwr"}
)
_SCP_URL_RE = re.compile(r"^(?:[^@/\s]+@)?(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+):([^/\\].*|/.*)$")
_HOST_ONLY_RE = re.compile(r"^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+)(?::\d+)?$")

_GH_WRITE_SUBCMDS = {
    ("issue", "comment"), ("issue", "close"), ("issue", "create"),
    ("issue", "edit"), ("issue", "reopen"), ("issue", "delete"),
    ("issue", "lock"), ("issue", "unlock"), ("issue", "pin"), ("issue", "unpin"),
    ("issue", "transfer"),
    ("pr", "merge"), ("pr", "close"), ("pr", "create"), ("pr", "edit"),
    ("pr", "comment"), ("pr", "review"), ("pr", "reopen"),
    ("pr", "ready"), ("pr", "lock"), ("pr", "unlock"),
    ("pr", "update-branch"), ("pr", "revert"),
    ("release", "create"), ("release", "delete"),
    ("release", "edit"), ("release", "upload"), ("release", "delete-asset"),
    ("label", "create"), ("label", "edit"), ("label", "delete"), ("label", "clone"),
    ("repo", "delete"), ("repo", "edit"), ("repo", "archive"), ("repo", "rename"),
    ("workflow", "run"), ("workflow", "enable"), ("workflow", "disable"),
    ("run", "cancel"), ("run", "rerun"), ("run", "delete"),
}
_GLAB_WRITE_SUBCMDS = {
    ("issue", "note"), ("issue", "close"), ("issue", "create"),
    ("issue", "update"), ("issue", "reopen"), ("issue", "delete"),
    ("issue", "subscribe"), ("issue", "unsubscribe"),
    ("mr", "merge"), ("mr", "close"), ("mr", "create"), ("mr", "note"),
    ("mr", "update"), ("mr", "approve"), ("mr", "reopen"),
    ("mr", "revoke"), ("mr", "todo"), ("mr", "subscribe"), ("mr", "unsubscribe"), ("mr", "rebase"), ("mr", "delete"),
    ("release", "create"), ("release", "delete"), ("release", "upload"),
    ("label", "create"), ("label", "edit"), ("label", "delete"),
}
_GH_FOLLOW_BLOCKED_SUBCMDS = {
    ("pr", "checkout"), ("repo", "clone"),
}
_GLAB_FOLLOW_BLOCKED_SUBCMDS = {
    ("mr", "checkout"), ("repo", "clone"),
}

_CURL_VALUE_OPTS = frozenset({
    "-H", "--header", "-u", "--user", "-A", "--user-agent", "-e", "--referer",
    "-b", "--cookie", "-c", "--cookie-jar", "-o", "--output", "-w", "--write-out",
    "-m", "--max-time", "--connect-timeout", "-x", "--proxy", "-U", "--proxy-user",
    "--resolve", "--cacert", "--cert", "--key", "-K", "--config", "--interface",
    "--retry", "--retry-delay", "--max-redirs", "--oauth2-bearer",
})
_CURL_BODY_OPTS = frozenset({
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
    "--json", "-F", "--form", "--form-string", "-T", "--upload-file",
})
_WGET_VALUE_OPTS = frozenset({
    "-O", "--output-document", "-o", "--output-file", "-a", "--append-output",
    "-P", "--directory-prefix", "--header", "-U", "--user-agent", "--user",
    "--password", "--http-user", "--http-password", "-t", "--tries", "-T", "--timeout",
    "--load-cookies", "--save-cookies", "--ca-certificate",
})
_HTTPIE_VALUE_OPTS = frozenset({
    "-a", "--auth", "-A", "--auth-type", "-o", "--output", "--session",
    "--session-read-only", "--timeout", "--proxy", "--verify", "--cert", "--cert-key",
    "--style", "--format-options", "--pretty", "-p", "--print",
    "--max-redirects", "--max-headers", "--default-scheme",
})
_PS_HTTP_VALUE_OPTS = frozenset({
    "-headers", "-contenttype", "-outfile", "-timeoutsec", "-useragent",
    "-credential", "-websession", "-sessionvariable", "-proxy", "-proxycredential",
    "-certificate", "-token", "-authentication", "-maximumredirection",
})


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.strip().lower().strip("[]") in LOOPBACK_HOSTS


def extract_host_from_url(raw_url: str | None) -> str | None:
    if not raw_url or not isinstance(raw_url, str):
        return None
    text = raw_url.strip().strip('"').strip("'")
    if not text or text.startswith(("/", "./", "../", "~", "$")):
        return None
    if "://" in text:
        try:
            host = urlparse(text).hostname
            return host.lower() if host else None
        except ValueError:
            return None
    if re.match(r"^[A-Za-z]:[\\/]", text):
        return None
    m_scp = _SCP_URL_RE.match(text)
    if m_scp:
        return m_scp.group(1).strip("[]").lower() or None
    m_host = _HOST_ONLY_RE.match(text)
    if m_host:
        return m_host.group(1).strip("[]").lower() or None
    if "/" in text:
        m_head = _HOST_ONLY_RE.match(text.split("/", 1)[0])
        if m_head:
            host = m_head.group(1).strip("[]").lower()
            if "." in host or host in LOOPBACK_HOSTS:
                return host
    return None


def _extract_hosts_from_obj(obj: Any, out: set[str]) -> None:
    if isinstance(obj, str):
        h = extract_host_from_url(obj)
        if h and not is_loopback_host(h):
            out.add(h)
        return
    if isinstance(obj, list):
        for item in obj:
            _extract_hosts_from_obj(item, out)
        return
    if isinstance(obj, dict):
        host_keys = {
            "host", "hosts", "hostname", "forge_host", "forge_hosts",
            "gitlab_host", "github_host", "platform_host",
            "url", "api_url", "base_url", "forge_url", "remote", "remote_url",
        }
        nested_keys = {"forge", "forges", "platform", "platforms", "repos", "repositories"}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in host_keys:
                _extract_hosts_from_obj(v, out)
            elif kl in nested_keys and isinstance(v, (dict, list)):
                _extract_hosts_from_obj(v, out)


def extract_config_forge_hosts(config_path: str | Path | None = None) -> frozenset[str]:
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    env_cfg = os.environ.get("LOOP_CONFIG")
    if env_cfg:
        candidates.append(Path(env_cfg))
    try:
        candidates.append(Path(active_loop_home()) / "config.json")
    except ValueError:
        pass

    hosts: set[str] = set()
    seen: set[str] = set()
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not p.is_file():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            _extract_hosts_from_obj(data, hosts)
    return frozenset(hosts)


def collect_forge_hosts(
    *,
    remote_hosts: Collection[str] | None = None,
    extra_forge_hosts: Collection[str] | None = None,
    config_path: str | Path | None = None,
) -> frozenset[str]:
    hosts: set[str] = set(DEFAULT_FORGE_HOSTS)
    for raw_list in (os.environ.get("XXN_LOOP_FORGE_HOSTS", "").split(","), extra_forge_hosts or ()):
        for item in raw_list:
            h = extract_host_from_url(item) or item.strip().lower()
            if h and not is_loopback_host(h):
                hosts.add(h)
    for h in remote_hosts or ():
        if h and not is_loopback_host(h):
            hosts.add(h.lower())
    hosts.update(extract_config_forge_hosts(config_path))
    return frozenset(h for h in hosts if h and not is_loopback_host(h))


def _is_httpie_body_item(item: str) -> bool:
    """Return True if an HTTPie item sends body data (excludes query `==` and header `:`)."""
    i = 0
    n = len(item)
    while i < n:
        ch = item[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == ";":
            return False
        if ch == ":":
            return i + 1 < n and item[i + 1] == "="
        if ch == "=":
            return not (i + 1 < n and item[i + 1] == "=")
        if ch == "@":
            return i > 0
        i += 1
    return False


def _normalize_httpie_url(raw_url: str, scheme: str) -> str:
    if "://" in raw_url:
        return raw_url
    if raw_url.startswith(":"):
        return f"{scheme}://localhost{raw_url}"
    return f"{scheme}://{raw_url}"


def _finalize_curl_group(
    explicit_method: str | None,
    has_body: bool,
    has_upload: bool,
    has_curl_get: bool,
    urls: list[str],
) -> tuple[str, bool, list[str]]:
    method = explicit_method or ("PUT" if has_upload else ("POST" if (has_body and not has_curl_get) else "GET"))
    is_write = method in _HTTP_WRITE_METHODS or has_upload or (has_body and not has_curl_get and method != "GET")
    return method, is_write, urls


def _parse_curl_requests(args: Sequence[str]) -> list[tuple[str, bool, list[str]]]:
    groups: list[tuple[str, bool, list[str]]] = []
    explicit_method: str | None = None
    has_body = False
    has_upload = False
    has_curl_get = False
    urls: list[str] = []

    def _flush() -> None:
        nonlocal explicit_method, has_body, has_upload, has_curl_get, urls
        if explicit_method is not None or has_body or has_upload or has_curl_get or urls:
            groups.append(_finalize_curl_group(explicit_method, has_body, has_upload, has_curl_get, urls))
        explicit_method = None
        has_body = False
        has_upload = False
        has_curl_get = False
        urls = []

    i, end_opts = 0, False
    while i < len(args):
        tok = args[i]
        if not end_opts and tok == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts and tok in {"--next", "-:"}:
            _flush()
            end_opts = False
            i += 1
            continue
        if not end_opts and tok.startswith("-") and tok != "-":
            if tok in {"-X", "--request"}:
                if i + 1 < len(args):
                    explicit_method = args[i + 1].upper()
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("--request="):
                explicit_method = tok.split("=", 1)[1].upper()
                i += 1
                continue
            if tok.startswith("-X") and len(tok) > 2:
                explicit_method = tok[2:].upper()
                i += 1
                continue
            if tok in {"-G", "--get"}:
                has_curl_get = True
                i += 1
                continue
            if tok == "--url":
                if i + 1 < len(args):
                    urls.append(args[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("--url="):
                urls.append(tok.split("=", 1)[1])
                i += 1
                continue
            if tok in _CURL_BODY_OPTS:
                has_upload = has_upload or tok in {"-T", "--upload-file"}
                has_body = has_body or tok not in {"-T", "--upload-file"}
                i += 2 if i + 1 < len(args) else 1
                continue
            if any(tok.startswith(f"{o}=") for o in _CURL_BODY_OPTS if o.startswith("--")):
                has_upload = has_upload or tok.startswith("--upload-file=")
                has_body = has_body or not tok.startswith("--upload-file=")
                i += 1
                continue
            if not tok.startswith("--") and len(tok) > 2 and tok[:2] in {"-d", "-F", "-T"}:
                has_upload = has_upload or tok.startswith("-T")
                has_body = has_body or not tok.startswith("-T")
                i += 1
                continue
            if tok in _CURL_VALUE_OPTS:
                i += 2 if i + 1 < len(args) else 1
                continue
            if not tok.startswith("--") and len(tok) > 2:
                consumed_next = False
                for ci, ch in enumerate(tok[1:], start=1):
                    rest_ch = tok[ci + 1 :]
                    if ch == ":":
                        _flush()
                        continue
                    if ch == "G":
                        has_curl_get = True
                    elif ch == "X":
                        if rest_ch:
                            explicit_method = rest_ch.upper()
                        elif i + 1 < len(args):
                            explicit_method = args[i + 1].upper()
                            consumed_next = True
                        break
                    elif ch in {"d", "F", "T"}:
                        if ch == "T":
                            has_upload = True
                        else:
                            has_body = True
                        if not rest_ch and i + 1 < len(args):
                            consumed_next = True
                        break
                    elif ch in {"H", "u", "A", "e", "b", "c", "o", "w", "m", "x", "U", "K"}:
                        if not rest_ch and i + 1 < len(args):
                            consumed_next = True
                        break
                i += 2 if consumed_next else 1
                continue
            i += 1
            continue
        urls.append(tok)
        i += 1

    if not groups or explicit_method is not None or has_body or has_upload or has_curl_get or urls:
        groups.append(_finalize_curl_group(explicit_method, has_body, has_upload, has_curl_get, urls))
    return groups


def parse_http_client_requests(exe: str, tokens: Sequence[str]) -> list[tuple[str, bool, list[str]]]:
    """Parse one or more HTTP request groups (splitting curl `--next` / `-:`)."""
    args = list(tokens[1:])
    if exe == "curl":
        return _parse_curl_requests(args)

    explicit_method: str | None = None
    has_body = False
    urls: list[str] = []

    if exe == "wget":
        i, end_opts = 0, False
        while i < len(args):
            tok = args[i]
            if not end_opts and tok == "--":
                end_opts = True
                i += 1
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                if tok == "--method":
                    if i + 1 < len(args):
                        explicit_method = args[i + 1].upper()
                        i += 2
                    else:
                        i += 1
                    continue
                if tok.startswith("--method="):
                    explicit_method = tok.split("=", 1)[1].upper()
                    i += 1
                    continue
                if tok in {"--post-data", "--post-file", "--body-data", "--body-file"}:
                    has_body = True
                    i += 2 if i + 1 < len(args) else 1
                    continue
                if tok.startswith(("--post-data=", "--post-file=", "--body-data=", "--body-file=")):
                    has_body = True
                    i += 1
                    continue
                if tok in _WGET_VALUE_OPTS:
                    i += 2 if i + 1 < len(args) else 1
                    continue
                i += 1
                continue
            urls.append(tok)
            i += 1
        method = explicit_method or ("POST" if has_body else "GET")
        return [(method, method in _HTTP_WRITE_METHODS or (has_body and method not in {"GET", "HEAD", "OPTIONS"}), urls)]

    if exe in {"http", "https"}:
        pos: list[str] = []
        i, end_opts = 0, False
        while i < len(args):
            tok = args[i]
            if not end_opts and tok == "--":
                end_opts = True
                i += 1
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                if tok == "--raw":
                    has_body = True
                    i += 2 if i + 1 < len(args) else 1
                    continue
                if tok.startswith("--raw="):
                    has_body = True
                    i += 1
                    continue
                if tok in _HTTPIE_VALUE_OPTS:
                    i += 2 if i + 1 < len(args) else 1
                    continue
                i += 1
                continue
            pos.append(tok)
            i += 1
        items: list[str] = []
        if pos and pos[0].upper() in _HTTP_METHODS:
            explicit_method = pos[0].upper()
            if len(pos) >= 2:
                urls.append(_normalize_httpie_url(pos[1], exe))
                items = pos[2:]
        elif pos:
            urls.append(_normalize_httpie_url(pos[0], exe))
            items = pos[1:]
        if any(_is_httpie_body_item(item) for item in items):
            has_body = True
        method = explicit_method or ("POST" if has_body else "GET")
        return [(method, method in _HTTP_WRITE_METHODS, urls)]

    # PowerShell Invoke-RestMethod / irm / Invoke-WebRequest / iwr
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("-"):
            m_kv = re.match(r"^(-[A-Za-z]+)[:=](.*)$", tok)
            name, sep, val = (m_kv.group(1).lower(), ":", m_kv.group(2)) if m_kv else (tok.lower(), "", "")
            if name == "-m" or (len(name) >= 2 and "-method".startswith(name)):
                if sep:
                    explicit_method = val.upper()
                    i += 1
                elif i + 1 < len(args):
                    explicit_method = args[i + 1].upper()
                    i += 2
                else:
                    i += 1
                continue
            if name == "-u" or (len(name) >= 2 and "-uri".startswith(name)):
                if sep:
                    urls.append(val)
                    i += 1
                elif i + 1 < len(args):
                    urls.append(args[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if (len(name) >= 4 and ("-body".startswith(name) or "-infile".startswith(name))):
                has_body = True
                i += 1 if sep else (2 if i + 1 < len(args) else 1)
                continue
            if name in _PS_HTTP_VALUE_OPTS:
                i += 1 if sep else (2 if i + 1 < len(args) else 1)
                continue
            i += 1
            continue
        urls.append(tok)
        i += 1
    method = explicit_method or ("POST" if has_body else "GET")
    return [(method, method in _HTTP_WRITE_METHODS or (has_body and method not in {"GET", "HEAD", "OPTIONS"}), urls)]


def parse_http_client_command(exe: str, tokens: Sequence[str]) -> tuple[str, bool, list[str]]:
    """Parse HTTP method, write-intent, and target URLs for curl/wget/httpie/PowerShell cmdlets."""
    requests = parse_http_client_requests(exe, tokens)
    if len(requests) == 1:
        return requests[0]
    all_urls: list[str] = []
    write_method: str | None = None
    for method, is_write, urls in requests:
        all_urls.extend(urls)
        if is_write and write_method is None:
            write_method = method
    if write_method is not None:
        return write_method, True, all_urls
    return requests[0][0], False, all_urls


def is_platform_http_url(url: str, forge_hosts: Collection[str]) -> bool:
    """Return True if `url` targets a known/configured Git hosting platform endpoint."""
    raw = url.strip().strip('"').strip("'")
    if not raw:
        return False
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if is_loopback_host(host):
        return False
    if host and host in forge_hosts:
        return True
    if "/api/v4/" in path or path.rstrip("/") == "/api/v4":
        return True
    return bool(re.search(r"/(?:issues|pulls|merge_requests)(?:/|$)", path))


def evaluate_forge_cli(exe: str, tokens: Sequence[str], *, role: str | None = None) -> tuple[bool, str, str]:
    """Evaluate `gh` / `glab` commands after skipping global flags (-R/--repo/-H/--hostname)."""
    write_subcmds = _GH_WRITE_SUBCMDS if exe == "gh" else _GLAB_WRITE_SUBCMDS
    follow_blocked = _GH_FOLLOW_BLOCKED_SUBCMDS if exe == "gh" else _GLAB_FOLLOW_BLOCKED_SUBCMDS
    pos: list[tuple[int, str]] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok in {"-R", "--repo", "-H", "--hostname"}:
            i += 2 if i + 1 < len(tokens) else 1
            continue
        if tok.startswith(("--repo=", "--hostname=", "-R", "-H")) and tok not in {"-R", "-H"}:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append((i, tok.lower()))
        if len(pos) >= 2:
            break
        i += 1

    if not pos:
        return True, "放行", ""
    sub1_idx, sub1 = pos[0]
    sub2 = pos[1][1] if len(pos) > 1 else ""

    if sub1 == "api":
        api_args = list(tokens[sub1_idx + 1 :])
        explicit_method: str | None = None
        has_input = False
        has_field = False
        j = 0
        while j < len(api_args):
            tok = api_args[j]
            if tok in {"-X", "--method"}:
                if j + 1 < len(api_args):
                    explicit_method = api_args[j + 1].upper()
                    j += 2
                else:
                    j += 1
                continue
            if tok.startswith("--method="):
                explicit_method = tok.split("=", 1)[1].upper()
                j += 1
                continue
            if tok.startswith("-X") and len(tok) > 2:
                explicit_method = tok[2:].upper()
                j += 1
                continue
            if tok in {"--input", "--form"} or tok.startswith(("--input=", "--form=")):
                has_input = True
                j += 2 if tok in {"--input", "--form"} and j + 1 < len(api_args) else 1
                continue
            if tok in {"-f", "-F", "--field", "--raw-field"}:
                has_field = True
                j += 2 if j + 1 < len(api_args) else 1
                continue
            if tok.startswith(("--field=", "--raw-field=")) or (
                not tok.startswith("--") and len(tok) > 2 and tok[:2] in {"-f", "-F"}
            ):
                has_field = True
                j += 1
                continue
            j += 1

        is_write_api = has_input or (
            explicit_method not in {"GET", "HEAD"} if explicit_method is not None else has_field
        )
        if is_write_api:
            if AUTO_CLOSE_RE.search(" ".join(api_args)):
                return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
            return False, f"拦截 {exe} api 写操作", "请改用对应 loop 命令"
        return True, "放行", ""

    if exe == "gh" and (sub1, sub2) == ("issue", "develop"):
        dev_args = list(tokens[pos[1][0] + 1 :])
        dev_val_opts = {
            "-b", "--base", "--branch-repo", "-i", "--issue-repo",
            "-n", "--name", "-R", "--repo", "-H", "--hostname",
        }
        dev_write_opts = {"-c", "--checkout", "-b", "--base", "--branch-repo", "-n", "--name"}
        is_list, has_write_opt, j = False, False, 0
        while j < len(dev_args):
            tok = dev_args[j]
            if tok == "--":
                break
            if tok in dev_val_opts:
                has_write_opt = has_write_opt or tok in dev_write_opts
                j += 2 if j + 1 < len(dev_args) else 1
                continue
            if any(tok.startswith(f"{o}=") for o in dev_val_opts if o.startswith("--")):
                has_write_opt = has_write_opt or tok.split("=", 1)[0] in dev_write_opts
                j += 1
                continue
            if not tok.startswith("--") and len(tok) > 2 and tok[:2] in {"-b", "-i", "-n", "-R", "-H"}:
                has_write_opt = has_write_opt or tok[:2] in dev_write_opts
                j += 1
                continue
            if tok in {"-l", "--list"}:
                is_list = True
            elif tok in {"-c", "--checkout"}:
                has_write_opt = True
            elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
                if "c" in tok[1:]:
                    has_write_opt = True
                if "l" in tok[1:]:
                    is_list = True
            j += 1
        if is_list and not has_write_opt:
            return True, "放行", ""
        if AUTO_CLOSE_RE.search(" ".join(tokens[1:])):
            return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
        return (
            False,
            "拦截 gh 写平台命令（gh issue develop）",
            "Git 平台写入只允许走 loop 命令（仅只读查询允许 gh issue develop --list/-l）",
        )

    if (sub1, sub2) in write_subcmds:
        if AUTO_CLOSE_RE.search(" ".join(tokens[1:])):
            return False, "拦截自动关单关键词（Closes/Fixes/Resolves #n）", "请改用 Loop: <仓>#<号>"
        return False, f"拦截 {exe} 写平台命令（{exe} {sub1} {sub2}）", "Git 平台写入只允许走 loop 命令"
    if role == "跟进" and (sub1, sub2) in follow_blocked:
        return (
            False,
            f"跟进会话禁止执行改写本地工作区的 {exe} 命令（{exe} {sub1} {sub2}）",
            "跟进会话只允许只读排查，禁止检出分支或克隆仓库",
        )
    return True, "放行", ""
