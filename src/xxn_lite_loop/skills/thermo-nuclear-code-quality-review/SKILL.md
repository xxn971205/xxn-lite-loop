---
name: thermo-nuclear-code-quality-review
description: "Strict independent maintainability review targeting structural simplification, 1k-line file sprawl, spaghetti branching, boundary leaks, and abstraction quality."
---

# Thermo-Nuclear Code Quality Review

Perform an unusually strict, independent maintainability audit focused on implementation architecture, modularity, abstraction hygiene, and long-term codebase health. Gather `git diff <base>...HEAD` and full contents of changed files, apply the rubric strictly to what the diff touches, and trace cross-file impact at module boundaries.

Above all, be **ambitious about structural simplification**. Actively hunt for "code judo" restructurings that preserve behavior while making the design dramatically smaller, simpler, and more direct.

## Non-Negotiable Standards

0. **Hunt for structural simplification ("code judo").** Do not stop at surface naming cleanup. Look for reframings that eliminate whole branches, modes, flags, or indirection layers altogether.
1. **Enforce the 1k-line file boundary.** Treat pushing any file from under 1,000 lines to over 1,000 lines as a presumptive blocker unless there is a compelling structural justification; prefer cohesive module decomposition first.
2. **Reject spaghetti-condition growth.** Treat ad-hoc special-case `if` branches bolted onto existing flows as design flaws, not style nits. Push state/policy into explicit models, tables, helpers, or dedicated modules.
3. **Prefer deleting complexity over rearranging it.** Never rubber-stamp "it works" code that leaves surrounding flows harder to trace or spreads the same complexity across extra wrappers.
4. **Prefer direct, boring, legible code over magic.** Flag thin pass-through wrappers, speculative generality, and brittle implicit conventions.
5. **Enforce explicit types and boundaries.** Question unnecessary casts, loose dicts/objects, redundant optionality, or silent fallbacks that hide broken invariants.
6. **Keep logic in its canonical layer.** Flag feature logic leaking into shared paths and bespoke helpers duplicating existing repository utilities.
7. **Flag avoidable orchestration brittleness.** Call out unnecessary sequential bottlenecks and non-atomic multi-step updates that can leave half-applied state.

## What to Escalate Aggressively

- Missed opportunities to delete whole categories of branching via a cleaner data model.
- Files pushed past 1,000 lines when clean decomposition is obvious.
- One-off booleans, nullable modes, or temporary branches bolted onto busy shared paths.
- Thin identity wrappers or abstractions that add indirection without reducing cognitive load.
- Copy-pasted logic or custom helpers duplicating canonical utilities.
- Feature checks leaking into general-purpose modules or cross-layer boundary violations.

## Preferred Remedies

- Delete unnecessary indirection layers rather than polishing them.
- Reframe state models so special-case conditionals disappear.
- Replace branching chains with typed models, tables, or explicit dispatchers.
- Extract pure functions, split oversized modules, and reuse canonical utilities.
- Separate orchestration from pure business logic and make related updates atomic.

## Output Expectations and Priority Order

Be direct, serious, and high-conviction—skip cosmetic nits when structural problems exist. Prioritize findings in order:

1. Structural code-quality regressions
2. Missed opportunities for dramatic simplification ("code judo")
3. Spaghetti / branching complexity growth
4. Boundary, abstraction, or type-contract weaknesses
5. File-size growth and decomposition issues
6. Modularity, layering, and duplication issues
7. Legibility and maintainability concerns

For large multi-subsystem audits, layer the deliverable cleanly: keep the top-level summary readable in one sitting (verdict, concise prose paragraphs per finding with `file:line` evidence, remediation order) and place deep command outputs or worked refactor sketches in companion detail files if needed.

## Approval Bar

Do not approve merely because tests pass. Treat as presumptive blockers unless clearly justified:
- Unnecessary incidental complexity where a simpler model is clearly available.
- Pushing a file past 1,000 lines without decomposition.
- Ad-hoc branching tangling an existing shared flow.
- Feature logic leaking into shared paths or duplicating canonical helpers.
- Unnecessary wrappers or weak type boundaries obscuring real invariants.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
