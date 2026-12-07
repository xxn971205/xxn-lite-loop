---
name: how
description: "Use for \"how does X work\", code walkthroughs before changing something, and placement / ownership / layering questions (\"where should this live\", \"which package owns this\", \"is this the right layer\"). Explains subsystem architecture, runtime flow, and onboarding mental models. Use why for motivation."
---

# How

Explore the codebase to answer "how does X work?" questions before proposing or making changes.

If the scope is ambiguous, state your interpretation clearly and explore so the caller can redirect if needed.

## 1. Explain

Use a read-only exploration pass (or a single read-only explorer subagent if available) that traces the subsystem and explains it in one cohesive pass:

- Trace real entry points, data flow, state ownership, module boundaries, and runtime control flow.
- Cite concrete `file:line` references for every claim; never guess or invent call sites.
- Write for an experienced engineer unfamiliar with this area so they walk away with a solid mental model and know where new logic belongs and which layer owns each invariant.

## 2. Present

Present the architectural walkthrough concisely with clear ownership, runtime flow, and layering answers. Preserve concrete evidence and distinguish observed code paths from any inference.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
