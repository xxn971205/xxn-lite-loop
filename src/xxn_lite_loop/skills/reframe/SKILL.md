---
name: reframe
description: "Teach the expert domain terms for what is being built, borrow concepts from neighboring fields that solved the same shape of problem, and rewrite the problem statement with precise vocabulary."
---

# Reframe

Clarify and disambiguate a problem statement by grounding it in precise domain vocabulary. Start from the actual files, code, and original wording, not from a vague summary.

If the description could name more than one problem, first list the two or three candidate problems it could be, each with the term that names it and the observable sign that tells it apart from the others. Then teach the vocabulary for the most likely one and explain why you picked it.

## Steps

1. **Core terms (8 to 12, ranked by design impact).** For each term, provide:
   - The term and its meaning in one plain sentence.
   - The exact part of the description or codebase it names.
   - One real project, paper, or system that uses the term that way (verify every citation or reference; drop any citation you cannot confirm).
   - What concrete constraint or design question the term unlocks.
2. **Neighboring fields (2 to 3).** Identify adjacent domains that solved the same shape of problem under different names. For each, state what carries over, where the analogy breaks down, and which terms transfer cleanly.
3. **Blind spots.** Name the critical concerns the original description left unmentioned but must decide before implementation.
4. **Rewritten statement.** Rewrite the problem description concisely using the clarified terms, with no filler.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
