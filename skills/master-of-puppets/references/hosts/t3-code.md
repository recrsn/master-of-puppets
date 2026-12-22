# T3 Code

## Workflow coordinator first

Inside T3 Code, if `~/.t3/workflows/mop/ROUTE.md` exists, read it first. It selects the stateless workflow coordinator (`mop/coord.py` + `mop/ROUTING.md`, [t3-workflows/README.md](t3-workflows/README.md)) and supersedes session-coordinator heartbeats and thread-routing boilerplate:

- Send messages with `python3 -I ~/.t3/workflows/mop/coord.py send "<message>"`.
- Inspect/update live state with `coord.py state`, `coord.py puppet upsert|park|unpark|remove`, `coord.py rule add|remove`, and `coord.py log`.
- Cross-machine delivery uses T3's linked-environment MCP tools (`t3_thread_send` / `t3_thread_launch`) automatically when an `environment` ID is set.
- Governance audits silently on schedule — never wake it for routine activity.

## T3 Code tool mapping

T3 Code runs Claude, Codex, and Antigravity ACP (Gemini). Match the bare tool name (`mcp__t3-code__`, `mcp__t3_code__`, `mcp_t3-code_`).

| Purpose | Do this |
| --- | --- |
| Thread / session ID | `$T3CODE_THREAD_ID` (all providers); Claude `$CLAUDE_CODE_SESSION_ID`; Codex `$CODEX_THREAD_ID`. |
| Find / read threads | `t3_thread_list`, `t3_thread_search`, `t3_thread_read`. |
| Send a message | `t3_thread_send` by stable thread ID (never display name). Add `environmentId` for linked machines (`t3_environment_links`). |
| Scheduled turn | `schedule_task` (keep one schedule, update its `scheduledTaskId` in place). **Antigravity ACP:** never call the built-in in-session `schedule` tool (even one-shot) from any role — it can leave subsequent `t3_thread_send` turns completing empty and drop alerts. Use Vector `track_signal` or T3 `schedule_task`. |
| Subagent | `delegate_task` (or provider native: Claude `Agent`, Codex `spawn_agent`, Antigravity `invoke_subagent`). |
| New top-level session (coordinators only) | `t3_thread_launch` with the enrollment line first and `runtimeMode` at or below your own. For a fresh worktree: `workspaceStrategy: {"type":"worktree","baseRef":"main","startFromOrigin":true}`. |
| PRs | `pull_request_create`, `link_pull_request` (full URL), `watch_pull_request`, `unwatch_pull_request` (when paused/held). |

## Reactive turns & quiet completion

- PR-watch notifications and background updates may arrive as user turns. Take any needed action and end cleanly without a local recap when nothing needs the user.
- **Never hold a turn open** waiting on multi-minute async work (CI, verification, deploys) or run blocking `gh pr checks --watch` loops. End the turn and let PR-watch, Vector webhooks, or coordinator messages wake a fresh turn.
- On an uneventful wake or no-reply broadcast, finish with an empty final response (or a single newline if Antigravity ACP requires non-empty output).

## Remote linked machines

1. Run `t3_environment_links` to find the peer's `environmentId` and verify status/access (sending to a pre-existing remote thread requires a **full-access** outbound link).
2. Pass `environmentId` + remote `threadId` to `t3_thread_read` / `t3_thread_send` (`mode: "queue"`).

## Failures

| Error | Action |
| --- | --- |
| `runtime_mode_escalation_denied` | Receiver is in a higher runtime mode than sender. Check `t3_thread_list` and report to the user; don't work around it. |
| Stale route / "No agent named ..." | Re-resolve by thread ID via `coord.py state` or `t3_thread_search`. |
| Approval reviewer timeout | Retry once with the same `clientRequestId`. |
| Several threads stalled together | Check the shared provider before interrupting individual threads. |
