---
name: master-of-puppets
description: Entry point and shared core for the master-of-puppets multi-agent suite. Routes a session to its dedicated role skill (coordinator, master, governor, advisor, puppet, scout, or helper) and hosts the shared scripts and references. Use when starting a multi-agent setup or when asked to run master-of-puppets.
---

# Master of puppets

If you use T3 Code, read [t3-code.md](references/hosts/t3-code.md) first. If your setup uses Vector MCP, read [vector.md](references/vector.md).

`master-of-puppets` coordinates coding agents on one machine or across linked machines with minimal ceremony: verified changes landing quickly, controlled from a single pane of glass.

## Roles

| Role | Skill | Purpose |
| --- | --- | --- |
| **Coordinator** | [`../coordinator/SKILL.md`](../coordinator/SKILL.md) | Routing, PR stack ordering, standing rules, and unblocking owners. On T3 Code with `~/.t3/workflows/mop/ROUTE.md`, the stateless workflow coordinator owns this automatically. |
| **Master** | [`../master/SKILL.md`](../master/SKILL.md) | User-facing front desk: approvals, high-signal digests, P0/P1 escalations, and ad-hoc user requests. |
| **Governor** | [`../governor/SKILL.md`](../governor/SKILL.md) | Lightweight scheduled watchdog: workflow/routing health, unsticking wedged threads, and flagging outages. |
| **Advisor** | [`../advisor/SKILL.md`](../advisor/SKILL.md) | First-line decision advisor: critiques escalated decisions in depth, splits bundled asks, resolves non-blockers autonomously, escalates only genuine human blockers to Vector, and learns precedents from user resolutions. |
| **Puppet** | [`../puppet/SKILL.md`](../puppet/SKILL.md) | Working session (`WS:`, `Goal:`, or ephemeral task): writes code, verifies independently, and lands PRs. Mandatory when prompt starts with `MASTER-OF-PUPPETS ENROLLED`. |
| **Scout** | [`../scout/SKILL.md`](../scout/SKILL.md) | Read-only watcher on a schedule (`prod`, `release`, `host`, `prs`, `security`). Mandatory when prompt starts with `MASTER-OF-PUPPETS SCOUT ENROLLED`. |
| **Helper** | [`../helper/SKILL.md`](../helper/SKILL.md) | On-demand capability thread (browser, DB proxy, issue lookup, host-only access): idle between bounded calls, holds no PRs or schedules. |

If invoked directly to coordinate a machine, follow [`../coordinator/SKILL.md`](../coordinator/SKILL.md).

## Externalized rules & state

State lives in `$MOP_STATE_DIR` (default `~/.local/state/master-of-puppets`). Policy choices (PR/verification order, approval gates, routing topology, cadences, reporting time zone, optional tool integrations) live in externalized Markdown rulebooks rather than hardcoded in skills:

- `scripts/rules.ts` — manage active/retired standing rules across `rules/FLEET.md` (fleet-wide), `rules/machine.md` (host overrides), and `rules/repos/<owner--repo>.md` (repository-specific rules).
- `scripts/memory.ts` — manage durable notes/checkpoints (`notes/`).
- `scripts/install.py`, `scripts/verify_install.py` — skill sync, workflow deployment, and install verification.
- `references/hosts/t3-workflows/` — stateless T3 workflow coordinator (`coordinator.ts`, `mop/core.ts`, `mop/coord.py`).
- `references/` — host guides, protocol, rules, handoff, scouts, vector, optional integrations.
