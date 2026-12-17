---
name: fix-merge-conflicts
description: "Resolve merge conflicts non-interactively with correctness-first edits, verify build and tests, and summarize key resolution decisions."
---

# Fix Merge Conflicts

## Trigger

A branch has unresolved merge conflicts and needs a reliable, verified path back to a clean, buildable state without silently dropping intent from either side.

## Workflow

1. Inspect `git status` and locate every conflicted file and conflict marker (`<<<<<<<`, `=======`, `>>>>>>>`).
2. Before picking or combining hunks, verify both sides' intent and public behavior (pair with `why` to check commit/record rationale and `blast-radius` when shared contracts or callers may regress).
3. Resolve each conflict with minimal, correctness-first edits; prefer preserving both sides when safe, otherwise choose the variant that keeps contracts, types, and public behavior intact.
4. Regenerate lockfiles using the repository's package manager tools instead of hand-editing conflict hunks.
5. Run the relevant build, lint, and test checks to verify the resolved tree passes with zero regressions.
6. Summarize resolved files, notable resolution choices, and verification results.

## Guardrails

- Keep edits minimal and readable; avoid unrelated refactors during conflict resolution.
- Leave zero conflict markers anywhere in the working tree.
- Never push, force-push, tag, or reverse-merge shared integration test branches into demand baseline or work branches during conflict resolution.

## Output

- Files resolved
- Notable resolution choices and intent checks
- Build and test verification outcome

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
