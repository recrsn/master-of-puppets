---
name: master-of-puppets
description: Entry point and shared core for the master-of-puppets multi-agent suite. Routes a session to its dedicated role skill (coordinator, master, governor, puppet, scout, or helper) and hosts the shared scripts and references. Use when starting a multi-agent setup or when asked to run master-of-puppets.
---

# Master of puppets

If you use T3 Code, read [host routing](references/hosts/t3-code.md) first. Active host routing takes precedence over the coordination steps below.

`master-of-puppets` is a suite of role-specific skills for coordinating coding
agents on one machine or across linked machines. It supports both a simple
single-coordinator setup and a hybrid fleet model:

- **Simple model:** one `/coordinator` + `/puppet` workers (+ optional `/scout`
  watchers).
- **Hybrid model:** optional `/master` (single user-facing front desk for
  updates and approvals) + optional `/governor` (ambient fleet-ops daemon that
  audits stalls, compliance and workload balance across coordinators and linked
  machines) + one or more `/coordinator`s (per-machine stack, roster and
  rulebook owners) + `/puppet` (standing workstreams, Goal workers and
  ephemeral tasks) + `/scout` (read-only watchers) + `/helper` (on-demand
  capability threads).

## Pick your role skill

Read `puppet.py whoami` (if the live helpers are already installed in
`$MACHINE_LEASE_DIR`, default `~/.local/state/machine-leases`) and load the
matching dedicated skill:

| Role | Skill | When to use |
| --- | --- | --- |
| **Coordinator** | [`../coordinator/SKILL.md`](../coordinator/SKILL.md) (`/coordinator`) | Per-machine coordinator: owns PR stacks, streams, roster, Markdown rulebooks, verification, deploy requests and peer sync. Default when asked to coordinate a machine. |
| **Master** | [`../master/SKILL.md`](../master/SKILL.md) (`/master`) | User-facing front desk (Updates & Decisions / Chief of Staff): Pending User Approvals ledger, executive digests, verbatim decision routing and P0/P1 escalations. |
| **Governor** | [`../governor/SKILL.md`](../governor/SKILL.md) (`/governor`) | Ambient fleet-ops daemon: local coordinator self-heal, transcript-level stall nudges, operational compliance and workload rebalancing. |
| **Puppet** | [`../puppet/SKILL.md`](../puppet/SKILL.md) (`/puppet`) | Working session (standing `WS:`, dedicated `Goal:`, or ephemeral task): writes code, runs tests, and opens/delivers PRs. Mandatory when prompt starts with `MASTER-OF-PUPPETS ENROLLED`. |
| **Scout** | [`../scout/SKILL.md`](../scout/SKILL.md) (`/scout`) | Read-only watcher on a schedule (`prod`, `release`, `host`, `prs`, `security`, `compliance`). Mandatory when prompt starts with `MASTER-OF-PUPPETS SCOUT ENROLLED`. |
| **Helper** | [`../helper/SKILL.md`](../helper/SKILL.md) (`/helper`) | On-demand capability thread (browser, database, issue lookup, host-only access): stays idle between bounded calls, holds no PRs or recurring ticks. |

If the user invoked `/master-of-puppets` directly to coordinate a machine and
`whoami` does not place this session in another role, follow
[`../coordinator/SKILL.md`](../coordinator/SKILL.md).

## Shared core files

This directory hosts the scripts, references and tests shared by all six role
skills:

- `scripts/coordinator.py`, `scripts/puppet.py`, `scripts/moplib.py`,
  `scripts/server.py`, `scripts/verify_install.py`
- `references/` (protocol, rules, hosts, handoff, scouts, setup,
  multi-coordinator, remote-coordinators, optional integrations)
- `tests/` (`python3 -B -m unittest discover -s skills/master-of-puppets/tests`)
