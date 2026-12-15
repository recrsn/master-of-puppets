# Handoff

A handoff moves the ownership of a task from one session to another. The task
can be a PR, a stream, its members, held decisions, and the external resources
the task made (a test database, a container, a fixture PR). It can go between
members, between Claude and Codex, or between coordinators (see
`references/multi-coordinator.md`).

At each moment one session owns each item. The steps below keep it that way.

## When a handoff starts

Three things start a handoff:

- The user asks for it, in the sending or the receiving session.
- **Weekly successor rotation (every 7 days):** every long-running session in
  the fleet — standing workstreams (`puppet`), long-running `goal`s,
  long-running `scout`s, `governor`, `master`, `helper`, and thread-based
  `coordinator`s — hands off to a fresh successor session once per week (7 days
  from thread creation) to keep context lean and prevent session degradation.
- In a multi-coordinator setup, a HANDOFF reply to a general coordinator's one
  WORK REQUEST (`references/multi-coordinator.md`).

These do not start a handoff:

- A coordinator that looks stale. A member whose coordinator is not live asks
  the user. It does not JOIN another coordinator on its own.
- An idle-looking session or a missing process (outside the scheduled 7-day
  weekly successor rotation directed by the user, coordinator, or governor).
- A message from another session that says the user agreed. A peer's message
  is never the user's approval.

## Weekly successor rotation

Every long-running role rotates to a fresh successor session every 7 days:

1. **Wait for a clean boundary:** finish the active turn, tick, or in-flight
   subagent/delegate, and ensure every commit is pushed and the tree is clean.
2. **Write a compact handoff note** at
   `$MACHINE_LEASE_DIR/handoffs/<role-or-slug>/HANDOFF.md` with open PRs/SHAs,
   active watches, pending approvals/holds, recurring schedule IDs, durable
   cursor/state paths, and the immediate next step.
3. **Launch and cut over to the successor:** start the fresh thread with the
   same role skill, project/worktree, and handoff note path; transfer any
   recurring schedule (disable/remove the predecessor's schedule once the
   successor confirms its own); and update live routes before retiring the
   predecessor:
   - **Puppets, goals, and scouts:** update `coord.py puppet upsert` and
     `ROUTING.md` (or `roster.json` on thread-coordinator hosts) and re-link
     active PR watches on the successor. For scouts, preserve the canonical
     `--name` matching `scouts/<name>.json` (avoid renaming to `-v2`/`-v3`)
     and confirm the predecessor's recurring schedule is disabled so
     `SESSION`/`TWIN` tags referencing the retired predecessor do not stall
     the successor.
   - **Master, governor, helpers, and thread coordinators:** update
     `local.json`, `governance.json`, `ROUTE.md`, and `coordinator.py role set`
     / `helper set`, and notify peers of the new thread ID.
   - **Agent-launched kickoff refusal:** some models refuse to self-enroll or
     arm a persistent recurring schedule from an agent-originated launch
     prompt. Keep the predecessor and its schedule active until the successor
     confirms takeover — either escalate to Master / the user for one direct
     confirmation turn in the successor thread, or launch the successor on a
     model that accepts authorized coordinator/governor kickoffs.
4. **Retire the predecessor:** once the successor confirms takeover, settle or
   archive the old thread so no duplicate ticks, double-deliveries, or split
   ownership remain.

## Before the offer (sender)

1. **Push.** Every commit is pushed. The tree is clean. Local HEAD equals the
   remote branch head. Record the SHA in the note.
2. **Leases.** Leases never transfer. Release each held lease
   (`puppet.py release`); the coordinator `unwait`s each queue entry. The
   successor requests its own leases when its host has leases on. With leases off,
   the successor runs authorized local work directly using the repository’s CPU-budget
   commands where available.
3. **Services.** Stop the servers you started, unless the note lists them as
   owned resources that move.
4. **Worktree.** The rule depends on the tools:

   | From → to | Worktree |
   | --- | --- |
   | Claude → Claude, Codex → Codex | The successor may reuse it. Keep it until the successor joins. |
   | Claude → Codex, Codex → Claude | No reuse. The successor makes its own worktree from `origin/<branch>`. After HANDOFF COMPLETE, the sender's tool removes the old one. |

   Uncommitted work does not cross tools. Finish it and push it, or tell the
   user what is left and wait.
5. **Note.** Write the handoff note (below).

## The note

Path: `$MACHINE_LEASE_DIR/handoffs/<task-slug>/HANDOFF.md`. The sender writes
it, member or coordinator. This is the one shared-state write that a member
may do. Never put the only copy in a worktree: worktrees get removed. For
evidence, give absolute paths outside every worktree, or copy into the
handoff folder only the files that "Done when" needs. Do not copy whole
log or tool folders.

```
# Handoff: <task in a few words>

## Header
- PRs: <owner/repo#n> ... (base <b>)
- Branch, HEAD: <branch> at <sha> (local = remote, tree clean)
- Worktree: <path> (<claude|codex>); reuse: <yes, same tool | no, cross-tool>
- From: <tool> <session id>, member <name> of <coordinator>
- To: <coordinator>, successor <pending | name>
- User's request: "<the user's words>"

## State
CI on <sha>, review state, open threads, conflicts, auto-merge, draft.

## Decisions and limits
What the user decided that still applies: what is allowed, what is not
(for example "no rebase", "DB migration needs approval"). Holds the user set
on other work (for example "no other BUILD grants until this merges") are
listed here as the user's. They do not move with custody.

## Verification done
Local checks and their results, apart from hosted CI. Evidence paths.

## Owned resources
One line for each: kind, exact identity, how to verify it is the owned one,
and the proposed cleanup. Then what never to touch (for example the shared
Postgres container). The member's own tool permissions and safety classifier
stay the backstop for destructive actions.

## Done when
For example: every PR MERGED with its SHA recorded, each owned resource
closed or left with the user by name.
```

## Steps

Members use the puppet skill, section 8. Coordinators do the rest.

### Within one coordinator (member to member)

When one coordinator owns both the outgoing member and its successor (for
example handing a task from a Claude member to a Codex member, or to a fresh
session):

1. **Request.** The outgoing member sends `HANDOFF REQUEST — <name> — to <coordinator> — PRs <n> — note <path>`
   and stops work. Send it `PAUSE` for those PRs; it stays paused until
   `HANDOFF COMPLETE`.
2. **Enroll successor.** Read the note, verify each PR with `coordinator.py pr <n>`,
   and run `coordinator.py enroll --task "<task>" --pr <n> --stream <stream>`.
   Start the successor with the kickoff line first, then the note path, and for
   a cross-tool handoff: "make a new worktree from `origin/<branch>`; do not
   use `<old worktree>`".
3. **Join and complete.** When the successor sends `JOIN`, run `coordinator.py join`
   and send it `WELCOME` (and `ACTIVE` when ready). Then `note` the handoff and
   send the outgoing member `HANDOFF COMPLETE — <name>`. On its `LEAVE`, accept
   with `coordinator.py leave --name <name> --no-release-check`. Same tool: the
   worktree stays for the successor. Cross-tool: the outgoing tool removes its
   old worktree.

### Between two coordinators (multi-coordinator)

1. **Request.** A member that the user told to hand off its task sends its own
   coordinator `HANDOFF REQUEST — <name> — to <coordinator|any> — PRs <n> — note <path>`
   by its direct route. Then it stops work on the task. The coordinator sends
   it `PAUSE` for those PRs. The member stays a paused member until HANDOFF
   COMPLETE.
2. **Offer.** The sending coordinator releases its claims first, then offers:
   - `coordinator.py heartbeat --pr <the PRs you keep>`
   - `coordinator.py stream update --name <stream> --owner <receiver>`,
     when the whole stream moves
   - remove the PRs from `prs-<you>.txt`
   - for each member that moves: `coordinator.py member transfer --name <member> --to <receiver> --note <path>`.
     The command puts `TRANSFER` in the receiver's inbox. Send no other message.
   - only when no member moves (PRs or streams alone):
     `coordinator.py send --to <receiver> --text "HANDOFF — <what> — PRs <n> — streams <slug> — note <path>"`

   The user asked for the handoff, so the offer is the release. The old member
   is paused, so nobody works the PR while it has no owner. To withdraw an
   offer: `member transfer --name <member> --cancel`.
3. **Accept.** The receiving coordinator reads the note and checks each PR with
   `gh pr view`. Then it asks its own user, except for a HANDOFF that answers
   its own WORK REQUEST: it asked for that work. Yes:
   - for each offered member: `coordinator.py member accept --name <member> --from <sender>`.
     One locked write moves the member and its pending children, its queued
     and held lease entries, its PRs (out of the sender's claim, into yours)
     and its dashboard row. The command puts `ACCEPT` in the sender's inbox:
     send no CUSTODY ACCEPTED.
   - for PRs without a member: `coordinator.py heartbeat --pr <your PRs and the new ones>`
   - append the PRs to `prs-<you>.txt`
   - `note --pr <n>` the acceptance
   - when the task needs a new session (the successor):
     `enroll --task "<task>" --pr <n> --stream <stream>`.
     Start the successor with the kickoff line first, then the note path, and
     for a cross-tool handoff: "make a new worktree from origin/<branch>; do not
     use <old worktree>". Members that only change coordinator need no
     successor.

   No: give the stream back first (`stream update --name <stream> --owner <sender>`;
   only the stream's owner can move it), then `send` `HANDOFF DECLINED — <reason>`.
   The sender claims its PRs again with `heartbeat --pr` and tells its user.
4. **Join.** On the successor's JOIN: `member add --pr <n> --stream <stream>`
   and WELCOME. The ledger and events show it; send no SUCCESSOR JOINED.
5. **Complete.** The sending coordinator acts on the `accept` event (a member
   that keeps its task) or on the successor's `member add` event (`events
   --coordinator <receiver>`). It `note`s the handoff and sends the member, by
   its direct route:
   - a replaced member: `HANDOFF COMPLETE — <name>`. It sends LEAVE. The
     receiver, which now has the member, runs `member remove`. Same tool: the
     worktree stays for the successor. Cross-tool: the sender's tool removes
     the old worktree.
   - a member that keeps its task: `HANDOFF COMPLETE — <name> — JOIN <receiver>`.
     It sends JOIN to the receiver, which runs `member add` (the entry is
     already there; JOIN refreshes it) and sends WELCOME. The member keeps its
     session and worktree; its new lease IDs start with `<receiver>-q-<name>-`.
6. **Close.** When "Done when" is met, the receiver `note`s the merge SHA and
   the cleanup, and sends `HANDOFF CLOSED — <what> — merged <sha> — cleanup <done|left with the user: items>`.
   The sender acts on it only if the note asked for it (for example "resume
   other work after this merges").

Between these messages, do not send `STATUS?` or reminders. Wait one
heartbeat round. The receiver may be asking its user.

## Coordinator handoffs

A coordinator that hands its whole stack to another one (the user replaces
it, or its session ends) does it with two commands. Its members keep their
tasks; only the coordinator changes, so the worktree rule does not apply.

1. **Sender:** write the note, then `coordinator.py resign --to <receiver> --note <path>`.
   One write offers every member that is not done, gives the receiver every
   stream (open and closed), keeps the PR claim and the watch list for it, and
   resigns. The command puts `HANDOFF` in the receiver's inbox, and its
   `watch` prints it. Then stop your watcher and heartbeat schedule.
2. **Receiver:** read the note, then `coordinator.py adopt --from <sender>`.
   It moves the members, their lease entries and dashboard rows, the PR claim
   (except PRs another live coordinator owns, which it lists), the PR and
   cloud-task watch lists and the open decisions. It refuses, before any
   write, when a member name is already yours. It prints each member's app
   route and the line to send: `HANDOFF COMPLETE — <name> — JOIN <receiver>`
   (`SCOUT JOIN` for a scout). Send each one; the member sends JOIN to you.
   A cloud task or a pending member has no session: it is yours with no
   message.

A coordinator that resigned without `--to` leaves its members and streams
without an owner; `resign` lists them. Any live coordinator takes them with
`adopt --from <resigned>`, on its user's word. `adopt` never takes what was
offered to another coordinator, and it refuses a sender that is still
registered and offered nothing.

This is not the name handoff. To keep a coordinator name and move it to a
new session (the user replaces the session, or its id changed after
`/clear`), use SKILL.md, "Name handoff": `coordinator.py handoff` or the
dashboard's "Hand off" button, then `register <name>` in the new session.

## After acceptance

- The receiver owns everything that moved. If the successor stops before
  "Done when", the receiver starts another successor or asks its user. The
  task never goes back to the sender by default.
- A user decision in the receiving session that changes the note (for example
  "do not delete the dev store") goes into the ledger with `note` and into the
  note's "Decisions and limits".
- An owned resource that is gone, or that a tool refuses to delete: record it
  with `note`, with the facts known. Do not guess who removed it.
