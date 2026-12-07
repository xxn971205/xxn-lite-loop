---
name: ketchup
description: "Catch the user up on what changed since their last message in plain language and small visuals, listing every pending decision with everything needed to decide from the reply alone."
---

# Ketchup

Catch the user up on what changed since their last message, explaining what each change means for them rather than merely stating status. Then list every decision waiting on them so they can decide from this reply alone. Assume they remember their last message and nothing after it.

Use the voice of [bro](../bro/SKILL.md) (plain words, short sentences, no jargon): state what changed for the user instead of how it was implemented. Omit commit hashes, file paths, raw commands, build numbers, and test counts unless needed for action. Name each PR, branch, or task in terms the user recognizes.

## 1. Gather What Changed (Read-Only)

Keep this turn strictly read-only: do not modify code, launch builds, or send external messages. Check the current state of every relevant PR, CI run, demand, or worker report, verify every number against its real source, and note any corrections.

An **action item** is a decision or step only the human owner can take (product choice, approval, irreversible action, or missing access). Include any item still waiting on them from earlier turns; exclude work the agent can finish independently. Never invent filler action items.

For each action item, collect: its link/ID, what changes for users, evidence behind your recommendation, its risk, and your recommendation (write `unknown` if a required fact is missing; omit links you do not have).

## 2. Write the Reply

Spend words on decisions rather than narrative. Keep the "what happened" summary concise (under ~100 words when feasible), excluding internal steps that changed nothing for the user, and never drop or collapse action items to stay short.

1. **Opening line:** One short sentence naming what waits on the user (or stating nothing waits). If nothing changed and nothing waits, say so and stop.
2. **What happened:** Place any existing visuals/screenshots/diagrams first, followed by one plain-language bullet per user goal stating the outcome and real state (never mark something done if it still waits on the user). Follow with at most three short lines that change what the user must know, plus one line naming remaining work you can finish yourself.
3. **Action items:** State the exact decision required (merge, approve, pick), your recommendation, and the relevant PR/issue reference:
   - **Single-item call:** One bullet with the call, recommendation, user impact, evidence, and risk.
   - **Shared call across multiple items:** State the call and recommendation once, then list each item riskiest-first (highlighting only per-item differences and explicit risks, even when low).
   - **Choice between options:** List every option weighed with its concrete upside, cost, and current state.

## 3. Small Visuals

Use a small visual (existing screenshot, rendered chart, or concise Mermaid diagram with at most 6 boxes and short plain labels) only when structure, flow, or side-by-side options are clearer visually than in prose. Never fabricate numbers or draw fake screens, and never duplicate facts across text and visuals.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
