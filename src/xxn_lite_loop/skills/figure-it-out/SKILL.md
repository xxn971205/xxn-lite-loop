---
name: figure-it-out
description: "Design an auditable, hypothesis-driven playbook for large migrations, ambitious multi-part changes, or empirical explorations where no narrow checklist fits."
---

# Figure It Out

When a task has real uncertainty and matches no fixed checklist, design the workflow before writing production code. The upfront deliverable is an auditable sequence of phases that scales rigor to risk, tests hypotheses on real artifacts, and leaves a clear decision trail.

## Phase A: Frame

Ground in reality before committing. Do not start executing until you can state:

- **Falsifiable definition of done:** Concrete observable criteria that prove completion on the real artifact.
- **Quantified scope:** Rough units, effort, and concrete blockers surfaced during grounding.
- **External gates:** Every soak, approval, or environment dependency later units rely on; turn any parked gate into an owned unit with a local stand-in rather than a footnote.
- **Rigor level (biased high):** One-way doors and high blast-radius changes demand stricter gates and artifacts; reversible low-stakes steps stay lean. Rigor means gates and evidence, not "try harder".

Present the framing and tradeoffs at a single checkpoint before committing to a long run.

## Phase B: Design the Workflow

Decompose into small, independently verifiable units ordered riskiest-unknown-first. Build scaffolding and verification before features:

- **Verification harness first:** Capture the pre-change baseline so every gate reads as `old value vs new value`.
- **Prove the gate itself:** A gate only counts once its first run shows what it bound to, how many checks ran vs expected, each step's exit code, and a planted failure turning it red.
- **Shape one-way doors once:** Use `architect` (and `arena` when routes genuinely compete) for irreversible design choices; skip extra design rounds for concrete mechanical steps.
- **Isolate parallel work:** Fan out only along clean seams, giving each worker an isolated worktree or temp directory (never sharing mutable branches or state). List shared runtime resources (stores, databases, ports, virtualenvs) and separate them per worker before adding locks.
- **Write the phase plan down:** Keep each phase and its exit criterion visible for review.

## Phase C: Run the Hypothesis Loop

Treat each unit as an experiment: state the hypothesis, apply the smallest change, measure against the predicate on the real artifact, keep it if it advances, revert if it does not. Verify each unit before starting the next.

- Inspect real artifacts rather than trusting self-reports. When something passes suspiciously easily, audit the measurement harness first.
- Pair delegated execution with an independent check. If a gate itself is faulty, fix the gate in its own explicit change instead of working around it.
- Record verdicts honestly as `VERIFIED`, `NOT VERIFIED`, or `INCONCLUSIVE` (`INCONCLUSIVE` is never a pass).

## Phase D: Keep an Audit Trail

Log every meaningful decision as each step lands (what changed, why, evidence observed, outcome) so a reviewer can audit the reasoning alongside the diff after stepping away.

## Phase E: Verify End-to-End and Encode Lessons

Validate the complete result against the Phase A predicate on the real system, not only the harness. Convert any recurring failure mode or manual correction into a structural gate, lint rule, check, or script.

## Output

Deliver the workflow plan, chosen rigor level and rationale, decision trail location, verification status against the predicate, and any remaining open items.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
