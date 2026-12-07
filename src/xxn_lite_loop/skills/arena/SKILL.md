---
name: arena
description: "Run N independent parallel candidates on the same task in isolated workspaces, cross-judge them against an explicit rubric, pick a base, and graft the strongest ideas from losing candidates."
---

# Arena

Use when one attempt at a non-trivial design, spike, or implementation could lock in the wrong shape, or when multiple competing routes need side-by-side empirical comparison.

## Phase A: Frame

Every candidate receives the exact same contract:

1. **Define the artifact:** State clearly what each candidate must produce.
2. **Write the rubric:** Define 3 to 6 concrete, gradeable criteria for success on *this* task. The rubric is for evaluation in Phase C/D; candidates see only the task brief.
3. **Isolate workspaces:** Give each candidate its own isolated workspace (a dedicated read-only scratch directory such as `/tmp/arena-<slug>/candidate-<n>/` or a disposable temporary worktree) so candidates never share mutable state and never pollute business branches.
4. **Select independent runners:** Launch at least two independent parallel workers (prefer diverse perspectives or independent fresh contexts when the host supports it).

## Phase B: Fan Out

Launch all candidates in parallel with identical inputs: the task brief, shared read-only grounding paths, and each candidate's isolated output path. Require every candidate to deliver both the artifact and a brief rationale listing alternatives considered and rejected.

If a candidate fails or produces no output, continue with the remaining candidates and note the dropout explicitly.

## Phase C: Cross-Judge

Once candidates finish, assign an independent read-only judge (separate from the candidates) to score each candidate by anonymized label against every rubric criterion and recommend a base. If no independent judge can be launched, state clearly that cross-judging was skipped.

## Phase D: Pick a Base

Read every candidate end to end before choosing. Score each criterion by criterion rather than on vague feel, and compare your scores with the independent judge. Agreement confirms the choice; disagreement exposes bias or rubric ambiguity—inspect both rationales before deciding.

Prefer the base that a future maintainer can extend cleanly without breaking invariants. When two candidates tie, choose the cleaner boundary and smaller surface area.

## Phase E: Graft

Inspect each losing candidate for 1 or 2 genuinely superior ideas worth porting into the chosen base. Integrate each graft by hand so the final artifact stays coherent under one mental model—never paste incompatible pieces mechanically.

If candidates converge on the same shape, note the consensus and skip grafting. If they wildly diverge, Phase A was under-specified—reframe and rerun rather than averaging incompatible designs.

## Phase F: Verify

Verify the synthesized result on the real artifact. If verification exposes a defect missed during comparison, trace whether Phase A lacked a constraint or a losing candidate had already solved it, and fix at the root rather than papering over it.

## Output

Deliver one synthesized artifact plus a concise synthesis note covering: chosen base and rationale, cross-judge verdict (or why skipped), each graft and its source candidate, rejected ideas and why, any convergence or dropouts, and the verification result.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
