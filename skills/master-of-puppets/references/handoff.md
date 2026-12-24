# Handoff

A handoff transfers ownership of a long-running role or active task to a fresh session so one session owns each item at all times and threads stay lean.

## When a handoff starts

- **Weekly successor rotation (default: every 7 days, overridable in `rules/FLEET.md`):** every long-running fleet thread — standing workstreams (`puppet`), long-running `goal`s, long-running `scout`s, `governor`, `master`, `helper`, and thread-based `coordinator`s — rotates to a fresh successor on the configured cadence from thread creation to keep context lean and avoid performance degradation.
- **Explicit user request:** the user asks to hand off a task or role.
- **Multi-coordinator transfer:** a `HANDOFF` reply to a peer coordinator's `WORK REQUEST` ([multi-coordinator.md](multi-coordinator.md)).

A stale-looking coordinator, idle thread, or unquoted peer claim never starts a handoff on its own.

## Weekly successor rotation

1. **Wait for a clean boundary:** finish the active turn, tick, or in-flight subagent; push all commits and leave the worktree clean.
2. **Write a compact handoff note** at `${MOP_STATE_DIR:-$HOME/.local/state/master-of-puppets}/handoffs/<slug>/HANDOFF.md` (or via `scripts/memory.ts`) with: open PRs/SHAs, active watches, pending approvals/holds, recurring schedule IDs, cursor/state paths, and the immediate next step. Never keep the only copy inside a worktree.
3. **Launch and cut over:** start the fresh successor with the same role skill, project/worktree, and handoff note path. Update live routes before retiring the predecessor:
   - **Puppets, goals, scouts, helpers:** update `coord.py puppet upsert` and `~/.t3/workflows/mop/ROUTING.md`, re-link active PR watches on the successor, and disable the predecessor's recurring schedule once the successor confirms its own (keep canonical scout names so `memory.ts` cursors carry over).
   - **Master, governor, thread coordinators:** update `local.json` / `ROUTE.md` / peer routes and notify peers of the new thread ID.
   - **Kickoff refusal:** if a successor refuses to self-enroll or arm a recurring schedule from an agent-originated launch, keep the predecessor active until the successor confirms takeover (either ask the user for one confirmation turn or use a model that accepts authorized kickoffs).
4. **Retire the predecessor (`n-2` archival retention):** once the successor (`n`) confirms takeover, settle the immediate predecessor (`n-1`) so no duplicate ticks or split ownership remain while keeping `n-1` unarchived for quick reference. During routine hygiene passes, Governor automatically **archives `n-2` (and older) generation recycled threads** — as well as **settled finished delegated child threads** still holding worktrees — so the host can reclaim their worktrees cleanly instead of holding them indefinitely (never archive `n`, `n-1`, or any thread with open PRs or unpushed work).

## Task handoff checklist

**Sender:**
1. Push every commit (`local HEAD == remote`, tree clean) and stop any local servers you started.
2. Write `${MOP_STATE_DIR:-$HOME/.local/state/master-of-puppets}/handoffs/<task-slug>/HANDOFF.md` with: PRs/branch/HEAD, worktree path, current CI/review state, active user decisions/holds, verification done, owned external resources, and "Done when".
3. Transfer PR watches cleanly (`unwatch_pull_request` on the outgoing thread once the successor takes over).

**Successor:**
1. Read the handoff note first and verify live PR/branch state (`gh pr view`).
2. Reuse the worktree only when staying on the same tool; across tools (e.g. Claude ↔ Codex), create a fresh worktree from `origin/<branch>`.
3. Re-link/watch active PRs and continue under the recorded user decisions and holds.
