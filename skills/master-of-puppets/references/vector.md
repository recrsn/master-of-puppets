# Vector MCP Integration (Optional)

Read this reference only if your setup uses the **Vector** MCP server for human
decisions, alerts, and status updates. Setups without Vector continue using the
Master thread and local coordinator routes unchanged.

## Role in a master-of-puppets fleet

When Vector is enabled (`vector.enabled: true` in workflow config), Vector is
the sole surface for human-facing decisions, alerts, and status updates:

- **Puppets (direct decisions, alerts & updates):** When Vector MCP is available to a
  puppet, call `record_decision` directly (setting `source` to your canonical
  puppet slug and `metadata: { requesterThread: $T3CODE_THREAD_ID, requesterEnvironment }` —
  always use the raw thread ID, never a puppet slug — plus explicit `options`,
  `links`, and `dedupeKey`). When the human resolves it,
  `mop-<space>-vector-webhook` delivers the verbatim answer straight back to
  `requesterThread` (`delivered_direct`), resolving puppet slugs against
  coordinator state if a caller accidentally passed one. When working on a
  routed Vector alert (`alt_...`), update progress directly via `update_item`
  (`itemId`, `status: "acknowledged"`, concise `summary`) while working and
  close it (`status: "resolved"` with root-cause/fix/recovery evidence in
  `summary`) once handled or verified recovered. Use `record_update`
  directly for non-actionable milestones instead of sending FYI updates through
  `coord.py send`.
- **Coordinator workflow (`t3-workflows`):** Never messages the Master thread
  (`fallbackToMaster` defaults to `false`). All human decisions, P0/P1/unowned
  alerts, and milestone updates go to Vector MCP (`record_decision`,
  `record_alert`, `record_update`), and decision resolutions route back to the
  requesting puppet via webhook + signal.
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

## Workflow configuration (`local.json`)

```json
{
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
