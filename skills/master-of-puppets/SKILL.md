---
name: master-of-puppets
description: Entry point and shared core for the master-of-puppets multi-agent suite. Routes a session to its dedicated role skill (coordinator, master, governor, puppet, scout, or helper) and hosts the shared scripts and references. Use when starting a multi-agent setup or when asked to run master-of-puppets.
---

# Master of puppets

If you use T3 Code, read [host routing](references/hosts/t3-code.md) first. Active host routing takes precedence over the coordination steps below.

`master-of-puppets` is a suite of role-specific skills for coordinating coding
agents on one machine or across linked machines. It supports both a simple
single-coordinator setup and a hybrid fleet model:

- **Simple model:** one `/coordinator` (or T3 workflow coordinator) + `/puppet`
  workers (+ optional `/scout` watchers).
- **Hybrid model:** optional `/master` (single user-facing front desk for
  updates and approvals) + optional `/governor` (ambient fleet-ops daemon that
  audits stalls, compliance, routing logs and workload balance) + stateless T3
  workflow coordinator (or `/coordinator`) + `/puppet` (standing workstreams,
  Goal workers and ephemeral tasks) + `/scout` (read-only watchers) + `/helper`
  (on-demand capability threads).

## Pick your role skill

| Role | Skill | When to use |
| --- | --- | --- |
| **Coordinator** | [`../coordinator/SKILL.md`](../coordinator/SKILL.md) (`/coordinator`) | Per-machine coordination: owns PR stacks, routing, Markdown rulebooks, verification, deploy requests and peer sync. Default when asked to coordinate a machine. |
| **Master** | [`../master/SKILL.md`](../master/SKILL.md) (`/master`) | User-facing front desk (Updates & Decisions / Chief of Staff): Pending User Approvals ledger / Vector decisions, executive digests, verbatim decision routing and P0/P1 escalations. |
| **Governor** | [`../governor/SKILL.md`](../governor/SKILL.md) (`/governor`) | Ambient fleet-ops daemon: workflow/routing-log health, transcript-level stall nudges, operational compliance and workload rebalancing. |
| **Puppet** | [`../puppet/SKILL.md`](../puppet/SKILL.md) (`/puppet`) | Working session (standing `WS:`, dedicated `Goal:`, or ephemeral task): writes code, runs tests, and opens/delivers PRs. Mandatory when prompt starts with `MASTER-OF-PUPPETS ENROLLED`. |
| **Scout** | [`../scout/SKILL.md`](../scout/SKILL.md) (`/scout`) | Read-only watcher on a schedule (`prod`, `release`, `host`, `prs`, `security`, `compliance`). Mandatory when prompt starts with `MASTER-OF-PUPPETS SCOUT ENROLLED`. |
| **Helper** | [`../helper/SKILL.md`](../helper/SKILL.md) (`/helper`) | On-demand capability thread (browser, database, issue lookup, host-only access): stays idle between bounded calls, holds no PRs or recurring ticks. |

If the user invoked `/master-of-puppets` directly to coordinate a machine,
follow [`../coordinator/SKILL.md`](../coordinator/SKILL.md).

## Shared core files

State lives in `$MOP_STATE_DIR` (default `~/.local/state/master-of-puppets`).

- `scripts/rules.ts` — manage Markdown standing rules (`rules/fleet.md`, `rules/machine.md`)
- `scripts/memory.ts` — manage durable notes and checkpoints (`notes/`)
- `scripts/install.py`, `scripts/verify_install.py` — skill sync, state-dir migration, workflow deployment, and SHA verification
- `references/hosts/t3-workflows/` — stateless T3 workflow coordinator (`coordinator.ts`, `mop/core.ts`, `mop/coord.py`)
- `references/` — protocol, rules, hosts, handoff, scouts, vector, optional integrations
- `tests/` — `node --test` and `python3 -I -B -m unittest discover -s skills/master-of-puppets/tests`
