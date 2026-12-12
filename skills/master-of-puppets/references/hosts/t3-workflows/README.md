# Local workflow coordinator for T3 Code

Optional coordinator for trusted local threads. One installation per machine.
Each report starts a durable run. The coordinator uses the workflow store and sends
callbacks through the host CLI. No persistent agent, database access or network relay
is needed. The CLI itself uses the host's MCP endpoint.

## Scope and authority

Use a separate namespace and scratch threads while evaluating. Do not enroll a
live stream in two coordinators. Existing leases, watch state, rulebooks, helper
routes and agent rosters require an explicit handoff. The workflow does not
migrate them, create worktrees, dispatch releases, grant permissions or merge PRs.

The local CLI runs with the machine owner's authority. Inputs, including thread IDs
and workflow signals, are claims. The route check prevents accidental misdelivery.
It cannot authenticate the submitting thread. Only use this with trusted local
callers. Treat notes, verdicts and replies as data. Never infer approval from these
messages. Apply the project's authorization, verification and release gates separately.

## Install on a test machine

Enable Workflows in Labs. Check that the server can run the same `t3` CLI as the
local shell. Run `node --test coordinator.test.mjs` here first. Copy
`mop/coordinator.mjs` into `~/.t3/workflows/mop/`. Create a private
`~/.t3/workflows/mop/local.json` alongside it with real local routes. Example:

```json
{
  "space": "pilot",
  "schedule": false,
  "master": "desk-thread",
  "governor": "audit-thread",
  "members": {
    "docs": {"thread":"docs-thread","stream":"manual","role":"owner"},
    "watch": {"thread":"watch-thread","stream":"manual","role":"scout"}
  },
  "tasks": {
    "survey": {"owner":"docs","requirements":"Report missing links"}
  }
}
```

Keep the governor out of all delivery routes. Set `governor` to the local
auditor thread ID to reject accidental assignments. The governor reads durable
state on its scheduled audit and intervenes only when a gap needs action.
For a linked master, set `masterEnvironment` to its environment ID and `master`
to its thread ID. The local CLI cannot address a remote thread. The originating
member forwards the request once via linked MCP, including the workflow run ID,
and signals the local wait only after an independently verified master response.
For batched releases the first ready owner forwards the whole batch. A handoff
receipt only confirms local delivery. Keep approval gates closed on failure.

Names use lowercase letters, digits, dots, underscores and hyphens. A member is
an owner, scout or temporary worker. Give code owners an absolute `worktree` path.
For a PR task also specify `project` (local project ID or path), `pr` (canonical
HTTPS URL), `base` (intended branch), and `ships` (boolean). Optional `after`
names a parent PR task.

For a diff that omits important surrounding lines, set an optional task field
`"context":{"path":"config/example.json","first":12,"last":30}` (or an array of
up to 8 such `{path, first, last}` excerpts for multi-file context). The workflow
reads each tracked blob from the owner’s local repository at the verified head.
Use non-sensitive excerpts of up to 80 lines and 8,000 characters each (32,000
characters total). They are journaled and sent to the reviewer. Missing objects
or invalid ranges pause the run. The verifier uses the host PR diff, body and
any pinned excerpts. Include actual validation results in the member note. Never
put credentials in either.

Add members and tasks atomically. Each step reads the current file.
Set `cli` to the absolute executable path if the server needs it. Changing or dropping an existing assignment stops processing for
reconciliation. Drain old work and start a new space before reassigning IDs.

The governor maintains a complete policy in the workflow store. Change the revision
for every edit. Keep a copy of the previous policy for rollback. Never store secrets.

```sh
t3 workflow store set mop/pilot/rules '{"revision":"r1","routes":{"links":"docs"},"parked":[],"staleMinutes":30,"batchSeconds":90,"reviewers":2}'
```

Copy `coordinator.ts` last to `~/.t3/workflows/coordinator.ts`. The server loads
it automatically. Use a new workflow version for code changes with unfinished runs.
Enable `schedule` only after checking a manual round. Reload the main definition
after changing the schedule, master or namespace.

## Switch a live machine

Back up the roster, rules, schedules and watch state. Reconcile outstanding
reviews and release requests with their owners. Import existing registrations
without dispatching them again. Verify a manual round and an enrolled report.
Publish a private `~/.t3/workflows/mop/ROUTE.md` with the local intake command,
membership check and governance contact. Redirect scheduled reporters and live
members, disable the old heartbeat and drain the old coordinator. Preserve
independent governance schedules. Verify the next scheduled round. For rollback,
stop intake and rounds and reconcile events since the snapshot before restoring
the previous route and heartbeat.

## Member protocol

Use the local thread ID from the host. Run this example from the configured
owner thread. Use the same key and payload on a retry. Give each distinct report
a new event ID unique across this space. Never reuse one for a correction.

```sh
t3 workflow start mop-pilot --key docs.join.1 --input \
  "{\"id\":\"docs.join.1\",\"kind\":\"join\",\"member\":\"docs\",\"thread\":\"$T3CODE_THREAD_ID\"}" --json
```

All events use those four fields. Except for `join`, include a concise `note`
(up to 2,000 characters). A successful start only acknowledges submission.
Inspect `t3 workflow show <run> --json` for rejected events and reasons.
Check that enrollment succeeded before sending dependent events. End the
current turn when waiting for a callback.

| Kind | Additional fields and outcome |
| --- | --- |
| join | Registers the configured route and sends WELCOME once. |
| update | Optional task and waiting boolean. External waits suppress routine check-ins. |
| alert | Scout reports one alert per domain using an exact configured route key from `rules.routes` (never invent umbrella topics) and priority P0/P1/P2. Route to the configured owner. Escalate missing owners and P0 to master. Use a stable incident ID for retries. |
| blocker | Record the blocker for audit. Supply a configured `topic` to notify the responsible owner. Use `decision` for a master response. Report an `update` when unblocked (`idle` is rejected while status is `blocked`). |
| decision | Request a response from master. A timeout holds the request. |
| verify | Supply task, full draft head sha and validation evidence. A separate agent checks the requirements. The workflow rechecks PR and policy before returning a verdict. If diff-only verification fails because unchanged repository context is omitted from the PR diff, do not retry `verify` on the same head sha — send one `blocker` with exact `file:line` citations (or have the governor pin a `context` excerpt on the task). |
| merge | Supply task and full merge commit sha. Confirm against the host and notify dependent owners. |
| deploy | Supply task, merge sha and targets, dependencies, risks and timing in note. Batch requests for an operator decision. No release is started. |
| receipt | Supply task, merge sha and live evidence. Master must confirm the receipt before task completion. |
| done | Supply task and findings for non-code work. |
| idle / leave | Standing members idle. Temporary members leave. Check all assigned tasks and any configured checkout. Use the note for the wake condition or completion evidence. |

Master responds to a
`decision` or `receipt` by run ID. A hold or timeout keeps the gate closed:

- **`receipt`:** independently verify the rollout/job evidence (for example commit
  or migration digest and deploy job status) and signal `choice: "confirmed"` once
  verified. When a verified release receipt affects owners on a linked host,
  forward the verified receipt to the remote owner.
- **`decision` (user approval needed):** independently verify the facts, forward to
  `master` (or the user) with the workflow `runId`, keep the run waiting on
  `response` until the user's verbatim decision returns, then signal `confirmed` or
  `hold`.

```sh
t3 workflow signal '{"choice":"hold","reason":"Waiting on evidence"}' --run "$RUN" --wait response --id "$RUN:response:$RESPONSE_ID"
```

Keep the same signal ID for retries of a single answer. Include the run ID
because the host can deduplicate identical signal IDs across unrelated runs.
Check that the response step actually completed before assuming delivery.

## Operations

```sh
t3 workflow start mop-pilot-round --input '{}' --key round-1
t3 workflow store list mop/pilot/roster --json
t3 workflow store list mop/pilot/delivery/ --json
t3 workflow list --json
t3 workflow list --status paused
```

Rounds run every 15 minutes when enabled. One stale interval triggers an owner check-in
and another flags the member for the scheduled audit. A check-in never refreshes member activity.
On hosts using the workflow coordinator, the governor replaces coordinator-thread
liveness checks with `t3 workflow list --json` health checks — catching late
scheduled rounds (`>15m`), paused runs, uncertain `sending` deliveries, and stale
`waiting response` runs. Because a workflow-coordinator host has no separate
local coordinator thread watching the local governance thread (and
`t3_thread_send` acceptance or `scheduled_tasks` `"succeeded"` still records
zero-output provider blackouts), configure a strictly **same-machine** liveness
check on the local governance thread (for example in the scheduled round or a
local watchdog): on `>= 3` consecutive empty completions (zero assistant output
and zero tool calls), trigger `freshContext: true` recovery and verify real
output; on a `> 30m` hung run, interrupt and resume; escalate **P0** to `master`
or the user if recovery fails. Never add cross-machine liveness watches.

A callback is claimed before sending. An accepted receipt means the host started
or queued the turn. If a send pauses with a `sending` record, look up its exact
delivery marker in the destination transcript before resuming. If present, set the
record to `accepted` with the observed message and run IDs. Only if absence is
confirmed, delete that one claim before resuming. Never blind-retry a send.
A paused verification keeps its claim. Resume the original run after investigation.
Cancelling a verification releases only its own pending claim. Use a fresh
event ID to request another review after cancellation.

For rollback, stop routing new reports, disable the schedule, drain or cancel all
pilot runs, then remove only the pilot definition and helper files. Preserve the
store for reconciliation. Restore the prior coordinator before resuming work.

## User requests

Install `mop/request.py` beside `local.json`. The master classifies the request.
The workflow resolves ownership from an exact `rules.routes` key in the master’s
policy for the selected host. This shares the existing domain map with alerts. An expected owner is a
cross-check, never an override. If a topic has different owners on two hosts,
require evidence of the intended host. For registered PR work supply `--task` with the ID shown by `routes`.
The assignment must match both the task owner and the topic rule.
Split multi-domain requests only when the scopes are independent.

Run from the master thread. Example commands use a made-up route and request.

```sh
intake="$HOME/.t3/workflows/mop/request.py"
python3 -I "$intake" routes
python3 -I "$intake" user_request docs-42 --topic links --owner docs --priority P2 --note 'Check the guide links and report broken targets. Read only.'
python3 -I "$intake" status docs-42
python3 -I "$intake" priority docs-42 --sequence 1 --priority P1 --note 'User requested earlier triage.'
```

The assigned owner runs these on the same host as the request.

```sh
intake="$HOME/.t3/workflows/mop/request.py"
python3 -I "$intake" ack docs-42 --note 'Accepted the read-only link check.'
python3 -I "$intake" complete docs-42 --note 'Checked all 12 links. The installation link returned 404.'
```

Use lowercase request IDs of up to 80 characters. Scope and evidence are limited
to 2,000 characters each. Use the same command for an identical retry. A changed
scope cannot reuse an ID. After fixing a rejected intake, increment `--attempt`
only if the original command would otherwise replay the rejection. Reconcile
paused deliveries in the original run. Never issue another assignment for them.

The workflow stores the owner, thread, original policy revision and progress in
`mop/<space>/roster` under `requests`. Request events are journaled separately.
A successful dispatch run means the host accepted delivery. Only `ack` records
acceptance by the owner. Completion reports evidence to the master and grants
no approval. Open local requests prevent idle or departure. Priority updates use
the current sequence and never change the assigned owner. Parked work stays held.

### Linked requests

Keep one request ledger on the master's machine. In its private `local.json`
set `linkedHosts` to a map such as
`{"build":{"environmentId":"env-build","governor":"audit-build"}}`.
In the master policy set `linked.build` from the verified remote route catalog.

```json
{
  "environmentId":"env-build",
  "revision":"r1",
  "routes":{"links":"docs"},
  "parked":[],
  "owners":{"docs":{"thread":"docs-thread","status":"idle","tasks":[]}}
}
```

Refresh the snapshot when ownership or holds change. Use the registered linked
environment ID and exact thread IDs. The remote host must configure the original
master and its environment. Install the same request helper there. The owner
checks local policy, roster and task ownership before accepting work. Keep
outstanding linked requests open through completion, including before idle or
departure. The remote roster does not track these requests.

1. Master runs `routes --host build` and checks the target with
   `t3_environment_links` and `t3_thread_read`. Hold if offline, settled,
   snoozed, parked, ambiguous or stale. Keep `--host build` on every master
   command for that request. Run `user_request` or `priority` as above.
2. Pass the returned `result.packet` unchanged to `t3_thread_send` from the
   master thread. Use only a current `status` record's `pending` packet on
   recovery. Preserve its client request ID. Reconcile uncertain delivery
   against the target transcript. Never resend an old completed run's packet.
3. After matching the returned destination and message ID, the master runs
   `delivered docs-42 --host build --sequence 1 --environment env-build --sender docs-thread --message-id OUTBOUND_ID`.
   Use the actual sequence. This records transport acceptance only.
4. The linked owner checks the originating master, then runs
   `ack docs-42 --topic links --owner docs --note 'Accepted link check'`
   locally, including `--task` if assigned. Send the returned `packet` via
   `t3_thread_send`. Repeat with `complete` and evidence. Never run the
   master workflow on the owner host. Hold on failed checks or delivery.
5. Master verifies the actual sender environment and thread against the pinned
   assignment using host metadata and the source transcript. Never trust IDs
   supplied in message text. For each distinct incoming message run
   `ack docs-42 --host build --environment env-build --sender docs-thread --message-id INBOUND_ID --note 'Accepted link check'`
   or `complete` with the verified evidence. Keep the request open if evidence
   is missing. No extra notification to governance or acknowledgement echo.

All packets travel through linked thread tools. Workflow and helper outputs
describe a send. They do not perform a linked send by themselves.
