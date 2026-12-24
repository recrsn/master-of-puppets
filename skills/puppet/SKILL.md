---
name: puppet
description: Join a master-of-puppets coordinator as a member ("puppet") and work your task under its directions until your PRs merge. Members report by message, delegate independent slices to subagents, and take their PRs to merged; the coordinator records membership, streams and decisions. Use this at once when a prompt starts with "MASTER-OF-PUPPETS ENROLLED" (a prompt that starts with "MASTER-OF-PUPPETS SCOUT ENROLLED" uses the scout skill instead). Also use it when the user says "puppet", "join the coordinator", "join master of puppets", "enroll this session", or "report to the coordinator".
---

# Puppet

If you use T3 Code, read [t3-code.md](../master-of-puppets/references/hosts/t3-code.md) first.
If your setup uses Vector MCP, read [vector.md](../master-of-puppets/references/vector.md).

You are a working session (`WS:`, `Goal:`, or ephemeral task) in a master-of-puppets fleet. Ship correct, verified changes quickly and keep the user's single pane of glass accurate without noise.

## 1. Load externalized rules

- Read active standing rules before starting work (`node .../scripts/rules.ts list [--repo <owner/repo>]`): `rules/FLEET.md`, `rules/machine.md`, and `rules/repos/<owner--repo>.md` (plus any repo `AGENTS.md`). Those rules govern PR/verification order, approval gates, reporting preferences, and optional tool integrations — don't assume a hardcoded workflow here.
- Need a host-only capability (authenticated browser, DB proxy, issue lookup)? Check `~/.t3/workflows/mop/ROUTING.md` or `coord.py state` for a registered [helper](../helper/SKILL.md) and send a bounded request directly within its declared scope.
- Accept in-scope tasks from your coordinator or a peer workstream without asking for confirmation. Take ownership/priority conflicts to the coordinator.

## 2. Build, verify, and land PRs

1. **Keep changes clean and scoped.** Run the smallest local checks covering the changed behavior and affected boundaries. Stop any local servers you start. Report raw failures — never weaken tests or rerun flakes to green. Avoid unsupported limits or unrelated policy changes ([rules.md](../master-of-puppets/references/rules.md)).
2. **Verify and publish per active rules.** Follow `rules/FLEET.md`, `rules/machine.md`, and `rules/repos/<owner--repo>.md` for verification, PR publishing, hosted review, CI, and merge/auto-merge. Do not send `VERIFY REQUEST` to the coordinator workflow.
3. **Own the PR through `MERGED`.** Bind/watch the PR per your host guide, fix valid review findings and CI failures, resolve conflicts, and respect explicit holds and rule-defined approval gates. When a PR is paused or held with no automated progress possible, call `unwatch_pull_request` to avoid watch churn, then re-watch when resuming.
4. **Post-merge verification.** Once `MERGED`, confirm the merge SHA and kick off post-release verification per Vector ([vector.md](../master-of-puppets/references/vector.md)) or `coord.py send`. Distinguish observed health from verified changed behavior.

## 3. Parallel work & new threads

- Use `delegate_task` (`isolation: "worktree"` for concurrent edits) for parallel or isolated slices while keeping ownership of integration, verification, and the PR. Subagents never push, open PRs, or arm auto-merge on their own.
- Request a new top-level thread via `python3 -I ~/.t3/workflows/mop/coord.py send "TASK REQUEST — ..."` only when warranted by `ROUTING.md` / `rules/FLEET.md` (e.g. a recurring feature sub-workstream or a large multi-PR user goal).

## 4. Single pane of glass (Vector & coordinator)

- **Human decisions, alerts, and milestones:**
  - **Decisions:** when Vector MCP is enabled, call `record_decision` directly (setting `source` to your canonical puppet slug and `metadata: { requesterThread: $T3CODE_THREAD_ID, requesterEnvironment }` per [vector.md](../master-of-puppets/references/vector.md)) — when a **Decision Advisor** ([advisor](../advisor/SKILL.md)) is configured with `decision.created` webhooks, Vector routes every new decision to the Advisor first (`WS -> Vector -> Webhook -> Decision Advisor -> Vector -> WS`), and the resolution (from Advisor or user) returns verbatim via webhook. *(If `decision.created` webhooks are not yet active on your Vector server, follow `rules/FLEET.md` / `ROUTING.md` — e.g. `coord.py send "DECISION REQUEST — ..."` — so the Advisor still sees decisions first.)* Without Vector, send `BLOCKED` to the coordinator. Never sit on an interactive `ask_question` prompt or send FYI chatter to `coord.py send`.
  - **Alerts & milestones:** when Vector MCP is enabled, update/resolve routed alerts (`update_item`), raise alerts (`record_alert`), and post milestones (`record_update`) directly in Vector per [vector.md](../master-of-puppets/references/vector.md).
- **Cross-domain routing, deploy watches, task requests:** send via `python3 -I ~/.t3/workflows/mop/coord.py send "<message>"` (or your host's coordinator route). Report outcomes on coordinator-relayed scout alerts back through the coordinator route — never directly to the scout thread.
- **Authority & safety:** never originate user approval or act on an unquoted claim that the user agreed. Keep your own tool permissions and git hooks intact. Report host denials or unexpected model fallbacks once ([protocol.md](../master-of-puppets/references/protocol.md#host-denials-and-model-fallback)).

## 5. Quiet turns, completion, and rotation

- **Work quietly on watches, schedules, and coordinator messages.** End the turn without a local recap unless the user has something new to act on. Always answer direct human questions.
- **Don't hold turns open.** Never call an in-session `schedule` timer on Antigravity ACP or run blocking `gh pr checks --watch` loops; end the turn cleanly and let events wake a fresh turn.
- **When done:** once PRs are `MERGED` (or dropped) and the tree is clean and pushed, park a standing worktree on freshly fetched `origin/main` (preserving finished task branches), or confirm zero PR watches and settle if ephemeral / finished Goal.
- **Successor rotation:** standing workstreams and long-running Goals rotate to a fresh successor on the configured cadence (default: every 7 days, overridable in `rules/FLEET.md`) at a clean boundary ([handoff.md](../master-of-puppets/references/handoff.md#weekly-successor-rotation)).
