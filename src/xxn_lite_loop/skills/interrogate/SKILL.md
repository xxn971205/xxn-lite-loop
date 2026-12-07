---
name: interrogate
description: "Adversarial stress-test of a change or design where independent reviewers try to break it and only findings proven by an actual run survive."
---

# Interrogate

Run adversarial stress-testing against a change, diff, or design. A finding survives **only** when a real execution proves it. Report verified findings; do not apply fixes during interrogation.

## 1. Frame

1. **Lock the scope:** Use the files, PR, design document, or branch diff named by the caller (default: diff from merge base with the base branch through the current working tree).
2. **Restate the intent:** Summarize the intended behavior, constraints, and non-goals in your own words from the specification, commits, and diff. Clarify with the caller if the intent is ambiguous.

## 2. Fan Out

Launch independent adversarial reviewers in parallel, each in its own isolated copy or temporary worktree (including any uncommitted in-scope changes so every reviewer tests the exact target without polluting business branches). Give each adversary the scope, the restated intent, and this brief:

> Try to break this change or design. Prove every finding with a real run against the actual code—such as a failing test, a minimal reproduction script, or exact command output showing wrong behavior. For a design or plan, run a targeted probe or prototype against the current codebase. Keep reproduction artifacts inside your own isolated workspace. Report each finding with a title, the exact command run, the actual output observed, and the output required by the intent. Omit anything you did not execute (no speculative style, naming, or "might break later" complaints). Reporting zero findings is a valid result.

## 3. Verify

Independently rerun the exact reproduction command for every reported finding:

- **Keep** a finding only when the rerun reproduces the failure AND the failure genuinely violates the stated intent or contract.
- **Drop** unverified, irreproducible, out-of-scope, or non-breaking claims, recording why each was dropped.
- **Deduplicate** findings that share a single root cause, crediting every adversary that surfaced it.

Unlike `arena`, do not pick a single winning reviewer—adversaries find different failure modes, so keep the union of all verified findings.

## 4. Output

- **Intent:** Restated goal and contract.
- **Verified findings:** For each surviving finding, include root cause, exact command, observed output, how it breaks the intent, and which reviewer(s) found it. State `no verified findings` if none survive.
- **Dropped claims:** Count of dropped findings per reviewer and brief reasons.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
