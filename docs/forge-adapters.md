# Real Forge Adapters (GitHub `gh` & GitLab `glab`)

`xxn-lite-loop` talks to real GitHub and GitLab repositories through the standard `gh` and `glab` CLIs using direct REST API calls (`gh api -i` / `glab api -i`) with UTF-8 JSON payloads streamed over stdin (`--input -`).

## 1. CLI Backend Selection & Backward Compatibility

The `--forge` top-level option selects the backend (precedence: `--forge` > `LOOP_FORGE` > explicit `--store` / `LOOP_STORE` > `.loop-config.json` `forge` > `auto`):

| Value | Behavior |
| --- | --- |
| `auto` (default) | Uses the offline adapter when `--store` or `LOOP_STORE` is explicitly set or `.fake-forge.json` exists; otherwise inspects `repos_config` or `git remote get-url origin` to select `github` or `gitlab`. |
| `fake` | Local file-backed adapter (for offline tests and black-box scenarios). |
| `github` | Real GitHub REST adapter (`GitHubForge` via `gh api -i`). |
| `gitlab` | Real GitLab REST v4 adapter (`GitLabForge` via `glab api -i`). |

The CLI uses `--config` or `LOOP_CONFIG` when supplied. Otherwise it checks `$XXN_LOOP_HOME/.loop-config.json` for backend selection.
Once the offline adapter is selected, an existing working-directory `.loop-config.json` overrides the Loop-home file when no explicit config path was supplied.
An explicit `--forge fake` selection with no explicit config path reads the working-directory file directly.

Host session monitoring and termination are optional. Without a trusted snapshot, `loop stop` records the end of ledger write access and marks the host state as unchecked. A trusted snapshot showing a session still running keeps the stop pending. Reconciliation and closure use the ledger and check for contradictions whenever a trusted snapshot is available.

## 2. Zero-Personal-Config Cold Start

You do not need a personal configuration directory or pre-authored `.loop-config.json` to inspect or run a repository:

```bash
# Inside any cloned GitHub or GitLab repository (after `gh auth login` or `glab auth login`)
loop status --json
loop next --json
```

When `.loop-config.json` is absent or omits `owner` / `repos`:
- In real-forge mode, repo-local `.loop-config.json` files inside a cloned repository working tree are **never** loaded implicitly; only user Loop-home config (`$XXN_LOOP_HOME/.loop-config.json`) or an explicit `--config` / `LOOP_CONFIG` path is trusted.
- `repos` is inferred from CLI flags (`--repo`, `--issue`, `--brief`, `--action`, `--ask`) or `git remote get-url origin`.
- `owner` is resolved from the main repository adapter's `authenticated_user()` and bound in memory for subsequent write checks.
- No local `.fake-forge.json` is created.

## 3. Multi-Repo Configuration & Owner Routing

For multi-repository demands (including mixed GitHub + self-hosted GitLab setups), configure defaults and per-repo overrides in `.loop-config.json`:

```json
{
  "forge": "github",
  "host": "github.com",
  "owner": "alice_gh",
  "repos": ["team/main"],
  "repos_config": {
    "team/main": {
      "forge": "github",
      "host": "github.com",
      "owner": "alice_gh",
      "required_ci": ["build", "unit-tests"],
      "allow_no_ci": false,
      "merge_method": "squash"
    },
    "group/sub/service": {
      "forge": "gitlab",
      "host": "gitlab.example.local",
      "scheme": "http",
      "owner": "alice_gl",
      "required_ci": ["unit-test"],
      "allow_no_ci": false
    }
  }
}
```

Routing rules:
- **Main issue repository** `(forge, host, owner)` governs `list_loop_issues`, issue/comment CRUD, write-log reconciliation, and `fold_issue`. Bulk issue scanning always filters by the caller's issue `owner` so batch `status`/`next` matches single-issue `fold_issue` visibility.
- **Each participating sub-repository** `(forge, host, owner)` governs `find_prs`, `get_pr`, `check_pr_required_ci`, `close_pr`, `carry_over_pr`, and `merge_pr` for PRs/MRs in that repository. Cross-platform or cross-host sub-repositories must declare an explicit `owner` before any remote write (closing/merging fails closed with `ForgeAuthError` otherwise).
- **Host-bound credentials & transport scheme**: Ambient `GITLAB_TOKEN` / `GITLAB_ACCESS_TOKEN` are only passed to a self-hosted GitLab host when explicitly bound via matching `GITLAB_HOST` (otherwise credentials are resolved per-host via `glab config get token --host <host>`). Likewise, `GH_ENTERPRISE_TOKEN` / `GITHUB_ENTERPRISE_TOKEN` are only passed to a GitHub Enterprise host when explicitly bound via matching `GH_HOST` (otherwise resolved via `gh auth token --hostname <host>`). The `scheme` field governs pagination origin checks and generated web links; the actual CLI request transport protocol is configured in `gh` / `glab` (for HTTP-only self-hosted GitLab, configure `api_protocol: http` for that host in `glab`).

## 4. Safety Invariants

### Identity Binding & Credential Pinning (B7)
- Adapters resolve and pin the host token in memory (passed via child process `env`, never argv or disk, and scrubbed from logs/errors).
- Before any remote write, `authenticated_user()` must exactly match the configured `owner`; mismatches fail closed with `ForgeAuthError` and emit zero writes.
- Unpinned fallbacks re-verify identity before every sub-write and after any retry sleep.
- If a landed comment/note ever reports a different author, `ForgeAuthorMismatchError` refuses blind resends and exits with `rc=4` for manual reconciliation.

### Required CI Evaluation (D1=A)
- **Fail-closed by default**: repositories reporting zero CI checks or pipelines return `"缺必需的 CI 结果"`.
- `repos_config.<repo>.allow_no_ci: true` takes effect **only** when the target branch is confirmed unprotected (GitHub: `branch["protected"] is False` and `GET /rules/branches/{base}` either returns `200 []` or is treated as empty rulesets on a confirmed private repo per below; GitLab: `protected_branches` has no matching pattern) **and** `required_ci` is empty.
- GitHub Free private repositories: independent of `allow_no_ci`, if `branch["protected"] is False` and `GET /rules/branches/{base}` returns HTTP `403` whose message (trimmed, lowercased, with at most one trailing period removed) equals `"upgrade to github pro or make this repository public to enable this feature"` and `GET /repos/{repo}` confirms `private: true`, the adapter treats branch rulesets as empty (`rules_empty=True`) and continues normal CI evaluation instead of failing closed as unverifiable.
- GitHub evaluates `check-runs` and paginated `commit statuses` independently with App ID isolation.
- GitLab enforces a 3-layer evaluator (pipeline SHA / merged-results parent SHA association and overall pipeline status, explicit `required_ci` jobs, and remaining jobs with at least one `status == "success"` job).

### Atomic Anti-Drift Merge (D2=A, B1/B2/B6)
- Both adapters call REST `PUT .../merge` directly (`gh api -i` / `glab api -i`), **never** `gh pr merge` or `glab mr merge` (which can silently enable auto-merge or merge queues).
- `allow_auto_merge=True` or `allow_merge_queue=True` raises `ValueError`; non-`loop/*` base branches return `base_mismatch`; incomplete SHAs (< 40/64 hex chars) return `head_mismatch`.
- **Stage-1**: Computes the maximum whole-second timestamp over non-voided, non-duplicate B1 order-critical comments and waits on platform HTTP `Date` headers (ignoring local clock) strictly **before** the final pre-merge `GET`. All Stage-1 network/rate-limit failures normalize to `sent=False` (zero `PUT`s, zero `MergePendingStore` locks).
- **Stage-2**: Executes `PUT .../merge` immediately after the final pre-merge `GET` with zero intervening wait. Both platforms resolve `merge_method` with `repos_config.<repo>.merge_method` locked over CLI `--merge-method`: when `repos_config.<repo>.merge_method` is configured, a conflicting CLI `--merge-method` is rejected at Stage A (`rc=1`, zero remote writes) rather than silently overridden. GitHub sends `{"sha", "merge_method"}`, falling back when unset by querying `GET /repos/{repo}` for the first allowed method in order `merge` → `squash` → `rebase` (or `merge` if no `allow_*` flag is `true` or the repo read returns a non-rate-limit `403`/`404`; `401`, `429`, rate-limit `403`, other non-`2xx` statuses, and invalid JSON raise instead of falling back); GitLab sends `{"sha", "merge_when_pipeline_succeeds": false}` plus `"auto_merge": false` when the detected server version is `>= 16.0` or unknown (omitting `"auto_merge"` on detected `< 16.0`, with zero write retries), plus `"squash": true` (`squash`) or `"squash": false` (`merge`) when resolved (omitted when unset to inherit project default; GitLab uniformly rejects `rebase`) with explicit `Content-Type: application/json`. Truncated or key-missing `2xx` responses (`200 {}`) raise `ForgeNetworkError(sent=True)`; `429` and rate-limit `403` raise `ForgeRateLimitError(sent=False)`.
- **Stage-3**: Post-rejection diagnostic re-reads (`405`/`406`/`409`/`422`) are wrapped in `try ... except ForgeError` so diagnostic timeouts never erase definitive rejections.
- **Post-merge Settlement**: `loop merge` re-reads the locked 4-tuple `(repo, pr_id, expected_head, expected_base_branch)` and verifies B1 `_derive_merge_order`; any base/head drift (`merged_drift`) or same-second ambiguity (`merge_order_unknown`) halts in pending without claiming success or re-issuing `PUT`.

## 5. GitLab 12.6+ Compatibility Notes

Self-hosted GitLab `12.6+` instances (covering `12.6.4`, `14.x`, and `16+`) differ from newer GitLab releases in several API details handled automatically by `GitLabForge` and the baseline probes:
1. **Read-only version probe (`GET /version`)**: `GitLabForge` lazily queries `GET /version` once per instance and caches `(major, minor)`. `401`/`403`/`404`, transient failures, or malformed payloads resolve to unknown (`None`) without blocking normal operations.
2. **Issue label updates (`< 12.8` vs `>= 12.8`)**: GitLab `12.8+` uses incremental `add_labels` / `remove_labels`. Detected `< 12.8` instances merge all existing non-`loop` labels with the computed `loop` / `loop:*` target set and send full `labels` directly. If `/version` is unavailable and a pure delta-label `PUT` returns HTTP `400`, the adapter automatically falls back once to full `labels` (preserving every non-`loop` label) and caches the downgrade on the instance.
3. **Merge request payload (`< 16.0` vs `>= 16.0`)**: Stage-1 version detection omits `"auto_merge": false` from `PUT .../merge` on detected `< 16.0` servers while keeping `"sha"`, `"merge_when_pipeline_succeeds": false`, and optional `"squash"`. Detected `>= 16.0` and unknown-version servers keep `"auto_merge": false`. Merge `PUT` writes never retry with downgraded parameters.
4. **Squash landing SHA fallback**: When `squash=true` and `squash_commit_sha` is empty, `merge_pr`, `merge_mainline_pr`, and `inspect_gitlab_mainline_landing` fall back to a valid 40-character `merge_commit_sha` as `landed_sha` (and `inspect_gitlab_mainline_landing` falls back to fast-forward ancestry verification when both fields are empty).
5. **Baseline integrity MR lookup fallback**: When `GET /repository/commits/{sha}/merge_requests` returns an empty list or no valid same-project merged MR, `inspect_gitlab_baseline_integrity` checks `known_merged_prs` by MR IID (`404` skipped) and then searches paginated `merge_requests?state=merged&target_branch=<baseline_branch>` responses in memory. Fallback matches require a merged, same-project, non-fork MR targeting the baseline branch with an exact 40-character `merge_commit_sha` or `squash_commit_sha` match; non-`404` errors fail closed as `unavailable`.
6. **Legacy HTTP and MR status differences**: `glab api --input -` always sends `-H "Content-Type: application/json"` (preventing HTTP `415`); missing `detailed_merge_status` and `auto_merge` fields fall back to `state`, `merge_status`, `has_conflicts`, `draft`/`work_in_progress`, and `merge_when_pipeline_succeeds`; generic `406 Branch cannot be merged` maps to `failed` with the platform message preserved unless conflicts are explicitly confirmed.
7. **Commit-graph fallback on `compare_timeout: true`**: Large diffs or bulk deletions can cause `GET /repository/compare` to return `compare_timeout: true`. For non-diff ancestry checks (`_gitlab_is_ancestor`, `inspect_remote_default_ancestor`, and reverse baseline anchor checks) and commit-range enumeration (forward `inspect_gitlab_baseline_integrity` and `_verify_gl_sync_merge` `P1...P2`), when `compare_timeout` is `true` while `overflow` and `truncated` are not `true`, probes fall back to read-only commit-graph endpoints:
   - Refs (including slash-separated branch names, tags, and short SHAs) are first resolved and verified to lowercase 40-hex SHAs (`GET /repository/branches/{ref}`, falling back to `GET /repository/commits/{ref}` on `404`) before calling `GET /repository/merge_base?refs[]=<sha1>&refs[]=<sha2>`.
   - Commit-range enumeration verifies ancestry via `merge_base`, pages `GET /repository/commits?ref_name=<head40>&per_page=100` (up to `max_pages`), walks `parent_ids` deterministically from `head40` to `base40`, and prunes merge/fork parents that are ancestors of `base40` via `merge_base`.
   - **Strict fail-closed boundaries**: Non-timeout `compare` flows are unchanged. Responses with `overflow: true` or `truncated: true`, `straight=true` file-diff compares used for 3-way sync-merge verification, missing/malformed `parent_ids`, non-40-hex SHAs, cycles or disconnected graphs, pagination boundaries exceeding the bounded single-commit backfill budget, commit counts reaching `GITLAB_COMPARE_MAX_COMMITS`, and non-`404` HTTP errors always fail closed (`unavailable`, `inconclusive`, or `truncated=True`).
