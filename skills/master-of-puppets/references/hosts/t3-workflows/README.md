# Stateless Decision-Model Workflow Coordinator for T3 Code

Optional local coordinator workflow for T3 Code. One installation per machine.
Each incoming message starts a durable workflow run that reads live routing
rules from `ROUTING.md` (maintained by Master) plus tracked puppet state,
uses a stateless decision model (configurable; e.g. Claude Sonnet for hybrid
route-or-spawn, or Claude Haiku for simple static routing) to inspect live
unsettled threads (`t3_thread_list` with `settled: false`), choose one of the
supported actions, and execute it deterministically.

## What it handles

1. **Standing-rule enforcement (`enforce_rule`)** → when a sender violates, omits, or asks about something already settled by `ROUTING.md` or live standing rulebooks (`rules/FLEET.md`, `rules/machine.md`, or configured `rulesFiles`), reply directly to the sender (or owning WS/Goal) with the corrective directive and rule ID — without escalating to Master.
2. **Blocker or needs decision (`escalate_master`)** → when `advisor` is configured in `local.json`, routes first to the **Decision Advisor** thread (`t3_thread_send`) so it can critique options, split bundled asks, resolve non-blockers autonomously, or escalate genuine human blockers to Vector; otherwise escalates directly to Vector (`record_decision`) or Master (`t3 thread send` locally, or linked `t3_thread_send` via MCP when Master is on another environment).
3. **Hybrid work routing (`route_work` / `launch_thread`)** → inspect live unsettled threads (`t3_thread_list` with `settled: false`) and enforce strict **1 PR / 1 incident = 1 owner**:
   - By default, route to an existing owner of that PR/incident, or to the matching warm standing workstream (`role: "ws"`), which handles the task itself using its own `delegate_task(isolation: "worktree")` subagents (open-PR counts and cross-domain edges are not automatic triggers to spawn a new thread).
   - Two judgment triggers for a new top-level `worktree` thread (`launch_thread`, `worktree: "origin/main"`): (a) a recurring pattern of similar work for one feature/task → spawn a **feature sub-workstream** (owns that feature, watches it, runs its own subagents; or `ephemeral: true` for isolated bursts/flakes per `ROUTING.md`); (b) a large, multi-PR user goal (e.g. *"migrate everything to Node.js 26"*) → proactively start a dedicated **`goal` thread (`role: "goal"`) at once** without waiting for a pattern or adding it to an existing workstream (never spawn `role: "goal"` autonomously for alerts, flakes, or standing queues).
4. **Explicit Goal / WS / Scout launch op (`launch_thread`)** → directly start the thread (`t3 thread start` locally, or linked `t3_thread_launch` via MCP, using optional `launchModel` if configured), register the new puppet and its topics in live state, and record a Vector `update` (or notify Master).
5. **Scout alert (`scout_alert`)** → send to the owning standing workstream (`ws`) — do not route production incidents or scout alerts to active `goal` threads unless the goal is explicitly in its post-deploy monitoring phase and the alert directly concerns its monitored rollout; also notify Master for high severity (`P0` or per `ROUTING.md`) or when no active owner exists.
6. **Deploy request & deployment watch (`deployment_watch`)** → route deploy watches to an active watcher scout configured in `ROUTING.md` / roster; notify Master (or Vector) for deploy requests (release decision/approval) or when no active watcher scout is available.
*(PR verification is handled directly by puppets via read-only `delegate_task`, not by the coordinator workflow.)*

Governance stays a **passive auditor**: the coordinator refuses any delivery to `governor`.

If your setup uses Vector MCP to power human decisions, alerts, and updates
(including MCP Events, T3 workflow webhooks, and durable resolution waits),
read [vector.md](../../vector.md).

## Install

Enable Workflows in Labs and run `node --test coordinator.test.ts` here first.
Copy `mop/core.ts` and `mop/coord.py` into `~/.t3/workflows/mop/`.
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
  "advisor": {
    "thread": "optional-advisor-thread-id",
    "environment": "optional-linked-environment-id"
  },
  "routingFile": "/Users/you/.t3/workflows/mop/ROUTING.md",
  "rulesFiles": [
    "/Users/you/.local/state/master-of-puppets/rules/FLEET.md",
    "/Users/you/.local/state/master-of-puppets/rules/machine.md"
  ],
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
python3 -I "$coord" log --hours 4 --limit 30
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

## Single-hub remote intake (`intakeUrl`)

If you prefer running a single coordinator on an always-on hub host and letting
other machines submit into it without running their own coordinator workflow:

1. On the hub host, list the registered `mop-<space>-intake` webhook URL via
   `t3 workflow hooks --json`.
2. On a remote client machine (reachable over localhost port-forwarding or your
   private network), set `intakeUrl` and that client's `environment` ID in
   `~/.t3/workflows/mop/local.json`:

```json
{
  "space": "local",
  "environment": "remote-client-environment-id",
  "intakeUrl": "http://127.0.0.1:3773/api/hooks/..."
}
```

3. `python3 -I "$coord" send "..."` will `POST` the payload directly to the
   hub's `mop-<space>-intake` webhook with an `Idempotency-Key` header and the
   client's `fromEnvironment`, starting `mop-<space>` on the hub.
