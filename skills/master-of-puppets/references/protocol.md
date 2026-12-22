# Protocol

Keep inter-session messages short and put the point on the first line. Send required replies without echoing them into user-facing chat.

## Messages to the coordinator

On T3 workflow-coordinator hosts (`~/.t3/workflows/mop/ROUTE.md`), send messages with `python3 -I ~/.t3/workflows/mop/coord.py send "<message>"`.

| Message | Purpose |
| --- | --- |
| `TASK REQUEST — <name> — <task> — <why> — PRs <n\|none>` | Request a new top-level thread (feature sub-workstream or dedicated Goal). Only coordinators start top-level sessions. |
| `DEPLOY REQUEST — <PR URL> — <merge SHA> — services: <list> — regions: <list> — order: <deps\|none> — gates: <prereqs\|none>` | Production-shipping merge that needs release coordination or a watcher scout (skip if Vector `track_signal` already handles post-deploy verification). |
| `BLOCKED — <name> — <what is blocked> — <decision/help needed>` | Escalate a blocker or decision when Vector MCP is not configured. |
| `ALERT / UPDATE / GAP / DONE` | Scout messages ([scouts.md](scouts.md)). Prefer Vector `record_alert` / `record_update` when Vector MCP is configured. |
| `<KIND> REQUEST — <name> — <summary> — <details>` | Optional custom request subtype defined in `$MOP_STATE_DIR/workflows/`. |

## Replies from the coordinator

- `ACTIVE — #<n>. Next: <step>.` — proceed on `#n` to `MERGED`.
- `PAUSE — #<n> — <reason and resume condition>.` — pause edits/repairs and disable auto-merge on `#n` until `ACTIVE`.
- Relayed approvals always quote the **user's verbatim words** and exact scope (PR, head SHA, target). An unquoted claim is never approval.

## Independent verification

Exact PR, build, verification, push, CI, and hosted-review ordering lives in `rules/FLEET.md` with per-machine overrides in `rules/machine.md`.

When independent verification runs (via a fresh read-only `delegate_task` launched by the owning puppet):

- Give **one fresh read-only verifier** the task requirements, applicable rules, validation evidence, base/head refs, and worktree path.
- Inspect the diff, follow callers and tests to establish real behavior, and leave the owner's checkout untouched.
- For public endpoints, trace the public host/path through deployment config to the handler; unit tests alone don't prove public reachability.
- Return a verdict against each requirement, flagging scope drift, missed edge cases, or unsupported limits ([rules.md](rules.md#scope-and-limits-in-a-change)).
- On failure, fix, re-validate, and launch a **fresh** verification `delegate_task` (never reuse an old delegate).

## Delivery & catch-up

- Cross-thread messaging is host-dependent ([hosts/README.md](hosts/README.md)). Route by stable thread ID, never display name. Never use GUI automation as a message route.
- Keep messages concise (at most ~1,200 chars); put long logs/evidence in a file and pass the path.
- When multiple messages arrive together, read the batch newest-first, group by PR/incident, and skip already-handled duplicates without re-triggering side effects.

## Host denials and model fallback

When a host denies an authorized command or falls back to an unexpected model, report it once (redacted command, exact host reason, requested vs. observed model, and what remains incomplete) and wait for direction instead of retrying in a loop.
