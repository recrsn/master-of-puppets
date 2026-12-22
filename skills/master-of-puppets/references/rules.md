# Rules

Standing rules are externalized in `${MOP_STATE_DIR:-$HOME/.local/state/master-of-puppets}/rules/` (`scripts/rules.ts`) across three scopes — **fleet** (`FLEET.md`), **machine** (`machine.md`), and **repo** (`repos/<owner--repo>.md`) — so workflow order, approval gates, cadences, reporting preferences, and optional tool integrations can change without editing skills. Explicit user instructions always take precedence.

## Single-writer sync

- **Fleet (`FLEET.md`) and repo (`repos/<owner--repo>.md`) rules** have one authoritative primary host and sync to other machines by SCP (`rules.ts sync`). Never copy `machine.md` — machine rules stay host-local.
- Configure multi-machine hosts in `${MOP_STATE_DIR}/rules/sync.json` (`role: "primary" | "replica"`, `primary`, optional `peers`, `replicaWriteMode: "forward" | "refuse"`). On a replica, `rules.ts add` and `rules.ts retire` for `fleet`/`repo` scopes forward the edit to the primary over SSH and immediately SCP-pull back (or refuse cleanly if configured to refuse / primary is unreachable) — never two-way merge. On the primary, `peers` auto-push after `fleet`/`repo` edits; pull-only replicas run `rules.ts sync` automatically via a host scheduler (e.g. LaunchAgent or cron).

## Conduct

- Act within standing authorization for local checks, read-only production queries, assigning fixes to owners, and cleaning up your own processes. Ask when an action needs new authority or a human decision.
- Do an approved action as the user asked — don't tack on unrequested steps. If an extra step seems wise, offer it before acting.
- Prefer fix tasks over investigations when two needs tie.
- When multiple coordinators run on one machine, follow [multi-coordinator.md](multi-coordinator.md).

## PR invariants

Exact PR, build, verification, push, CI, hosted-review, approval-gate, and merge/auto-merge policies live in `rules/FLEET.md`, `rules/machine.md`, and `rules/repos/<owner--repo>.md`. Across all repos:

1. **Right-sized checks:** run the smallest checks covering changed behavior and affected boundaries. Reuse passing evidence for unchanged code (e.g. mechanical merge/formatter churn). Add a concrete regression test for reproducible bugs; skip redundant tests that just restate config literals.
2. **Honest evidence:** keep unit/mock results separate from real E2E; distinguish auto-merge enabled, queued, and `MERGED`.
3. **Real blockers:** verify each review finding against source before fixing or explaining; before calling a CI failure unrelated, identify the exact job, commit, test, and first causal error.
4. **Git hygiene:** ordinary push; `--force-with-lease` only when history must be replaced. Never weaken tests, bypass hooks, or rerun flakes to green.

## Scope and limits in a change

For each new cap, budget, fence, or gate, cite a concrete platform/API constraint, measured production failure, or explicit user requirement. Verifiers reject unsupported limits, shadow flags, custom allowlists duplicating OS/sandbox isolation, and defensive branches for impossible states. Keep incident fixes scoped to the defect; propose unrelated policy changes separately.
