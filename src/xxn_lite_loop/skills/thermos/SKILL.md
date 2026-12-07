---
name: thermos
description: "Run both independent deep-review tracks (security/correctness and code-quality/maintainability) in parallel on a scoped diff, then synthesize a unified verdict."
---

# Thermos

Run two independent deep-review passes in parallel on the same scoped diff and synthesize their findings into a single prioritized verdict.

## Workflow

1. **Lock the review scope:** Identify the target branch diff (`git diff <base>...HEAD`), PR, or changed file set.
2. **Gather full context:** Collect the diff and full contents of changed files so both reviewers inspect real code without guessing.
3. **Launch both independent review tracks in parallel** (never self-review; use independent read-only reviewers):
   - **Track 1 — Security & Correctness:** Apply [thermo-nuclear-review](../thermo-nuclear-review/SKILL.md) to catch bugs, breaking changes, security vulnerabilities, devex regressions, and feature-gate leaks.
   - **Track 2 — Code Quality & Maintainability:** Apply [thermo-nuclear-code-quality-review](../thermo-nuclear-code-quality-review/SKILL.md) to catch structural regressions, 1k-line file sprawl, spaghetti branching, boundary leaks, and missed simplifications.
4. **Pass identical evidence:** Give both tracks the exact same scoped diff and file context, requiring prioritized findings with `file:line` citations and concrete evidence.
5. **Synthesize the verdict:**
   - Lead with blocking findings first, deduplicated across both tracks.
   - Weight findings flagged independently by both reviewers higher.
   - Resolve disagreements transparently with concrete code evidence.
   - Produce a concise unified verdict (`pass` with 0 blockers vs `blocking` with exact fix list) and note any remaining open uncertainty.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
