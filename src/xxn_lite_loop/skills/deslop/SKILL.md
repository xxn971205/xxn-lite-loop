---
name: deslop
description: "Remove unnecessary AI-generated code slop and clean up style inconsistencies introduced in the current branch diff without changing behavior."
---

# Remove Code Slop

Inspect the current branch diff against its base branch (PR base, parent branch, or repository default branch), including uncommitted changes, and remove unnecessary code slop introduced by the change.

## Focus Areas

- Unnecessary narration comments or comment styles inconsistent with the surrounding file.
- Abnormal defensive checks or redundant `try`/`except` (`try`/`catch`) wrappers on already trusted internal code paths.
- Unsafe type casts (`any` / unchecked casts) used merely to silence type errors instead of fixing types.
- Deeply nested conditionals that simplify cleanly with early returns.
- Duplicated helpers or ad-hoc patterns inconsistent with canonical repository utilities.

## Guardrails

- Keep observable behavior unchanged unless fixing an unmistakable bug.
- Prefer minimal, targeted edits over broad rewrites.
- After cleanup, rerun the checks that verified the change (unit tests, type checks, linters, or verification scripts) and report their results.
- Revert any cleanup edit whose verification fails.
- Keep the final summary to 1–3 concise sentences.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
