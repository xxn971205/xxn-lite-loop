---
name: recall
description: "Reconstruct recent working context from the Loop Git demand ledger, local session notes, and shared project records (PRs, issues, docs, logs), then return a tight current-state brief."
---

# Recall

Before starting, resuming, or retro-analyzing work, rebuild the exact working context and return a tight current-state brief of where things stand and what to do next. Keep the sweep focused and stop once in-scope facts are grounded.

Context lives in two complementary records:
1. **Local & session record:** Active conversation context, workspace notes, decision logs, and local git state.
2. **Shared record:** Loop Git demand ledgers (issues, folded comments, receipts, rulings, patrols), PRs/MRs, commit history, reverted fixes, docs, and incident/error trackers. Never reconstruct a feature with a long bug tail from conversation memory alone.

## Steps

1. **Classify and route.** If the caller already supplied a complete, verified state capsule (paths, branch, ledger snapshot), use it directly and skip redundant mining.
2. **Lock the scope.** Pin the time window (default: last 7 days when "recent" is requested), the exact topic or issue reference, and the active repository/workspace. State the scope explicitly; never silently narrow "all" to "recent N".
3. **Inspect Loop ledgers and local git history (read-only).** Run read-only commands (`loop status --json`, `git log`, `git status`, `gh`/`glab` read commands) to gather active demands, folded attempts, open PRs, merged commits, and recent reverts.
4. **Sweep the shared record.** Whenever the topic names a feature, file, subsystem, or bug, check every relevant shared source (issue tracker, PR discussions, design docs, project decision logs, and error/CI history). Run independent read-only lookups in parallel when available, keeping raw dumps out of the final brief. Record unavailable sources explicitly rather than omitting them silently.
5. **Preserve attributable human rulings.** When exact decision scope matters, quote the human owner's original words with speaker and source pointer (issue/PR comment or commit). Label any agent paraphrase clearly as interpretation; multiple copies of one paraphrase count as one evidence chain, not independent rulings.
6. **Verify against live state.** Cross-check every surfaced branch, PR, and issue against live `git` and forge read state before reporting status.
7. **Write the brief to the contract below.**

## Output Contract

Lead with the capsule, then thread status, then recurring problems, then next move:

- **Capsule:** At most 5 concise bullets stating what the work is and where it stands overall.
- **Threads:** One line per workstream, prefixed with exactly one tag: `[merged #N]`, `[open PR #N]`, `[in flight <branch>]`, `[verified, uncommitted]`, `[reverted #N]`, or `[planned, not started]`.
- **Problems:** At most 5 recurring issues, user-reported symptoms, or reverted fixes so the next pass starts where the last one stopped.
- **Next move:** The single highest-leverage concrete next action.

Cite concrete sources (issue #, PR #, commit SHA, file path) and strip private context before any external sharing.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
