---
name: why
description: "Use for 'why does X work this way', 'why we picked Y', design rationale, regressions, postmortems, or data-backed thresholds. Returns a cited read on decisions and tradeoffs. Use how for runtime behavior."
---

# Why

Answer from the historical record, not from guessing at the current code:

1. Inspect the commits (`git log`, `git show`, `git blame`), PR/MR discussions, issue trackers, design documents, and decision logs that introduced the target behavior and each subsequent change.
2. When the immediate commit trail is thin, follow linked issues, reverted commits, changelogs, and postmortems to recover the original constraint or tradeoff.
3. Cite what the authors actually wrote (commit SHAs, PR/issue numbers, or document paths), explicitly label your own inferences as inferences, and state clearly what the record does not answer.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
