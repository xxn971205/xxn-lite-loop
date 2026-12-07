---
name: tdd
description: "Focused failing-first regression test workflow for bug fixes or targeted contract changes with a clear, cheap local test path."
---

# TDD Bug Fix

When fixing a bug or locking down a contract with a clear, cheap local test path, make the broken behavior executable before editing production code. The goal is a focused regression test that fails for the exact defect before the fix and passes after it.

Do not force an artificial test when impractical. If adding a test requires heavy infrastructure, brittle mocks, production-only state, or sweeping fixture churn for a tiny fix, use the closest executable verification instead.

## Workflow

1. **Understand the failure.** Identify intended behavior, actual behavior, affected code path, and the smallest observable reproduction.
2. **Choose the narrowest executable check.** Prefer the existing unit, component, contract, or integration test suite closest to the failing path.
3. **Write the failing test first.** Add the smallest test that asserts observable intended behavior rather than mirroring internal implementation details.
4. **Run before fixing.** Confirm the test fails for the **intended** reason. Quote the actual failure content—not just the assertion line—because an import error, empty fixture, and the real bug all print red, and only the last proves the test measures the defect.
5. **Apply the minimal fix.** Make the smallest root-cause production change that satisfies the contract without disturbing unrelated behavior.
6. **Rerun and verify.** Confirm the new regression test and nearby checks pass.

## When a Failing Unit Test Is Impractical

Use the closest real executable check: a minimal reproduction script, CLI command output, log assertion, snapshot comparison, or targeted integration run. Prefer no new test over a brittle mock-heavy test that encodes implementation details or breaks on harmless refactors.

## Guardrails

- Never alter tests merely to match buggy behavior.
- Never weaken existing assertions unless the product contract genuinely changed and the reason is documented.
- Keep regression tests focused and deterministic; avoid unrelated fixture churn.

## Output

Report evidence rather than bare claims:
- Name the failing-before test or command and quote the trimmed failure output.
- Name the passing-after test command and nearby validation results.
- If failing-before proof was impractical, state why and report the regression check used instead.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
