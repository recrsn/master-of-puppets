# Vector MCP Integration (Optional)

Read this reference only if your setup uses the **Vector** MCP server for human
decisions, alerts, and status updates. Setups without Vector continue using the
Master thread and local coordinator routes unchanged.

## Role in a master-of-puppets fleet

When Vector is enabled (`vector.enabled: true` in workflow config), Vector is
the sole surface for human-facing decisions, alerts, and status updates:

- **Puppets (decisions, alerts & updates):**
  - **Decisions (`WS -> Vector -> Webhook -> Decision Advisor -> Vector -> WS`):** Call `record_decision` directly in Vector (setting `source` to your canonical puppet slug and `metadata: { requesterThread: $T3CODE_THREAD_ID, requesterEnvironment }` — always use the raw thread ID, never a puppet slug — plus explicit `options`, `links`, and `dedupeKey`). Every decision gets a single durable audit trail in Vector from creation. When `decision.created` webhooks are subscribed, `mop-<space>-vector-webhook` forwards new decisions to the **Decision Advisor** first (skipping items already marked `metadata.advisorReviewed: true` or `source: "decision-advisor"`). When resolved (by Advisor or human), `mop-<space>-vector-webhook` delivers the verbatim answer straight back to `requesterThread` (`delivered_direct`), resolving puppet slugs against coordinator state if a caller accidentally passed one. *(If `decision.created` webhooks are not yet active on your Vector server, route via `coord.py send` per `ROUTING.md` so Advisor still triages first.)*
  - **Alerts & milestones:** when working on a routed Vector alert (`alt_...`), update progress directly via `update_item` (`itemId`, `status: "acknowledged"`, concise `summary`) while working and close it (`status: "resolved"` with root-cause/fix/recovery evidence in `summary`) once handled or verified recovered. Use `record_update` directly for non-actionable milestones instead of sending FYI updates through `coord.py send`.
- **Decision Advisor (`advisor`):** Woken by `mop-<space>-vector-webhook` on `decision.created` (or Coordinator fallback), independently critiques options, and writes back through Vector:
  - *Autonomous resolution:* calls `resolve_decision` (`metadata: { resolvedBy: "decision-advisor", advisorReviewed: true }`) — webhook delivers to the requesting WS and skips self-learning.
  - *Partial split (`partial_split`):* records a narrow follow-up `record_decision` (`metadata: { advisorReviewed: true, parentDecisionId, requesterThread, requesterEnvironment }`) for ONLY the genuine human blocker, and resolves the original decision via `resolve_decision` (`resolvedBy: "decision-advisor"`) so the WS unblocks immediately.
  - *Genuine human blocker:* calls `update_item` to attach its independent critique, trade-offs, and recommendation + `metadata: { advisorReviewed: true }`, leaving the decision `pending` for the user.
  - *Learning loop:* whenever `decision.resolved` fires for a **human-resolved** decision (`resolvedBy !== "decision-advisor"`), `mop-<space>-vector-webhook` delivers the verbatim resolution to the requesting puppet **and** sends `[Coordinator advisor-learn]` to the Advisor so it records reusable precedents under `$MOP_STATE_DIR/advisor/`.
- **Coordinator workflow (`t3-workflows`):** Never messages the Master thread (`fallbackToMaster` defaults to `false`). Handles `decision.created` (routing to `advisor`), `decision.resolved` (routing to `requesterThread` + human-only `advisor-learn`), and `alert.updated` webhooks; retains `escalate_master` → `advisor` fallback for messages sent via `coord.py send`. P0/P1/unowned alerts and milestone updates go directly to Vector MCP (`record_alert`, `record_update`).
- **Governor:** Uses Vector MCP (`record_decision`, `record_alert`,
  `record_update`) for human decisions and escalations instead of messaging the
  Master thread.
- **Master:** Reads and manages human decisions, alerts, and updates through
  Vector MCP (`list_items`, `get_item`, `resolve_decision`, `update_item`),
  coordinates fleet operations with Governor, and may still send new user tasks
  or directives *to* the coordinator workflow (`route_work`, `launch_thread`,
  `update_puppet`).

| Signal | Vector MCP tool | Notes |
|---|---|---|
| Pending human decision / approval | `record_decision` | Short `title`, 1-line `summary`, `category`, `severity`, `source`, stable `dedupeKey`, `links`, optional custom `options`, and `metadata` (include `requesterThread` / `requesterEnvironment` when a workflow routes the answer back). |
| Waiting for a human answer | `wait_for_decision` / HTTP `/api/items/<id>/wait` / MCP Events / Webhooks | Prefer event-driven delivery where supported (see below). Never re-record a decision while waiting. |
| Production / operational alert | `record_alert` | Set `dedupeKey` for idempotency and transition `state: "firing"` → `"resolved"` on recovery. |
| Milestone / deploy / FYI update | `record_update` | Chronological feed without interrupting pending decisions. |
| Read / update / resolve | `get_item`, `list_items`, `update_item`, `resolve_decision` | Agents only call `resolve_decision` when explicitly authorized; read `resolution.note` verbatim. |
| Manage Vector scouts | `list_scouts`, `get_scout`, `save_scout`, `run_scout` | Inspect, create/update (starts disabled unless `enabled: true`), and trigger on-demand runs with a specific `reason`. |
| Track release/service signals | `track_signal` | Idempotently register a watch (`pr:<owner>/<repo>#<number>`, `deploy:<env>/<id>`, or `service:<name>`) and signal expectation on a Vector scout; calling again with the same keys returns current status. |

## Event-driven waiting & resolution ladder

Prefer the lowest-overhead mechanism supported by the caller's host:

1. **MCP Events (`io.modelcontextprotocol/events`, SEP-3415):** Where the client
   or host supports MCP Events, subscribe via `events/subscribe` (live SSE push
   over `GET /mcp`, or `resources/subscribe`) for `decision.resolved` events
   instead of polling.
2. **T3 Workflow Webhooks (default for `t3-workflows`, `waitMode: "webhook"`):**
   `coordinator.ts` registers `mop-<space>-vector-webhook` with
   `triggers: [webhook("vector")]` and `payload: WebhookRequest`. Run
   `t3 workflow hooks` to get its secret hook path, prepend your T3 server
   origin, and subscribe Vector's `decision.resolved` and `alert.updated`
   events (`events/subscribe`, `deliveryMode: "webhook"`):
   - **`decision.resolved`:** When `mop-<space>` records a decision, it
     suspends on `wait("vector-decision", { channel: "vector:" + itemId, timeout: "7 days" })`
     (zero polling, zero open sockets, survives restarts) and wakes immediately
     when the webhook calls `signal({ workflow, channel })`.
   - **`alert.updated` (Scout → Vector → Coordinator):** Scouts call
     `record_alert` directly in Vector with a stable `dedupeKey` and
     `state: "firing" | "resolved"`. Vector deduplicates repeat fires and emits
     `alert.updated` on new alerts, status transitions, and severity changes;
     `mop-<space>-vector-webhook` filters out `acknowledged`/`silenced` and
     coordinator-origin events and starts `mop-<space>` to route the alert to
     the owning `WS:` thread per `ROUTING.md` (including the exact `alt_...`
     `itemId` so the owning workstream updates progress via `update_item`
     `acknowledged` and closes it `resolved` with evidence when done).
3. **Durable HTTP / MCP Blocking Wait fallback (`waitMode: "poll"`):**
   - **Workflow coordinator (`coordinator.ts`):** When `decide` records a
     decision (`waitSeconds: 0` so the decision turn returns immediately) and
     returns `vectorItemId`, the workflow runs a zero-LLM durable `step()` loop
     calling `GET <vector.url>/api/items/<id>/wait?timeout=50` until resolved
     or withdrawn, then delivers `[Coordinator decision <action>] ...` with the
     person's verbatim `resolution.note` back to the requesting puppet.
   - **Interactive agent session:** Pass `waitSeconds` (up to `55`) to
     `record_decision` when you cannot continue without the answer; if
     `timedOut: true`, call `wait_for_decision(itemId)` to keep waiting.

## Resolution handling

- **`approved` / `denied` / `custom`:** Read `resolution.note` (and
  `resolution.optionId` for custom choices) and follow the person's note word
  for word.
- **`held`:** The person deferred the decision. Stop waiting, notify the
  requesting puppet (or do other work), and check back later only when needed.
- **Fallback:** If Vector is unreachable and a Master thread is configured,
  fall back to the Master thread / offline outbox so urgent items are not lost.

## Vector Scouts & Signal Tracking

In addition to standalone host-scheduled scouts (which use `memory.ts` notes), Vector can host **managed scouts** with built-in Markdown notebooks, JSON state, triggers, and structured signal watches:

- **Discover & inspect (`list_scouts`, `get_scout`):** List configured scouts, their status, triggers, and last run; call `get_scout(scout)` to read a scout's instructions, notebook, JSON state, triggers, and recent run summaries.
- **Create or update (`save_scout`):** Partial-update by stable lowercase slug `name` (e.g. `release-watch`). New scouts start disabled unless `enabled: true`.
  - **Two-tier model split:** Set `checkerModel` to a fast/cheap model for routine interval wakes that re-read saved signal recipes and escalate to the main `model` only when something looks off (set `checkerModel: null` to run every wake on `model`).
  - **Triggers:** `{"kind":"interval","everyMinutes":N}`, `{"kind":"event","changes":["created","updated","resolved"], ...}` (reacting to matching Vector item changes with `cooldownSeconds`), and `{"kind":"webhook"}` (`POST /api/scouts/<id>/trigger`).
- **Track post-release or service signals (`track_signal`):** Puppets (after merging/deploying a PR) or coordinators can ask a Vector scout to verify a specific signal for a subject:
  - `watch.key`: canonical subject key — `pr:<owner>/<repo>#<number>`, `deploy:<env>/<id>`, or `service:<name>` (with `title`, `url`, `detailsMd`, `windowMinutes`, and optional delayed soak wake via `checkAt` or `checkInMinutes` + `checkReason`).
  - `signal`: plain-language `name` (<=80 chars), `request` (what to check — the scout writes the exact query recipe), `expect` (healthy rule, e.g. `below 0.5%`), optional `limit`/`unit`, and `breachAfter` (consecutive breaches required, default `1`).
  - **Idempotent:** Calling `track_signal` again with the same `scout`, `watch.key`, and `signal.key` returns the existing watch and latest signal results without duplicating it. Pass `wake: true` to run immediately instead of waiting for the next interval.
- **On-demand checks (`run_scout`):** Start a run immediately (even if the scout is disabled) with a concrete `reason` (for example `"re-check pr:owner/repo#812 now"`). If the scout is already busy, the request rides on its next run; read the outcome via `get_scout`.

## Workflow configuration (`local.json`)

```json
{
  "advisor": {
    "thread": "optional-advisor-thread-id",
    "environment": "optional-linked-environment-id"
  },
  "vector": {
    "enabled": true,
    "url": "http://127.0.0.1:4310",
    "waitMode": "webhook",
    "waitTimeout": "7 days",
    "waitTimeoutSeconds": 50,
    "maxWaitPolls": 360,
    "fallbackToMaster": false
  }
}
```

When `vector.enabled` is `true`, `master` becomes optional in `local.json`.
When `vector.enabled` is `false` or omitted, the workflow runs identically to a
non-Vector setup.
