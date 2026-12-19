# Third-Party Notices

`src/xxn_lite_loop/skills/` bundles 25 host-neutral, model-neutral auxiliary skills adapted from MIT-licensed upstream work across three upstream sources. The full license texts and copyright notices travel beside this file.

## Upstream Sources and License Mapping

| Upstream Source | Copyright | License File | Bundled Skills |
| --- | --- | --- | --- |
| [cursor/plugins/pstack](https://github.com/cursor/plugins) & [pstack-claude](https://github.com/michael-denyer/pstack-claude) | Copyright (c) 2026 Lauren Tan; Copyright (c) 2026 Michael Denyer | [LICENSE](LICENSE) | `how`, `why`, `reframe`, `sharpen`, `blast-radius`, `architect`, `figure-it-out`, `arena`, `interrogate`, `tdd`, `no-comments`, `create-verification-skill`, `recall`, `reflect`, `bro`, `ketchup`, `benchmark-checklist`, `unslop`, `technical-writing` |
| [cursor/plugins/cursor-team-kit](https://github.com/cursor/plugins) | Copyright (c) 2026 Cursor | [LICENSE-cursor-team-kit](LICENSE-cursor-team-kit) | `deslop`, `fix-merge-conflicts`, `make-pr-easy-to-review` |
| [cursor/plugins/thermos](https://github.com/cursor/plugins) | Copyright (c) 2026 Cursor | [LICENSE-thermos](LICENSE-thermos) | `thermo-nuclear-review`, `thermo-nuclear-code-quality-review`, `thermos` |

## Per-Skill Provenance

### 1. pstack / pstack-claude Derivatives (`LICENSE`, 19 skills)

- `how` — codebase architecture & runtime flow walkthrough
- `why` — historical design rationale & decision provenance from commits/PRs/records
- `reframe` — domain vocabulary alignment & problem disambiguation
- `sharpen` — deepening tasks with raw evidence and falsifiable external criteria
- `blast-radius` — cross-boundary impact analysis & live proof of safety facts
- `architect` — contract, type, signature, and module boundary design
- `figure-it-out` — auditable multi-phase experimental playbook design
- `arena` — isolated multi-candidate exploration, cross-judging, and synthesis
- `interrogate` — adversarial stress-testing where only run-proven findings survive
- `tdd` — focused failing-first regression test workflow
- `no-comments` — comment & suppression audit (incorporates the `comment-sicko` reviewer rubric from pstack)
- `create-verification-skill` — repository-specific user-POV verification skill and feature map generator (including `references/feature-map-example/`)
- `recall` — working-context reconstruction across Loop Git ledgers and shared project records
- `reflect` — session and ledger mining for durable structural improvements
- `bro` — plain-language restatement without technical jargon
- `ketchup` — plain-language progress catch-up and actionable decision brief
- `benchmark-checklist` — measurement validity and reproducibility
- `unslop` — plain language and removal of unsupported claims
- `technical-writing` — task-oriented documentation and review guidance

### 2. cursor-team-kit Derivatives (`LICENSE-cursor-team-kit`, 3 skills)

- `deslop` — diff-scoped removal of unnecessary code slop while preserving behavior
- `fix-merge-conflicts` — non-interactive merge conflict resolution, intent verification, and build/test validation
- `make-pr-easy-to-review` — non-behavioral PR reviewability cleanup and reviewer guidance

### 3. thermos Derivatives (`LICENSE-thermos`, 3 skills)

- `thermo-nuclear-review` — diff-scoped security, correctness, devex, and feature-gate audit (incorporates the `thermo-nuclear-review-subagent` rubric)
- `thermo-nuclear-code-quality-review` — strict maintainability, structure, 1k-line, and anti-spaghetti audit (incorporates the `thermo-nuclear-code-quality-review-subagent` rubric)
- `thermos` — parallel dual-track execution and synthesis of `thermo-nuclear-review` and `thermo-nuclear-code-quality-review`

## Adaptations in `xxn-lite-loop`

All 25 bundled skills have been adapted under the same MIT license terms to remove host-specific tool tables, runtime-specific scripts, and fixed model/effort bindings, and to enforce Loop session guardrails (subagents never write to Git and never send external messages).

## Loop-Native Skills Attribution

- `xxn-lite-loop-help` (bundled separately as an original `xxn-lite-loop` read-only guide skill) acknowledges inspiration from the read-only guide concept of `poteto-help` in `pstack`.
- `xxn-lite-loop-retro` is an original read-only retrospective skill bundled with xxn-lite-loop.
