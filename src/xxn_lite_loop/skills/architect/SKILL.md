---
name: architect
description: "Sketch types, signatures, and module structure before writing code, then keep the contract honest while implementation fills in. Use for non-trivial work where jumping straight to code would lock in the wrong shape."
---

# Architect

Before writing implementation code, design the shape deliberately so invariants are structural rather than bolted on later:

1. **Trace every affected system.** Map all callers, state owners, persisted formats, and cross-module or cross-repository boundaries the change touches.
2. **Sketch two distinct shapes.** Lay out concrete types, function signatures, data ownership, and module boundaries for at least two genuine alternatives (not cosmetic variations of one design).
3. **Select the cleanest boundary.** Pick the shape where:
   - each piece of state has a single clear owner,
   - each operation has one canonical path,
   - illegal states are unrepresentable at the boundary, and
   - callers need to know the least about internals.
   Redesign from first principles rather than layering another patch when workarounds repeat.
4. **Escalate contested or high-risk designs.** For large, ambiguous, or contested designs, run `arena` to compare independent proposals and `interrogate` to stress-test the chosen design before freezing it.
5. **Keep the sketch honest during delivery.** Before closing each implementation unit or handing its contract to the next stage, compare actual deviations against the saved sketch and rationale. When the owner or review process accepts a change, update the affected parts of the sketch and record who accepted it. Keep unaccepted changes and unresolved disagreements visible; never rewrite the sketch retroactively merely to rationalize what was coded.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
