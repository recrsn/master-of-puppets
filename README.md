# master-of-puppets

Agent skills and a stateless T3 workflow coordinator for orchestrating coding-agent sessions (Claude Code, Codex, Antigravity) on one machine or across linked machines — from a single coordinator with puppets to a hybrid fleet with a user-facing master, an ambient governor, workstream/goal puppets, read-only scouts, and on-demand helpers.

## Architecture

- **Stateless workflow coordinator** ([t3-workflows/README.md](skills/master-of-puppets/references/hosts/t3-workflows/README.md)): `coordinator.ts`, `mop/core.ts`, and `mop/coord.py` handle routing (`ROUTING.md` + workflow store), PR verification, standing-rule enforcement (`rules/fleet.md`, `rules/machine.md`), optional Vector MCP decisions/webhooks ([vector.md](skills/master-of-puppets/references/vector.md)), and single-hub remote intake (`intakeUrl`).
- **Slim local state** (`$MOP_STATE_DIR`, default `~/.local/state/master-of-puppets`):
  - [rules.ts](skills/master-of-puppets/scripts/rules.ts) — manage active/retired Markdown standing rules in `rules/FLEET.md` (fleet-wide), `rules/machine.md` (host overrides), and `rules/repos/<owner--repo>.md` (repository-specific rules).
  - [memory.ts](skills/master-of-puppets/scripts/memory.ts) — durable Markdown notes and checkpoints in `notes/`.
  - [install.py](skills/master-of-puppets/scripts/install.py) & [verify_install.py](skills/master-of-puppets/scripts/verify_install.py) — migrate legacy `~/.local/state/machine-leases` → `~/.local/state/master-of-puppets`, sync skill copies (including Antigravity real copies), deploy `~/.t3/workflows/`, and verify installed commits.
- **Zero background daemon, zero port `4720`, zero machine-lease locks.**

## Skills

| Role | Skill | Purpose |
| --- | --- | --- |
| **Entry point** | `master-of-puppets` | Routes any session to its role skill and hosts `scripts/`, `references/`, `tests/`. |
| **Coordinator** | `coordinator` | Per-machine coordination, PR stacks, routing rules, verification, and deploy requests. |
| **Master** | `master` | User-facing front desk ("Chief of Staff"): Pending User Approvals (or Vector decisions), digests, verbatim decision routing, and P0/P1 incidents. |
| **Governor** | `governor` | Ambient fleet-ops daemon: scheduled audits of workflow health, routing-log mis-routing/overloads, stalls, compliance, and workload balance. |
| **Helper** | `helper` | On-demand capability thread (browser, DB proxy, issue lookup): stays idle between bounded calls within its declared access scope. |
| **Puppet** | `puppet` | Working session (`WS:`, `Goal:`, or ephemeral task): writes code, runs tests, and drives PRs to merged. |
| **Scout** | `scout` | Read-only scheduled watcher (`prod`, `release`, `host`, `prs`, `security`, `compliance`): reports `ALERT`, `UPDATE`, `GAP`, and `DONE` via `coord.py send` / Vector. |

## Requirements

- Node.js 24+ (native TypeScript execution for `coordinator.ts`, `rules.ts`, `memory.ts`, and `node --test`)
- Python 3.10+ (for `coord.py`, `install.py`, `verify_install.py`)
- GitHub CLI (`gh`), authenticated, for PR state and stack moves
- Claude Code, Codex, Antigravity, or T3 Code

## Install

With the [`skills` CLI](https://github.com/vercel-labs/skills), user-wide for Claude Code and Codex:

```bash
npx skills add recrsn/master-of-puppets \
  --skill master-of-puppets --skill coordinator --skill master \
  --skill governor --skill helper --skill puppet --skill scout \
  -g -a claude-code -a codex
```

Update or remove later:

```bash
npx skills update -g
npx skills remove --global \
  --skill master-of-puppets --skill coordinator --skill master \
  --skill governor --skill helper --skill puppet --skill scout
```

From a local clone, `install.py` migrates any legacy `~/.local/state/machine-leases` directory to `~/.local/state/master-of-puppets`, keeps Antigravity real copies (`~/.gemini/config/skills/` and T3 Antigravity profiles) in sync, and updates `~/.t3/workflows/` when present:

```bash
python3 -I skills/master-of-puppets/scripts/install.py
```

Pass `--via-npx` to run `npx skills add` before syncing copies, `--copy-skills <DIR>` to sync real copies into an extra directory, or `--workflows` / `--no-workflows` to control T3 workflow deployment.

## Scripts

```bash
# Manage standing rules ($MOP_STATE_DIR/rules/{FLEET,machine}.md and rules/repos/<owner--repo>.md)
node skills/master-of-puppets/scripts/rules.ts list [--repo owner/repo]
node skills/master-of-puppets/scripts/rules.ts add --scope fleet --id r-example --title "Title" --body "Rule body"
node skills/master-of-puppets/scripts/rules.ts add --scope repo --repo owner/repo --id r-repo-example --title "Title" --body "Repo rule body"
node skills/master-of-puppets/scripts/rules.ts retire --scope fleet --id r-example
node skills/master-of-puppets/scripts/rules.ts validate
node skills/master-of-puppets/scripts/rules.ts sync [--from primary-host | --to peer-host] [--routing]

# Manage durable notes/memory ($MOP_STATE_DIR/notes/)
node skills/master-of-puppets/scripts/memory.ts list
node skills/master-of-puppets/scripts/memory.ts set checkpoint "Current state"
node skills/master-of-puppets/scripts/memory.ts get checkpoint
```

## Tests

```bash
node --test skills/master-of-puppets/references/hosts/t3-workflows/coordinator.test.ts \
            skills/master-of-puppets/tests/scripts.test.ts
python3 -I -B -m unittest discover -s skills/master-of-puppets/tests
```

## License

[CC0 1.0 Universal](LICENSE): public domain dedication.
