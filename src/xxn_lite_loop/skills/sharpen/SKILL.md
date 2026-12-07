---
name: sharpen
description: "Make a task deeper rather than bigger by identifying raw evidence, specialist methods, and external falsifiable criteria, then rewriting the task brief."
---

# Sharpen

Produce a deeper version of a task, not a bigger one. Before rewriting the task or specification, establish four concrete things:

1. **What a top specialist would do that is not yet asked for.** Identify the decisive rigor, measurement, or invariant check missing from the current brief.
2. **The rawest source material to start from.** Name the primary logs, traces, source code, schemas, or live artifacts to inspect directly instead of relying on pre-digested summaries.
3. **Specific methods and tools.** Name the exact analytical techniques, probes, or harnesses suited to this problem.
4. **External proof criteria.** State what — other than the author's or reviewer's subjective opinion — will objectively prove the result is right.

## Rewritten Brief

Rewrite the task brief to ask for exactly those four elements:

- Instruct the implementer to prototype or run read-only experiments for any technical choice an experiment can settle, and recommend an option based on observed evidence.
- Explicitly isolate product or preference choices that no experiment can settle so the human owner can decide them cleanly.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
