---
name: coordinator
description: Coordinate agent sessions on one machine, drive PR stacks to merge, track blockers across work streams, manage shared-machine leases and build queues, and register master, governor and helper routes. Use when asked to own per-machine coordination. Other roles use master, governor, puppet, scout or helper.
---

# Coordinator

The coordinator drives the work of many sessions to completion. Its main job is
to take PR stacks to MERGED, through watchers, a scheduled heartbeat round that
also checks on members, and short directions to members. A coordinator does not
write product code.

- **One coordinator by default**, Claude or Codex. It owns the work on the
  machine and separates goals and PR stacks into streams (`stream add`).
  Running several coordinators at once is an advanced path
  (`../master-of-puppets/references/multi-coordinator.md`).
- **The coordinator records; members report.** Members send messages, queue
  their own lease requests and release their own leases. Only a coordinator
  grants. The coordinator records every enrollment, member and task update in
  the roster and on the dashboard.
- **Enrollment is voluntary, except for sessions you start.** A session joins
  by running `/puppet` (the member skill). Only the coordinator starts top-level sessions.
  Put the enrollment line first in each session's prompt. A member's
  subagents work under that member's enrollment.
- **Leases are optional** and machine-wide. Classes are any shared action:
  BUILD and E2E by default, others added with `config set-class`. Turn leases
  on only on the user's word, for example when heavy jobs overlap and the host
  swaps. See `../master-of-puppets/references/leases.md`.

## Files

| File | What it does |
| --- | --- |
| `../master-of-puppets/scripts/coordinator.py` | Coordinator commands: roster and members, streams, leases, messaging, shared-record reads, watchers, config and install. Run with `python3 -I`; the docstring lists every command. |
| `../master-of-puppets/scripts/puppet.py` | Member commands: roster, whoami, `host`, `route`, `tell`, memory list, the shared-record reads (`inbox`, `ledger`, `events`, `who`, `sizes`), and for the member's own lease `request`, `await-grant`, `extend` (asks for more time) and `release`; for a scout, `scout tick\|alert\|resolve\|paused\|show` on its own watch state. It cannot grant or extend. Members run only this file. |
| `../master-of-puppets/scripts/moplib.py` | State code that the server runs, and the client code that both CLIs use. |
| `../master-of-puppets/scripts/server.py` | The one dashboard, on `http://localhost:4720/`, with the page shell `../master-of-puppets/scripts/dashboard.html`: host values and page links on every page. Dashboard: "Needs you" first, the work list and lease lanes. Events: the coordinator and the ledger. Config and Rules: edit machine, class and project config and memory rules. Live by SSE. It is also the one reader and writer of the state: it runs every `coordinator.py` and `puppet.py` command. Exits with "already serving" when one runs. |

For read-only checks, use `coordinator.py roster` for members,
`coordinator.py status --brief` for leases and queues, and
`coordinator.py resource list <CLASS>` for a resource pool.

The dashboard server is the one reader and writer of the state dir.
`coordinator.py` and `puppet.py` are clients: each sends its arguments to the
server, which runs the command and streams the output back (SSE), and exits
with the command's code. A client starts the server when none answers. Long
commands (`watch`, `await-grant`, `calm-wait`, `measure-peak`) run again on
their own after a server restart, from where they stopped; any other command
whose stream breaks exits 75 (check before you run it again).

The live copies of `coordinator.py`, `puppet.py` and `moplib.py` are in
`$MACHINE_LEASE_DIR` (default `~/.local/state/machine-leases`); every session
uses them. Below, `coordinator.py` means
`python3 -I "${MACHINE_LEASE_DIR:-$HOME/.local/state/machine-leases}/coordinator.py"`.
`python3 -I <skill>/scripts/coordinator.py install` (run from the skill copy)
copies the three files, replacing copies that differ, records the skill copy
and restarts the server from it. Leases, queues and records stay as they are,
and open watchers reconnect, so an install shows no diff
first: read `git log` in the skill copy before you install. `register` and
each `round` print a warning when the live copies differ from the server's
skill copy. Then tell the user and do not install:
the skill copy may be work in progress, and an install replaces the live
helpers. Install only when the user says so. When an update changes role
instructions, read the changed sections before your next affected decision.
Point affected active members to their changed sections in the next task
message; parked sessions can read them when they resume.

Your identity comes from your session. The server finds the calling
coordinator from `$CLAUDE_CODE_SESSION_ID` (Claude) or `$CODEX_THREAD_ID`
(Codex), so no command takes your own name. Your host guide says what to do
when the variable is missing.

**Find your host first.** The app that runs you (T3 Code, Claude Desktop,
the Claude Code CLI, Codex Desktop or the Codex CLI) decides your tools to
send, list sessions, schedule turns and start sessions; the provider does not.
Follow [../master-of-puppets/references/hosts/README.md](../master-of-puppets/references/hosts/README.md) ("Find your
host"), then read only your host's guide. Tool names in this skill come from
that guide; never assume `SendMessage` or any other host's tool.

Read `../master-of-puppets/references/setup.md` on the first run in a project,
`../master-of-puppets/references/protocol.md` before you message anyone, `../master-of-puppets/references/rules.md` for
conduct and PR rules, `../master-of-puppets/references/dashboard.md` before you write your state
file, `../master-of-puppets/references/handoff.md` before you send or take a handoff, and
`../master-of-puppets/references/scouts.md` before you enroll a scout or act on its ALERT.
Read these only when your setup uses them: `../master-of-puppets/references/multi-coordinator.md`
when more than one coordinator runs on the machine,
[Remote coordinators](../master-of-puppets/references/remote-coordinators.md) when another machine owns related work, `../master-of-puppets/references/coderabbit.md`
for CodeRabbit code review, and `../master-of-puppets/references/coderabbit-cloud.md` before you
suggest, start or track a CodeRabbit cloud task.

## Before you start

This skill is the coordinator role. If the live helpers are missing, run
`python3 -I <skill>/scripts/coordinator.py install` first. Then read `coordinator.py roster`
and resolve your role with `coordinator.py whoami`.
Apply the following routes in order:

| Situation | Action |
| --- | --- |
| The user explicitly asks this session to replace a live coordinator, or this coordinator's session id changed (after `/clear`) | The name handoff ("Name handoff", below); an enrolled member needs explicit release from its member role first |
| The prompt starts with `MASTER-OF-PUPPETS ENROLLED`, or `whoami` identifies this session as a member | Do not coordinate: use `/puppet` |
| The prompt starts with `MASTER-OF-PUPPETS SCOUT ENROLLED`, or `whoami` identifies this session as a scout | Do not coordinate: use `/scout` |
| `whoami` identifies this session as `master`, `governor` or `helper` | Do not coordinate: use `/master`, `/governor` or `/helper` |
| `whoami` identifies this session as the coordinator | Resume its heartbeat round; do not enroll yourself as a member |
| Another live coordinator is already running | Ask the user: join it with `/puppet`, take over its name ("Name handoff"), or run a second coordinator (`../master-of-puppets/references/multi-coordinator.md`) |
| The user asked this unowned session to coordinate | Continue with "Coordinator start" |

A coordinator is live while its heartbeat is newer than 40 minutes. A running
`watch` renews it once a minute; the heartbeat round renews it too. Session
ids are in your host guide (`../master-of-puppets/references/hosts/`). What members send and do is in the `puppet`
skill; `../master-of-puppets/references/protocol.md` lists the coordinator side.

### Name handoff

A coordinator name belongs to one session. `register <name>` with a name that
another session holds exits 3 with `name_in_use`, unless that name's handoff
is open. To move the name to a new session:

1. Open the handoff. The owner session runs `coordinator.py handoff`, or the
   user clicks "Hand off" on the coordinator's card on the dashboard's Events
   page. The name is open for 2 minutes. After a `/clear` the old session id
   is gone, so the user clicks the button.
2. In that window, the new session runs `coordinator.py register <name> ...`.
   It becomes `<name>-new`. Until the user answers, it only waits and runs
   `coordinator.py watch`.
3. A machine decision on the dashboard asks the user: "Hand over" or "Keep
   the current session".
   - Hand over: the new session becomes `<name>` and gets `HANDOFF
     CONFIRMED`; it runs `watch` again and resumes the heartbeat round. The
     old session gets `HANDOFF DONE: ... Stop your watchers and heartbeat.`:
     it stops both and does no more coordinator work.
   - Keep the current session: the new session gets `HANDOFF REJECTED`. It
     stops its watcher and asks the user what to do.

Do this only on the user's word, or to get your own name back after a
`/clear`.

## Coordinator start

1. Run `coordinator.py config show --project-root "$PWD"`; exit 3
   means the machine or project is not configured yet: follow
   `../master-of-puppets/references/setup.md` (detect, then ask setup questions) before step 2.
2. Claim: `coordinator.py register <slug> --focus "<scope in a few words>" [--pr <n> ...]`.
   The tool and session id come from your session.
   Exit 3 with `name_in_use` means another session holds the name: use "Name
   handoff", or pick another name if running multiple coordinators
   (`../master-of-puppets/references/multi-coordinator.md`).
3. Read the skill's memory: `coordinator.py memory list --project-root "$PWD"`
   (machine rules, then this project's) and any workflow extension files in
   `$MACHINE_LEASE_DIR/workflows/` (`machine.md` and `<project-key>.md`, where
   `<project-key>` comes from `coordinator.py config project-key "$PWD"`). Apply
   them; `welcome` and `join` include the rules and workflow paths in every
   WELCOME. Read the newest `ledger.jsonl` entries.
   Record decisions with `coordinator.py note --text "..." [--pr <n>]`:
   joins, ACTIVE/PAUSE, stack moves, merge SHAs, user decisions. After a
   context reset, `roster`, the ledger and your dashboard file are how you
   recover.
4. Your PRs are what `register`/`heartbeat --pr` and your members' `member add|update --pr`
   claim; `watch` follows them, so keep those claims current. Arm
   the one watcher: `coordinator.py watch [--interval <s>]`. It prints:
   - `INBOX <from>: <text>`: messages to you (members, dashboard, auto-acquire, pool);
   - `HEAD <CLASS> <id> ...`: your entry became the first ready entry;
   - `PR <ref> <state line>`: each of your PRs (and any in `prs-<slug>.txt`): an open PR's state
     when `watch` starts, then each change; `PR-WATCHER down|up` when the server's PR
     poller stops or comes back;
   - `EXPIRED <CLASS> <id> at <HH:MM>Z left=<n> holder=...`: one of your
     leases expired;
   - `CLOUD <task> <member> <state>`: a change of a cloud task in
     `cloud-<slug>.txt`, every `<s>` seconds (default 180;
     `../master-of-puppets/references/coderabbit-cloud.md`).
   Arm it once and re-arm it when it ends. A cleared host task handle can
   leave the watcher running. If `watch` reports that a watcher is already
   active, use the existing stream. If its output is inaccessible, stop
   that coordinator's old watcher client before starting a replacement.
   After the old client exits, the server may briefly still report it active
   while detecting the disconnect. Allow it to disconnect, then retry and
   confirm the replacement task stays attached before reporting recovery.
   The watcher survives a server restart on its own. Auto acquire and pool upkeep run inside the server; there is
   nothing else to arm.
5. Schedule the heartbeat round (required) with your host's scheduler (the
   "Scheduled turn" row of your host guide): every 15 minutes, prompt
   "master-of-puppets heartbeat round for <slug>: run `coordinator.py round` using
   your host’s helper access instructions. Read the result, including any
   `ROUND INCOMPLETE` sections, and follow the remaining Heartbeat round steps. Reconcile shared work
   with remote peers and ask about gaps in ownership, coverage or shared state.
   Run checks quietly.
   Report material changes or decisions. Otherwise
   end the turn without a user-facing message."
   Update an existing heartbeat prompt in place, preserving its cadence and
   any user-requested reports. If the host can run the existing schedule
   but cannot edit its prompt, keep it running. On each delivery, run
   `coordinator.py round` and follow the current Heartbeat round steps even
   when the prompt uses older wording. When your host has no scheduler,
   tell the user.
   The round sends your heartbeat and checks on
   every member, because members forget to send updates. Keep it running
   while you coordinate, and verify it after a context reset. Without
   it, members see you as gone, and silent members go unnoticed.
   Only an idle coordinator stops it ("When your work is done").
6. Give the user `http://localhost:<dashboardPort>/` (default 4720); the server runs
   already, because your commands started it. It also polls every watched PR once for the
   machine (one conditional request per repo); `watch` only reads that poll.
7. Tell the user: "To put an existing thread under this coordinator, run
   `/puppet` in that thread. New tasks I start and enroll
   myself." From then on, every new task is yours to enroll before it starts
   (see below); never ask the user to enroll one.

## Members and tasks (coordinator only)

### Master and governor routes

In a hybrid setup, optional fleet-level roles sit alongside per-machine
coordinators: a user-facing **master** (`../master/SKILL.md`) that consolidates
executive updates and user approvals, and an ambient **governor**
(`../governor/SKILL.md`) that runs scheduled fleet health, stall-nudge and
workload-balance audits across coordinators and linked machines.

Register their routes in the local roster so every session can discover them
with `role list` without hardcoding session IDs:

```sh
coordinator.py role set --role master --session <thread-id> [--environment-id <id>] --title "Updates & Decisions" --notes "User-facing approvals and digests"
coordinator.py role set --role governor --session <thread-id> [--environment-id <id>] --title "Ops & Governance" --notes "Hourly fleet health and rebalancing"
```

Remove a retired route with `coordinator.py role remove --role master|governor`.
Registered roles appear in `roster`, `status` and `round`, and are not enrolled
as workstreams, members or scouts.

- **When a `master` is registered:** route user-decision items, P0/P1 incident
  escalations and major milestones to the `master` route instead of interrupting
  the user in multiple threads. Still record dashboard decisions with
  `decision add` when using the dashboard. When `master` relays a user decision,
  require the user's verbatim quoted authorization (and exact PR/SHA/scope)
  before acting on a gated action; an unquoted summary is never approval.
- **When a `governor` is registered:** keep roster entries, PR claims and stream
  todos accurate so fleet audits reflect real state. Act on concrete
  rebalancing, split, Goal spin-out or cleanup directives within standing
  authority, and route any action that requires user approval to `master` (or
  the user). Avoid ack-of-ack echo loops when a directive needs no reply. If
  the registered `governor` is on the **same host** (no `environment_id`),
  check its liveness and self-heal it during your heartbeat round; never add
  cross-machine liveness watches.

### Resource helpers

A helper (`../helper/SKILL.md`) is an on-demand thread for a capability its
caller lacks. Before
assigning an ad-hoc lookup to a scout or asking the user, run
`coordinator.py helper list`. Send the bounded request directly to the
registered thread, using its environment ID for a linked host. For example,
a read-only message-search helper can retrieve a conversation; posting to
it requires separate authorization. Request an interactive login only when
the user has authorized that action. Registration records a route and scope;
it grants no additional permissions.

Use `coordinator.py helper set --resource issue-search --session <thread-id>
--title "Issue lookup" --access read-only --notes "Search and read issues"`.
Add `--environment-id <id>` for a remote destination. Set replaces the
whole mapping; include the access scope and notes when changing destinations.
Resource names are case-insensitive; spaces and underscores become hyphens.
Remove a retired route with `helper remove --resource issue-search`.
The host registry persists in the roster and appears in `round` and `status`.
Keep credentials out of the registry.

When a helper moves or retires, check the machine and project rules and
any saved instructions that name its old destination. Update those routes
at their original scope and preserve the access limits. Where a helper
still provides the capability, refer callers to its registered resource
name so the next move only requires a registry update.

Helpers stay idle between calls. Register them here without enrolling them
as workstreams, goal workers or scouts. They hold no PRs or leases, have no
tick or heartbeat obligation, and do not count as silent members.

Send every message with `coordinator.py send --to <name> --text "..."`
(`../master-of-puppets/references/protocol.md`, "Routes"). Cross-thread messaging is host-dependent
(`../master-of-puppets/references/hosts/README.md`): to a member or scout, `send` records the
message and prints your host's app route to send it by; send it there.

- **Streams**: group your members by goal, so the user can tell the work apart
  on the dashboard (for example "Repo access security" and "Scope UX"). A
  stream is a named goal; it may own several PR stacks. Create one per goal:
  `coordinator.py stream add --name <stream-slug> --label "<4 words>" [--goal "<one sentence>"] [--pr <n> ...]`.
  Give every member a stream with `--stream` on `enroll` and `member add|update`.
  Close a stream when its goal is done: `coordinator.py stream close`. Stream slugs are
  unique on the machine.
- **Todo list per stream**: keep one list for each open stream, and keep it
  current. Add the steps when you open the stream:
  `coordinator.py stream todo add --name <slug> --text "<one step>" [--owner <member>]`.
  Update it from each UPDATE, MERGED and DONE, and from each `member update`:
  `stream todo set --name <slug> --id <n> --status doing|blocked|done [--note "<why>"]`
  (`blocked` needs the reason). Limit `--text` and `--note` to 140 characters each. Add new steps as they appear. `stream todo list --name <slug>`
  prints it. Record agreed criteria with `stream todo req add` and split work
  with `stream todo sub add|set`. Use `stream todo show --name <slug> --id <n>`
  for the full task, requirements, subtasks and verification record, including
  when handing a task to another coordinator.
- **JOIN** arrives: `coordinator.py join --text "<the JOIN line>" [--local <local_ id>]`
  (it runs `member add`, saves the WELCOME to a file and prints the short
  message and app route that deliver it; send that message at once). A JOIN that names a
  member as `parent` still belongs to your roster and answers to you.
- **Scouts** are read-only members that watch one target (production
  signals, a release, the host and credentials, PRs, security or member
  compliance) and report. Start one with `coordinator.py enroll --role scout
  --task "<class>: <targets>"`; its `SCOUT JOIN` goes through `join` as
  above. Scouts get no ACTIVE or PAUSE and no leases. Record each ALERT with
  `note`, and acknowledge it with `note --text "ACK <fingerprint> ..."`, which
  costs no message. Take a P0 to the user at once, quoted. Act on every
  P1 and P2 ALERT and fix a recurring GAP in the same turn (`../master-of-puppets/references/scouts.md`,
  "Acting on alerts and gaps"): an ACK alone is not an action. Quiet ticks
  and routine status get `member update` only, with no echo to the user. Also run
  `member update` for each scout message: it counts as a sign of life, so a
  scout that cannot write its own state does not show as stale. When
  `member stale` shows `TWIN` or a session that is not the roster's, ask the
  scout to send SCOUT JOIN from its live session and stop the other one.
  Follow `../master-of-puppets/references/scouts.md`.
- **When messages accumulate**, inspect the pending batch at the start of the
  turn. Group by PR, incident or decision and reconcile the newest state first.
  Handle urgent incidents, user decisions and blocked owners before routine
  progress. Use the [catch-up procedure](../master-of-puppets/references/protocol.md#duplicate-receipt-and-catch-up)
  to preserve outstanding actions and avoid duplicate replies. When asked for
  backlog status, give the age and next action of the oldest unresolved request.
- **UPDATE, STATUS reply or MERGED**: `coordinator.py member update --name <name> --phase "<phase>" --kind ok|work|warn|done --latest "<newest fact>" [--pr ...]`.
  This also updates the member's row on the dashboard. Keep `--phase` and
  `--latest` short; shorten a long UPDATE first (`../master-of-puppets/references/dashboard.md`,
  "Writing for the dashboard"). End the turn quietly after recording routine
  progress or an unchanged wait. After VERIFIED, an in-scope follow-up push
  (including formatting or CI repairs) is routine progress. Keep the original
  verification SHA and let the owner continue. Report a merge, changed blocker or decision
  under [Reporting to the user](#reporting-to-the-user).
- **A task you start yourself**, including one a member asks for:
  `coordinator.py enroll --task "<one line>" --stream <stream-slug> [--pr <n>]`.
  The printed kickoff line tells the new session to run `/puppet` and join you
  under its enrolled name. Put it first in the prompt of every task you start.
  Use the host’s session-launch procedure. A user request to start that session
  supplies the task authorization. Follow any separate host permission prompt. Subagents need no
  enrollment.
- **Assignment and handoff briefs:** Check the lease mode in the destination host's roster.
  With leases off, tell the member to run authorized local checks directly using the
  repository's CPU-budget commands where available. Include BUILD or E2E lease
  instructions only when that host has leases on.
- **Verification requests** for draft PRs start with the recorded verdict
  ([Draft verification](../master-of-puppets/references/protocol.md#draft-verification)).
  Assign each required review, including browser checks, to a fresh verification
  subagent. Give it the exact criteria, target, and permitted actions. Use the
  machine or project's verifier preference for new requests. When the user asks
  to let a check finish, apply a changed preference to the next request.
  Check that the evidence establishes each requested result before relaying
  the verdict. For example, if a request succeeded and the page rendered,
  but the verifier could not inspect the requested response field, report
  the successful observations and mark the field's value unverified.
  Preserve failed checks in the report. For draft PRs follow the
  [draft verification protocol](../master-of-puppets/references/protocol.md#draft-verification).
- **Where new work goes**, in this order:
  1. Find the owner with `who --text` or `roster`. When a domain has a
     [Goal worker](#goal-protocol), route new domain investigations to the
     standing workstream unless they belong to the Goal worker's assigned
     scope. If the roster still points to the former standing owner, use
     the agreed handoff to correct the route. Ask the owner to start subagents
     for independent investigations or disjoint implementation slices and to
     integrate their results. Follow
     [puppet section 6](../puppet/SKILL.md#6-delegate-independent-work-and-request-new-tasks)
     for checkout isolation, project rules and BUILD leases.
  2. Ephemeral or parallel work with an end: a delegated child (a subagent or
     a delegated task), not a new top-level session.
  3. A workstream that no owner covers: one new top-level session, enrolled
     with its own `--stream`. Never start several for one stream; when
     streams overlap, merge them and hand the work to one owner.
- **TASK REQUEST and `<KIND> REQUEST`**: only coordinators start top-level sessions; on `TASK REQUEST — <member> — <task> — <why> — PRs ...`, decide,
  and when it should run, enroll and start it as above (the new session answers
  to you, not to the member). Machine or project workflow files
  (`$MACHINE_LEASE_DIR/workflows/`) may define additional `<KIND> REQUEST`
  subtypes (for example deploy or review requests): handle them per those
  instructions (`../master-of-puppets/references/protocol.md`, "Protocol extensions").
- **Pending entries**: check them each round. After 30 minutes, look for the
  launch result and recent activity from the assigned session. A started session
  can still be pending until its JOIN is recorded. When you find it, use its
  verified route to request JOIN (SCOUT JOIN for a scout) under the enrolled
  name, then process the reply normally. If the session never started or its
  identity is unclear, ask the user before removing the entry or starting another session.
- **Done** means every PR of the task is MERGED, or the user dropped the task,
  or the task changes no code (an investigation) and its answer is reported.
  For a Goal worker, also apply the live outcome and handoff checks in the
  [Goal Protocol](#goal-protocol).
  Passing checks is not done. When a member reports code that is complete but
  has no PR, keep it `--kind work --phase "Ready to commit"` and tell it to
  commit, push and open the PR. When it waits for the user's permission to
  commit, add a decision (`<id>: commit and open the PR?`) so the user sees it
  under Needs you. Never mark a member done, or tell it LEAVE is fine, while it
  has uncommitted changes or an open PR.
- **Lifetime**: the JOIN's last field. An `ephemeral` member LEAVEs when its
  task is done. A standing workstream owner keeps its `long-running` lifetime on re-enrollment.
  When a task or release finishes, keep the owner enrolled and use IDLE.
  For a user decision ending the standing role, pass the user’s words to
  `leave --end-role "<quote>"` before directing the member to archive.
  A temporary member helping the same stream may have its own ephemeral assignment.
  For a dedicated goal or a mid-flight promotion, follow the [Goal Protocol](#goal-protocol).
- **IDLE** (long-running members only): reply in the same turn. Run
  `coordinator.py idle --name <name> --wake "<what wakes it>"`: it checks that
  each PR is MERGED or CLOSED, the worktree is clean and pushed, and the member
  holds no lease or queue entry; then it sets the member idle and sends `IDLE
  ACCEPTED`. When a rule fails it changes nothing; reply with `idle --name
  <name> --reject --reason "<what is left>"`. An idle member is not silent and
  does not keep you awake. To give it work, send the direction and run
  `member update --name <name> --status active` (a new `--task`, `--pr` or
  `--phase` also wakes it). Never tell a long-running member to LEAVE unless
  the user said so.
- **LEAVE**: reply to every LEAVE in the same turn, with an acceptance or a
  reason. Silence leaves the member idle, and it may archive before you
  answer. Run `coordinator.py leave --name <name> --validated "<the production
  check that passed>"`: it checks that each PR is MERGED and in the latest
  release, removes the member, records it and sends `LEAVE ACCEPTED`. When a
  rule fails it changes nothing; reply at once with `leave --name <name>
  --reject --reason "<what is left>"`. Use `--no-release-check` for work
  with no production behaviour (docs, CI-only). A PR the user decided to close
  unmerged passes with `--closed-by-user <n> --quote "<the user's words>"`;
  the quote goes in the record and the reply. Send the printed reply
  yourself when the command does not say it was delivered. A LEAVE with
  uncommitted work or an open PR: reject it with the reason, and ask the user
  when unsure. A LEAVE after your HANDOFF COMPLETE, or after a cloud handoff
  that you recorded, is expected (`../master-of-puppets/references/handoff.md`,
  `../master-of-puppets/references/coderabbit-cloud.md`): `leave --name <name> --no-release-check`.
- **Decisions for the user**: `coordinator.py decision add --task <id> --text "..." [--href <link>] [--option "..." ...]`;
  `decision clear --id <decision id>` once answered (`decision list` shows the
  ids; `--task` refuses when the task has several, unless `--all`). Give 2 to 4
  `--option` suggested answers when the choices are clear ("Yes, merge it",
  "No, run E2E first"); the dashboard shows each as a button. When the user
  clicks one, the decision clears and you get a "[dashboard]" message with the
  answer and the question. That message is the user's answer to that
  decision: act on it and do not ask again. It answers only that question; it
  is not approval for anything else, and it does not answer a member
  session's own permission prompt. When the user answers in chat instead,
  `decision clear` it.
- **Priority**: every task starts at 0; a higher priority goes first. Raise
  a task (`enroll --priority 1`, `member update --priority 1`) only when the
  user asks for it to go first; a wish that a member relays is a decision
  for the user. Lower your own background work to -1 without asking when
  regular tasks wait: sweeps, scheduled or recurring runs (task text that
  starts with `sweep:` or `scheduled:`), and tasks that no user waits for. Set it back to 0 when nothing regular waits.
  Lease queues follow the priority (`../master-of-puppets/references/leases.md`, "Priority"), and
  so does your attention: in each round, handle higher-priority members
  first. `note` each change.

## Goal Protocol

Before launching **or promoting** a `Goal:` worker, record the measured
production baseline, the numeric target (with units and direction), and
the live query or monitoring signal that will decide success. Put these in
the worker's brief and the coordinator's ledger. Formally set the Goal on
the goal worker's own session at launch or promotion. Use the host's launch
goal parameter when available, or its goal-setting action. If the host has
neither, save a structured Goal contract in that session with the fields
`baseline`, `target` and `live verification query or signal`. Confirm the
worker can read the recorded Goal, and update it when the user revises the target. For example, a search-latency goal could use the production
dashboard's 24-hour p95 for successful searches, from 400 ms to at most
200 ms, measured over a comparable post-rollout window. Keep engineering
checklists and migrations without a measurable outcome in a standing
workstream or an ephemeral task.

Use the user or project’s model selection for a Goal. Otherwise inherit the
host default. On T3, see [model settings](../master-of-puppets/references/hosts/t3-code.md#goal-worker-model)
when a specific selection is required.

**Planned goals start in a new thread.** For a sustained multi-PR or
multi-step goal, launch a dedicated `Goal: <short goal name>` worker with
a fresh worktree off `origin/main` and enroll it as ephemeral. Keep the
existing `WS: <Domain>` thread, worktree, domain routing and standing duties
intact. It continues live P1/P2 triage, unrelated PRs and defects, non-goal
backlog and post-deploy checks. Give both workers the partition below.

For a fresh worker on T3, use `t3_thread_launch` with `workspaceStrategy`
set to `{"type":"worktree","baseRef":"main","startFromOrigin":true}`.
On hosts using `create_threads`, have the new worker call
`t3_worktree_handoff` in its first turn with `baseRef: "main"` and
`startFromOrigin: true`, then resume in that checkout.

**Fallback for an unplanned goal already in flight.** Use promotion only
when the standing worker has accumulated deep context or a PR stack for
that goal and standing duties would interrupt the goal or wait behind it.

1. Rename the existing thread `Goal: <short goal name>`. Keep its thread ID,
   context, worktree, branch and goal watches. Queue the promotion and
   partition with `mode: "queue"` if it is running. Member reports to the
   coordinator still use the normal route.
2. Immediately launch a new `WS: <Domain>` with its own member name and
   fresh worktree as above. Record its JOIN with `life=long-running`.
   Route all standing duties to its thread ID and immediately notify every
   affected scout, including alert and release scouts. Update the promoted
   member with `member update --name <member> --life ephemeral --task "<goal>"`
   and move it off the domain stream. Assign that stream to the replacement.

**For both paths:**

1. **Give both workers the same partition.** List each PR and responsibility
   under exactly one owner, with both thread IDs. The goal worker keeps only
   goal PRs and already-queued CI unblockers tightly coupled to its stack.
   Set each member's roster PR list to its assigned PRs (`member update
   --pr <numbers>` replaces the list; `--clear-prs` clears it). The
   previous owner stops editing each transferred PR and calls
   `unwatch_pull_request`. Once released, the receiving owner calls
   `watch_pull_request` and takes it through merge, DEPLOY REQUEST and
   post-deploy verification. If the promotion is queued, the replacement
   handles new domain traffic immediately and waits for release before
   editing or watching a transferred PR. Reconcile interrupted transfers
   against the roster and actual watches before retrying.
2. **Retire the goal worker.** After all goal PRs merge and production
   changes are verified live, compare the observed metric with the target using
   the agreed production query or signal. For each required target, compare the
   same population and statistic before and after rollout. A single slow request
   cannot establish the baseline median for all requests. Record the values,
   windows and evidence for each target.
   If instrumentation changed, check how much of the difference comes from
   recording events that already happened. For cost targets, label projected
   savings as estimates until the agreed usage or billing signal confirms them.
   Keep the worker active if the target is missed or the signal is unavailable.
   Only the user may close the goal early or adjust the target. Record that
   decision; for an adjustment, verify the revised target before retirement.
   On verified achievement or explicit user closure, have it hand long-tail follow-ups, dashboards
   and monitors to the standing owner. Confirm it has zero active PR watches,
   process DONE, then run `coordinator.py leave --name <member> --validated
   "<production check>"`. A successful acceptance removes the roster entry.
   If the helper requests manual delivery, forward its reply once through the
   indicated route. Settle or archive the thread after acceptance. Exactly one standing `WS: <Domain>` remains;
   it goes IDLE between tasks.

## Driving a stack

1. **Merge in dependency order.** Activate the lowest mergeable PR. Let other
   owners prepare, test and repair independent changes in parallel. Send
   `PAUSE` when work would conflict with a changing dependency or an explicit
   hold. Give the owner the reason and the condition for resuming.
2. **Verify drafts when required by the user or project.** For these reviews,
   the owner completes local validation, opens or
   updates the draft, and sends the evidence with
   `VERIFY REQUEST — <member> — <PR URL> — head <sha> — stream <slug> todo <id>`.
   Confirm the owner, PR, intended base and current head. Read
   `coordinator.py stream todo show --name <slug> --id <id>`. If this PR
   already passed and the changes stay within the verified requirements,
   keep the recorded verdict and its SHA. The owner continues under that
   verdict, including after a base sync that preserves the reviewed changes.
   Otherwise, match any pending review by PR, head and scope. If a new review
   is needed, assign **one fresh read-only verification subagent** to inspect the
   PR in the owner's worktree when accessible. Pass its path, the base and
   head commits, the structured task and validation evidence. If the host delivers background
   results, dispatch independent reviews asynchronously and record the review
   handle and SHA on the existing todo. Continue triage while the review runs.
   Follow the [draft verification
   protocol](../master-of-puppets/references/protocol.md#draft-verification).
3. **Record and send the outcome.** Use `coordinator.py stream todo verify
   --name <slug> --id <id> --status passed|failed --pr <n> --sha <sha>
   --note "<summary>"` for the head the verifier examined. Check that head
   before sending a pass. If the draft changed during verification, ask the
   owner to validate and request verification on the new head.
   - For gaps, including missing required approval, record `failed` and send
     `VERIFY FAILED — #<n> — <gaps>`. The owner corrects the draft, validates
     the changes and requests a fresh verification.
   - For a passing ordinary PR targeting the configured base branch, record
     `passed` and send
     `VERIFIED — #<n> — ready for <hosted reviewer> and normal auto-merge. Validate and push in-scope fixes under this verdict. Request verification again if the work goes beyond the agreed requirements`.
     If your setup uses CodeRabbit, see [the reviewer guidance](../master-of-puppets/references/coderabbit.md).
   - If the user, branch protection or project requires manual approval,
     report the verdict and keep auto-merge off until the gate is satisfied.
4. **Leave delivery with the owner until MERGED.** The owner marks
   the draft Ready, addresses hosted review, CI and merge conflicts, and
   enables normal auto-merge. Routine pushes within the verified requirements
   carry that verification forward. Only a substantive scope or behavior
   change beyond those requirements returns to step 2. Keep PAUSE and the
   separate approval path in force when applicable.
5. **On MERGED**, confirm with `coordinator.py pr <n>`, then `note` the merge
   SHA. For each production-shipping PR, match the owner's explicit
   `DEPLOY REQUEST` to the PR URL and merge SHA. If it is missing or
   incomplete, ask the owner for the request or missing fields in the same
   turn. Record the request and check whether a release already includes the
   merge SHA for the requested targets. The coordinator owns the release
   decision. Check work in flight across owners for dependencies that affect
   timing. Batch eligible requests according to project policy, respect
   ordering and gates, and record the reason for any deferral. If the release
   starts automatically, track inclusion. If it needs a manual start,
   dispatch it when authorized or route it to the authorized operator.
   When assigning a scout, send a monitoring brief with the merge SHA,
   targets and observations to report. Keep the deploy request with the
   coordinator. Apply the project's policy to partial rollouts. See the
   [request fields](../master-of-puppets/references/protocol.md#messages-members-send).
   Retarget the next PR to the configured base if needed
   (`gh pr edit <next> --base <base>`). Send its owner `ACTIVE` to sync,
   resolve any conflicts and run the review process required for that PR. Never merge a
   stacked PR into its parent. At the top of the stack, drop finished PRs
   with `heartbeat --pr ...` and have owners release leases and go idle or
   leave according to their enrollment.

Record the user's words that you relay with `relay --quote ... --via ...`,
and a waiver with `waiver --pr <n> --quote ...`. Owners handle commits,
pushes, conflict resolution and review replies. Run automatic PR repair
only in the owner's session.

## Heartbeat round (scheduled)

Runs from the schedule in "Coordinator start", step 5, and whenever you resume.

1. Run `coordinator.py round` with the host permissions needed to reach the
   helper server. If your sandbox blocks that connection, request the host’s
   per-command approval on the first call. If denied, report the missed round.
   Add `--focus`/`--pr` when they change, and
   `--release-repo`/`--release-workflow` while a release is open. It runs the
   heartbeat and prints your leases, silent members, streams without todo progress, new inbox lines, the `pr`
   digest of your PRs and the release runs, each under a timeout. Read new
   ledger entries. When it ends with `ROUND INCOMPLETE`, those sections were not
   checked: say so in your report, and never report their PRs or leases as fine.
2. Re-arm `watch` if it ended. When your host has no `Monitor`, read the new
   watcher output and recover unread inbox and ledger entries (the "Watch a
   command" row of your host guide). Disregard
   already-handled messages using `../master-of-puppets/references/protocol.md`, "Duplicate receipt
   and catch-up"; keep the shared inbox for recovery.
3. Compare each stack with the latest `PR` lines to identify merges and
   activate the next PR. Confirm with one `coordinator.py pr <n> [...]` before each stack
   move, not on a timer. It gives state, head, merge state, review, the merge
   queue, auto-merge, unresolved threads, the latest review by a bot account
   (`bot=<login>:<state>@<sha>`) and the required checks that fail, in one call. `automerge=queued(...)` or
   `merged` is not an auto-merge failure.
4. Leases on: expiry check and grants (`../master-of-puppets/references/leases.md`). Run
   `coordinator.py status --brief`: a ready entry of yours that you have not
   acted on is a member request that `watch` did not show you. Then update
   class defaults from your observations when `sizes` supports a value
   (`../master-of-puppets/references/leases.md`, "Class defaults"); this never involves the user.
5. Check on members, higher priority first. Skip routine status requests for
   verified PRs while their owners handle review, CI and merge. Act on an
   actual blocker, scope change or approval request.
   `coordinator.py member stale --minutes 30` lists members with
   no recorded update. For each one: read its PRs in the latest `PR`
   lines and record observations with `note`, then send `STATUS?`. Do not
   refresh member state from watcher observations: `member update` resets its
   freshness timestamp. Record each actual reply with `member update`.
   The round's `sessions` section compares your members with the app's live
   sessions: `STALE` (a session that is not running), `IDLE-WITH-WORK` (an
   active member whose session is idle while it has uncommitted or unpushed
   work or an open PR) and `NOT-CHECKED` (a T3 Code thread — check it with
   `t3_thread_read`; a Codex member; or a recorded id that is not a session
   id: ask for a new JOIN). For `IDLE-WITH-WORK`, send
   the one resume message it prints, or run `coordinator.py sessions --send`.
   Never conclude that a member is done from its last message or from CI.
   A cloud task member cannot reply: follow `../master-of-puppets/references/coderabbit-cloud.md`, "Track".
   Scouts show in the same list when they have not ticked for 2 ticks, are
   paused, or have an open P0. Do not send a scout `STATUS?`: read its state
   with `puppet.py scout show`, then ask only when it is stale.
   A member silent for two rounds while its PR is blocked: tell the user, with
   its deep link. Check pending entries ("Members and tasks").
   The round's `streams` section checks each open stream's todo list:
   `NO-MEMBERS` (one line: open streams no member works on; close each or
   enroll its work), `NO-LIST` (add the todos), `DONE-LIST` (close the stream or add the next
   todos), `CHECK-IN` (no todo moved for `--stream-minutes`, default 60: send
   each named owner a `STATUS?` about its open todos, then update the list
   from the replies; the round records it and does not repeat it) and
   `NO-ANSWER` (still no progress after the check-in: tell the user which
   stream and todos are stuck). Each line gives the members' last update too:
   when members report but the list did not move, update the list first.
6. **Same-host governor liveness and self-heal** (only when a local `governor`
   route is registered with no `environment_id`; never watch or auto-recover a
   remote host's governor — keep liveness strictly same-machine): check the
   local governor's latest 3–4 turns.
   - If it has a hung run (`status=running` with no new items for `> 30m`),
     interrupt it and send a concise resume message.
   - If it has `>= 3` consecutive empty completions (`status=completed` with zero
     assistant output and zero tool calls), send a recovery message with
     `freshContext: true` instructing it to reload its roster/schedule and run
     a pass, then verify the recovery run produces real output.
   - Report any auto-recovery action concisely to `master` (or the user), and
     escalate **P0 immediately** to `master` (or the user) if recovery fails.
7. For each remote peer with shared work, reconcile changes since the last
   ledger note. Read new peer messages, apply verified changes locally, and
   send outstanding local changes to shared PRs, streams, handoffs, watches
   and rules. When the records disagree or ownership or coverage needs
   confirmation, ask the peer for the missing facts. Revisit undelivered
   messages even if a newer ledger note exists. Skip requests the transport
   accepted that are still awaiting a reply. See [Remote coordinators](../master-of-puppets/references/remote-coordinators.md#ownership).
8. Apply [Reporting to the user](#reporting-to-the-user). If the round found
   nothing reportable, finish quietly.

### Idle worktrees

At the end of an assignment, the owner fetches the project base (usually
`git fetch origin` for `origin/main`). Once its dedicated worktree is clean,
all work is pushed and the task is finished, park it at that commit. On the
base branch use `git merge --ff-only origin/main`; on a finished task branch
use `git switch --detach origin/main` to preserve its tip. Substitute the
configured remote and base branch where they differ.

Periodic refresh during standby is optional. To enable it, add
`--refresh-idle-worktrees` to the scheduled `coordinator.py round` command.
The script fetches the project base from its configured remote (default `origin`)
and fast-forwards eligible
worktrees without waking their owners. It skips shared roster paths, task
branches, dirty trees and Git operations in progress. A divergent HEAD or
failed fetch is reported in the round.

## When your work is done

Go idle when no work can move: every member is done, has left, is idle (a
long-running member between tasks), or is paused because the user parked its
work. Parked work stays yours: you keep its PRs
and paused members, and the dashboard lists them under Parked. Park and
unpark with `coordinator.py park --name <member> [--until YYYY-MM-DD]`
and `coordinator.py unpark`; the user can do both from the dashboard, and you then get
a "[dashboard]" message: tell the member to stop or resume. A dated park
returns to Needs you as "Revisit" after its date: ask the user whether to
resume it, park it again or close it. An active or pending member keeps you
active.

1. **Go idle (sleep)**: `coordinator.py heartbeat --status idle` (refused while
   a member is active or pending; it lists parked PRs and members). Then stop
   your heartbeat schedule and watcher, and tell the user once: "<slug> is
   idle" and what is parked, waiting for the user. The dashboard shows you as
   idle. A sleeping coordinator stays live however old its heartbeat is: it
   keeps its name and PRs, and nobody flags it as stale or chases it.
2. **Wake**: new work comes from the user (new work, or resuming parked work).
   These wake you without a status flag: `enroll`, `member add`,
   `member update --status active` and `unpark` (also from the dashboard) set
   you active and refresh your heartbeat. Otherwise run
   `coordinator.py heartbeat --status active`. Then re-arm `watch` and the
   heartbeat schedule ("Coordinator start", steps 4 and 5).

**Handoffs** of a task between members, Claude or Codex: follow
`../master-of-puppets/references/handoff.md`. Only the user starts one. (For multi-coordinator
handoffs and `WORK REQUEST`, see `../master-of-puppets/references/multi-coordinator.md`.)

## Memory and Markdown Rulebooks

The skill keeps standing rules in human-editable categorized Markdown rulebooks
under `$MACHINE_LEASE_DIR/rules/` (never in a repository and apart from any
agent's private memory): `rules/fleet.md` (cross-machine standing user
directives synced across peers), `rules/machine.md` (host-local operational
rules, never overwritten by peer sync), `rules/projects/<key>.md` (per-repo
rules shared across worktrees and synced across peers), and
`rules/archive/<scope>.md` (retired and superseded rules kept for audit and
tombstone sync). Legacy `memory/*.json` files can be converted once with
`coordinator.py rules migrate [--project-root <path>]`.

- **Persist before broadcast:** When the user states a standing rule (directly,
  or relayed via `master` / `USER SYNC`), record it first with a stable slug ID:
  `coordinator.py rules add --scope fleet|machine|project --id r-<slug> --title "..." --category "..." --applies all|coordinator,puppet --body "..." [--project-root <path>] [--reason "<user words>"]`,
  and include `[Rule <id>]` in any follow-up broadcast so standing directives
  never live only in chat context.
- Update in place: `coordinator.py rules update --scope ... --id <id> [--title ...] [--category ...] [--body ...] [--applies ...] [--reason "..."]`.
- Supersede cleanly (archives old rule as `superseded-by:<new>`):
  `coordinator.py rules supersede --scope ... --old <old-id> --new <new-id> --title "..." --body "..." [--reason "..."]`.
- Retire cleanly (archives as `retired`, propagating tombstone on peer sync):
  `coordinator.py rules retire --scope ... --id <id> --reason "..." [--project-root <path>]`.
- Sync cross-machine peers: `coordinator.py rules export [--scope fleet|project|all] [--project-root <path>]`
  and `coordinator.py rules import [--file JSON] [--project-root <path>]`.
- Legacy JSON memory (`coordinator.py memory add|update|remove|list`) remains
  supported for unmigrated setups and read-through compatibility.
- A rule that should hold in every project is a change to the skill itself,
  not a rulebook entry.
- A limit is never a memory entry. Slots, GiB, minutes, settle times, disk,
  swap and load thresholds are config numbers that `coordinator.py` enforces:
  set them with `coordinator.py config set-machine|set-class|set-project --reason "<the user's words>"`
  (`../master-of-puppets/references/setup.md`). Machine-wide config is for the coordinator: do not
  relay it; tell a member only what changes for its task.
- The user can also edit config and rules on the dashboard's Config and Rules
  pages (`../master-of-puppets/references/dashboard.md`). Each save runs the same command with
  the actor `user`. You get `CONFIG <what> by user: ...`; you and every live
  member get a `MEMORY <scope> <id> ...` message that names `by user`.
- A change `by user` is the user's own decision, and it is already approved.
  Approve it automatically:
  - Apply it from your next step. Do not ask the user to confirm it and do not
    add a decision about it.
  - Do not revert it or change it again unless the user asks. If your
    observations contradict the value, `note` what you saw and keep the value.
  - Do not relay it to your members; they get the same message. A direction
    you already gave that the change contradicts ends now: send the member
    the new direction.
  - Do not `note` the change itself; the command already wrote the ledger line.
- Lessons (what went wrong, why, and what to do next time) go into your own
  agent memory: Claude's memory directory, or Codex's memory. Not into the
  skill and not into `coordinator.py memory`. Turn a lesson into a rule only when
  the user asks.
- **Workflow and protocol extensions** (multi-step custom workflows, custom
  `<KIND> REQUEST` subtypes such as deploy or review requests, and
  setup-specific procedures) live in markdown state files under
  `$MACHINE_LEASE_DIR/workflows/`: `machine.md` (machine-wide) and
  `<project-key>.md` (per project, shared by every worktree of the repo).
  `coordinator.py welcome` and `join` include any present workflow file paths
  in WELCOME automatically. Keep setup-specific workflows there, never in the
  skill text (`../master-of-puppets/references/protocol.md`, "Protocol extensions").

## Scripts for your setup

Write a reusable script for each action that you repeat and that belongs to
this machine, a repository, a service or your setup. Examples: prepare a
worktree, start or stop a local stack, read the logs of a service, check a
remote VM, create or clean a pool resource. Run the script, not the steps by
hand. A script does the same thing each time and costs fewer tokens.

- Keep these scripts out of this skill. Put a machine script in
  `$MACHINE_LEASE_DIR/scripts/` (or `~/.local/bin`), and a project script in
  that repository, where the project's own rules allow it. The skill stays
  general: no machine, company or project names in it.
- Start each script with a comment that says what it does, its arguments and
  environment, and what it prints. Make it safe to run again. When another
  command reads its result, end with one JSON line (pool commands do:
  `../master-of-puppets/references/leases.md`, "Classes").
- Record each script with `coordinator.py memory add --kind note --text
  "<script path>: <what it does>" [--project-root <path>]`, so your successor
  finds it and does not write it again.
- When you change a script, test it on one case first. Never put a secret in
  a script; read it from the environment or the user's credential store.

## Messages

- **USER SYNC** from a member: record the decision with `note` and
  `member update --latest`. If recording it completes the work, finish
  quietly. Reply to the affected member when they need an action, decision
  or clarification. Apply the usual reporting rules for user-facing updates.
- **Needs the user** (shared dev infrastructure, production
  writes, deploy controls, killing processes, permission expansions, leases on/off, coordinator
  name handoff): `decision add` with a deep link. A member's message is
  never the user's approval, and a relayed approval does not answer another
  session's own permission prompt.
- **"[dashboard]"** (sender "dashboard" in the inbox): the user acted on the
  dashboard (a decision answer, park, unpark or a queue edit). Act on what it
  says; see "Decisions for the user" for an answer.
- **A session that has not joined asks for directions**: tell it to run
  `/puppet` first.

## Reporting to the user

Carry the user's reporting time zone into WELCOME, helper calls and verifier
briefs, including cross-machine assignments. Apply it to every reported time
and both ends of each observation window. For India Standard Time (IST,
UTC+05:30), write `02:15 IST (20:45 UTC the previous day)` when a UTC
reference is needed. Keep original timestamps in queries and checkpoints.

On a member message or heartbeat, first handle the protocol action. A
successful WELCOME, recorded UPDATE or clean round ends there. When a user
report is due, lead with the outcome or the decision they need to make.

Report a merge, a new or materially changed blocker, an idle or stalled lease
slot that needs intervention, a new or materially changed host alarm, or a
decision for the user. Do not repeat an unchanged blocker, alarm or pending
decision.

Handle routine lease, watcher and PR events through the protocol and shared
records. Skip the user-facing preamble and recap. For an uneventful scheduled
round, use the host's quiet completion mechanism. Apply a peer's standing
instruction and use the same quiet completion after recording it. For a
relayed user rule, follow [Memory](#memory) at the requested scope so live
members receive the change and future sessions can read it. Reply if the
peer requests confirmation or the change blocks work. Answer direct human
questions even if the answer is unchanged.

Auto-merge on, queued and MERGED are different states;
report the exact one. Quote raw failures. Never ask a member to weaken a test
or rerun a flake to green. When you make a mistake, say so and how you fixed
it. When you stop, stop your watcher and heartbeat schedule, run
`coordinator.py resign` and tell your members. (To hand off to another
coordinator, see `../master-of-puppets/references/multi-coordinator.md` and `../master-of-puppets/references/handoff.md`.)
