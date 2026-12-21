# T3 Code

## Check local routing first

Inside T3 Code, if `~/.t3/workflows/mop/ROUTE.md` exists, read it before
enrollment, reporting, dispatch or health checks. It selects the local stateless
decision-model workflow coordinator (`mop/coord.py` + `mop/ROUTING.md`) and
supersedes coordinator thread messages, fallback tells, heartbeat checks and
coordinator restarts throughout the skills.

On workflow-coordinator hosts:
- Send plain messages with `python3 -I ~/.t3/workflows/mop/coord.py send "<message>"`
  (add `--pr-url <https-url>` for PR verification). Inspect or adjust live state
  with `coord.py state`, `coord.py puppet upsert|park|unpark|remove`, and
  `coord.py rule add|remove`.
- Master maintains `~/.t3/workflows/mop/ROUTING.md`, which the decision model
  reads live on every run alongside active standing rulebooks (`rules/FLEET.md`,
  `rules/machine.md`, or configured `rulesFiles`) to choose one action:
  `enforce_rule`, `escalate_master`, `route_work`, `launch_thread`,
  `scout_alert`, `deployment_watch`, `update_puppet`, or `noop`.
  Standing-rule violations or questions already answered by standing rules are
  enforced directly on the sender (`enforce_rule`) rather than escalated to
  Master.
- Cross-machine delivery uses T3's native linked-environment MCP tools
  (`t3_thread_send` / `t3_thread_launch`) automatically when an `environment` ID
  is configured.
- Governance audits silently on schedule; never wake it for activity or use it
  as a delivery destination. Keep holds, approvals and watches in force. Do not
  start a second coordinator or wake paused work.

For configuration, actions and CLI usage, read the [workflow coordinator guide](t3-workflows/README.md).

Read this when your host is T3 Code ([README.md](README.md) tells you how to
find your host). T3 Code runs Claude, Codex and other providers, for example
Antigravity ACP (Gemini models). All get the T3 tools, but the prefix and the
set differ: `mcp__t3-code__` in Claude, `mcp__t3_code__` in Codex,
`mcp_t3-code_` in Antigravity ACP. Match the bare name. T3 tools are often
deferred: load one by name before you call it.

| Purpose | Do this |
| --- | --- |
| Your session id | Claude: `$CLAUDE_CODE_SESSION_ID`. Codex: `$CODEX_THREAD_ID`, which T3 Code sets. Check it once with `echo $CODEX_THREAD_ID`; add a `CODEX_THREAD_ID=<thread id>` prefix only when it is empty. Another provider (Antigravity ACP): your T3 thread id, `$T3CODE_THREAD_ID`; the helpers use it when neither of the others is set. |
| Your T3 thread id | `$T3CODE_THREAD_ID`, for every provider (Codex too). A thread that T3 Code launched has an id like `mcp:launch:<hash>` or `thread:mcp:<id>:<label>:<n>`; use it as it is. |
| Find other sessions | `t3_thread_list`, `t3_thread_search`; `t3_thread_read` for a thread's latest items |
| Send a message | `t3_thread_send` by thread id ("Routes", below). For a coordinator on another machine, use the [remote route](#remote-coordinators). |
| Reach a Claude session in another host | Claude only: `SendMessage` and `ListAgents`, as in [claude-desktop.md](claude-desktop.md) |
| Reach a Codex Desktop or Codex CLI thread | No app route: [README.md](README.md), "No shared route" |
| Scheduled turn (heartbeat, scout tick, timed check) | `schedule_task`, bound to your thread; Claude may also use `CronCreate` or `ScheduleWakeup`. In Antigravity ACP, **never** call the built-in in-session `schedule` tool (neither one-shot nor `IsDaemon: true`) from any role (puppet, coordinator, governor, or scout): arming it can cause all subsequent `t3_thread_send` turns to complete empty in `<1s` (silently dropping alerts and messages), block queued runs, and die silently on server restart. Use Vector `track_signal` for release/deploy watches or T3 `schedule_task` when a timed wake is needed. A scheduled turn may not send by `t3_thread_send` ("Failures", below). Keep one schedule: note its `scheduledTaskId` and update that task in place. An overdue one-shot task (`nextRunAt` null) is still pending; never make a second one beside it. |
| Watch a command | Claude: `Monitor`. Codex: as in [codex-desktop.md](codex-desktop.md), "Watchers". Antigravity ACP: `run_command` with `WaitMsBeforeAsync` (or `IsDaemon`), then `manage_task` to read it — note that `IsDaemon` tasks are **turn-scoped** (killed when the turn ends), so coordinators on Antigravity ACP should not re-arm `coordinator.py watch` on every turn; rely on `coordinator.py round` on the scheduled heartbeat and `t3_thread_send` wakes instead. `t3_background_wait` is not in every provider's set. |
| Start a subagent | Claude `Agent`, Codex `collaboration.spawn_agent`, Antigravity ACP `invoke_subagent`, or `delegate_task` |
| Start an independent session (coordinators only) | When the user requests a new session, use `t3_thread_launch` with the enrollment line first in the prompt. Start each member at or below your own runtime mode ("Starting sessions", below). |
| Ask the user | Claude `AskUserQuestion`; Codex `request_user_input_async`; Antigravity ACP `ask_question`; plain chat as the last choice |
| Create or bind a PR | `pull_request_create` (following active fleet/machine PR workflow rules); `link_pull_request` with the full URL; `watch_pull_request` when asked to watch it; `unwatch_pull_request` while a PR is paused or held on a prerequisite |

When reading a PR diff with `pull_request_read`, the patch text is in
`diff.patch`. For a full diff, pass each `diff.nextCursor` as `cursor` on
the next request and read the patch from each page.

PR watch notifications and “Background activity updated” messages can arrive
as user turns. Inspect the result and take any required action. A command
starting or finishing, or a check on an unchanged PR, needs no progress
message or local recap. Report material changes under your role's reporting rules.
Never call the in-session `schedule` timer tool (even one-shot), run blocking
CLI watch loops (such as `gh pr checks --watch`), or keep a single reactive turn
open indefinitely while waiting on multi-minute async work (PR checks,
coordinator verification, CI, deploys, or cleanup): on Antigravity ACP an
in-session `schedule` timer can leave subsequent `t3_thread_send` turns
completing empty and silently drop incoming alerts, and open turns delay or
pile up queued notifications. End the turn cleanly and let PR-watch, Vector
`track_signal`, or coordinator messages wake a fresh turn (or use T3
`schedule_task` only when no event will wake the thread).

After an uneventful scheduled round, no-op PR-watch wake, or no-reply-needed
rule broadcast, finish with an empty final response.
If Antigravity ACP rejects the empty response because it requires text or a
tool call, use a single newline as the final response. The work has already
run, so only the final response needs retrying.

## Goal worker model

When a specific model is required, set the provider, model and requested options
using `target` on `create_threads` or `modelSelection` on `t3_thread_launch`.
For an existing thread, check the current selection before configuring it.
If an active turn prevents a required change, apply it once idle and verify
the returned selection. Otherwise keep the host default.

## Provider switch in a thread

The user can switch a T3 Code thread to another provider in place (for
example Claude to Antigravity ACP). The session id changes; the thread id
does not. The helpers automatically move the roster entry whose `t3Thread` is
your thread to your new session id and provider at your next command, and print
`identity: <name> now runs as ...`. You keep your coordinator or member name:
run no handoff and send no new JOIN. This works for every provider, Codex
too. Only an entry with no `t3Thread` (a member that joined before an install
recorded it) needs a new JOIN after a switch.

For a Goal worker, roster identity can carry over while the native Goal does
not. When the underlying session changes, have the worker check its model and
[recover its Goal and status](../../../puppet/SKILL.md#goal-protocol) before
continuing the assignment.

## Sandboxed providers

Some providers' terminal sandboxes (Antigravity ACP, the Codex sandbox) block
`~/.local/state/machine-leases/`, `localhost:4720` and worktrees outside the
project unless a command runs outside the sandbox. Member CLI help runs
locally. Use the normal execution context when it can reach the server. If
the host actually restricts access, use its authorized per-command mechanism
for the affected helper command.

## Reading a coordinator backlog

Use `t3_queue` with `action: "list"` on your own thread. Page through the
queue and read truncated items before acting on them. Apply the [catch-up
procedure](../protocol.md#duplicate-receipt-and-catch-up). Listing a message
leaves it queued for delivery; track the action in the normal coordinator
records. Keep the original messages available for recovery.

## Routes

- Each T3 Code thread has a stable id. The thread's display name, and the
  name `ListAgents` shows, change when the thread is renamed or its session
  restarts. A send to an old name fails with "No agent named ...". Route by
  the thread id, never by a display name.
- A coordinator's `heartbeat` and `register` record its T3 thread id
  (`t3Thread`) and host in the roster. An enrolled member can record its
  route by running `puppet.py whoami` from its registered session on any
  provider. `puppet.py route` prints the coordinator's route.
- A member that has run no `puppet.py` command since that install has no
  `t3Thread` yet: find its thread with `t3_thread_search` by the member's
  name.
### Member to local coordinator

1. Send the protocol message with `t3_thread_send`, the known coordinator
   `threadId` and `mode: "auto"`, regardless of the coordinator's last known
   run state. Include the environment ID if the route supplies one.
2. If the ID is missing, or T3 rejects the send because the route is stale,
   run `puppet.py route` to find or confirm
   the coordinator's thread. Follow its thread-search hint if needed.
3. Send once to the refreshed thread with `mode: "auto"`. If T3 still
   cannot deliver or the lookup yields no T3 route, use `puppet.py tell`
   once as the inbox fallback.

Stop as soon as T3 accepts the message, including when it queues it.
A permission denial stops the sequence at any step (see Failures).

Coordinator assignments to members use `mode: "queue"` except for the
stale-thread case below.

When recording a JOIN, pass the dashboard link returned by the host with
`coordinator.py join --text "<JOIN line>" --session "<thread link>"`.
Keep the provider session ID in the JOIN. For an existing dashboard row,
set its link with `member update --name <member> --session "<thread link>"`.

## Remote coordinators

Use this route between coordinators. Each coordinator manages its own
members. Follow the [remote coordinator protocol](../remote-coordinators.md)
for the message and acknowledgment.

1. Run `t3_environment_links` on the sending machine. Select the intended
   peer by its `environmentId` and check its status and access. To send to
   a pre-existing coordinator thread, the user must pair the outbound link
   with **full access**. A lower-access link can change only threads started
   through that link. The target thread's runtime mode must also be within
   the sender's permissions.
2. Use `t3_thread_read` with the peer's `environmentId` and the remote
   coordinator's `threadId` to verify the thread. Pass the same two values
   to `t3_thread_send`, with the protocol text in `message` and
   `mode: "queue"`. Queue acceptance confirms submission. For a handoff,
   wait for the receiver's `CUSTODY ACCEPTED` before transferring ownership.
3. A link from A to B lets A send to B and read B's thread. With only that
   link, B can reply in its own thread and A can read the reply there.
   For B to send directly to A's pre-existing thread, B also needs an
   outbound full-access link to A. Verify that direction from B using
   A's environment and coordinator thread IDs.

## Failures

| Error | Meaning | Do this |
| --- | --- | --- |
| `parent_not_active` | Your own turn is not an active run, for example a scheduled turn | For a member report, follow the route refresh and fallback sequence above |
| `runtime_mode_escalation_denied` | The receiver runs in a higher runtime mode than the sender, as T3 Code sees it now | Do not work around it, and do not tell the user the mode as a fact. Check the receiver's `runtimeMode` in `t3_thread_list`, tell the user what you see, and retry once by thread id when the user says to |
| "No agent named ..." | The display name changed | Look up the route again; send by thread id |
| A socket `ENOENT` or "stale" | The session restarted | Look up the route again |
| "automatic permission approval review did not finish before its deadline" | The approval reviewer timed out; nothing was sent | Keep the same `clientRequestId` on the retry for that route |

For routes other than member to local coordinator, after one failed send, look up the route again and send once by the next
route. After a second failure, tell the user and keep the message for the
next try. Never send the same message by two routes that both work: the
receiver gets it twice.

## A member that is stale but has a running thread

Read the latest thread activity and check for an ongoing command, a pending
approval or a provider outage. Queue ordinary work while a turn is progressing.
Restart a turn only when it is confirmed stuck and interruption is authorized.
When several threads stall together, check the shared provider before
interrupting any individual worker.

## Starting sessions

- Run `coordinator.py enroll` successfully before launching the thread with
  its kickoff. The launch result gives you the thread ID. For JOIN, the
  worker uses the `provider` and `session` fields printed by `puppet.py host`.
  If enrollment is still pending, check the existing thread for a corrected
  JOIN. Process it with `coordinator.py join` and deliver the resulting WELCOME
  to that thread.
- Start each member at or below the coordinator's own runtime mode. A
  coordinator cannot send to a thread in a higher mode, so a member started
  above it is unreachable.
- A delegated child (a subagent or a delegated task) is for ephemeral or
  parallel work. A workstream that runs for days is its own top-level thread.
- Codex threads whose source is `guardian_review` are approval reviewers,
  not members or scouts.

## Codex sandbox

When the Codex sandbox refuses `puppet.py` and escalation is refused too, the
member cannot record its own state. A scout then puts its tick result in its
UPDATE (once per tick that changed something), and the coordinator records
each report with `member update`. That keeps the scout live in `member stale`.
A thread whose runtime mode does not allow escalation (for example `auto`)
refuses every helper call: only the user can change the thread's mode. Ask
the user once; until they do, use the UPDATE path above.
