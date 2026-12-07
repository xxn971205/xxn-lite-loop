---
name: thermo-nuclear-review
description: "Comprehensive diff-scoped security, correctness, breaking-change, devex, and feature-gate audit performed by an independent reviewer."
---

# Thermo-Nuclear Review

Perform an exhaustive, independent security and correctness audit of a branch or PR diff. Treat nothing as assumed; trace side effects end to end before reporting.

## Independent Reviewer Setup

- Run as an independent review pass (author must not self-approve). Gather `git diff <base>...HEAD` plus full contents of changed files so the reviewer evaluates real context without guessing.
- Finish the independent fresh-eyes audit **before** reading existing PR/MR review threads.

## Scope

- Report **only** issues introduced or exposed by code ADDED or MODIFIED in this diff.
- Trace cross-package and cross-module side effects thoroughly, but do **not** report unrelated pre-existing defects in untouched code.

## Audit Guidelines

### 1. Breaking Functionality
Trace cross-module dependencies, shared state, serialization contracts, error semantics, and downstream consumers to uncover subtle regressions triggered by seemingly local edits.

### 2. Breaking Developer Experience (Devex)
Catch changes that break how engineers build, test, or run the project locally, including:
- Changing secret loading locations or formats.
- Renaming or adding required environment variables.
- Remapping ports or local networking assumptions.
- Requiring new mandatory manual setup steps outside the normal workflow.

### 3. Feature-Gate Leaks
Verify that gated, internal, or staged capabilities cannot leak through bypass routes, missing guards, fallback branches, or unguarded endpoints.

### 4. Intended Breakage
If a risky change is the explicit, tightly scoped intent of the PR (for example removing a legacy flag), do not waste review cycles re-reporting the intended behavior—unless the author clearly missed severe secondary impacts or left dangerous scope unguarded.

### 5. Honest Priority Calibration (No Over-Reporting)
Never inflate minor nits to High/Blocking severity. Trace every suspected defect end to end across caller and callee code to gain full conviction before reporting.

## Post-Audit PR Discussion Check

Only **after** completing the independent audit, if medium-or-higher findings exist and a PR/MR is open, read PR/MR discussion threads via read-only `gh` or `glab` commands. Validate, deduplicate, and attribute any valid issues raised by humans or automated reviewers.

## Critical Rules

- **Never report unfinished research:** If you have access to the calling or backend code, check it directly instead of writing "broken unless handled elsewhere."
- Structure the final report by priority (`Blocking` / `High` / `Medium` / `Low`) with exact `file:line` citations, reproduction or trace evidence, and concrete fixes.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
