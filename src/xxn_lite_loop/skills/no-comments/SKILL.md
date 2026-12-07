---
name: no-comments
description: "Run an independent strict comment and lint-suppression audit on scoped changes, remove unjustified comments and workarounds, and propose structural encodings for real constraints."
---

# No Comments

Audit scoped code changes with a fresh, ruthless eye for unnecessary comments, commented-out code, workaround justifications, and unsafe lint/type suppressions. Fix accepted findings at the root and encode genuine constraints in code, types, tests, or lint rules rather than prose.

## Scope

Use the caller's files or diff. Otherwise audit the branch diff against the base branch (default `main`), including uncommitted working-tree changes.

## Independent Comment-Audit Rubric

Delegate the initial audit to an independent reviewer (or perform a dedicated read-only audit pass) governed by these strict rules:

1. **Default verdict is delete.** Narration comments, section banners, commented-out dead code, and long workaround rationalizations are removed unless they clearly qualify under one of the five keep exceptions below:
   - Legal or license headers.
   - Non-obvious behavior forced by an external dependency, platform, vendor, or protocol that our codebase cannot reshape. (Surprises inside **our own** code are not exempt: remove the comment and flag the exact symbol `MUST KILL` for renaming, extraction, typing, or structural cleanup so the code is self-explanatory.)
   - Formatter directives (such as formatting ignores) and lint suppressions only when the rule is genuinely style-only or provably faulty.
   - Public API docstrings/doc comments defining an external contract.
   - Issue, RFC, or specification references explaining a constraint that code cannot express.
2. **Audit every lint and type suppression.** Inspect suppressions (`noqa`, `type: ignore`, `eslint-disable`, `@ts-ignore`, `@ts-expect-error`, etc.). If the suppressed rule catches real bugs, correctness flaws, or safety hazards, flag the guilty symbol `MUST KILL` rather than keeping the suppression.
3. **Verify `IMPORTANT` / `do not remove` / external-rule claims.** Trace nearby code and commit history (`why`). If a comment asserts an external dependency, platform, vendor, or protocol rule, verify it against the dependency's documentation or source code:
   - Confirmed for this code path -> keep under exception 2.
   - Refuted or applies to a different target -> delete and cite the refuting doc or source file.
   - Cannot verify or genuinely unsettled -> leave in place and mark `HOLD` with the claimed rule and where to check it.
4. **Audit only—never silently rewrite application logic during the audit pass.** Report touched files, deletion count, refuted external-rule kills with citations, `MUST KILL` refactor targets (one line each), `HOLD` items, and skipped exceptions.

## Execution Steps

1. **Run the independent comment audit** on the scoped diff using the rubric above.
2. **Verify the audit report.** Reject scope escapes, unauthorized application-code edits, deletions of protected exceptions, or misstated `MUST KILL` reasons. Keep valid `HOLD` items intact; restore wrongly deleted protected exceptions with explicit proof.
3. **Shape non-trivial fixes.** Resolve trivial accepted `MUST KILL` flags directly (delete dead paths, drop redundant parameters, use the canonical API). If multiple flags require structural reshaping, run `architect` once on the accepted set before editing.
4. **Apply minimal in-scope root-cause fixes.** Remove named workarounds without widening scope or bolting on symptom guards; report out-of-scope root causes as open items.
5. **Encode genuine constraints.** For constraint comments (`do not remove`, `must stay in sync`, etc.) about things we control, propose the cheapest in-scope type, runtime check, test, or lint rule; encode and delete when approved, otherwise record the unenforced constraint clearly.
6. **Report:** Deletion count, restored comments, `HOLD` items, accepted fixes, constraint encodings proposed/applied, and open out-of-scope work.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
