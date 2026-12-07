---
name: make-pr-easy-to-review
description: "Prepare PRs/MRs for human review by organizing commit history safely, writing clear review guidance, and highlighting risk without altering behavior."
---

# Make PR Easy to Review

Prepare a PR/MR so a human reviewer can grasp intent, critical files, blast radius, and rollout steps rapidly. Default goal: maximum reviewability with zero behavioral change.

## Workflow

1. Inspect the target PR/MR read-only from the provided URL or current branch (`git log`, `git diff`, PR metadata).
2. Measure diff size, changed paths, generated/mechanical files, commit noise, and current PR description quality.
3. Identify reviewability friction: noisy WIP commits, stale descriptions, unrelated edits, mixed mechanical and logic diffs, missing verification notes, or unclear entry points.
4. Draft review-ready artifacts: concise PR/MR description, reading order, blast-radius & rollout checklist, and (when commit history is noisy) a concrete history-cleanup proposal for human execution.
5. Verify no behavioral changes were introduced and attach all prepared materials to the handoff/receipt.

## History Organization & Loop Guard Boundaries

In a Loop managed session (especially Stage 5 Release Preparation), `loop guard` strictly blocks force-push (`git push --force` / `--force-with-lease`) and direct forge PR/MR edit commands (`gh pr edit` / `glab mr update`):

- **Never rewrite already-pushed history, never force-push, and never edit or merge the PR/MR directly from a Loop session.**
- Instead, deliver the PR/MR description draft, rollout/rollback checklist, and commit-reorganization plan in the session receipt so the human can review and execute any history rewrite, PR update, or main-branch merge themselves.
- When a human (or an unpushed local draft outside Loop history-push constraints) chooses to reorganize local unpushed commits, record the exact tree hash first and verify tree identity afterward:

```bash
ORIGINAL_TREE=$(git rev-parse HEAD^{tree})
# ... human reorganizes commits in dependency order:
# 1. Schema/contract -> 2. Core logic -> 3. Wiring -> 4. Surface -> 5. Tests ...
git diff --stat "$ORIGINAL_TREE" HEAD   # must be empty; abort on any diff
```

## Reviewer Guidance Checklist

Elevate reviewability without touching shipped code:

- **TL;DR** matching the real diff.
- **Reading order:** Separate core logic files from mechanical/generated/test files.
- **Risk & rollout:** Highlight behavioral changes, migration order, feature gates, blast radius, and rollback steps.
- **Verification:** Exact commands run and observed pass evidence; link design docs or tracking issues.

## Guardrails

- Never hide behavioral changes inside a "cleanup" commit or release-prep step.
- Never bypass Git hooks, never force-push, and never merge main branches on a human's behalf.
- If a PR is too large to review safely even with notes, recommend splitting it instead of polishing around the problem.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
