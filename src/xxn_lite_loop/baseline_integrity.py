"""Immutable baseline start anchors and issue-level Check #2 (baseline_commits) reconciliation."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import ParseResult, urlparse

from .baseline_probe import _clean_sha, _is_full_sha40
from .engine import FoldedIssue, default_baseline_branch, is_merge_unit
from .file_locks import atomic_write_json
from .forge import ForgeError, extract_pr_repo, now_iso
from .pr_ownership import resolve_unit_target_repo
from .schema import parse_comment_record
from .write_log import canonicalize_issue_ref, file_lock, resolve_loop_storage_dir

__all__ = [
    "BASELINE_ANCHORS_FILENAME",
    "BASELINE_ANCHOR_REF_PREFIX",
    "BaselineAnchorStore",
    "collect_issue_anchors",
    "collect_known_merged_prs_by_repo",
    "evaluate_issue_baseline_integrity",
    "extract_trusted_remote_anchors",
]

BASELINE_ANCHORS_FILENAME = "baseline-anchors.json"
BASELINE_ANCHOR_REF_PREFIX = "baseline-anchor:"
_TRUSTED_ANCHOR_RECORD_KINDS = frozenset({"intake", "plan", "brief"})
_URL_RE = re.compile(
    r"""https?://(?:\[[a-f0-9:.]+\]|[^\s<>()\[\]{}"'“”‘’`，。；：！？、（）【】《》〈〉「」『』,;])+""",
    re.IGNORECASE,
)
_FORGE_LINK_PATH_RE = re.compile(
    r"^/([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+?)(?:/-)?/"
    r"(?:(pull|merge_requests)/([0-9]+)|commit/([0-9a-fA-F]{7,64}))(?=/|$)"
)
_DEFAULT_URL_PORTS = {"http": 80, "https": 443}
_PR_REF_IN_TEXT_RE = re.compile(r"\b([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+(?:#|!)\d+)\b")
_BARE_PR_NUM_RE = re.compile(r"^(?:(?:PR|MR)\s*)?(#|!)?(\d+)$", re.IGNORECASE)
_LABELED_SHA_RE = re.compile(r"(?i)\b(?:commit|sha|head)\s*[:=]\s*([0-9a-f]{7,64})\b")
_FULL_SHA_RE = re.compile(r"\b([0-9a-fA-F]{40})\b")


def _extract_anchor_from_ref(ref_str: Any) -> tuple[str, str] | None:
    """Parse `baseline-anchor:<repo>:<sha>` recorded in Git record `refs` for cross-machine recovery."""
    if not isinstance(ref_str, str) or not ref_str.startswith(BASELINE_ANCHOR_REF_PREFIX):
        return None
    rest = ref_str[len(BASELINE_ANCHOR_REF_PREFIX) :]
    if ":" not in rest:
        return None
    repo_part, sha_part = rest.rsplit(":", 1)
    repo_clean, sha_clean = repo_part.strip(), _clean_sha(sha_part)
    if not repo_clean or not sha_clean:
        return None
    return repo_clean, sha_clean


class BaselineAnchorStore:
    """Locked immutable anchor registry mapping `(issue_ref, repo, baseline_branch) -> anchor_sha`."""

    def __init__(self, *, fallback_dir: Path | None = None, path: Path | None = None) -> None:
        self._fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        base = resolve_loop_storage_dir(fallback_dir=self._fallback_dir)
        return base / "state" / BASELINE_ANCHORS_FILENAME

    @property
    def lock_path(self) -> Path:
        p = self.path
        return p.parent / f".{p.name}.lock"

    def load_all(self) -> dict[str, dict[str, dict[str, Any]]]:
        p = self.path
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        anchors = raw.get("anchors")
        if not isinstance(anchors, dict):
            return {}
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for iref, repo_map in anchors.items():
            if not isinstance(iref, str) or not isinstance(repo_map, dict):
                continue
            canon_ref = canonicalize_issue_ref(iref)
            cleaned_repos = {
                rname: dict(entry)
                for rname, entry in repo_map.items()
                if isinstance(rname, str) and isinstance(entry, dict)
            }
            if cleaned_repos:
                out[canon_ref] = cleaned_repos
        return out

    def get_anchor(self, issue_ref: str, repo: str, *, baseline_branch: str | None = None) -> str | None:
        canon = canonicalize_issue_ref(issue_ref)
        entry = (self.load_all().get(canon) or {}).get(repo)
        if not isinstance(entry, dict):
            return None
        if baseline_branch and entry.get("baseline_branch") and entry.get("baseline_branch") != baseline_branch:
            return None
        sha = _clean_sha(entry.get("anchor_sha"))
        return sha or None

    def record_anchor_immutable(
        self,
        issue_ref: str,
        repo: str,
        baseline_branch: str,
        anchor_sha: str,
    ) -> tuple[str, bool]:
        """Record an immutable baseline anchor SHA once per `(issue_ref, repo)` under exclusive file lock.

        Returns `(effective_anchor_sha, newly_recorded)`. If an anchor already exists for the
        same `(issue_ref, repo, baseline_branch)` with a different SHA, raises ValueError.
        """
        clean_sha = _clean_sha(anchor_sha)
        if not clean_sha:
            raise ValueError("anchor_sha must be non-empty")
        canon = canonicalize_issue_ref(issue_ref)
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock_path):
            all_anchors = self.load_all()
            repo_map = dict(all_anchors.get(canon) or {})
            existing = repo_map.get(repo)
            if isinstance(existing, dict) and _clean_sha(existing.get("anchor_sha")):
                existing_sha = _clean_sha(existing.get("anchor_sha"))
                existing_branch = str(existing.get("baseline_branch") or "")
                if existing_branch == baseline_branch and existing_sha != clean_sha:
                    raise ValueError(
                        f"基线不可变锚点冲突（{canon} {repo} {baseline_branch}）：已有 {existing_sha}，拒绝覆写为 {clean_sha}"
                    )
                return existing_sha, False

            repo_map[repo] = {
                "baseline_branch": baseline_branch,
                "anchor_sha": clean_sha,
                "recorded_at": now_iso(),
            }
            all_anchors[canon] = repo_map
            payload = {"v": 1, "anchors": all_anchors}
            atomic_write_json(p, payload, prefix=".baseline-anchors.")
            return clean_sha, True


def extract_trusted_remote_anchors(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
) -> dict[str, str]:
    """Extract immutable anchors ONLY from trusted controller records (`intake`/`plan`/`brief`) and owner `ledger`.

    Stage-authored records (e.g. `receipt`, `review`, `ruling`, `problem`, `design`, `follow`, `patrol`) are
    strictly ignored so untrusted stage sessions can never dictate or poison anchor recovery.
    """
    anchors: dict[str, str] = {}
    for rec in folded.records:
        if rec.get("kind") not in _TRUSTED_ANCHOR_RECORD_KINDS:
            continue
        for ref_item in rec.get("refs") or []:
            parsed_anchor = _extract_anchor_from_ref(ref_item)
            if parsed_anchor is not None and parsed_anchor[0] not in anchors:
                anchors[parsed_anchor[0]] = parsed_anchor[1]
        meta_anchors = rec.get("baseline_anchors")
        if isinstance(meta_anchors, Mapping):
            for rk, rv in meta_anchors.items():
                if isinstance(rk, str) and rk not in anchors and (sha := _clean_sha(rv)):
                    anchors[rk] = sha

    ledger_cid = getattr(folded, "ledger_comment_id", None)
    if ledger_cid is not None:
        for comment in issue.get("comments") or []:
            if not isinstance(comment, Mapping) or comment.get("id") != ledger_cid:
                continue
            parsed = parse_comment_record(dict(comment))
            if isinstance(parsed, Mapping) and parsed.get("kind") == "ledger":
                for ref_item in parsed.get("refs") or []:
                    parsed_anchor = _extract_anchor_from_ref(ref_item)
                    if parsed_anchor is not None and parsed_anchor[0] not in anchors:
                        anchors[parsed_anchor[0]] = parsed_anchor[1]
            break
    return anchors


def _resolve_issue_baseline_branch(issue: Mapping[str, Any]) -> str:
    explicit = issue.get("baseline_branch")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return default_baseline_branch(dict(issue))


def collect_issue_anchors(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    anchor_store: BaselineAnchorStore | None = None,
    fallback_dir: Path | None = None,
) -> dict[str, str]:
    """Resolve immutable anchors per repo combining local store, issue metadata, and trusted remote records."""
    store = anchor_store or BaselineAnchorStore(fallback_dir=fallback_dir)
    baseline_branch = _resolve_issue_baseline_branch(issue)
    anchors: dict[str, str] = {}

    # 1. Local locked immutable anchor store (highest priority on the machine that recorded it)
    canon_ref = canonicalize_issue_ref(folded.ref)
    local_map = store.load_all().get(canon_ref) or {}
    for rname, entry in local_map.items():
        if not isinstance(rname, str) or not isinstance(entry, Mapping):
            continue
        if baseline_branch and entry.get("baseline_branch") and entry.get("baseline_branch") != baseline_branch:
            continue
        if sha := _clean_sha(entry.get("anchor_sha")):
            anchors[rname] = sha

    # 2. Explicit issue metadata (e.g. fixtures/config)
    issue_anchors = issue.get("baseline_anchors") if isinstance(issue.get("baseline_anchors"), Mapping) else {}
    for rk, rv in issue_anchors.items():
        if isinstance(rk, str) and rk not in anchors and (sha := _clean_sha(rv)):
            anchors[rk] = sha

    # 3. Trusted remote records (`intake`/`plan`/`brief` -> owner `ledger`)
    for rk, rv in extract_trusted_remote_anchors(issue, folded).items():
        if rk not in anchors:
            anchors[rk] = rv
    return anchors


class _ReceiptLink(NamedTuple):
    repo: str
    claim: str
    host: str
    is_pr: bool


def _url_host(parsed: ParseResult) -> str:
    host = parsed.hostname or ""
    port = parsed.port
    if host and port is not None and port != _DEFAULT_URL_PORTS.get(parsed.scheme):
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return host


def _receipt_links(text: str) -> Iterator[_ReceiptLink]:
    for match in _URL_RE.finditer(text):
        try:
            parsed = urlparse(match.group().rstrip(".:!?"))
            host = _url_host(parsed)
        except ValueError:
            continue
        path = _FORGE_LINK_PATH_RE.match(parsed.path)
        if not host or path is None:
            continue
        repo, request_kind, number, sha = path.groups()
        if request_kind == "pull" and repo.count("/") == 1:
            yield _ReceiptLink(repo, f"{repo}#{number}", host, True)
        elif request_kind == "merge_requests":
            yield _ReceiptLink(repo, f"{repo}!{number}", host, True)
        elif sha:
            yield _ReceiptLink(repo, sha, host, False)


def _parse_pr_field_value(raw_val: str, *, default_repo: str, is_mr: bool = False) -> tuple[str, str, str]:
    text = raw_val.strip()
    for link in _receipt_links(text):
        if link.is_pr:
            return link.repo, link.claim, link.host
    if repo := extract_pr_repo(text):
        return repo, text, ""
    m_bare = _BARE_PR_NUM_RE.match(text)
    if m_bare and default_repo:
        sep = m_bare.group(1) or ("!" if is_mr else "#")
        return default_repo, f"{default_repo}{sep}{m_bare.group(2)}", ""
    return default_repo, text, ""


def _parse_commit_field_value(value: str, default_repo: str) -> tuple[str, str, str]:
    for link in _receipt_links(value):
        if not link.is_pr:
            return link.repo, link.claim, link.host
    return default_repo, value, ""


def _collect_claims_from_output_item(
    item: Any,
    *,
    default_repo: str,
    add_commit: Any,
    add_pr: Any,
) -> None:
    """Extract PR/MR identifiers (including GitHub/GitLab URLs) and commit SHAs claimed in `receipt.outputs`."""
    if isinstance(item, str):
        for link in _receipt_links(item):
            add_claim = add_pr if link.is_pr else add_commit
            add_claim(link.repo, link.claim, link.host)
        remaining = _URL_RE.sub(" ", item)
        for m_pr in _PR_REF_IN_TEXT_RE.finditer(remaining):
            pr_tok = m_pr.group(1)
            add_pr(extract_pr_repo(pr_tok) or default_repo, pr_tok)
        for m_sha in _LABELED_SHA_RE.finditer(remaining):
            add_commit(default_repo, m_sha.group(1))
        for m_full in _FULL_SHA_RE.finditer(remaining):
            add_commit(default_repo, m_full.group(1))
        return

    if isinstance(item, Mapping):
        item_repo = str(item.get("repo") or default_repo)
        for pr_fld in ("pr", "pr_id", "mr", "mr_id"):
            val = item.get(pr_fld)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                val = str(val)
            if isinstance(val, str) and val.strip():
                add_pr(*_parse_pr_field_value(val, default_repo=item_repo, is_mr=pr_fld.startswith("mr")))
        for sha_fld in ("commit", "sha", "head", "merge_commit_sha", "squash_commit_sha"):
            if sha := _clean_sha(item.get(sha_fld)):
                add_commit(*_parse_commit_field_value(sha, item_repo))
        raw_commits = item.get("commits")
        if isinstance(raw_commits, Sequence) and not isinstance(raw_commits, (str, bytes)):
            for c in raw_commits:
                if sha := _clean_sha(c):
                    add_commit(*_parse_commit_field_value(sha, item_repo))
        for txt_fld in ("ref", "url", "value", "desc", "summary"):
            if isinstance(item.get(txt_fld), str):
                _collect_claims_from_output_item(
                    item[txt_fld], default_repo=item_repo, add_commit=add_commit, add_pr=add_pr
                )
        return

    if isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
        for sub in item:
            _collect_claims_from_output_item(
                sub, default_repo=default_repo, add_commit=add_commit, add_pr=add_pr
            )


def _iter_hydrated_pr_entries(raw_entry: Any) -> list[Mapping[str, Any]]:
    """Expand a hydrated PR map value, preserving merged candidates even when marked ambiguous."""
    if not isinstance(raw_entry, Mapping):
        return []
    if raw_entry.get("error"):
        cands = raw_entry.get("candidates")
        if isinstance(cands, Sequence) and not isinstance(cands, (str, bytes)):
            return [c for c in cands if isinstance(c, Mapping) and not c.get("error")]
        return []
    return [raw_entry]


def _extract_actual_landed_sha(pr: Mapping[str, Any]) -> str:
    """Resolve the actual landed commit SHA on the baseline branch for a merged PR (B03)."""
    for fld in ("landed_sha",):
        if s := _clean_sha(pr.get(fld)):
            return s
    if pr.get("squash") is True:
        if s := _clean_sha(pr.get("squash_commit_sha")):
            return s
    for fld in ("squash_commit_sha", "merge_commit_sha"):
        if s := _clean_sha(pr.get(fld)):
            return s
    return _clean_sha(pr.get("head"))


def collect_known_merged_prs_by_repo(
    issue: Mapping[str, Any],
    *,
    initial_repos: Sequence[str] = (),
) -> dict[str, list[str]]:
    """Collect merged PR identifiers by repository from hydrated issue snapshots.

    Only the stable ``pr``, ``pr_id`` and ``number`` fields are accepted. Bare
    identifiers are normalized with a single repository prefix and only leading
    ``#`` markers are stripped, so GitHub fallback lookup cannot consume an
    unrelated record id or an exclamation-mark MR reference.
    """
    main_repo = str(issue.get("repo") or "").strip()
    repos: list[str] = []
    for raw_repo in (*initial_repos, main_repo):
        repo = str(raw_repo or "").strip()
        if repo and repo not in repos:
            repos.append(repo)
    result: dict[str, list[str]] = {repo: [] for repo in repos}

    def _pick_pr_token(entry: Mapping[str, Any]) -> Any:
        for field in ("pr", "pr_id", "number"):
            val = entry.get(field)
            if isinstance(val, bool) or val is None:
                continue
            if str(val).strip():
                return val
        return None

    def add(target_repo: str, raw_value: Any) -> None:
        if isinstance(raw_value, bool) or raw_value is None:
            return
        value = str(raw_value).strip()
        if not value:
            return
        repo_from_id = extract_pr_repo(value)
        if repo_from_id and target_repo and repo_from_id.lower() != target_repo.lower():
            return
        if not repo_from_id and not value.isascii():
            return
        repo = target_repo or repo_from_id or main_repo
        if not repo:
            return
        if repo_from_id:
            normalized = value
        else:
            bare = value.lstrip("#")
            if not bare:
                return
            normalized = f"{repo}#{bare}"
        if repo not in result:
            result[repo] = []
        if normalized not in result[repo]:
            result[repo].append(normalized)

    merged_prs_map = issue.get("merged_prs") if isinstance(issue.get("merged_prs"), Mapping) else {}
    prs_map = issue.get("prs") if isinstance(issue.get("prs"), Mapping) else {}
    for ua_key, raw_pr in merged_prs_map.items():
        for pr in _iter_hydrated_pr_entries(raw_pr):
            fallback = prs_map.get(ua_key) if isinstance(prs_map.get(ua_key), Mapping) else {}
            pr_token = _pick_pr_token(pr)
            if pr_token is None:
                pr_token = _pick_pr_token(fallback)
            pr_repo = str(
                pr.get("repo")
                or fallback.get("repo")
                or extract_pr_repo(str(pr_token or ""))
                or extract_pr_repo(str(pr.get("pr") or ""))
                or main_repo
            ).strip()
            add(pr_repo, pr_token)

    for raw_pr in prs_map.values():
        for pr in _iter_hydrated_pr_entries(raw_pr):
            if pr.get("state") != "merged" and pr.get("merged") is not True:
                continue
            pr_token = _pick_pr_token(pr)
            pr_repo = str(
                pr.get("repo")
                or extract_pr_repo(str(pr_token or ""))
                or extract_pr_repo(str(pr.get("pr") or ""))
                or main_repo
            ).strip()
            add(pr_repo, pr_token)
    return result


def _collect_issue_baseline_inputs(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    anchor_store: BaselineAnchorStore,
    *,
    accept_claim_host: Callable[[str, str, str], bool],
) -> tuple[list[str], dict[str, str], dict[str, list[str]], dict[str, list[str]], dict[str, list[str]], set[str], dict[str, list[str]]]:
    """Single-pass extraction returning baseline inputs and known merged PR candidates."""
    main_repo = str(issue.get("repo") or "")
    repos: list[str] = [main_repo] if main_repo else []
    for r in (folded.intake or {}).get("repos") or []:
        if isinstance(r, str) and r.strip() and r.strip() not in repos:
            repos.append(r.strip())

    source_by_repo: dict[str, list[str]] = {r: [] for r in repos}
    landed_by_repo: dict[str, list[str]] = {r: [] for r in repos}
    claimed_prs_by_repo: dict[str, list[str]] = {r: [] for r in repos}
    known_merged_prs_by_repo = collect_known_merged_prs_by_repo(issue, initial_repos=repos)
    merged_repos: set[str] = set()

    def _ensure_repo(target_repo: str) -> str:
        resolved = target_repo or main_repo
        if resolved and resolved not in repos:
            repos.append(resolved)
            source_by_repo[resolved] = []
            landed_by_repo[resolved] = []
            claimed_prs_by_repo[resolved] = []
            known_merged_prs_by_repo.setdefault(resolved, [])
        return resolved

    def _add_source(target_repo: str, sha: Any, url_host: str = "") -> None:
        s = _clean_sha(sha)
        if not s or (url_host and not accept_claim_host(target_repo, s, url_host)):
            return
        r = _ensure_repo(target_repo)
        bucket = source_by_repo.setdefault(r, [])
        if s not in bucket:
            bucket.append(s)

    def _add_landed(target_repo: str, sha: Any) -> None:
        s = _clean_sha(sha)
        if not s:
            return
        r = _ensure_repo(target_repo)
        bucket = landed_by_repo.setdefault(r, [])
        if s not in bucket:
            bucket.append(s)

    def _add_claimed_pr(target_repo: str, pr_id: str, url_host: str = "") -> None:
        p = pr_id.strip()
        if not p or (url_host and not accept_claim_host(target_repo, p, url_host)):
            return
        r = _ensure_repo(target_repo)
        bucket = claimed_prs_by_repo.setdefault(r, [])
        if p not in bucket:
            bucket.append(p)

    # 1. Single pass over hydrated PR & merged_prs snapshots (B03: split source head vs actual landed SHA)
    merged_prs_map = issue.get("merged_prs") if isinstance(issue.get("merged_prs"), Mapping) else {}
    prs_map = issue.get("prs") if isinstance(issue.get("prs"), Mapping) else {}
    seen_landed_uas: set[str] = set()
    for ua_key, raw_pr in merged_prs_map.items():
        for pr in _iter_hydrated_pr_entries(raw_pr):
            pr_repo = str(pr.get("repo") or extract_pr_repo(str(pr.get("pr") or "")) or main_repo)
            if pr_repo:
                _ensure_repo(pr_repo)
                merged_repos.add(pr_repo)
            _add_source(pr_repo, pr.get("head"))
            landed = _extract_actual_landed_sha(pr)
            if not landed and isinstance(prs_map.get(ua_key), Mapping):
                landed = _extract_actual_landed_sha(prs_map[ua_key])
            if landed:
                _add_landed(pr_repo, landed)
                seen_landed_uas.add(str(ua_key))
            tip_sha = _clean_sha(pr.get("baseline_tip_sha"))
            if not tip_sha and isinstance(prs_map.get(ua_key), Mapping):
                tip_sha = _clean_sha(prs_map[ua_key].get("baseline_tip_sha"))
            if not tip_sha and pr.get("squash") is True:
                tip_sha = _clean_sha(pr.get("merge_commit_sha"))
            if _is_full_sha40(tip_sha):
                _add_landed(pr_repo, tip_sha)

    for ua_key, raw_pr in prs_map.items():
        for pr in _iter_hydrated_pr_entries(raw_pr):
            pr_repo = str(pr.get("repo") or extract_pr_repo(str(pr.get("pr") or "")) or main_repo)
            if pr.get("state") == "merged" or pr.get("merged") is True:
                if pr_repo:
                    _ensure_repo(pr_repo)
                    merged_repos.add(pr_repo)
                _add_source(pr_repo, pr.get("head"))
                if str(ua_key) not in seen_landed_uas:
                    if landed := _extract_actual_landed_sha(pr):
                        _add_landed(pr_repo, landed)
                tip_sha = _clean_sha(pr.get("baseline_tip_sha"))
                if not tip_sha and pr.get("squash") is True:
                    tip_sha = _clean_sha(pr.get("merge_commit_sha"))
                if _is_full_sha40(tip_sha):
                    _add_landed(pr_repo, tip_sha)

    # 2. Receipt-claimed PRs and source commits from `receipt.outputs` routed via `resolve_unit_target_repo`
    for unit_id, attempts in folded.unit_attempts.items():
        if not is_merge_unit(unit_id):
            continue
        for att in attempts.values():
            rcpt = att.receipt
            if not isinstance(rcpt, Mapping) or att.late_delivery:
                continue
            target_repo = resolve_unit_target_repo(folded, unit_id, att) or main_repo
            outputs = rcpt.get("outputs")
            if outputs is not None:
                _collect_claims_from_output_item(
                    outputs,
                    default_repo=target_repo,
                    add_commit=_add_source,
                    add_pr=_add_claimed_pr,
                )

    # 3. Resolve immutable anchor SHA per repo from trusted sources only (local store -> issue meta -> controller records -> owner ledger)
    all_anchors = collect_issue_anchors(issue, folded, anchor_store=anchor_store)
    anchors = {r: all_anchors[r] for r in repos if r in all_anchors}

    return repos, anchors, source_by_repo, landed_by_repo, claimed_prs_by_repo, merged_repos, known_merged_prs_by_repo


def _verified_deleted_baseline_target_ref(issue: Mapping[str, Any], repo: str) -> str | None:
    """Return proven immutable `baseline_tip_sha` ONLY when baseline is deleted AND mainline landing verified it."""
    ev_map = issue.get("mainline_evidence")
    st_map = issue.get("mainline_status")
    if not isinstance(ev_map, Mapping) or not isinstance(st_map, Mapping):
        return None
    if st_map.get("verified") is not True:
        return None
    raw_ev = ev_map.get(repo)
    if not isinstance(raw_ev, Mapping) or raw_ev.get("baseline_deleted") is not True:
        return None
    repo_st = (st_map.get("repos") or {}).get(repo) if isinstance(st_map.get("repos"), Mapping) else None
    if isinstance(repo_st, Mapping) and repo_st.get("verified") is True:
        tip = _clean_sha(repo_st.get("verified_baseline_tip"))
        if _is_full_sha40(tip):
            return tip
    return None


def evaluate_issue_baseline_integrity(
    issue: Mapping[str, Any],
    folded: FoldedIssue,
    *,
    forge: Any | None,
    fallback_dir: Path | None = None,
    anchor_store: BaselineAnchorStore | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Pure read-only Check #2: verify baseline branch commits and receipt-claimed PRs/commits across all repos."""
    if forge is None or not callable(getattr(forge, "inspect_baseline_integrity", None)):
        return "unavailable", [
            {
                "category": "baseline_commits",
                "target": "baseline",
                "reason": "当前 Forge 未实现只读基线完整性检查接口 inspect_baseline_integrity（fail-closed）",
            }
        ]

    mismatches: list[dict[str, Any]] = []
    repo_statuses: list[str] = []
    adapter_for_repo = getattr(forge, "adapter_for_repo", None)

    def _accept_claim_host(repo: str, claim: str, url_host: str) -> bool:
        adapter = adapter_for_repo(repo) if callable(adapter_for_repo) else forge
        configured_host = getattr(adapter, "host", None)
        if not isinstance(configured_host, str) or not configured_host:
            return True
        scheme = getattr(adapter, "scheme", "https")
        expected_host = _url_host(urlparse(f"{scheme}://{configured_host}"))
        if url_host == expected_host:
            return True
        repo_statuses.append("fail")
        mismatch = {
            "category": "baseline_commits",
            "target": f"{repo}:{claim}",
            "reason": f"回执 URL 主机不匹配（{url_host}），仓库 {repo} 配置主机为 {expected_host}",
        }
        if mismatch not in mismatches:
            mismatches.append(mismatch)
        return False

    baseline_branch = _resolve_issue_baseline_branch(issue)
    store = anchor_store or BaselineAnchorStore(fallback_dir=fallback_dir)
    repos, anchors, source_by_repo, landed_by_repo, claimed_prs_by_repo, merged_repos, known_merged_prs_by_repo = _collect_issue_baseline_inputs(
        issue, folded, store, accept_claim_host=_accept_claim_host
    )
    is_fake = bool(getattr(forge, "self_hydrated_prs", False))

    raw_prs_map = issue.get("prs")
    if isinstance(raw_prs_map, Mapping):
        for ua_key, raw_pr in raw_prs_map.items():
            if not isinstance(raw_pr, Mapping):
                continue
            own_err = str(raw_pr.get("ownership_error") or "").strip()
            if own_err and (raw_pr.get("state") == "merged" or raw_pr.get("merged") is True):
                pr_repo = str(raw_pr.get("repo") or extract_pr_repo(str(raw_pr.get("pr") or "")) or issue.get("repo") or "")
                repo_statuses.append("fail")
                mismatches.append(
                    {
                        "category": "baseline_commits",
                        "target": f"{pr_repo}:{ua_key}",
                        "reason": own_err,
                    }
                )

    for repo in repos:
        exp_commits = source_by_repo.get(repo, [])
        landed_commits = landed_by_repo.get(repo, [])
        claimed_prs = claimed_prs_by_repo.get(repo, [])
        known_merged_prs = known_merged_prs_by_repo.get(repo, [])
        anchor_sha = anchors.get(repo)

        # Verify receipt-claimed PRs actually exist on platform
        for pr_id in claimed_prs:
            try:
                found_prs = forge.find_prs(repo, pr_id=pr_id, state="all")
            except ForgeError as exc:
                repo_statuses.append("unavailable")
                mismatches.append(
                    {
                        "category": "baseline_commits",
                        "target": f"{repo}:{pr_id}",
                        "reason": f"核验回执声称的 PR {pr_id} 失败（fail-closed）：{exc}",
                    }
                )
                continue
            if not found_prs:
                repo_statuses.append("fail")
                mismatches.append(
                    {
                        "category": "baseline_commits",
                        "target": f"{repo}:{pr_id}",
                        "reason": f"回执声称的 PR {pr_id} 在仓库 {repo} 平台不存在",
                    }
                )

        pre_first_merge = not is_fake and repo not in merged_repos and not anchor_sha
        if pre_first_merge and not exp_commits and not landed_commits:
            continue

        target_ref = _verified_deleted_baseline_target_ref(issue, repo)
        inspect_kwargs: dict[str, Any] = {
            "anchor_sha": anchor_sha,
            "expected_commits": tuple(exp_commits),
            "require_anchor": not pre_first_merge,
        }
        if known_merged_prs:
            inspect_kwargs["known_merged_prs"] = tuple(known_merged_prs)
        if binding := folded.repo_track(repo):
            inspect_kwargs.update(base_branch=binding["base_branch"], release_branch=binding["release_branch"])
        if landed_commits:
            inspect_kwargs["expected_landed_commits"] = tuple(landed_commits)
        if target_ref is not None:
            inspect_kwargs["target_ref"] = target_ref

        res = forge.inspect_baseline_integrity(
            repo,
            baseline_branch,
            **inspect_kwargs,
        )
        st = str(res.get("status") or "unavailable")
        if st == "unavailable":
            repo_statuses.append("unavailable")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": str(res.get("error") or f"基线 {repo}:{baseline_branch} 完整性核验不可用（fail-closed 阻断）"),
                }
            )
        elif st != "ok":
            repo_statuses.append("fail")
        else:
            repo_statuses.append("ok")

        if res.get("truncated") is True:
            repo_statuses.append("fail")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "reason": f"基线 {repo}:{baseline_branch} 提交历史检查发生分页截断（fail-closed 阻断）",
                }
            )
        for item in res.get("unlinked_commits") or []:
            repo_statuses.append("fail")
            sha = item.get("sha") if isinstance(item, Mapping) else str(item)
            reason = item.get("reason") if isinstance(item, Mapping) and item.get("reason") else f"发现未经 PR 私推提交 {sha}"
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "commit": sha,
                    "reason": str(reason),
                }
            )
        for missing_sha in res.get("missing_expected_commits") or []:
            repo_statuses.append("fail")
            mismatches.append(
                {
                    "category": "baseline_commits",
                    "target": f"{repo}:{baseline_branch}",
                    "commit": str(missing_sha),
                    "reason": f"回执或 PR 声称的提交 {str(missing_sha)[:12]} 在仓库 {repo} 平台不存在",
                }
            )

    if not mismatches:
        return "pass", []
    if "fail" in repo_statuses:
        return "fail", mismatches
    return "unavailable", mismatches
