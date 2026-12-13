# Stateless Decision-Model Workflow Coordinator for T3 Code

Optional local coordinator workflow for T3 Code. One installation per machine.
Each incoming message starts a durable workflow run that reads live routing
rules from `ROUTING.md` (maintained by Master) plus tracked puppet state,
uses a cheap stateless decision model (default: Claude Haiku at low effort) to
choose one of 6 actions, and executes it deterministically.

## What it handles

1. **Blocker or needs decision** → escalate to Master (`t3 thread send` locally, or linked `t3_thread_send` via MCP when Master is on another environment).
2. **Work item from Master** → route to the matching active WS / Goal per `ROUTING.md` and live puppet state (bounce to Master if unroutable or parked).
3. **Goal / WS / Scout launch op** → directly start the thread (`t3 thread start` locally, or linked `t3_thread_launch` via MCP), register the new puppet and its topics in live state, and notify Master so `ROUTING.md` stays up to date.
4. **Scout alert** → send to the domain WS / Goal; also notify Master for high severity (`P0` or per `ROUTING.md`) or when no active owner exists.
5. **PR ready by WS / Goal** → start the configured verifier subagent (`T3.agent` with full repo/PR access and your configured provider/model) and return the verdict and findings to the requesting Goal / WS.
6. **Deploy request & deployment watch** → route deploy watches to an active watcher scout configured in `ROUTING.md` / roster; notify Master for deploy requests (release decision/approval) or when no active watcher scout is available.

Governance stays a **passive auditor**: the coordinator refuses any delivery to `governor`.

## Install

Enable Workflows in Labs and run `node --test coordinator.test.mjs` here first.
Copy `mop/coordinator.mjs` and `mop/coord.py` into `~/.t3/workflows/mop/`.
When upgrading from an older workflow install, remove obsolete `report.py` and
`request.py` scripts (or replace them with a stub pointing to `ROUTE.md` and
`coord.py send`) and update any scheduled-task prompts that still invoke
`report.py`.
Create `~/.t3/workflows/mop/local.json` with your machine's routes:

```json
{
  "space": "local",
  "project": "/path/to/default/repo",
  "master": {
    "thread": "master-thread-id",
    "environment": "optional-linked-environment-id"
  },
  "governor": "optional-governor-thread-id",
  "routingFile": "/Users/you/.t3/workflows/mop/ROUTING.md",
  "decisionModel": {
    "instanceId": "claudeAgent",
    "model": "claude-haiku-5-5",
    "options": { "effort": "low" }
  },
  "verifier": {
    "project": "/path/to/repo",
    "instanceId": "codex",
    "model": "gpt-6.2-sol",
    "options": { "reasoningEffort": "medium" },
    "runtimeMode": "full-access",
    "timeout": "30 minutes",
    "limit": 4
  }
}
```

Create `~/.t3/workflows/mop/ROUTING.md` with your routing rules and active puppets
(Master keeps this file updated as puppets are added, updated, parked, or
retired):

```markdown
# Routing Rules

## Puppets
- **ui** (ws, active) — thread `thread-ui-1`, topics: ui, frontend, dashboard
- **billing** (ws, active) — thread `thread-bill-1`, env `env-remote`, topics: billing, invoices
- **watch-prod** (scout, active) — thread `thread-scout-1`, topics: production

## Rules
- High-severity alerts (`P0`, or any billing outage) always notify Master as well as the domain owner.
- Unmatched topics or parked owners escalate to Master.
```

Copy `coordinator.ts` last to `~/.t3/workflows/coordinator.ts`. T3 Code loads it
automatically.

## Usage

Send a plain message from any local thread (Master, WS, Goal, or Scout):

```sh
coord="$HOME/.t3/workflows/mop/coord.py"
python3 -I "$coord" send "Blocked on API key rotation for staging — need approval."
python3 -I "$coord" send "PR ready for verification" --pr-url https://github.com/owner/repo/pull/42
```

Add, update, park, or remove puppets in live coordinator state (updates take
effect immediately on the next message, no reload needed):

```sh
python3 -I "$coord" puppet upsert ui --thread thread-ui-1 --role ws --topics ui,frontend
python3 -I "$coord" puppet park ui
python3 -I "$coord" puppet unpark ui
python3 -I "$coord" puppet remove ui
python3 -I "$coord" rule add urgent-billing --match "any billing outage" --target billing --severity P0
python3 -I "$coord" state
```

## Linked environments & Master outbox

- `t3 workflow start` runs on the caller's local machine.
- When a destination (Master, a remote WS/Goal, or a remote thread launch) has
  an `environment` ID, the workflow runs a short stateless relay step that uses
  T3's native linked-environment MCP tools (`t3_thread_send` /
  `t3_thread_launch`). No SSH and no manual packet forwarding are needed.
- **Offline Master outbox:** When Master lives in a remote linked environment
  and delivery fails (for example while Master's machine is asleep or
  disconnected), the workflow writes the message to
  `mop/<space>/outbox/master/<id>` with `status: "pending"` and completes
  cleanly instead of pausing. When Master is back online, pull or flush:

```sh
python3 -I "$coord" outbox list
python3 -I "$coord" outbox ack <id> [...]
python3 -I "$coord" outbox flush --wait
```
