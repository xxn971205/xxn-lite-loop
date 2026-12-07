---
name: blast-radius
description: "Find what a change could break somewhere else before it ships, beyond the diff, and prove the one fact it is safe because of by running real code instead of writing it up."
---

# Blast Radius

Find what a change breaks somewhere else before it ships. Run this before design — not only before merging — whenever a brief asserts something about existing code (for example, "make endpoint X public" or "X already handles Y"): treat the assertion as a hypothesis, and let a real consumer census decide the design.

Companion to `how` and `why`: `how` tells you what the code does, `why` tells you why it is shaped that way, and `blast-radius` tells you what breaks elsewhere. Listing direct callers is not the job; grep finds those in a second. The job is finding the breakage grep will not show you.

## Do Not Trust Your Own Writeup

A blast-radius writeup that sounds convincing is worthless on its own. Find the one or two facts the entire change's safety depends on, and prove them by running real code.

### Proof Ladder

For each safety-critical fact, push it as far down this ladder as is cheap, and state explicitly where you stopped:

1. **Asserted.** You claimed it. Worthless on its own.
2. **Cited.** You pointed at a real `file:line` or the pinned dependency's source.
3. **Traced.** You walked the failure path step by step and showed it cannot reach.
4. **Executed.** A targeted script or test imported and ran the real code and fails loudly if the assumption breaks.
5. **Reproduced live.** Verified against the running application or environment.

Step 4 is usually a small, self-contained script or test calling the exact code path you worry about.

## Steps

1. **Read the full change.** Inspect the diff, added/changed/deleted symbols, and implicit behavior shifts not spelled out in the diff.
2. **Identify the load-bearing safety fact.** Most risky-looking changes are safe because of a single core invariant. Spend effort proving or disproving that invariant rather than padding a long list of speculative maybes.
3. **Look where grep stops.** Read pinned library source and local patches, check lifecycle and teardown timing, and trace cross-boundary contracts: JSON payloads, DB columns, wire formats, feature flags, config schemas, another service reading the same data, and code several hops downstream.
4. **Be honest about each risk.** Estimate real likelihood and real impact. Separate confirmed risks from areas you checked and cleared. Cite real `file:line`; a search returning nothing is still a finding; never invent a caller or API.
5. **Prove the core fact.** Run a real check or minimal reproduction script and record the exact output.
6. **Scale up for wide changes.** For high-impact or cross-repo changes, run independent reviewers in parallel (as in `arena`) and merge their findings.

## Output

- **What it does:** Actual behavioral change, including non-obvious side effects.
- **Load-bearing safety fact:** State the fact, the proof ladder level reached, and the proof output (or mark `unproven`).
- **Confirmed risks:** Failure mechanism, `file:line`, likelihood, impact, and verification command/output.
- **Cleared areas:** What you checked and why it is safe.
- **Before merging:** Cheapest test or repro script that locks down the real failure mode.

Keep prose concise, cite real code, and strip private context before any external sharing.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
