---
name: create-verification-skill
description: "Generate a repository-local verification skill and feature map that drives the real application the way a user does and captures repeatable proof artifacts."
---

# Create a Verification Skill

Every serious project needs a scripted, repeatable way to drive the real application and prove user-visible behavior: launch it cleanly, exercise features the way a user does, and preserve proof artifacts. Generate a project-local `verify` skill (for example under `.xxn-loop/verify/` or the repository's standard project skills directory) written for a cold agent reading it mid-task.

## 1. Interview the Repository First

Answer every question below directly from the codebase; ask the user only what cannot be observed:

- **Surface:** What does a user actually interact with—web UI, CLI/TUI, desktop app, HTTP API, mobile app, or library? Pick the primary surface and note secondary ones.
- **Run:** How does the application start locally? Prefer documented project commands (Makefile, package scripts, README). Record required ports, env vars, migrations, seed data, and auth setup.
- **Drive:** How can automation drive it reliably? Reuse existing test harnesses first (Playwright/Cypress specs, PTY/expect helpers, curl scripts, debug ports) before introducing a new lightweight driver.
- **Observe:** What concrete evidence can be captured—screenshots, accessibility snapshots, terminal transcripts, HTTP responses, logs, exit codes, or database state?
- **Isolate:** Can two verification runs execute concurrently using isolated ports and disposable data directories? If not, state that limitation explicitly and refuse to double-drive a shared live instance.

If the checkout fails to build or start as-is, fix or precisely report the broken baseline before writing the skill.

## 2. Generate the Project Verification Skill (`SKILL.md`)

Write `SKILL.md` with YAML frontmatter (`name: verify` and a concise `description` naming the app, surface, and trigger) and concrete, placeholder-free sections:

- **Launch:** Exact startup command and an unambiguous readiness signal (usable state from an empty data directory, including migrations/seeding—not merely a live port). Include teardown. For short-lived CLIs/TUIs, show the one-time build command and per-run isolated invocation.
- **Doctor:** One read-only preflight check confirming the target instance is healthy, running the expected build, using the expected port/data dir, and validly authenticated.
- **Drive:** Exact harness recipes using real commands and stable handles from this repository (ARIA roles/names, data attributes, explicit CLI flags, route paths) rather than brittle coordinates or tab order.
- **Evidence:** Exact artifact locations and proof standards: exercise the real user path (not internal setters), capture both the user action and resulting state, verify persisted side effects via a second read-only view, and mock only at true external boundaries. For dry-run modes, verify empirically what is actually skipped.
- **Cleanup:** Tear down only processes and scratch directories created by this run (never kill globally by process name) while preserving proof artifacts intact.
- **Helpers:** Make any bundled helper script executable and document its exact invocation in `SKILL.md`.

## 3. Seed the Feature Map

Create a `features/README.md` index plus one file per top user-facing feature (start with the 3–5 highest-value flows). Follow the exact structure in [references/feature-map-example/README.md](references/feature-map-example/README.md), using four H2 sections per feature file: `Sub-features`, `How to get to it (user POV)`, `Driving it with <harness>`, and `Gotchas`.

If seed data lacks a precondition a user journey requires, report failure and record the gap under `Gotchas`—never weaken the journey to force a pass.

## 4. Prove the Generated Skill End to End

Before handing over or opening the dedicated PR:

1. Execute the generated skill verbatim once: launch -> doctor -> drive at least one mapped feature -> capture proof -> cleanup.
2. Confirm after cleanup that proof artifacts still exist at the documented path and no stray processes or ports remain.
3. Run cleanup after failed iterations too.
4. If validated against a local stand-in (container or mock stack), explicitly list every setup difference that remains unverified on the real target environment.

## 5. Keep the Feature Map Honest Over Time

Recommend a periodic audit whenever major user-facing routes, commands, or flows change so the feature map and driver recipes stay faithful to real repository behavior.

## Loop Session Guardrail

In a Loop session, subagents must never write to Git and must never send external messages (在 Loop 会话内，子代理严禁写 Git、严禁对外发消息).
