---
name: make-pr-easy-to-review
description: "Prepare PRs/MRs for human review by organizing commit history safely, writing clear review guidance, and highlighting risk without altering behavior."
---

# Make PR Easy to Review

Prepare a PR/MR so a human reviewer can grasp intent, critical files, blast radius, and rollout steps rapidly. Default goal: maximum reviewability with zero behavioral change.

## Workflow

1. Resolve the target PR/MR from the provided URL or current branch.
2. Inspect commit history, diff size, changed paths, generated/mechanical files, and the current PR description.
3. Identify reviewability friction: noisy WIP commits, stale descriptions, unrelated edits, mixed mechanical and logic diffs, missing verification notes, or unclear entry points.
4. Propose a concrete cleanup plan before any history rewrite (never force-push a shared branch without explicit user approval).
5. Apply approved improvements and verify the final tree matches the intended code identically.

## Safe History Organization

Only rewrite local history when explicitly requested or approved. Before rewriting, record the exact tree hash:

```bash
git fetch origin <headRefName> <baseRefName>
ORIGINAL_TREE=$(git rev-parse HEAD^{tree})
```

Group commits in dependency order so each layer proves the next:
1. Schema, storage, or contract definitions.
2. Core logic.
3. Wiring and integration.
4. User-facing surface or UI changes.
5. Tests and verification artifacts.

After rewriting, verify tree identity before pushing:

```bash
echo "Original tree: $ORIGINAL_TREE"
echo "Current tree:  $(git rev-parse HEAD^{tree})"
git diff --stat "$ORIGINAL_TREE" HEAD
```

Abort if the final tree differs unexpectedly from `ORIGINAL_TREE`.

## Reviewer Guidance Checklist

When code stays untouched, elevate reviewability through the PR/MR description and rollout notes:

- **TL;DR** matching the real diff.
- **Reading order:** Separate core logic files from mechanical/generated/test files.
- **Risk & rollout:** Highlight behavioral changes, migration order, feature gates, blast radius, and rollback steps.
- **Verification:** Exact commands run and observed pass evidence; link design docs or tracking issues.

## Guardrails

- Never hide behavioral changes inside a "cleanup" commit.
- Never bypass Git hooks unless explicitly instructed.
- If a PR is too large to review safely even with notes, recommend splitting it instead of polishing around the problem.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
